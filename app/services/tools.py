"""The tools Silva's model can call, and how they are described to it.

A tool is a JSON-schema'd function. Read-only tools (search, list) run as
soon as the model calls them. Tools that create, change or delete
something have ``confirm=True``: they never run directly — the call is
stored as a pending action and the app asks the user first (see
``app.services.actions``).

The tools themselves live with their features (``memory``, ``web``,
``file_tools``, ``planner``, ...) and register here with :func:`register`;
:func:`load_all` imports those modules once.
"""

from __future__ import annotations

import importlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class ToolError(Exception):
    """A tool could not do what was asked; the message goes back to the model."""


@dataclass
class TurnState:
    """What the tools of one answer collected for the app."""

    #: File search hits and web results, sent as the final ``sources`` event.
    sources: list[dict[str, Any]] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def add_source(self, source: dict[str, Any]) -> None:
        key = str(source.get("file_id") or source.get("url") or source)
        if key not in self._seen:
            self._seen.add(key)
            self.sources.append(source)


@dataclass
class ToolContext:
    session_factory: async_sessionmaker[AsyncSession]
    chat_id: uuid.UUID | None = None
    state: TurnState = field(default_factory=TurnState)


ToolRun = Callable[[ToolContext, dict[str, Any]], Awaitable[Any]]


@dataclass
class Tool:
    name: str
    description: str
    #: JSON schema of the arguments (an ``object``).
    parameters: dict[str, Any]
    run: ToolRun
    #: Creates/changes/deletes something. Only *destructive* tools ask
    #: for the user's OK by default (CONFIRM_ONLY_DELETES); set it to false
    #: to confirm every change again.
    confirm: bool = False
    #: Deletes something: always shown as a confirmation card first.
    destructive: bool = False
    #: Card text for a confirmation, e.g. "Add todo: pay rent (due Fri 12 Dec)".
    summarize: Callable[[dict[str, Any]], str] | None = None
    #: Status line while it runs, e.g. "Searching your files…".
    label: str = ""
    #: Offered to the model only while this returns true (e.g. CalDAV set up).
    available: Callable[[], bool] | None = None
    #: For confirm tools: check the call and add display details before the
    #: card is shown (e.g. the real filenames). Returns the args to store;
    #: raising ToolError sends the problem back to the model instead of
    #: showing a card. Keys starting with "_" are display-only.
    prepare: Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None

    def needs_confirmation(self) -> bool:
        from app.core.config import get_settings

        if self.destructive:
            return True
        return self.confirm and not get_settings().confirm_only_deletes

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def describe(self, args: dict[str, Any]) -> str:
        if self.summarize is not None:
            try:
                return self.summarize(args)
            except Exception:  # noqa: BLE001 — a summary must never break the turn
                pass
        return f"{self.name} {json.dumps(args, ensure_ascii=False)}"


_REGISTRY: dict[str, Tool] = {}

#: Modules that define tools; imported once by :func:`load_all`.
TOOL_MODULES = (
    "app.services.file_tools",
    "app.services.memory",
    "app.services.web",
    "app.services.planner",
    "app.services.insights",
    "app.services.nutrition",
    "app.services.training",
    "app.services.mail",
    "app.services.body",
)
_loaded = False


def register(tool: Tool) -> Tool:
    _REGISTRY[tool.name] = tool
    return tool


def load_all() -> None:
    global _loaded
    if not _loaded:
        for module in TOOL_MODULES:
            importlib.import_module(module)
        _loaded = True


def get(name: str) -> Tool | None:
    load_all()
    return _REGISTRY.get(name)


def all_tools() -> list[Tool]:
    load_all()
    return list(_REGISTRY.values())


def schemas() -> list[dict[str, Any]]:
    """Schemas of the tools the model may call right now."""
    return [
        tool.schema()
        for tool in all_tools()
        if tool.available is None or tool.available()
    ]


def obj(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """Shorthand for an ``object`` argument schema."""
    return {"type": "object", "properties": properties, "required": required or []}
