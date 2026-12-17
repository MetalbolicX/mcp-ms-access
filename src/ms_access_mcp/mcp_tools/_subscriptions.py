"""Schema resource subscriptions and central change notifications (S1-S5).

Legacy ``2025-11-25``: ``resources/subscribe`` / ``resources/unsubscribe`` are served from
the low-level server's request-handler table (``MCPServer`` exposes no public hook) and
subscriptions are tracked per client session in a weak-keyed map, so only subscribing
sessions receive ``notifications/resources/updated``.

Modern ``2026-07-28``: the SDK already serves ``subscriptions/listen`` with its
``InMemorySubscriptionBus``; ``Context.notify_resource_updated(uri)`` publishes to it and
the listen stream filters exact URIs. The listen handler is wrapped only to reject a
resource URI outside the three D1 templates.

Both paths reject unknown URIs before any handler runs, so subscribing never opens a
database. ``notify_schema_change`` wraps every non-``READ_ONLY`` tool at registration
(``_registry.register_tools``) and sends only after a successful envelope; sending is
best effort from the SDK worker thread through ``anyio.from_thread.run`` and never
changes a tool result.
"""

from __future__ import annotations

import functools
import inspect
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote
from weakref import WeakKeyDictionary

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.shared.exceptions import MCPError
from mcp.shared.uri_template import UriTemplate
from mcp.types import (
    INVALID_PARAMS,
    EmptyResult,
    SubscribeRequestParams,
    UnsubscribeRequestParams,
)

from ..backends.script import parse_script_lines
from ._elicitation import active_context, resolve_marker_annotations
from ._session_registry import registry

__all__ = [
    "NON_SCHEMA_CHANGING_TOOLS",
    "QUERIES_URI_TEMPLATE",
    "SCHEMA_CHANGING_TOOLS",
    "TABLE_URI_TEMPLATE",
    "TABLES_URI_TEMPLATE",
    "affected_uris",
    "is_ddl_sql",
    "is_valid_resource_uri",
    "notify_schema_change",
    "queries_uri",
    "register_subscriptions",
    "table_uri",
    "tables_uri",
]

_log = logging.getLogger(__name__)

#: The three D1 resource templates; every subscription URI must match exactly one.
TABLES_URI_TEMPLATE = "access://db/{path}/tables"
TABLE_URI_TEMPLATE = "access://db/{path}/tables/{table}"
QUERIES_URI_TEMPLATE = "access://db/{path}/queries"
_PARSED_TEMPLATES = (
    UriTemplate.parse(TABLES_URI_TEMPLATE),
    UriTemplate.parse(TABLE_URI_TEMPLATE),
    UriTemplate.parse(QUERIES_URI_TEMPLATE),
)


def _encode(value: str) -> str:
    """Encode one URI segment exactly as the D1 templates expect."""
    return quote(value, safe="")


def tables_uri(db_path: str) -> str:
    """Return the ``access://db/{path}/tables`` URI for *db_path*."""
    return TABLES_URI_TEMPLATE.format(path=_encode(db_path))


def table_uri(db_path: str, table: str) -> str:
    """Return the ``access://db/{path}/tables/{table}`` URI for *db_path* and *table*."""
    return TABLE_URI_TEMPLATE.format(path=_encode(db_path), table=_encode(table))


def queries_uri(db_path: str) -> str:
    """Return the ``access://db/{path}/queries`` URI for *db_path*."""
    return QUERIES_URI_TEMPLATE.format(path=_encode(db_path))


def is_valid_resource_uri(uri: str) -> bool:
    """Return whether *uri* matches one of the three D1 templates without touching disk.

    The match uses the same SDK ``UriTemplate`` matcher as ``resources/read`` and
    requires every extracted segment (``path``, and ``table`` for the schema template)
    to be a non-empty string.
    """
    if not isinstance(uri, str) or not uri:
        return False
    for template in _PARSED_TEMPLATES:
        try:
            params = template.match(uri)
        except Exception:
            continue
        if params is None:
            continue
        if all(isinstance(value, str) and value for value in params.values()):
            return True
    return False


def _require_supported_uri(uri: str) -> None:
    """Raise ``INVALID_PARAMS`` when *uri* is outside the three templates."""
    if not is_valid_resource_uri(uri):
        raise MCPError(INVALID_PARAMS, f"Unsupported resource URI: {uri}")


# =============================================================================
# Raw SQL DDL detection (S2)
# =============================================================================

_DDL_KEYWORDS = frozenset({"CREATE", "ALTER", "DROP"})
_SKIPPABLE_LEADING = " \t\r\n\f\v\ufeff\u200b\x00("
_BLOCK_COMMENT_RE = re.compile(r"^/\*.*?\*/\s*", re.DOTALL)
_LEADING_WORD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)")


def is_ddl_sql(sql: str) -> bool:
    """Return whether *sql* contains a statement that starts with CREATE, ALTER or DROP.

    ``is_read_query`` only separates SELECT from everything else, so it cannot tell
    DDL from INSERT/UPDATE/DELETE. Statements come from the shared script parser
    (which strips ``--`` comments and keeps literals intact), then each statement's
    leading keyword is read after whitespace, parentheses and block comments.
    """
    if not isinstance(sql, str) or not sql.strip():
        return False
    for statement in parse_script_lines(sql):
        stripped = statement.lstrip(_SKIPPABLE_LEADING)
        while True:
            comment = _BLOCK_COMMENT_RE.match(stripped)
            if comment is None:
                break
            stripped = stripped[comment.end() :].lstrip(_SKIPPABLE_LEADING)
        word = _LEADING_WORD_RE.match(stripped)
        if word is not None and word.group(1).upper() in _DDL_KEYWORDS:
            return True
    return False


# =============================================================================
# S2: closed classification of every non-READ_ONLY tool
# =============================================================================

#: Tools that create/modify/drop tables, columns, indexes, relationships or linked tables.
TABLE_SCHEMA_TOOLS = frozenset(
    {
        "create_table",
        "alter_table",
        "delete_table",
        "create_index",
        "drop_index",
        "create_relationship",
        "delete_relationship",
        "create_linked_table",
        "refresh_linked_table",
        "unlink_table",
        "upsert_linked_table",
    }
)

#: Tools that create, update or delete saved queries.
QUERY_SCHEMA_TOOLS = frozenset({"create_query", "set_query_sql", "delete_query", "save_query"})

#: Tools that execute arbitrary SQL; they notify only when the text is DDL (S2).
DDL_SQL_TOOLS = frozenset({"execute_raw_sql", "execute_sql_script"})

#: Object import tools ("imports of objects" in S2). Versioning imports can change the
#: saved-query list; form/report imports change objects with no published access:// resource.
OBJECT_IMPORT_TOOLS = frozenset(
    {
        "versioning_import_object",
        "versioning_import_all",
        "import_form_from_text",
        "import_report_from_text",
    }
)

#: Tools that create or recreate an entire database's schema at the call's path.
DATABASE_SCHEMA_TOOLS = frozenset({"create_access_database", "maintenance_salvage_database"})

#: The one schema-changing set (S2). Every non-READ_ONLY tool is in this set or the
#: explicit non-changing set below; the guard test fails when a tool is in neither.
SCHEMA_CHANGING_TOOLS = frozenset(
    TABLE_SCHEMA_TOOLS | QUERY_SCHEMA_TOOLS | DDL_SQL_TOOLS | OBJECT_IMPORT_TOOLS | DATABASE_SCHEMA_TOOLS
)

#: Explicit "does not change schema" set for every remaining non-READ_ONLY tool.
NON_SCHEMA_CHANGING_TOOLS = frozenset(
    {
        # Core data-only writes and file exports.
        "insert_data",
        "update_data",
        "delete_data",
        "export_data",
        # Automation form/report/macro/VBA writes: none changes an access:// schema resource.
        "open_form",
        "close_form",
        "set_control_property",
        "set_control_properties",
        "create_form",
        "rename_form",
        "delete_form",
        "set_form_property",
        "set_form_properties",
        "add_control",
        "remove_control",
        "set_control_event_procedure",
        "set_form_section_property",
        "set_form_section_properties",
        "create_report",
        "rename_report",
        "delete_report",
        "set_report_property",
        "set_report_properties",
        "set_report_control_property",
        "set_report_control_properties",
        "add_report_control",
        "remove_report_control",
        "set_report_section_property",
        "set_report_section_properties",
        "create_macro",
        "rename_macro",
        "delete_macro",
        "run_macro",
        "set_vba_code",
        "add_vba_procedure",
        "compile_vba",
        "save_database",
        "delete_module",
        "vba_replace_procedure",
        "create_module",
        "rename_module",
        # Maintenance file-level operations (backup, dev copy, compact/repair, format convert).
        "maintenance_backup",
        "maintenance_dev_copy_create",
        "maintenance_dev_copy_deploy",
        "maintenance_discard_dev_copy",
        "maintenance_compact_repair",
        "maintenance_repair_with_access_cli",
        "convert_legacy_database",
        # DDL database-property write (not one of the three schema resources).
        "set_database_property",
        # Versioning exports write files only.
        "versioning_export_object",
        "versioning_export_all",
        "versioning_export_schema_ddl",
        # Analysis/documentation tools write files or inspect a scratch copy.
        "generate_sql",
        "documentation_inspect",
        "documentation_save",
        # Migration tools read Access and write to an external target database.
        "upload_schema",
        "transfer_data",
    }
)


# =============================================================================
# Per-tool affected URIs and database path resolution
# =============================================================================


def _params(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the tool's ``params`` mapping when it is one, else an empty mapping."""
    value = arguments.get("params")
    return value if isinstance(value, Mapping) else {}


def _table_names(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the table names named in *arguments* for the tables a call touched."""
    params = _params(arguments)
    if tool_name in {"create_table", "alter_table", "delete_table", "create_index", "drop_index"}:
        keys: tuple[str, ...] = ("table",)
    elif tool_name == "create_relationship":
        keys = ("source_table", "dest_table")
    elif tool_name in {"create_linked_table", "refresh_linked_table", "unlink_table", "upsert_linked_table"}:
        keys = ("name",)
    else:
        return ()
    names: list[str] = []
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value and value not in names:
            names.append(value)
    return tuple(names)


def affected_uris(tool_name: str, arguments: Mapping[str, Any], db_path: str | None) -> tuple[str, ...]:
    """Return the ordered resource URIs a successful *tool_name* call changed (S1/S2).

    Rule: saved-query tools notify ``queries``; table/column/index/relationship tools
    notify ``tables`` plus ``tables/{table}`` for every table named by the arguments
    (a tool with no table argument, such as ``delete_relationship``, notifies the list
    only); raw SQL notifies ``tables`` only when the text is DDL and the affected table
    text is unknown; imports that can change saved queries notify ``queries``; whole
    database creation/salvage notifies both list resources; imports of forms/reports
    have no matching access:// resource and notify nothing.
    """
    if tool_name not in SCHEMA_CHANGING_TOOLS or not db_path:
        return ()
    if tool_name in QUERY_SCHEMA_TOOLS:
        return (queries_uri(db_path),)
    if tool_name in TABLE_SCHEMA_TOOLS:
        uris = [tables_uri(db_path)]
        uris.extend(table_uri(db_path, table) for table in _table_names(tool_name, arguments))
        return tuple(dict.fromkeys(uris))
    if tool_name in DDL_SQL_TOOLS:
        sql = arguments.get("sql") if tool_name == "execute_raw_sql" else _params(arguments).get("sql")
        if isinstance(sql, str) and is_ddl_sql(sql):
            return (tables_uri(db_path),)
        return ()
    if tool_name == "versioning_import_object":
        kind = arguments.get("kind")
        if isinstance(kind, str) and kind.casefold() == "query":
            return (queries_uri(db_path),)
        return ()
    if tool_name == "versioning_import_all":
        return (queries_uri(db_path),)
    if tool_name in {"import_form_from_text", "import_report_from_text"}:
        return ()
    if tool_name in DATABASE_SCHEMA_TOOLS:
        return (tables_uri(db_path), queries_uri(db_path))
    return ()


def _open_database_paths() -> tuple[str, ...]:
    """Return the database path of every tracked open session, sorted and without repeats."""
    paths = {
        candidate
        for session in list(registry.snapshot())
        if isinstance(candidate := getattr(session, "_db_path", None), str) and candidate
    }
    return tuple(sorted(paths))


def _database_paths(tool_name: str, arguments: Mapping[str, Any]) -> tuple[str, ...]:
    """Resolve which databases a call may have changed.

    The call's ``path`` argument (or ``create_access_database``'s ``params.path``) names exactly
    one. Without it, the call ran on an open connection the arguments do not identify, so every
    open database is returned: an extra notice only makes a client re-read, while picking one
    could skip the database that actually changed (review R1-path-attribution).
    """
    path = arguments.get("path")
    if tool_name == "create_access_database":
        override = _params(arguments).get("path")
        if isinstance(override, str) and override:
            return (override,)
    if isinstance(path, str) and path:
        return (path,)
    return _open_database_paths()


# =============================================================================
# S4: legacy per-session subscriptions and modern listen validation
# =============================================================================

#: Legacy ``resources/subscribe`` state, keyed by the client's persistent ``Connection``.
#: ``ServerSession`` is a per-request proxy in SDK 2.3, so the connection is the
#: per-client-session identity that survives from subscribe to later tool calls.
_LEGACY_SUBSCRIPTIONS: WeakKeyDictionary[Any, set[str]] = WeakKeyDictionary()


def _legacy_connection(ctx: Any) -> Any:
    """Return the persistent per-client ``Connection`` of a low-level handler context."""
    return ctx.session._connection  # noqa: SLF001 - ServerSession exposes no public connection accessor


def _legacy_subscribers(uri: str) -> list[Any]:
    """Return the legacy connections currently subscribed to *uri*."""
    return [connection for connection, uris in list(_LEGACY_SUBSCRIPTIONS.items()) if uri in uris]


async def _handle_subscribe(ctx: Any, params: SubscribeRequestParams) -> EmptyResult:
    uri = str(params.uri)
    _require_supported_uri(uri)
    _LEGACY_SUBSCRIPTIONS.setdefault(_legacy_connection(ctx), set()).add(uri)
    return EmptyResult()


async def _handle_unsubscribe(ctx: Any, params: UnsubscribeRequestParams) -> EmptyResult:
    uri = str(params.uri)
    _require_supported_uri(uri)
    uris = _LEGACY_SUBSCRIPTIONS.get(_legacy_connection(ctx))
    if uris is not None:
        uris.discard(uri)
    return EmptyResult()


def register_subscriptions(mcp: MCPServer) -> None:
    """Register legacy subscribe handlers and validate modern listen URIs (S4).

    Called from ``register_resources`` so the ``resources.subscribe`` capability is
    advertised exactly where the three resource templates exist. The modern
    ``subscriptions/listen`` handler is served by the SDK; wrapping it only rejects an
    unsupported resource URI, keeping its bus and stream behavior unchanged.
    """
    lowlevel = mcp._lowlevel_server  # noqa: SLF001 - MCPServer exposes no public request-handler hook
    lowlevel.add_request_handler("resources/subscribe", SubscribeRequestParams, _handle_subscribe)
    lowlevel.add_request_handler("resources/unsubscribe", UnsubscribeRequestParams, _handle_unsubscribe)
    listen_entry = lowlevel.get_request_handler("subscriptions/listen")
    if listen_entry is None:
        return

    async def _handle_listen(ctx: Any, params: Any) -> Any:
        requested = params.notifications.resource_subscriptions or ()
        for uri in requested:
            _require_supported_uri(str(uri))
        return await listen_entry.handler(ctx, params)

    lowlevel.add_request_handler("subscriptions/listen", listen_entry.params_type, _handle_listen)


# =============================================================================
# S1/S3/S5: central notification wrapper
# =============================================================================


def _is_success(result: Any) -> bool:
    """Return whether *result* is a success envelope (``success: true``, not ``isError``)."""
    if result is None or getattr(result, "is_error", False):
        return False
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, Mapping) and "success" in structured:
        return structured.get("success") is True
    if isinstance(result, Mapping):
        return result.get("success") is True
    return False


def _call_arguments(fn: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Bind one tool call to its argument names, falling back to keyword arguments."""
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        return dict(bound.arguments)
    except Exception:
        return dict(kwargs)


def _has_request_context(ctx: Context | None) -> bool:
    """Return whether *ctx* carries an active MCP request context."""
    if ctx is None:
        return False
    try:
        ctx.request_context
    except Exception:
        return False
    return True


async def _publish_on_loop(ctx: Context, uris: Iterable[str]) -> None:
    """Publish each URI on the modern bus and send to subscribed legacy sessions."""
    for uri in uris:
        try:
            await ctx.notify_resource_updated(uri)
        except Exception:
            _log.debug("could not publish resource update for %s", uri, exc_info=True)
    for uri in uris:
        for connection in _legacy_subscribers(uri):
            try:
                await connection.send_resource_updated(uri)
            except Exception:
                _log.debug("could not send legacy resource update for %s", uri, exc_info=True)


def _notify(ctx: Context | None, uris: tuple[str, ...]) -> None:
    """Best-effort send of *uris* from a sync tool worker thread (S5)."""
    if not uris or not _has_request_context(ctx):
        return
    assert ctx is not None  # noqa: S101 - _has_request_context guarantees a context
    try:
        anyio.from_thread.run(_publish_on_loop, ctx, uris)
    except Exception:
        _log.debug("resource update notification could not be sent", exc_info=True)


def notify_schema_change(fn: Any, *, name: str) -> Any:
    """Wrap *fn* so a successful schema-changing call notifies subscribers (S1-S3).

    The wrapper preserves the published signature prepared by
    :func:`attach_result_envelope`/``gate_confirm`` and injects its own ``ctx`` only
    through ``__annotations__``, so ``inputSchema`` and ``outputSchema`` do not move.
    """
    prepared_signature = getattr(fn, "__signature__", None)
    context_name = find_context_parameter(fn)

    @functools.wraps(fn)
    def wrapper(*args: Any, ctx: Context | None = None, **kwargs: Any) -> Any:
        actual_context = active_context(ctx)
        call_arguments = _call_arguments(fn, args, kwargs)
        if context_name is not None:
            # Pass the resolved value through unchanged: a gated inner wrapper needs its
            # resolver outcome, and a direct context is already the real Context.
            kwargs[context_name] = ctx
        result = fn(*args, **kwargs)
        try:
            if _is_success(result):
                uris: list[str] = []
                for db_path in _database_paths(name, call_arguments):
                    uris.extend(uri for uri in affected_uris(name, call_arguments, db_path) if uri not in uris)
                if uris:
                    _notify(actual_context, tuple(uris))
        except Exception:
            _log.debug("resource subscription notification failed for %s", name, exc_info=True)
        return result

    if prepared_signature is not None:
        setattr(wrapper, "__signature__", prepared_signature)
    annotations = resolve_marker_annotations(fn)
    if not annotations:
        annotations = {"ctx": Context | None}
    elif "ctx" not in annotations:
        annotations = {"ctx": Context | None, **annotations}
    wrapper.__annotations__ = annotations
    return wrapper
