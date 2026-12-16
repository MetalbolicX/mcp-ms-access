"""S1-S5, S7: schema resource subscriptions on both protocol paths.

Spec: ``odd/tasks/subscriptions-cache.md``. Every behavioral test drives a real
in-memory MCP client (``build_server("full")`` + ``mcp.client.Client``) on the legacy
``2025-11-25`` path and the modern ``2026-07-28`` path. The database layer is the real
``DatabaseUseCases`` with a fake backend adapter, so the real confirm gate, write
policy and session lifecycle run while nothing touches Access or COM.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPDeprecationWarning, MCPError
from mcp.shared.subscriptions import ResourceUpdated
from mcp.types import INVALID_PARAMS, ResourceUpdatedNotification
from mcp_types import ElicitResult

from ms_access_mcp.backends import BackendSelector
from ms_access_mcp.errors import Ok
from ms_access_mcp.mcp_tools import (
    analysis,
    automation,
    core,
    ddl,
    maintenance,
    migration,
    versioning,
)
from ms_access_mcp.mcp_tools._registry import READ_ONLY
from ms_access_mcp.models import TableInfo, WriteResult
from ms_access_mcp.server import build_server

_PROFILE_MODULES = (core, automation, maintenance, versioning, ddl, analysis, migration)
_LEGACY = "2025-11-25"
_MODERN = "2026-07-28"
_FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"


# =============================================================================
# URI builders and fake backend
# =============================================================================


def _tables_uri(path: str) -> str:
    return f"access://db/{quote(path, safe='')}/tables"


def _table_uri(path: str, table: str) -> str:
    return f"access://db/{quote(path, safe='')}/tables/{quote(table, safe='')}"


def _queries_uri(path: str) -> str:
    return f"access://db/{quote(path, safe='')}/queries"


class _FakeAdapter:
    """Backend stand-in recording calls; every schema/data operation succeeds."""

    SUPPORTS_READONLY_CONNECT = True

    def __init__(self) -> None:
        self.connects: list[str] = []
        self.disconnects = 0
        self.calls: list[tuple[str, Any]] = []
        self.create_table_success = True
        self.created_table_names: list[str] = []
        self.inserted: list[tuple[str, dict[str, Any]]] = []

    def connect(self, db_path: str, **kwargs: object) -> None:
        self.connects.append(db_path)

    def disconnect(self) -> None:
        self.disconnects += 1

    def create_table(self, table_name: str, columns: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(("create_table", table_name))
        if not self.create_table_success:
            return {"success": False, "error": "table already exists"}
        self.created_table_names.append(table_name)
        return {"success": True}

    def create_query(self, name: str, sql: str) -> dict[str, Any]:
        self.calls.append(("create_query", name))
        return {"success": True}

    def insert_data(self, table_name: str, data: dict[str, Any]) -> WriteResult:
        self.calls.append(("insert_data", table_name))
        self.inserted.append((table_name, data))
        return WriteResult(success=True, affected=1)

    def get_tables(self) -> list[TableInfo]:
        self.calls.append(("get_tables", None))
        return [TableInfo(name="Orders", fields=[], record_count=0, primary_key=[])]

    def execute_raw_sql(self, sql: str) -> int:
        self.calls.append(("execute_raw_sql", sql))
        return 0

    def execute_script(self, sql_script: str) -> dict[str, Any]:
        self.calls.append(("execute_script", sql_script))
        return {"success": True, "statements": 1, "results": [], "errors": []}


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[_FakeAdapter, str]:
    """Allow *tmp_path* and route every database open to one recording fake adapter."""
    adapter = _FakeAdapter()
    monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
    monkeypatch.setattr("ms_access_mcp.credentials.resolve_password", lambda _path: "")
    monkeypatch.delenv("ACCESS_MCP_CREDENTIALS_FILE", raising=False)
    # Keep the write-enabled lifespan hermetic: no session backup files.
    monkeypatch.setattr("ms_access_mcp.application.database._session_backup.detect_orphaned_backup", lambda _path: None)
    monkeypatch.setattr("ms_access_mcp.application.database._session_backup.create_session_backup", lambda _path: Ok())
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.cleanup_session_backup",
        lambda _path, _pid: None,
    )
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")
    return adapter, str(db_path)


# =============================================================================
# Notification capture on both protocol paths
# =============================================================================


class _LegacyCollector:
    """Client ``message_handler`` recording ``notifications/resources/updated`` URIs."""

    def __init__(self) -> None:
        self.uris: list[str] = []

    async def __call__(self, message: Any) -> None:
        if not isinstance(message, ResourceUpdatedNotification):
            return
        params = getattr(message, "params", None)
        uri = getattr(params, "uri", None)
        if uri is not None:
            self.uris.append(str(uri))


async def _legacy_calls(
    server: Any,
    subscriptions: list[str],
    calls: list[tuple[str, dict[str, Any]]],
    *,
    unsubscribe: list[str] | None = None,
    elicitor: Any = None,
) -> tuple[list[Any], list[str], Any]:
    """Run *calls* on a legacy client with *subscriptions*; return results, URIs, client caps."""
    collector = _LegacyCollector()
    async with Client(server, mode="legacy", message_handler=collector, elicitation_callback=elicitor) as client:
        assert client.protocol_version == _LEGACY
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", MCPDeprecationWarning)
            for uri in subscriptions:
                await client.subscribe_resource(uri)
            for uri in unsubscribe or []:
                await client.unsubscribe_resource(uri)
        results = [await client.call_tool(name, arguments) for name, arguments in calls]
        await anyio.sleep(0.1)
        return results, collector.uris, client.server_capabilities.resources


async def _modern_calls(
    server: Any,
    subscriptions: list[str],
    calls: list[tuple[str, dict[str, Any]]],
) -> tuple[list[Any], list[str], Any]:
    """Run *calls* on a modern client with one ``subscriptions/listen`` stream."""
    events: list[str] = []

    async with Client(server, mode="auto") as client:
        assert client.protocol_version == _MODERN
        async with client.listen(resource_subscriptions=subscriptions) as sub:

            async def _consume() -> None:
                async for event in sub:
                    if isinstance(event, ResourceUpdated):
                        events.append(event.uri)

            async with anyio.create_task_group() as tg:
                tg.start_soon(_consume)
                await anyio.sleep(0.05)
                results = [await client.call_tool(name, arguments) for name, arguments in calls]
                await anyio.sleep(0.15)
                tg.cancel_scope.cancel()
        return results, events, client.server_capabilities.resources


def _observe(
    mode: str,
    subscriptions: list[str],
    calls: list[tuple[str, dict[str, Any]]],
    *,
    unsubscribe: list[str] | None = None,
    elicitor: Any = None,
) -> tuple[list[Any], list[str], Any]:
    """Run one scenario on *mode*, building a fresh full-profile server."""
    server = build_server("full")
    if mode == "legacy":
        return asyncio.run(_legacy_calls(server, subscriptions, calls, unsubscribe=unsubscribe, elicitor=elicitor))
    return asyncio.run(_modern_calls(server, subscriptions, calls))


def _envelope(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


_BOTH_MODES = pytest.mark.parametrize("mode", ["legacy", "modern"])


# =============================================================================
# S1 / S4: schema tools notify the affected resources on both paths
# =============================================================================


@_BOTH_MODES
def test_create_table_notifies_tables_list_and_the_named_table_uri(mode, backend):
    """S1/S4: one successful table change notifies exactly its list + table resources."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)
    table_uri = _table_uri(db_path, "Order Details")
    queries_uri = _queries_uri(db_path)

    results, uris, _caps = _observe(
        mode,
        [tables_uri, table_uri, queries_uri],
        [
            (
                "create_table",
                {
                    "path": db_path,
                    "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
                    "confirm": True,
                },
            )
        ],
    )

    assert results[0].is_error is False
    assert _envelope(results[0])["success"] is True
    assert sorted(uris) == sorted([tables_uri, table_uri])


@_BOTH_MODES
def test_create_relationship_notifies_both_named_tables(mode, backend):
    """S1: both table arguments of a relationship change get their table URI."""
    adapter, db_path = backend
    adapter.create_relationship = lambda *args, **kwargs: {"success": True}  # type: ignore[attr-defined]
    tables_uri = _tables_uri(db_path)
    parent_uri = _table_uri(db_path, "Customers")
    child_uri = _table_uri(db_path, "Orders")

    results, uris, _caps = _observe(
        mode,
        [tables_uri, parent_uri, child_uri],
        [
            (
                "create_relationship",
                {
                    "path": db_path,
                    "params": {
                        "name": "rel1",
                        "source_table": "Customers",
                        "source_column": "id",
                        "dest_table": "Orders",
                        "dest_column": "customer_id",
                    },
                    "confirm": True,
                },
            )
        ],
    )

    assert results[0].is_error is False
    assert sorted(uris) == sorted([tables_uri, parent_uri, child_uri])


@_BOTH_MODES
def test_saved_query_tool_notifies_only_the_queries_list(mode, backend):
    """S1: saved-query changes notify ``queries``, never ``tables``."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)
    queries_uri = _queries_uri(db_path)

    results, uris, _caps = _observe(
        mode,
        [tables_uri, queries_uri],
        [
            (
                "create_query",
                {"path": db_path, "name": "qryOpen", "sql": "SELECT 1", "confirm": True},
            )
        ],
    )

    assert results[0].is_error is False
    assert uris == [queries_uri]


# =============================================================================
# S3: only subscribers; reads, data writes and failed/refused calls send nothing
# =============================================================================


def test_legacy_unsubscribed_session_receives_nothing(backend):
    """S3: subscriptions are tracked per legacy session; a non-subscriber gets nothing."""
    adapter, db_path = backend
    tables_uri = _tables_uri(db_path)
    table_uri = _table_uri(db_path, "Order Details")
    subscriber = _LegacyCollector()
    other = _LegacyCollector()

    async def scenario():
        server = build_server("full")
        async with Client(server, mode="legacy", message_handler=subscriber) as subscribed:
            async with Client(server, mode="legacy", message_handler=other) as unsubscribed:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", MCPDeprecationWarning)
                    await subscribed.subscribe_resource(tables_uri)
                    await subscribed.subscribe_resource(table_uri)
                result = await unsubscribed.call_tool(
                    "create_table",
                    {
                        "path": db_path,
                        "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
                        "confirm": True,
                    },
                )
                await anyio.sleep(0.1)
                return result

    result = asyncio.run(scenario())

    assert result.is_error is False
    assert sorted(subscriber.uris) == sorted([tables_uri, table_uri])
    assert other.uris == []


def test_modern_unsubscribed_listener_receives_nothing(backend):
    """S3: a listen stream only receives the URIs it subscribed to."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)
    queries_uri = _queries_uri(db_path)
    table_events: list[str] = []
    query_events: list[str] = []

    async def scenario():
        server = build_server("full")
        async with Client(server, mode="auto") as table_client:
            async with table_client.listen(resource_subscriptions=[tables_uri]) as table_sub:

                async def _consume_table() -> None:
                    async for event in table_sub:
                        if isinstance(event, ResourceUpdated):
                            table_events.append(event.uri)

                async with anyio.create_task_group() as tg:
                    tg.start_soon(_consume_table)
                    await anyio.sleep(0.05)
                    async with Client(server, mode="auto") as query_client:
                        async with query_client.listen(resource_subscriptions=[queries_uri]) as query_sub:

                            async def _consume_query() -> None:
                                async for event in query_sub:
                                    if isinstance(event, ResourceUpdated):
                                        query_events.append(event.uri)

                            async with anyio.create_task_group() as inner:
                                inner.start_soon(_consume_query)
                                await anyio.sleep(0.05)
                                result = await query_client.call_tool(
                                    "create_table",
                                    {
                                        "path": db_path,
                                        "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
                                        "confirm": True,
                                    },
                                )
                                await anyio.sleep(0.15)
                                inner.cancel_scope.cancel()
                    tg.cancel_scope.cancel()
                    return result

    result = asyncio.run(scenario())

    assert result.is_error is False
    assert table_events == [_tables_uri(db_path)]
    assert query_events == []


def test_legacy_unsubscribe_stops_notifications(backend):
    """S4: ``resources/unsubscribe`` removes the session's subscription."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)

    results, uris, _caps = _observe(
        "legacy",
        [tables_uri],
        [
            (
                "create_table",
                {
                    "path": db_path,
                    "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
                    "confirm": True,
                },
            )
        ],
        unsubscribe=[tables_uri],
    )

    assert results[0].is_error is False
    assert uris == []


@_BOTH_MODES
def test_read_tools_send_nothing(mode, backend):
    """S3: a successful read never notifies."""
    _adapter, db_path = backend

    results, uris, _caps = _observe(
        mode,
        [_tables_uri(db_path), _queries_uri(db_path)],
        [("get_tables", {"path": db_path})],
    )

    assert results[0].is_error is False
    assert uris == []


@_BOTH_MODES
def test_data_only_writes_send_nothing(mode, backend):
    """S2/S3: INSERT/UPDATE/DELETE data writes do not change schema and notify nothing."""
    _adapter, db_path = backend

    results, uris, _caps = _observe(
        mode,
        [_tables_uri(db_path), _table_uri(db_path, "Orders"), _queries_uri(db_path)],
        [("insert_data", {"path": db_path, "table": "Orders", "data": {"id": 1}, "confirm": True})],
    )

    assert results[0].is_error is False
    assert uris == []


@_BOTH_MODES
def test_refused_and_failed_schema_calls_send_nothing(mode, backend):
    """S3: confirm refusal and an error envelope both send nothing."""
    adapter, db_path = backend
    calls = [
        (
            "create_table",
            {
                "path": db_path,
                "params": {"table": "Refused", "columns": {"id": "Long Integer"}},
                "confirm": False,
            },
        ),
        (
            "create_table",
            {
                "path": db_path,
                "params": {"table": "Failed", "columns": {"id": "Long Integer"}},
                "confirm": True,
            },
        ),
    ]
    adapter.create_table_success = False

    results, uris, _caps = _observe(
        mode,
        [_tables_uri(db_path), _table_uri(db_path, "Failed")],
        calls,
    )

    assert all(result.is_error is True for result in results)
    assert all(_envelope(result)["success"] is False for result in results)
    assert uris == []


def test_cancelled_call_sends_nothing(backend):
    """S3: a user decline returns the cancellation envelope and sends nothing."""

    class _Decliner:
        async def __call__(self, context: Any, params: Any) -> ElicitResult:
            return ElicitResult(action="decline", content=None)

    _adapter, db_path = backend
    results, uris, _caps = _observe(
        "legacy",
        [_tables_uri(db_path), _table_uri(db_path, "Order Details")],
        [
            (
                "create_table",
                {
                    "path": db_path,
                    "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
                },
            )
        ],
        elicitor=_Decliner(),
    )

    assert results[0].is_error is True
    assert _envelope(results[0]) == {"success": False, "error": "Cancelled by the user"}
    assert uris == []


# =============================================================================
# S2: raw SQL notifications only for DDL statements
# =============================================================================


@_BOTH_MODES
@pytest.mark.parametrize(
    ("sql", "expect_tables"),
    [
        ("CREATE TABLE T (id INTEGER)", True),
        ("ALTER TABLE Orders ADD COLUMN note TEXT", True),
        ("DROP TABLE Orders", True),
        ("SELECT * FROM Orders", False),
        ("INSERT INTO Orders (id) VALUES (1)", False),
        ("UPDATE Orders SET id = 2", False),
    ],
)
def test_raw_sql_notifies_only_for_ddl(mode, backend, sql, expect_tables):
    """S2: CREATE/ALTER/DROP notify the tables list; SELECT/INSERT/UPDATE do not."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)
    queries_uri = _queries_uri(db_path)

    results, uris, _caps = _observe(
        mode,
        [tables_uri, queries_uri],
        [("execute_raw_sql", {"path": db_path, "sql": sql, "confirm": True})],
    )

    assert results[0].is_error is False
    assert uris == ([tables_uri] if expect_tables else [])


@_BOTH_MODES
@pytest.mark.parametrize(
    ("script", "expect_tables"),
    [
        ("SELECT 1; CREATE TABLE T (id INTEGER)", True),
        ("DROP TABLE Orders;", True),
        ("SELECT 1; INSERT INTO Orders (id) VALUES (1)", False),
    ],
)
def test_sql_script_notifies_only_for_ddl(mode, backend, script, expect_tables):
    """S2: ``execute_sql_script`` follows the same DDL-only rule."""
    _adapter, db_path = backend
    tables_uri = _tables_uri(db_path)

    results, uris, _caps = _observe(
        mode,
        [tables_uri],
        [("execute_sql_script", {"path": db_path, "params": {"sql": script}, "confirm": True})],
    )

    assert results[0].is_error is False
    assert uris == ([tables_uri] if expect_tables else [])


# =============================================================================
# S4: capability, URI validation without opening a database
# =============================================================================


@_BOTH_MODES
def test_server_advertises_resources_subscribe_capability(mode, backend):
    """S4: the negotiated server advertises ``resources.subscribe``."""
    _results, _uris, resources_capability = _observe(
        mode,
        [_tables_uri(backend[1])],
        [("get_tables", {"path": backend[1]})],
    )

    assert resources_capability is not None
    assert resources_capability.subscribe is True


@pytest.mark.parametrize(
    "invalid_uri",
    [
        "access://db/x/unknown",
        "access://db/x/tables/extra/segments",
        "access://db//tables",
        "file:///etc/passwd",
    ],
)
def test_legacy_subscribe_rejects_a_uri_outside_the_three_templates(backend, invalid_uri):
    """S4: invalid subscribe URIs are rejected with an error and open nothing."""
    adapter, _db_path = backend

    async def scenario():
        server = build_server("full")
        async with Client(server, mode="legacy") as client:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", MCPDeprecationWarning)
                with pytest.raises(MCPError) as error:
                    await client.subscribe_resource(invalid_uri)
                return error.value

    error = asyncio.run(scenario())

    assert error.code == INVALID_PARAMS
    assert "Unsupported resource URI" in error.message
    assert adapter.connects == []


@pytest.mark.parametrize(
    "invalid_uri",
    [
        "access://db/x/unknown",
        "access://db/x/tables/extra/segments",
        "access://db//tables",
        "file:///etc/passwd",
    ],
)
def test_modern_listen_rejects_a_uri_outside_the_three_templates(backend, invalid_uri):
    """S4: the 2026-07-28 listen route rejects an invalid resource URI too."""
    adapter, _db_path = backend

    async def scenario():
        server = build_server("full")
        async with Client(server, mode="auto") as client:
            with pytest.raises(MCPError) as error:
                async with client.listen(resource_subscriptions=[invalid_uri]):
                    return None
            return error.value

    error = asyncio.run(scenario())

    assert error.code == INVALID_PARAMS
    assert "Unsupported resource URI" in error.message
    assert adapter.connects == []


@_BOTH_MODES
def test_valid_template_uri_is_accepted_without_opening_the_database(mode, backend):
    """S4: subscribing never opens a file, so an outside-allowed path is still accepted."""
    adapter, _db_path = backend
    outside = "C:\\outside\\Secret.accdb"

    results, uris, _caps = _observe(
        mode,
        [
            _tables_uri(outside),
            _table_uri(outside, "Order Details"),
            _queries_uri(outside),
        ],
        [],
    )

    assert results == []
    assert uris == []
    assert adapter.connects == []


# =============================================================================
# S5: notification failures never change the tool result
# =============================================================================


@_BOTH_MODES
def test_send_failure_leaves_the_tool_result_unchanged(mode, backend, monkeypatch):
    """S5: a raising notification send is swallowed; the envelope stays the baseline."""
    _adapter, db_path = backend
    arguments = {
        "path": db_path,
        "params": {"table": "Order Details", "columns": {"id": "Long Integer"}},
        "confirm": True,
    }
    baseline_results, baseline_uris, _caps = _observe(
        mode,
        [],
        [("create_table", arguments)],
    )
    assert baseline_results[0].is_error is False
    assert baseline_uris == []

    async def _raise(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("transport is gone")

    monkeypatch.setattr("mcp.server.mcpserver.Context.notify_resource_updated", _raise)
    monkeypatch.setattr("mcp.server.connection.Connection.send_resource_updated", _raise)

    results, _uris, _caps = _observe(
        mode,
        [_tables_uri(db_path), _table_uri(db_path, "Order Details")],
        [("create_table", arguments)],
    )

    assert results[0].is_error is baseline_results[0].is_error is False
    assert results[0].content[0].text == baseline_results[0].content[0].text


# =============================================================================
# S2: closed, exhaustive classification + S7 digest preserved
# =============================================================================


def test_schema_changing_classification_is_closed_and_exhaustive():
    """S2: every non-READ_ONLY tool is in exactly one classification set."""
    from ms_access_mcp.mcp_tools import _subscriptions

    declared: dict[str, Any] = {}
    for module in _PROFILE_MODULES:
        declared.update(module._TOOLS)
        declared.update(getattr(module, "_DOCUMENTATION_TOOLS", {}))
    non_read = {name for name, (_fn, _description, annotations) in declared.items() if annotations != READ_ONLY}

    schema = set(_subscriptions.SCHEMA_CHANGING_TOOLS)
    non_schema = set(_subscriptions.NON_SCHEMA_CHANGING_TOOLS)

    assert schema.isdisjoint(non_schema)
    assert schema | non_schema == non_read
    assert schema <= set(declared)
    assert non_schema <= set(declared)


def test_full_profile_tools_digest_is_unchanged():
    """S7: the central wrapper publishes a byte-identical ``tools/list``."""

    async def _collect() -> str:
        tools = await build_server("full").list_tools()
        published = [
            {
                "name": tool.name,
                "title": tool.title,
                "inputSchema": tool.input_schema,
                "outputSchema": tool.output_schema,
                "annotations": None if tool.annotations is None else tool.annotations.model_dump(),
            }
            for tool in tools
        ]
        blob = json.dumps(published, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    assert asyncio.run(_collect()) == _FULL_PROFILE_TOOLS_DIGEST
