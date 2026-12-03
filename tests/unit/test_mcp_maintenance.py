"""Tests for mcp_tools/maintenance.py — MCP tool registry for maintenance."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from mcp.types import TextContent

from ms_access_mcp.application.database import Ok


class TestMaintenanceToolRegistry:
    """Test maintenance MCP tool registry names."""

    def test_tools_dict_has_expected_names(self):
        from ms_access_mcp.mcp_tools.maintenance import _TOOLS

        expected = {
            "maintenance_backup",
            "maintenance_dev_copy_status",
            "maintenance_dev_copy_create",
            "maintenance_dev_copy_deploy",
            "maintenance_discard_dev_copy",
            "maintenance_compact_repair",
            "maintenance_diagnose_environment",
            "maintenance_repair_with_access_cli",
            "maintenance_salvage_database",
            "maintenance_trusted_locations_list",
            "maintenance_trusted_locations_check",
            "convert_legacy_database",
        }
        actual = set(_TOOLS.keys())
        assert expected == actual, f"Expected {expected}, got {actual}"

    def test_recover_access_not_in_tools(self):
        from ms_access_mcp.mcp_tools.maintenance import _TOOLS

        assert "maintenance_recover_access" not in _TOOLS
        assert "recover_access" not in _TOOLS

    def test_no_mcp_tool_can_add_or_remove_trusted_locations(self):
        from ms_access_mcp.mcp_tools.maintenance import _TOOLS

        offenders = [
            name
            for name in _TOOLS
            if "trusted_location" in name and ("add" in name or "remove" in name)
        ]
        assert offenders == []
        assert {
            name for name in _TOOLS if "trusted_location" in name
        } == {
            "maintenance_trusted_locations_list",
            "maintenance_trusted_locations_check",
        }


class TestMaintenanceRegister:
    """Test register() adds correct tools."""

    def test_register_adds_every_tool(self):
        from ms_access_mcp.mcp_tools.maintenance import _TOOLS, register

        mock_mcp = MagicMock()
        register(mock_mcp)
        assert mock_mcp.add_tool.call_count == len(_TOOLS) == 12


class TestMaintenanceConnectedCompactRepair:
    def test_compact_repair_dispatches_through_connected_adapter(self, monkeypatch, tmp_path):
        from ms_access_mcp.backends import BackendSelector
        from ms_access_mcp.mcp_tools import maintenance

        class FakeAdapter:
            connected = False

            def connect(self, path):
                self.connected = True
                self.connected_path = path

            def disconnect(self):
                self.connected = False

            def compact_repair(self, path, mode):
                self.connected_at_dispatch = self.connected
                self.compacted = (path, mode)
                return {"success": True}

        adapter = FakeAdapter()
        monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
        monkeypatch.setattr(maintenance, "allowed_dirs_from_env", lambda: [tmp_path])
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = maintenance.maintenance_compact_repair(
            str(path), params={"mode": "compact"}, confirm=True
        )

        assert result.is_error is False
        assert adapter.connected_at_dispatch is True
        assert adapter.connected is False  # per-call session closes after dispatch
        assert adapter.connected_path == str(path)
        assert adapter.compacted == (str(path), "compact")


class TestMaintenanceToolFunctions:
    """Test individual tool functions return CallToolResult with correct shape."""

    def test_maintenance_backup_returns_result(self, tmp_path):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_backup

        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.backup.return_value = Ok(
                data={"backup_path": "/tmp/db.accdb.bak", "manifest_path": "/tmp/db.accdb.bak.manifest"},
                rowcount=1,
            )
            result = maintenance_backup(str(tmp_path / "db.accdb"))
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False

    def test_maintenance_dev_copy_status_returns_result(self):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_dev_copy_status

        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.dev_copy_status.return_value = Ok(
                data={"active": True, "dev_path": "/tmp/dev.accdb"},
                rowcount=1,
            )
            result = maintenance_dev_copy_status("")
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False

    def test_maintenance_dev_copy_create_returns_result(self, tmp_path):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_dev_copy_create

        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.create_dev_copy.return_value = Ok(
                data={"dev_path": "/tmp/dev.accdb", "manifest_path": "/tmp/dev.json", "production_path": "/tmp/prod.accdb"},
                rowcount=1,
            )
            result = maintenance_dev_copy_create("")
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False

    def test_maintenance_dev_copy_deploy_returns_result(self, tmp_path):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_dev_copy_deploy

        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.deploy_dev_copy.return_value = Ok(
                data={"target": str(tmp_path / "target.accdb"), "bak_path": "/tmp/bak.accdb", "deployed_at": "2025-01-01T00:00:00Z"},
                rowcount=1,
            )
            result = maintenance_dev_copy_deploy(
                "",
                params={"dev_path": str(tmp_path / "dev.accdb"), "target": str(tmp_path / "target.accdb")},
                confirm=True,
            )
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False

    def test_maintenance_compact_repair_returns_result(self, monkeypatch, tmp_path):
        from ms_access_mcp.backends import BackendSelector
        from ms_access_mcp.mcp_tools.maintenance import maintenance_compact_repair

        class FakeAdapter:
            connected = False

            def connect(self, path):
                self.connected = True

            def disconnect(self):
                self.connected = False

        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
        monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: FakeAdapter())
        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.compact_repair.return_value = Ok(
                data={"path": str(path), "mode": "compact", "output_path": None, "stats": {}},
                rowcount=1,
            )
            result = maintenance_compact_repair(
                str(path),
                params={"mode": "compact"},
                confirm=True,
            )
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False
        MockUC.assert_called_once()
        assert MockUC.call_args.kwargs["db_path"] == str(path)

    def test_maintenance_diagnose_environment_returns_result(self):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_diagnose_environment

        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.diagnose_environment.return_value = Ok(
                data=[{"name": "access", "passed": True, "message": "ok", "details": {}}],
                rowcount=1,
            )
            result = maintenance_diagnose_environment("")
        assert hasattr(result, "content")
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert result.is_error is False

    def test_maintenance_dev_copy_deploy_confirm_false_returns_error(self, tmp_path):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_dev_copy_deploy

        result = maintenance_dev_copy_deploy(
            "",
            params={"dev_path": str(tmp_path / "dev.accdb"), "target": str(tmp_path / "target.accdb")},
            confirm=False,
        )
        block = result.content[0]
        assert isinstance(block, TextContent)
        import json
        data = json.loads(block.text)
        assert data["success"] is False
        assert "confirmation" in data["error"].lower()


class TestMaintenanceErrorPath:
    """Test error responses from tool functions."""

    def test_backup_nonexistent_path_returns_error(self):
        from ms_access_mcp.mcp_tools.maintenance import maintenance_backup

        result = maintenance_backup("Z:/nonexistent/path.accdb")
        assert result.is_error is True
        block = result.content[0]
        assert isinstance(block, TextContent)
        import json
        data = json.loads(block.text)
        assert data["success"] is False
        assert "not found" in data["error"].lower()


OFFICE = "Software\\Microsoft\\Office"
TL = "Software\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"


def _trusted_registry():
    """Office 16.0 install trusting ``C:\\Work\\App`` for this user."""
    from tests.helpers.fake_registry import FakeRegistry

    reg = FakeRegistry()
    reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
    reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\", "Description": "mine"})
    return reg


class TestMaintenanceTrustedLocationsTools:
    """S8: read-only trusted-location tools, `to_mcp_result(_result_to_dict(...))`."""

    def test_list_returns_locations(self, monkeypatch):
        from ms_access_mcp.mcp_tools import maintenance

        monkeypatch.setattr(maintenance, "_trusted_location_registry", _trusted_registry)

        result = maintenance.maintenance_trusted_locations_list()

        payload = json.loads(result.content[0].text)
        assert result.is_error is False
        assert payload["success"] is True
        assert payload["data"]["office_version"] == "16.0"
        assert [loc["key"] for loc in payload["data"]["locations"]] == ["Location0"]

    def test_check_reports_trusted_folder(self, monkeypatch, tmp_path):
        from ms_access_mcp.mcp_tools import maintenance
        from tests.helpers.fake_registry import FakeRegistry

        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
        reg.add_key(
            "HKCU",
            f"{TL}\\Location0",
            {"Path": str(tmp_path) + "\\", "Description": "mine"},
        )
        monkeypatch.setattr(maintenance, "_trusted_location_registry", lambda: reg)
        database = tmp_path / "frontend.accdb"
        database.write_bytes(b"fake database")

        result = maintenance.maintenance_trusted_locations_check(str(database))

        payload = json.loads(result.content[0].text)
        assert result.is_error is False
        assert payload["data"]["is_trusted"] is True
        assert payload["data"]["match"]["key"] == "Location0"

    def test_check_reports_untrusted_folder(self, monkeypatch):
        from ms_access_mcp.mcp_tools import maintenance

        monkeypatch.setattr(maintenance, "_trusted_location_registry", _trusted_registry)

        result = maintenance.maintenance_trusted_locations_check("C:\\Elsewhere")

        payload = json.loads(result.content[0].text)
        assert payload["data"]["is_trusted"] is False

    def test_missing_office_reports_error(self, monkeypatch):
        from ms_access_mcp.mcp_tools import maintenance
        from tests.helpers.fake_registry import FakeRegistry

        monkeypatch.setattr(maintenance, "_trusted_location_registry", FakeRegistry)

        result = maintenance.maintenance_trusted_locations_list()

        payload = json.loads(result.content[0].text)
        assert result.is_error is True
        assert "Microsoft Access settings not found" in payload["error"]

    def test_off_windows_reports_error(self, monkeypatch):
        from ms_access_mcp.mcp_tools import maintenance

        monkeypatch.setattr(maintenance.sys, "platform", "linux")
        monkeypatch.setattr(maintenance, "_trusted_location_registry", _trusted_registry)

        result = maintenance.maintenance_trusted_locations_list()

        payload = json.loads(result.content[0].text)
        assert result.is_error is True
        assert "Windows" in payload["error"]


class TestDiagnoseEnvironmentReportsTrustedLocation:
    """S7: diagnose with a database path also reports that folder's trust."""

    def test_diagnose_passes_path_to_use_case(self, tmp_path):
        from ms_access_mcp.application.database import Ok
        from ms_access_mcp.mcp_tools.maintenance import maintenance_diagnose_environment

        database = tmp_path / "db.accdb"
        database.write_bytes(b"fake database")
        with patch(
            "ms_access_mcp.mcp_tools.maintenance.MaintenanceUseCases"
        ) as MockUC:
            instance = MockUC.return_value
            instance.diagnose_environment.return_value = Ok(
                data=[{"name": "trusted_location", "passed": True, "message": "trusted", "details": {}}],
                rowcount=0,
            )
            result = maintenance_diagnose_environment(str(database))
        assert result.is_error is False
        assert instance.diagnose_environment.call_args.args == (str(database),)
