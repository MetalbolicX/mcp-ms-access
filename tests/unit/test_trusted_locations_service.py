"""Tests for application/trusted_locations.py — Access Trusted Locations service (odd/tasks/trusted-locations.md)."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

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


def _rm(reg, path, *, force=False):
    from ms_access_mcp.application.trusted_locations import remove_location

    return remove_location(reg, path, force=force, long_path=str)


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
