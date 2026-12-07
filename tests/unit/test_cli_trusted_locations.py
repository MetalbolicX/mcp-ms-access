"""CLI wiring for Access Trusted Locations (odd/tasks/trusted-locations.md T4: S5/S6 CLI, S8).

Every test injects ``FakeRegistry`` through the CLI's registry factory; the real
Windows registry is never read or written.
"""

from __future__ import annotations

import json
import sys

import pytest

from ms_access_mcp import cli
from tests.helpers.fake_registry import FakeRegistry

OFFICE = "Software\\Microsoft\\Office"
TL = "Software\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"
POLICY_TL = "Software\\Policies\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations"


@pytest.fixture()
def fake() -> FakeRegistry:
    """An Office 16.0 install with an empty HKCU Trusted Locations key."""
    reg = FakeRegistry()
    reg.add_key("HKCU", f"{OFFICE}\\16.0\\Access")
    reg.add_key("HKCU", TL)
    return reg


@pytest.fixture()
def wired(fake, monkeypatch) -> FakeRegistry:
    """Point the CLI at the fake registry, and record any factory call."""
    monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)
    return fake


class TestList:
    def test_list_prints_locations_and_exits_0(self, wired, capsys):
        wired.add_key(
            "HKCU",
            f"{TL}\\Location0",
            {"Path": "C:\\Work\\App\\", "Description": "mine"},
        )

        code = cli.main(["maintenance", "trusted-locations", "list"])

        out = capsys.readouterr()
        assert code == 0
        assert out.err == ""
        assert "Location0" in out.out
        assert "Success" in out.out

    def test_list_json_reports_office_version_and_locations(self, wired, capsys):
        wired.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\"})

        code = cli.main(["maintenance", "trusted-locations", "list", "--json"])

        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is True
        assert payload["data"]["office_version"] == "16.0"
        assert [loc["key"] for loc in payload["data"]["locations"]] == ["Location0"]

    def test_list_without_office_reports_error(self, monkeypatch, capsys):
        empty = FakeRegistry()
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: empty)

        code = cli.main(["maintenance", "trusted-locations", "list"])

        out = capsys.readouterr()
        assert code == 1
        assert "Error:" in out.err
        assert "Microsoft Access settings not found" in out.err

    def test_registry_permission_error_is_a_clean_error(self, fake, monkeypatch, capsys):
        """S7: an unreadable registry is an ``Error:`` line and exit 1, never a traceback."""

        def boom(hive, key):
            raise PermissionError("Access is denied")

        monkeypatch.setattr(fake, "subkeys", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "list"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert "Access is denied" in out.err
        assert "Office\\16.0\\Access" in out.err
        assert "Traceback" not in out.err

    def test_unreadable_location_values_is_a_clean_error(self, fake, monkeypatch, capsys):
        """S7/F2: an OSError while reading location values is ``Error:`` + exit 1, no traceback."""

        def boom(hive, key):
            raise PermissionError("Access is denied")

        monkeypatch.setattr(fake, "values", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "list"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert "Access is denied" in out.err
        assert "Trusted Locations" in out.err
        assert "Traceback" not in out.err

    def test_off_windows_returns_error(self, wired, monkeypatch, capsys):
        monkeypatch.setattr(cli.sys, "platform", "linux")

        code = cli.main(["maintenance", "trusted-locations", "list"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert "Windows" in out.err


class TestCheck:
    def test_trusted_folder_reports_is_trusted(self, wired, capsys):
        wired.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\"})

        code = cli.main(["maintenance", "trusted-locations", "check", "C:\\Work\\App", "--json"])

        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is True
        assert payload["data"]["is_trusted"] is True
        assert payload["data"]["match"]["key"] == "Location0"

    def test_untrusted_folder_exits_0_with_false(self, wired, capsys):
        code = cli.main(["maintenance", "trusted-locations", "check", "C:\\Elsewhere", "--json"])

        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["data"]["is_trusted"] is False
        assert payload["data"]["match"] is None

    def test_human_output_shows_match(self, wired, capsys):
        wired.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\"})

        code = cli.main(["maintenance", "trusted-locations", "check", "C:\\Work\\App"])

        out = capsys.readouterr()
        assert code == 0
        assert "is_trusted" in out.out
        assert "Success" in out.out


@pytest.mark.skipif(sys.platform != "win32", reason="add needs a real Windows folder")
class TestAdd:
    @pytest.fixture()
    def addable(self, wired, monkeypatch, tmp_path):
        """A real folder outside TEMP/Downloads/profile, inside the allowed dirs."""
        monkeypatch.setattr(cli, "cli_allowed_dirs", lambda: [tmp_path])
        monkeypatch.setenv("TEMP", "C:\\__omitted_temp__")
        monkeypatch.setenv("TMP", "C:\\__omitted_temp__")
        monkeypatch.setenv("USERPROFILE", "C:\\__omitted_profile__")
        folder = tmp_path / "frontend"
        folder.mkdir()
        return folder

    def test_add_without_yes_exits_2_and_writes_nothing(self, fake, monkeypatch, addable, capsys):
        calls: list[int] = []

        def factory():
            calls.append(1)
            return fake

        monkeypatch.setattr(cli, "_trusted_location_registry", factory)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable)])

        out = capsys.readouterr()
        assert code == 2
        assert out.err.startswith("Error: --yes required")
        assert calls == []
        assert fake.writes == []

    def test_add_writes_next_free_key(self, fake, addable, capsys):
        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 0, out.err
        assert len(fake.writes) == 1
        hive, key, values = fake.writes[0]
        assert (hive, key) == ("HKCU", f"{TL}\\Location0")
        assert values["Path"].endswith("\\")
        assert values["Path"].rstrip("\\").casefold() == str(addable).casefold()
        assert values["AllowSubfolders"] == 0
        assert values["Description"] == "ms-access-mcp"
        assert values["Date"]
        assert "Success" in out.out

    def test_add_allow_subfolders_sets_flag(self, fake, addable, capsys):
        code = cli.main(
            [
                "maintenance",
                "trusted-locations",
                "add",
                str(addable),
                "--allow-subfolders",
                "--yes",
            ]
        )

        assert code == 0, capsys.readouterr().err
        assert fake.writes[0][2]["AllowSubfolders"] == 1

    def test_add_outside_allowed_dirs_is_refused(self, fake, monkeypatch, addable, capsys):
        monkeypatch.setattr(cli, "cli_allowed_dirs", lambda: [addable.parent.parent / "other"])

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert "ACCESS_MCP_ALLOWED_DIRS" in out.err
        assert fake.writes == []

    def test_add_with_unset_allowed_dirs_is_refused(self, fake, monkeypatch, addable, capsys):
        monkeypatch.setattr(cli, "cli_allowed_dirs", list)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert "ACCESS_MCP_ALLOWED_DIRS" in out.err
        assert fake.writes == []

    def test_add_unreadable_location_values_is_a_clean_error(self, fake, monkeypatch, addable, capsys):
        """S1: an OSError while reading a location key is ``Error:`` + exit 1, no traceback."""
        fake.add_key(
            "HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\", "Description": "ms-access-mcp"}
        )
        original = fake.values
        entry = f"{TL}\\Location0".casefold()

        def boom(hive, key):
            if key.casefold() == entry:
                raise PermissionError("Access is denied")
            return original(hive, key)

        monkeypatch.setattr(fake, "values", boom)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert f"Trusted Location unreadable: HKCU\\{TL}\\Location0 failed with Access is denied" in out.err
        assert "Traceback" not in out.err
        assert fake.writes == []

    def test_add_write_failure_is_a_clean_error(self, fake, monkeypatch, addable, capsys):
        """S1/T5: an OSError from write_values is ``Error:`` + exit 1, no traceback."""

        def boom(hive, key, values):
            raise OSError("The device is not ready")

        monkeypatch.setattr(fake, "write_values", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert (
            f"Trusted Location write failed: HKCU\\{TL}\\Location0 failed with "
            "The device is not ready"
        ) in out.err
        assert "Traceback" not in out.err
        assert fake.writes == []

    def test_add_rival_key_read_failure_is_a_clean_error(self, fake, monkeypatch, addable, capsys):
        """S4/T5: an unreadable rival key is ``Error:`` + exit 1 with the unreadable wording."""
        entry = f"{TL}\\Location0"
        original_values = fake.values

        def rival_create(hive, key):
            # REG_OPENED_EXISTING_KEY: another writer owns the name our scan chose.
            fake.add_key(hive, key, {"Path": "D:\\SomeoneElse\\"})
            return False

        def boom(hive, key):
            if key.casefold() == entry.casefold():
                raise PermissionError("Access is denied")
            return original_values(hive, key)

        monkeypatch.setattr(fake, "create_key", rival_create)
        monkeypatch.setattr(fake, "values", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.out == ""
        assert out.err == (
            f"Error: Trusted Location unreadable: HKCU\\{entry} failed with Access is denied\n"
        )
        assert fake.writes == []
        assert fake.deletes == []

    def test_add_create_key_failure_is_a_clean_error(self, fake, monkeypatch, addable, capsys):
        """S4/T5: a failing create_key is ``Error:`` + exit 1 with the write-failed wording."""
        entry = f"{TL}\\Location0"

        def boom(hive, key):
            raise OSError("The device is not ready")

        monkeypatch.setattr(fake, "create_key", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "add", str(addable), "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.out == ""
        assert out.err == (
            f"Error: Trusted Location write failed: HKCU\\{entry} failed with "
            "The device is not ready\n"
        )
        assert fake.writes == []
        assert fake.deletes == []



class TestRemove:
    def test_remove_without_yes_exits_2_and_deletes_nothing(self, fake, monkeypatch, capsys):
        fake.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\", "Description": "ms-access-mcp"})
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Work\\App"])

        out = capsys.readouterr()
        assert code == 2
        assert out.err.startswith("Error: --yes required")
        assert fake.deletes == []

    def test_remove_deletes_own_entry(self, fake, monkeypatch, capsys):
        fake.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\", "Description": "ms-access-mcp"})
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Work\\App", "--yes"])

        out = capsys.readouterr()
        assert code == 0, out.err
        assert fake.deletes == [("HKCU", f"{TL}\\Location0")]
        assert "Success" in out.out

    def test_remove_foreign_entry_needs_force(self, fake, monkeypatch, capsys):
        fake.add_key("HKCU", f"{TL}\\Location0", {"Path": "C:\\Corp\\", "Description": "IT"})
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        refused = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Corp", "--yes"])

        out = capsys.readouterr()
        assert refused == 1
        assert "--force" in out.err
        assert fake.deletes == []

        forced = cli.main(
            ["maintenance", "trusted-locations", "remove", "C:\\Corp", "--force", "--yes"]
        )

        assert forced == 0
        assert fake.deletes == [("HKCU", f"{TL}\\Location0")]

    def test_remove_missing_entry_is_a_noop(self, fake, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Nope", "--yes"])

        out = capsys.readouterr()
        assert code == 0
        assert "nothing was removed" in out.out
        assert fake.deletes == []

    def test_remove_unreadable_user_key_is_a_clean_error(self, fake, monkeypatch, capsys):
        """S1: an OSError while reading the HKCU key is ``Error:`` + exit 1, no traceback."""
        fake.add_key(
            "HKCU", f"{TL}\\Location0", {"Path": "C:\\Work\\App\\", "Description": "ms-access-mcp"}
        )
        original = fake.subkeys
        entry = TL.casefold()

        def boom(hive, key):
            if key.casefold() == entry:
                raise PermissionError("Access is denied")
            return original(hive, key)

        monkeypatch.setattr(fake, "subkeys", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Work\\App", "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.err.startswith("Error: ")
        assert f"Trusted Location unreadable: HKCU\\{TL} failed with Access is denied" in out.err
        assert "Traceback" not in out.err
        assert fake.deletes == []

    def test_remove_delete_failure_is_a_clean_error(self, fake, monkeypatch, capsys):
        """S1: a failing delete_key is ``Error:`` + exit 1 with the delete wording."""
        entry = f"{TL}\\Location0"
        fake.add_key("HKCU", entry, {"Path": "C:\\Work\\App\\", "Description": "ms-access-mcp"})

        def boom(hive, key):
            raise PermissionError("Access is denied")

        monkeypatch.setattr(fake, "delete_key", boom)
        monkeypatch.setattr(cli, "_trusted_location_registry", lambda: fake)

        code = cli.main(["maintenance", "trusted-locations", "remove", "C:\\Work\\App", "--yes"])

        out = capsys.readouterr()
        assert code == 1
        assert out.out == ""
        # Exact stderr: the ``Error:`` prefix, the message, one newline, no traceback.
        assert out.err == (
            f"Error: Trusted Location delete failed: HKCU\\{entry} failed with Access is denied\n"
        )
        assert fake.values("HKCU", entry) is not None



class TestParserSurface:
    def test_maintenance_help_mentions_trusted_locations(self):
        from ms_access_mcp.cli import build_parser

        parser = build_parser()
        maintenance = next(
            action for action in parser._actions if getattr(action, "dest", None) == "command"
        ).choices["maintenance"]
        actions = next(
            action
            for action in maintenance._actions
            if getattr(action, "dest", None) == "maintenance_action"
        )
        assert "trusted-locations" in actions.choices

        trusted = actions.choices["trusted-locations"]
        assert sorted(
            next(
                action
                for action in trusted._actions
                if getattr(action, "dest", None) == "trusted_locations_action"
            ).choices
        ) == ["add", "check", "list", "remove"]
        assert "trusted-locations" in maintenance.description


class TestExistingMaintenanceCommandUnchanged:
    def test_maintenance_diagnose_still_reports_checks(self, monkeypatch, capsys):
        class FakeMaintenance:
            def __init__(self, **_kwargs) -> None:
                pass

            def diagnose_environment(self):
                from ms_access_mcp.application.database import Ok

                return Ok(data=[{"name": "platform", "passed": True, "message": "Windows x64", "details": {}}])

        monkeypatch.setattr(cli, "MaintenanceUseCases", FakeMaintenance)

        code = cli.main(["maintenance", "diagnose"])

        out = capsys.readouterr()
        assert code == 0
        assert "platform" in out.out
        assert "Success" in out.out
