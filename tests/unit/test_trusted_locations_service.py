"""Tests for application/trusted_locations.py — Access Trusted Locations service (odd/tasks/trusted-locations.md)."""

from __future__ import annotations

import sys

import pytest

from ms_access_mcp.application.trusted_locations import detect_office_version
from ms_access_mcp.errors import Err, Ok
from tests.helpers.fake_registry import FakeRegistry

OFFICE = "Software\\Microsoft\\Office"


class TestOfficeVersion:
    """S2: first existing HKCU Office\\<ver>\\Access among 16.0, 15.0, 14.0."""

    def test_detects_16(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
        reg.add_key("HKCU", f"{OFFICE}\\15.0\\Access")
        assert detect_office_version(reg) == Ok(data="16.0")

    def test_falls_back_to_older_version(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\15.0\\Access")
        assert detect_office_version(reg) == Ok(data="15.0")

    def test_office_key_without_access_is_not_a_match(self):
        reg = FakeRegistry()
        reg.add_key("HKCU", f"{OFFICE}\\16.0\\Excel")
        result = detect_office_version(reg)
        assert isinstance(result, Err)

    def test_none_found_names_probed_key(self):
        result = detect_office_version(FakeRegistry())
        assert isinstance(result, Err)
        assert "HKCU\\Software\\Microsoft\\Office\\<ver>\\Access" in result.message
        assert "16.0, 15.0, 14.0" in result.message


@pytest.mark.skipif(sys.platform != "win32", reason="winreg is Windows-only")
class TestWinRegistry:
    """S1: the winreg port reads every hive but writes only HKCU."""

    def test_reads_existing_key(self):
        from ms_access_mcp.backends.office_registry import WinRegistry

        assert isinstance(WinRegistry().subkeys("HKCU", "Software\\Microsoft"), list)

    def test_missing_key_is_none(self):
        from ms_access_mcp.backends.office_registry import WinRegistry

        reg = WinRegistry()
        assert reg.subkeys("HKCU", "Software\\ms-access-mcp-no-such-key") is None
        assert reg.values("HKCU", "Software\\ms-access-mcp-no-such-key") is None

    @pytest.mark.parametrize("hive", ["HKLM", "HKCR"])
    def test_write_outside_hkcu_refused(self, hive):
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().write_values(hive, "Software\\ms-access-mcp-test", {"Path": "x"})

    @pytest.mark.parametrize("hive", ["HKLM", "HKCR"])
    def test_delete_outside_hkcu_refused(self, hive):
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().delete_key(hive, "Software\\ms-access-mcp-test")


TL = "Software\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"
POLICY_TL = "Software\\Policies\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"


def _registry() -> FakeRegistry:
    reg = FakeRegistry()
    reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
    reg.add_key("HKCU", TL)
    return reg


class TestListLocations:
    """S3: every hive's locations plus network and policy flags."""

    def test_lists_every_hive_with_fields(self, monkeypatch):
        from ms_access_mcp.application.trusted_locations import list_locations

        monkeypatch.setenv("APPDATA", "C:\\Users\\me\\AppData\\Roaming")
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {
            "Path": "%APPDATA%\\Microsoft\\Templates\\", "AllowSubfolders": 1,
            "Description": "Templates", "Date": "1/2/2026 3:04 PM",
        })
        reg.add_key("HKLM", f"{TL}\\Location1", {"Path": "C:\\Program Files\\Office\\ACCWIZ\\"})
        reg.add_key("HKCU", f"{POLICY_TL}\\Location9", {"Path": "D:\\Corp\\", "AllowSubfolders": 0})

        result = list_locations(reg)

        assert isinstance(result, Ok)
        assert result.data["office_version"] == "16.0"
        assert result.data["allow_network_locations"] is False
        assert result.data["user_locations_disabled"] is False
        assert result.data["locations"] == [
            {"hive": "HKCU", "key": "Location0", "path": "C:\\Users\\me\\AppData\\Roaming\\Microsoft\\Templates\\",
             "allow_subfolders": True, "description": "Templates", "date": "1/2/2026 3:04 PM"},
            {"hive": "HKLM", "key": "Location1", "path": "C:\\Program Files\\Office\\ACCWIZ\\",
             "allow_subfolders": False, "description": "", "date": ""},
            {"hive": "HKCU-policy", "key": "Location9", "path": "D:\\Corp\\",
             "allow_subfolders": False, "description": "", "date": ""},
        ]

    def test_flags_from_registry_and_policy(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": 1})

        data = list_locations(reg).data
        assert data["allow_network_locations"] is True
        assert data["user_locations_disabled"] is True
        assert data["locations"] == []

    def test_subkey_without_path_is_skipped(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location3", {"Description": "broken"})
        assert list_locations(reg).data["locations"] == []

    def test_no_office_is_error(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        assert isinstance(list_locations(FakeRegistry()), Err)


class TestCheckPath:
    """S4: exact folder, parent with subfolders, case/slash/8.3-insensitive, policy-aware."""

    def _check(self, reg, path, long_path=None):
        from ms_access_mcp.application.trusted_locations import check_path

        kwargs = {"long_path": long_path} if long_path else {}
        return check_path(reg, path, **kwargs)

    def test_exact_folder_is_trusted_ignoring_case_and_slash(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\Henselmans\\DB\\", "Description": "ms-access-mcp"})
        result = self._check(reg, "d:\\jms\\henselmans\\db")
        assert isinstance(result, Ok)
        assert result.data["is_trusted"] is True
        assert result.data["match"]["key"] == "Location0"

    def test_subfolder_needs_allow_subfolders(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\", "AllowSubfolders": 0})
        assert self._check(reg, "D:\\JMS\\henselmans\\db").data["is_trusted"] is False
        reg.add_key("HKCU", f"{TL}\\Location0", {"AllowSubfolders": 1})
        assert self._check(reg, "D:\\JMS\\henselmans\\db").data["is_trusted"] is True

    def test_sibling_prefix_is_not_a_subfolder(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db", "AllowSubfolders": 1})
        assert self._check(reg, "D:\\JMS\\db2").data["is_trusted"] is False

    def test_short_names_are_expanded(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\henselmans\\db\\"})

        def long_path(value):
            return value.replace("HENSEL~1", "henselmans")

        assert self._check(reg, "D:\\JMS\\HENSEL~1\\db", long_path).data["is_trusted"] is True

    def test_file_path_is_checked_by_its_folder(self, tmp_path):
        db = tmp_path / "Diet.accdb"
        db.write_bytes(b"")
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(tmp_path)})
        result = self._check(reg, str(db))
        assert result.data["is_trusted"] is True
        assert result.data["path"] == str(tmp_path)

    def test_policy_disables_user_locations(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})
        reg.add_key("HKCU", POLICY_TL, {"AllLocationsDisabled": 1})
        data = self._check(reg, "D:\\JMS\\db").data
        assert data["is_trusted"] is False
        assert data["user_locations_disabled"] is True

    def test_network_location_needs_allow_network(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "\\\\server\\share\\db"})
        assert self._check(reg, "\\\\server\\share\\db").data["is_trusted"] is False
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        assert self._check(reg, "\\\\server\\share\\db").data["is_trusted"] is True

    def test_untrusted_has_no_match(self):
        data = self._check(_registry(), "D:\\elsewhere").data
        assert data == {"path": "D:\\elsewhere", "is_trusted": False, "match": None, "user_locations_disabled": False}
