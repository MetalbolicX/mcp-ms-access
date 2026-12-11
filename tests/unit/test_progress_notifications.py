"""S1-S3: MCP progress notifications for long-running tools.

Spec: ``odd/tasks/progress-notifications.md`` (C4). These tests drive the real
in-memory MCP client (``build_server("full")`` + ``mcp.client.Client``) and observe
only the protocol surface: ``notifications/progress`` delivered to the caller's
``progress_callback``, the ``tools/call`` result envelope, and ``tools/list``.

The transfer itself is the real ``MigrationUseCases.transfer_data`` over a fake
3-table schema, a fake connector and a fake source adapter — the same seams
``tests/unit/test_application_migration.py`` uses, so no Access, ODBC or network
code runs.

Progress numbering used by ``transfer_data``: **1-based**, one notification per
transferred table, ``total`` = number of tables in the schema, and the message names
the table (``"Transferred Customers (1/3)"``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any
from unittest.mock import MagicMock

import anyio
import pytest
from mcp.client import Client
from mcp.server.mcpserver import Context

from ms_access_mcp.application import migration as application_migration
from ms_access_mcp.application.migration import MigrationUseCases
from ms_access_mcp.errors import Ok
from ms_access_mcp.mcp_tools._progress import progress_callback, report_progress
from ms_access_mcp.models import ColumnSchema, TableSchema
from ms_access_mcp.models.migration import ExtractedSchema
from ms_access_mcp.server import build_server

#: S2: three tables, one with a space, so the message has to carry the raw name.
TABLE_NAMES = ("Customers", "Orders", "Order Details")
CONNECTION_STRING = "Driver={ODBC};Database=target.db"

#: S3: the ``tools/list`` digest of the ``full`` profile at the base commit
#: (``feat/progress-notifications`` before this change). Adding progress must not
#: move a single published contract byte.
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"

#: S3: ``transfer_data``'s published ``inputSchema`` before this change, verbatim.
TRANSFER_DATA_INPUT_SCHEMA: dict[str, Any] = {
    "properties": {
        "confirm": {"default": False, "title": "Confirm", "type": "boolean"},
        "params": {
            "anyOf": [{"additionalProperties": True, "type": "object"}, {"type": "null"}],
            "default": None,
            "title": "Params",
        },
        "path": {"title": "Path", "type": "string"},
    },
    "required": ["path"],
    "title": "transfer_dataArguments",
    "type": "object",
}


# =============================================================================
# Fakes and helpers
# =============================================================================


class _FakeConnector:
    """Target-side connector stand-in: records inserts, never touches a database."""

    def __init__(self, connection_string: str = "") -> None:
        self.connection_string = connection_string
        self.rows: dict[str, int] = {}
        self.disconnected = False

    def table_exists(self, table: str) -> bool:
        return table in self.rows

    def create_table(self, ddl: str) -> None:
        return None

    def insert_batch(self, table: str, columns: list[str], rows: list[tuple]) -> int:
        self.rows[table] = self.rows.get(table, 0) + len(rows)
        return len(rows)

    def count_rows(self, table: str) -> int:
        return self.rows.get(table, 0)

    def rollback_table(self, table: str) -> None:
        self.rows.pop(table, None)

    def disconnect(self) -> None:
        self.disconnected = True


class _Recorder:
    """Records every ``notifications/progress`` the client receives (async per SDK)."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.calls.append((progress, total, message))


def _schema() -> dict[str, Any]:
    """The fake extracted schema: three tables, one column each."""
    return ExtractedSchema(
        source="source.accdb",
        tables=[
            TableSchema(
                name=name,
                columns=[ColumnSchema(name="id", source_type="Long Integer")],
                primary_key=[],
                foreign_keys=[],
                indexes=[],
            )
            for name in TABLE_NAMES
        ],
    ).model_dump()


def _transfer_arguments() -> dict[str, Any]:
    """Tool arguments for a 3-table transfer that succeeds without a database."""
    return {
        "path": "source.accdb",
        "params": {
            "target_type": "fake",
            "connection_string": CONNECTION_STRING,
            "schema_json": _schema(),
            "verification_mode": "count-only",
        },
        "confirm": True,
    }


@pytest.fixture(autouse=True)
def _fake_transfer(monkeypatch: pytest.MonkeyPatch) -> list[_FakeConnector]:
    """Route ``transfer_data`` to fake target/source layers and return the connectors.

    ``_resolve_connect_arg`` is stubbed because the tool currently forwards both
    ``connection_string`` and ``connection_ref`` (``""``) to the use case, which
    answers "Ambiguous: both connection_ref and connection_string are set" for every
    well-formed call — a pre-existing defect unrelated to progress (reported, not
    fixed here). Stubbing it keeps this module about notifications.
    """
    connectors: list[_FakeConnector] = []

    def _get_connector(self: MigrationUseCases, target_type: str, connection_string: str) -> Ok:
        connector = _FakeConnector(connection_string)
        connectors.append(connector)
        return Ok(data=connector)

    adapter = MagicMock()
    adapter.iter_query = None
    adapter.execute_query.return_value = {"rows": [{"id": 1}]}

    monkeypatch.setattr(
        MigrationUseCases,
        "_resolve_connect_arg",
        lambda self, connection_string, connection_ref: (CONNECTION_STRING, None),
    )
    monkeypatch.setattr(MigrationUseCases, "_get_connector", _get_connector)
    monkeypatch.setattr(
        application_migration.BackendSelector,
        "get_adapter",
        MagicMock(return_value=adapter),
    )
    return connectors


async def _call_transfer_data(
    *,
    token: str | None = None,
    callback: _Recorder | None = None,
):
    """Call ``transfer_data`` through the in-memory client, optionally asking for progress."""
    meta = None if token is None else {"progressToken": token}
    async with Client(build_server("full")) as client:
        return await client.call_tool(
            "transfer_data",
            _transfer_arguments(),
            progress_callback=callback,
            meta=meta,
        )


def _envelope(result) -> dict[str, Any]:
    """The result's JSON payload with the per-call ``job_id`` removed (it always differs)."""
    payload = json.loads(result.content[0].text)
    job = payload.get("data")
    if isinstance(job, dict):
        job.pop("job_id", None)
    return payload


def _full_profile_contracts() -> tuple[str, dict[str, Any]]:
    """Return the ``tools/list`` digest and the per-tool ``inputSchema`` of ``full``."""

    async def _collect() -> tuple[str, dict[str, Any]]:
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
        return hashlib.sha256(blob.encode()).hexdigest(), {tool.name: tool.input_schema for tool in tools}

    return asyncio.run(_collect())


class _FakeRequestContext:
    """The minimum ``ctx.request_context`` the helper reads: the request ``_meta``."""

    def __init__(self, token: str | None) -> None:
        self.meta: dict[str, Any] | None = None if token is None else {"progress_token": token}


class _FakeContext:
    """A sync-tool ``Context`` stand-in that records what the helper sends."""

    def __init__(self, token: str | None, *, failing: bool = False) -> None:
        self.request_context = _FakeRequestContext(token)
        self.calls: list[tuple[float, float | None, str | None]] = []
        self._failing = failing

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.calls.append((progress, total, message))
        if self._failing:
            raise RuntimeError("the client dropped the progress notification")


def _report_from_worker_thread(ctx: Any, progress: float, total: float | None, message: str) -> None:
    """Call the helper exactly as a sync tool does: on an AnyIO worker thread."""

    async def _scenario() -> None:
        await anyio.to_thread.run_sync(lambda: report_progress(ctx, progress, total, message))

    anyio.run(_scenario)


# =============================================================================
# S2: transfer_data reports one notification per table
# =============================================================================


class TestTransferDataReportsProgress:
    """S2: one notification per transferred table, in order, 1-based, naming the table."""

    def test_one_notification_per_table_in_order(self):
        recorder = _Recorder()

        result = asyncio.run(_call_transfer_data(token="transfer-1", callback=recorder))

        assert [call[0] for call in recorder.calls] == [1, 2, 3]
        assert [call[1] for call in recorder.calls] == [3, 3, 3]
        for table, (_progress, _total, message) in zip(TABLE_NAMES, recorder.calls, strict=True):
            assert message is not None
            assert table in message, f"{table!r} missing from progress message {message!r}"
        assert result.is_error is False
        assert json.loads(result.content[0].text)["data"]["success"] is True

    def test_every_table_is_actually_transferred(self, _fake_transfer):
        asyncio.run(_call_transfer_data(token="transfer-2", callback=_Recorder()))

        assert len(_fake_transfer) == 1
        assert sorted(_fake_transfer[0].rows) == sorted(TABLE_NAMES)

    def test_result_envelope_equals_the_call_without_progress(self):
        with_progress = asyncio.run(_call_transfer_data(token="transfer-3", callback=_Recorder()))
        without_progress = asyncio.run(_call_transfer_data())

        assert _envelope(with_progress) == _envelope(without_progress)
        assert with_progress.is_error is without_progress.is_error is False
        # Only the generated job id may differ, and only inside the payload.
        assert set(with_progress.structured_content) == set(without_progress.structured_content)


# =============================================================================
# S3: no token, no notifications, identical result
# =============================================================================


class TestNoProgressRequested:
    """S3: a call without a progress token behaves exactly as it did before C4."""

    def test_call_without_a_progress_token_sends_nothing(self):
        recorder = _Recorder()

        result = asyncio.run(_call_transfer_data(callback=recorder))

        assert recorder.calls == []
        assert result.is_error is False
        assert json.loads(result.content[0].text)["data"]["success"] is True

    def test_plain_call_envelope_matches_the_snapshot_shape(self):
        result = asyncio.run(_call_transfer_data())

        payload = json.loads(result.content[0].text)
        assert set(payload) == {"success", "data", "rowcount"}
        assert payload["success"] is True
        assert set(payload["data"]) == {"success", "job_id"}
        assert result.structured_content == payload


# =============================================================================
# S1: a failing progress send never fails or changes the tool result
# =============================================================================


class TestProgressFailuresAreSwallowed:
    """S1: progress is best effort — a raising send changes nothing the caller sees."""

    def test_a_failing_progress_send_does_not_change_the_result(self, monkeypatch: pytest.MonkeyPatch):
        async def _raise(self, progress, total=None, message=None):
            raise RuntimeError("transport is gone")

        monkeypatch.setattr(Context, "report_progress", _raise)
        baseline = asyncio.run(_call_transfer_data())

        recorder = _Recorder()
        result = asyncio.run(_call_transfer_data(token="transfer-4", callback=recorder))

        assert recorder.calls == []
        assert result.is_error is False
        assert _envelope(result) == _envelope(baseline)

    def test_helper_swallows_a_failing_send(self):
        ctx = _FakeContext("token-1", failing=True)

        _report_from_worker_thread(ctx, 1, 3, "Transferred Customers (1/3)")

        assert ctx.calls == [(1, 3, "Transferred Customers (1/3)")]

    def test_helper_is_a_noop_without_a_context(self):
        assert report_progress(None, 1, 3, "one") is None
        # A Context built outside a request has no request context to report to.
        assert report_progress(Context(), 1, 3, "one") is None

    def test_helper_is_a_noop_without_a_progress_token(self):
        ctx = _FakeContext(None)

        _report_from_worker_thread(ctx, 1, 3, "one")

        assert ctx.calls == []

    def test_helper_sends_from_a_worker_thread(self):
        """S1/SDK: the sync tool body runs on anyio's worker thread and reaches the loop."""
        ctx = _FakeContext("token-2")

        _report_from_worker_thread(ctx, 2, 3, "two")

        assert ctx.calls == [(2, 3, "two")]

    def test_callback_factory_returns_none_when_nothing_can_be_reported(self):
        assert progress_callback(None) is None
        assert progress_callback(_FakeContext(None)) is None
        assert progress_callback(Context()) is None

    def test_callback_factory_forwards_to_the_context(self):
        """The sync sink is meant to be called from the tool body, i.e. the SDK worker thread."""
        ctx = _FakeContext("token-3")
        callback = progress_callback(ctx)
        assert callback is not None

        async def _scenario() -> None:
            await anyio.to_thread.run_sync(lambda: callback(3, 3, "Transferred Order Details (3/3)"))

        anyio.run(_scenario)

        assert ctx.calls == [(3, 3, "Transferred Order Details (3/3)")]


# =============================================================================
# S3: published contracts are byte-identical (preserve)
# =============================================================================


class TestPublishedContractsUnchanged:
    """S3: the context parameter is not an argument and no tool listing moved."""

    def test_full_profile_tools_list_is_byte_identical(self):
        digest, _schemas = _full_profile_contracts()

        assert digest == FULL_PROFILE_TOOLS_DIGEST

    def test_transfer_data_input_schema_is_unchanged(self):
        _digest, schemas = _full_profile_contracts()

        assert schemas["transfer_data"] == TRANSFER_DATA_INPUT_SCHEMA

    def test_no_tool_publishes_the_context_parameter(self):
        _digest, schemas = _full_profile_contracts()

        offenders = {
            name: sorted(schema.get("properties", {}))
            for name, schema in schemas.items()
            if {"ctx", "context"} & set(schema.get("properties", {}))
        }
        assert offenders == {}


# =============================================================================
# Application layer: the callback is optional and drives the per-table loop
# =============================================================================


class TestApplicationLayerCallback:
    """S2 at the seam the tool uses: a plain callback, nothing MCP-aware."""

    def test_callback_receives_one_call_per_table(self):
        calls: list[tuple[int, int, str]] = []

        result = MigrationUseCases().transfer_data(
            "fake",
            CONNECTION_STRING,
            "source.accdb",
            _schema(),
            verification_mode="count-only",
            confirm=True,
            on_progress=lambda progress, total, message: calls.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert calls == [
            (1, 3, "Transferred Customers (1/3)"),
            (2, 3, "Transferred Orders (2/3)"),
            (3, 3, "Transferred Order Details (3/3)"),
        ]

    def test_without_a_callback_the_transfer_is_unchanged(self, _fake_transfer):
        result = MigrationUseCases().transfer_data(
            "fake",
            CONNECTION_STRING,
            "source.accdb",
            _schema(),
            verification_mode="count-only",
            confirm=True,
        )

        assert isinstance(result, Ok)
        assert result.data["success"] is True
        assert sorted(_fake_transfer[0].rows) == sorted(TABLE_NAMES)
