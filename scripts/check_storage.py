"""Compare STORAGE_ROOT on disk against the `files` table.

Reports two kinds of inconsistency:

* **orphan files** — present on disk but no DB row references them
  (typically left behind when the database was truncated/recreated);
* **missing files** — a DB row whose ``stored_path`` no longer exists
  (the file was deleted outside the API).

Usage (from the project root):

    uv run python -m scripts.check_storage
    uv run python -m scripts.check_storage --delete-orphans

``--delete-orphans`` removes the orphan files from disk and prunes the
directories left empty. DB rows with missing files are only reported —
delete them via the API (DELETE /api/files/{id}) so chunks and embeddings
are cleaned up too.
"""

import argparse
import asyncio
import os
import sys
from pathlib import Path

from sqlalchemy import select

# Allow `python scripts/check_storage.py` as well as `python -m scripts.check_storage`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings
from app.core.database import async_session_factory
from app.models.files import File


def disk_files(root: Path) -> set[str]:
    """All files under ``root`` as root-relative posix paths."""
    files: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath, name)
            files.add(path.relative_to(root).as_posix())
    return files


async def db_paths() -> dict[str, tuple[str, str]]:
    """Map stored_path -> (id, status) for every row in the files table."""
    async with async_session_factory() as session:
        rows = (
            await session.execute(select(File.id, File.stored_path, File.status))
        ).all()
    return {stored: (str(file_id), status) for file_id, stored, status in rows}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--delete-orphans",
        action="store_true",
        help="delete files on disk that have no DB row (and prune empty dirs)",
    )
    args = parser.parse_args()

    settings = get_settings()
    root = settings.storage_path.resolve()
    print(f"storage root : {root}")
    print(f"database     : {settings.database_url}")

    if not root.exists():
        print("storage root does not exist; nothing to check.")
        return 0

    on_disk = disk_files(root)
    in_db = await db_paths()

    orphans = sorted(on_disk - set(in_db))
    missing = sorted(set(in_db) - on_disk)

    print(f"\nfiles on disk: {len(on_disk)}   rows in db: {len(in_db)}")

    if orphans:
        print(f"\n{len(orphans)} orphan file(s) on disk (no DB row):")
        for rel in orphans:
            size = (root / rel).stat().st_size
            print(f"  {rel}  ({size:,} bytes)")
    if missing:
        print(f"\n{len(missing)} DB row(s) with a missing file on disk:")
        for rel in missing:
            file_id, status = in_db[rel]
            print(f"  {rel}  (id={file_id}, status={status})")
    if not orphans and not missing:
        print("\ndisk and database are consistent.")

    deleted = 0
    if orphans and args.delete_orphans:
        for rel in orphans:
            path = root / rel
            path.unlink()
            deleted += 1
        # Prune directories left empty, deepest first, never the root itself.
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            if not dirnames and not filenames:
                os.rmdir(dirpath)
        print(f"\ndeleted {deleted} orphan file(s).")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))