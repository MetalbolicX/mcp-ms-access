"""S1-S4: progress notifications for `export_data`, backup and salvage.

Spec: ``odd/tasks/more-progress.md`` (T1), extending the C4 precedent
(``odd/tasks/progress-notifications.md``, ``tests/unit/test_progress_notifications.py``).

Two seams are covered per tool, exactly where the work runs:

- Tool level, through the real in-memory MCP client (``build_server("full")`` +
    ``mcp.client.Client``): the caller sends ``params._meta.progressToken`` and the test
    observes only the protocol surface - the ``notifications/progress`` the client
    receives, the ``tools/call`` result envelope and ``tools/list``. The tools run their
    real bodies over the fakes the existing tool tests use
    (``tests/unit/test_mcp_maintenance.py``, ``tests/unit/test_maintenance_recovery.py``),
    so no Access, COM or ODBC code runs.
- Application level for ``export_data`` (``application/db_export.py``), where the row loop
    lives: a plain ``on_progress`` callback, nothing MCP-aware (spec S1).

Numbering (spec S1: 1-based, monotonic, ``total`` given only when known up front):

- ``export_data``: progress = rows written so far, at most one notification per 1000 rows
  written plus the final count, message ``Exported <n> rows``. ``total`` is the row count
  when the adapter reports one before writing (else omitted).
- ``maintenance_backup``: progress = bytes copied/hashed, ``total`` = file size in bytes,
  at most about 20 notifications plus the final size, message
  ``Backed up <n> of <size> bytes``; then one notification per pruned backup on the same
  monotonic scale, ``Pruned backup <name> (<i>/<n>)``.
- ``maintenance_salvage_database``: progress = table index, ``total`` = number of tables,
  message ``Salvaged table <name> (<i>/<n>)``.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import anyio
import pytest
from mcp.client import Client
from mcp.server.mcpserver import Context

from ms_access_mcp.application import db_export as db_export_module
from ms_access_mcp.application.db_export import export_data
from ms_access_mcp.application.maintenance import MaintenanceUseCases
from ms_access_mcp.errors import Ok
from ms_access_mcp.models import QueryResult
from ms_access_mcp.server import build_server

#: S6: the published ``full`` ``tools/list`` digest. Progress must not move it.
FULL_PROFILE_TOOLS_DIGEST = "14c50dbdaa13598e84686ed88827a683428011a102aad073c247af3497b0160e"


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
    def progress(self) -> list[float]:
        return [call[0] for call in self.calls]

    @property
    def totals(self) -> list[float | None]:
        return [call[1] for call in self.calls]

    @property
    def messages(self) -> list[str | None]:
        return [call[2] for call in self.calls]


@pytest.fixture(autouse=True)
def _isolated_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every backup inside ``tmp_path`` so retention/pruning is deterministic."""
    for variable in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)


async def _call_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    token: str | None = None,
    callback: _Recorder | None = None,
):
    """Call *name* through the in-memory client, optionally asking for progress."""
    meta = None if token is None else {"progressToken": token}
    async with Client(build_server("full")) as client:
        return await client.call_tool(
            name,
            arguments,
            progress_callback=callback,
            meta=meta,
        )


def _envelope(result) -> dict[str, Any]:
    """The result's JSON payload."""
    return json.loads(result.content[0].text)


def _assert_1_based_monotonic(calls: list[tuple[float, float | None, str | None]]) -> None:
    """S1: numbering starts at 1 and strictly increases on one monotonic scale."""
    progress = [call[0] for call in calls]
    assert progress, "expected at least one progress notification"
    assert progress[0] >= 1
    assert progress == sorted(progress)
    assert len(set(progress)) == len(progress)


def _serializable_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serialize tool results tolerantly, to isolate a pre-existing, unrelated defect.

    ``MaintenanceUseCases.backup`` returns ``backup_path``/``manifest_path`` as
    ``pathlib.Path`` objects, so ``maintenance_backup`` fails while encoding its own
    result (``TypeError: Object of type WindowsPath is not JSON serializable``) before
    any progress question is involved. That defect is at HEAD, out of this task's scope,
    reported to the parent and NOT fixed here; this shim isolates it so the module stays
    about notifications, the same way ``tests/unit/test_progress_notifications.py``
    stubs the unrelated connection-resolution defect.
    """
    from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

    real = maintenance_tools.to_mcp_result
    monkeypatch.setattr(
        maintenance_tools,
        "to_mcp_result",
        lambda result: real(json.loads(json.dumps(result, default=str))),
    )


# =============================================================================
# S2: export_data (application layer - the row loop lives there)
# =============================================================================


class _ExportAdapter:
    """Adapter stand-in for ``application/db_export.py`` (no Access, no ODBC)."""

    def __init__(self, rows: Any, count: Any) -> None:
        self.rows = rows
        self.count = count
        self.used_sql = ""

    def execute_query(self, sql: str, params: Any = None, limit: Any = None) -> QueryResult:
        self.used_sql = sql
        assert params is None and limit is None
        return QueryResult(success=True, rows=self.rows, count=self.count, columns=["id"])


def _rows(count: int) -> list[dict[str, int]]:
    return [{"id": index} for index in range(1, count + 1)]


class TestExportDataReportsProgress:
    """S2: one notification per exported batch of rows, plus the final count."""

    def test_one_notification_per_1000_rows_plus_the_final_count(self, tmp_path: Path):
        recorded: list[tuple[int, int | None, str]] = []
        output_path = tmp_path / "users.csv"

        result = export_data(
            _ExportAdapter(_rows(2500), count=2500),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(output_path),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 2500
        assert recorded == [
            (1000, 2500, "Exported 1000 rows"),
            (2000, 2500, "Exported 2000 rows"),
            (2500, 2500, "Exported 2500 rows"),
        ]
        # The export still wrote every row.
        assert len(output_path.read_text(encoding="utf-8").splitlines()) == 2501

    def test_throttles_to_at_most_one_notification_per_1000_rows(self, tmp_path: Path):
        recorded: list[tuple[int, int | None, str]] = []

        export_data(
            _ExportAdapter(_rows(2500), count=2500),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "users.csv"),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        progress = [call[0] for call in recorded]
        assert len(recorded) == 3
        # Every batch boundary is 1000 rows apart; the final count follows the last one.
        gaps = [later - earlier for earlier, later in itertools.pairwise(progress)]
        assert all(gap >= 1000 for gap in gaps[:-1]), gaps
        assert gaps[-1] > 0

    def test_a_small_export_reports_one_final_notification(self, tmp_path: Path):
        recorded: list[tuple[int, int | None, str]] = []

        export_data(
            _ExportAdapter(_rows(3), count=3),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "users.csv"),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert recorded == [(3, 3, "Exported 3 rows")]

    def test_an_empty_export_reports_nothing(self, tmp_path: Path):
        """1-based numbering: nothing was written, so there is nothing to number."""
        recorded: list[tuple[int, int | None, str]] = []

        result = export_data(
            _ExportAdapter([], count=0),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "users.csv"),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 0
        assert recorded == []

    def test_total_is_omitted_when_the_adapter_reports_no_count(self, tmp_path: Path):
        """S1: ``total`` is only sent when it is known before the loop starts."""
        recorded: list[tuple[int, int | None, str]] = []

        export_data(
            _ExportAdapter(_rows(1500), count=0),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "users.csv"),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert [(progress, total) for progress, total, _message in recorded] == [
            (1000, None),
            (1500, None),
        ]

    def test_json_export_reports_the_final_row_count_once(self, tmp_path: Path):
        recorded: list[tuple[int, int | None, str]] = []
        output_path = tmp_path / "users.json"

        result = export_data(
            _ExportAdapter(_rows(3), count=3),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(output_path),
            format="json",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert recorded == [(3, 3, "Exported 3 rows")]
        assert len(json.loads(output_path.read_text(encoding="utf-8"))) == 3

    def test_xlsx_export_reports_its_single_row_count(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """The xlsx path has no row loop in the server process: one adapter call, one report."""
        recorded: list[tuple[int, int | None, str]] = []
        adapter = MagicMock()
        adapter.execute_raw_sql.return_value = 2
        monkeypatch.setattr(
            db_export_module.IisamProviderProbe,
            "is_excel_provider_registered",
            lambda: True,
        )

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "users.xlsx"),
            format="xlsx",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert recorded == [(2, 2, "Exported 2 rows")]

    def test_without_a_callback_the_export_is_unchanged(self, tmp_path: Path):
        """PRESERVE: the callback is optional and changes nothing when omitted."""
        with_progress_path = tmp_path / "with.csv"
        plain_path = tmp_path / "plain.csv"

        with_progress = export_data(
            _ExportAdapter(_rows(5), count=5),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(with_progress_path),
            format="csv",
            on_progress=lambda progress, total, message: None,
        )
        plain = export_data(
            _ExportAdapter(_rows(5), count=5),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(plain_path),
            format="csv",
        )

        assert isinstance(plain, Ok) and isinstance(with_progress, Ok)
        assert plain.rowcount == with_progress.rowcount == 5
        assert plain_path.read_bytes() == with_progress_path.read_bytes()

    def test_a_zero_byte_stream_still_counts_rows_without_asking_for_their_length(self, tmp_path: Path):
        """The CSV path must stream: no ``len(rows)``, the count comes from the adapter."""
        recorded: list[tuple[int, int | None, str]] = []

        class _StreamRows:
            def __init__(self) -> None:
                self.rows = _rows(2)

            def __iter__(self):
                return iter(self.rows)

            def __len__(self):
                raise AssertionError("CSV export must count while writing, not materialize rows")

        export_data(
            _ExportAdapter(_StreamRows(), count=2),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(tmp_path / "stream.csv"),
            format="csv",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert recorded == [(2, 2, "Exported 2 rows")]


# =============================================================================
# S2: export_data through the real tool (in-memory client)
# =============================================================================


def _output(tmp_path: Path, name: str) -> Path:
    """A pre-created output file: the use-case facade's pre-existing must-exist path check.

    ``DatabaseUseCases.export_data`` calls ``is_path_allowed`` in its default
    ``must_exist=True`` mode, so the output file has to exist before the call - the same
    convention ``tests/unit/test_database.py`` follows for this facade.
    """
    output_path = tmp_path / name
    output_path.touch()
    return output_path


def _route_export(monkeypatch: pytest.MonkeyPatch, rows: Any, count: Any, tmp_path: Path) -> None:
    """Route the export tool to the fake adapter without COM, ODBC or a connection.

    The tool opens ``path`` only when it is non-empty, so the calls below pass ``path=""``;
    ``DatabaseUseCases._get_adapter`` then has to answer with the fake, and the allowed
    folders come from ``allowed_dirs_from_env``.
    """
    from ms_access_mcp.application.database import DatabaseUseCases
    from ms_access_mcp.mcp_tools import core as core_tools

    adapter = _ExportAdapter(rows, count)
    monkeypatch.setattr(core_tools, "allowed_dirs_from_env", lambda: [tmp_path])
    monkeypatch.setattr(DatabaseUseCases, "_get_adapter", lambda self, connection_name="default": adapter)


class TestExportDataToolReportsProgress:
    """S2 through the public tool: same batch numbering, delivered as MCP notifications."""

    def test_one_notification_per_1000_rows_in_order(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_export(monkeypatch, _rows(2500), 2500, tmp_path)
        recorder = _Recorder()
        output_path = _output(tmp_path, "users.csv")

        result = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(output_path), "format": "csv"},
                token="export-1",
                callback=recorder,
            )
        )

        assert result.is_error is False
        assert recorder.calls == [
            (1000, 2500, "Exported 1000 rows"),
            (2000, 2500, "Exported 2000 rows"),
            (2500, 2500, "Exported 2500 rows"),
        ]
        _assert_1_based_monotonic(recorder.calls)
        assert len(output_path.read_text(encoding="utf-8").splitlines()) == 2501

    def test_total_is_omitted_when_the_adapter_reports_no_count(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_export(monkeypatch, _rows(1500), 0, tmp_path)
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(_output(tmp_path, "users.csv")), "format": "csv"},
                token="export-2",
                callback=recorder,
            )
        )

        assert result.is_error is False
        assert [(progress, total) for progress, total, _message in recorder.calls] == [
            (1000, None),
            (1500, None),
        ]

    def test_result_envelope_equals_the_call_without_progress(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_export(monkeypatch, _rows(20), 20, tmp_path)
        with_progress_path = _output(tmp_path, "with.csv")
        plain_path = _output(tmp_path, "plain.csv")

        with_progress = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(with_progress_path), "format": "csv"},
                token="export-3",
                callback=_Recorder(),
            )
        )
        without_progress = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(plain_path), "format": "csv"},
            )
        )

        assert _envelope(with_progress) == _envelope(without_progress)
        assert with_progress.is_error is without_progress.is_error is False
        assert with_progress_path.read_bytes() == plain_path.read_bytes()

    def test_call_without_a_progress_token_sends_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_export(monkeypatch, _rows(2500), 2500, tmp_path)
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(_output(tmp_path, "users.csv")), "format": "csv"},
                callback=recorder,
            )
        )

        assert recorder.calls == []
        assert result.is_error is False
        assert _envelope(result)["rowcount"] == 2500

    def test_a_failing_progress_send_does_not_change_the_result(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_export(monkeypatch, _rows(20), 20, tmp_path)
        arguments = {"path": "", "source": "Users", "out": str(_output(tmp_path, "baseline.csv")), "format": "csv"}
        baseline = asyncio.run(_call_tool("export_data", arguments))

        async def _raise(self, progress, total=None, message=None):
            raise RuntimeError("transport is gone")

        monkeypatch.setattr(Context, "report_progress", _raise)
        recorder = _Recorder()
        result = asyncio.run(
            _call_tool(
                "export_data",
                {"path": "", "source": "Users", "out": str(_output(tmp_path, "failing.csv")), "format": "csv"},
                token="export-4",
                callback=recorder,
            )
        )

        assert recorder.calls == []
        assert result.is_error is False
        assert _envelope(result) == _envelope(baseline)


class TestDatabaseUseCasesExportForwarding:
    """S2: the use-case facade forwards the sink and keeps working without one."""

    def test_forwards_the_callback_to_the_row_loop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.application.database import DatabaseUseCases

        adapter = _ExportAdapter(_rows(1500), count=1500)
        monkeypatch.setattr(DatabaseUseCases, "_get_adapter", lambda self, connection_name="default": adapter)
        use_cases = DatabaseUseCases(readonly=True, allowed_dirs=[tmp_path])
        calls: list[tuple[int, int | None, str]] = []

        result = use_cases.export_data(
            "Users",
            str(_output(tmp_path, "users.csv")),
            format="csv",
            on_progress=lambda progress, total, message: calls.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 1500
        assert calls == [(1000, 1500, "Exported 1000 rows"), (1500, 1500, "Exported 1500 rows")]

    def test_without_a_callback_the_use_case_is_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """PRESERVE: existing callers (CLI, tools) keep the exact previous signature and result."""
        from ms_access_mcp.application.database import DatabaseUseCases

        adapter = _ExportAdapter(_rows(4), count=4)
        monkeypatch.setattr(DatabaseUseCases, "_get_adapter", lambda self, connection_name="default": adapter)
        use_cases = DatabaseUseCases(readonly=True, allowed_dirs=[tmp_path])
        output_path = _output(tmp_path, "users.csv")

        result = use_cases.export_data("Users", str(output_path), format="csv", connection_name="default")

        assert isinstance(result, Ok)
        assert result.rowcount == 4
        assert len(output_path.read_text(encoding="utf-8").splitlines()) == 5


# =============================================================================
# S3: maintenance_backup (bytes, then pruned backups)
# =============================================================================


def _backup_envelope(result) -> dict[str, Any]:
    """The envelope with the timestamped per-call paths removed (they always differ)."""
    payload = _envelope(result)
    data = payload.get("data")
    if isinstance(data, dict):
        for volatile in ("backup_path", "manifest_path", "manifest"):
            data.pop(volatile, None)
    return payload


class TestMaintenanceBackupReportsProgress:
    """S3: bytes copied/hashed, then one notification per pruned backup."""

    def _source(self, tmp_path: Path, size: int = 1_048_576) -> Path:
        source = tmp_path / "db.accdb"
        source.write_bytes(b"x" * size)
        return source

    @staticmethod
    def _source_in(directory: Path, size: int, name: str = "db.accdb") -> Path:
        """A source with its own name: retention is per source name, so names isolate it."""
        directory.mkdir(parents=True, exist_ok=True)
        source = directory / name
        source.write_bytes(b"x" * size)
        return source

    def test_reports_the_copied_bytes_with_the_file_size_as_total(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)
        source = self._source(tmp_path)
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool(
                "maintenance_backup",
                {"path": str(source), "params": {"retention": 5}, "confirm": True},
                token="backup-1",
                callback=recorder,
            )
        )

        assert result.is_error is False
        _assert_1_based_monotonic(recorder.calls)
        assert set(recorder.totals) == {1048576}
        assert recorder.progress[-1] == 1048576
        assert recorder.messages[-1] == "Backed up 1048576 of 1048576 bytes"
        # S3: at most about 20 notifications per file plus a final one.
        assert 2 <= len(recorder.calls) <= 21

    def test_a_small_file_reports_one_final_notification(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)
        source = self._source(tmp_path, size=12)
        recorder = _Recorder()

        asyncio.run(
            _call_tool(
                "maintenance_backup",
                {"path": str(source), "params": {"retention": 5}, "confirm": True},
                token="backup-2",
                callback=recorder,
            )
        )

        assert recorder.calls == [(12, 12, "Backed up 12 of 12 bytes")]

    def test_each_pruned_backup_reports_once_on_the_same_scale(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)
        source = self._source(tmp_path, size=64)
        arguments = {"path": str(source), "params": {"retention": 1}, "confirm": True}

        asyncio.run(_call_tool("maintenance_backup", arguments, token="backup-3", callback=_Recorder()))
        time.sleep(0.01)
        recorder = _Recorder()
        result = asyncio.run(_call_tool("maintenance_backup", arguments, token="backup-4", callback=recorder))

        payload = _envelope(result)
        assert payload["data"]["pruned"] == 1
        _assert_1_based_monotonic(recorder.calls)
        assert recorder.calls[0] == (64, 64, "Backed up 64 of 64 bytes")
        pruned_progress, pruned_total, pruned_message = recorder.calls[-1]
        assert (pruned_progress, pruned_total) == (65, 65)
        assert pruned_message is not None
        assert pruned_message.startswith("Pruned backup ")
        assert pruned_message.endswith("(1/1)")
        assert len(recorder.calls) == 2

    def test_result_envelope_equals_the_call_without_progress(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)

        with_progress = asyncio.run(
            _call_tool(
                "maintenance_backup",
                {"path": str(self._source_in(tmp_path, 32, "with.accdb")), "params": {"retention": 5}, "confirm": True},
                token="backup-5",
                callback=_Recorder(),
            )
        )
        without_progress = asyncio.run(
            _call_tool(
                "maintenance_backup",
                {
                    "path": str(self._source_in(tmp_path, 32, "plain.accdb")),
                    "params": {"retention": 5},
                    "confirm": True,
                },
            )
        )

        assert _backup_envelope(with_progress) == _backup_envelope(without_progress)
        assert with_progress.is_error is without_progress.is_error is False

    def test_call_without_a_progress_token_sends_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)
        source = self._source(tmp_path, size=32)
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool(
                "maintenance_backup",
                {"path": str(source), "params": {"retention": 5}, "confirm": True},
                callback=recorder,
            )
        )

        assert recorder.calls == []
        assert result.is_error is False
        # The backup itself still happened.
        assert _envelope(result)["data"]["manifest"]["size_bytes"] == 32

    def test_a_failing_progress_send_does_not_change_the_result(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _serializable_results(monkeypatch)
        source = self._source_in(tmp_path, 32, "baseline.accdb")
        arguments = {"path": str(source), "params": {"retention": 5}, "confirm": True}
        baseline = asyncio.run(_call_tool("maintenance_backup", arguments))

        async def _raise(self, progress, total=None, message=None):
            raise RuntimeError("transport is gone")

        monkeypatch.setattr(Context, "report_progress", _raise)
        source = self._source_in(tmp_path, 32, "failing.accdb")
        arguments = {"path": str(source), "params": {"retention": 5}, "confirm": True}
        recorder = _Recorder()
        result = asyncio.run(_call_tool("maintenance_backup", arguments, token="backup-6", callback=recorder))

        assert recorder.calls == []
        assert result.is_error is False
        assert _backup_envelope(result) == _backup_envelope(baseline)


class TestApplicationBackupCallback:
    """S3 at the seam the tool uses: a plain callback, nothing MCP-aware."""

    def test_callback_receives_the_bytes_then_each_prune(self, tmp_path: Path):
        calls: list[tuple[int, int | None, str]] = []
        source = tmp_path / "db.accdb"
        source.write_bytes(b"y" * 40)
        use_cases = MaintenanceUseCases(readonly=True, db_path=None, allowed_dirs=[tmp_path])

        use_cases.backup(str(source), retention=1)
        time.sleep(0.01)
        result = use_cases.backup(
            str(source),
            retention=1,
            on_progress=lambda progress, total, message: calls.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert calls[0] == (40, 40, "Backed up 40 of 40 bytes")
        assert calls[-1][0] == calls[-1][1] == 41
        assert calls[-1][2].startswith("Pruned backup ")

    def test_without_a_callback_the_backup_is_unchanged(self, tmp_path: Path):
        """PRESERVE: existing callers keep the exact previous behavior."""
        source = tmp_path / "db.accdb"
        source.write_bytes(b"fake db content")
        use_cases = MaintenanceUseCases(readonly=True, db_path=None, allowed_dirs=[tmp_path])

        result = use_cases.backup(str(source))

        assert isinstance(result, Ok)
        assert result.data["manifest"]["sha256"] == hashlib.sha256(b"fake db content").hexdigest()
        assert Path(result.data["manifest_path"]).exists()


# =============================================================================
# S4: maintenance_salvage_database (one notification per table)
# =============================================================================

SALVAGE_REPORTS: list[dict[str, Any]] = [
    {"table_name": "Customers", "salvaged_rows": 3, "error": None},
    {"table_name": "Order Details", "salvaged_rows": 0, "error": "Cannot read table"},
    {"table_name": "Orders", "salvaged_rows": 2, "error": None},
]


def _route_salvage(monkeypatch: pytest.MonkeyPatch, reports: list[dict[str, Any]], tmp_path: Path) -> MagicMock:
    """Route the salvage backend seam to a fake adapter, as test_maintenance_recovery does."""
    adapter = MagicMock()
    adapter.salvage_tables.return_value = reports
    monkeypatch.setattr(
        "ms_access_mcp.backends.BackendSelector.get_adapter",
        lambda **_kwargs: adapter,
    )
    return adapter


def _salvage_envelope(result) -> dict[str, Any]:
    """The envelope with the per-call paths removed (salvage timestamps the renamed file)."""
    payload = _envelope(result)
    data = payload.get("data")
    if isinstance(data, dict):
        for volatile in ("renamed_path", "new_path"):
            data.pop(volatile, None)
    return payload


class TestMaintenanceSalvageReportsProgress:
    """S4: one notification per table, total = number of tables, message names the table."""

    @staticmethod
    def _database(tmp_path: Path, name: str) -> Path:
        """A fresh corrupt file: salvage renames the file, so each call needs its own."""
        database = tmp_path / name
        database.write_bytes(b"CORRUPT CONTENT")
        return database

    def test_one_notification_per_table_in_order(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)
        database = self._database(tmp_path, "db.accdb")
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool(
                "maintenance_salvage_database",
                {"path": str(database), "confirm": True},
                token="salvage-1",
                callback=recorder,
            )
        )

        assert result.is_error is False
        assert recorder.calls == [
            (1, 3, "Salvaged table Customers (1/3)"),
            (2, 3, "Salvaged table Order Details (2/3)"),
            (3, 3, "Salvaged table Orders (3/3)"),
        ]
        payload = _envelope(result)
        assert payload["data"]["total_tables"] == 3
        assert payload["data"]["lost_table_count"] == 1
        assert payload["data"]["tables"] == SALVAGE_REPORTS

    def test_result_envelope_equals_the_call_without_progress(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)

        with_progress = asyncio.run(
            _call_tool(
                "maintenance_salvage_database",
                {"path": str(self._database(tmp_path, "with.accdb")), "confirm": True},
                token="salvage-2",
                callback=_Recorder(),
            )
        )
        without_progress = asyncio.run(
            _call_tool(
                "maintenance_salvage_database",
                {"path": str(self._database(tmp_path, "plain.accdb")), "confirm": True},
            )
        )

        assert _salvage_envelope(with_progress) == _salvage_envelope(without_progress)
        assert with_progress.is_error is without_progress.is_error is False

    def test_call_without_a_progress_token_sends_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)
        database = self._database(tmp_path, "db.accdb")
        recorder = _Recorder()

        result = asyncio.run(
            _call_tool("maintenance_salvage_database", {"path": str(database), "confirm": True}, callback=recorder)
        )

        assert recorder.calls == []
        assert _envelope(result)["data"]["total_tables"] == 3

    def test_a_failing_progress_send_does_not_change_the_result(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        monkeypatch.setattr(maintenance_tools, "allowed_dirs_from_env", lambda: [tmp_path])
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)
        baseline = asyncio.run(
            _call_tool(
                "maintenance_salvage_database",
                {"path": str(self._database(tmp_path, "baseline.accdb")), "confirm": True},
            )
        )

        async def _raise(self, progress, total=None, message=None):
            raise RuntimeError("transport is gone")

        monkeypatch.setattr(Context, "report_progress", _raise)
        recorder = _Recorder()
        result = asyncio.run(
            _call_tool(
                "maintenance_salvage_database",
                {"path": str(self._database(tmp_path, "db.accdb")), "confirm": True},
                token="salvage-3",
                callback=recorder,
            )
        )

        assert recorder.calls == []
        assert result.is_error is False
        assert _salvage_envelope(result) == _salvage_envelope(baseline)


class TestApplicationSalvageCallback:
    """S4 at the seam the tool uses: a plain callback, nothing MCP-aware."""

    def test_callback_receives_one_call_per_table(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)
        database = tmp_path / "db.accdb"
        database.write_bytes(b"CORRUPT CONTENT")
        calls: list[tuple[int, int | None, str]] = []

        result = MaintenanceUseCases(readonly=False, db_path=None, allowed_dirs=[tmp_path]).salvage_database(
            str(database),
            confirm=True,
            on_progress=lambda progress, total, message: calls.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert calls == [
            (1, 3, "Salvaged table Customers (1/3)"),
            (2, 3, "Salvaged table Order Details (2/3)"),
            (3, 3, "Salvaged table Orders (3/3)"),
        ]

    def test_without_a_callback_the_salvage_is_unchanged(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """PRESERVE: existing callers keep the exact previous behavior."""
        _route_salvage(monkeypatch, SALVAGE_REPORTS, tmp_path)
        database = tmp_path / "db.accdb"
        database.write_bytes(b"CORRUPT CONTENT")

        result = MaintenanceUseCases(readonly=False, db_path=None, allowed_dirs=[tmp_path]).salvage_database(
            str(database), confirm=True
        )

        assert isinstance(result, Ok)
        assert result.data["total_tables"] == 3
        assert result.data["lost_table_count"] == 1

    def test_an_empty_report_list_sends_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        _route_salvage(monkeypatch, [], tmp_path)
        database = tmp_path / "db.accdb"
        database.write_bytes(b"CORRUPT CONTENT")
        calls: list[tuple[int, int | None, str]] = []

        result = MaintenanceUseCases(readonly=False, db_path=None, allowed_dirs=[tmp_path]).salvage_database(
            str(database),
            confirm=True,
            on_progress=lambda progress, total, message: calls.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert calls == []


# =============================================================================
# S1: the tool-side sink adapter (known vs unknown total)
# =============================================================================


class _FakeRequestContext:
    """The minimum ``ctx.request_context`` the shared helper reads: the request ``_meta``."""

    def __init__(self, token: str | None) -> None:
        self.meta: dict[str, Any] | None = None if token is None else {"progress_token": token}


class _FakeContext:
    """A sync-tool ``Context`` stand-in that records what the helper sends."""

    def __init__(self, token: str | None) -> None:
        self.request_context = _FakeRequestContext(token)
        self.calls: list[tuple[float, float | None, str | None]] = []

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.calls.append((progress, total, message))


def _send_from_worker_thread(sink, progress: int, total: int | None, message: str) -> None:
    """Call the sink exactly as a sync tool does: on an AnyIO worker thread."""

    async def _scenario() -> None:
        await anyio.to_thread.run_sync(lambda: sink(progress, total, message))

    anyio.run(_scenario)


class TestProgressSinkAdapter:
    """S1: the tools' sink carries an unknown total through the shared helper."""

    def test_omits_the_total_when_the_operation_does_not_know_it(self):
        from ms_access_mcp.mcp_tools.core import _progress_sink

        ctx = _FakeContext("export-1")
        sink = _progress_sink(ctx)
        assert sink is not None

        _send_from_worker_thread(sink, 1000, None, "Exported 1000 rows")

        assert ctx.calls == [(1000, None, "Exported 1000 rows")]

    def test_forwards_a_known_total(self):
        from ms_access_mcp.mcp_tools.core import _progress_sink

        ctx = _FakeContext("export-2")
        sink = _progress_sink(ctx)
        assert sink is not None

        _send_from_worker_thread(sink, 1000, 2500, "Exported 1000 rows")

        assert ctx.calls == [(1000, 2500, "Exported 1000 rows")]

    def test_returns_none_when_nothing_can_be_reported(self):
        from ms_access_mcp.mcp_tools.core import _progress_sink

        assert _progress_sink(None) is None
        assert _progress_sink(_FakeContext(None)) is None
        assert _progress_sink(Context()) is None


# =============================================================================
# S6: the published contract does not move (preserve)
# =============================================================================


class TestPublishedContractUnchanged:
    """S6: the context parameter is not an argument and no tool listing moved."""

    def test_full_profile_tools_list_is_byte_identical(self):
        async def _digest() -> str:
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

        assert asyncio.run(_digest()) == FULL_PROFILE_TOOLS_DIGEST

    def test_no_progress_tool_publishes_the_context_parameter(self):
        async def _schemas() -> dict[str, Any]:
            tools = await build_server("full").list_tools()
            return {tool.name: tool.input_schema for tool in tools}

        schemas = asyncio.run(_schemas())
        offenders = {
            name: sorted(schema.get("properties", {}))
            for name, schema in schemas.items()
            if {"ctx", "context"} & set(schema.get("properties", {}))
        }
        assert offenders == {}
