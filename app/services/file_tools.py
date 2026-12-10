"""Tools over the user's uploaded files: search, totals, folders, moving
and deleting.

Moving and deleting are confirm tools: Silva proposes, the user confirms
on a card (deleting is permanent). :func:`move_to_folder` and
:func:`delete_file_record` are also used by the files API.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.models.files import Category, File, FileChunk, FileStatus
from app.schemas.files import FileFilter
from app.services import categories as category_service
from app.services import embeddings, search
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

#: At most this many files per move/delete proposal.
MAX_FILES_PER_ACTION = 50

FILTER_PROPERTIES: dict[str, Any] = {
    "category": {
        "type": "string",
        "description": "Category path to limit to, e.g. 'bills' or 'bills/restaurant' "
        "(a top-level category includes its subcategories).",
    },
    "city": {"type": "string", "description": "Only files from this city."},
    "date_from": {"type": "string", "description": "Earliest document date, YYYY-MM-DD."},
    "date_to": {"type": "string", "description": "Latest document date, YYYY-MM-DD."},
}


def _date(value: Any, name: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ToolError(f"{name} must be a date as YYYY-MM-DD, got {value!r}") from exc


def filters_from(args: dict[str, Any]) -> FileFilter | None:
    values = {
        "category": (args.get("category") or "").strip().strip("/") or None,
        "city": (args.get("city") or "").strip() or None,
        "date_from": _date(args.get("date_from"), "date_from"),
        "date_to": _date(args.get("date_to"), "date_to"),
    }
    if not any(values.values()):
        return None
    return FileFilter(**values)


async def _search_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query is required")
    limit = max(1, min(int(args.get("limit") or get_settings().rag_max_sources), 10))
    async with ctx.session_factory() as session:
        try:
            results = await search.hybrid_search(session, query, filters_from(args), limit)
        except embeddings.EmbeddingError as exc:
            raise ToolError(f"File search is unavailable: {exc}") from exc

    found = []
    for hit in results.results:
        source = {"type": "file", **hit.model_dump(mode="json")}
        ctx.state.add_source(source)
        found.append(
            {
                "file_id": str(hit.file_id),
                "filename": hit.filename,
                "category": hit.category,
                "city": hit.city,
                "date": hit.document_date.isoformat() if hit.document_date else None,
                "merchant": hit.merchant,
                "total": f"{hit.total_amount} {hit.currency or ''}".strip()
                if hit.total_amount is not None
                else None,
                "excerpt": hit.snippet,
            }
        )
    if not found:
        return {"results": [], "note": "No matching files were found."}
    return {"results": found}


async def _file_stats(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        stats = await search.compute_stats(session, filters_from(args))
    return stats.model_dump(mode="json")


register(
    Tool(
        name="search_files",
        description=(
            "Search the user's own uploaded files (bills, receipts, invoices, letters, "
            "manuals, photos, notes) by meaning and keywords. Use it whenever the "
            "question may be answered by their documents. Returns excerpts; mention "
            "which file(s) you used."
        ),
        parameters=obj(
            {
                "query": {
                    "type": "string",
                    "description": "Standalone search query in the user's language.",
                },
                **FILTER_PROPERTIES,
                "limit": {"type": "integer", "description": "Max files (1-10).", "default": 6},
            },
            ["query"],
        ),
        run=_search_files,
        label="Searching your files…",
    )
)

register(
    Tool(
        name="get_file_stats",
        description=(
            "Totals from the user's files: number of files and summed amounts, overall "
            "and grouped by category, city and month. Use it for questions like "
            "'how much did I spend on restaurants in November?'."
        ),
        parameters=obj(FILTER_PROPERTIES),
        run=_file_stats,
        label="Adding up your files…",
    )
)


# ---------------------------------------------------------------------------
# Folders, moving and deleting
# ---------------------------------------------------------------------------


def stored_file_path(file_record: File) -> Path:
    """Absolute path of a stored file, guarded against path traversal."""
    root = get_settings().storage_path.resolve()
    path = (root / file_record.stored_path).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Invalid stored path {file_record.stored_path!r}")
    return path


async def move_to_folder(session: AsyncSession, file_record: File, folder: str) -> bool:
    """Put a file in folder (category) ``folder``, creating missing folders.

    Moves the bytes on disk, updates the record and marks a file that was
    waiting for review as done. Flushes, does not commit; returns whether
    new folders were created. The caller re-indexes (:func:`reindex_later`).
    """
    path = category_service.normalize_path(folder)
    created = await category_service.ensure_path(session, path)
    index = await category_service.load_index(session)
    category_service.set_category(file_record, path)
    await category_service.place_file(file_record, index)
    if file_record.status == FileStatus.NEEDS_REVIEW.value:
        file_record.status = FileStatus.DONE.value
        file_record.question = None
        file_record.options = None
        file_record.error = None
    return bool(created)


async def delete_file_record(session: AsyncSession, file_record: File) -> None:
    """Delete a file: its search chunks, the record and the stored bytes (commits)."""
    path = stored_file_path(file_record)
    root = get_settings().storage_path
    await session.execute(delete(FileChunk).where(FileChunk.file_id == file_record.id))
    await session.delete(file_record)
    await session.commit()
    if path.exists():
        await asyncio.to_thread(path.unlink)
        from app.services import storage

        await asyncio.to_thread(storage.prune_empty_dirs, path.parent, root)


_background: set[asyncio.Task[Any]] = set()


def reindex_later(session_factory: async_sessionmaker[AsyncSession], file_ids: list[str]) -> None:
    """Rebuild the search index of moved files in the background."""
    from app.services import ingest

    async def run() -> None:
        for file_id in file_ids:
            try:
                await ingest.reindex_file(session_factory, file_id)
            except Exception:  # noqa: BLE001 — the move itself already succeeded
                logger.exception("Re-indexing file %s failed", file_id)

    task = asyncio.create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)


def _file_ids(args: dict[str, Any]) -> list[uuid.UUID]:
    raw = args.get("file_ids")
    if raw is None and args.get("file_id"):
        raw = [args["file_id"]]
    if isinstance(raw, str):
        raw = [part for part in raw.replace(",", " ").split() if part]
    if not isinstance(raw, list) or not raw:
        raise ToolError("file_ids is required: the ids from search_files or list_folder_files")
    if len(raw) > MAX_FILES_PER_ACTION:
        raise ToolError(f"At most {MAX_FILES_PER_ACTION} files at a time")
    ids: list[uuid.UUID] = []
    for value in raw:
        try:
            file_id = uuid.UUID(str(value))
        except ValueError as exc:
            raise ToolError(f"{value!r} is not a file id") from exc
        if file_id not in ids:
            ids.append(file_id)
    return ids


async def _load_files(session: AsyncSession, ids: list[uuid.UUID]) -> list[File]:
    rows = (await session.execute(select(File).where(File.id.in_(ids)))).scalars().all()
    by_id = {row.id: row for row in rows}
    missing = [str(file_id) for file_id in ids if file_id not in by_id]
    if missing:
        raise ToolError(f"No file with id {', '.join(missing)}")
    return [by_id[file_id] for file_id in ids]


def _names(files: list[dict[str, Any]], limit: int = 5) -> str:
    names = [str(f.get("name") or "?") for f in files]
    shown = ", ".join(names[:limit])
    return shown + (f" and {len(names) - limit} more" if len(names) > limit else "")


def _display(file_record: File) -> dict[str, Any]:
    return {
        "id": str(file_record.id),
        "name": file_record.original_filename or Path(file_record.stored_path).name,
        "folder": file_record.category,
    }


async def _list_folders(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        index = await category_service.load_index(session)
        counts = await category_service.file_counts(session)
    folders = []
    for path in index.paths:
        info = index.get(path)
        folders.append(
            {
                "folder": path,
                "files": counts.get(path, 0),
                "description": info.description if info else "",
            }
        )
    return {"folders": folders}


async def _list_folder_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        folder = category_service.normalize_path(str(args.get("folder") or ""))
    except category_service.CategoryError as exc:
        raise ToolError(str(exc)) from exc
    limit = max(1, min(int(args.get("limit") or 50), 200))
    async with ctx.session_factory() as session:
        rows = (
            await session.execute(
                select(File)
                .where(category_service.in_subtree(File.category, folder))
                .order_by(File.document_date.desc().nulls_last(), File.created_at.desc())
                .limit(limit)
            )
        ).scalars().all()
    files = [
        {
            **_display(row),
            "date": row.document_date.isoformat() if row.document_date else None,
            "merchant": row.merchant,
            "total": f"{row.total_amount} {row.currency or ''}".strip()
            if row.total_amount is not None
            else None,
            "status": row.status,
        }
        for row in rows
    ]
    if not files:
        return {"files": [], "note": f"No files in {folder!r} (or below it)."}
    return {"folder": folder, "files": files}


async def _prepare_move(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ids = _file_ids(args)
    try:
        folder = category_service.normalize_path(str(args.get("folder") or ""))
    except category_service.CategoryError as exc:
        raise ToolError(f"folder: {exc}") from exc
    async with ctx.session_factory() as session:
        files = await _load_files(session, ids)
        index = await category_service.load_index(session)
    to_move = [f for f in files if f.category != folder]
    if not to_move:
        raise ToolError(f"Those files are already in {folder!r}; nothing to move.")
    return {
        "file_ids": [str(f.id) for f in to_move],
        "folder": folder,
        "_files": [_display(f) for f in to_move],
        "_new_folder": folder not in index,
    }


async def _move_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ids = _file_ids(args)
    folder = str(args.get("folder") or "")
    moved = []
    async with ctx.session_factory() as session:
        files = await _load_files(session, ids)
        try:
            created = False
            for file_record in files:
                before = file_record.category
                created = await move_to_folder(session, file_record, folder) or created
                moved.append({**_display(file_record), "from": before})
        except category_service.CategoryError as exc:
            await session.rollback()
            raise ToolError(f"folder: {exc}") from exc
        await session.commit()
    reindex_later(ctx.session_factory, [m["id"] for m in moved])
    return {
        "moved": moved,
        "folder": category_service.normalize_path(folder),
        "created_folder": created,
    }


def _summarize_move(args: dict[str, Any]) -> str:
    files = args.get("_files") or [{"name": i} for i in args.get("file_ids", [])]
    folder = args.get("folder", "?")
    new = " (new folder)" if args.get("_new_folder") else ""
    noun = "file" if len(files) == 1 else f"{len(files)} files"
    return f"Move {noun} to {folder}{new}: {_names(files)}"


async def _prepare_delete(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ids = _file_ids(args)
    async with ctx.session_factory() as session:
        files = await _load_files(session, ids)
    return {"file_ids": [str(f.id) for f in files], "_files": [_display(f) for f in files]}


async def _delete_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ids = _file_ids(args)
    deleted = []
    async with ctx.session_factory() as session:
        for file_record in await _load_files(session, ids):
            info = _display(file_record)
            await delete_file_record(session, file_record)
            deleted.append(info)
    return {"deleted": deleted}


def _summarize_delete(args: dict[str, Any]) -> str:
    files = args.get("_files") or [{"name": i} for i in args.get("file_ids", [])]
    noun = "file" if len(files) == 1 else f"{len(files)} files"
    return f"Delete {noun} permanently: {_names(files)}"


async def _folder_contents(session: AsyncSession, folder: str) -> tuple[list[str], list[File]]:
    """(category paths in the subtree, deepest first; files in it)."""
    paths = (
        await session.execute(
            select(Category.path).where(category_service.in_subtree(Category.path, folder))
        )
    ).scalars().all()
    files = (
        await session.execute(
            select(File).where(category_service.in_subtree(File.category, folder))
        )
    ).scalars().all()
    return sorted(paths, key=lambda p: p.count("/"), reverse=True), list(files)


def _folder_args(args: dict[str, Any]) -> tuple[str, str | None, str | None]:
    try:
        folder = category_service.normalize_path(str(args.get("folder") or ""))
    except category_service.CategoryError as exc:
        raise ToolError(f"folder: {exc}") from exc
    action = str(args.get("files") or "").strip().lower() or None
    if action not in (None, "move", "delete"):
        raise ToolError("files must be 'move' or 'delete'")
    move_to = None
    if action == "move":
        try:
            move_to = category_service.normalize_path(str(args.get("move_to") or ""))
        except category_service.CategoryError as exc:
            raise ToolError(f"move_to: {exc}") from exc
        if move_to == folder or move_to.startswith(f"{folder}/"):
            raise ToolError("move_to must be outside the folder that is deleted")
    return folder, action, move_to


async def _prepare_delete_folder(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    folder, action, move_to = _folder_args(args)
    async with ctx.session_factory() as session:
        paths, files = await _folder_contents(session, folder)
        index = await category_service.load_index(session)
    if folder not in paths:
        raise ToolError(f"There is no folder {folder!r}. Use list_folders to see them.")
    if files and action is None:
        raise ToolError(
            f"{folder!r} still holds {len(files)} file(s). Ask the user whether to move "
            "them (and to which folder) or delete them too, then call delete_folder again "
            "with files='move' and move_to, or files='delete'."
        )
    return {
        "folder": folder,
        "files": action if files else None,
        "move_to": move_to if files and action == "move" else None,
        "_subfolders": len(paths) - 1,
        "_file_count": len(files),
        "_files": [_display(f) for f in files[:MAX_FILES_PER_ACTION]],
        "_new_folder": bool(move_to and move_to not in index),
    }


def _remove_empty_tree(directory: Path, root: Path) -> list[str]:
    """Remove empty directories below and including ``directory``; returns what is left."""
    if not directory.is_dir():
        return []
    leftovers = []
    for path in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
        else:
            leftovers.append(path.relative_to(root).as_posix())
    try:
        directory.rmdir()
    except OSError:
        pass
    from app.services import storage

    storage.prune_empty_dirs(directory.parent, root)
    return leftovers


async def _delete_folder(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    folder, action, move_to = _folder_args(args)
    root = get_settings().storage_path
    moved: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []
    async with ctx.session_factory() as session:
        paths, files = await _folder_contents(session, folder)
        if folder not in paths:
            raise ToolError(f"There is no folder {folder!r}")
        if files and action is None:
            raise ToolError(f"{folder!r} still holds {len(files)} file(s); nothing was deleted")
        if action == "move":
            assert move_to is not None
            try:
                for file_record in files:
                    await move_to_folder(session, file_record, move_to)
                    moved.append(_display(file_record))
            except category_service.CategoryError as exc:
                await session.rollback()
                raise ToolError(f"move_to: {exc}") from exc
            await session.commit()
        elif action == "delete":
            for file_record in files:
                deleted.append(_display(file_record))
                await delete_file_record(session, file_record)
        rows = (
            await session.execute(
                select(Category).where(category_service.in_subtree(Category.path, folder))
            )
        ).scalars().all()
        for row in sorted(rows, key=lambda r: r.path.count("/"), reverse=True):
            await session.delete(row)
            await session.flush()
        await session.commit()
    leftovers = await asyncio.to_thread(_remove_empty_tree, root / folder, root)
    if moved:
        reindex_later(ctx.session_factory, [m["id"] for m in moved])
    result: dict[str, Any] = {"deleted_folder": folder, "subfolders_deleted": len(paths) - 1}
    if moved:
        result["moved_files"] = len(moved)
        result["moved_to"] = move_to
    if deleted:
        result["deleted_files"] = len(deleted)
    if leftovers:
        result["left_on_disk"] = leftovers[:20]
    return result


def _summarize_delete_folder(args: dict[str, Any]) -> str:
    folder = args.get("folder", "?")
    subs = int(args.get("_subfolders") or 0)
    count = int(args.get("_file_count") or 0)
    text = f"Delete folder {folder}"
    if subs:
        text += f" and its {subs} subfolder{'s' if subs != 1 else ''}"
    noun = "file" if count == 1 else "files"
    if count and args.get("files") == "delete":
        text += f", and permanently delete its {count} {noun}: {_names(args.get('_files') or [])}"
    elif count and args.get("files") == "move":
        new = " (new folder)" if args.get("_new_folder") else ""
        text += f"; move its {count} {noun} to {args.get('move_to')}{new}"
    else:
        text += " (it is empty)"
    return text


FILE_IDS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Ids of the files (file_id from search_files or list_folder_files).",
}

register(
    Tool(
        name="list_folders",
        description=(
            "The user's folders (categories) for files, with the number of files in "
            "each. Folder paths look like 'bills' or 'bills/restaurant'."
        ),
        parameters=obj({}),
        run=_list_folders,
        label="Looking at your folders…",
    )
)

register(
    Tool(
        name="list_folder_files",
        description=(
            "List the files in a folder (and its subfolders), newest first, with ids, "
            "names, dates and amounts."
        ),
        parameters=obj(
            {
                "folder": {"type": "string", "description": "Folder path, e.g. 'bills'."},
                "limit": {"type": "integer", "description": "Max files (1-200).", "default": 50},
            },
            ["folder"],
        ),
        run=_list_folder_files,
        label="Listing the files…",
    )
)

register(
    Tool(
        name="move_files",
        description=(
            "Move one or more of the user's files to another folder (re-file them). "
            "The folder is created when it doesn't exist yet — prefer an existing "
            "folder from list_folders. Find the file ids with search_files or "
            "list_folder_files first. The user confirms before anything moves."
        ),
        parameters=obj(
            {
                "file_ids": FILE_IDS,
                "folder": {
                    "type": "string",
                    "description": "Target folder path, e.g. 'bills/restaurant'.",
                },
            },
            ["file_ids", "folder"],
        ),
        run=_move_files,
        prepare=_prepare_move,
        confirm=True,
        summarize=_summarize_move,
        label="Moving files…",
    )
)

register(
    Tool(
        name="delete_files",
        description=(
            "Permanently delete one or more of the user's files (the stored file and "
            "its search data). Only when the user asks to delete them. Find the ids "
            "with search_files or list_folder_files first. The user confirms first."
        ),
        parameters=obj({"file_ids": FILE_IDS}, ["file_ids"]),
        run=_delete_files,
        prepare=_prepare_delete,
        confirm=True,
        destructive=True,
        summarize=_summarize_delete,
        label="Deleting files…",
    )
)

register(
    Tool(
        name="delete_folder",
        description=(
            "Delete one of the user's folders (and its subfolders). When it still holds "
            "files, first ask the user what to do with them: move them to another folder "
            "(files='move', move_to=<folder>) or delete them too (files='delete'). The "
            "user confirms before anything happens."
        ),
        parameters=obj(
            {
                "folder": {"type": "string", "description": "Folder path, e.g. 'dnd'."},
                "files": {
                    "type": "string",
                    "enum": ["move", "delete"],
                    "description": "What to do with the files in it (only when it has files).",
                },
                "move_to": {
                    "type": "string",
                    "description": "Target folder when files='move'.",
                },
            },
            ["folder"],
        ),
        run=_delete_folder,
        prepare=_prepare_delete_folder,
        confirm=True,
        destructive=True,
        summarize=_summarize_delete_folder,
        label="Deleting the folder…",
    )
)
