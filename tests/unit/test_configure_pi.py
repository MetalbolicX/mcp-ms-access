"""Tests for `configure pi` — Pi v1 native MCP registration (S1, S5)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ms_access_mcp import cli


def _run(*argv: str) -> int:
    with patch.object(sys, "argv", ["ms-access-mcp", "configure", "pi", *argv]):
        return cli.main()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolated CWD, home and Pi agent dir plus a fake executable."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.chdir(project)
    exe = tmp_path / "ms-access-mcp.exe"
    exe.touch()
    return {"home": home, "project": project, "exe": exe}


def _expected_entry(exe: Path, profile: str = "core") -> dict:
    return {"command": str(exe.resolve()), "args": ["mcp", "--profile", profile]}


class TestConfigurePiRegister:
    def test_default_writes_project_pi_mcp_json(self, env, capsys):
        assert _run("--exe-path", str(env["exe"])) == 0
        target = env["project"] / ".pi" / "mcp.json"
        assert json.loads(target.read_text()) == {
            "mcpServers": {"ms-access": _expected_entry(env["exe"])}
        }
        assert not (env["home"] / ".pi").exists()
        assert f"Registered ms-access in {target}" in capsys.readouterr().err

    def test_global_writes_user_agent_mcp_json(self, env):
        assert _run("--global", "--exe-path", str(env["exe"])) == 0
        target = env["home"] / ".pi" / "agent" / "mcp.json"
        assert json.loads(target.read_text())["mcpServers"]["ms-access"] == _expected_entry(env["exe"])
        assert not (env["project"] / ".pi").exists()

    def test_global_honours_pi_coding_agent_dir(self, env, tmp_path, monkeypatch):
        agent_dir = tmp_path / "custom-agent"
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
        assert _run("--global", "--exe-path", str(env["exe"])) == 0
        assert (agent_dir / "mcp.json").exists()
        assert not (env["home"] / ".pi").exists()

    def test_preserves_unrelated_keys_and_backs_up(self, env):
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        original = {"autoEnableCodemode": False, "mcpServers": {"other": {"command": "x"}}}
        target.write_text(json.dumps(original))
        assert _run("--exe-path", str(env["exe"])) == 0
        data = json.loads(target.read_text())
        assert data["autoEnableCodemode"] is False
        assert data["mcpServers"]["other"] == {"command": "x"}
        assert data["mcpServers"]["ms-access"] == _expected_entry(env["exe"])
        backups = list(target.parent.glob("mcp.json.bak-*"))
        assert len(backups) == 1
        assert json.loads(backups[0].read_text()) == original

    def test_profile_and_python_mode(self, env):
        assert _run("--python-mode", "--profile", "full") == 0
        entry = json.loads((env["project"] / ".pi" / "mcp.json").read_text())["mcpServers"]["ms-access"]
        assert entry == {
            "command": str(Path(sys.executable).resolve()),
            "args": ["-m", "ms_access_mcp", "mcp", "--profile", "full"],
        }


class TestConfigurePiConflicts:
    def _seed(self, env, entry: dict) -> Path:
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps({"mcpServers": {"ms-access": entry}}))
        return target

    def test_identical_entry_is_noop(self, env, capsys):
        target = self._seed(env, _expected_entry(env["exe"]))
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"])) == 0
        assert target.read_bytes() == before
        assert list(target.parent.glob("*.bak-*")) == []
        assert "already registered" in capsys.readouterr().err

    def test_conflict_without_force_exits_1_and_writes_nothing(self, env, capsys):
        target = self._seed(env, {"command": "C:/old.exe", "args": []})
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"])) == 1
        assert target.read_bytes() == before
        assert list(target.parent.glob("*.bak-*")) == []
        assert "conflict" in capsys.readouterr().err

    def test_conflict_with_force_overwrites(self, env):
        target = self._seed(env, {"command": "C:/old.exe", "args": []})
        assert _run("--force", "--exe-path", str(env["exe"])) == 0
        assert json.loads(target.read_text())["mcpServers"]["ms-access"] == _expected_entry(env["exe"])
        assert len(list(target.parent.glob("*.bak-*"))) == 1

    def test_malformed_json_exits_1_and_writes_nothing(self, env, capsys):
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        target.write_text("{not json")
        assert _run("--exe-path", str(env["exe"])) == 1
        assert target.read_text() == "{not json"
        assert list(target.parent.glob("*.bak-*")) == []
        assert "not valid JSON" in capsys.readouterr().err

    def test_missing_executable_exits_3_and_writes_nothing(self, env, tmp_path):
        assert _run("--exe-path", str(tmp_path / "nope.exe")) == 3
        assert not (env["project"] / ".pi").exists()

    def test_non_dict_entry_conflicts_then_force_replaces(self, env, capsys):
        """S11: a non-object existing entry is a differing entry, not a crash."""
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"mcpServers": {"ms-access": ["junk"]}}))
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"])) == 1
        assert target.read_bytes() == before
        assert list(target.parent.glob("*.bak-*")) == []
        assert "conflict" in capsys.readouterr().err

        assert _run("--force", "--exe-path", str(env["exe"])) == 0
        assert json.loads(target.read_text())["mcpServers"]["ms-access"] == _expected_entry(env["exe"])
        assert len(list(target.parent.glob("*.bak-*"))) == 1


class TestConfigurePiUnreadableConfig:
    """S10: an unreadable mcp.json exits 1 with no write."""

    def _unreadable(self, env) -> Path:
        target = env["project"] / ".pi" / "mcp.json"
        target.mkdir(parents=True)
        return target

    def test_register_on_unreadable_file_exits_1(self, env, capsys):
        target = self._unreadable(env)
        assert _run("--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "cannot read" in err
        assert "mcp.json" in err
        assert target.is_dir()
        assert list(target.parent.glob("*.bak-*")) == []

    def test_remove_on_unreadable_file_exits_1(self, env, capsys):
        target = self._unreadable(env)
        assert _run("--remove") == 1
        assert "cannot read" in capsys.readouterr().err
        assert target.is_dir()

    def test_remove_with_non_dict_mcp_servers_exits_1(self, env, capsys):
        """S11: remove_json neither crashes nor writes on a malformed mcpServers."""
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"mcpServers": "junk"}))
        before = target.read_bytes()
        assert _run("--remove") == 1
        assert "no usable mcpServers object" in capsys.readouterr().err
        assert target.read_bytes() == before


class TestConfigurePiRemove:
    def test_remove_deletes_only_ms_access(self, env, capsys):
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"mcpServers": {"ms-access": {"command": "a"}, "other": {"command": "b"}}}))
        assert _run("--remove") == 0
        assert json.loads(target.read_text()) == {"mcpServers": {"other": {"command": "b"}}}
        assert f"Removed ms-access from {target}" in capsys.readouterr().err

    def test_remove_absent_entry_is_noop(self, env, capsys):
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        target.write_text(json.dumps({"mcpServers": {"other": {"command": "b"}}}))
        before = target.read_bytes()
        assert _run("--remove") == 0
        assert target.read_bytes() == before
        assert "not registered" in capsys.readouterr().err

    def test_remove_without_file_is_noop(self, env):
        assert _run("--remove") == 0
        assert not (env["project"] / ".pi").exists()


class TestConfigurePiAllowDirs:
    """S1-S4: --allow-dir becomes the env mapping the server reads, in Pi's own format."""

    def test_dot_is_written_as_the_absolute_folder(self, env):
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        entry = json.loads((env["project"] / ".pi" / "mcp.json").read_text())["mcpServers"]["ms-access"]
        assert entry == {
            **_expected_entry(env["exe"]),
            "env": {"ACCESS_MCP_ALLOWED_DIRS": str(env["project"].resolve())},
        }

    def test_two_folders_are_semicolon_joined(self, env):
        first = env["project"] / "data"
        second = env["project"] / "backups"
        first.mkdir()
        second.mkdir()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", "data", "--allow-dir", "backups") == 0
        entry = json.loads((env["project"] / ".pi" / "mcp.json").read_text())["mcpServers"]["ms-access"]
        assert entry["env"] == {"ACCESS_MCP_ALLOWED_DIRS": f"{first.resolve()};{second.resolve()}"}

    def test_missing_folder_exits_1_and_writes_nothing(self, env, capsys):
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", "nope") == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "nope" in err
        assert not (env["project"] / ".pi").exists()

    def test_without_flag_the_entry_has_no_env_key(self, env):
        assert _run("--exe-path", str(env["exe"])) == 0
        entry = json.loads((env["project"] / ".pi" / "mcp.json").read_text())["mcpServers"]["ms-access"]
        assert "env" not in entry

    def test_differing_folders_conflict_then_force_replaces(self, env, capsys):
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        seeded = {
            "command": str(env["exe"].resolve()),
            "args": ["mcp", "--profile", "core"],
            "env": {"ACCESS_MCP_ALLOWED_DIRS": "C:/elsewhere"},
        }
        target.write_text(json.dumps({"mcpServers": {"ms-access": seeded}}))
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 1
        assert target.read_bytes() == before
        assert "conflict" in capsys.readouterr().err

        assert _run("--force", "--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        entry = json.loads(target.read_text())["mcpServers"]["ms-access"]
        assert entry["env"] == {"ACCESS_MCP_ALLOWED_DIRS": str(env["project"].resolve())}

    def test_same_folders_are_a_noop(self, env, capsys):
        folder = str(env["project"].resolve())
        target = env["project"] / ".pi" / "mcp.json"
        target.parent.mkdir()
        seeded = {
            "command": str(env["exe"].resolve()),
            "args": ["mcp", "--profile", "core"],
            "env": {"ACCESS_MCP_ALLOWED_DIRS": folder},
        }
        target.write_text(json.dumps({"mcpServers": {"ms-access": seeded}}))
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        assert target.read_bytes() == before
        assert list(target.parent.glob("*.bak-*")) == []
        assert "already registered" in capsys.readouterr().err


class TestConfigurePiProjectSettings:
    """S5: project scope also enables the Pi built-ins the server needs."""

    def _settings(self, env) -> Path:
        return env["project"] / ".pi" / "settings.json"

    def test_creates_settings_when_absent(self, env, capsys):
        assert _run("--exe-path", str(env["exe"])) == 0
        settings = self._settings(env)
        assert json.loads(settings.read_text()) == {"extensions": ["+builtin:mcp", "+builtin:codemode"]}
        assert list(settings.parent.glob("settings.json.bak-*")) == []
        assert f"Enabled Pi built-in MCP for this project in {settings}" in capsys.readouterr().err

    def test_removes_negative_entries_and_appends_missing_ones(self, env):
        settings = self._settings(env)
        settings.parent.mkdir()
        settings.write_text(json.dumps({"theme": "x", "extensions": ["-builtin:mcp", "foo"]}))
        assert _run("--exe-path", str(env["exe"])) == 0
        assert json.loads(settings.read_text()) == {
            "theme": "x",
            "extensions": ["foo", "+builtin:mcp", "+builtin:codemode"],
        }
        backups = list(settings.parent.glob("settings.json.bak-*"))
        assert len(backups) == 1
        assert json.loads(backups[0].read_text()) == {"theme": "x", "extensions": ["-builtin:mcp", "foo"]}

    def test_already_enabled_writes_nothing(self, env, capsys):
        settings = self._settings(env)
        settings.parent.mkdir()
        original = {"extensions": ["+builtin:mcp", "+builtin:codemode"]}
        settings.write_text(json.dumps(original))
        before = settings.read_bytes()
        assert _run("--exe-path", str(env["exe"])) == 0
        assert settings.read_bytes() == before
        assert list(settings.parent.glob("settings.json.bak-*")) == []
        assert "Enabled Pi built-in MCP" not in capsys.readouterr().err

    def test_malformed_settings_exits_1_and_writes_nothing(self, env, capsys):
        settings = self._settings(env)
        settings.parent.mkdir()
        settings.write_text("{not json")
        assert _run("--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "settings.json" in err
        assert settings.read_text() == "{not json"
        assert not (env["project"] / ".pi" / "mcp.json").exists()
        assert list(settings.parent.glob("*.bak-*")) == []

    def test_global_scope_leaves_project_settings_untouched(self, env):
        assert _run("--global", "--exe-path", str(env["exe"])) == 0
        assert not (env["project"] / ".pi").exists()

    def test_remove_leaves_settings_unchanged(self, env):
        settings = self._settings(env)
        settings.parent.mkdir()
        original = {"extensions": ["-builtin:mcp", "foo"]}
        settings.write_text(json.dumps(original))
        before = settings.read_bytes()
        (settings.parent / "mcp.json").write_text(json.dumps({"mcpServers": {"ms-access": {"command": "a"}}}))
        assert _run("--remove") == 0
        assert settings.read_bytes() == before
        assert list(settings.parent.glob("settings.json.bak-*")) == []


class TestConfigureOpencodeUnchanged:
    """S6: the opencode target still writes its own shape."""

    def test_opencode_entry_shape(self, env):
        with patch.object(sys, "argv", ["ms-access-mcp", "configure", "opencode", "--exe-path", str(env["exe"])]):
            with patch.object(cli, "_run_validator", return_value="ok"):
                assert cli.main() == 0
        data = json.loads((env["project"] / "opencode.json").read_text())
        assert data["mcp"]["ms-access"] == {
            "type": "local",
            "command": [str(env["exe"].resolve()), "mcp", "--profile", "core"],
            "enabled": True,
            "timeout": 30000,
        }
