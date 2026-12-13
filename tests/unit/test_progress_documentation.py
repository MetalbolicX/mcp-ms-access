"""S1/S5: MCP progress notifications for the documentation pipeline.

Spec: ``odd/tasks/more-progress.md`` (T2). ``documentation_render`` and
``documentation_save`` do all their work in the **server process**, so they report one
notification per output section / per save stage. ``documentation_inspect`` does its
per-object work inside an owned child process (``documentation_runtime`` ->
``documentation_worker``), so the server can only report the stages it observes itself
(baseline snapshot, supervised worker run, evidence decode) — no new IPC is added.

The MCP-level tests drive the real in-memory client (``build_server("full")`` +
``mcp.client.Client``) and observe only the protocol surface: the
``notifications/progress`` delivered to the caller's ``progress_callback`` and the
``tools/call`` result envelope. No Access, ODBC or subprocess runs: rendering is pure,
saving writes inside ``tmp_path``, and inspection uses the fakes the existing
documentation tests use. The one place a child process is unavoidable (the supervised
runtime's own stage reporting) is covered at the application layer with an in-process
fake child, exactly like ``tests/unit/test_documentation_runtime.py``.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.server.mcpserver import Context

from ms_access_mcp.application.documentation import (
    Coverage,
    EvidenceDoc,
    FactProvenance,
    FactStatus,
    FieldEvidence,
    RunMetadata,
    SourceEvidence,
    TableEvidence,
)
from ms_access_mcp.application.documentation_render import ReportDoc, render_document
from ms_access_mcp.application.documentation_runtime import (
    DocumentationRuntime,
    run_documentation_inspection,
)
from ms_access_mcp.application.documentation_save import (
    DocumentationSaveService,
    DocumentationWritePolicy,
)
from ms_access_mcp.application.documentation_worker import encode_response
from ms_access_mcp.server import build_server

#: The ``tools/list`` digest of the ``full`` profile (spec S6). Adding a progress sink
#: changes no published contract byte.
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"

#: S5: the labels the renderer itself names each output section by, in output order.
DATABASE_SECTIONS = (
    "title",
    "overview",
    "dictionary",
    "keys",
    "relationships",
    "diagram",
    "queries",
    "coverage",
)
ER_SECTIONS = ("title", "overview", "dictionary", "keys", "relationships", "diagram")

#: S5: the three stages the *server* process can observe for ``documentation_inspect``.
INSPECT_STAGES = ("baseline", "worker", "evidence")


# =============================================================================
# Fakes and helpers
# =============================================================================


class _Recorder:
    """Records every ``notifications/progress`` the client receives (async per SDK)."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.calls.append((progress, total, message))

    @property
    def numbers(self) -> list[float]:
        return [call[0] for call in self.calls]

    @property
    def totals(self) -> list[float | None]:
        return [call[1] for call in self.calls]

    @property
    def messages(self) -> list[str]:
        return [call[2] or "" for call in self.calls]


def _provenance(prop: str) -> FactProvenance:
    return FactProvenance("field", "id", prop)


def _minimal_evidence() -> dict[str, Any]:
    """The smallest valid evidence document: one table with one field."""
    field = FieldEvidence(
        name="id",
        type=FactStatus.observed("LONG", _provenance("type")),
        size=FactStatus.observed(4, _provenance("size")),
        required=FactStatus.observed(True, _provenance("required")),
        allow_zero_length=FactStatus.observed(False, _provenance("allow_zero_length")),
        default_value=FactStatus.observed(None, _provenance("default_value")),
    )
    evidence = EvidenceDoc(
        run=RunMetadata("run-1", "1.0", ["Items"], []),
        source=SourceEvidence("sample.accdb", "ACE", "DAO", "offline", "caller-managed"),
        coverage=Coverage(),
        tables=[
            TableEvidence(
                "Items",
                [field],
                FactStatus.observed(["id"], FactProvenance("table", "Items", "primary_key")),
            )
        ],
    )
    return evidence.to_dict()


def _envelope(result) -> dict[str, Any]:
    """The result's JSON payload (documentation tools embed no per-call identifier)."""
    return json.loads(result.content[0].text)


async def _call_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    token: str | None = None,
    callback: _Recorder | None = None,
):
    """Call one tool through the in-memory client, optionally asking for progress."""
    # ``progressToken`` is the protocol spelling the client turns into the caller's
    # progress callback; the SDK's own metadata type is narrower than this request.
    meta: Any = None if token is None else {"progressToken": token}
    async with Client(build_server("full")) as client:
        return await client.call_tool(
            name,
            arguments,
            progress_callback=callback,
            meta=meta,
        )


def _call(name: str, arguments: dict[str, Any], *, token: str | None = None, callback: _Recorder | None = None):
    return asyncio.run(_call_tool(name, arguments, token=token, callback=callback))


@pytest.fixture
def report() -> dict[str, Any]:
    """A real rendered report, the argument ``documentation_save`` validates."""
    return render_document(EvidenceDoc.from_dict(_minimal_evidence())).to_dict()


@pytest.fixture
def save_permission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Grant operator doc-write permission and confine the destination to ``tmp_path``."""
    monkeypatch.setenv("ACCESS_MCP_ALLOW_DOC_WRITE", "1")
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    return tmp_path


def _render_arguments(kind: str = "database") -> dict[str, Any]:
    return {"evidence": _minimal_evidence(), "kind": kind}


def _save_arguments(report: dict[str, Any], destination: Path) -> dict[str, Any]:
    return {"report": report, "output_path": str(destination), "confirm": True}


# =============================================================================
# S5: documentation_render reports one notification per output section
# =============================================================================


class TestRenderReportsPerSection:
    """S5: the section loop runs in the server process, so every section is reported."""

    def test_one_notification_per_section_in_order(self):
        recorder = _Recorder()

        result = _call("documentation_render", _render_arguments(), token="render-1", callback=recorder)

        assert recorder.numbers == [1, 2, 3, 4, 5, 6, 7, 8]
        assert recorder.totals == [8] * 8
        for label, message in zip(DATABASE_SECTIONS, recorder.messages, strict=True):
            assert label in message.lower(), f"{label!r} missing from progress message {message!r}"
        assert result.is_error is False
        assert _envelope(result)["success"] is True

    def test_er_kind_reports_the_er_sections_with_their_own_total(self):
        recorder = _Recorder()

        _call("documentation_render", _render_arguments(kind="er"), token="render-2", callback=recorder)

        assert recorder.numbers == [1, 2, 3, 4, 5, 6]
        assert recorder.totals == [6] * 6
        for label, message in zip(ER_SECTIONS, recorder.messages, strict=True):
            assert label in message.lower(), f"{label!r} missing from progress message {message!r}"

    def test_result_envelope_equals_the_call_without_progress(self):
        with_progress = _call("documentation_render", _render_arguments(), token="render-3", callback=_Recorder())
        without_progress = _call("documentation_render", _render_arguments())

        assert _envelope(with_progress) == _envelope(without_progress)
        assert with_progress.structured_content == without_progress.structured_content

    def test_call_without_a_progress_token_sends_nothing(self):
        recorder = _Recorder()

        result = _call("documentation_render", _render_arguments(), callback=recorder)

        assert recorder.calls == []
        assert _envelope(result)["success"] is True

    def test_a_failing_progress_send_does_not_change_the_result(self, monkeypatch: pytest.MonkeyPatch):
        baseline = _call("documentation_render", _render_arguments())

        async def _raise(self, progress, total=None, message=None):
            raise RuntimeError("transport is gone")

        monkeypatch.setattr(Context, "report_progress", _raise)
        recorder = _Recorder()
        result = _call("documentation_render", _render_arguments(), token="render-4", callback=recorder)

        assert recorder.calls == []
        assert result.is_error is False
        assert _envelope(result) == _envelope(baseline)


# =============================================================================
# S5: documentation_save reports the stages the server process performs
# =============================================================================


class TestSaveReportsItsStages:
    """S5: the save has no per-object loop, so it reports the stages it runs."""

    def test_save_reports_its_stages_in_order(self, report: dict[str, Any], save_permission: Path):
        recorder = _Recorder()
        destination = save_permission / "report.md"

        result = _call(
            "documentation_save",
            _save_arguments(report, destination),
            token="save-1",
            callback=recorder,
        )

        assert recorder.numbers == [1, 2]
        assert recorder.totals == [2, 2]
        assert "validated" in recorder.messages[0].lower()
        assert "wrote" in recorder.messages[1].lower()
        assert result.is_error is False
        assert _envelope(result)["success"] is True
        assert destination.read_text(encoding="utf-8") == report["markdown"]

    def test_result_envelope_equals_the_call_without_progress(self, report: dict[str, Any], save_permission: Path):
        destination = save_permission / "report.md"
        with_progress = _call(
            "documentation_save",
            _save_arguments(report, destination),
            token="save-2",
            callback=_Recorder(),
        )
        # Same destination, same report bytes: only the overwrite path is taken the second
        # time, so any envelope difference would come from progress itself.
        without_progress = _call(
            "documentation_save",
            {
                **_save_arguments(report, destination),
                "overwrite": True,
                "expected_fingerprint": report["sha256"],
            },
            callback=_Recorder(),
        )

        assert _envelope(with_progress) == _envelope(without_progress)

    def test_call_without_a_progress_token_sends_nothing(self, report: dict[str, Any], save_permission: Path):
        recorder = _Recorder()

        result = _call(
            "documentation_save",
            _save_arguments(report, save_permission / "quiet.md"),
            callback=recorder,
        )

        assert recorder.calls == []
        assert _envelope(result)["success"] is True


# =============================================================================
# S5: documentation_inspect wires the sink; the per-object loop is in the child
# =============================================================================


class _FakeDatabase:
    """The inspection policy seam; opens nothing."""

    def inspection_context(self) -> tuple[str, list[Path]]:
        return "auto", []


def _fake_inspection(document: EvidenceDoc, seen: list[Any]):
    """Stand-in for the supervised facade: records and drives the server-side sink."""

    def run(_path: str, **kwargs: Any) -> EvidenceDoc:
        on_progress = kwargs.get("on_progress")
        seen.append(on_progress)
        if on_progress is not None:
            for index, stage in enumerate(INSPECT_STAGES, start=1):
                on_progress(index, len(INSPECT_STAGES), f"stage {stage} ({index}/{len(INSPECT_STAGES)})")
        return document

    return run


class TestInspectWiring:
    """S5: the tool hands the application layer a plain sink only when asked."""

    def test_a_progress_token_reaches_the_application_layer(self, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import analysis

        seen: list[Any] = []
        document = EvidenceDoc.from_dict(_minimal_evidence())
        monkeypatch.setattr(analysis, "_new_db", lambda readonly=True: _FakeDatabase())
        monkeypatch.setattr(analysis, "run_documentation_inspection", _fake_inspection(document, seen))
        recorder = _Recorder()

        result = _call("documentation_inspect", {"path": "db.accdb"}, token="inspect-1", callback=recorder)

        assert len(seen) == 1
        assert callable(seen[0])
        assert recorder.numbers == [1, 2, 3]
        assert recorder.totals == [3, 3, 3]
        assert result.is_error is False
        assert _envelope(result)["success"] is True

    def test_no_token_passes_no_sink_and_sends_nothing(self, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import analysis

        seen: list[Any] = []
        document = EvidenceDoc.from_dict(_minimal_evidence())
        monkeypatch.setattr(analysis, "_new_db", lambda readonly=True: _FakeDatabase())
        monkeypatch.setattr(analysis, "run_documentation_inspection", _fake_inspection(document, seen))
        recorder = _Recorder()

        result = _call("documentation_inspect", {"path": "db.accdb"}, callback=recorder)

        assert seen == [None]
        assert recorder.calls == []
        assert _envelope(result)["success"] is True

    def test_result_envelope_equals_the_call_without_progress(self, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import analysis

        document = EvidenceDoc.from_dict(_minimal_evidence())
        monkeypatch.setattr(analysis, "_new_db", lambda readonly=True: _FakeDatabase())
        monkeypatch.setattr(analysis, "run_documentation_inspection", _fake_inspection(document, []))

        with_progress = _call("documentation_inspect", {"path": "db.accdb"}, token="inspect-2", callback=_Recorder())
        without_progress = _call("documentation_inspect", {"path": "db.accdb"})

        assert _envelope(with_progress) == _envelope(without_progress)


# =============================================================================
# S6: the published contract is unchanged
# =============================================================================


class TestPublishedContractUnchanged:
    """S6: the progress sink is not an argument and no tool listing moved."""

    def test_full_profile_tools_list_is_byte_identical(self):
        import hashlib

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

        assert asyncio.run(_collect()) == FULL_PROFILE_TOOLS_DIGEST

    def test_documentation_tools_publish_no_context_parameter(self):
        names = {"documentation_inspect", "documentation_render", "documentation_save"}

        async def _collect() -> dict[str, dict[str, Any]]:
            tools = await build_server("full").list_tools()
            return {tool.name: tool.input_schema for tool in tools if tool.name in names}

        schemas = asyncio.run(_collect())

        assert set(schemas) == names
        for name, schema in schemas.items():
            assert not ({"ctx", "context"} & set(schema.get("properties", {}))), name


# =============================================================================
# Application layer: the callback is optional and drives the real loops
# =============================================================================


class _FrameProcess:
    """In-process fake owned child: ``stdout`` already carries one valid response."""

    returncode: int | None = 0

    def __init__(self, output: bytes) -> None:
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(output)
        self.stderr = io.BytesIO(b"")
        self.kills = 0

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        self.kills += 1

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _evidence_response_bytes() -> bytes:
    document = EvidenceDoc.from_dict(_minimal_evidence())
    payload = document.to_dict()
    payload["status"] = document.status
    return encode_response({"ok": True, "evidence": payload})


def test_runtime_reports_only_the_stages_the_server_can_observe():
    runtime = DocumentationRuntime(
        launcher=lambda: _FrameProcess(_evidence_response_bytes()),  # type: ignore[arg-type,return-value]
        deadline_seconds=30,
        cleanup_grace_seconds=1.0,
        access_pid_lister=set,
    )
    calls: list[tuple[int, int, str]] = []

    document = runtime.inspect(
        "fixture.accdb",
        backend="dao",
        allowed_dirs=[Path("C:/db")],
        tables=None,
        queries=None,
        on_progress=lambda progress, total, message: calls.append((progress, total, message)),
    )

    assert document.status == "complete"
    assert [call[0] for call in calls] == [1, 2, 3]
    assert [call[1] for call in calls] == [3, 3, 3]
    for stage, (_progress, _total, message) in zip(INSPECT_STAGES, calls, strict=True):
        assert stage in message.lower(), f"{stage!r} missing from progress message {message!r}"


def test_runtime_without_a_callback_is_unchanged():
    runtime = DocumentationRuntime(
        launcher=lambda: _FrameProcess(_evidence_response_bytes()),  # type: ignore[arg-type,return-value]
        deadline_seconds=30,
        cleanup_grace_seconds=1.0,
        access_pid_lister=set,
    )

    document = runtime.inspect(
        "fixture.accdb",
        backend="dao",
        allowed_dirs=[Path("C:/db")],
        tables=None,
        queries=None,
    )

    assert document.to_dict()["source"]["path"] == "sample.accdb"
    assert document.status == "complete"


def test_the_facade_threads_the_callback_into_the_runtime(monkeypatch: pytest.MonkeyPatch):
    document = EvidenceDoc.from_dict(_minimal_evidence())
    captured: dict[str, Any] = {}

    def _inspect(self, db_path: str, **kwargs: Any) -> EvidenceDoc:
        captured.update(kwargs)
        return document

    monkeypatch.setattr(DocumentationRuntime, "inspect", _inspect)
    calls: list[tuple[int, int, str]] = []
    sink = lambda progress, total, message: calls.append((progress, total, message))  # noqa: E731

    result = run_documentation_inspection("db.accdb", backend="dao", allowed_dirs=[], on_progress=sink)

    assert result is document
    assert captured["on_progress"] is sink
    sink(1, 3, "stage")
    assert calls == [(1, 3, "stage")]


def test_render_document_calls_the_callback_once_per_section():
    calls: list[tuple[int, int, str]] = []

    report = render_document(
        EvidenceDoc.from_dict(_minimal_evidence()),
        on_progress=lambda progress, total, message: calls.append((progress, total, message)),
    )

    assert isinstance(report, ReportDoc)
    assert [call[0] for call in calls] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [call[1] for call in calls] == [8] * 8


def test_render_document_without_a_callback_produces_the_same_report():
    evidence = EvidenceDoc.from_dict(_minimal_evidence())
    baseline = render_document(evidence)
    calls: list[tuple[int, int, str]] = []

    with_callback = render_document(
        evidence,
        on_progress=lambda progress, total, message: calls.append((progress, total, message)),
    )

    assert with_callback.markdown == baseline.markdown
    assert with_callback.sha256 == baseline.sha256
    assert len(calls) == 8


def test_save_service_calls_the_callback_once_per_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    calls: list[tuple[int, int, str]] = []

    result = DocumentationSaveService(DocumentationWritePolicy(allowed=True)).save(
        "# Report\n",
        str(tmp_path / "report.md"),
        confirm=True,
        on_progress=lambda progress, total, message: calls.append((progress, total, message)),
    )

    assert result.bytes_written == len(b"# Report\n")
    assert [call[0] for call in calls] == [1, 2]
    assert [call[1] for call in calls] == [2, 2]


def test_save_service_without_a_callback_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    destination = tmp_path / "report.md"

    result = DocumentationSaveService(DocumentationWritePolicy(allowed=True)).save(
        "# Report\n", str(destination), confirm=True
    )

    assert destination.read_text(encoding="utf-8") == "# Report\n"
    assert result.output_path == str(destination.resolve(strict=False))
