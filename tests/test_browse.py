"""Folder browsing for the Files tab (GET /api/files/browse)."""

from __future__ import annotations

import uuid

import pytest

from app.models.files import Category, File, FileStatus
from app.services import browse
from app.services.categories import CategoryIndex, CategoryInfo
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

INDEX = CategoryIndex(
    [
        CategoryInfo("bills", "bills", "Bills", True),
        CategoryInfo("bills/restaurant", "restaurant", "Restaurant bills", False, "bills"),
        CategoryInfo("dnd", "dnd", "D&D", False),
    ]
)

FILES = [
    ("bills/restaurant/bangalore/a.jpg", "Bangalore"),
    ("bills/restaurant/den-haag/b.jpg", "Den Haag"),
    ("bills/delft/c.jpg", "Delft"),
    ("dnd/sheet.png", None),
    ("_inbox/waiting.jpg", None),
]


class TestListFolder:
    def test_root_lists_categories_then_inbox(self) -> None:
        listing = browse.list_folder("", FILES, INDEX)
        assert [(f.path, f.kind, f.file_count) for f in listing.folders] == [
            ("bills", "category", 3),
            ("dnd", "category", 1),
            ("_inbox", "inbox", 1),
        ]
        assert listing.folders[-1].label == "Inbox"
        assert listing.files == []

    def test_category_lists_subcategories_and_city_folders(self) -> None:
        listing = browse.list_folder("bills", FILES, INDEX)
        assert [(f.path, f.kind, f.label) for f in listing.folders] == [
            ("bills/delft", "city", "Delft"),
            ("bills/restaurant", "subcategory", "restaurant"),
        ]
        assert listing.folders[1].description == "Restaurant bills"

    def test_city_label_keeps_the_original_spelling(self) -> None:
        listing = browse.list_folder("bills/restaurant", FILES, INDEX)
        assert [(f.name, f.label) for f in listing.folders] == [
            ("bangalore", "Bangalore"),
            ("den-haag", "Den Haag"),
        ]

    def test_leaf_lists_files(self) -> None:
        assert browse.list_folder("dnd", FILES, INDEX).files == ["dnd/sheet.png"]
        listing = browse.list_folder("bills/restaurant/bangalore", FILES, INDEX)
        assert listing.folders == []
        assert listing.files == ["bills/restaurant/bangalore/a.jpg"]

    def test_normalize_and_breadcrumbs(self) -> None:
        assert browse.normalize_folder("/bills//restaurant/") == "bills/restaurant"
        assert browse.breadcrumbs("bills/restaurant") == [
            ("bills", "bills"),
            ("restaurant", "bills/restaurant"),
        ]


@pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")
async def test_browse_endpoint(api_client, session_factory) -> None:
    async with session_factory() as session:
        bills = Category(name="bills", path="bills", description="Bills", use_location=True)
        session.add(bills)
        await session.flush()
        session.add(
            Category(
                name="restaurant",
                path="bills/restaurant",
                parent_id=bills.id,
                description="Restaurant bills",
            )
        )
        for stored_path, city in FILES:
            session.add(
                File(
                    original_filename=stored_path.rsplit("/", 1)[-1],
                    stored_path=stored_path,
                    mime_type="image/jpeg",
                    size=1,
                    sha256=uuid.uuid4().hex,
                    status=FileStatus.DONE.value,
                    location_city=city,
                    tags=[],
                )
            )
        await session.commit()

    root = (await api_client.get("/api/files/browse")).json()
    assert [f["path"] for f in root["folders"]] == ["bills", "dnd", "_inbox"]
    assert root["breadcrumbs"] == []

    leaf = (await api_client.get("/api/files/browse?path=bills/restaurant/bangalore")).json()
    assert [f["stored_path"] for f in leaf["files"]] == ["bills/restaurant/bangalore/a.jpg"]
    assert [c["path"] for c in leaf["breadcrumbs"]] == [
        "bills",
        "bills/restaurant",
        "bills/restaurant/bangalore",
    ]

    assert (await api_client.get("/api/files/browse?path=nope")).status_code == 404
