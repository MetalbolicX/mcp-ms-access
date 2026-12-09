"""Shared MCP tool-registration helper.

Every profile module declares a ``_TOOLS`` dispatch table and a public
``register(mcp)`` entry point (called dynamically by ``server.build_server``).
The registration loop lives here exactly once so the 7 modules cannot drift.

Each entry also carries a ``ToolAnnotations`` classification (spec S2/S3). The
four presets below are the whole vocabulary: label a tool by the *worst* behavior
reachable on any argument path or side effect (spec S4), and only mark a tool
open world when it reaches another server (spec S5).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeAlias

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

ToolFn: TypeAlias = Callable[..., Any]
ToolRegistry: TypeAlias = dict[str, tuple[ToolFn, str, ToolAnnotations]]

# Reads only: no database, filesystem or object state changes.
READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

# Creates something new without overwriting or deleting (insert, create, compile).
ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)

# Replaces existing state; repeating the identical call converges.
OVERWRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)

# Deletes or drops state, runs arbitrary SQL or user code, or prunes backups.
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


def networked(preset: ToolAnnotations) -> ToolAnnotations:
    """Return ``preset`` with ``open_world_hint=True`` for tools reaching another server."""
    return preset.model_copy(update={"open_world_hint": True})


#: Words rendered in full uppercase by :func:`derive_title` (spec S3). Every entry is an
#: initialism that actually occurs in a registered tool name: ``execute_raw_sql``,
#: ``set_vba_code``, ``versioning_export_schema_ddl``, ``get_er_diagram`` and
#: ``maintenance_repair_with_access_cli``. Clippings such as ``dev`` are not initialisms
#: and stay capitalized ("Maintenance Dev Copy Status").
ACRONYMS: frozenset[str] = frozenset({"SQL", "VBA", "DDL", "ER", "CLI"})


def derive_title(name: str) -> str:
    """Return the display title for *name*: split on ``_``, capitalize, uppercase acronyms.

    The rule is the whole vocabulary (spec S3): there is no per-tool override table, and
    tool names themselves are unchanged - only the published ``title`` is derived.

    Args:
        name: Registered tool or prompt name, for example ``execute_raw_sql``.

    Returns:
        The derived title, for example ``"Execute Raw SQL"``.
    """
    return " ".join(word.upper() if word.upper() in ACRONYMS else word.capitalize() for word in name.split("_"))


def register_tools(mcp: MCPServer, tools: ToolRegistry) -> None:
    """Register every (name -> (fn, description, annotations)) entry with the MCPServer instance."""
    for name, (fn, description, classification) in tools.items():
        mcp.add_tool(
            fn,
            name=name,
            title=derive_title(name),
            description=description,
            annotations=classification,
        )
