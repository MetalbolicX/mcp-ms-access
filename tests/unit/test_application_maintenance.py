"""Tests for application/maintenance.py — MaintenanceUseCases with fakes for TDD."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ms_access_mcp.application.database import Err, Ok


@pytest.fixture(autouse=True)
def isolate_maintenance_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("TMP", "TEMP", "TMPDIR"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)


class FakeMaintenanceAdapter:
    """Fake adapter for testing MaintenanceUseCases."""

    def __init__(self, connected: bool = True, compact_error: str | None = None):
        self.connected = connected
        self.calls: list[tuple[str, tuple, dict]] = []
        self._compact_error = compact_error
        self._recover_called = False

    def connect(self, db_path: str | None = None, /) -> bool:
        self.connected = True
        self.calls.append(("connect", (db_path,), {}))
        return True

    def disconnect(self) -> None:
        self.connected = False

    def compact_repair(self, path: str, mode: str) -> dict[str, Any]:
        self.calls.append(("compact_repair", (path, mode), {}))
        if self._compact_error:
            raise RuntimeError(self._compact_error)
        return {
            "original_size": 1024,
            "compacted_size": 512,
        }

    def recover(self) -> bool:
        self.calls.append(("recover", (), {}))
        self._recover_called = True
        return True


# =============================================================================
# TestBackup
# =============================================================================


class TestBackup:
    def test_backup_happy(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "test.accdb"
        source.write_bytes(b"fake db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.backup(str(source))

        assert isinstance(result, Ok)
        assert "backup_path" in result.data
        assert "manifest" in result.data
        assert result.data["manifest"]["kind"] == "backup"
        assert result.data["manifest"]["source_path"] == str(source)
        assert result.data["manifest"]["sha256"] == hashlib.sha256(b"fake db content").hexdigest()

    def test_backup_creates_manifest(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "test.accdb"
        source.write_bytes(b"fake db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.backup(str(source))

        assert isinstance(result, Ok)
        manifest_path = result.data["manifest_path"]
        assert Path(manifest_path).exists()
        with Path(manifest_path).open() as f:
            manifest = json.load(f)
        assert manifest["kind"] == "backup"
        assert manifest["source_path"] == str(source)

    def test_backup_retention_prunes_old(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "test.accdb"
        source.write_bytes(b"fake db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        for i in range(7):
            uc.backup(str(source), retention=5)
            time.sleep(0.01)

        result = uc.backup(str(source), retention=5)
        assert isinstance(result, Ok)
        assert result.data["kept"] == 5
        assert result.data["pruned"] >= 1

    def test_backup_source_not_found(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.backup(str(tmp_path / "nonexistent.accdb"))

        assert isinstance(result, Err)
        assert "not found" in result.message


# =============================================================================
# TestCreateDevCopy
# =============================================================================


class TestCreateDevCopy:
    def test_create_dev_copy_happy(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.create_dev_copy(source=str(source))

        assert isinstance(result, Ok)
        assert "dev_path" in result.data
        assert "manifest_path" in result.data
        assert result.data["production_path"] == str(source)
        assert Path(result.data["dev_path"]).exists()

    def test_create_dev_copy_manifest_written(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.create_dev_copy(source=str(source))

        assert isinstance(result, Ok)
        manifest_path = result.data["manifest_path"]
        assert Path(manifest_path).exists()
        with Path(manifest_path).open() as f:
            manifest = json.load(f)
        assert manifest["production_path"] == str(source)
        assert manifest["deployed_at"] is None

    def test_create_dev_copy_already_active(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result1 = uc.create_dev_copy(source=str(source))
        assert isinstance(result1, Ok)

        result2 = uc.create_dev_copy(source=str(source))
        assert isinstance(result2, Err)
        assert "already active" in result2.message

    def test_create_dev_copy_no_source_no_db_path(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.create_dev_copy(source=None)

        assert isinstance(result, Err)

    def test_create_dev_copy_uses_disposable_dir(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.create_dev_copy(source=str(source))

        assert isinstance(result, Ok)
        dev_path = result.data["dev_path"]
        assert "ms_access_dev" in dev_path


# =============================================================================
# TestDeployDevCopy
# =============================================================================


class TestDeployDevCopy:
    def test_deploy_dev_copy_happy(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_source = tmp_path / "dev.accdb"
        dev_source.write_bytes(b"dev content")
        target = tmp_path / "target.accdb"
        target.write_bytes(b"original content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.deploy_dev_copy(
            dev_path=str(dev_source),
            target=str(target),
            confirm=True,
            preflight_backup=False,
        )

        assert isinstance(result, Ok)
        assert result.data["target"] == str(target)
        assert target.read_bytes() == b"dev content"

    def test_deploy_dev_copy_deletes_manifest(self, tmp_path):
        import shutil

        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_dir = str(Path(tempfile.gettempdir()) / "ms_access_dev")
        if Path(dev_dir).exists():
            shutil.rmtree(dev_dir)

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod content")
        target = tmp_path / "target.accdb"
        target.write_bytes(b"target content")

        adapter = FakeMaintenanceAdapter()
        # Allow both pytest tmp_path and system temp (where dev copies are created)
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path, Path(tempfile.gettempdir())])

        create_result = uc.create_dev_copy(source=str(source))
        assert isinstance(create_result, Ok)
        manifest_path = create_result.data["manifest_path"]
        actual_dev_path = create_result.data["dev_path"]

        deploy_result = uc.deploy_dev_copy(
            dev_path=actual_dev_path,
            target=str(target),
            confirm=True,
            preflight_backup=False,
        )
        assert isinstance(deploy_result, Ok)

        assert not Path(manifest_path).exists()

    def test_deploy_dev_copy_no_confirm(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_source = tmp_path / "dev.accdb"
        dev_source.write_bytes(b"dev content")
        target = tmp_path / "target.accdb"
        target.write_bytes(b"original content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.deploy_dev_copy(
            dev_path=str(dev_source),
            target=str(target),
            confirm=False,
            preflight_backup=False,
        )

        assert isinstance(result, Err)
        assert "requires explicit confirmation" in result.message

    def test_deploy_dev_copy_preflight_backup_blocks_on_failure(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_source = tmp_path / "dev.accdb"
        dev_source.write_bytes(b"dev content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        bad_target = str(tmp_path / "nonexistent" / "target.accdb")
        result = uc.deploy_dev_copy(
            dev_path=str(dev_source),
            target=bad_target,
            confirm=True,
            preflight_backup=True,
        )

        assert isinstance(result, Err)


# =============================================================================
# TestDevCopyStatus
# =============================================================================


class TestDevCopyStatus:
    def test_dev_copy_status_no_manifest(self, tmp_path):
        import shutil

        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_dir = str(Path(tempfile.gettempdir()) / "ms_access_dev")
        if Path(dev_dir).exists():
            shutil.rmtree(dev_dir)

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])
        result = uc.dev_copy_status()

        assert isinstance(result, Ok)
        assert result.data["active"] is False

    def test_dev_copy_status_with_manifest(self, tmp_path):
        import shutil

        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        dev_dir = str(Path(tempfile.gettempdir()) / "ms_access_dev")
        if Path(dev_dir).exists():
            shutil.rmtree(dev_dir)

        source = tmp_path / "prod.accdb"
        source.write_bytes(b"prod content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        create_result = uc.create_dev_copy(source=str(source))
        assert isinstance(create_result, Ok)

        result = uc.dev_copy_status()

        assert isinstance(result, Ok)
        assert result.data["active"] is True
        assert result.data["production_path"] == str(source)


# =============================================================================
# TestCompactRepair
# =============================================================================


class TestCompactRepair:
    def test_compact_repair_invalid_mode(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        target = tmp_path / "test.accdb"
        target.write_bytes(b"db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        mode: str = "invalid_mode"
        result = uc.compact_repair(
            path=str(target),
            mode=mode,  # type: ignore[arg-type]
            confirm=True,
        )

        assert isinstance(result, Err)
        assert "invalid_mode" in result.message

    def test_compact_repair_no_confirm(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        target = tmp_path / "test.accdb"
        target.write_bytes(b"db content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.compact_repair(
            path=str(target),
            mode="compact",
            confirm=False,
        )

        assert isinstance(result, Err)
        assert "requires explicit confirmation" in result.message

    def test_compact_repair_uses_helper_without_connecting_an_adapter(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        target = tmp_path / "test.accdb"
        target.write_bytes(b"db content")
        calls: list[tuple[str, str, str]] = []

        def fake_compact(path: str, mode: str, *, password: str = "") -> dict[str, int]:
            calls.append((path, mode, password))
            return {"original_size": len(b"db content"), "compacted_size": 7}

        monkeypatch.setattr(compact, "compact_repair_database", fake_compact)
        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.compact_repair(path=str(target), mode="compact", confirm=True)

        assert isinstance(result, Ok)
        assert calls == [(str(target), "compact", "")]
        assert adapter.calls == []
        assert result.data["stats"] == {"original_size": 10, "compacted_size": 7}

    def test_compact_repair_helper_error_returns_err_and_leaves_original(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        target = tmp_path / "test.accdb"
        target.write_bytes(b"ORIGINAL DB BYTES")
        before_mtime = target.stat().st_mtime_ns

        def fail_compact(_path: str, _mode: str, *, password: str = "") -> dict[str, int]:
            raise RuntimeError("DAO engine error")

        monkeypatch.setattr(compact, "compact_repair_database", fail_compact)
        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.compact_repair(path=str(target), mode="compact", confirm=True)

        assert isinstance(result, Err)
        assert "DAO engine error" in result.message
        assert target.read_bytes() == b"ORIGINAL DB BYTES"
        assert target.stat().st_mtime_ns == before_mtime
        assert adapter.calls == []

    def test_compact_repair_refuses_when_file_is_open_elsewhere_before_backup(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        target = tmp_path / "test.accdb"
        target.write_bytes(b"ORIGINAL DB BYTES")
        calls: list[str] = []
        monkeypatch.setattr(compact, "file_is_exclusively_available", lambda _path: False)
        monkeypatch.setattr(
            compact,
            "compact_repair_database",
            lambda path, mode, *, password="": calls.append(path) or {},
        )
        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.compact_repair(path=str(target), mode="compact", confirm=True)

        assert isinstance(result, Err)
        assert "open" in result.message.lower()
        assert calls == []
        assert adapter.calls == []
        assert not (tmp_path / "ms_access_backups").exists()
        assert target.read_bytes() == b"ORIGINAL DB BYTES"

    def test_compact_repair_refuses_path_outside_allowed_folders(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        allowed = tmp_path / "allowed"
        allowed.mkdir()
        other_temp = tmp_path / "othertemp"
        other_temp.mkdir()
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(other_temp))
        outside = tmp_path / "outside.accdb"
        outside.write_bytes(b"ORIGINAL")
        monkeypatch.setattr(
            compact, "compact_repair_database", lambda *_a, **_k: pytest.fail("called")
        )
        uc = MaintenanceUseCases(readonly=False, db_path=None, allowed_dirs=[allowed])

        result = uc.compact_repair(path=str(outside), mode="compact", confirm=True)

        assert isinstance(result, Err)
        assert "not allowed" in result.message.lower()
        assert outside.read_bytes() == b"ORIGINAL"

    def test_compact_repair_disposable_path_no_preflight(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        disposable_dir = tempfile.mkdtemp(prefix="ms_access_")
        target = Path(disposable_dir) / "test.accdb"
        with Path(target).open("wb") as f:
            f.write(b"db content")

        try:
            calls: list[str] = []
            monkeypatch.setattr(
                compact,
                "compact_repair_database",
                lambda path, mode, *, password="": calls.append(path)
                or {"original_size": 10, "compacted_size": 5},
            )
            adapter = FakeMaintenanceAdapter()
            uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

            result = uc.compact_repair(
                path=target,
                mode="compact",
                confirm=True,
            )

            assert isinstance(result, Ok)
            assert calls == [target]
            assert adapter.calls == []
            assert not (tmp_path / "ms_access_backups").exists()
        finally:
            shutil.rmtree(disposable_dir, ignore_errors=True)

    @pytest.mark.parametrize("backend", ["odbc"])
    def test_compact_repair_explicit_odbc_backend_refuses(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch, backend: str
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        target = tmp_path / "test.accdb"
        target.write_bytes(b"ORIGINAL DB BYTES")
        monkeypatch.setattr(
            compact, "compact_repair_database", lambda *_a, **_k: pytest.fail("called")
        )
        uc = MaintenanceUseCases(
            readonly=False,
            db_path=None,
            allowed_dirs=[tmp_path],
            backend=backend,
        )

        result = uc.compact_repair(path=str(target), mode="compact", confirm=True)

        assert isinstance(result, Err)
        assert "odbc" in result.message.lower()
        assert "com" in result.message.lower()
        assert target.read_bytes() == b"ORIGINAL DB BYTES"

    def test_compact_repair_odbc_env_choice_refuses(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases
        from ms_access_mcp.backends import compact

        target = tmp_path / "test.accdb"
        target.write_bytes(b"ORIGINAL DB BYTES")
        monkeypatch.setenv("ACCESS_MCP_BACKEND", "odbc")
        monkeypatch.setattr(
            compact, "compact_repair_database", lambda *_a, **_k: pytest.fail("called")
        )
        uc = MaintenanceUseCases(readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.compact_repair(path=str(target), mode="compact", confirm=True)

        assert isinstance(result, Err)
        assert "odbc" in result.message.lower()
        assert target.read_bytes() == b"ORIGINAL DB BYTES"


# =============================================================================
# TestDiagnoseEnvironment
# =============================================================================


class TestDiagnoseEnvironment:
    def test_diagnose_environment_returns_list_shape(self, tmp_path, monkeypatch):
        from ms_access_mcp import doctor
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        @dataclass
        class FakeCheck:
            name: str
            passed: bool
            message: str = ""
            details: dict = field(default_factory=dict)

        fake_checks = [
            FakeCheck(name="platform", passed=True, message="Windows x64", details={}),
            FakeCheck(name="packages", passed=True, message="All required packages installed", details={}),
        ]

        monkeypatch.setattr(doctor, "run_checks", lambda deep: fake_checks)

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=True, db_path=None, allowed_dirs=[tmp_path])

        result = uc.diagnose_environment()

        assert isinstance(result, Ok)
        assert isinstance(result.data, list)
        assert len(result.data) == 2
        assert result.data[0]["name"] == "platform"

    def test_diagnose_environment_calls_run_checks(self, tmp_path, monkeypatch):
        from ms_access_mcp import doctor
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        @dataclass
        class FakeCheck:
            name: str
            passed: bool
            message: str = ""
            details: dict = field(default_factory=dict)

        fake_checks = [FakeCheck(name="test", passed=True)]
        called = False

        def fake_run_checks(deep=False):
            nonlocal called
            called = True
            return fake_checks

        monkeypatch.setattr(doctor, "run_checks", fake_run_checks)

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=True, db_path=None, allowed_dirs=[tmp_path])

        uc.diagnose_environment()

        assert called

    def test_diagnose_with_path_adds_trusted_location_check(self, tmp_path, monkeypatch):
        """S7: a database path also reports whether its folder is trusted."""
        from ms_access_mcp import doctor
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        monkeypatch.setattr(doctor, "run_checks", lambda deep=False: [doctor.Check("platform", True, "ok")])
        monkeypatch.setattr(
            doctor,
            "check_trusted_location",
            lambda path: doctor.Check(
                "trusted_location",
                True,
                f"Database folder {path!r} is trusted",
                {"path": path, "is_trusted": True},
            ),
        )

        database = tmp_path / "db.accdb"
        database.write_bytes(b"fake database")
        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=True, db_path=None, allowed_dirs=[tmp_path])

        result = uc.diagnose_environment(str(database))

        assert isinstance(result, Ok)
        assert [check["name"] for check in result.data] == ["platform", "trusted_location"]
        assert result.data[-1]["details"]["is_trusted"] is True

    def test_diagnose_without_path_skips_trusted_location(self, tmp_path, monkeypatch):
        from ms_access_mcp import doctor
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        monkeypatch.setattr(doctor, "run_checks", lambda deep=False: [doctor.Check("platform", True, "ok")])

        def explode(path):
            raise AssertionError("must not check trust without a database path")

        monkeypatch.setattr(doctor, "check_trusted_location", explode)

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=True, db_path=None, allowed_dirs=[tmp_path])

        result = uc.diagnose_environment()

        assert [check["name"] for check in result.data] == ["platform"]

    def test_diagnose_falls_back_to_constructor_db_path(self, tmp_path, monkeypatch):
        from ms_access_mcp import doctor
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        monkeypatch.setattr(doctor, "run_checks", lambda deep=False: [doctor.Check("platform", True, "ok")])
        monkeypatch.setattr(
            doctor,
            "check_trusted_location",
            lambda path: doctor.Check(
                "trusted_location", True, f"{path} is not a Trusted Location", {"is_trusted": False}
            ),
        )

        database = tmp_path / "db.accdb"
        database.write_bytes(b"fake database")
        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(
            adapter=adapter, readonly=True, db_path=str(database), allowed_dirs=[tmp_path]
        )

        result = uc.diagnose_environment()

        assert [check["name"] for check in result.data] == ["platform", "trusted_location"]


# =============================================================================
# TestRecoverAccess
# =============================================================================


class TestRecoverAccess:
    def test_recover_access_no_confirm(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc.recover_access(confirm=False)

        assert isinstance(result, Err)
        assert "requires explicit confirmation" in result.message

    def test_recover_access_non_windows(self, tmp_path, monkeypatch):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        monkeypatch.setattr(sys, "platform", "linux")
        result = uc.recover_access(confirm=True)

        assert isinstance(result, Err)
        assert "only available on Windows" in result.message

    def test_recover_access_windows_with_confirm(self, tmp_path, monkeypatch):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        called_commands = []

        def fake_run(cmd, **kwargs):
            called_commands.append(cmd)
            if cmd[0] == "tasklist":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout='"MSACCESS.EXE","111","Console","1","12,000 K"\n"MSACCESS.EXE","222","Console","1","8,000 K"',
                    stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "platform", "win32")

        result = uc.recover_access(confirm=True)

        assert isinstance(result, Ok)
        taskkill_commands = [cmd for cmd in called_commands if cmd[0] == "taskkill"]
        assert len(taskkill_commands) == 1
        assert "/PID" in taskkill_commands[0]
        assert "111" in taskkill_commands[0]
        assert "222" in taskkill_commands[0]
        for cmd in called_commands:
            assert "/IM" not in cmd, f"/IM must never appear in recover kill: {cmd}"
        assert result.data["killed_pids"] == ["111", "222"]

    def test_recover_access_skips_kill_when_no_access_running(self, monkeypatch):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[Path(tempfile.gettempdir())])
        called_commands = []

        def fake_run(cmd, **kwargs):
            called_commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(sys, "platform", "win32")

        result = uc.recover_access(confirm=True)

        assert isinstance(result, Ok)
        assert not any(cmd[0] == "taskkill" for cmd in called_commands)
        assert result.data["killed_pids"] == []


# =============================================================================
# TestOdbcAdapterCompactRepairStub
# =============================================================================


class TestOdbcAdapterCompactRepairStub:
    def test_odbc_adapter_compact_repair_raises(self):
        from ms_access_mcp.backends.odbc import OdbcAdapter

        adapter = OdbcAdapter("dummy_path")
        with pytest.raises(NotImplementedError) as exc_info:
            adapter.compact_repair("/tmp/test.accdb", "compact")
        assert "ODBC" in str(exc_info.value) or "COM" in str(exc_info.value)


# =============================================================================
# TestPreflightBackup
# =============================================================================


class TestPreflightBackup:
    def test_preflight_backup_succeeds(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        source = tmp_path / "test.accdb"
        source.write_bytes(b"test content")

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc._preflight_backup(str(source))

        assert isinstance(result, Ok)
        bak_path = result.data["backup_path"]
        assert Path(bak_path).exists()

    def test_preflight_backup_missing_source(self, tmp_path):
        from ms_access_mcp.application.maintenance import MaintenanceUseCases

        adapter = FakeMaintenanceAdapter()
        uc = MaintenanceUseCases(adapter=adapter, readonly=False, db_path=None, allowed_dirs=[tmp_path])

        result = uc._preflight_backup(str(tmp_path / "nonexistent.accdb"))

        assert isinstance(result, Err)
        assert "not found" in result.message
