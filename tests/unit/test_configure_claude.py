"""Tests for `configure claude` — Claude Code MCP registration (S2, S3, S5).

Project scope is a file transaction on .mcp.json. User and local scopes go
through the `claude` CLI, which owns ~/.claude.json; a fake runner records argv.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ms_access_mcp import cli, harness_config

CLAUDE = "C:/bin/claude.exe"


class FakeRunner:
    """Record argv, replaying `script` (return codes or exceptions) when it is set."""

    def __init__(self, returncode: int = 0, stderr: str = "", *, script: list = ()) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.script: list = list(script)

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        step = self.script.pop(0) if self.script else self.returncode
        if isinstance(step, BaseException):
            raise step
        return subprocess.CompletedProcess(argv, step, "", self.stderr)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.chdir(project)
    exe = tmp_path / "ms-access-mcp.exe"
    exe.touch()
    runner = FakeRunner()
    monkeypatch.setattr(harness_config, "run_cli", runner)
    monkeypatch.setattr(cli.shutil, "which", lambda name: CLAUDE if name == "claude" else None)
    return {"home": home, "project": project, "exe": exe, "runner": runner}


def _run(*argv: str) -> int:
    with patch.object(sys, "argv", ["ms-access-mcp", "configure", "claude", *argv]):
        return cli.main()


def _entry(exe: Path) -> dict:
    return {"type": "stdio", "command": str(exe.resolve()), "args": ["mcp", "--profile", "core"]}


def _seed_state(env, data: dict) -> Path:
    path = env["home"] / ".claude.json"
    path.write_text(json.dumps(data))
    return path


class TestClaudeProjectScope:
    def test_default_writes_project_mcp_json_without_cli(self, env, monkeypatch, capsys):
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)
        assert _run("--exe-path", str(env["exe"])) == 0
        target = env["project"] / ".mcp.json"
        assert json.loads(target.read_text()) == {"mcpServers": {"ms-access": _entry(env["exe"])}}
        assert env["runner"].calls == []
        assert f"Registered ms-access in {target}" in capsys.readouterr().err

    def test_project_conflict_needs_force(self, env):
        target = env["project"] / ".mcp.json"
        target.write_text(json.dumps({"mcpServers": {"ms-access": {"command": "old"}}}))
        assert _run("--exe-path", str(env["exe"])) == 1
        assert _run("--force", "--exe-path", str(env["exe"])) == 0
        assert json.loads(target.read_text())["mcpServers"]["ms-access"] == _entry(env["exe"])

    def test_project_remove(self, env):
        target = env["project"] / ".mcp.json"
        target.write_text(json.dumps({"mcpServers": {"ms-access": {"command": "a"}, "x": {"command": "b"}}}))
        assert _run("--remove") == 0
        assert json.loads(target.read_text()) == {"mcpServers": {"x": {"command": "b"}}}


class TestClaudeCliScopes:
    @pytest.mark.parametrize(("flag", "scope"), [("--global", "user"), ("--local", "local")])
    def test_register_calls_add_json(self, env, flag, scope, capsys):
        assert _run(flag, "--exe-path", str(env["exe"])) == 0
        [call] = env["runner"].calls
        assert call[:6] == [CLAUDE, "mcp", "add-json", "-s", scope, "ms-access"]
        assert json.loads(call[6]) == _entry(env["exe"])
        assert not (env["project"] / ".mcp.json").exists()
        assert not (env["home"] / ".claude.json").exists()
        assert f"Registered ms-access in Claude Code {scope} scope" in capsys.readouterr().err

    def test_global_and_local_are_mutually_exclusive(self, env):
        with pytest.raises(SystemExit) as exc:
            _run("--global", "--local", "--exe-path", str(env["exe"]))
        assert exc.value.code == 2
        assert env["runner"].calls == []

    def test_identical_user_entry_is_noop(self, env, capsys):
        _seed_state(env, {"mcpServers": {"ms-access": _entry(env["exe"])}})
        assert _run("--global", "--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == []
        assert "already registered" in capsys.readouterr().err

    def test_local_conflict_reads_project_key_and_refuses(self, env, capsys):
        key = env["project"].resolve().as_posix()
        _seed_state(env, {"projects": {key: {"mcpServers": {"ms-access": {"type": "stdio", "command": "old"}}}}})
        assert _run("--local", "--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "conflict" in capsys.readouterr().err

    def test_force_removes_then_adds(self, env):
        _seed_state(env, {"mcpServers": {"ms-access": {"type": "stdio", "command": "old"}}})
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 0
        calls = env["runner"].calls
        assert len(calls) == 2
        assert calls[0] == [CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]
        assert calls[1][:6] == [CLAUDE, "mcp", "add-json", "-s", "user", "ms-access"]

    def test_honours_claude_config_dir(self, env, tmp_path, monkeypatch):
        state_dir = tmp_path / "claude-state"
        state_dir.mkdir()
        (state_dir / ".claude.json").write_text(json.dumps({"mcpServers": {"ms-access": _entry(env["exe"])}}))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(state_dir))
        assert _run("--global", "--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == []

    def test_remove_existing_calls_remove(self, env):
        _seed_state(env, {"mcpServers": {"ms-access": {"command": "a"}}})
        assert _run("--global", "--remove") == 0
        assert env["runner"].calls == [[CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]]

    def test_remove_absent_is_noop(self, env, capsys):
        assert _run("--local", "--remove") == 0
        assert env["runner"].calls == []
        assert "not registered" in capsys.readouterr().err

    def test_missing_claude_cli_exits_3(self, env, monkeypatch, capsys):
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)
        assert _run("--global", "--exe-path", str(env["exe"])) == 3
        assert env["runner"].calls == []
        assert "claude not found on PATH" in capsys.readouterr().err

    def test_cli_failure_exits_1_with_its_message(self, env, capsys):
        env["runner"].returncode = 1
        env["runner"].stderr = "Invalid configuration"
        assert _run("--global", "--exe-path", str(env["exe"])) == 1
        assert "Invalid configuration" in capsys.readouterr().err

    def test_malformed_state_exits_1_without_cli_call(self, env, capsys):
        (env["home"] / ".claude.json").write_text("{oops")
        assert _run("--global", "--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "not valid JSON" in capsys.readouterr().err

    def test_missing_executable_exits_3(self, env, tmp_path):
        assert _run("--global", "--exe-path", str(tmp_path / "nope.exe")) == 3
        assert env["runner"].calls == []


class TestClaudeHarnessCliFailures:
    """S8: a CLI that hangs or cannot be launched is one Error line and exit 1."""

    def test_timeout_exits_1_naming_the_command(self, env, capsys):
        env["runner"].script = [subprocess.TimeoutExpired([CLAUDE, "mcp", "add-json"], 120)]
        assert _run("--global", "--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "claude mcp add-json timed out after 120s" in err
        assert len(env["runner"].calls) == 1
        assert not (env["home"] / ".claude.json").exists()

    def test_oserror_exits_1_naming_the_command(self, env, capsys):
        env["runner"].script = [OSError("cannot execute")]
        assert _run("--local", "--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "cannot run claude mcp add-json: cannot execute" in err
        assert not (env["home"] / ".claude.json").exists()


class TestClaudeForceRestores:
    """S9: a failed --force add restores the previous entry when it can."""

    def _seed_conflict(self, env) -> dict:
        previous = {"type": "stdio", "command": "old.exe", "args": ["mcp"]}
        _seed_state(env, {"otherKey": 1, "mcpServers": {"ms-access": previous}})
        return previous

    def test_failed_add_restores_previous_entry(self, env, capsys):
        previous = self._seed_conflict(env)
        state = env["home"] / ".claude.json"
        before = state.read_bytes()
        env["runner"].script = [0, 1, 0]
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 1
        calls = env["runner"].calls
        assert calls[0] == [CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]
        assert json.loads(calls[1][6]) == _entry(env["exe"])
        assert calls[2][:6] == [CLAUDE, "mcp", "add-json", "-s", "user", "ms-access"]
        assert json.loads(calls[2][6]) == previous
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "the previous ms-access entry was restored" in err
        assert state.read_bytes() == before

    def test_failed_restore_reports_missing_entry(self, env, capsys):
        previous = self._seed_conflict(env)
        env["runner"].script = [0, 1, 1]
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 1
        calls = env["runner"].calls
        assert len(calls) == 3
        assert json.loads(calls[2][6]) == previous
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "could not be restored and is now missing from Claude Code user scope" in err
        assert "was restored" not in err

    def test_restore_failure_keeps_the_restore_detail(self, env, capsys):
        """S13: the restore attempt's own failure detail survives in the message."""
        self._seed_conflict(env)
        env["runner"].stderr = "boom from claude"
        env["runner"].script = [0, 1, 1]
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert (
            "could not be restored and is now missing from Claude Code user scope "
            "(restore attempt: claude mcp add-json failed (exit 1): boom from claude)"
        ) in err

    def test_previous_entry_with_env_is_never_readded(self, env, capsys):
        """S13: an entry holding env never goes back on a command line."""
        previous = {
            "type": "stdio",
            "command": "old.exe",
            "args": ["mcp"],
            "env": {"ACCESS_MCP_TOKEN": "s3cr3t"},
        }
        _seed_state(env, {"mcpServers": {"ms-access": previous}})
        env["runner"].script = [0, 1]
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 1
        calls = env["runner"].calls
        assert len(calls) == 2, f"no restore may run, got: {calls}"
        assert calls[0] == [CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]
        assert json.loads(calls[1][6]) == _entry(env["exe"])
        assert all("s3cr3t" not in " ".join(call) for call in calls)
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "holds environment variables" in err
        assert "was not re-added" in err
        assert "is now missing from Claude Code user scope" in err


class TestClaudeUnreadableState:
    """S10: an unreadable ~/.claude.json exits 1 with no write and no CLI call."""

    @pytest.mark.parametrize("flag", ["--global", "--local"])
    def test_unreadable_state_exits_1(self, env, flag, capsys):
        state = env["home"] / ".claude.json"
        state.mkdir()
        assert _run(flag, "--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "cannot read" in err
        assert ".claude.json" in err
        assert env["runner"].calls == []
        assert state.is_dir()
        assert list(env["home"].glob("*.bak-*")) == []


class TestClaudeNonDictEntry:
    """S11: a non-object existing entry is a differing entry, not a crash."""

    def test_non_dict_entry_conflicts_then_force_replaces(self, env, capsys):
        state = _seed_state(env, {"mcpServers": {"ms-access": "junk"}})
        before = state.read_bytes()
        assert _run("--global", "--exe-path", str(env["exe"])) == 1
        assert "conflict" in capsys.readouterr().err
        assert env["runner"].calls == []
        assert state.read_bytes() == before

        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 0
        calls = env["runner"].calls
        assert calls[0] == [CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]
        assert json.loads(calls[1][6]) == _entry(env["exe"])
        assert state.read_bytes() == before


class TestClaudeLocalProjectKeyCase:
    """S12: on Windows the projects key is matched case-insensitively."""

    def test_windows_matches_key_case_insensitively(self, env, monkeypatch, capsys):
        path = env["project"].resolve().as_posix()
        odd_key = path.upper()
        assert odd_key != path
        _seed_state(env, {"projects": {odd_key: {"mcpServers": {"ms-access": {"type": "stdio", "command": "old"}}}}})
        monkeypatch.setattr(harness_config, "_is_windows", lambda: True)
        assert _run("--local", "--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "conflict" in capsys.readouterr().err

    def test_non_windows_keeps_the_exact_match_only(self, env, monkeypatch, capsys):
        path = env["project"].resolve().as_posix()
        _seed_state(env, {"projects": {path.upper(): {"mcpServers": {"ms-access": {"command": "old"}}}}})
        monkeypatch.setattr(harness_config, "_is_windows", lambda: False)
        assert _run("--local", "--exe-path", str(env["exe"])) == 0
        assert len(env["runner"].calls) == 1
        assert "Registered ms-access in Claude Code local scope" in capsys.readouterr().err


class TestClaudeAllowDirs:
    """S1-S4: --allow-dir becomes the env mapping the server reads, in Claude's own format."""

    def test_project_scope_writes_env(self, env):
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        target = env["project"] / ".mcp.json"
        assert json.loads(target.read_text())["mcpServers"]["ms-access"] == {
            **_entry(env["exe"]),
            "env": {"ACCESS_MCP_ALLOWED_DIRS": str(env["project"].resolve())},
        }

    def test_user_scope_add_json_carries_env(self, env):
        assert _run("--global", "--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        [call] = env["runner"].calls
        assert json.loads(call[6])["env"] == {"ACCESS_MCP_ALLOWED_DIRS": str(env["project"].resolve())}

    def test_two_folders_are_semicolon_joined(self, env):
        first = env["project"] / "data"
        second = env["project"] / "backups"
        first.mkdir()
        second.mkdir()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", "data", "--allow-dir", "backups") == 0
        entry = json.loads((env["project"] / ".mcp.json").read_text())["mcpServers"]["ms-access"]
        assert entry["env"] == {"ACCESS_MCP_ALLOWED_DIRS": f"{first.resolve()};{second.resolve()}"}

    def test_missing_folder_exits_1_without_cli_call(self, env, capsys):
        assert _run("--global", "--exe-path", str(env["exe"]), "--allow-dir", "nope") == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "nope" in err
        assert env["runner"].calls == []

    def test_without_flag_the_entry_has_no_env_key(self, env):
        assert _run("--exe-path", str(env["exe"])) == 0
        entry = json.loads((env["project"] / ".mcp.json").read_text())["mcpServers"]["ms-access"]
        assert "env" not in entry

    def test_differing_folders_conflict_then_force_replaces(self, env, capsys):
        target = env["project"] / ".mcp.json"
        seeded = {**_entry(env["exe"]), "env": {"ACCESS_MCP_ALLOWED_DIRS": "C:/elsewhere"}}
        target.write_text(json.dumps({"mcpServers": {"ms-access": seeded}}))
        before = target.read_bytes()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 1
        assert target.read_bytes() == before
        assert "conflict" in capsys.readouterr().err

        assert _run("--force", "--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        entry = json.loads(target.read_text())["mcpServers"]["ms-access"]
        assert entry["env"] == {"ACCESS_MCP_ALLOWED_DIRS": str(env["project"].resolve())}


class TestClaudeForceRestoreWithAllowedDirsEnv:
    """S6: only env keys other than ACCESS_MCP_ALLOWED_DIRS block the restore."""

    def test_entry_holding_only_allowed_dirs_is_restored(self, env, capsys):
        previous = {
            "type": "stdio",
            "command": "old.exe",
            "args": ["mcp"],
            "env": {"ACCESS_MCP_ALLOWED_DIRS": "C:/data"},
        }
        _seed_state(env, {"mcpServers": {"ms-access": previous}})
        env["runner"].script = [0, 1, 0]
        assert _run("--global", "--force", "--exe-path", str(env["exe"])) == 1
        calls = env["runner"].calls
        assert len(calls) == 3, f"the previous entry must be restored, got: {calls}"
        assert calls[0] == [CLAUDE, "mcp", "remove", "-s", "user", "ms-access"]
        assert json.loads(calls[2][6]) == previous
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "the previous ms-access entry was restored" in err
