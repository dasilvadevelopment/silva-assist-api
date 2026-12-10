"""Folder browsing for the Files tab.

Folders are derived from the files' ``stored_path`` values — which are
exactly the files on disk — so the app shows the real folder structure
(``bills`` → ``restaurant`` → ``bangalore`` → files), never a parallel
idea of it. The category tree only adds labels: whether a folder is a
category, subcategory, city level or the inbox, and its description.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.services.categories import INBOX_DIR, CategoryIndex


@dataclass
class Folder:
    name: str
    path: str
    kind: str
    label: str
    description: str | None
    file_count: int


@dataclass
class Listing:
    folders: list[Folder] = field(default_factory=list)
    #: stored_paths of the files directly in the folder.
    files: list[str] = field(default_factory=list)


def normalize_folder(path: str | None) -> str:
    """``"/bills/restaurant/"`` → ``"bills/restaurant"``; root is ``""``."""
    return "/".join(part for part in (path or "").replace("\\", "/").split("/") if part)


def folder_kind(path: str, index: CategoryIndex) -> str:
    if path == INBOX_DIR:
        return "inbox"
    info = index.get(path)
    if info is not None:
        return "category" if info.parent is None else "subcategory"
    parent = path.rsplit("/", 1)[0] if "/" in path else None
    if parent is not None and parent in index and index.uses_location(parent):
        return "city"
    return "folder"


def list_folder(
    folder: str, files: Iterable[tuple[str, str | None]], index: CategoryIndex
) -> Listing:
    """Subfolders and direct files of ``folder``.

    ``files`` are ``(stored_path, location_city)`` pairs for all files.
    """
    prefix = f"{folder}/" if folder else ""
    counts: Counter[str] = Counter()
    cities: dict[str, Counter[str]] = defaultdict(Counter)
    listing = Listing()

    for stored_path, city in files:
        if not stored_path.startswith(prefix):
            continue
        rest = stored_path[len(prefix) :]
        if "/" not in rest:
            listing.files.append(stored_path)
            continue
        name = rest.split("/", 1)[0]
        counts[name] += 1
        if city:
            cities[name][city] += 1

    for name, count in counts.items():
        path = f"{prefix}{name}"
        kind = folder_kind(path, index)
        info = index.get(path)
        label = name
        if kind == "inbox":
            label = "Inbox"
        elif kind == "city" and cities[name]:
            # The original spelling ("Den Haag"), not the slug.
            label = cities[name].most_common(1)[0][0]
        listing.folders.append(
            Folder(
                name=name,
                path=path,
                kind=kind,
                label=label,
                description=info.description if info else None,
                file_count=count,
            )
        )

    # Categories first (alphabetical), the inbox last.
    listing.folders.sort(key=lambda f: (f.kind == "inbox", f.label.lower()))
    return listing


def breadcrumbs(folder: str) -> list[tuple[str, str]]:
    """``(name, path)`` for every level of ``folder``."""
    parts = folder.split("/") if folder else []
    return [(part, "/".join(parts[: i + 1])) for i, part in enumerate(parts)]
