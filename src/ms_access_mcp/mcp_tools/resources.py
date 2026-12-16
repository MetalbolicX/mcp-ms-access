"""MCP resource templates: read-only Access schema over ``access://`` URIs (D1).

Three templates expose the data of the ``get_tables``, ``get_table_schema`` and
``get_queries`` tools, so a client can cache a schema read instead of spending a tool
call. Each body is the tool's own ``{success, data, rowcount}`` envelope JSON, produced by
the very functions those tools call (:mod:`ms_access_mcp.mcp_tools.core`): there is no
second read path into a database, so the allowed-folder guard
(``is_path_allowed`` inside ``DatabaseUseCases.open_database``), the read-only open and
the per-read session close are identical for a resource read and a tool call (S1/S2).

URI scheme (S1): ``access://db/{path}/tables``,
``access://db/{path}/tables/{table}`` and ``access://db/{path}/queries``, where ``{path}``
and ``{table}`` are percent-encoded as one URI segment each
(``quote(value, safe="")``), so ``C:\\data\\My Db.accdb`` becomes
``C%3A%5Cdata%5CMy%20Db.accdb``. Encoded segments never contain a raw ``/``, which is
what keeps the three templates unambiguous.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError
from mcp.server.mcpserver.resources.templates import ResourceSecurity

from . import core
from ._registry import derive_title
from ._subscriptions import (
    QUERIES_URI_TEMPLATE,
    TABLE_URI_TEMPLATE,
    TABLES_URI_TEMPLATE,
    register_subscriptions,
)

__all__ = ["register_resources"]

#: Every resource body is the tool's JSON result envelope (S1).
_MIME_TYPE = "application/json"

# ``MCPServer`` validates extracted template parameters with ``ResourceSecurity`` and
# rejects absolute paths, which would refuse every database path (``C:\\data\\x.accdb``,
# ``\\\\server\\share\\x.accdb``) before the handler runs. The guard that matters is the
# allowed-folder check inside ``DatabaseUseCases.open_database`` -- the same one the read
# tools use -- and it returns the tool's own error text (S2). ``{table}`` is exempt for
# the same red-tape reason: the use case decides whether the table exists.
_TEMPLATE_PARAMETERS = ResourceSecurity(exempt_params={"path", "table"})


def _envelope_text(envelope: dict[str, Any]) -> str:
    """Return the tool envelope as the resource body, or raise the tool's error (S2).

    A failed envelope becomes a ``ResourceError`` carrying the tool's existing error
    text, so the client observes the same message a tool call would report.
    """
    if not envelope.get("success", True):
        error = envelope.get("error")
        raise ResourceError(error if isinstance(error, str) and error else "Access resource read failed")
    return json.dumps(envelope)


def _tables(path: str) -> str:
    """User tables of one Access database, as the ``get_tables`` envelope."""
    return _envelope_text(core.read_tables_envelope(path))


def _table_schema(path: str, table: str) -> str:
    """Schema of one table, as the ``get_table_schema`` envelope."""
    return _envelope_text(core.read_table_schema_envelope(path, table))


def _queries(path: str) -> str:
    """Saved queries with their SQL, as the ``get_queries`` envelope."""
    return _envelope_text(core.read_queries_envelope(path))


_TABLES_NAME = "database_tables"
_SCHEMA_NAME = "database_table_schema"
_QUERIES_NAME = "database_queries"


def register_resources(mcp: MCPServer) -> None:
    """Register the three read-only schema resource templates (S3).

    The caller decides whether the profile gets them; :func:`ms_access_mcp.server.build_server`
    registers them exactly where the matching read tools are present.

    Args:
        mcp: MCPServer instance.
    """
    mcp.resource(
        TABLES_URI_TEMPLATE,
        name=_TABLES_NAME,
        title=derive_title(_TABLES_NAME),
        description=(
            "User tables of one Access database, as the get_tables result envelope "
            "{success, data, rowcount}. The {path} segment is the percent-encoded "
            "database file path."
        ),
        mime_type=_MIME_TYPE,
        security=_TEMPLATE_PARAMETERS,
    )(_tables)
    mcp.resource(
        TABLE_URI_TEMPLATE,
        name=_SCHEMA_NAME,
        title=derive_title(_SCHEMA_NAME),
        description=(
            "Columns and schema of one table, as the get_table_schema result envelope "
            "{success, data, rowcount}. The {path} and {table} segments are "
            "percent-encoded."
        ),
        mime_type=_MIME_TYPE,
        security=_TEMPLATE_PARAMETERS,
    )(_table_schema)
    mcp.resource(
        QUERIES_URI_TEMPLATE,
        name=_QUERIES_NAME,
        title=derive_title(_QUERIES_NAME),
        description=(
            "Saved queries (SELECT, action, pass-through) with their SQL, as the "
            "get_queries result envelope {success, data, rowcount}. The {path} segment "
            "is the percent-encoded database file path."
        ),
        mime_type=_MIME_TYPE,
        security=_TEMPLATE_PARAMETERS,
    )(_queries)
    register_subscriptions(mcp)
