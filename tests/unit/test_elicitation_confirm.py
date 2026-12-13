"""C1 / S1-S6: write tools ask the human through MCP elicitation when ``confirm`` is missing.

Spec: ``odd/tasks/elicitation-confirm.md`` (C1). Every behavioral test drives a real
in-memory MCP client (``build_server(profile)`` + ``mcp.client.Client``) and observes
only the protocol surface: the ``elicitation/create`` request the server sends, the
``tools/call`` result envelope, and whether the tool body ran (a recording stand-in on
the application seam, the same seam ``tests/unit/test_application_migration.py`` uses,
so no Access, ODBC or network code runs).

Expected outcomes, one per spec:

- S1: ``confirm=true`` runs exactly as before and sends no elicitation.
- S2: the gate covers every non-``READ_ONLY`` tool with a ``confirm`` parameter, and a
  ``READ_ONLY`` tool that merely accepts ``confirm`` never asks.
- S3: accept + approve runs the body once with ``confirm=True``; the message names the
  title and path, abbreviates the other arguments and never carries a credential value.
- S4: decline, cancel or accept without approval returns exactly
  ``{"success": false, "error": "Cancelled by the user"}`` and the body never runs.
- S5: no declared capability (or a failing elicitation) leaves today's result untouched
  and sends nothing.
- S6: the ``tools/list`` contract of the ``full`` profile stays byte-identical.
- S8: an unanswered elicitation stops after ``ELICITATION_TIMEOUT_SECONDS`` and takes the
  S5 fallback: today's confirm error, the tool body released, and the session still works.
- S9: a ``path`` that looks like a credential is redacted like every other value; an
  ordinary path is still shown, abbreviated as before.
- S10: a failed or timed-out send logs exactly one warning (tool title + failure kind,
  never argument values); a missing capability and a decline/cancel log nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
from typing import Any

import anyio
import pytest
from mcp.client import Client
from mcp.types import INVALID_REQUEST, ElicitResult, ErrorData

from ms_access_mcp.application.migration import MigrationUseCases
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
from ms_access_mcp.mcp_tools._elicitation import ELICITATION_TIMEOUT_SECONDS, gate_confirm
from ms_access_mcp.mcp_tools._registry import READ_ONLY, derive_title
from ms_access_mcp.server import build_server

_PROFILE_MODULES = (core, automation, maintenance, versioning, ddl, analysis, migration)

#: S4: the verbatim cancellation envelope, rendered exactly as ``to_mcp_result`` does.
CANCELLED: dict[str, Any] = {"success": False, "error": "Cancelled by the user"}

#: S5: the write-policy refusal ``execute_raw_sql`` returns today without ``confirm=True``.
WRITE_POLICY_ERROR = "write policy blocks this; pass confirm=True and enable writes"

#: S6: the ``tools/list`` digest of the ``full`` profile at the base commit
#: (``feat/elicitation-confirm`` before this change), computed with the same formula as
#: ``tests/unit/test_progress_notifications.py``. This change adds no published byte.
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"

#: S2: the number of tools the gate covers on the ``full`` profile (non-READ_ONLY tools
#: with a ``confirm`` parameter, derived from the registry below).
GATED_TOOL_COUNT = 75

#: S3: a long value that must be abbreviated in the message.
_LONG_SCHEMA = {"tables": [{"name": "Baseline" * 30, "columns": [{"name": "id" * 40}]}]}


# =============================================================================
# Client-side elicitation handler and call helper
# =============================================================================


class _Elicitor:
    """Client elicitation handler: records every request, replies with a fixed outcome.

    Providing this callback is also what makes the SDK declare the elicitation
    capability (``mcp/client/session.py`` ``_build_capabilities``), which is the
    precondition for the server-side gate (S5).
    """

    def __init__(self, *, action: str = "accept", approve: bool = True, fail: bool = False) -> None:
        self.action = action
        self.approve = approve
        self.fail = fail
        #: ``(message, requested_schema)`` per elicitation/create the server sent.
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult | ErrorData:
        self.requests.append((params.message, params.requested_schema))
        if self.fail:
            return ErrorData(code=INVALID_REQUEST, message="elicitation failed")
        content = {"approve": self.approve} if self.action == "accept" else None
        return ElicitResult(action=self.action, content=content)


def _call(
    profile: str,
    tool: str,
    arguments: dict[str, Any],
    elicitor: _Elicitor | None = None,
    *,
    mode: str = "legacy",
) -> Any:
    """Call *tool* once through an in-memory client, optionally declaring elicitation.

    ``mode="legacy"`` is the negotiated protocol real MCP clients use today: it is the
    mode whose transport still carries a server-initiated request. At modern versions
    the SDK raises ``NoBackChannelError`` for ``elicitation/create``, which is S5's
    fallback (covered by its own test).
    """

    async def scenario() -> Any:
        client = (
            Client(build_server(profile), mode=mode, elicitation_callback=elicitor)
            if elicitor
            else Client(build_server(profile), mode=mode)
        )
        async with client as connected:
            return await connected.call_tool(tool, arguments)

    return asyncio.run(scenario())


class _SilentThenApprovingElicitor:
    """S8: never answers the first request, approves every later one."""

    def __init__(self) -> None:
        #: The message of every elicitation/create the server sent.
        self.requests: list[str] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult:
        self.requests.append(params.message)
        if len(self.requests) == 1:
            # A client that declared the capability and never answers; the gate must
            # enforce its own deadline instead of holding this worker thread forever.
            await anyio.Event().wait()
        return ElicitResult(action="accept", content={"approve": True})


#: S10: the module logger that must carry the one warning.
_MODULE_LOGGER = "ms_access_mcp.mcp_tools._elicitation"

#: S8: a value the timeout warning must never echo.
_TIMEOUT_SQL = "SELECT secret_column FROM timeout_marker"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the gate's own WARNING records (caplog must be at WARNING or lower)."""
    return [record for record in caplog.records if record.levelno == logging.WARNING and record.name == _MODULE_LOGGER]


def _message_for_path(path: str) -> str:
    """S9: the elicitation message a call with *path* produces."""
    elicitor = _Elicitor(approve=True)

    _call("core", "execute_raw_sql", {"path": path, "sql": "SELECT 1"}, elicitor)

    assert len(elicitor.requests) == 1
    return elicitor.requests[0][0]


def _envelope(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


def _declared_tools() -> dict[str, Any]:
    """Every ``(fn, description, annotations)`` entry the profile modules declare."""
    declared: dict[str, Any] = {}
    for module in _PROFILE_MODULES:
        declared.update(module._TOOLS)
        declared.update(getattr(module, "_DOCUMENTATION_TOOLS", {}))
    return declared


def _expected_gated_tools() -> set[str]:
    """S2: non-READ_ONLY tools whose signature carries a ``confirm`` parameter."""
    return {
        name
        for name, (fn, _description, annotations) in _declared_tools().items()
        if annotations != READ_ONLY and "confirm" in inspect.signature(fn).parameters
    }


def _upload_arguments(confirm: bool | None = None) -> dict[str, Any]:
    """Arguments for ``upload_schema`` that reach the (stubbed) use case without a database."""
    arguments: dict[str, Any] = {
        "path": "C:/data/My Db.accdb",
        "params": {
            "target_type": "sqlite",
            "connection_string": "Driver={SQLite3 ODBC Driver};Database=C:/dw/warehouse.db",
            "schema_json": {"tables": []},
        },
    }
    if confirm is not None:
        arguments["confirm"] = confirm
    return arguments


@pytest.fixture
def upload_body(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace the application use case ``upload_schema`` calls, recording every invocation."""
    calls: list[dict[str, Any]] = []

    def _record(self: Any, **kwargs: Any) -> Ok:
        calls.append(kwargs)
        return Ok(data={"tables_created": 1, "tables_existing": 0, "tables_failed": 0}, rowcount=1)

    monkeypatch.setattr(MigrationUseCases, "upload_schema", _record)
    return calls


# =============================================================================
# S1: confirm=true runs as before and asks nothing
# =============================================================================


class TestConfirmTrueSkipsTheGate:
    """S1: a call that passes ``confirm=true`` behaves exactly like today."""

    def test_no_elicitation_is_sent(self):
        elicitor = _Elicitor()

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1", "confirm": True}, elicitor)

        assert elicitor.requests == []
        # The body ran past the gate: "Not connected" is the SQL engine's answer, not
        # the write-policy refusal.
        assert _envelope(result) == {"success": False, "error": "Not connected"}
        # ... and it is the unmodified tool body's own result.
        direct = core.execute_raw_sql(path="", sql="SELECT 1", confirm=True)
        assert result.content[0].text == direct.content[0].text
        assert result.is_error == direct.is_error

    def test_confirm_true_reaches_the_body_unchanged(self, upload_body):
        elicitor = _Elicitor()

        result = _call("migration", "upload_schema", _upload_arguments(confirm=True), elicitor)

        assert elicitor.requests == []
        assert len(upload_body) == 1
        assert upload_body[0]["confirm"] is True
        assert _envelope(result)["success"] is True


# =============================================================================
# S3: accept with approval runs the body once, with confirm=True
# =============================================================================


class TestAcceptedApprovalRunsTheTool:
    """S3: one elicitation, then the normal call with ``confirm=True``."""

    def test_accept_approve_runs_the_body_once_with_confirm_true(self, upload_body):
        elicitor = _Elicitor(approve=True)

        result = _call("migration", "upload_schema", _upload_arguments(), elicitor)

        assert len(elicitor.requests) == 1
        assert len(upload_body) == 1
        assert upload_body[0]["confirm"] is True
        # Every other argument still reaches the tool exactly as passed.
        assert upload_body[0]["connection_string"] == "Driver={SQLite3 ODBC Driver};Database=C:/dw/warehouse.db"
        assert _envelope(result) == {
            "success": True,
            "data": {"tables_created": 1, "tables_existing": 0, "tables_failed": 0},
            "rowcount": 1,
        }
        assert result.is_error is False

    def test_explicit_confirm_false_asks_too(self, upload_body):
        elicitor = _Elicitor(approve=True)

        _call("migration", "upload_schema", _upload_arguments(confirm=False), elicitor)

        assert len(elicitor.requests) == 1
        assert len(upload_body) == 1

    def test_the_question_is_one_required_boolean(self, upload_body):
        elicitor = _Elicitor(approve=True)

        _call("migration", "upload_schema", _upload_arguments(), elicitor)

        _message, schema = elicitor.requests[0]
        assert schema["required"] == ["approve"]
        assert list(schema["properties"]) == ["approve"]
        assert schema["properties"]["approve"]["type"] == "boolean"


# =============================================================================
# S4: anything but approval cancels the call
# =============================================================================


class TestNotApprovedCancels:
    """S4: decline, cancel and accept-without-approval return the exact cancellation."""

    @pytest.mark.parametrize(
        ("action", "approve"),
        [("decline", True), ("cancel", True), ("accept", False)],
        ids=["decline", "cancel", "accept-without-approval"],
    )
    def test_cancelled_envelope_and_body_never_runs(self, upload_body, action, approve):
        elicitor = _Elicitor(action=action, approve=approve)

        result = _call("migration", "upload_schema", _upload_arguments(confirm=False), elicitor)

        assert len(elicitor.requests) == 1
        assert upload_body == []
        assert result.is_error is True
        assert result.content[0].text == json.dumps(CANCELLED)
        assert result.structured_content == CANCELLED

    def test_cancellation_does_not_depend_on_the_body(self):
        """The envelope is the gate's own result, not a tool body's refusal."""
        elicitor = _Elicitor(action="cancel")

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1"}, elicitor)

        assert result.is_error is True
        assert _envelope(result) == CANCELLED
        assert WRITE_POLICY_ERROR not in result.content[0].text


# =============================================================================
# S5: no capability or a failing elicitation -> exactly today's behavior
# =============================================================================


class TestFallbackToTodaysBehavior:
    """S5: without a working elicitation the tool runs with ``confirm`` as passed."""

    def test_client_without_elicitation_capability_is_never_asked(self, monkeypatch: pytest.MonkeyPatch):
        attempted: list[str] = []

        async def _spy(self: Any, message: str, requested_schema: Any, related_request_id: Any = None) -> Any:
            attempted.append(message)
            return ElicitResult(action="cancel", content=None)

        monkeypatch.setattr("mcp.server.session.ServerSession.elicit_form", _spy)

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1"})

        assert attempted == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}

    def test_failing_elicitation_falls_back_to_todays_result(self):
        elicitor = _Elicitor(fail=True)

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1"}, elicitor)

        # The gate tried, the RPC failed, and the tool ran with confirm as passed.
        assert len(elicitor.requests) == 1
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}

    def test_modern_client_without_a_back_channel_falls_back(self):
        """At ``2026-07-28`` the SDK has no server-initiated request at all."""
        elicitor = _Elicitor(approve=True)

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1"}, elicitor, mode="auto")

        # The request could not be sent (NoBackChannelError), so the callback never saw
        # it and the caller gets exactly today's confirm error.
        assert elicitor.requests == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}


# =============================================================================
# S2: read-only tools never ask, and the gate covers exactly the write tools
# =============================================================================


class TestReadOnlyToolsNeverAsk:
    """S2: a READ_ONLY tool that merely accepts ``confirm`` is not gated."""

    def test_get_migration_status_is_not_gated(self):
        elicitor = _Elicitor()

        result = _call("migration", "get_migration_status", {"path": "", "params": {}}, elicitor)

        assert elicitor.requests == []
        # Today's result, unchanged: the read body ran and reported its own missing argument.
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": "job_id is required"}


class TestGateSet:
    """S2: the gate is exactly {non-READ_ONLY tools with a confirm parameter}."""

    def test_gated_set_is_derived_from_the_registry(self):
        declared = _declared_tools()
        gated = _expected_gated_tools()
        with_confirm = {
            name
            for name, (fn, _description, _annotations) in declared.items()
            if "confirm" in inspect.signature(fn).parameters
        }
        read_only_with_confirm = {name for name in with_confirm if declared[name][2] == READ_ONLY}

        assert set(declared) == {tool.name for tool in asyncio.run(build_server("full").list_tools())}
        assert len(with_confirm) == 110
        assert len(gated) == GATED_TOOL_COUNT
        assert gated == with_confirm - read_only_with_confirm
        # The gate is the registry's decision: the helper wraps exactly the tools that
        # have a confirm parameter, and the READ_ONLY classification keeps the rest out.
        for name, (fn, _description, _annotations) in declared.items():
            wrapped = gate_confirm(fn, title=derive_title(name))
            assert (wrapped is not fn) is (name in with_confirm), name

    def test_writes_are_gated_and_reads_with_confirm_are_not(self):
        gated = _expected_gated_tools()

        assert {"execute_raw_sql", "upload_schema", "transfer_data", "documentation_save"} <= gated
        assert gated.isdisjoint({"get_migration_status", "is_connected", "get_forms", "get_er_diagram"})


# =============================================================================
# S3: the message names the title and path, abbreviates the rest, leaks no credential
# =============================================================================


class TestElicitationMessage:
    """S3: title + path + abbreviated arguments, with credential values removed."""

    @staticmethod
    def _message(monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any]]:
        calls: list[dict[str, Any]] = []

        def _record(self: Any, **kwargs: Any) -> Ok:
            calls.append(kwargs)
            return Ok(data={}, rowcount=0)

        monkeypatch.setattr(MigrationUseCases, "upload_schema", _record)
        elicitor = _Elicitor(approve=True)
        arguments = _upload_arguments()
        arguments["params"] = {
            "target_type": "sqlite",
            # Every credential shape the gate must never echo:
            "connection_string": "Driver={SQL Server};Server=dw;PWD=hunter2",
            "connection_ref": "prod-dw",
            "password": "hunter2",
            "schema_json": _LONG_SCHEMA,
        }
        _call("migration", "upload_schema", arguments, elicitor)
        message, _schema = elicitor.requests[0]
        return message, calls

    def test_names_the_title_and_the_path(self, monkeypatch):
        message, _calls = self._message(monkeypatch)

        assert derive_title("upload_schema") == "Upload Schema"
        assert "Upload Schema" in message
        assert "C:/data/My Db.accdb" in message

    def test_never_carries_a_credential_value(self, monkeypatch):
        message, _calls = self._message(monkeypatch)

        for secret in ("hunter2", "PWD=", "Driver={SQL Server}", "prod-dw", "Database=C:/dw/warehouse.db"):
            assert secret not in message
        assert "<redacted>" in message

    def test_abbreviates_the_other_arguments(self, monkeypatch):
        message, _calls = self._message(monkeypatch)

        assert "params=" in message
        # The long nested schema is shortened, so the message stays a short question.
        assert "..." in message
        assert "Baseline" not in message
        assert len(message) < 500


# =============================================================================
# S9: the path is screened like every other argument, and still shown
# =============================================================================


class TestPathScreening:
    """S9: a credential-shaped path is redacted; an ordinary path is still shown."""

    def test_credential_shaped_path_is_redacted(self):
        message = _message_for_path("C:/data/PWD=hunter2/Db.accdb")

        assert "path=<redacted>" in message
        assert "hunter2" not in message
        # The whole value is replaced, not just the credential part of it.
        assert "Db.accdb" not in message

    def test_ordinary_path_is_still_shown(self):
        message = _message_for_path("C:/data/My Db.accdb")

        assert "path=C:/data/My Db.accdb" in message
        assert "<redacted>" not in message

    def test_ordinary_long_path_is_still_abbreviated(self):
        message = _message_for_path("C:/data/" + "nested/" * 20 + "My Db.accdb")

        assert "path=C:/data/nested/" in message
        assert message.count("nested/") < 20
        assert "..." in message
        assert "<redacted>" not in message


# =============================================================================
# S8: the elicitation has a deadline and the fallback releases the worker
# =============================================================================


class TestElicitationDeadline:
    """S8: an unanswered request times out into the S5 fallback and cancels cleanly."""

    def test_deadline_is_five_minutes(self):
        assert ELICITATION_TIMEOUT_SECONDS == 300

    def test_timeout_takes_the_fallback_and_the_session_still_works(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        monkeypatch.setattr(f"{_MODULE_LOGGER}.ELICITATION_TIMEOUT_SECONDS", 0.2)
        elicitor = _SilentThenApprovingElicitor()
        arguments = {"path": "", "sql": _TIMEOUT_SQL}

        async def scenario() -> tuple[Any, Any, float]:
            client = Client(build_server("core"), mode="legacy", elicitation_callback=elicitor)
            async with client as connected:
                started = time.monotonic()
                timed_out = await connected.call_tool("execute_raw_sql", arguments)
                elapsed = time.monotonic() - started
                approved = await connected.call_tool("execute_raw_sql", arguments)
                return timed_out, approved, elapsed

        with caplog.at_level(logging.WARNING):
            timed_out, approved, elapsed = asyncio.run(scenario())

        # The gate stopped waiting and left the call exactly as today (S5).
        assert elapsed < 5
        assert _envelope(timed_out) == {"success": False, "error": WRITE_POLICY_ERROR}
        assert timed_out.is_error is True
        # The same client still works: the second request is answered and runs the body.
        assert len(elicitor.requests) == 2
        assert _envelope(approved) == {"success": False, "error": "Not connected"}
        # One warning names the tool and the failure kind, never the arguments.
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert derive_title("execute_raw_sql") in text
        assert "timeout" in text
        assert _TIMEOUT_SQL not in text
        assert "secret_column" not in text


# =============================================================================
# S10: failed or timed-out sends log one warning; capability/decline/cancel do not
# =============================================================================


class TestGateLogging:
    """S10: one warning per failure, naming the title and kind, never values."""

    def test_send_failure_logs_one_warning_with_the_exception_class(self, caplog: pytest.LogCaptureFixture):
        elicitor = _Elicitor(fail=True)

        with caplog.at_level(logging.WARNING):
            result = _call("core", "execute_raw_sql", {"path": "", "sql": _TIMEOUT_SQL}, elicitor)

        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        text = warnings[0].getMessage()
        assert derive_title("execute_raw_sql") in text
        # The SDK surfaces the client's error as ``MCPError``.
        assert "MCPError" in text
        assert _TIMEOUT_SQL not in text
        assert "secret_column" not in text

    def test_client_without_the_capability_logs_nothing(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING):
            result = _call("core", "execute_raw_sql", {"path": "", "sql": _TIMEOUT_SQL})

        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}
        assert _warnings(caplog) == []

    def test_decline_and_cancel_log_nothing(self, caplog: pytest.LogCaptureFixture):
        for action in ("decline", "cancel"):
            caplog.clear()
            elicitor = _Elicitor(action=action, approve=True)

            with caplog.at_level(logging.WARNING):
                result = _call("core", "execute_raw_sql", {"path": "", "sql": _TIMEOUT_SQL}, elicitor)

            assert _envelope(result) == CANCELLED
            assert _warnings(caplog) == []


# =============================================================================
# PRESERVE (C4): the wrapper still delivers the context transfer_data needs
# =============================================================================


class TestTransferDataKeepsItsContext:
    """PRESERVE (C4/S2): a tool that declares its own ``ctx`` still receives it."""

    def test_progress_still_reaches_the_client(self, monkeypatch: pytest.MonkeyPatch):
        def _record(self: Any, **kwargs: Any) -> Ok:
            reported = kwargs["on_progress"]
            assert reported is not None
            reported(1, 1, "Transferred Customers (1/1)")
            return Ok(data={"job_id": "job"}, rowcount=1)

        monkeypatch.setattr(MigrationUseCases, "transfer_data", _record)
        received: list[tuple[float, float | None, str | None]] = []

        async def _progress(progress: float, total: float | None, message: str | None) -> None:
            received.append((progress, total, message))

        async def scenario() -> Any:
            server = build_server("migration")
            async with Client(server, mode="legacy") as connected:
                return await connected.call_tool(
                    "transfer_data",
                    {
                        "path": "source.accdb",
                        "params": {
                            "target_type": "fake",
                            "connection_string": "Driver={Fake}",
                            "schema_json": {"source": "source.accdb", "tables": []},
                        },
                        "confirm": True,
                    },
                    progress_callback=_progress,
                    meta={"progressToken": "transfer-1"},
                )

        result = asyncio.run(scenario())

        assert received == [(1.0, 1.0, "Transferred Customers (1/1)")]
        assert result.is_error is False


# =============================================================================
# S6: the published contract is unchanged
# =============================================================================


class TestPublishedContractUnchanged:
    """S6: ``tools/list`` stays byte-identical for the whole ``full`` profile."""

    def test_full_profile_tools_digest_is_unchanged(self):
        tools = asyncio.run(build_server("full").list_tools())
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
        digest = hashlib.sha256(blob.encode()).hexdigest()

        assert len(tools) == 131
        assert digest == FULL_PROFILE_TOOLS_DIGEST

    def test_confirm_keeps_its_default_and_is_still_the_only_argument_schema(self):
        tools = {tool.name: tool for tool in asyncio.run(build_server("full").list_tools())}
        schema = tools["execute_raw_sql"].input_schema

        assert schema["properties"]["confirm"]["default"] is False
        assert schema["required"] == ["path", "sql"]
        # The wrapper's injected Context never reaches the published schema.
        assert set(schema["properties"]) == {"path", "sql", "confirm"}
