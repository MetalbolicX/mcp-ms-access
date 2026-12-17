"""C3 / S1-S9: the confirm gate asks on both protocol paths.

Spec: ``odd/tasks/mrtr-confirm.md``. On ``2025-11-25`` the question is still sent
mid-call; on ``2026-07-28`` the same question rides ``InputRequiredResult`` and the
client retries with ``inputResponses``/``requestState``. Every behavioral test drives
a real in-memory MCP client (``build_server(profile)`` + ``mcp.client.Client``) and
observes only the protocol surface: the elicitation request the client receives, the
``tools/call`` result envelope, and whether the application seam ran.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, ElicitResult, InputRequiredResult

from ms_access_mcp.application.migration import MigrationUseCases
from ms_access_mcp.errors import Ok
from ms_access_mcp.server import build_server

_MODES = ("legacy", "auto")
_LEGACY = "2025-11-25"
_MODERN = "2026-07-28"

CANCELLED: dict[str, Any] = {"success": False, "error": "Cancelled by the user"}
WRITE_POLICY_ERROR = "write policy blocks this; pass confirm=True and enable writes"
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"


class _Elicitor:
    """Client elicitation handler: records every request and replies with one outcome."""

    def __init__(self, *, action: str = "accept", approve: bool = True) -> None:
        self.action = action
        self.approve = approve
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult:
        self.requests.append((params.message, params.requested_schema))
        content = {"approve": self.approve} if self.action == "accept" else None
        return ElicitResult(action=self.action, content=content)


def _call(
    profile: str,
    tool: str,
    arguments: dict[str, Any],
    elicitor: _Elicitor | None = None,
    *,
    mode: str,
) -> Any:
    async def scenario() -> Any:
        client = (
            Client(build_server(profile), mode=mode, elicitation_callback=elicitor)
            if elicitor is not None
            else Client(build_server(profile), mode=mode)
        )
        async with client as connected:
            assert connected.protocol_version == (_LEGACY if mode == "legacy" else _MODERN)
            return await connected.call_tool(tool, arguments)

    return asyncio.run(scenario())


def _envelope(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


def _upload_arguments(confirm: bool | None = None) -> dict[str, Any]:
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
    """Replace the application use case ``upload_schema`` calls, recording invocations."""
    calls: list[dict[str, Any]] = []

    def _record(self: Any, **kwargs: Any) -> Ok:
        calls.append(kwargs)
        return Ok(data={"tables_created": 1, "tables_existing": 0, "tables_failed": 0}, rowcount=1)

    monkeypatch.setattr(MigrationUseCases, "upload_schema", _record)
    return calls


class TestApprovalOnBothProtocols:
    """S1-S3/S5: approve runs the body once with confirm, decline/cancel never runs it."""

    @pytest.mark.parametrize("mode", _MODES)
    def test_approve_runs_the_body_once_with_confirm_true(self, mode, upload_body):
        elicitor = _Elicitor(approve=True)

        result = _call("migration", "upload_schema", _upload_arguments(), elicitor, mode=mode)

        assert len(elicitor.requests) == 1
        assert len(upload_body) == 1
        assert upload_body[0]["confirm"] is True
        assert upload_body[0]["connection_string"] == "Driver={SQLite3 ODBC Driver};Database=C:/dw/warehouse.db"
        assert _envelope(result) == {
            "success": True,
            "data": {"tables_created": 1, "tables_existing": 0, "tables_failed": 0},
            "rowcount": 1,
        }
        assert result.is_error is False

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize(
        ("action", "approve"),
        [("decline", True), ("cancel", True), ("accept", False)],
        ids=["decline", "cancel", "accept-without-approval"],
    )
    def test_non_approval_cancels_without_running_the_body(self, mode, upload_body, action, approve):
        elicitor = _Elicitor(action=action, approve=approve)

        result = _call("migration", "upload_schema", _upload_arguments(confirm=False), elicitor, mode=mode)

        assert len(elicitor.requests) == 1
        assert upload_body == []
        assert result.is_error is True
        assert result.content[0].text == json.dumps(CANCELLED)
        assert result.structured_content == CANCELLED

    @pytest.mark.parametrize("mode", _MODES)
    def test_confirm_true_asks_nothing(self, mode, upload_body):
        elicitor = _Elicitor()

        result = _call("migration", "upload_schema", _upload_arguments(confirm=True), elicitor, mode=mode)

        assert elicitor.requests == []
        assert len(upload_body) == 1
        assert upload_body[0]["confirm"] is True
        assert _envelope(result)["success"] is True

    @pytest.mark.parametrize("mode", _MODES)
    def test_question_text_and_schema_are_the_same(self, mode, upload_body):
        elicitor = _Elicitor(approve=True)

        _call("migration", "upload_schema", _upload_arguments(), elicitor, mode=mode)

        message, schema = elicitor.requests[0]
        assert "Upload Schema" in message
        assert "C:/data/My Db.accdb" in message
        for secret in ("Driver={SQLite3 ODBC Driver}", "Database=C:/dw/warehouse.db"):
            assert secret not in message
        assert schema["required"] == ["approve"]
        assert list(schema["properties"]) == ["approve"]
        assert schema["properties"]["approve"]["type"] == "boolean"


class TestFallbackOnBothProtocols:
    """S4: no declared capability leaves today's confirm error, never a protocol error."""

    @pytest.mark.parametrize("mode", _MODES)
    def test_client_without_elicitation_capability_is_never_asked(self, mode, monkeypatch):
        attempted: list[str] = []

        async def _spy(self: Any, message: str, requested_schema: Any, related_request_id: Any = None) -> Any:
            attempted.append(message)
            return ElicitResult(action="cancel", content=None)

        monkeypatch.setattr("mcp.server.session.ServerSession.elicit_form", _spy)

        result = _call("core", "execute_raw_sql", {"path": "", "sql": "SELECT 1"}, None, mode=mode)

        assert attempted == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": WRITE_POLICY_ERROR}
        assert "MISSING_REQUIRED_CLIENT_CAPABILITY" not in result.content[0].text


class TestModernMultiRoundTrip:
    """S1/S6: ``2026-07-28`` returns InputRequiredResult and resumes on approval."""

    def test_modern_returns_input_required_result_and_resumes_with_approval(self, upload_body):
        async def scenario() -> tuple[Any, Any]:
            client = Client(build_server("migration"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                assert connected.protocol_version == _MODERN
                arguments = _upload_arguments()
                first = await connected.session.call_tool("upload_schema", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                assert first.request_state
                assert len(first.input_requests) == 1
                request = next(iter(first.input_requests.values()))
                assert "Upload Schema" in request.params.message
                assert request.params.requested_schema["required"] == ["approve"]
                assert upload_body == []
                responses = {
                    key: ElicitResult(action="accept", content={"approve": True}) for key in first.input_requests
                }
                resumed = await connected.session.call_tool(
                    "upload_schema",
                    arguments,
                    input_responses=responses,
                    request_state=first.request_state,
                    allow_input_required=True,
                )
                return first, resumed

        first, resumed = asyncio.run(scenario())

        assert isinstance(first, InputRequiredResult)
        assert len(upload_body) == 1
        assert upload_body[0]["confirm"] is True
        assert _envelope(resumed)["success"] is True

    def test_tampered_request_state_is_rejected_without_running_the_body(self, upload_body):
        async def scenario() -> MCPError:
            client = Client(build_server("migration"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                arguments = _upload_arguments()
                first = await connected.session.call_tool("upload_schema", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                with pytest.raises(MCPError) as caught:
                    await connected.call_tool("upload_schema", arguments, request_state="tampered-state")
                return caught.value

        error = asyncio.run(scenario())

        assert error.code == INVALID_PARAMS
        assert upload_body == []

    def test_expired_request_state_is_rejected_without_running_the_body(
        self, monkeypatch: pytest.MonkeyPatch, upload_body
    ):
        original_time = time.time

        async def scenario() -> MCPError:
            client = Client(build_server("migration"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                arguments = _upload_arguments()
                first = await connected.session.call_tool("upload_schema", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                assert first.request_state
                monkeypatch.setattr("mcp.server.request_state.time.time", lambda: original_time() + 1000)
                with pytest.raises(MCPError) as caught:
                    await connected.call_tool("upload_schema", arguments, request_state=first.request_state)
                return caught.value

        error = asyncio.run(scenario())

        assert error.code == INVALID_PARAMS
        assert upload_body == []


class TestPublishedContract:
    """S7: the full-profile tools/list digest stays unchanged and no gate parameter leaks."""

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
        for tool in tools:
            assert "ctx" not in tool.input_schema.get("properties", {}), tool.name
