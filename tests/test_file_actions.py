"""Moving files to another folder and deleting them — from chat (confirm
tools) and through the files API."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.assistant import PendingAction
from app.models.files import File, FileChunk, FileStatus
from app.services import file_tools
from app.services.tools import ToolContext, ToolError
from tests.test_assistant import _reply, events, model, tool_round  # noqa: F401
from tests.test_categories import _paths, _seed_tree
from tests.test_chats import _new_chat
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


@pytest.fixture
def storage(tmp_path, monkeypatch, session_factory):
    monkeypatch.setattr(get_settings(), "storage_root", str(tmp_path))
    reindexed: list[str] = []
    monkeypatch.setattr(file_tools, "reindex_later", lambda factory, ids: reindexed.extend(ids))
    return tmp_path, reindexed


async def _stored(session_factory, root: Path, rel: str, category: str | None, **fields) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"receipt " + rel.encode())
    async with session_factory() as session:
        record = File(
            original_filename=Path(rel).name,
            stored_path=rel,
            mime_type="image/jpeg",
            size=path.stat().st_size,
            sha256=uuid.uuid4().hex,
            status=fields.pop("status", FileStatus.DONE.value),
            category=category,
            tags=[],
            **fields,
        )
        session.add(record)
        await session.flush()
        session.add(
            FileChunk(file_id=record.id, chunk_index=0, content="receipt", embedding=[0.0] * 1024)
        )
        await session.commit()
        return str(record.id)


async def _record(session_factory, file_id: str) -> File | None:
    async with session_factory() as session:
        return await session.get(File, uuid.UUID(file_id))


def _ctx(session_factory) -> ToolContext:
    return ToolContext(session_factory=session_factory)


class TestTools:
    async def test_list_folders_and_files(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        lunch = await _stored(session_factory, root, "bills/restaurant/lunch.jpg", "bills/restaurant")
        await _stored(session_factory, root, "manuals/tv.pdf", "manuals")

        folders = await file_tools._list_folders(_ctx(session_factory), {})
        counts = {f["folder"]: f["files"] for f in folders["folders"]}
        assert counts["bills/restaurant"] == 1 and counts["manuals"] == 1 and counts["bills"] == 0

        listed = await file_tools._list_folder_files(_ctx(session_factory), {"folder": "bills"})
        assert [f["id"] for f in listed["files"]] == [lunch]
        assert listed["files"][0]["name"] == "lunch.jpg"

    async def test_move_prepare_shows_real_names_and_new_folder(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "other/a.jpg", "other")
        b = await _stored(session_factory, root, "other/b.jpg", "other")

        args = await file_tools._prepare_move(
            _ctx(session_factory), {"file_ids": [a, b], "folder": "Bills/Work"}
        )
        assert args["folder"] == "bills/work" and args["_new_folder"] is True
        assert [f["name"] for f in args["_files"]] == ["a.jpg", "b.jpg"]
        assert file_tools._summarize_move(args) == "Move 2 files to bills/work (new folder): a.jpg, b.jpg"

    async def test_move_prepare_rejects_bad_calls(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "manuals/a.pdf", "manuals")
        ctx = _ctx(session_factory)
        with pytest.raises(ToolError, match="No file with id"):
            await file_tools._prepare_move(ctx, {"file_ids": [str(uuid.uuid4())], "folder": "other"})
        with pytest.raises(ToolError, match="already in"):
            await file_tools._prepare_move(ctx, {"file_ids": [a], "folder": "manuals"})
        with pytest.raises(ToolError, match="not a file id"):
            await file_tools._prepare_move(ctx, {"file_ids": ["nope"], "folder": "other"})
        with pytest.raises(ToolError, match="file_ids is required"):
            await file_tools._prepare_move(ctx, {"folder": "other"})

    async def test_move_files_moves_bytes_and_creates_folder(self, session_factory, storage) -> None:
        root, reindexed = storage
        await _seed_tree(session_factory)
        a = await _stored(
            session_factory, root, "_inbox/a.jpg", None, status=FileStatus.NEEDS_REVIEW.value,
            question="Which folder?",
        )
        result = await file_tools._move_files(
            _ctx(session_factory), {"file_ids": [a], "folder": "hobby/dnd"}
        )
        assert result["created_folder"] is True and result["folder"] == "hobby/dnd"
        record = await _record(session_factory, a)
        assert record.category == "hobby/dnd" and record.stored_path == "hobby/dnd/a.jpg"
        assert record.status == FileStatus.DONE.value and record.question is None
        assert (root / "hobby/dnd/a.jpg").exists() and not (root / "_inbox/a.jpg").exists()
        assert "hobby" in await _paths(session_factory) and "hobby/dnd" in await _paths(session_factory)
        assert reindexed == [a]

    async def test_delete_files_removes_everything(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "bills/restaurant/a.jpg", "bills/restaurant")
        keep = await _stored(session_factory, root, "manuals/keep.pdf", "manuals")

        args = await file_tools._prepare_delete(_ctx(session_factory), {"file_ids": [a]})
        assert file_tools._summarize_delete(args) == "Delete file permanently: a.jpg"
        result = await file_tools._delete_files(_ctx(session_factory), args)
        assert [f["name"] for f in result["deleted"]] == ["a.jpg"]

        assert await _record(session_factory, a) is None
        assert not (root / "bills/restaurant/a.jpg").exists()
        assert not (root / "bills/restaurant").exists()  # emptied folder pruned
        async with session_factory() as session:
            chunks = (await session.execute(select(FileChunk))).scalars().all()
        assert [str(c.file_id) for c in chunks] == [keep]


class TestFromChat:
    async def test_delete_needs_confirmation_with_the_real_filename(
        self, api_client, model, session_factory, storage
    ) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "other/old-scan.jpg", "other")
        model["rounds"] = [tool_round(("delete_files", {"file_ids": [a]}))]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Verwijder die oude scan")

        confirm = [p for n, p in events(body) if n == "confirm"]
        assert confirm[0]["summary"] == "Delete file permanently: old-scan.jpg"
        assert (await _record(session_factory, a)) is not None  # nothing deleted yet

        done = await api_client.post(f"/api/actions/{confirm[0]['action_id']}/confirm", json={})
        assert done.status_code == 200 and done.json()["status"] == "done"
        assert await _record(session_factory, a) is None
        assert not (root / "other/old-scan.jpg").exists()

    async def test_bad_file_id_goes_back_to_the_model(
        self, api_client, model, session_factory, storage
    ) -> None:
        await _seed_tree(session_factory)
        model["rounds"] = [
            tool_round(("move_files", {"file_ids": [str(uuid.uuid4())], "folder": "other"})),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Zet dat bestand in other")
        assert not [p for n, p in events(body) if n == "confirm"]
        assert model["sent"][1][-1]["role"] == "tool"
        assert "No file with id" in model["sent"][1][-1]["content"]
        async with session_factory() as session:
            assert (await session.execute(select(PendingAction))).scalars().all() == []

    async def test_edit_folder_on_the_card(self, api_client, model, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "other/menu.jpg", "other")
        model["rounds"] = [tool_round(("move_files", {"file_ids": [a], "folder": "manuals"}))]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Verplaats de menukaart")
        action_id = [p for n, p in events(body) if n == "confirm"][0]["action_id"]

        done = await api_client.post(
            f"/api/actions/{action_id}/confirm", json={"args": {"folder": "bills/restaurant"}}
        )
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "done"
        record = await _record(session_factory, a)
        assert record.category == "bills/restaurant"
        assert record.stored_path.startswith("bills/")


async def test_delete_route_prunes_empty_folder(api_client, session_factory, storage) -> None:
    root, _ = storage
    a = await _stored(session_factory, root, "manuals/x/a.pdf", "manuals")
    response = await api_client.delete(f"/api/files/{a}")
    assert response.status_code == 204
    assert not (root / "manuals/x").exists() and root.exists()


class TestDeleteFolder:
    async def test_empty_folder(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        (root / "manuals").mkdir()
        args = await file_tools._prepare_delete_folder(_ctx(session_factory), {"folder": "manuals"})
        assert file_tools._summarize_delete_folder(args) == "Delete folder manuals (it is empty)"
        result = await file_tools._delete_folder(_ctx(session_factory), args)
        assert result["deleted_folder"] == "manuals"
        assert "manuals" not in await _paths(session_factory)
        assert not (root / "manuals").exists()

    async def test_with_files_asks_what_to_do_first(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        await _stored(session_factory, root, "bills/restaurant/a.jpg", "bills/restaurant")
        with pytest.raises(ToolError, match="Ask the user whether to move"):
            await file_tools._prepare_delete_folder(_ctx(session_factory), {"folder": "bills"})
        with pytest.raises(ToolError, match="outside the folder"):
            await file_tools._prepare_delete_folder(
                _ctx(session_factory), {"folder": "bills", "files": "move", "move_to": "bills/x"}
            )
        with pytest.raises(ToolError, match="no folder"):
            await file_tools._prepare_delete_folder(_ctx(session_factory), {"folder": "nope"})

    async def test_move_files_out_then_delete(self, session_factory, storage) -> None:
        root, reindexed = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "bills/restaurant/a.jpg", "bills/restaurant")
        b = await _stored(session_factory, root, "bills/b.jpg", "bills")
        args = await file_tools._prepare_delete_folder(
            _ctx(session_factory), {"folder": "bills", "files": "move", "move_to": "finance"}
        )
        assert file_tools._summarize_delete_folder(args) == (
            "Delete folder bills and its 2 subfolders; move its 2 files to finance (new folder)"
        )
        result = await file_tools._delete_folder(_ctx(session_factory), args)
        assert result["moved_files"] == 2 and result["subfolders_deleted"] == 2
        paths = await _paths(session_factory)
        assert not any(p == "bills" or p.startswith("bills/") for p in paths)
        assert "finance" in paths
        for file_id in (a, b):
            record = await _record(session_factory, file_id)
            assert record.category == "finance" and record.stored_path.startswith("finance/")
        assert not (root / "bills").exists()
        assert sorted(reindexed) == sorted([a, b])

    async def test_delete_files_too(self, session_factory, storage) -> None:
        root, _ = storage
        await _seed_tree(session_factory)
        a = await _stored(session_factory, root, "manuals/tv.pdf", "manuals")
        args = await file_tools._prepare_delete_folder(
            _ctx(session_factory), {"folder": "manuals", "files": "delete"}
        )
        assert file_tools._summarize_delete_folder(args) == (
            "Delete folder manuals, and permanently delete its 1 file: tv.pdf"
        )
        await file_tools._delete_folder(_ctx(session_factory), args)
        assert await _record(session_factory, a) is None
        assert "manuals" not in await _paths(session_factory)
        assert not (root / "manuals").exists()
