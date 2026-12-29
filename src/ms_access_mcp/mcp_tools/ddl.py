"""MCP DDL + database-admin tools — create/alter/delete table/index/relationship, linked tables, database properties."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from contextvars import ContextVar
from functools import wraps
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
from pydantic import ValidationError

from ..application.database import DatabaseUseCases
from ..models.linked_tables import (
    CreateLinkedTableParams,
    RefreshLinkedTableParams,
    UnlinkTableParams,
    UpsertLinkedTableParams,
)
from ..safety import allowed_dirs_from_env
from ._registry import ADDITIVE, DESTRUCTIVE, OVERWRITE, READ_ONLY, ToolRegistry, networked, register_tools
from ._session_registry import SessionOpenError, registry
from .core import _result_to_dict, to_mcp_result

__all__ = ["register", "_TOOLS"]


class _ToolSession:
    def __init__(self, path: str) -> None:
        self.path = path
        self.stack = ExitStack()
        self.database: DatabaseUseCases | None = None

    def open(self, *, readonly: bool):
        if self.database is None:
            self.database = self.stack.enter_context(
                registry.open_session(
                    self.path, readonly=readonly, allowed_dirs=allowed_dirs_from_env()
                )
            )
        return self.database


_active_session: ContextVar[_ToolSession | None] = ContextVar("ddl_tool_session", default=None)
_CONFIRM_REQUIRED = {
    "create_table", "alter_table", "delete_table", "create_index", "drop_index",
    "create_relationship", "delete_relationship", "set_database_property",
    "create_linked_table", "refresh_linked_table", "unlink_table", "upsert_linked_table",
    "execute_sql_script",
}


def _connected_tool(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(path: str, *args: Any, **kwargs: Any) -> Any:
        confirm = kwargs.get("confirm", args[1] if len(args) > 1 else False)
        if function.__name__ in _CONFIRM_REQUIRED and not confirm:
            return function(path, *args, **kwargs)
        session = _ToolSession(path)
        token = _active_session.set(session)
        try:
            return function(path, *args, **kwargs)
        except SessionOpenError as exc:
            return to_mcp_result(_result_to_dict(exc.result))
        finally:
            _active_session.reset(token)
            session.stack.close()

    return wrapped


def _new_db(readonly: bool = True) -> DatabaseUseCases:
    """Return this tool call's opened database session when one is active."""
    session = _active_session.get()
    if session is not None:
        return session.open(readonly=readonly)
    return registry.track(DatabaseUseCases(readonly=readonly, allowed_dirs=allowed_dirs_from_env()))


# =============================================================================
# DDL Tools (wrapping existing use cases at application/database.py:573-782)
# =============================================================================


def create_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Create a new table in the database.

    Args:
        params: Table definition. ``columns`` is a list of column dicts (or a
            name/type mapping); ``primary_key`` is an optional ordered list of
            column names. Column dicts may also set ``primary_key: true``.
    """
    p = params or {}
    table = p.get("table", "")
    columns = p.get("columns", {})
    primary_key = p.get("primary_key")
    uc = _new_db(readonly=False)
    result = uc.create_table(
        table_name=table,
        columns=columns,
        confirm=confirm,
        primary_key=primary_key,
    )
    return to_mcp_result(_result_to_dict(result))


def alter_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Alter a table (add or drop a column)."""
    p = params or {}
    table = p.get("table", "")
    action = p.get("action", "")
    column = p.get("column")
    sql_type = p.get("type")
    uc = _new_db(readonly=False)
    result = uc.alter_table(table_name=table, action=action, column_name=column, sql_type=sql_type, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def delete_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Delete a table from the database."""
    p = params or {}
    table = p.get("table", "")
    uc = _new_db(readonly=False)
    result = uc.delete_table(table_name=table, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def create_index(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Create an index on a table."""
    p = params or {}
    table = p.get("table", "")
    index = p.get("index", "")
    columns = p.get("columns", [])
    unique = p.get("unique", False)
    uc = _new_db(readonly=False)
    result = uc.create_index(table_name=table, index_name=index, columns=columns, unique=unique, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def drop_index(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Drop an index from a table."""
    p = params or {}
    table = p.get("table", "")
    index = p.get("index", "")
    uc = _new_db(readonly=False)
    result = uc.drop_index(table_name=table, index_name=index, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def create_relationship(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Create a relationship between two tables."""
    p = params or {}
    name = p.get("name", "")
    source_table = p.get("source_table", "")
    source_column = p.get("source_column", "")
    dest_table = p.get("dest_table", "")
    dest_column = p.get("dest_column", "")
    uc = _new_db(readonly=False)
    result = uc.create_relationship(
        relationship_name=name,
        source_table=source_table,
        source_column=source_column,
        dest_table=dest_table,
        dest_column=dest_column,
        confirm=confirm,
    )
    return to_mcp_result(_result_to_dict(result))


def delete_relationship(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Delete a relationship from the database."""
    p = params or {}
    name = p.get("name", "")
    uc = _new_db(readonly=False)
    result = uc.delete_relationship(relationship_name=name, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Linked Table Tools (thin wrappers for DAO backend)
# =============================================================================


def create_linked_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Create a linked (attached) table (DAO backend required).

    Note:
        Credentials resolve server-side from named profiles. If the connection
        fails with an auth error, ask the user to run
        ``ms-access-mcp credentials profile set --name <name>`` — never
        request or transmit the connection string.
    """
    try:
        parsed = CreateLinkedTableParams.model_validate(params or {})
    except ValidationError as e:
        return to_mcp_result({"success": False, "error": f"Invalid params: {e}"})
    uc = _new_db(readonly=False)
    result = uc.create_linked_table(
        name=parsed.name,
        source_table=parsed.source_table,
        connect_string=parsed.connect_string or None,
        connect_ref=parsed.connect_ref or None,
        connection_name=parsed.connection_name,
        confirm=confirm,
    )
    return to_mcp_result(_result_to_dict(result))


def refresh_linked_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Re-authenticate a linked table with an optional new connection string.

    Note:
        Credentials resolve server-side from named profiles. If the connection
        fails with an auth error, ask the user to run
        ``ms-access-mcp credentials profile set --name <name>`` — never
        request or transmit the connection string.
    """
    try:
        parsed = RefreshLinkedTableParams.model_validate(params or {})
    except ValidationError as e:
        return to_mcp_result({"success": False, "error": f"Invalid params: {e}"})
    uc = _new_db(readonly=False)
    result = uc.refresh_linked_table(
        name=parsed.name,
        connect_string=parsed.connect_string or None,
        connect_ref=parsed.connect_ref or None,
        connection_name=parsed.connection_name,
        confirm=confirm,
    )
    return to_mcp_result(_result_to_dict(result))


def unlink_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Remove a linked table without deleting the remote source table."""
    try:
        parsed = UnlinkTableParams.model_validate(params or {})
    except ValidationError as e:
        return to_mcp_result({"success": False, "error": f"Invalid params: {e}"})
    uc = _new_db(readonly=False)
    result = uc.unlink_table(name=parsed.name, connection_name=parsed.connection_name, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def upsert_linked_table(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Recreate a linked table preserving hidden attributes (DAO backend required).

    Note:
        Credentials resolve server-side from named profiles. If the connection
        fails with an auth error, ask the user to run
        ``ms-access-mcp credentials profile set --name <name>`` — never
        request or transmit the connection string.
    """
    try:
        parsed = UpsertLinkedTableParams.model_validate(params or {})
    except ValidationError as e:
        return to_mcp_result({"success": False, "error": f"Invalid params: {e}"})
    uc = _new_db(readonly=False)
    result = uc.upsert_linked_table(
        name=parsed.name,
        source_table=parsed.source_table,
        connect_string=parsed.connect_string or None,
        connect_ref=parsed.connect_ref or None,
        connection_name=parsed.connection_name,
        confirm=confirm,
    )
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Admin Tools
# =============================================================================


def create_access_database(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Create a blank Access database at the target path (destructive). Requires confirm=True.

    Args:
        path: Absolute path for the new database (used as target if params.path not set).
        params: Optional dict that may contain ``path`` (override target) and ``format``.
            ``format`` must be ``"accdb"`` (default, ACE/.accdb) or ``"mdb"`` (Jet 4,
            Access 2000-2003). Example: ``params={"format": "mdb"}``.
        confirm: Must be True to execute.
    """
    p = params or {}
    target_path = p.get("path", path)
    file_format = p.get("format", "accdb")
    if file_format not in ("accdb", "mdb"):
        return to_mcp_result({"success": False, "error": 'format must be "accdb" or "mdb"'})
    uc = _new_db(readonly=False)
    result = uc.create_access_database(path=target_path, confirm=confirm, format=file_format)
    return to_mcp_result(_result_to_dict(result))


def get_database_properties(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Get database properties."""
    p = params or {}
    connection_name = p.get("connection_name", "default")
    uc = _new_db(readonly=True)
    result = uc.get_database_properties(connection_name=connection_name)
    return to_mcp_result(_result_to_dict(result))


def set_database_property(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Set a database property."""
    p = params or {}
    name = p.get("name", "")
    value = p.get("value", "")
    connection_name = p.get("connection_name", "default")
    uc = _new_db(readonly=False)
    result = uc.set_database_property(name=name, value=value, connection_name=connection_name, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def get_object_metadata(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Get metadata for a database object (table, query, etc.)."""
    p = params or {}
    object_name = p.get("object_name", "")
    connection_name = p.get("connection_name", "default")
    uc = _new_db(readonly=True)
    result = uc.get_object_metadata(object_name=object_name, connection_name=connection_name)
    return to_mcp_result(_result_to_dict(result))


def is_connected(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Check that the database at path can be opened (stateless probe per call)."""
    p = params or {}
    connection_name = p.get("connection_name", "default")
    uc = _new_db(readonly=True)
    result = uc.is_connected(connection_name=connection_name)
    return to_mcp_result(_result_to_dict(result))


def execute_sql_script(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Execute a SQL script containing multiple statements.

    Parses the script and executes each statement. Returns a summary
    of results including success status and any errors.
    Requires confirm=True and write-enabled policy.
    """
    p = params or {}
    sql = p.get("sql", "")
    connection_name = p.get("connection_name", "default")

    if not sql:
        return to_mcp_result({"success": False, "error": "sql parameter is required"})

    uc = _new_db(readonly=False)
    result = uc.execute_sql_script(sql, connection_name=connection_name, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Registry
# =============================================================================

_TOOLS: ToolRegistry = {
    # DDL
    "create_table": (
        create_table,
        "Create a new table in the database.",
        ADDITIVE,
    ),
    "alter_table": (
        alter_table,
        "Alter a table (add or drop a column).",
        DESTRUCTIVE,
    ),
    "delete_table": (
        delete_table,
        "Delete a table from the database.",
        DESTRUCTIVE,
    ),
    "create_index": (
        create_index,
        "Create an index on a table.",
        ADDITIVE,
    ),
    "drop_index": (
        drop_index,
        "Drop an index from a table.",
        DESTRUCTIVE,
    ),
    "create_relationship": (
        create_relationship,
        "Create a relationship between two tables.",
        ADDITIVE,
    ),
    "delete_relationship": (
        delete_relationship,
        "Delete a relationship from the database.",
        DESTRUCTIVE,
    ),
    # Linked tables
    "create_linked_table": (
        create_linked_table,
        "Create a linked (attached) table. Requires DAO backend.",
        networked(ADDITIVE),
    ),
    "refresh_linked_table": (
        refresh_linked_table,
        "Re-authenticate a linked table with an optional new connection string.",
        networked(OVERWRITE),
    ),
    "unlink_table": (
        unlink_table,
        "Remove a linked table without deleting the remote source table.",
        DESTRUCTIVE,
    ),
    "upsert_linked_table": (
        upsert_linked_table,
        "Recreate a linked table preserving hidden attributes. Requires DAO backend.",
        networked(OVERWRITE),
    ),
    # Admin
    "create_access_database": (
        create_access_database,
        "Create a blank Access database at the target path. Requires confirm=True.",
        ADDITIVE,
    ),
    "get_database_properties": (
        get_database_properties,
        "Get database properties.",
        READ_ONLY,
    ),
    "set_database_property": (
        set_database_property,
        "Set a database property. Requires confirm=True.",
        OVERWRITE,
    ),
    "get_object_metadata": (
        get_object_metadata,
        "Get metadata for a database object (table, query, etc.).",
        READ_ONLY,
    ),
    "is_connected": (
        is_connected,
        "Check that the database at path can be opened. Stateless probe per call.",
        READ_ONLY,
    ),
    # Script execution
    "execute_sql_script": (
        execute_sql_script,
        "Execute a SQL script containing multiple statements. Requires confirm=True.",
        DESTRUCTIVE,
    ),
}

for _tool_name, (_tool, _description, _annotations) in tuple(_TOOLS.items()):
    if _tool_name == "create_access_database":
        continue
    _wrapped_tool = _connected_tool(_tool)
    _TOOLS[_tool_name] = (_wrapped_tool, _description, _annotations)
    globals()[_tool.__name__] = _wrapped_tool


def register(mcp: MCPServer) -> None:
    """Register all DDL and admin tools with the MCPServer instance."""
    register_tools(mcp, _TOOLS)
