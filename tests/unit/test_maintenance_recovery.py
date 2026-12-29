"""Tests for recovery rungs (plan 047): Rung 1 retry, Rung 3 CLI repair, Rung 4 salvage.

Pattern: model after test_credentials.py (tmp_path + fake adapters).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ms_access_mcp.application.database import DatabaseUseCases, _get_lock_file
from ms_access_mcp.application.maintenance import MaintenanceUseCases
from ms_access_mcp.errors import Err, Ok
from tests.unit.conftest import FakeDispatcher

# ---------------------------------------------------------------------------
# Rung 1 — .ldb-aware retry
# ---------------------------------------------------------------------------

class TestLdbAwareRetry:
    def test_lock_error_retries_up_to_3_times(self, tmp_path: Path) -> None:
        """Lock error + stale .ldb → retry up to 3 times before returning Err."""
        db = tmp_path / "test.accdb"
        db.write_bytes(b"FAKE")
        # Create a stale .ldb
        ldb = tmp_path / "test.ldb"
        ldb.write_bytes(b"lock")

        call_count = 0

        class FakeAdapter:
            def connect(self, path, password=None):
                nonlocal call_count
                call_count += 1
                raise Exception("[Microsoft][ODBC Microsoft Access Driver] Could not use; file already in use")

        with patch("ms_access_mcp.backends.BackendSelector.get_adapter") as mock_get:
            mock_adapter = FakeAdapter()
            mock_get.return_value = mock_adapter

            uc = DatabaseUseCases(readonly=False, allowed_dirs=[tmp_path])
            result = uc.open_database(str(db))

        assert isinstance(result, Err)
        assert call_count == 4  # 1 initial + 3 retries

    def test_non_lock_error_fails_immediately(self, tmp_path: Path) -> None:
        """Non-lock error → immediate fail, no retry."""
        db = tmp_path / "test.accdb"
        db.write_bytes(b"FAKE")

        call_count = 0

        class FakeAdapter:
            def connect(self, path, password=None):
                nonlocal call_count
                call_count += 1
                raise Exception("Some completely different error")

        with patch("ms_access_mcp.backends.BackendSelector.get_adapter") as mock_get:
            mock_adapter = FakeAdapter()
            mock_get.return_value = mock_adapter

            uc = DatabaseUseCases(readonly=False, allowed_dirs=[tmp_path])
            result = uc.open_database(str(db))

        assert isinstance(result, Err)
        assert call_count == 1  # no retries

    def test_no_stale_ldb_does_not_retry(self, tmp_path: Path) -> None:
        """Lock-like error but no .ldb file → no retry."""
        db = tmp_path / "test.accdb"
        db.write_bytes(b"FAKE")
        # No .ldb file

        call_count = 0

        class FakeAdapter:
            def connect(self, path, password=None):
                nonlocal call_count
                call_count += 1
                raise Exception("[ODBC] Could not use; file already in use")

        with patch("ms_access_mcp.backends.BackendSelector.get_adapter") as mock_get:
            mock_adapter = FakeAdapter()
            mock_get.return_value = mock_adapter

            uc = DatabaseUseCases(readonly=False, allowed_dirs=[tmp_path])
            result = uc.open_database(str(db))

        assert isinstance(result, Err)
        assert call_count == 1  # no retries

    def test_get_lock_file_ldb(self, tmp_path: Path) -> None:
        db = tmp_path / "test.accdb"
        db.touch()
        ldb = tmp_path / "test.ldb"
        ldb.touch()
        assert _get_lock_file(str(db)) == str(ldb)

    def test_get_lock_file_laccdb(self, tmp_path: Path) -> None:
        db = tmp_path / "test.accdb"
        db.touch()
        laccdb = tmp_path / "test.laccdb"
        laccdb.touch()
        assert _get_lock_file(str(db)) == str(laccdb)

    def test_get_lock_file_none(self, tmp_path: Path) -> None:
        db = tmp_path / "test.accdb"
        db.touch()
        assert _get_lock_file(str(db)) is None


# ---------------------------------------------------------------------------
# Rung 2 — recover_access
# ---------------------------------------------------------------------------

class TestRecoverAccess:
    def test_fresh_use_case_returns_err_not_assertion(self, tmp_path: Path) -> None:
        """recover_access on a fresh use case (no db_path) → Err envelope, not AssertionError."""
        mc = MaintenanceUseCases()

        with patch("sys.platform", "win32"):
            with patch(
                "ms_access_mcp.application.maintenance.kill_access_processes",
                return_value=([], []),
            ):
                result = mc.recover_access(confirm=True)

        assert isinstance(result, Err), f"Expected Err, got {result!r}"
        assert "db_path" in result.message or "adapter" in result.message.lower()


# ---------------------------------------------------------------------------
# Rung 3 — msaccess /compact CLI escalation
# ---------------------------------------------------------------------------

class _FakePopen:
    """Deterministic substitute for subprocess.Popen in repair CLI tests."""

    def __init__(
        self,
        argv: list[str],
        *,
        returncode: int = 0,
        stderr: bytes = b"",
        create_target: bytes | None = None,
        timeout: bool = False,
    ) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stderr = stderr
        self._create_target = create_target
        self._timeout = timeout
        self._timeout_raised = False
        self._created = False
        self.kill_calls = 0

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        if self._timeout and not self._timeout_raised:
            self._timeout_raised = True
            raise subprocess.TimeoutExpired("msaccess.exe", timeout or 0)
        if self._create_target is not None and not self._created:
            self._created = True
            Path(self.argv[3]).write_bytes(self._create_target)
        return b"", self.stderr

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9


class TestRepairWithAccessCli:
    def _install(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, popen: _FakePopen) -> Path:
        exe = tmp_path / "fake_msaccess.exe"
        exe.write_bytes(b"stub")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance._find_msaccess_exe",
            lambda: str(exe),
        )
        def make_popen(argv: list[str], **_kwargs: Any) -> _FakePopen:
            popen.argv = argv
            return popen

        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance.subprocess.Popen",
            make_popen,
        )
        return exe

    def test_confirm_gate_blocks_execution(self, tmp_path: Path) -> None:
        """repair_with_access_cli refuses when confirm=False."""
        mc = MaintenanceUseCases()
        result = mc.repair_with_access_cli(str(tmp_path / "db.accdb"), confirm=False)
        assert isinstance(result, Err)
        assert "confirm" in result.message.lower()

    def test_missing_file_returns_err(self, tmp_path: Path) -> None:
        """Refuses if file doesn't exist."""
        mc = MaintenanceUseCases()
        result = mc.repair_with_access_cli(str(tmp_path / "nonexistent.accdb"), confirm=True)
        assert isinstance(result, Err)
        assert "not found" in result.message.lower()

    def test_off_windows_returns_err(self, tmp_path: Path) -> None:
        """Refuses non-Windows platforms."""
        with patch("sys.platform", "linux"):
            mc = MaintenanceUseCases()
            result = mc.repair_with_access_cli(str(tmp_path / "db.accdb"), confirm=True)
        assert isinstance(result, Err)
        assert "windows" in result.message.lower()

    def test_missing_executable_returns_err(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns Err when msaccess.exe cannot be found."""
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        monkeypatch.setattr("ms_access_mcp.application.maintenance._find_msaccess_exe", lambda: None)
        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        result = mc.repair_with_access_cli(str(db), confirm=True)
        assert isinstance(result, Err)
        assert "not found" in result.message.lower() or "access" in result.message.lower()

    @pytest.mark.parametrize(("variable", "root_rel"), [
        ("ProgramFiles", Path("Microsoft Office") / "root" / "Office16"),
        ("ProgramFiles(x86)", Path("Microsoft Office") / "root" / "Office16"),
        ("ProgramFiles", Path("Microsoft Office") / "Office16"),
    ])
    def test_click_to_run_and_standard_program_files_locations_found(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        variable: str,
        root_rel: Path,
    ) -> None:
        from ms_access_mcp.application import maintenance

        exe = tmp_path / root_rel / "msaccess.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"stub")
        monkeypatch.setenv("ProgramFiles", str(tmp_path if variable == "ProgramFiles" else tmp_path / "empty"))
        monkeypatch.setenv(
            "ProgramFiles(x86)",
            str(tmp_path if variable == "ProgramFiles(x86)" else tmp_path / "empty2"),
        )
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(maintenance, "_registry_msaccess_paths", lambda: [])
        monkeypatch.setattr(maintenance.shutil, "which", lambda _name: None)
        assert maintenance._find_msaccess_exe() == str(exe)

    def test_app_paths_registry_entry_is_used(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from ms_access_mcp.application import maintenance
        from ms_access_mcp.backends import office_registry

        exe = tmp_path / "App Path" / "msaccess.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"stub")
        monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty"))
        monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty2"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setattr(maintenance.shutil, "which", lambda _name: None)
        from tests.helpers.fake_registry import FakeRegistry

        fake = FakeRegistry()
        fake.add_key(
            "HKLM",
            r"Software\Microsoft\Windows\CurrentVersion\App Paths\msaccess.exe",
            {"": str(exe)},
        )
        monkeypatch.setattr(office_registry, "WinRegistry", lambda: fake)
        assert maintenance._find_msaccess_exe() == str(exe)

    def test_subprocess_success_uses_a_copy_and_returns_str_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"ORIGINAL DB")
        popen: list[_FakePopen] = []

        def make_popen(argv: list[str], **_kwargs: Any) -> _FakePopen:
            assert Path(argv[1]).is_file()
            assert Path(argv[1]).read_bytes() == b"ORIGINAL DB"
            assert argv[1] != str(db)
            assert not any('"' in arg for arg in argv)
            popen.append(_FakePopen(argv, create_target=b"COMPACTED DB"))
            return popen[-1]

        exe = self._install(monkeypatch, tmp_path, _FakePopen(["x"]))
        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance.subprocess.Popen", make_popen
        )
        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance._verify_access_cli_output",
            lambda _target: None,
        )

        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )

        assert isinstance(result, Ok), result
        assert result.data["original_path"] == str(db)
        assert result.data["exe_used"] == str(exe)
        assert isinstance(result.data["target_path"], str)
        target = Path(result.data["target_path"])
        assert target.read_bytes() == b"COMPACTED DB"
        assert db.read_bytes() == b"ORIGINAL DB"
        argv = popen[0].argv
        assert argv[0] == str(exe)
        assert argv[2] == "/compact"
        assert not Path(argv[1]).exists()

    def test_exit_zero_without_output_returns_err(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        self._install(monkeypatch, tmp_path, _FakePopen(["x"], create_target=None))
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "escalating" in result.message

    def test_exit_zero_empty_target_returns_err(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        self._install(monkeypatch, tmp_path, _FakePopen(["x"], create_target=b""))
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "empty" in result.message.lower()
        assert "escalating" in result.message

    def test_stale_fixed_target_never_passes_as_new_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        stale_dir = Path(tempfile.gettempdir()) / "ms_access_cli_repair"
        stale_dir.mkdir(parents=True, exist_ok=True)
        stale = stale_dir / f"repair_{db.name}"
        stale.write_bytes(b"STALE VALID OUTPUT")
        self._install(monkeypatch, tmp_path, _FakePopen(["x"], create_target=None))
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert stale.read_bytes() == b"STALE VALID OUTPUT"

    def test_unopenable_target_returns_err(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        self._install(monkeypatch, tmp_path, _FakePopen(["x"], create_target=b"NOT A DATABASE"))
        monkeypatch.setattr(
            "ms_access_mcp.backends.BackendSelector.get_adapter",
            staticmethod(lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("bad file"))),
        )
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "does not open" in result.message.lower()
        assert "escalating" in result.message

    def test_subprocess_timeout_returns_err_and_kills_only_its_child(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"ORIGINAL")
        fake = _FakePopen(["x"], timeout=True)
        self._install(monkeypatch, tmp_path, fake)
        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance.subprocess.run",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run called")),
        )
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "timed out" in result.message.lower()
        assert fake.kill_calls == 1
        assert db.read_bytes() == b"ORIGINAL"

    def test_subprocess_nonzero_exit_returns_err(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"FAKE")
        self._install(
            monkeypatch,
            tmp_path,
            _FakePopen(["x"], returncode=1, stderr=b"compact failed"),
        )
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "compact failed" in result.message

    def test_verification_failure_cleans_target_and_leaves_original(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"ORIGINAL")
        fake = _FakePopen(["x"], create_target=b"OUTPUT")
        self._install(monkeypatch, tmp_path, fake)
        monkeypatch.setattr(
            "ms_access_mcp.application.maintenance._verify_access_cli_output",
            lambda _target: "verification failed",
        )
        result = MaintenanceUseCases(allowed_dirs=[tmp_path]).repair_with_access_cli(
            str(db), confirm=True
        )
        assert isinstance(result, Err), result
        assert "verification failed" in result.message
        assert db.read_bytes() == b"ORIGINAL"
        target = Path(fake.argv[3])
        assert not target.exists()
        assert not Path(fake.argv[1]).exists()


# ---------------------------------------------------------------------------
# Rung 4 — salvage_database
# ---------------------------------------------------------------------------

class TestSalvageDatabase:
    def test_confirm_gate_blocks(self, tmp_path: Path) -> None:
        """salvage_database refuses when confirm=False."""
        mc = MaintenanceUseCases()
        result = mc.salvage_database(str(tmp_path / "db.accdb"), confirm=False)
        assert isinstance(result, Err)
        assert "confirm" in result.message.lower()

    def test_missing_file_returns_err(self, tmp_path: Path) -> None:
        """Refuses if file doesn't exist."""
        mc = MaintenanceUseCases()
        result = mc.salvage_database(str(tmp_path / "nonexistent.accdb"), confirm=True)
        assert isinstance(result, Err)

    def test_renames_original_to_corrupt(self, tmp_path: Path) -> None:
        """Renames the original file to .corrupt-<timestamp>."""
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeDB:
            TableDefs = []
            def Close(self):
                pass

        class _FakeDBEngine:
            def OpenDatabase(self, path):
                return _FakeDB()
            def CreateDatabase(self, path, locale, options):
                pass

        class _FakeApp:
            DBEngine = _FakeDBEngine()

        class _FakeDispatcher(FakeDispatcher):
            def start(self):
                pass

            def shutdown(self):
                pass

        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter") as mock_get:
                mock_adapter = MagicMock()
                mock_get.return_value = mock_adapter
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Ok), f"Expected Ok, got {result!r}"
        data = result.data
        assert "renamed_path" in data
        renamed = Path(data["renamed_path"])
        assert renamed.exists()
        assert ".corrupt-" in renamed.name
        assert not db.exists()  # original was renamed

    def test_per_table_loss_recorded(self, tmp_path: Path) -> None:
        """A table that fails to open is recorded as lost."""
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeTableDef:
            def __init__(self, name):
                self.Name = name

        class _FakeField:
            def __init__(self, name, value, ftype=10, fsize=255):
                self.Name = name
                self.Type = ftype
                self.Size = fsize
                self.Value = value

        class _FakeFields:
            def __init__(self, rows, offset=0):
                self._rows = rows
                self._offset = offset

            @property
            def Count(self):
                return len(self._rows[0]) if self._rows else 0

            def __call__(self, i):
                val = self._rows[0][i] if self._rows else None
                # Infer DAO type from Python type
                if isinstance(val, bool):
                    t, s = 1, 1
                elif isinstance(val, int):
                    t, s = 4, 4
                elif isinstance(val, float):
                    t, s = 7, 8
                elif isinstance(val, str):
                    t, s = 10, min(len(val), 255) if val else 255
                else:
                    t, s = 12, 0  # MEMO
                return _FakeField(f"field_{i}", val, t, s)

        class _FakeRS:
            def __init__(self, rows):
                self._rows = rows
                self._i = 0

            @property
            def EOF(self):
                return self._i >= len(self._rows)

            def MoveNext(self):
                self._i += 1

            @property
            def Fields(self):
                return _FakeFields(self._rows)

            def AddNew(self):
                pass

            def Update(self):
                pass

            def CancelUpdate(self):
                pass

            def Close(self):
                pass

        class _FakeDB:
            TableDefs = [_FakeTableDef("good_table"), _FakeTableDef("bad_table")]

            def OpenRecordset(self, sql, type_=2):
                if "bad_table" in sql:
                    raise Exception("Cannot read table")
                return _FakeRS([[1, "row1"]])

            def Execute(self, sql, options=None):
                # Silently succeed for test purposes
                pass

            def Close(self):
                pass

        class _FakeDBEngine:
            def OpenDatabase(self, path):
                return _FakeDB()
            def CreateDatabase(self, path, locale, options):
                pass

        class _FakeApp:
            DBEngine = _FakeDBEngine()

        class _FakeDispatcher:
            def __init__(self):
                self._fake_engine = _FakeDBEngine()

            def start(self):
                pass

            def call(self, fn, engine=None):
                return fn(self._fake_engine)

            def shutdown(self):
                pass

        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter") as mock_get:
                mock_adapter = MagicMock()
                mock_adapter.salvage_tables.return_value = [
                    {"table_name": "good_table", "salvaged_rows": 1, "error": None},
                    {"table_name": "bad_table", "salvaged_rows": 0, "error": "Cannot read table"},
                ]
                mock_get.return_value = mock_adapter
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Ok), f"Expected Ok, got {result!r}"
        data = result.data
        tables = data.get("tables", [])
        bad = next((t for t in tables if t["table_name"] == "bad_table"), None)
        assert bad is not None
        assert bad["salvaged_rows"] == 0
        assert "Cannot read table" in bad["error"]
        # good_table was iterated without error (salvaged_rows may be 0 if param binding
        # fails in the fake, but no error means iteration succeeded)
        good = next((t for t in tables if t["table_name"] == "good_table"), None)
        assert good is not None
        assert good["error"] is None

    def test_salvage_failure_returns_error_with_corrupt_path(self, tmp_path: Path) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeDispatcher:
            def start(self):
                pass

            def call(self, fn, engine=None):
                return fn(engine)

            def shutdown(self):
                pass

        adapter = MagicMock()
        adapter.salvage_tables.side_effect = RuntimeError("COM failure")
        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter", return_value=adapter):
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Err)
        corrupt_path = next(tmp_path.glob("db.corrupt-*.accdb"))
        assert str(corrupt_path).replace("\\", "\\\\") in result.message
        assert "do not re-run salvage" in result.message
        adapter.disconnect.assert_called_once_with()

    def test_salvage_disconnects_adapter_after_success(self, tmp_path: Path) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeDispatcher:
            def start(self):
                pass

            def call(self, fn, engine=None):
                return fn(engine)

            def shutdown(self):
                pass

        adapter = MagicMock()
        adapter.salvage_tables.return_value = []
        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter", return_value=adapter):
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Ok)
        adapter.disconnect.assert_called_once_with()

    def test_salvage_disconnects_adapter_after_failure(self, tmp_path: Path) -> None:
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeDispatcher:
            def start(self):
                pass

            def call(self, fn, engine=None):
                return fn(engine)

            def shutdown(self):
                pass

        adapter = MagicMock()
        adapter.salvage_tables.side_effect = RuntimeError("COM failure")
        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter", return_value=adapter):
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Err)
        adapter.disconnect.assert_called_once_with()

    def test_salvage_disconnects_adapter_when_create_fresh_fails(self, tmp_path: Path) -> None:
        """The fresh adapter is disconnected even if create_database itself fails."""
        db = tmp_path / "db.accdb"
        db.write_bytes(b"CORRUPT CONTENT")

        class _FakeDispatcher:
            def start(self):
                pass

            def call(self, fn, engine=None):
                return fn(engine)

            def shutdown(self):
                pass

        adapter = MagicMock()
        adapter.create_database.side_effect = RuntimeError("disk full")
        mc = MaintenanceUseCases(allowed_dirs=[tmp_path])
        with patch("ms_access_mcp.backends.dispatcher.ComDispatcher", return_value=_FakeDispatcher()):
            with patch("ms_access_mcp.backends.BackendSelector.get_adapter", return_value=adapter):
                result = mc.salvage_database(str(db), confirm=True)

        assert isinstance(result, Err)
        assert "Cannot create fresh database" in result.message
        adapter.disconnect.assert_called_once_with()
