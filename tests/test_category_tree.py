"""The two-level category tree: paths, folder layout, endpoints, migration.

Unit tests (paths, layout, index) run everywhere. Endpoint tests and the
Alembic migration test run against the compose Postgres — the endpoints
on ``silva_test`` (shared fixtures), the migration on its own throwaway
``silva_migration_test`` database — and are skipped when it is down.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.models.files import Category, File, FileStatus
from app.services import categories as category_service
from app.services import storage
from app.services.categories import CategoryIndex, CategoryInfo
from tests.test_db_ingest import (  # noqa: F401 (fixtures)
    DATABASE_URL,
    _database_url,
    _db_reachable,
    api_client,
    session_factory,
)

db_only = pytest.mark.skipif(
    not _db_reachable(),
    reason="PostgreSQL not reachable — start it with 'docker compose up -d db'",
)


# ---------------------------------------------------------------------------
# Paths and layout (no DB)
# ---------------------------------------------------------------------------


class TestNormalizePath:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("bills", "bills"),
            ("Bills / Restaurant", "bills/restaurant"),
            ("/dnd/characters/", "dnd/characters"),
            ("D&D\\Characters", "d-d/characters"),
            ("Café Zürich", "cafe-zurich"),
        ],
    )
    def test_normalises(self, raw: str, expected: str) -> None:
        assert category_service.normalize_path(raw) == expected

    @pytest.mark.parametrize("raw", ["", "  ", "///", "!!!"])
    def test_empty_is_rejected(self, raw: str) -> None:
        with pytest.raises(category_service.InvalidCategoryPath):
            category_service.normalize_path(raw)

    def test_deep_paths_are_allowed_up_to_the_cap(self) -> None:
        path = "bills/work/restaurant/client/2026"
        assert category_service.normalize_path("Bills/Work/Restaurant/Client/2026") == path
        assert category_service.depth_of(path) == category_service.MAX_DEPTH

    def test_beyond_max_depth_is_rejected(self) -> None:
        with pytest.raises(category_service.InvalidCategoryPath, match="too deep"):
            category_service.normalize_path("a/b/c/d/e/f")


class TestFolderLayout:
    root = Path("/data/files")

    def test_with_location_and_subcategory(self) -> None:
        path = storage.build_target_dir(self.root, "bills/restaurant", "Bangalore", True)
        assert path == self.root / "bills" / "restaurant" / "bangalore"

    def test_with_location_without_subcategory(self) -> None:
        path = storage.build_target_dir(self.root, "bills", "Den Haag", True)
        assert path == self.root / "bills" / "den-haag"

    def test_with_location_unknown_city(self) -> None:
        path = storage.build_target_dir(self.root, "bills/energy", None, True)
        assert path == self.root / "bills" / "energy" / storage.UNKNOWN_CITY_DIR

    def test_without_location_ignores_the_city(self) -> None:
        path = storage.build_target_dir(self.root, "dnd/characters", "Waterdeep", False)
        assert path == self.root / "dnd" / "characters"

    def test_without_location_without_subcategory(self) -> None:
        assert storage.build_target_dir(self.root, "manuals", None, False) == self.root / "manuals"

    def test_index_takes_the_flag_from_the_top_level(self) -> None:
        index = CategoryIndex(
            [
                CategoryInfo("bills", "bills", "", True),
                CategoryInfo("bills/energy", "energy", "", False, parent="bills"),
                CategoryInfo("dnd", "dnd", "", False),
            ]
        )
        assert index.uses_location("bills/energy")
        assert not index.uses_location("dnd")
        assert not index.uses_location("unknown/thing")
        assert index.target_dir(self.root, "bills/energy", "Delft") == (
            self.root / "bills" / "energy" / "delft"
        )


class TestStorageHelpers:
    def test_prune_removes_empty_parents_up_to_root(self, tmp_path: Path) -> None:
        deep = tmp_path / "bills" / "restaurant" / "bangalore"
        deep.mkdir(parents=True)
        (tmp_path / "bills" / "keep.txt").write_text("x")
        storage.prune_empty_dirs(deep, tmp_path)
        assert not (tmp_path / "bills" / "restaurant").exists()
        assert (tmp_path / "bills").exists()  # not empty
        assert tmp_path.exists()

    def test_prune_never_removes_the_inbox(self, tmp_path: Path) -> None:
        inbox = tmp_path / "_inbox"
        inbox.mkdir()
        storage.prune_empty_dirs(inbox, tmp_path)
        assert inbox.exists()

    def test_unique_path_ignores_the_file_itself(self, tmp_path: Path) -> None:
        (tmp_path / "a.jpg").write_text("x")
        assert storage.unique_path(tmp_path, "a", ".jpg").name == "a-2.jpg"
        assert storage.unique_path(tmp_path, "a", ".jpg", ignore=tmp_path / "a.jpg").name == "a.jpg"


def test_prompt_lists_the_tree_with_descriptions() -> None:
    index = CategoryIndex(
        [
            CategoryInfo("bills", "bills", "Bills", True),
            CategoryInfo("bills/restaurant", "restaurant", "Restaurant bills", False, "bills"),
            CategoryInfo("manuals", "manuals", "Product manuals", False),
        ]
    )
    assert index.describe_for_prompt() == (
        "- bills: Bills\n  - bills/restaurant: Restaurant bills\n- manuals: Product manuals"
    )


# ---------------------------------------------------------------------------
# Endpoints (DB + real files on disk)
# ---------------------------------------------------------------------------


async def _seed_tree(session_factory) -> None:
    """bills (per city) → restaurant, energy; dnd (no city); other."""
    async with session_factory() as session:
        bills = Category(name="bills", path="bills", description="Bills", use_location=True)
        dnd = Category(name="dnd", path="dnd", description="D&D")
        session.add_all([bills, dnd, Category(name="other", path="other", description="Other")])
        await session.flush()
        session.add_all(
            [
                Category(
                    name="restaurant",
                    path="bills/restaurant",
                    parent_id=bills.id,
                    description="Restaurant bills",
                ),
                Category(
                    name="energy", path="bills/energy", parent_id=bills.id, description="Energy"
                ),
            ]
        )
        await session.commit()


async def _filed(session_factory, root: Path, category: str, stored_path: str, city=None) -> str:
    """A done file on disk at ``stored_path`` with the given category."""
    target = root / stored_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")
    async with session_factory() as session:
        record = File(
            original_filename=target.name,
            stored_path=stored_path,
            mime_type="image/jpeg",
            size=1,
            sha256=uuid.uuid4().hex,
            status=FileStatus.DONE.value,
            category=category,
            location_city=city,
            extracted_data={"category": category, "transcription": ""},
            tags=[],
        )
        session.add(record)
        await session.commit()
        return str(record.id)


async def _file(session_factory, file_id: str) -> File:
    async with session_factory() as session:
        return await session.get(File, uuid.UUID(file_id))


@db_only
class TestTreeEndpoints:
    async def test_list_is_a_tree_with_counts(self, api_client, session_factory, tmp_path) -> None:
        await _seed_tree(session_factory)
        await _filed(session_factory, tmp_path, "bills/restaurant", "bills/restaurant/x/a.jpg")
        await _filed(session_factory, tmp_path, "bills", "bills/x/b.jpg")

        response = await api_client.get("/api/categories")
        assert response.status_code == 200
        tree = response.json()
        assert [node["path"] for node in tree] == ["bills", "dnd", "other"]
        bills = tree[0]
        assert bills["use_location"] is True
        assert bills["file_count"] == 1
        assert bills["total_count"] == 2
        assert [child["path"] for child in bills["children"]] == [
            "bills/energy",
            "bills/restaurant",
        ]
        # Subcategories report the layout flag they inherit.
        assert bills["children"][1] == {
            "name": "restaurant",
            "path": "bills/restaurant",
            "description": "Restaurant bills",
            "use_location": True,
            "file_count": 1,
            "total_count": 1,
            "children": [],
        }

    async def test_create_nested_subcategories_up_to_the_cap(
        self, api_client, session_factory
    ) -> None:
        await _seed_tree(session_factory)
        response = await api_client.post(
            "/api/categories",
            json={"name": "Characters", "parent": "dnd", "description": "Character sheets"},
        )
        assert response.status_code == 201
        assert response.json()["path"] == "dnd/characters"

        parent = "dnd/characters"
        for name in ("elves", "wizards", "retired"):
            nested = await api_client.post(
                "/api/categories", json={"name": name, "parent": parent}
            )
            assert nested.status_code == 201, nested.text
            parent = nested.json()["path"]
        assert parent == "dnd/characters/elves/wizards/retired"
        too_deep = await api_client.post(
            "/api/categories", json={"name": "x", "parent": parent}
        )
        assert too_deep.status_code == 422

        tree = (await api_client.get("/api/categories")).json()
        dnd = next(node for node in tree if node["path"] == "dnd")
        node = dnd
        for _ in range(4):
            (node,) = node["children"]
        assert node["path"] == "dnd/characters/elves/wizards/retired"
        duplicate = await api_client.post(
            "/api/categories", json={"name": "characters", "parent": "dnd"}
        )
        assert duplicate.status_code == 409

    async def test_rename_top_level_moves_files_of_the_subtree(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        sub = await _filed(
            session_factory,
            tmp_path,
            "bills/restaurant",
            "bills/restaurant/bangalore/a.jpg",
            city="Bangalore",
        )
        top = await _filed(
            session_factory, tmp_path, "bills", "bills/delft/b.jpg", city="Delft"
        )

        response = await api_client.patch("/api/categories/bills", json={"name": "Expenses"})
        assert response.status_code == 200
        body = response.json()
        assert body["path"] == "expenses"
        assert [c["path"] for c in body["children"]] == ["expenses/energy", "expenses/restaurant"]

        moved_sub = await _file(session_factory, sub)
        assert moved_sub.category == "expenses/restaurant"
        assert moved_sub.stored_path == "expenses/restaurant/bangalore/a.jpg"
        assert moved_sub.extracted_data["category"] == "expenses/restaurant"
        assert (await _file(session_factory, top)).stored_path == "expenses/delft/b.jpg"
        assert (tmp_path / "expenses/restaurant/bangalore/a.jpg").exists()
        # The old folders are gone, so disk matches the tree.
        assert not (tmp_path / "bills").exists()

    async def test_move_subcategory_to_another_parent(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        file_id = await _filed(
            session_factory, tmp_path, "bills/energy", "bills/energy/delft/e.pdf", city="Delft"
        )

        # dnd has no location level, so the city folder disappears.
        response = await api_client.patch("/api/categories/bills/energy", json={"parent": "dnd"})
        assert response.status_code == 200
        assert response.json()["path"] == "dnd/energy"
        record = await _file(session_factory, file_id)
        assert record.category == "dnd/energy"
        assert record.stored_path == "dnd/energy/e.pdf"
        assert (tmp_path / "dnd/energy/e.pdf").exists()

        # ... and back out to the top level.
        response = await api_client.patch("/api/categories/dnd/energy", json={"parent": None})
        assert response.status_code == 200
        assert response.json()["path"] == "energy"
        assert (await _file(session_factory, file_id)).stored_path == "energy/e.pdf"

    async def test_moving_a_category_with_children_under_another(
        self, api_client, session_factory
    ) -> None:
        await _seed_tree(session_factory)
        response = await api_client.patch("/api/categories/bills", json={"parent": "dnd"})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["path"] == "dnd/bills"
        assert [c["path"] for c in body["children"]] == ["dnd/bills/energy", "dnd/bills/restaurant"]

        # Into itself is refused, and so is anything past MAX_DEPTH.
        response = await api_client.patch("/api/categories/dnd", json={"parent": "dnd/bills"})
        assert response.status_code == 422
        for name, parent in (("a", "dnd/bills/energy"), ("b", "dnd/bills/energy/a")):
            created = await api_client.post(
                "/api/categories", json={"name": name, "parent": parent}
            )
            assert created.status_code == 201, created.text
        response = await api_client.patch(
            "/api/categories/dnd/bills/energy", json={"parent": "dnd/bills/restaurant"}
        )
        assert response.status_code == 422

    async def test_toggle_use_location_moves_files(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        file_id = await _filed(
            session_factory,
            tmp_path,
            "dnd",
            "dnd/sheet.png",
            city="Waterdeep",
        )

        response = await api_client.patch("/api/categories/dnd", json={"use_location": True})
        assert response.status_code == 200
        assert (await _file(session_factory, file_id)).stored_path == "dnd/waterdeep/sheet.png"

        response = await api_client.patch("/api/categories/dnd", json={"use_location": False})
        assert (await _file(session_factory, file_id)).stored_path == "dnd/sheet.png"
        assert not (tmp_path / "dnd" / "waterdeep").exists()

        # Only top-level nodes carry the flag.
        response = await api_client.patch(
            "/api/categories/bills/energy", json={"use_location": False}
        )
        assert response.status_code == 422

    async def test_inbox_files_are_relabelled_but_not_moved(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        file_id = await _filed(session_factory, tmp_path, "dnd", "_inbox/abc.png")
        await api_client.patch("/api/categories/dnd", json={"name": "rpg"})
        record = await _file(session_factory, file_id)
        assert record.category == "rpg"
        assert record.stored_path == "_inbox/abc.png"

    async def test_rename_to_existing_is_409_and_unknown_is_404(
        self, api_client, session_factory
    ) -> None:
        await _seed_tree(session_factory)
        assert (
            await api_client.patch("/api/categories/dnd", json={"name": "other"})
        ).status_code == 409
        assert (
            await api_client.patch("/api/categories/nope", json={"name": "x"})
        ).status_code == 404
        assert (await api_client.patch("/api/categories/dnd", json={})).status_code == 422

    async def test_delete_subcategory_moves_its_files_up(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        file_id = await _filed(
            session_factory, tmp_path, "bills/energy", "bills/energy/delft/e.pdf", city="Delft"
        )
        response = await api_client.delete("/api/categories/bills/energy")
        assert response.status_code == 204
        record = await _file(session_factory, file_id)
        assert record.category == "bills"
        assert record.stored_path == "bills/delft/e.pdf"
        assert not (tmp_path / "bills" / "energy").exists()

    async def test_delete_top_level_refused_while_in_use(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        assert (await api_client.delete("/api/categories/bills")).status_code == 409  # children
        await _filed(session_factory, tmp_path, "dnd", "dnd/a.png")
        assert (await api_client.delete("/api/categories/dnd")).status_code == 409  # files
        assert (await api_client.delete("/api/categories/other")).status_code == 204
        assert (await api_client.delete("/api/categories/nope")).status_code == 404

    async def test_list_filter_by_top_level_includes_subcategories(
        self, api_client, session_factory, tmp_path
    ) -> None:
        await _seed_tree(session_factory)
        await _filed(session_factory, tmp_path, "bills/restaurant", "bills/restaurant/x/a.jpg")
        await _filed(session_factory, tmp_path, "bills", "bills/x/b.jpg")
        await _filed(session_factory, tmp_path, "dnd", "dnd/c.jpg")
        assert (await api_client.get("/api/files?category=bills")).json()["total"] == 2
        assert (await api_client.get("/api/files?category=bills/restaurant")).json()["total"] == 1


@db_only
async def test_seeding_creates_bills_subcategories_once(session_factory, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "categories", "bills,manuals")
    async with session_factory() as session:
        await category_service.ensure_seeded(session)
        index = await category_service.load_index(session)
    assert index.paths == [
        "bills",
        "bills/energy",
        "bills/groceries",
        "bills/insurance",
        "bills/restaurant",
        "bills/telecom",
        "manuals",
    ]
    assert index.uses_location("bills/restaurant")
    assert not index.uses_location("manuals")

    # A deleted default subcategory is not re-created on the next start.
    async with session_factory() as session:
        await category_service.delete_category(session, "bills/telecom")
        await category_service.ensure_seeded(session)
        assert "bills/telecom" not in await category_service.load_index(session)


# ---------------------------------------------------------------------------
# The Alembic migration (0002 flat → 0003 tree), on a throwaway database
# ---------------------------------------------------------------------------

MIGRATION_DATABASE = "silva_migration_test"


def _alembic(direction: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "alembic")
    )
    config.attributes["configure_logger"] = False
    getattr(command, direction)(config, revision)


async def _reset_migration_db() -> None:
    admin = create_async_engine(DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{MIGRATION_DATABASE}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{MIGRATION_DATABASE}"'))
    finally:
        await admin.dispose()


async def _sql(statements: list[tuple[str, dict]], fetch: str | None = None):
    engine = create_async_engine(_database_url(MIGRATION_DATABASE))
    try:
        async with engine.begin() as conn:
            for statement, params in statements:
                await conn.execute(text(statement), params)
            if fetch:
                return (await conn.execute(text(fetch))).all()
    finally:
        await engine.dispose()
    return None


@db_only
def test_migration_converts_flat_categories_and_moves_files(tmp_path, monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "database_url", _database_url(MIGRATION_DATABASE))
    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    asyncio.run(_reset_migration_db())
    _alembic("upgrade", "0002")

    # The pre-tree world: flat categories, <category>/<city>/<file>.
    for stored in (
        "bills/bangalore/2015-06-06_the-local-diners_3280.00.jpg",
        "other/unknown-location/unknown-date_unknown.jpg",
        "_inbox/waiting.jpg",
    ):
        (tmp_path / stored).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / stored).write_bytes(b"x")

    insert_file = (
        "INSERT INTO files (id, original_filename, stored_path, mime_type, size, sha256, "
        "category, location_city, status, tags, extracted_data) VALUES (:id, 'f.jpg', :path, "
        "'image/jpeg', 1, :sha, :category, :city, :status, '{}', CAST(:data AS jsonb))"
    )
    asyncio.run(
        _sql(
            [
                (
                    "INSERT INTO categories (name, description) VALUES "
                    "('bills', 'Restaurant/café/bar/food bills and takeaway receipts'), "
                    "('receipts', 'My own receipts text'), "
                    "('other', 'Everything that doesn''t fit the other categories')",
                    {},
                ),
                (
                    insert_file,
                    {
                        "id": uuid.uuid4(),
                        "path": "bills/bangalore/2015-06-06_the-local-diners_3280.00.jpg",
                        "sha": "a" * 64,
                        "category": "bills",
                        "city": "Bangalore",
                        "status": "done",
                        "data": '{"category": "bills"}',
                    },
                ),
                (
                    insert_file,
                    {
                        "id": uuid.uuid4(),
                        "path": "other/unknown-location/unknown-date_unknown.jpg",
                        "sha": "b" * 64,
                        "category": "other",
                        "city": None,
                        "status": "done",
                        "data": "{}",
                    },
                ),
                (
                    insert_file,
                    {
                        "id": uuid.uuid4(),
                        "path": "_inbox/waiting.jpg",
                        "sha": "c" * 64,
                        "category": "bills",
                        "city": "Delft",
                        "status": "needs_review",
                        "data": "{}",
                    },
                ),
            ]
        )
    )

    _alembic("upgrade", "0003")

    categories = asyncio.run(
        _sql(
            [],
            fetch="SELECT c.path, p.path, c.use_location, c.description "
            "FROM categories c LEFT JOIN categories p ON p.id = c.parent_id ORDER BY c.path",
        )
    )
    by_path = {path: (parent, use_location, desc) for path, parent, use_location, desc in categories}
    assert sorted(by_path) == [
        "bills",
        "bills/energy",
        "bills/groceries",
        "bills/insurance",
        "bills/restaurant",
        "bills/telecom",
        "other",
        "receipts",
    ]
    assert by_path["bills"][:2] == (None, True)
    assert by_path["bills/restaurant"][0] == "bills"
    assert by_path["other"][1] is False
    assert by_path["receipts"][1] is True
    # Default descriptions are updated; a user-edited one is kept.
    assert by_path["bills"][2].startswith("Bills for things")
    assert by_path["receipts"][2] == "My own receipts text"

    files = asyncio.run(
        _sql([], fetch="SELECT stored_path, category, extracted_data FROM files ORDER BY sha256")
    )
    assert files[0][:2] == (
        "bills/restaurant/bangalore/2015-06-06_the-local-diners_3280.00.jpg",
        "bills/restaurant",
    )
    assert files[0][2]["category"] == "bills/restaurant"
    assert files[1][:2] == ("other/unknown-date_unknown.jpg", "other")
    # Inbox files are re-labelled but stay in the inbox.
    assert files[2][:2] == ("_inbox/waiting.jpg", "bills/restaurant")

    assert (tmp_path / "bills/restaurant/bangalore/2015-06-06_the-local-diners_3280.00.jpg").exists()
    assert (tmp_path / "other/unknown-date_unknown.jpg").exists()
    assert not (tmp_path / "bills" / "bangalore").exists()
    assert not (tmp_path / "other" / "unknown-location").exists()

    # 0004: files already waiting for review get a question to answer.
    _alembic("upgrade", "0004")
    waiting = asyncio.run(
        _sql([], fetch="SELECT question, options FROM files WHERE status = 'needs_review'")
    )
    assert waiting == [
        (
            "Where should this file go?",
            [
                {
                    "path": "bills/restaurant",
                    "is_new": False,
                    "description": None,
                    "parent_description": None,
                }
            ],
        )
    ]

    # 0005: files get a caption column.
    _alembic("upgrade", "0005")
    captions = asyncio.run(_sql([], fetch="SELECT caption FROM files"))
    assert captions and all(row == (None,) for row in captions)

    # 0006: login tokens.
    _alembic("upgrade", "0006")
    assert asyncio.run(_sql([], fetch="SELECT count(*) FROM api_tokens")) == [(0,)]

    # 0007: saved chats.
    _alembic("upgrade", "0007")
    assert asyncio.run(_sql([], fetch="SELECT count(*) FROM chat_messages")) == [(0,)]

    # And back: the flat layout is restored.
    _alembic("downgrade", "0002")
    files = asyncio.run(_sql([], fetch="SELECT stored_path, category FROM files ORDER BY sha256"))
    assert files[0] == ("bills/bangalore/2015-06-06_the-local-diners_3280.00.jpg", "bills")
    assert files[1] == ("other/unknown-location/unknown-date_unknown.jpg", "other")
    assert not (tmp_path / "bills" / "restaurant").exists()
