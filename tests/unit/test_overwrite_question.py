"""S4-S8, S10: ``documentation_save`` asks before overwriting on both protocols.

Spec: ``odd/tasks/mrtr-questions.md`` (T2/T4). Every test drives a real in-memory
``mcp.client.Client`` against ``build_server("analysis")`` with a temporary
destination and the operator doc-write switch set, so no real database or driver
runs. The overwrite question shows a private HMAC code for the current file version,
while approval saves with ``overwrite=True`` plus the server's real question-time
SHA-256 fingerprint.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.types import INVALID_REQUEST, ElicitResult, ErrorData, InputRequiredResult

from ms_access_mcp.mcp_tools.analysis import _overwrite_question_binding
from ms_access_mcp.server import build_server

_MODES = ("legacy", "auto")
CANCELLED: dict[str, Any] = {"success": False, "error": "Cancelled by the user"}
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"
_VERSION_CODE_RE = re.compile(r"^Overwrite .*\? \(file version ([0-9a-f]{12})\)$")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
NEW_TEXT = "# New report\n"
NEW_REPORT = {
    "schema": "access.documentation.report/1",
    "kind": "database",
    "markdown": NEW_TEXT,
    "status": "complete",
    "coverage": {},
    "sha256": hashlib.sha256(NEW_TEXT.encode("utf-8")).hexdigest(),
}
OLD_TEXT = "old report\n"


class _Elicitor:
    """Client elicitation handler, distinguishing the overwrite question by its message."""

    def __init__(
        self,
        *,
        action: str = "accept",
        approve: bool = True,
        overwrite_action: str | None = None,
        overwrite_approve: bool | None = None,
        fail: bool = False,
        on_overwrite: Callable[[], None] | None = None,
    ) -> None:
        self.action = action
        self.approve = approve
        self.overwrite_action = overwrite_action
        self.overwrite_approve = overwrite_approve
        self.fail = fail
        self.on_overwrite = on_overwrite
        self.requests: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, context: Any, params: Any) -> ElicitResult | ErrorData:
        self.requests.append((params.message, params.requested_schema))
        if self.fail:
            return ErrorData(code=INVALID_REQUEST, message="elicitation failed")
        is_overwrite = params.message.startswith("Overwrite ")
        if is_overwrite and self.on_overwrite is not None:
            self.on_overwrite()
        action = (self.overwrite_action if is_overwrite and self.overwrite_action else None) or self.action
        if action != "accept":
            return ElicitResult(action=action, content=None)
        approve = self.overwrite_approve if is_overwrite and self.overwrite_approve is not None else self.approve
        return ElicitResult(action="accept", content={"approve": approve})


def _call(arguments: dict[str, Any], elicitor: _Elicitor | None, *, mode: str) -> Any:
    async def scenario() -> Any:
        client = (
            Client(build_server("analysis"), mode=mode, elicitation_callback=elicitor)
            if elicitor is not None
            else Client(build_server("analysis"), mode=mode)
        )
        async with client as connected:
            return await connected.call_tool("documentation_save", arguments)

    return asyncio.run(scenario())


def _arguments(
    destination: Path,
    *,
    confirm: bool = True,
    overwrite: bool | None = None,
    expected_fingerprint: str | None = None,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "report": NEW_REPORT,
        "output_path": str(destination),
        "confirm": confirm,
    }
    if overwrite is not None:
        arguments["overwrite"] = overwrite
    if expected_fingerprint is not None:
        arguments["expected_fingerprint"] = expected_fingerprint
    return arguments


def _envelope(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


def _version_code(message: str) -> str:
    """Return the 12-hex private version code from an overwrite question."""
    match = _VERSION_CODE_RE.match(message)
    assert match is not None, message
    return match.group(1)


@pytest.fixture
def doc_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("ACCESS_MCP_ALLOW_DOC_WRITE", "1")
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    return tmp_path


def _existing(tmp_path: Path) -> Path:
    destination = tmp_path / "report.md"
    destination.write_text(OLD_TEXT, encoding="utf-8")
    return destination


# =============================================================================
# S4/S5: approval overwrites once with the question-time fingerprint
# =============================================================================


class TestApproveOverwrites:
    @pytest.mark.parametrize("mode", _MODES)
    def test_approve_overwrites_the_existing_destination(self, mode, doc_env):
        destination = _existing(doc_env)
        fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
        elicitor = _Elicitor(approve=True)

        result = _call(_arguments(destination), elicitor, mode=mode)

        assert len(elicitor.requests) == 1
        message, schema = elicitor.requests[0]
        code = _version_code(message)
        assert len(code) == 12
        assert message == f"Overwrite {destination}? (file version {code})"
        assert fingerprint not in message
        assert fingerprint not in json.dumps([message, schema])
        assert _SHA256_RE.search(message) is None
        assert schema["required"] == ["approve"]
        assert schema["properties"]["approve"]["type"] == "boolean"
        assert result.is_error is False
        assert _envelope(result)["success"] is True
        assert destination.read_text(encoding="utf-8") == NEW_TEXT
        assert _envelope(result)["data"]["sha256"] == hashlib.sha256(NEW_TEXT.encode("utf-8")).hexdigest()

    def test_same_file_gives_the_same_code_within_one_server_run(self, doc_env):
        destination = _existing(doc_env)
        arguments = _arguments(destination)

        async def scenario() -> tuple[str, str]:
            client = Client(build_server("analysis"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                first = await connected.session.call_tool("documentation_save", arguments, allow_input_required=True)
                second = await connected.session.call_tool("documentation_save", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                assert isinstance(second, InputRequiredResult)
                first_message = next(iter(first.input_requests.values())).params.message
                second_message = next(iter(second.input_requests.values())).params.message
                return first_message, second_message

        first_message, second_message = asyncio.run(scenario())

        assert first_message == second_message
        assert _version_code(first_message) == _version_code(second_message)

    @pytest.mark.parametrize("mode", _MODES)
    def test_file_changed_after_the_question_is_refused(self, mode, doc_env):
        destination = _existing(doc_env)
        if mode == "legacy":
            elicitor = _Elicitor(
                approve=True,
                on_overwrite=lambda: destination.write_text("changed\n", encoding="utf-8"),
            )
            result = _call(_arguments(destination), elicitor, mode=mode)
            assert result.is_error is True
            assert _envelope(result) == {
                "success": False,
                "error": "Documentation overwrite fingerprint is stale or does not match destination.",
            }
        else:
            arguments = _arguments(destination)
            old_fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
            changed = "changed\n"

            async def scenario() -> Any:
                client = Client(build_server("analysis"), mode="auto", elicitation_callback=_Elicitor())
                async with client as connected:
                    first = await connected.session.call_tool(
                        "documentation_save", arguments, allow_input_required=True
                    )
                    assert isinstance(first, InputRequiredResult)
                    assert len(first.input_requests) == 1
                    request = next(iter(first.input_requests.values()))
                    old_code = _version_code(request.params.message)
                    assert old_fingerprint not in request.params.message
                    assert _SHA256_RE.search(request.params.message) is None
                    destination.write_text(changed, encoding="utf-8")
                    responses = {
                        key: ElicitResult(action="accept", content={"approve": True}) for key in first.input_requests
                    }
                    return (
                        await connected.session.call_tool(
                            "documentation_save",
                            arguments,
                            input_responses=responses,
                            request_state=first.request_state,
                            allow_input_required=True,
                        ),
                        old_code,
                    )

            result, old_code = asyncio.run(scenario())
            new_fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
            assert isinstance(result, InputRequiredResult)
            reasked = next(iter(result.input_requests.values()))
            assert new_fingerprint not in reasked.params.message
            assert _SHA256_RE.search(reasked.params.message) is None
            assert _version_code(reasked.params.message) != old_code
        assert destination.read_text(encoding="utf-8") == "changed\n"

    def test_modern_overlapping_calls_do_not_swap_fingerprints(self, doc_env):
        destination = _existing(doc_env)
        arguments = _arguments(destination)
        old_fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
        changed = "changed by another call\n"

        async def scenario() -> tuple[Any, Any]:
            client = Client(build_server("analysis"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                first_a = await connected.session.call_tool("documentation_save", arguments, allow_input_required=True)
                assert isinstance(first_a, InputRequiredResult)
                request_a = next(iter(first_a.input_requests.values()))
                code_a = _version_code(request_a.params.message)
                assert old_fingerprint not in request_a.params.message

                destination.write_text(changed, encoding="utf-8")
                changed_fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()

                first_b = await connected.session.call_tool("documentation_save", arguments, allow_input_required=True)
                assert isinstance(first_b, InputRequiredResult)
                request_b = next(iter(first_b.input_requests.values()))
                code_b = _version_code(request_b.params.message)
                assert changed_fingerprint not in request_b.params.message
                assert code_b != code_a

                stale_a = await connected.session.call_tool(
                    "documentation_save",
                    arguments,
                    input_responses={
                        key: ElicitResult(action="accept", content={"approve": True}) for key in first_a.input_requests
                    },
                    request_state=first_a.request_state,
                    allow_input_required=True,
                )
                assert destination.read_text(encoding="utf-8") == changed
                assert isinstance(stale_a, InputRequiredResult)
                reasked = next(iter(stale_a.input_requests.values()))
                assert changed_fingerprint not in reasked.params.message
                assert _version_code(reasked.params.message) == code_b
                assert code_a != code_b

                resumed_b = await connected.session.call_tool(
                    "documentation_save",
                    arguments,
                    input_responses={
                        key: ElicitResult(action="accept", content={"approve": True}) for key in first_b.input_requests
                    },
                    request_state=first_b.request_state,
                    allow_input_required=True,
                )
                return stale_a, resumed_b

        stale_a, resumed_b = asyncio.run(scenario())

        assert isinstance(stale_a, InputRequiredResult)
        assert resumed_b.is_error is False
        assert destination.read_text(encoding="utf-8") == NEW_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    @pytest.mark.parametrize(
        ("action", "approve"),
        [("decline", True), ("cancel", True), ("accept", False)],
        ids=["decline", "cancel", "accept-without-approval"],
    )
    def test_non_approval_cancels_and_leaves_the_file_untouched(self, mode, doc_env, action, approve):
        destination = _existing(doc_env)
        elicitor = _Elicitor(action=action, approve=approve)

        result = _call(_arguments(destination), elicitor, mode=mode)

        assert len(elicitor.requests) == 1
        assert result.is_error is True
        assert result.content[0].text == json.dumps(CANCELLED)
        assert result.structured_content == CANCELLED
        assert destination.read_text(encoding="utf-8") == OLD_TEXT


# =============================================================================
# S6: fallbacks keep today's exact errors and ask nothing
# =============================================================================


class TestFallbacks:
    def test_truthy_non_boolean_overwrite_is_already_given_and_asks_nothing(self, doc_env):
        # The published schema types overwrite as boolean, so a non-boolean value can
        # only be exercised directly through the question builder here; the save
        # service treats any truthy value as overwrite set.
        destination = _existing(doc_env)
        binding = _overwrite_question_binding()

        for overwrite in (1, "yes", ["x"]):
            question = binding.build(
                None,  # type: ignore[arg-type] - build does not read the context
                {"output_path": str(destination), "overwrite": overwrite, "expected_fingerprint": None},
            )
            assert question is None
        assert (
            binding.build(
                None,  # type: ignore[arg-type]
                {"output_path": str(destination), "overwrite": 0, "expected_fingerprint": None},
            )
            is not None
        )

    @pytest.mark.parametrize("mode", _MODES)
    def test_no_capability_returns_todays_overwrite_error(self, mode, doc_env):
        destination = _existing(doc_env)

        result = _call(_arguments(destination), None, mode=mode)

        assert result.is_error is True
        assert _envelope(result) == {
            "success": False,
            "error": f"Documentation output already exists; explicit overwrite is required: {destination}",
        }
        assert "MISSING_REQUIRED_CLIENT_CAPABILITY" not in result.content[0].text
        assert destination.read_text(encoding="utf-8") == OLD_TEXT

    def test_legacy_failed_ask_falls_back_to_todays_error(self, doc_env):
        destination = _existing(doc_env)
        elicitor = _Elicitor(fail=True)

        result = _call(_arguments(destination), elicitor, mode="legacy")

        assert len(elicitor.requests) == 1
        assert result.is_error is True
        assert _envelope(result) == {
            "success": False,
            "error": f"Documentation output already exists; explicit overwrite is required: {destination}",
        }
        assert destination.read_text(encoding="utf-8") == OLD_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_overwrite_already_given_asks_nothing(self, mode, doc_env):
        destination = _existing(doc_env)
        fingerprint = hashlib.sha256(destination.read_bytes()).hexdigest()
        elicitor = _Elicitor()

        result = _call(
            _arguments(destination, overwrite=True, expected_fingerprint=fingerprint),
            elicitor,
            mode=mode,
        )

        assert elicitor.requests == []
        assert result.is_error is False
        assert destination.read_text(encoding="utf-8") == NEW_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_destination_missing_asks_nothing(self, mode, doc_env):
        destination = doc_env / "fresh.md"
        elicitor = _Elicitor()

        result = _call(_arguments(destination), elicitor, mode=mode)

        assert elicitor.requests == []
        assert result.is_error is False
        assert destination.read_text(encoding="utf-8") == NEW_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_doc_write_disabled_returns_permission_error_and_asks_nothing(self, mode, monkeypatch, doc_env):
        destination = _existing(doc_env)
        monkeypatch.delenv("ACCESS_MCP_ALLOW_DOC_WRITE", raising=False)
        elicitor = _Elicitor()

        result = _call(_arguments(destination), elicitor, mode=mode)

        assert elicitor.requests == []
        assert result.is_error is True
        assert _envelope(result) == {
            "success": False,
            "error": "Documentation save permission denied: operator doc-write is not enabled.",
        }
        assert destination.read_text(encoding="utf-8") == OLD_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_destination_outside_allowed_folders_returns_todays_error_and_asks_nothing(
        self, mode, monkeypatch, tmp_path: Path
    ):
        allowed = tmp_path / "allowed"
        outside = tmp_path / "outside"
        allowed.mkdir()
        outside.mkdir()
        destination = outside / "report.md"
        destination.write_text(OLD_TEXT, encoding="utf-8")
        monkeypatch.setenv("ACCESS_MCP_ALLOW_DOC_WRITE", "1")
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(allowed))
        elicitor = _Elicitor()

        result = _call(_arguments(destination), elicitor, mode=mode)

        assert elicitor.requests == []
        assert result.is_error is True
        assert _envelope(result) == {"success": False, "error": f"Output path not allowed: {destination}"}
        assert destination.read_text(encoding="utf-8") == OLD_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_overwrite_true_without_fingerprint_still_refused_and_asks_nothing(self, mode, doc_env):
        destination = _existing(doc_env)
        elicitor = _Elicitor()

        result = _call(_arguments(destination, overwrite=True), elicitor, mode=mode)

        assert elicitor.requests == []
        assert result.is_error is True
        assert _envelope(result) == {
            "success": False,
            "error": "Documentation overwrite requires an expected fingerprint.",
        }
        assert destination.read_text(encoding="utf-8") == OLD_TEXT


# =============================================================================
# S7: the overwrite question combines with the confirmation prompt
# =============================================================================


class TestCombinedWithConfirm:
    @pytest.mark.parametrize("mode", _MODES)
    def test_approving_both_overwrites_the_destination(self, mode, doc_env):
        destination = _existing(doc_env)
        elicitor = _Elicitor(approve=True)

        result = _call(_arguments(destination, confirm=False), elicitor, mode=mode)

        assert sorted(message.split("?")[0] for message, _schema in elicitor.requests) == sorted(
            ["Overwrite " + str(destination), "Approve Documentation Save"]
        )
        assert result.is_error is False
        assert destination.read_text(encoding="utf-8") == NEW_TEXT

    @pytest.mark.parametrize("mode", _MODES)
    def test_one_cancelled_answer_cancels_the_call_and_leaves_the_file_untouched(self, mode, doc_env):
        destination = _existing(doc_env)
        elicitor = _Elicitor(overwrite_action="cancel", action="accept", approve=True)

        result = _call(_arguments(destination, confirm=False), elicitor, mode=mode)

        assert result.is_error is True
        assert _envelope(result) == CANCELLED
        assert destination.read_text(encoding="utf-8") == OLD_TEXT

    def test_modern_batches_overwrite_and_confirm_in_one_input_required_round(self, doc_env):
        destination = _existing(doc_env)
        arguments = _arguments(destination, confirm=False)

        async def scenario() -> Any:
            client = Client(build_server("analysis"), mode="auto", elicitation_callback=_Elicitor())
            async with client as connected:
                first = await connected.session.call_tool("documentation_save", arguments, allow_input_required=True)
                assert isinstance(first, InputRequiredResult)
                assert len(first.input_requests) == 2
                messages = {request.params.message for request in first.input_requests.values()}
                assert any(message.startswith(f"Overwrite {destination}? (file version ") for message in messages)
                assert any(message.startswith("Approve Documentation Save?") for message in messages)
                responses = {
                    key: ElicitResult(action="accept", content={"approve": True}) for key in first.input_requests
                }
                resumed = await connected.session.call_tool(
                    "documentation_save",
                    arguments,
                    input_responses=responses,
                    request_state=first.request_state,
                    allow_input_required=True,
                )
                return resumed

        resumed = asyncio.run(scenario())

        assert resumed.is_error is False
        assert destination.read_text(encoding="utf-8") == NEW_TEXT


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
