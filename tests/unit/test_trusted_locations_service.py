"""Tests for application/trusted_locations.py — Access Trusted Locations service (odd/tasks/trusted-locations.md)."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

from ms_access_mcp.application.trusted_locations import detect_office_version
from ms_access_mcp.backends.office_registry import ExpandableStr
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
    def test_create_outside_hkcu_refused(self, hive):
        """S3: the create-only claim is HKCU-only, like every other write."""
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().create_key(hive, "Software\\ms-access-mcp-test")

    def test_create_key_failure_raises_os_error(self, monkeypatch):
        """S1/R3: a non-zero RegCreateKeyExW return is an OSError, not a lost claim."""
        import ctypes

        from ms_access_mcp.backends import office_registry
        from ms_access_mcp.backends.office_registry import WinRegistry

        class FakeAdvapi32:
            """advapi32 stand-in whose RegCreateKeyExW reports ERROR_ACCESS_DENIED."""

            def __init__(self) -> None:
                self.closed: list[object] = []

                def reg_create_key_ex_w(*_args):
                    return 5  # ERROR_ACCESS_DENIED

                def reg_close_key(handle):
                    self.closed.append(handle)
                    return 0

                self.RegCreateKeyExW = reg_create_key_ex_w
                self.RegCloseKey = reg_close_key

        fake = FakeAdvapi32()
        office_registry._advapi32.cache_clear()
        monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: fake)
        try:
            with pytest.raises(OSError, match="Access is denied") as raised:
                WinRegistry().create_key("HKCU", "Software\\ms-access-mcp-test\\probe")
        finally:
            office_registry._advapi32.cache_clear()

        assert getattr(raised.value, "winerror", None) == 5

    @pytest.mark.parametrize("hive", ["HKLM", "HKCR"])
    def test_delete_outside_hkcu_refused(self, hive):
        from ms_access_mcp.backends.office_registry import WinRegistry

        with pytest.raises(ValueError, match="only HKCU"):
            WinRegistry().delete_key(hive, "Software\\ms-access-mcp-test")

    def test_scratch_key_round_trip_and_expandable_kind(self):
        """S8: write/read str and int, report REG_EXPAND_SZ as ExpandableStr, then delete."""
        import uuid
        import winreg

        from ms_access_mcp.backends.office_registry import ExpandableStr, WinRegistry

        reg = WinRegistry()
        parent = "Software\\ms-access-mcp-test"
        key = f"{parent}\\{uuid.uuid4().hex}"
        try:
            reg.write_values("HKCU", key, {"Path": "C:\\Temp\\db", "Count": 7})

            values = reg.values("HKCU", key)
            assert values is not None
            assert values == {"Path": "C:\\Temp\\db", "Count": 7}
            assert isinstance(values["Path"], str)
            assert not isinstance(values["Path"], ExpandableStr)
            assert isinstance(values["Count"], int)
            assert reg.subkeys("HKCU", key) == []

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE) as handle:
                winreg.SetValueEx(handle, "Expandable", 0, winreg.REG_EXPAND_SZ, "%APPDATA%\\db")

            values = reg.values("HKCU", key)
            assert values is not None
            assert isinstance(values["Expandable"], ExpandableStr)
            assert values["Expandable"] == "%APPDATA%\\db"

            reg.delete_key("HKCU", key)
            assert reg.values("HKCU", key) is None
            assert reg.subkeys("HKCU", key) is None
        finally:
            try:
                reg.delete_key("HKCU", key)
            except FileNotFoundError:
                pass
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, parent)
            except OSError:
                pass  # already gone, or another test still holds a key below it


TL = "Software\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"
POLICY_TL = "Software\\Policies\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"


def _registry() -> FakeRegistry:
    return _seed_office(FakeRegistry())


def _seed_office(reg: FakeRegistry) -> FakeRegistry:
    """Seed an Office 16.0 install with an empty HKCU Trusted Locations key."""
    reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
    reg.add_key("HKCU", TL)
    return reg


def _check(reg, path, **kwargs):
    from ms_access_mcp.application.trusted_locations import check_path

    return check_path(reg, path, **kwargs)


class TestListLocations:
    """S3: every hive's locations plus network and policy flags."""

    def test_lists_every_hive_with_fields(self, monkeypatch):
        from ms_access_mcp.application.trusted_locations import list_locations

        monkeypatch.setenv("APPDATA", "C:\\Users\\me\\AppData\\Roaming")
        reg = _registry()
        # S2: only a REG_EXPAND_SZ value (ExpandableStr) has its %VAR% expanded.
        reg.add_key("HKCU", f"{TL}\\Location0", {
            "Path": ExpandableStr("%APPDATA%\\Microsoft\\Templates\\"), "AllowSubfolders": 1,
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
        kwargs = {"long_path": long_path} if long_path else {}
        return _check(reg, path, **kwargs)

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


TIME = datetime(2026, 1, 2, 15, 4)  # fixed clock injected into the service


def _box(**overrides: str) -> dict[str, str]:
    """Deterministic TEMP/TMP/USERPROFILE so refusals never depend on the host machine."""
    env = {"TEMP": "C:\\Windows\\Temp", "TMP": "C:\\Windows\\Temp", "USERPROFILE": "C:\\Users\\tester"}
    env.update(overrides)
    return env


def _add(reg, path, *, allowed, allow_subfolders=False, env=None, now=None):
    from ms_access_mcp.application.trusted_locations import add_location

    return add_location(
        reg,
        path,
        allowed_dirs=list(allowed),
        allow_subfolders=allow_subfolders,
        env=_box() if env is None else env,
        long_path=str,
        now=(lambda: TIME) if now is None else now,
    )


def _rm(reg, path, *, force=False, env=None):
    from ms_access_mcp.application.trusted_locations import remove_location

    return remove_location(reg, path, force=force, env=env, long_path=str)


def _folder(tmp_path, name="proj"):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


class TestAddLocationWrites:
    """S5: write HKCU LocationN with Path/AllowSubfolders/Description/Date."""

    def test_writes_first_free_key_with_values(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        result = _add(reg, folder, allowed=[tmp_path])

        values = {
            "Path": folder + "\\",
            "AllowSubfolders": 0,
            "Description": "ms-access-mcp",
            "Date": "1/2/2026 3:04 PM",
        }
        assert isinstance(result, Ok)
        assert result.data["key"] == "Location0"
        assert result.data["values"] == values
        assert result.data["created"] is True
        assert reg.writes == [("HKCU", f"{TL}\\Location0", values)]
        assert reg.deletes == []
        assert reg.values("HKCU", f"{TL}\\Location0") == values

    def test_allow_subfolders_flag_is_written(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        result = _add(reg, folder, allowed=[tmp_path], allow_subfolders=True)

        assert isinstance(result, Ok)
        assert reg.writes[0][2]["AllowSubfolders"] == 1

    def test_next_free_number_fills_gaps_and_ignores_other_subkeys(self, tmp_path):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\Other0"})
        reg.add_key("HKCU", f"{TL}\\Location2", {"Path": "D:\\Other2"})
        reg.add_key("HKCU", f"{TL}\\NotALocation")
        reg.add_key("HKCU", f"{TL}\\LocationX")
        folder = _folder(tmp_path)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["key"] == "Location1"
        assert reg.writes == [("HKCU", f"{TL}\\Location1", result.data["values"])]

    def test_existing_entry_for_same_folder_is_a_no_op(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        existing = {"Path": folder + "\\", "AllowSubfolders": 0, "Description": "mine", "Date": "1/1/2026"}
        reg.add_key("HKCU", f"{TL}\\Location0", existing)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["key"] == "Location0"
        assert result.data["created"] is False
        assert reg.writes == []
        assert reg.deletes == []

    def test_percent_pair_folder_name_is_added(self, tmp_path):
        """S2 correction: a '%' pair that is not a variable name is not an undecided token."""
        folder = tmp_path / "50% off"
        folder.mkdir()
        nested = folder / "100% done"
        nested.mkdir()
        reg = _registry()

        result = _add(reg, str(nested), allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["created"] is True
        assert result.data["path"].casefold() == (str(nested) + "\\").casefold()
        assert len(reg.writes) == 1

    def test_existing_entry_with_string_zero_allow_subfolders_is_a_no_op(self, tmp_path):
        """S3 correction: the existing-entry check reads AllowSubfolders with the flag rule."""
        reg = _registry()
        folder = _folder(tmp_path)
        reg.add_key("HKCU", f"{TL}\\Location0", {
            "Path": folder + "\\", "AllowSubfolders": "0", "Description": "mine",
        })

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["key"] == "Location0"
        assert result.data["created"] is False
        assert result.data["already_exists"] is True
        assert reg.writes == []
        assert reg.deletes == []

    def test_existing_folder_with_other_allow_subfolders_is_an_error(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": folder + "\\", "AllowSubfolders": 1})

        result = _add(reg, folder, allowed=[tmp_path], allow_subfolders=False)

        assert isinstance(result, Err)
        assert "Location0" in result.message
        assert "remove it first" in result.message
        assert reg.writes == []
        assert reg.deletes == []


class TestAddLocationRefusals:
    """S5 refusals: Err with no registry write and no delete."""

    def test_relative_path_refused(self, tmp_path):
        reg = _registry()
        result = _add(reg, "proj\\db", allowed=[tmp_path])
        assert isinstance(result, Err)
        assert "not an absolute" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    @pytest.mark.parametrize("unc", ["\\\\server\\share\\db", "//server/share/db"])
    def test_unc_path_refused(self, unc, tmp_path):
        reg = _registry()
        result = _add(reg, unc, allowed=[tmp_path])
        assert isinstance(result, Err)
        assert "network" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_missing_folder_refused(self, tmp_path):
        reg = _registry()
        result = _add(reg, "C:\\ms-access-mcp\\no-such-folder-xyz", allowed=[Path("C:\\")])
        assert isinstance(result, Err)
        assert "does not exist" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_file_refused(self, tmp_path):
        reg = _registry()
        db = tmp_path / "Diet.accdb"
        db.write_bytes(b"")
        result = _add(reg, str(db), allowed=[tmp_path])
        assert isinstance(result, Err)
        assert "not a directory" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_unset_allowed_dirs_refused(self, tmp_path):
        reg = _registry()
        result = _add(reg, _folder(tmp_path), allowed=[])
        assert isinstance(result, Err)
        assert "ACCESS_MCP_ALLOWED_DIRS" in result.message
        assert "unset" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_folder_outside_allowed_dirs_refused(self, tmp_path):
        reg = _registry()
        (tmp_path / "allowed").mkdir()
        outside = _folder(tmp_path, "outside")
        result = _add(reg, outside, allowed=[tmp_path / "allowed"])
        assert isinstance(result, Err)
        assert "ACCESS_MCP_ALLOWED_DIRS" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_drive_root_refused(self, tmp_path):
        reg = _registry()
        result = _add(reg, "C:\\", allowed=[tmp_path])
        assert isinstance(result, Err)
        assert "drive root" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_temp_folder_refused(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        result = _add(reg, folder, allowed=[tmp_path], env=_box(TEMP=str(tmp_path)))
        assert isinstance(result, Err)
        assert "%TEMP%" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_tmp_folder_refused(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path)
        result = _add(reg, folder, allowed=[tmp_path], env=_box(TMP=str(tmp_path)))
        assert isinstance(result, Err)
        assert "%TMP%" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_downloads_folder_refused(self, tmp_path):
        reg = _registry()
        folder = _folder(tmp_path / "Downloads", "db")
        result = _add(reg, folder, allowed=[tmp_path], env=_box(USERPROFILE=str(tmp_path)))
        assert isinstance(result, Err)
        assert "Downloads" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_user_profile_root_refused(self, tmp_path):
        reg = _registry()
        result = _add(reg, str(tmp_path), allowed=[tmp_path], env=_box(USERPROFILE=str(tmp_path)))
        assert isinstance(result, Err)
        assert "user profile" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_policy_that_disables_user_locations_refused(self, tmp_path):
        reg = _registry()
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": 1})
        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])
        assert isinstance(result, Err)
        assert "policy" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_unexpanded_variable_refused(self, tmp_path):
        """S2/F5: a %NAME% token that no environment provides is refused, not written literally."""
        reg = _registry()

        result = _add(reg, f"{tmp_path}\\%MCP_TEST_UNSET%\\db", allowed=[tmp_path])

        assert isinstance(result, Err)
        assert "%MCP_TEST_UNSET%" in result.message
        assert "environment variable" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_literal_percent_folder_refused(self, tmp_path):
        """S2/F5: an existing folder named like a token is still refused (Office shows it unavailable)."""
        literal = tmp_path / "%NOPE%"
        literal.mkdir()
        reg = _registry()

        result = _add(reg, str(literal), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert "%NOPE%" in result.message
        assert "environment variable" in result.message
        assert reg.writes == []
        assert reg.deletes == []


class TestRemoveLocation:
    """S6: delete only the HKCU entry for that folder, and only when tagged."""

    def test_removes_tagged_entry_ignoring_case_and_trailing_slash(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db\\", "Description": "ms-access-mcp"})

        result = _rm(reg, "d:\\jms\\DB\\")

        assert isinstance(result, Ok)
        assert result.data["deleted"] is True
        assert result.data["key"] == "Location0"
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]
        assert reg.values("HKCU", f"{TL}\\Location0") is None

    def test_untagged_entry_needs_force(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db", "Description": "Corp policy"})

        result = _rm(reg, "D:\\JMS\\db")

        assert isinstance(result, Err)
        assert "Corp policy" in result.message
        assert "--force" in result.message
        assert reg.deletes == []
        assert reg.values("HKCU", f"{TL}\\Location0") is not None

    def test_force_removes_untagged_entry(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db", "Description": "Corp policy"})

        result = _rm(reg, "D:\\JMS\\db", force=True)

        assert isinstance(result, Ok)
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]

    def test_missing_entry_is_a_no_op(self):
        reg = _registry()

        result = _rm(reg, "D:\\JMS\\db")

        assert isinstance(result, Ok)
        assert result.data["deleted"] is False
        assert "not a user trusted location" in result.data["message"]
        assert reg.deletes == []

    def test_hklm_and_policy_entries_are_never_removed(self):
        reg = _registry()
        reg.add_key("HKLM", f"{TL}\\Location0", {"Path": "D:\\JMS\\db", "Description": "ms-access-mcp"})
        reg.add_key("HKCU", f"{POLICY_TL}\\Location1", {"Path": "D:\\JMS\\db", "Description": "ms-access-mcp"})

        result = _rm(reg, "D:\\JMS\\db")

        assert isinstance(result, Ok)
        assert result.data["deleted"] is False
        assert "not a user trusted location" in result.data["message"]
        assert reg.deletes == []
        assert reg.values("HKLM", f"{TL}\\Location0") is not None
        assert reg.values("HKCU", f"{POLICY_TL}\\Location1") is not None

    def test_parent_folder_entry_is_not_removed_for_a_child(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\", "AllowSubfolders": 1,
                                                      "Description": "ms-access-mcp"})

        result = _rm(reg, "D:\\JMS\\db")

        assert isinstance(result, Ok)
        assert result.data["deleted"] is False
        assert reg.deletes == []
        assert reg.values("HKCU", f"{TL}\\Location0") is not None


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows-only")
class TestAddLocationFollowsJunctions:
    """S5: refusals and the written Path apply to the folder a junction points to."""

    def _junction(self, link, target):
        import subprocess

        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)

    def test_junction_into_temp_is_refused(self, tmp_path):
        real = tmp_path / "scratch"
        real.mkdir()
        link = tmp_path / "proj"
        self._junction(link, real)
        reg = _registry()

        result = _add(reg, str(link), allowed=[tmp_path], env=_box(TEMP=str(real), TMP=str(real)))

        assert isinstance(result, Err)
        assert "%TEMP%" in result.message
        assert reg.writes == []

    def test_junction_inside_temp_value_is_followed(self, tmp_path):
        real = tmp_path / "realtemp"
        real.mkdir()
        temp_link = tmp_path / "templink"
        self._junction(temp_link, real)
        reg = _registry()

        result = _add(reg, str(real), allowed=[tmp_path], env=_box(TEMP=str(temp_link), TMP=str(temp_link)))

        assert isinstance(result, Err)
        assert "%TEMP%" in result.message
        assert reg.writes == []

    def test_written_path_is_the_junction_target(self, tmp_path):
        real = tmp_path / "db"
        real.mkdir()
        link = tmp_path / "alias"
        self._junction(link, real)
        reg = _registry()

        result = _add(reg, str(link), allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["path"].casefold() == (str(real.resolve()) + "\\").casefold()

    def test_folder_added_through_the_alias_is_removed_through_the_alias(self, tmp_path):
        """S5: remove resolves the alias to the same folder add wrote."""
        real = tmp_path / "db"
        real.mkdir()
        link = tmp_path / "alias"
        self._junction(link, real)
        reg = _registry()
        assert isinstance(_add(reg, str(link), allowed=[tmp_path]), Ok)

        result = _rm(reg, str(link))

        assert isinstance(result, Ok)
        assert result.data["deleted"] is True
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]


class TestVerifierRegressions:
    """S5/S6 cases raised by the independent verification."""

    def test_add_refused_when_target_equals_temp_inside_allowed_dirs(self, tmp_path):
        folder = _folder(tmp_path)
        reg = _registry()
        result = _add(reg, folder, allowed=[tmp_path], env=_box(TEMP=folder, TMP=folder))
        assert isinstance(result, Err)
        assert "%TEMP%" in result.message
        assert reg.writes == []
        assert reg.deletes == []

    def test_remove_duplicate_entries_deleted_one_per_call(self):
        reg = _registry()
        for name in ("Location0", "Location1"):
            reg.add_key("HKCU", f"{TL}\\{name}", {"Path": "D:\\JMS\\db\\", "Description": "ms-access-mcp"})
        first = _rm(reg, "D:\\JMS\\db")
        second = _rm(reg, "D:\\JMS\\db")
        assert first.data["deleted"] is True
        assert second.data["deleted"] is True
        assert [key for _hive, key in reg.deletes] == [f"{TL}\\Location0", f"{TL}\\Location1"]


class TestPreserveListAfterPolicyRefactor:
    """PRESERVE: listing still reads policy sources after the shared policy-key helper."""

    def test_policy_location_is_still_listed(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", f"{POLICY_TL}\\Location7", {"Path": "D:\\Corp\\"})

        data = list_locations(reg).data

        assert data["locations"] == [
            {"hive": "HKCU-policy", "key": "Location7", "path": "D:\\Corp\\", "allow_subfolders": False,
             "description": "", "date": ""},
        ]
        assert data["user_locations_disabled"] is False


def _drive_type_of(kind: int):
    """Injectable drive-type probe so tests never depend on the host's real drives."""

    def probe(_path: str) -> int:
        return kind

    return probe


class TestNetworkGate:
    """S1: a UNC location (either slash style) or a remote drive is a network location."""

    @pytest.mark.parametrize("stored", ["\\\\server\\share\\db", "//server/share/db"])
    def test_unc_location_needs_allow_network(self, stored):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": stored})

        assert _check(reg, "\\\\server\\share\\db").data["is_trusted"] is False

        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        assert _check(reg, "\\\\server\\share\\db").data["is_trusted"] is True

    def test_remote_drive_needs_allow_network(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "R:\\Shared\\db"})
        remote = _drive_type_of(4)  # DRIVE_REMOTE

        assert _check(reg, "R:\\Shared\\db", drive_type=remote).data["is_trusted"] is False

        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        assert _check(reg, "R:\\Shared\\db", drive_type=remote).data["is_trusted"] is True

    def test_local_drive_is_trusted(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "R:\\Shared\\db"})

        assert _check(reg, "R:\\Shared\\db", drive_type=_drive_type_of(3)).data["is_trusted"] is True

    def test_unreadable_drive_type_counts_as_local(self):
        def probe(_path):
            raise OSError("drive type unavailable")

        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "R:\\Shared\\db"})

        assert _check(reg, "R:\\Shared\\db", drive_type=probe).data["is_trusted"] is True

    @pytest.mark.parametrize("prefix", [" ", "  ", "\t", "\u00a0", "\u3000"])
    def test_whitespace_prefixed_unc_is_still_gated(self, prefix):
        """S1/F1: surrounding whitespace must not hide a UNC location from the network gate."""
        stored = prefix + "\\\\server\\share"
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": stored})

        assert _check(reg, stored).data["is_trusted"] is False

        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        assert _check(reg, stored).data["is_trusted"] is True

    @pytest.mark.parametrize("prefix", ["\u200b", "\u180e"])
    def test_invisible_prefixed_unc_is_still_gated(self, prefix):
        """S1 correction: an invisible format character must not hide a UNC location either."""
        stored = prefix + "\\\\server\\share"
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": stored})

        assert _check(reg, stored).data["is_trusted"] is False

        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        assert _check(reg, stored).data["is_trusted"] is True


class TestExpandablePathKind:
    """S2: only a REG_EXPAND_SZ Path is expanded; a REG_SZ Path is used literally."""

    APPDATA = "C:\\Users\\me\\AppData\\Roaming"
    FOLDER = "C:\\Users\\me\\AppData\\Roaming\\Microsoft\\Templates"

    def test_reg_sz_path_is_listed_literally(self, monkeypatch):
        from ms_access_mcp.application.trusted_locations import list_locations

        monkeypatch.setenv("APPDATA", self.APPDATA)
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "%APPDATA%\\Microsoft\\Templates\\"})

        assert list_locations(reg).data["locations"][0]["path"] == "%APPDATA%\\Microsoft\\Templates\\"

    def test_expandable_path_is_listed_expanded(self, monkeypatch):
        from ms_access_mcp.application.trusted_locations import list_locations

        monkeypatch.setenv("APPDATA", self.APPDATA)
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": ExpandableStr("%APPDATA%\\Microsoft\\Templates\\")})

        assert list_locations(reg).data["locations"][0]["path"] == self.FOLDER + "\\"

    def test_reg_sz_path_does_not_match_the_expanded_folder(self, monkeypatch):
        monkeypatch.setenv("APPDATA", self.APPDATA)
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "%APPDATA%\\Microsoft\\Templates"})

        assert _check(reg, self.FOLDER).data["is_trusted"] is False

    def test_expandable_path_matches_the_expanded_folder(self, monkeypatch):
        monkeypatch.setenv("APPDATA", self.APPDATA)
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": ExpandableStr("%APPDATA%\\Microsoft\\Templates")})

        data = _check(reg, self.FOLDER).data
        assert data["is_trusted"] is True
        assert data["match"]["key"] == "Location0"


class TestFlagValues:
    """S3: a flag is on only for a non-zero integer or a string that parses as one."""

    @pytest.mark.parametrize("stored", [0, "0", " 0 ", "false", "", "off", "1_0", "\u0661", "1.5", "0x1"])
    def test_off_values(self, stored):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": stored})
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "\\\\server\\share\\db"})

        assert list_locations(reg).data["allow_network_locations"] is False
        assert _check(reg, "\\\\server\\share\\db").data["is_trusted"] is False

    @pytest.mark.parametrize("stored", [1, 2, "1", " 1 ", "+1", "-1"])
    def test_on_values(self, stored):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": stored})
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "\\\\server\\share\\db"})

        assert list_locations(reg).data["allow_network_locations"] is True
        assert _check(reg, "\\\\server\\share\\db").data["is_trusted"] is True

    def test_string_zero_policy_flag_keeps_user_locations(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": "0"})

        data = _check(reg, "D:\\JMS\\db").data
        assert data["user_locations_disabled"] is False
        assert data["is_trusted"] is True

    @pytest.mark.parametrize(
        "stored", ["yes", "on", "true", "", "1_0", "\u0661", "1.5", "0x1", "-1"]
    )
    def test_out_of_domain_restrictive_flag_reads_on(self, stored):
        """S2: an unreadable AllLocationsDisabled value fails closed, so trust is off.

        ``-1`` is a signed integer rather than an unreadable value, but it is not zero,
        so it reads on as well: either way the restrictive flag never reads off.
        """
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": stored})

        data = list_locations(reg).data
        assert data["user_locations_disabled"] is True
        assert data["locations"] == []

        checked = _check(reg, "D:\\JMS\\db").data
        assert checked["user_locations_disabled"] is True
        assert checked["is_trusted"] is False

    @pytest.mark.parametrize(
        "stored", ["yes", "on", "true", "", "1_0", "\u0661", "1.5", "0x1", "-1"]
    )
    def test_out_of_domain_restrictive_flag_refuses_add(self, stored, tmp_path):
        """S2: the same fail-closed rule refuses ``add`` with the policy message."""
        reg = _registry()
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": stored})

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert "policy disables user locations" in result.message
        assert "AllLocationsDisabled" in result.message
        assert reg.writes == []

    def test_out_of_domain_restrictive_flag_in_hkcu_policy_reads_on(self):
        """S2: the HKCU policy hive applies the same fail-closed rule as HKLM."""
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})
        reg.add_key("HKCU", POLICY_TL, {"AllLocationsDisabled": "yes"})

        assert list_locations(reg).data["user_locations_disabled"] is True

    @pytest.mark.parametrize(
        "stored, disabled", [(0, False), ("0", False), (1, True), ("1", True)]
    )
    def test_numeric_restrictive_flag_keeps_its_meaning(self, stored, disabled):
        """PRESERVE: a DWORD or decimal string still means exactly what it says (S2)."""
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})
        reg.add_key("HKLM", POLICY_TL, {"AllLocationsDisabled": stored})

        assert _check(reg, "D:\\JMS\\db").data["user_locations_disabled"] is disabled

    @pytest.mark.parametrize(
        "stored", ["yes", "on", "true", "", "1_0", "\u0661", "1.5", "0x1"]
    )
    def test_out_of_domain_permissive_flag_still_reads_off(self, stored):
        """PRESERVE: AllowNetworkLocations stays fail-closed for out-of-domain values (S2)."""
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": stored})
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "\\\\server\\share\\db"})

        data = list_locations(reg).data
        assert data["allow_network_locations"] is False
        assert data["user_locations_disabled"] is False
        assert _check(reg, "\\\\server\\share\\db").data["is_trusted"] is False


class TestFileSuffixDetection:
    """S4: an Access file suffix means "check the parent folder", even when the file is missing."""

    @pytest.mark.parametrize(
        "name", ["New.accdb", "New.ACCDB", "old.mdb", "x.accde", "y.mde", "z.accdr", "w.laccdb", "v.ldb"]
    )
    def test_missing_access_file_uses_its_folder(self, tmp_path, name):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(tmp_path)})

        result = _check(reg, str(tmp_path / name))

        assert result.data["is_trusted"] is True
        assert result.data["path"] == str(tmp_path)

    @pytest.mark.parametrize("name", ["notes.txt", "readme"])
    def test_missing_other_file_is_treated_as_a_folder(self, tmp_path, name):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(tmp_path)})

        result = _check(reg, str(tmp_path / name))

        assert result.data["is_trusted"] is False
        assert result.data["path"] == str(tmp_path / name)


class TestFakeRegistryDeleteKey:
    """S9: FakeRegistry.delete_key mirrors winreg.DeleteKey failures."""

    def test_missing_key_raises_file_not_found(self):
        reg = FakeRegistry()

        with pytest.raises(FileNotFoundError):
            reg.delete_key("HKCU", f"{TL}\\Location0")

        assert reg.deletes == []

    def test_key_with_subkeys_raises_os_error(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0")
        reg.add_key("HKCU", f"{TL}\\Location0\\Nested")

        with pytest.raises(OSError):
            reg.delete_key("HKCU", f"{TL}\\Location0")

        assert reg.subkeys("HKCU", f"{TL}\\Location0") == ["Nested"]
        assert reg.deletes == []

    def test_existing_leaf_key_is_deleted(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})

        reg.delete_key("HKCU", f"{TL}\\Location0")

        assert reg.values("HKCU", f"{TL}\\Location0") is None
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]

    def test_delete_outside_hkcu_refused(self):
        with pytest.raises(ValueError, match="outside HKCU"):
            FakeRegistry().delete_key("HKLM", f"{TL}\\Location0")


class TestPolicyAndHivePrecedence:
    """S10: a policy flag overrides the user flag, and HKLM/policy matches report their hive."""

    def test_policy_zero_overrides_user_one(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _registry()
        reg.add_key("HKCU", TL, {"AllowNetworkLocations": 1})
        reg.add_key("HKCU", POLICY_TL, {"AllowNetworkLocations": 0})
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "\\\\server\\share\\db"})

        data = _check(reg, "\\\\server\\share\\db").data

        assert data["is_trusted"] is False
        assert list_locations(reg).data["allow_network_locations"] is False

    def test_hklm_location_matches_and_reports_hive(self):
        reg = _registry()
        reg.add_key("HKLM", f"{TL}\\Location1", {"Path": "C:\\Program Files\\Corp\\db"})

        data = _check(reg, "C:\\Program Files\\Corp\\db").data

        assert data["is_trusted"] is True
        assert data["match"]["hive"] == "HKLM"
        assert data["match"]["key"] == "Location1"

    def test_policy_location_matches_and_reports_hive(self):
        reg = _registry()
        reg.add_key("HKLM", f"{POLICY_TL}\\Location2", {"Path": "D:\\Corp\\db"})

        data = _check(reg, "D:\\Corp\\db").data

        assert data["is_trusted"] is True
        assert data["match"]["hive"] == "HKLM-policy"
        assert data["match"]["key"] == "Location2"


class TestRemoveResolvesInput:
    """S5: remove expands %VAR% and follows links, exactly as add resolves its input."""

    def test_environment_variable_input_finds_the_expanded_entry(self, tmp_path):
        real = tmp_path / "db"
        real.mkdir()
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(real) + "\\", "Description": "ms-access-mcp"})

        result = _rm(reg, "%MCP_TEST_ROOT%\\db", env={"MCP_TEST_ROOT": str(tmp_path)})

        assert isinstance(result, Ok)
        assert result.data["deleted"] is True
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]

    def test_unexpanded_variable_input_does_not_match(self, tmp_path):
        """Boundary: an unresolvable %VAR% is left as-is, so nothing is deleted."""
        real = tmp_path / "db"
        real.mkdir()
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(real) + "\\", "Description": "ms-access-mcp"})

        result = _rm(reg, "%MCP_TEST_MISSING%\\db", env={})

        assert isinstance(result, Ok)
        assert result.data["deleted"] is False
        assert reg.deletes == []

    def test_force_rule_still_applies_to_an_expanded_input(self, tmp_path):
        real = tmp_path / "db"
        real.mkdir()
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": str(real) + "\\", "Description": "Corp"})

        refused = _rm(reg, "%MCP_TEST_ROOT%\\db", env={"MCP_TEST_ROOT": str(tmp_path)})
        forced = _rm(reg, "%MCP_TEST_ROOT%\\db", env={"MCP_TEST_ROOT": str(tmp_path)}, force=True)

        assert isinstance(refused, Err)
        assert "--force" in refused.message
        assert isinstance(forced, Ok)
        assert reg.deletes == [("HKCU", f"{TL}\\Location0")]


class RacingFakeRegistry(FakeRegistry):
    """FakeRegistry where another writer can take a key right after our write (S6)."""

    def __init__(self, collisions: int) -> None:
        super().__init__()
        self.remaining = collisions
        self.taken: list[str] = []

    def write_values(self, hive, key, values):
        super().write_values(hive, key, values)
        if self.remaining > 0:
            self.remaining -= 1
            self.taken.append(key)
            super().write_values(hive, key, {"Path": "D:\\SomeoneElse\\", "Description": "other"})


class TestAddVerifiesWrite:
    """S6: an add is re-read, and a key taken by another writer is retried on the next one."""

    def test_collision_then_success_on_the_next_key(self, tmp_path):
        reg = _seed_office(RacingFakeRegistry(1))
        folder = _folder(tmp_path)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["created"] is True
        assert result.data["key"] == "Location1"
        assert reg.taken == [f"{TL}\\Location0"]
        assert reg.values("HKCU", f"{TL}\\Location1")["Path"] == folder + "\\"

    def test_three_collisions_fail_and_name_the_keys_tried(self, tmp_path):
        reg = _seed_office(RacingFakeRegistry(3))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        for name in ("Location0", "Location1", "Location2"):
            assert name in result.message
        assert "Location3" not in result.message
        assert reg.taken == [f"{TL}\\Location{index}" for index in range(3)]

    def test_clean_write_succeeds_on_the_first_key(self, tmp_path):
        """PRESERVE: a plain, uncontended write still reports the first key and one write."""
        reg = _registry()
        folder = _folder(tmp_path)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["key"] == "Location0"
        assert len(reg.writes) == 1

    def test_lost_key_that_still_holds_the_path_is_named(self, tmp_path):
        """S6/F3: a lost key that keeps our Path is reported, and never deleted."""
        reg = _seed_office(DescriptionRacingFakeRegistry(1))
        folder = _folder(tmp_path)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["key"] == "Location1"
        assert result.data["already_trusted"] == ["Location0"]
        assert reg.deletes == []
        assert reg.values("HKCU", f"{TL}\\Location0")["Path"] == folder + "\\"

    def test_all_attempts_lost_but_path_held_names_them_in_the_error(self, tmp_path):
        """S6/F3: the Err names the keys that already trust the requested Path."""
        reg = _seed_office(DescriptionRacingFakeRegistry(3))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        for name in ("Location0", "Location1", "Location2"):
            assert name in result.message
        assert "still hold that Path" in result.message
        assert reg.deletes == []


class DescriptionRacingFakeRegistry(FakeRegistry):
    """Another writer keeps our Path but replaces the Description (S6/F3)."""

    def __init__(self, collisions: int) -> None:
        super().__init__()
        self.remaining = collisions

    def write_values(self, hive, key, values):
        super().write_values(hive, key, values)
        if self.remaining > 0:
            self.remaining -= 1
            super().write_values(hive, key, {"Description": "other"})


class ClaimRacingFakeRegistry(FakeRegistry):
    """Another writer creates the scanned-free key before our claim can win it (S3).

    ``create_key`` reports the key as pre-existing — the answer
    ``RegCreateKeyExW`` gives with ``REG_OPENED_EXISTING_KEY`` — and seeds it with
    values this server must never overwrite.
    """

    OTHER_VALUES: dict[str, str | int] = {
        "Path": "D:\\SomeoneElse\\",
        "AllowSubfolders": 1,
        "Description": "IT",
        "Date": "1/2/2026 3:04 PM",
    }

    def __init__(
        self, claims_lost: int, other_values: dict[str, str | int] | None = None
    ) -> None:
        super().__init__()
        self.remaining = claims_lost
        self.claimed: list[str] = []
        self.other_values = dict(self.OTHER_VALUES if other_values is None else other_values)

    def create_key(self, hive: str, key: str) -> bool:
        if self.remaining > 0:
            self.remaining -= 1
            self.claimed.append(key)
            # add_key seeds the other writer's key without recording one of our writes.
            super().add_key(hive, key, self.other_values)
            return False
        return super().create_key(hive, key)


class TestAddClaimsKeyCreateOnly:
    """S3: ``add`` writes values only into a LocationN key its own claim created."""

    def test_lost_claim_moves_to_the_next_key_and_leaves_its_values(self, tmp_path):
        reg = _seed_office(ClaimRacingFakeRegistry(1))
        folder = _folder(tmp_path)

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["created"] is True
        assert result.data["key"] == "Location1"
        assert reg.claimed == [f"{TL}\\Location0"]
        # Byte-identical: the other writer's key was neither written nor rewritten.
        assert reg.values("HKCU", f"{TL}\\Location0") == ClaimRacingFakeRegistry.OTHER_VALUES
        assert [key for _hive, key, _values in reg.writes] == [f"{TL}\\Location1"]
        assert reg.values("HKCU", f"{TL}\\Location1")["Path"] == folder + "\\"

    def test_never_writes_values_into_a_key_it_did_not_create(self, tmp_path):
        reg = _seed_office(ClaimRacingFakeRegistry(3))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert reg.writes == []
        # S2: a key this call did not create is never deleted either.
        assert reg.deletes == []
        for index in range(3):
            assert reg.values("HKCU", f"{TL}\\Location{index}") == (
                ClaimRacingFakeRegistry.OTHER_VALUES
            )

    def test_every_lost_claim_keeps_the_attempt_refusal(self, tmp_path):
        """S6 preserved: the refusal still names the keys tried and stops at three."""
        reg = _seed_office(ClaimRacingFakeRegistry(3))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert "no verifiable entry" in result.message
        for name in ("Location0", "Location1", "Location2"):
            assert name in result.message
        assert "Location3" not in result.message

    def test_rival_key_holding_the_requested_path_is_already_trusted(self, tmp_path):
        """S4: a rival key that already holds the requested Path is reported as trusted."""
        folder = _folder(tmp_path)
        rival = {
            "Path": folder + "\\",
            "AllowSubfolders": 0,
            "Description": "IT",
            "Date": "1/2/2026 3:04 PM",
        }
        reg = _seed_office(ClaimRacingFakeRegistry(1, rival))

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Ok)
        assert result.data["created"] is True
        assert result.data["key"] == "Location1"
        assert result.data["already_trusted"] == ["Location0"]
        # Byte-identical: the rival's values were neither written nor deleted.
        assert reg.values("HKCU", f"{TL}\\Location0") == rival
        assert [key for _hive, key, _values in reg.writes] == [f"{TL}\\Location1"]
        assert reg.deletes == []

    def test_rival_keys_holding_the_requested_path_name_them_in_the_refusal(self, tmp_path):
        """S4: when every claim is lost to a key holding our Path, the Err names them."""
        folder = _folder(tmp_path)
        rival = {"Path": folder + "\\", "Description": "IT"}
        reg = _seed_office(ClaimRacingFakeRegistry(3, rival))

        result = _add(reg, folder, allowed=[tmp_path])

        assert isinstance(result, Err)
        assert "still hold that Path" in result.message
        for name in ("Location0", "Location1", "Location2"):
            assert name in result.message
        for name in ("Location0", "Location1", "Location2"):
            assert reg.values("HKCU", f"{TL}\\{name}") == rival
        assert reg.writes == []
        assert reg.deletes == []

class TestFakeRegistryCreateKey:
    """S3: ``create_key`` reports whether this call created the key, HKCU only."""

    def test_missing_key_is_new_then_existing(self):
        reg = _registry()

        assert reg.create_key("HKCU", f"{TL}\\Location0") is True
        assert reg.create_key("HKCU", f"{TL}\\Location0") is False
        assert reg.subkeys("HKCU", TL) == ["Location0"]

    def test_seeded_key_is_not_new_and_keeps_its_values(self):
        reg = _registry()
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\JMS\\db"})

        assert reg.create_key("HKCU", f"{TL}\\Location0") is False
        assert reg.values("HKCU", f"{TL}\\Location0") == {"Path": "D:\\JMS\\db"}

    def test_create_outside_hkcu_refused(self):
        with pytest.raises(ValueError, match="outside HKCU"):
            FakeRegistry().create_key("HKLM", f"{TL}\\Location0")


class ClaimLoopFakeRegistry(FakeRegistry):
    """FakeRegistry that fails one call inside ``add``'s claim loop (S1, L3).

    ``target`` selects the failing call: ``"subkeys"`` (the free-key scan, only for
    *blocked* after *skip* earlier reads), ``"create_key"``, ``"rival_values"`` (the
    read of a key another writer owns), ``"write_values"``, or ``"verify_values"``
    (the re-read after the write). ``calls`` records every registry call attempted, so
    a test can prove the failure stopped all further claims and writes.
    """

    def __init__(
        self,
        target: str,
        error: OSError,
        *,
        blocked: str | None = None,
        skip: int = 0,
    ) -> None:
        super().__init__()
        self.target = target
        self.error = error
        self.blocked = (blocked or "").casefold()
        self.skip = skip
        self.calls: list[tuple[str, str]] = []
        self.written: set[str] = set()
        self.rivals: set[str] = set()

    def calls_of(self, name: str) -> list[str]:
        return [key for call, key in self.calls if call == name]

    def subkeys(self, hive, key):
        self.calls.append(("subkeys", key))
        if self.target == "subkeys" and key.casefold() == self.blocked:
            if self.skip > 0:
                self.skip -= 1
            else:
                raise self.error
        return super().subkeys(hive, key)

    def create_key(self, hive, key):
        self.calls.append(("create_key", key))
        if self.target == "create_key":
            raise self.error
        if self.target == "rival_values":
            # Another writer owns the scanned-free name, and its key is unreadable.
            super().add_key(hive, key, {"Path": "D:\\SomeoneElse\\"})
            self.rivals.add(key)
            return False
        return super().create_key(hive, key)

    def write_values(self, hive, key, values):
        self.calls.append(("write_values", key))
        if self.target == "write_values":
            raise self.error
        super().write_values(hive, key, values)
        self.written.add(key)

    def values(self, hive, key):
        self.calls.append(("values", key))
        if self.target == "verify_values" and key in self.written:
            raise self.error
        if self.target == "rival_values" and key in self.rivals:
            raise self.error
        return super().values(hive, key)


def _write_failed_message(hive: str, key: str, error: OSError) -> str:
    return f"Trusted Location write failed: {hive}\\{key} failed with {error}"


class TestAddClaimLoopErrors:
    """S1/T5 (L3): every registry call in ``add``'s claim loop is an Err, never a traceback."""

    def test_free_key_scan_failure_is_an_err(self, tmp_path):
        """The read ``_next_free_key`` does inside the claim loop is guarded too."""
        error = PermissionError("Access is denied")
        # skip=1 lets _hkcu_entries read the user key; the claim loop's scan fails.
        reg = _seed_office(ClaimLoopFakeRegistry("subkeys", error, blocked=TL, skip=1))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", TL, error)
        # S3: the call log proves WHICH scan raised. The user key is scanned once by
        # _hkcu_entries and a second time by the claim loop, and that second scan is the
        # last call attempted. So the guard that produced this Err is the claim loop's,
        # not the earlier user-key read: had that read raised, only one scan would appear.
        assert reg.calls_of("subkeys").count(TL) == 2
        assert reg.calls[-2:] == [("subkeys", TL), ("subkeys", TL)]
        assert reg.calls_of("create_key") == []
        assert reg.calls_of("write_values") == []
        assert reg.deletes == []

    def test_create_key_failure_is_a_write_err(self, tmp_path):
        error = OSError("The device is not ready")
        reg = _seed_office(ClaimLoopFakeRegistry("create_key", error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _write_failed_message("HKCU", entry, error)
        assert reg.calls_of("create_key") == [entry]
        assert reg.calls_of("write_values") == []

    def test_rival_key_read_failure_is_an_err(self, tmp_path):
        """R1/R4-002: an unreadable rival key is reported, not raised."""
        error = PermissionError("Access is denied")
        reg = _seed_office(ClaimLoopFakeRegistry("rival_values", error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", entry, error)
        assert reg.calls_of("write_values") == []
        assert reg.calls_of("create_key") == [entry]

    def test_write_values_failure_is_a_write_err(self, tmp_path):
        error = OSError("The network path was not found")
        reg = _seed_office(ClaimLoopFakeRegistry("write_values", error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _write_failed_message("HKCU", entry, error)
        assert reg.calls_of("create_key") == [entry]
        assert reg.calls_of("write_values") == [entry]

    def test_verifying_reread_failure_is_an_err(self, tmp_path):
        error = OSError("The network path was not found")
        reg = _seed_office(ClaimLoopFakeRegistry("verify_values", error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", entry, error)
        assert reg.calls_of("create_key") == [entry]
        assert reg.calls_of("write_values") == [entry]
        # S2: the key now holds values another writer may own, so it is never deleted.
        assert reg.deletes == []


class WriteFailingFakeRegistry(FakeRegistry):
    """FakeRegistry whose ``write_values`` fails after our claim created the key (S2).

    ``delete_error`` makes the best-effort cleanup delete fail too, so a test can prove
    the message reports the empty key that was left behind. ``delete_attempts`` records
    every delete call, including one that raised; ``deletes`` keeps the successful ones.
    """

    def __init__(self, error: OSError, *, delete_error: OSError | None = None) -> None:
        super().__init__()
        self.error = error
        self.delete_error = delete_error
        self.delete_attempts: list[tuple[str, str]] = []

    def write_values(self, hive, key, values):
        raise self.error

    def delete_key(self, hive, key):
        self.delete_attempts.append((hive, key))
        if self.delete_error is not None:
            raise self.delete_error
        super().delete_key(hive, key)


class TestAddCleansUpAfterFailedWrite:
    """S2: a write that fails on a key ``add`` created deletes that empty key once."""

    def test_write_failure_deletes_the_key_it_created(self, tmp_path):
        error = OSError("The network path was not found")
        reg = _seed_office(WriteFailingFakeRegistry(error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _write_failed_message("HKCU", entry, error)
        assert reg.delete_attempts == [("HKCU", entry)]
        assert reg.deletes == [("HKCU", entry)]
        assert reg.values("HKCU", entry) is None
        assert reg.writes == []

    def test_write_and_cleanup_failure_names_the_key_left_behind(self, tmp_path):
        write_error = OSError("The network path was not found")
        delete_error = PermissionError("Access is denied")
        reg = _seed_office(WriteFailingFakeRegistry(write_error, delete_error=delete_error))
        entry = f"{TL}\\Location0"

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == (
            _write_failed_message("HKCU", entry, write_error)
            + "; the empty key Location0 was left behind"
        )
        assert reg.delete_attempts == [("HKCU", entry)]
        assert reg.deletes == []
        assert reg.values("HKCU", entry) is not None


class RaisingFakeRegistry(FakeRegistry):
    """FakeRegistry whose Office keys cannot be read (S7)."""

    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error

    def subkeys(self, hive, key):
        raise self.error


class TestDetectOfficeVersionErrors:
    """S7: an unreadable Office key is an Err naming the key and the error, never an exception."""

    def test_permission_error_is_an_err(self):
        result = detect_office_version(RaisingFakeRegistry(PermissionError("Access is denied")))

        assert isinstance(result, Err)
        assert "HKCU\\Software\\Microsoft\\Office\\16.0\\Access" in result.message
        assert "Access is denied" in result.message

    def test_other_os_error_is_an_err(self):
        result = detect_office_version(RaisingFakeRegistry(OSError("The device is not ready")))

        assert isinstance(result, Err)
        assert "HKCU\\Software\\Microsoft\\Office\\16.0\\Access" in result.message
        assert "The device is not ready" in result.message

    def test_list_locations_reports_the_error_instead_of_raising(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        result = list_locations(RaisingFakeRegistry(PermissionError("Access is denied")))

        assert isinstance(result, Err)
        assert "Access is denied" in result.message

    def test_missing_key_keeps_the_not_found_err(self):
        """PRESERVE: a key that simply does not exist is still "not found"."""
        result = detect_office_version(FakeRegistry())

        assert isinstance(result, Err)
        assert "not found" in result.message


class RaisingValuesFakeRegistry(FakeRegistry):
    """FakeRegistry whose Office Trusted Location values cannot be read (S7/F2)."""

    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error

    def values(self, hive, key):
        if "Office" in key:
            raise self.error
        return super().values(hive, key)


class TestUnreadableLocationValues:
    """S7/F2: an unreadable location key is an Err naming it, never an exception."""

    def test_list_reports_the_unreadable_key(self):
        from ms_access_mcp.application.trusted_locations import list_locations

        reg = _seed_office(RaisingValuesFakeRegistry(PermissionError("Access is denied")))

        result = list_locations(reg)

        assert isinstance(result, Err)
        assert f"HKCU\\{TL}" in result.message
        assert "Access is denied" in result.message

    def test_check_reports_the_unreadable_key(self):
        reg = _seed_office(RaisingValuesFakeRegistry(OSError("The network path was not found")))

        result = _check(reg, "D:\\JMS\\db")

        assert isinstance(result, Err)
        assert f"HKCU\\{TL}" in result.message
        assert "The network path was not found" in result.message


class PartlyUnreadableFakeRegistry(FakeRegistry):
    """FakeRegistry where reading one exact key raises OSError (S1).

    Keys listed in *subkeys_blocked* fail on ``subkeys`` and keys in *values_blocked*
    fail on ``values``; every other (hive, key) pair keeps working, so a test can aim
    the failure at the user key, at one Location subkey, or at the policy key alone.
    """

    def __init__(
        self,
        error: OSError,
        *,
        subkeys_blocked: tuple[tuple[str, str], ...] = (),
        values_blocked: tuple[tuple[str, str], ...] = (),
    ) -> None:
        super().__init__()
        self.error = error
        self.subkeys_blocked = {(hive, key.casefold()) for hive, key in subkeys_blocked}
        self.values_blocked = {(hive, key.casefold()) for hive, key in values_blocked}

    def subkeys(self, hive, key):
        if (hive, key.casefold()) in self.subkeys_blocked:
            raise self.error
        return super().subkeys(hive, key)

    def values(self, hive, key):
        if (hive, key.casefold()) in self.values_blocked:
            raise self.error
        return super().values(hive, key)


def _unreadable_message(hive: str, key: str, error: OSError) -> str:
    return f"Trusted Location unreadable: {hive}\\{key} failed with {error}"


class TestAddUnreadableRegistry:
    """S1: ``add`` reports an unreadable key exactly like ``list``, and writes nothing."""

    def test_user_key_subkeys_unreadable(self, tmp_path):
        error = PermissionError("Access is denied")
        reg = _seed_office(PartlyUnreadableFakeRegistry(error, subkeys_blocked=(("HKCU", TL),)))

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", TL, error)
        assert reg.writes == []

    def test_location_subkey_values_unreadable(self, tmp_path):
        error = OSError("The network path was not found")
        reg = _seed_office(
            PartlyUnreadableFakeRegistry(error, values_blocked=(("HKCU", f"{TL}\\Location0"),))
        )
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": "D:\\Other\\db", "Description": "ms-access-mcp"})

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", f"{TL}\\Location0", error)
        assert reg.writes == []

    @pytest.mark.parametrize("hive", ["HKCU", "HKLM"])
    def test_policy_key_unreadable(self, hive, tmp_path):
        """S1: the policy read that decides the refusal is reported, not raised."""
        error = PermissionError("Access is denied")
        reg = _seed_office(
            PartlyUnreadableFakeRegistry(error, values_blocked=((hive, POLICY_TL),))
        )

        result = _add(reg, _folder(tmp_path), allowed=[tmp_path])

        assert isinstance(result, Err)
        assert result.message == _unreadable_message(hive, POLICY_TL, error)
        assert reg.writes == []


class TestRemoveUnreadableRegistry:
    """S1: ``remove`` reports an unreadable key exactly like ``list``, and deletes nothing."""

    def test_user_key_subkeys_unreadable(self, tmp_path):
        error = PermissionError("Access is denied")
        reg = _seed_office(PartlyUnreadableFakeRegistry(error, subkeys_blocked=(("HKCU", TL),)))

        result = _rm(reg, _folder(tmp_path))

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", TL, error)
        assert reg.deletes == []

    def test_location_subkey_values_unreadable(self, tmp_path):
        error = OSError("The network path was not found")
        reg = _seed_office(
            PartlyUnreadableFakeRegistry(error, values_blocked=(("HKCU", f"{TL}\\Location0"),))
        )
        folder = _folder(tmp_path)
        reg.add_key("HKCU", f"{TL}\\Location0", {"Path": folder + "\\", "Description": "ms-access-mcp"})

        result = _rm(reg, folder)

        assert isinstance(result, Err)
        assert result.message == _unreadable_message("HKCU", f"{TL}\\Location0", error)
        assert reg.deletes == []


class DeleteFailingFakeRegistry(FakeRegistry):
    """FakeRegistry whose ``delete_key`` raises, as a protected key does (S1)."""

    def __init__(self, error: OSError) -> None:
        super().__init__()
        self.error = error
        self.attempts: list[tuple[str, str]] = []

    def delete_key(self, hive: str, key: str) -> None:
        self.attempts.append((hive, key))
        raise self.error


class TestRemoveDeleteKeyErrors:
    """S1: a failing ``delete_key`` in ``remove`` is an Err, never a traceback."""

    def test_delete_failure_is_a_delete_err(self, tmp_path):
        error = PermissionError("Access is denied")
        folder = _folder(tmp_path)
        entry = f"{TL}\\Location0"
        reg = _seed_office(DeleteFailingFakeRegistry(error))
        reg.add_key("HKCU", entry, {"Path": folder + "\\", "Description": "ms-access-mcp"})

        result = _rm(reg, folder)

        assert isinstance(result, Err)
        assert result.message == f"Trusted Location delete failed: HKCU\\{entry} failed with {error}"
        assert reg.attempts == [("HKCU", entry)]
        assert reg.values("HKCU", entry) is not None

