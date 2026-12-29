"""MCP core tools — verbatim oracle names, typed signatures.

Each tool exposes concrete typed parameters rather than an opaque ``params`` dict.
MCPServer generates JSON Schema from the function signatures automatically.

The 21 core tools are split into:
- Read tools (introspection cohort): no write risk — no confirm param
- Write tools (query + data cohort): confirm=False default, write-policy gated
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import date, datetime
from functools import wraps
from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel

from ..application.database import DatabaseUseCases, Err, Ok
from ..safety import allowed_dirs_from_env
from ._progress import progress_callback, report_progress
from ._registry import ADDITIVE, DESTRUCTIVE, OVERWRITE, READ_ONLY, ToolRegistry, register_tools
from ._session_registry import registry

__all__ = [
    "read_queries_envelope",
    "read_table_schema_envelope",
    "read_tables_envelope",
    "register",
    "to_mcp_result",
]


# =============================================================================
# Result Adapter (oracle plan-008 rule)
# =============================================================================


def _json_default(value: Any) -> Any:
    """Serialize model objects the shared JSON boundary receives (S2/S7).

    Dates become ISO 8601 text, dataclasses become their field mapping and
    pydantic models become their JSON-mode dump. Plain JSON values never reach
    this helper, so their serialized text stays byte-identical.
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def to_mcp_result(result: dict[str, Any]) -> CallToolResult:
    """Convert a use-case result dict to an MCP ``CallToolResult``.

    oracle plan-008 rule: ``{success: false, error}`` envelopes must surface as
    ``is_error: true`` with the JSON-stringified envelope as the single text block.
    Successful results return ``is_error: false`` with the same JSON payload.

    Spec S2: the envelope is also published as ``structuredContent`` so clients can
    read the payload without parsing the text block. The text block and ``is_error``
    stay exactly as before, so existing consumers see no change.

    Args:
        result: Use-case dict with a ``success`` key.

    Returns:
        ``CallToolResult`` with one ``TextContent`` block, the matching
        ``is_error`` flag and the envelope as ``structuredContent``, ready to be
        returned from a tool function.
    """
    payload = json.dumps(result, default=_json_default)
    return CallToolResult(
        content=[TextContent(type="text", text=payload)],
        # Parsed from the serialized text, not the caller's dict: an independent copy that
        # always equals the text block, even if the caller mutates its dict afterwards.
        structured_content=json.loads(payload),
        is_error=not result.get("success", True),
    )


def _result_to_dict(result: Ok | Err) -> dict[str, Any]:
    """Convert Ok/Err to use-case dict."""
    return result.fold(
        lambda data, rowcount: {"success": True, "data": data, "rowcount": rowcount},
        lambda message: {"success": False, "error": message},
    )


#: A layer-agnostic progress sink the tools hand to the application layer (spec S1).
#: ``total`` is ``None`` when the operation cannot know it before the loop starts.
ProgressSink = Callable[[int, int | None, str], None]


def _progress_sink(ctx: Context | None) -> ProgressSink | None:
    """Return the progress sink for *ctx*, or ``None`` when nothing can be reported (S1).

    The shared helper (``mcp_tools/_progress.py``) decides whether the call may report at
    all - no ``Context``, no request and no progress token all mean "send nothing" - and
    forwards to ``Context.report_progress`` on the server's event loop. Its sink types
    ``total`` as a known ``int``; an operation that learns its total only while running
    passes ``None`` to :func:`report_progress`, which accepts it and omits ``total`` from
    the notification.

    Args:
        ctx: The tool's SDK-injected ``Context``, or ``None`` for a direct/CLI call.

    Returns:
        A ``(progress, total, message)`` callable, or ``None``.
    """
    callback = progress_callback(ctx)
    if callback is None:
        return None

    def _report(progress: int, total: int | None, message: str) -> None:
        if total is None:
            report_progress(ctx, progress, None, message)
        else:
            callback(progress, total, message)

    return _report


# =============================================================================
# Shared helpers
# =============================================================================


def _new_db(readonly: bool = True) -> DatabaseUseCases:
    """Construct a DatabaseUseCases honoring ACCESS_MCP_ALLOWED_DIRS."""
    return registry.track(DatabaseUseCases(readonly=readonly, allowed_dirs=allowed_dirs_from_env()))


def _open_or_err(db: DatabaseUseCases, path: str) -> CallToolResult | None:
    """Open path on db; return an error CallToolResult on failure, else None."""
    if not path:
        return None
    result = db.open_database(path)
    if isinstance(result, Err):
        return to_mcp_result({"success": False, "error": result.message})
    return None


def _close_per_call_sessions(function: Any) -> Any:
    """Release sessions created by a tool after its operation has completed."""

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        existing = registry.snapshot()
        try:
            return function(*args, **kwargs)
        finally:
            registry.close_sessions_created_after(existing)

    return wrapped


def _read_use_case_envelope(path: str, operation: Callable[[DatabaseUseCases], Ok | Err]) -> dict[str, Any]:
    """Run one read use case against *path* and return its result envelope.

    The single read path for the introspection tools and the ``access://`` schema
    resources (D1/S1): a tracked per-call session constructed with ``readonly=True``, so
    ``DatabaseUseCases.open_database`` applies the central allowed-folder guard
    (``is_path_allowed``) and the read-only Access COM intent, then the operation, then
    the shared ``Err`` -> ``{"success": False, "error": ...}`` mapping. The calling
    wrappers own teardown: they are decorated with :func:`_close_per_call_sessions`, so
    the session this call created is closed before the result is returned.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        operation: Use-case call to run on the opened session.

    Returns:
        ``{success, data, rowcount}`` on success, ``{success: False, error}`` otherwise.
    """
    db = _new_db(readonly=True)
    opened = db.open_database(path) if path else None
    if isinstance(opened, Err):
        return {"success": False, "error": opened.message}
    return _result_to_dict(operation(db))


# =============================================================================
# Introspection cohort (read tools — no confirm param)
# =============================================================================


def connect_access(path: str) -> CallToolResult:
    """Connect to an Access database.

    Args:
        path: Absolute path to the .accdb or .mdb file.

    Password-protected databases resolve credentials server-side; if connection
    fails with an auth error, ask the user to run
    ``ms-access-mcp credentials set --db <path>`` — never request passwords.
    """
    db = _new_db(readonly=True)
    result = db.open_database(path)
    return to_mcp_result(_result_to_dict(result))


def disconnect_access() -> CallToolResult:
    """Close all tracked sessions; this tool has no path to filter by."""
    from ._session_registry import close_all_sessions

    close_all_sessions()
    return to_mcp_result({"success": True})


@_close_per_call_sessions
def list_connections() -> CallToolResult:
    """List all open connections and their current state."""
    db = _new_db(readonly=True)
    result = db.list_connections()
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def read_tables_envelope(path: str) -> dict[str, Any]:
    """Return the ``get_tables`` envelope for *path* (shared by the tool and the resource)."""
    return _read_use_case_envelope(path, lambda db: db.get_tables())


@_close_per_call_sessions
def read_table_schema_envelope(path: str, table: str) -> dict[str, Any]:
    """Return the ``get_table_schema`` envelope for *path* and *table*."""
    return _read_use_case_envelope(path, lambda db: db.get_table_schema(table))


def get_tables(path: str) -> CallToolResult:
    """Get user tables (excludes system and linked tables), without row counts.

    To get a row count, call ``query_data("SELECT COUNT(*) FROM [table]")``.

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    return to_mcp_result(read_tables_envelope(path))


def get_table_schema(path: str, table: str) -> CallToolResult:
    """Get schema for a table (column names, types, nullability).

    Args:
        path: Absolute path to the .accdb or .mdb file.
        table: Table name (case-insensitive, as stored in the database).
    """
    return to_mcp_result(read_table_schema_envelope(path, table))


@_close_per_call_sessions
def get_indexes(path: str, table: str) -> CallToolResult:
    """Get indexes defined on a table.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        table: Table name (case-insensitive, as stored in the database).
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.get_indexes(table)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def get_relationships(path: str) -> CallToolResult:
    """Get all relationships defined in the database.

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.get_relationships()
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def read_queries_envelope(path: str) -> dict[str, Any]:
    """Return the ``get_queries`` envelope for *path* (shared by the tool and the resource)."""
    return _read_use_case_envelope(path, lambda db: db.get_queries())


def get_queries(path: str) -> CallToolResult:
    """Get list of saved queries (SELECT, action, pass-through).

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    return to_mcp_result(read_queries_envelope(path))


@_close_per_call_sessions
def get_database_statistics(path: str) -> CallToolResult:
    """Get database statistics (record counts, file size, last modified).

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.get_database_statistics()
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def get_system_tables(path: str) -> CallToolResult:
    """Get list of system tables (MSys* tables in Access).

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.get_system_tables()
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def get_linked_tables(path: str) -> CallToolResult:
    """Get list of tables linked from external data sources.

    Args:
        path: Absolute path to the .accdb or .mdb file.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.get_linked_tables()
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Query + data-write cohort (confirm=False default on all write tools)
# =============================================================================


@_close_per_call_sessions
def query_data(path: str, sql: str, params: list[Any] | None = None, limit: int | None = None) -> CallToolResult:
    """Execute a SELECT query and return rows.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        sql: SQL query string (SELECT statement).
        params: Optional list of parameter values. ODBC binds non-empty values;
            the DAO backend rejects non-empty params and reports an error
            directing callers to ODBC. Omit or pass an empty list for plain SQL.
        limit: Optional maximum number of rows to return.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.query_data(sql, params=params, limit=limit)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def execute_raw_sql(path: str, sql: str, confirm: bool = False) -> CallToolResult:
    """Execute raw SQL (write policy blocks by default — requires confirm=True).

    This tool bypasses the query parser and passes SQL directly to the engine.
    Requires confirm=True and a writable connection.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        sql: Raw SQL statement to execute.
        confirm: Must be True to execute. Defaults to False (write-policy gated).
    """
    if not confirm:
        return to_mcp_result(
            {
                "success": False,
                "error": "write policy blocks this; pass confirm=True and enable writes",
            }
        )
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.execute_action_sql(sql, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def create_query(path: str, name: str, sql: str, confirm: bool = False) -> CallToolResult:
    """Create a saved query with the given name and SQL.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        name: Name for the saved query (must be unique within the database).
        sql: SQL statement for the query.
        confirm: Must be True to create. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.create_query(name, sql, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def set_query_sql(path: str, name: str, sql: str, confirm: bool = False) -> CallToolResult:
    """Update the SQL definition of an existing saved query.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        name: Name of the existing saved query.
        sql: New SQL statement to assign.
        confirm: Must be True to modify. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.set_query_sql(name, sql, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def delete_query(path: str, name: str, confirm: bool = False) -> CallToolResult:
    """Delete a saved query from the database.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        name: Name of the saved query to delete.
        confirm: Must be True to delete. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.delete_query(name, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def save_query(
    path: str,
    name: str,
    sql: str,
    overwrite: bool = False,
    confirm: bool = False,
) -> CallToolResult:
    """Save or update a saved query definition in the Access database.

    If overwrite=True and the query exists, updates the SQL.
    If overwrite=False and the query exists, returns an error.
    If the query does not exist, creates it.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        name: Name for the saved query.
        sql: SQL statement for the query.
        overwrite: If True, replace an existing query with the same name.
        confirm: Must be True to save. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    # Check if query already exists
    existing = db.get_queries()
    if isinstance(existing, Err):
        return to_mcp_result(_result_to_dict(existing))
    query_names = []
    queries_data = existing.data
    if isinstance(queries_data, list):
        for q in queries_data:
            if isinstance(q, dict):
                n = q.get("name")
                if n:
                    query_names.append(n)
    existing_name = next(
        (n for n in query_names if n.casefold() == name.casefold()), None
    )
    if existing_name is not None:
        if not overwrite:
            return to_mcp_result(
                {
                    "success": False,
                    "error": f"Query '{name}' already exists. Use overwrite=True to update.",
                }
            )
        result = db.set_query_sql(existing_name, sql, confirm=confirm)
        dict_result = _result_to_dict(result)
        dict_result["action"] = "updated"
        return to_mcp_result(dict_result)
    else:
        result = db.create_query(name, sql, confirm=confirm)
        dict_result = _result_to_dict(result)
        dict_result["action"] = "created"
        return to_mcp_result(dict_result)


@_close_per_call_sessions
def insert_data(path: str, table: str, data: dict[str, Any], confirm: bool = False) -> CallToolResult:
    """Insert a row into a table.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        table: Target table name.
        data: Dictionary mapping column names to values.
        confirm: Must be True to insert. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.insert_data(table, data, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def update_data(
    path: str,
    table: str,
    data: dict[str, Any],
    where: str | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Update rows in a table.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        table: Target table name.
        data: Dictionary mapping column names to new values.
        where: WHERE clause WITHOUT the WHERE keyword (e.g. "id = 5").
               If None, updates all rows.
        confirm: Must be True to update. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.update_data(table, data, where=where, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def delete_data(path: str, table: str, where: str | None = None, confirm: bool = False) -> CallToolResult:
    """Delete rows from a table.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        table: Target table name.
        where: WHERE clause WITHOUT the WHERE keyword (e.g. "id = 5").
               If None, deletes all rows.
        confirm: Must be True to delete. Defaults to False.
    """
    db = _new_db(readonly=False)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.delete_data(table, where=where, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


@_close_per_call_sessions
def export_data(
    path: str,
    source: str,
    out: str,
    format: Literal["csv", "json", "xlsx"] = "csv",
    sheet_name: str = "Sheet1",
    ctx: Context | None = None,
) -> CallToolResult:
    """Export table or query data to a file (supports csv, json, xlsx).

    Args:
        path: Absolute path to the .accdb or .mdb file.
        source: Name of the table or saved query to export.
        out: Output file path (must be within ACCESS_MCP_ALLOWED_DIRS).
        format: Export format — one of 'csv', 'json', 'xlsx'. Defaults to 'csv'.
        sheet_name: Sheet name for xlsx format. Defaults to 'Sheet1'.
        ctx: Injected by the SDK (never part of the argument schema). Carries the
            request context used for progress notifications.

    Progress (spec S2): one notification per exported batch of rows, at most one per 1000
    rows written plus a final one, progress = rows written so far, message
    ``Exported <n> rows``. ``total`` is the row count when the adapter reports one before
    writing, and omitted otherwise. Nothing is sent when the caller requested no progress.
    """
    db = _new_db(readonly=True)
    if (err := _open_or_err(db, path)) is not None:
        return err
    result = db.export_data(
        source,
        out,
        format=format,
        sheet_name=sheet_name,
        on_progress=_progress_sink(ctx),
    )
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Tool Registry
# =============================================================================

# Dispatch table: tool name -> (function, description, annotations)
_TOOLS: ToolRegistry = {
    "connect_access": (connect_access, "Connect to an Access database", READ_ONLY),
    "disconnect_access": (disconnect_access, "Disconnect from an Access database", READ_ONLY),
    "list_connections": (list_connections, "List all open connections", READ_ONLY),
    "get_tables": (get_tables, "Get list of user tables", READ_ONLY),
    "get_table_schema": (get_table_schema, "Get schema for a table", READ_ONLY),
    "get_indexes": (get_indexes, "Get indexes for a table", READ_ONLY),
    "get_relationships": (get_relationships, "Get all relationships", READ_ONLY),
    "get_queries": (get_queries, "Get list of saved queries", READ_ONLY),
    "create_query": (create_query, "Create a saved query", ADDITIVE),
    "set_query_sql": (set_query_sql, "Update SQL for a saved query", OVERWRITE),
    "delete_query": (delete_query, "Delete a saved query", DESTRUCTIVE),
    "save_query": (save_query, "Save or update a saved query definition", OVERWRITE),
    "query_data": (query_data, "Execute a SELECT query", READ_ONLY),
    "insert_data": (insert_data, "Insert a row into a table", ADDITIVE),
    "update_data": (update_data, "Update rows in a table", OVERWRITE),
    "delete_data": (delete_data, "Delete rows from a table", DESTRUCTIVE),
    "execute_raw_sql": (
        execute_raw_sql,
        "Execute raw SQL (requires confirm=True and write policy)",
        DESTRUCTIVE,
    ),
    "export_data": (export_data, "Export table or query data to a file", OVERWRITE),
    "get_database_statistics": (get_database_statistics, "Get database statistics", READ_ONLY),
    "get_system_tables": (get_system_tables, "Get list of system tables", READ_ONLY),
    "get_linked_tables": (get_linked_tables, "Get list of linked tables", READ_ONLY),
}


def register(mcp: MCPServer) -> None:
    """Register all core tools with the MCPServer instance.

    Args:
        mcp: MCPServer instance
    """
    register_tools(mcp, _TOOLS)
