"""S1-S3/S6-S8: migration tools ask for missing inputs on both protocols.

Spec: ``odd/tasks/mrtr-questions.md`` (T1). Every test drives a real in-memory
``mcp.client.Client`` against ``build_server("migration")`` and observes only the
protocol surface: the elicitation requests the client receives, the ``tools/call``
result envelope, and whether the application seam ran (``MigrationUseCases`` is
stubbed, so no Access database, ODBC driver or network code runs).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import pytest
from mcp.client import Client
from mcp.types import INVALID_REQUEST, ElicitResult, ErrorData, InputRequiredResult
from pydantic import ValidationError

from ms_access_mcp import credentials
from ms_access_mcp.application.migration import MigrationUseCases
from ms_access_mcp.errors import Ok
from ms_access_mcp.mcp_tools._questions import _choice_model
from ms_access_mcp.server import build_server

_MODES = ("legacy", "auto")
CANCELLED: dict[str, Any] = {"success": False, "error": "Cancelled by the user"}
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"
TARGET_TYPES = ["postgres", "mysql", "sqlite", "sqlserver"]

FAKE_STORE: dict[str, str] = {
    "prod_dw": "Driver={SQLite3 ODBC Driver};Database=C:/secret/prod.db;PWD=hunter2",
    "dev_dw": "Driver={SQLite3 ODBC Driver};Database=C:/secret/dev.db;PWD=swordfish",
}
PROFILE_NAMES = list(FAKE_STORE)


class _Elicitor:
    """Client elicitation handler; answers by schema field name."""

    def __init__(
        self,
        *,
        choices: dict[str, str] | None = None,
        actions: dict[str, str] | None = None,
        action: str = "accept",
        approve: bool = True,
        fail: bool = False,
    ) -> None:
        self.choices = choices or {}
        self.actions = actions or {}
        self.action = action
        self.approve = approve
        self.fail = fail
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult | ErrorData:
        self.requests.append((params.message, params.requested_schema))
        if self.fail:
            return ErrorData(code=INVALID_REQUEST, message="elicitation failed")
        properties = params.requested_schema.get("properties", {})
        field = next(iter(properties))
        action = self.actions.get(field, self.action)
        if action != "accept":
            return ElicitResult(action=action, content=None)
        if field == "approve":
            value: Any = self.approve
        elif field in self.choices:
            value = self.choices[field]
        elif "enum" in properties[field]:
            value = properties[field]["enum"][0]
        else:  # pragma: no cover - every question has a known field
            value = True
        return ElicitResult(action="accept", content={field: value})


def _call(
    tool: str,
    arguments: dict[str, Any],
    elicitor: _Elicitor | None = None,
    *,
    mode: str,
    profile: str = "migration",
) -> Any:
    async def scenario() -> Any:
        client = (
            Client(build_server(profile), mode=mode, elicitation_callback=elicitor)
            if elicitor is not None
            else Client(build_server(profile), mode=mode)
        )
        async with client as connected:
            return await connected.call_tool(tool, arguments)

    return asyncio.run(scenario())


def _envelope(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


def _fields(elicitor: _Elicitor) -> list[str]:
    return [next(iter(schema.get("properties", {}))) for _message, schema in elicitor.requests]


@pytest.fixture
def profiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fake credential store: names are exposed, connection strings never are."""
    monkeypatch.setattr(credentials, "list_profiles", lambda: list(PROFILE_NAMES))
    monkeypatch.setattr(credentials, "resolve_profile", lambda name: FAKE_STORE.get(name))
    return list(PROFILE_NAMES)


@pytest.fixture
def migration_body(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    """Replace both application use cases, recording every call."""
    calls: dict[str, list[dict[str, Any]]] = {"upload_schema": [], "transfer_data": []}

    def _upload(self: Any, **kwargs: Any) -> Ok:
        calls["upload_schema"].append(kwargs)
        return Ok(data={"tables_created": 1, "tables_existing": 0, "tables_failed": 0}, rowcount=1)

    def _transfer(self: Any, **kwargs: Any) -> Ok:
        calls["transfer_data"].append(kwargs)
        return Ok(data={"success": True, "job_id": "job-1"}, rowcount=1)

    monkeypatch.setattr(MigrationUseCases, "upload_schema", _upload)
    monkeypatch.setattr(MigrationUseCases, "transfer_data", _transfer)
    return calls


def _arguments(tool: str, params: dict[str, Any], *, confirm: bool | None = True) -> dict[str, Any]:
    arguments: dict[str, Any] = {"path": "C:/data/My Db.accdb", "params": params}
    if confirm is not None:
        arguments["confirm"] = confirm
    return arguments


# =============================================================================
# S1/S2/S3: approve fills the missing input, the body runs once
# =============================================================================


class TestChoiceAnswerModel:
    def test_answer_model_itself_rejects_a_value_outside_the_list(self):
        model = _choice_model("target_type", TARGET_TYPES)

        assert model.model_validate({"target_type": "sqlite"}).target_type == "sqlite"
        with pytest.raises(ValidationError):
            model.model_validate({"target_type": "oracle"})


class TestApproveFillsTheInput:
    """Each question is a fixed choice list; approval fills the input and runs the body once."""

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
    def test_target_type_question_fills_target_type(self, mode, tool, profiles, migration_body):
        answer_key = "connection_ref" if tool == "upload_schema" else "connection_string"
        params: dict[str, Any] = {
            "target_type": "",
            answer_key: "Driver={SQLite3 ODBC Driver};Database=C:/dw/warehouse.db",
            "schema_json": {"source": "a.accdb", "tables": []},
        }
        elicitor = _Elicitor(choices={"target_type": "postgres"})

        result = _call(tool, _arguments(tool, params), elicitor, mode=mode)

        assert _fields(elicitor) == ["target_type"]
        message, schema = elicitor.requests[0]
        assert "postgres" in message and "mysql" in message
        property_schema = schema["properties"]["target_type"]
        assert property_schema["enum"] == TARGET_TYPES
        assert property_schema["type"] == "string"
        assert schema["required"] == ["target_type"]
        assert len(migration_body[tool]) == 1
        assert migration_body[tool][0]["target_type"] == "postgres"
        assert migration_body[tool][0]["confirm"] is True
        assert _envelope(result)["success"] is True

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
    def test_connection_question_fills_connection_ref(self, mode, tool, profiles, migration_body):
        params = {"target_type": "sqlite", "schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor(choices={"connection_ref": "dev_dw"})

        result = _call(tool, _arguments(tool, params), elicitor, mode=mode)

        assert _fields(elicitor) == ["connection_ref"]
        message, schema = elicitor.requests[0]
        assert all(name in message for name in PROFILE_NAMES)
        property_schema = schema["properties"]["connection_ref"]
        assert property_schema["enum"] == PROFILE_NAMES
        assert property_schema["type"] == "string"
        assert schema["required"] == ["connection_ref"]
        assert len(migration_body[tool]) == 1
        assert migration_body[tool][0]["connection_ref"] == "dev_dw"
        assert migration_body[tool][0]["connection_string"] is None
        assert migration_body[tool][0]["target_type"] == "sqlite"
        assert _envelope(result)["success"] is True

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
    def test_question_payload_never_contains_connection_strings(self, mode, tool, profiles, migration_body):
        params = {"target_type": "sqlite", "schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor()

        _call(tool, _arguments(tool, params), elicitor, mode=mode)

        payload = json.dumps(elicitor.requests)
        for secret in FAKE_STORE.values():
            assert secret not in payload
        for fragment in ("PWD=", "hunter2", "swordfish", "Driver=", "Database="):
            assert fragment not in payload
        for name in PROFILE_NAMES:
            assert name in payload


# =============================================================================
# S6: decline, cancel and unknown choices cancel without running the body
# =============================================================================


class TestNonApprovalCancels:
    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_decline_or_cancel_returns_cancelled_and_body_never_runs(
        self, mode, tool, action, profiles, migration_body
    ):
        params = {"target_type": "sqlite", "schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor(action=action)

        result = _call(tool, _arguments(tool, params), elicitor, mode=mode)

        assert _fields(elicitor) == ["connection_ref"]
        assert migration_body[tool] == []
        assert result.is_error is True
        assert result.content[0].text == json.dumps(CANCELLED)
        assert result.structured_content == CANCELLED

    @pytest.mark.parametrize("mode", _MODES)
    def test_unknown_choice_is_cancelled(self, mode, profiles, migration_body):
        params = {"target_type": "sqlite", "schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor(choices={"connection_ref": "not-a-saved-profile"})

        result = _call("upload_schema", _arguments("upload_schema", params), elicitor, mode=mode)

        assert migration_body["upload_schema"] == []
        assert result.is_error is True
        assert _envelope(result) == CANCELLED


# =============================================================================
# S6: fallbacks keep today's exact errors and ask nothing
# =============================================================================


class TestFallbacks:
    @pytest.mark.parametrize("mode", _MODES)
    def test_no_capability_missing_target_type_returns_todays_error(self, mode, profiles, migration_body):
        params = {"target_type": "", "connection_ref": "dev_dw"}

        result = _call("upload_schema", _arguments("upload_schema", params), None, mode=mode)

        assert migration_body["upload_schema"] == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": "target_type is required"}
        assert "MISSING_REQUIRED_CLIENT_CAPABILITY" not in result.content[0].text

    @pytest.mark.parametrize("mode", _MODES)
    def test_no_capability_missing_connection_returns_todays_error(self, mode, profiles, migration_body):
        params = {"target_type": "sqlite"}

        result = _call("transfer_data", _arguments("transfer_data", params), None, mode=mode)

        assert migration_body["transfer_data"] == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": "connection_string is required"}
        assert "MISSING_REQUIRED_CLIENT_CAPABILITY" not in result.content[0].text

    @pytest.mark.parametrize("mode", _MODES)
    def test_inputs_already_given_ask_nothing(self, mode, profiles, migration_body):
        params = {
            "target_type": "sqlite",
            "connection_ref": "prod_dw",
            "schema_json": {"source": "a.accdb", "tables": []},
        }
        elicitor = _Elicitor()

        result = _call("upload_schema", _arguments("upload_schema", params), elicitor, mode=mode)

        assert elicitor.requests == []
        assert len(migration_body["upload_schema"]) == 1
        assert migration_body["upload_schema"][0]["connection_ref"] == "prod_dw"
        assert _envelope(result)["success"] is True

    @pytest.mark.parametrize("mode", _MODES)
    def test_no_profiles_ask_nothing_and_keep_todays_error(self, mode, monkeypatch, migration_body):
        monkeypatch.setattr(credentials, "list_profiles", lambda: [])
        params = {"target_type": "sqlite"}
        elicitor = _Elicitor()

        result = _call("upload_schema", _arguments("upload_schema", params, confirm=True), elicitor, mode=mode)

        assert elicitor.requests == []
        assert migration_body["upload_schema"] == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": "connection_string is required"}

    def test_legacy_failed_ask_falls_back_to_todays_error(self, profiles, migration_body):
        params = {"target_type": "sqlite"}
        elicitor = _Elicitor(fail=True)

        result = _call("upload_schema", _arguments("upload_schema", params), elicitor, mode="legacy")

        assert len(elicitor.requests) == 1
        assert migration_body["upload_schema"] == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": "connection_string is required"}


# =============================================================================
# S7: these questions combine with the confirmation prompt
# =============================================================================


class TestCombinedWithConfirm:
    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
    def test_approving_both_fills_inputs_and_sets_confirm(self, mode, tool, profiles, migration_body):
        params = {"schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor(choices={"target_type": "sqlite", "connection_ref": "prod_dw"})

        result = _call(tool, _arguments(tool, params, confirm=None), elicitor, mode=mode)

        assert sorted(_fields(elicitor)) == ["approve", "connection_ref", "target_type"]
        assert len(migration_body[tool]) == 1
        assert migration_body[tool][0]["confirm"] is True
        assert migration_body[tool][0]["target_type"] == "sqlite"
        assert migration_body[tool][0]["connection_ref"] == "prod_dw"
        assert _envelope(result)["success"] is True

    @pytest.mark.parametrize("mode", _MODES)
    def test_one_cancelled_answer_cancels_the_call(self, mode, profiles, migration_body):
        params = {"schema_json": {"source": "a.accdb", "tables": []}}
        elicitor = _Elicitor(actions={"connection_ref": "cancel"})

        result = _call("upload_schema", _arguments("upload_schema", params, confirm=None), elicitor, mode=mode)

        assert migration_body["upload_schema"] == []
        assert result.is_error is True
        assert _envelope(result) == CANCELLED

    def test_modern_batches_all_questions_in_one_input_required_round(self, profiles, migration_body):
        params = {"schema_json": {"source": "a.accdb", "tables": []}}
        arguments = _arguments("upload_schema", params, confirm=None)

        async def scenario() -> Any:
            client = Client(build_server("migration"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                first = await connected.session.call_tool("upload_schema", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                assert len(first.input_requests) == 3
                responses: dict[str, Any] = {}
                for key, request in first.input_requests.items():
                    properties = request.params.requested_schema.get("properties", {})
                    field = next(iter(properties))
                    if field == "approve":
                        content = {"approve": True}
                    elif field == "target_type":
                        content = {"target_type": "sqlite"}
                    else:
                        content = {"connection_ref": "dev_dw"}
                    responses[key] = ElicitResult(action="accept", content=content)
                assert migration_body["upload_schema"] == []
                resumed = await connected.session.call_tool(
                    "upload_schema",
                    arguments,
                    input_responses=responses,
                    request_state=first.request_state,
                    allow_input_required=True,
                )
                return resumed

        resumed = asyncio.run(scenario())

        assert len(migration_body["upload_schema"]) == 1
        assert migration_body["upload_schema"][0]["target_type"] == "sqlite"
        assert migration_body["upload_schema"][0]["connection_ref"] == "dev_dw"
        assert migration_body["upload_schema"][0]["confirm"] is True
        assert _envelope(resumed)["success"] is True


# =============================================================================
# PRESERVE: explicit inputs still behave exactly as before
# =============================================================================


class TestPreserveExistingInputs:
    @pytest.mark.parametrize("mode", _MODES)
    def test_literal_connection_string_is_never_asked_about(self, mode, profiles, migration_body):
        params = {
            "target_type": "sqlite",
            "connection_string": "Driver={SQLite3 ODBC Driver};Database=C:/dw/warehouse.db",
            "schema_json": {"source": "a.accdb", "tables": []},
        }
        elicitor = _Elicitor()

        result = _call("upload_schema", _arguments("upload_schema", params), elicitor, mode=mode)

        assert elicitor.requests == []
        assert len(migration_body["upload_schema"]) == 1
        assert migration_body["upload_schema"][0]["connection_string"] == params["connection_string"]
        assert _envelope(result)["success"] is True


# =============================================================================
# S8: published contract unchanged
# =============================================================================


class TestPublishedContract:
    def test_full_profile_tools_digest_is_unchanged_and_no_question_param_leaks(self):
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
            properties = tool.input_schema.get("properties", {})
            assert not any(name.startswith("question_") for name in properties), tool.name
