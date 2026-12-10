"""Category tree endpoints (/api/categories).

Categories form a tree of up to five levels (``bills`` →
``bills/work`` → ``bills/work/restaurant``) that
drives the classifier and the folder layout on disk. Nodes are addressed
by their path; every change that affects where files live (rename, move,
``use_location``, deleting a subcategory) moves those files on disk in
the same request.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.files import CategoryCreate, CategoryNode, CategoryPatch
from app.services import categories as category_service

router = APIRouter(prefix="/api/categories", tags=["categories"])


def _http_error(exc: category_service.CategoryError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


async def _node(session: AsyncSession, path: str) -> CategoryNode:
    """The subtree rooted at ``path``, with file counts."""
    stack = list(await _tree(session))
    while stack:
        node = stack.pop()
        if node.path == path:
            return node
        stack.extend(node.children)
    raise HTTPException(status_code=404, detail=f"Category {path!r} does not exist")


async def _tree(session: AsyncSession) -> list[CategoryNode]:
    index = await category_service.load_index(session)
    counts = await category_service.file_counts(session)

    def node(info: category_service.CategoryInfo) -> CategoryNode:
        children = [node(child) for child in index.children(info.path)]
        own = counts.get(info.path, 0)
        return CategoryNode(
            name=info.name,
            path=info.path,
            description=info.description,
            use_location=index.uses_location(info.path),
            file_count=own,
            total_count=own + sum(child.total_count for child in children),
            children=children,
        )

    return [node(top) for top in index.top_level()]


@router.get("", response_model=list[CategoryNode])
async def list_categories(session: AsyncSession = Depends(get_db)) -> list[CategoryNode]:
    """The category tree: top-level categories with their subcategories."""
    return await _tree(session)


@router.post("", response_model=CategoryNode, status_code=201)
async def create_category(
    body: CategoryCreate, session: AsyncSession = Depends(get_db)
) -> CategoryNode:
    """Create a top-level category, or a subcategory under ``parent``
    (up to five levels deep)."""
    try:
        row = await category_service.create_category(
            session, body.name, body.parent, body.description, body.use_location
        )
    except category_service.CategoryError as exc:
        raise _http_error(exc) from exc
    return await _node(session, row.path)


@router.patch("/{path:path}", response_model=CategoryNode)
async def patch_category(
    path: str,
    patch: CategoryPatch,
    session: AsyncSession = Depends(get_db),
) -> CategoryNode:
    """Rename, move, re-describe a node or change its ``use_location``.

    Files of the node (and its subcategories) are moved on disk to match.
    Returns the node under its (possibly new) path.
    """
    fields = patch.model_fields_set
    if not fields:
        raise HTTPException(
            status_code=422,
            detail="Nothing to update: provide name, parent, description and/or use_location",
        )
    try:
        row, _moved = await category_service.update_category(
            session,
            path,
            name=patch.name,
            parent=patch.parent if "parent" in fields else category_service.UNSET,
            description=patch.description,
            use_location=patch.use_location,
        )
    except category_service.CategoryError as exc:
        raise _http_error(exc) from exc
    return await _node(session, row.path)


@router.delete("/{path:path}", status_code=204)
async def delete_category(path: str, session: AsyncSession = Depends(get_db)) -> None:
    """Delete a node.

    A subcategory's files move up into the parent category. A top-level
    category is refused (409) while it has subcategories or files.
    """
    try:
        await category_service.delete_category(session, path)
    except category_service.CategoryError as exc:
        raise _http_error(exc) from exc
