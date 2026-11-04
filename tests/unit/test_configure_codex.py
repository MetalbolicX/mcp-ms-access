"""Tests for `configure codex` — Codex MCP registration (S4, S5).

Codex owns $CODEX_HOME/config.toml, so the entry is read read-only with
tomllib and every change goes through `codex mcp add|remove`. A fake runner
records argv; `codex` is never required to be installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ms_access_mcp import cli, harness_config

CODEX = "C:/bin/codex.exe"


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
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.chdir(project)
    exe = tmp_path / "ms-access-mcp.exe"
    exe.touch()
    runner = FakeRunner()
    monkeypatch.setattr(harness_config, "run_cli", runner)
    monkeypatch.setattr(cli.shutil, "which", lambda name: CODEX if name == "codex" else None)
    return {"home": home, "project": project, "exe": exe, "runner": runner}


def _run(*argv: str) -> int:
    with patch.object(sys, "argv", ["ms-access-mcp", "configure", "codex", *argv]):
        return cli.main()


def _command(exe: Path) -> str:
    return str(exe.resolve())


def _toml_entry(exe: Path) -> str:
    """The TOML that `codex mcp add ms-access -- <exe> mcp --profile core` produces."""
    return (
        "[mcp_servers.ms-access]\n"
        f"command = {json.dumps(_command(exe))}\n"
        f'args = {json.dumps(["mcp", "--profile", "core"])}\n'
    )


def _seed_config(env, text: str) -> Path:
    path = env["home"] / ".codex" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _add_argv(exe: Path) -> list[str]:
    return [CODEX, "mcp", "add", "ms-access", "--", _command(exe), "mcp", "--profile", "core"]


def _remove_argv() -> list[str]:
    return [CODEX, "mcp", "remove", "ms-access"]


class TestCodexRegister:
    def test_register_calls_codex_mcp_add_and_writes_no_file(self, env, capsys):
        assert _run("--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == [_add_argv(env["exe"])]
        assert not (env["home"] / ".codex" / "config.toml").exists()
        assert "Registered ms-access in Codex user config" in capsys.readouterr().err

    def test_identical_entry_is_noop(self, env, capsys):
        _seed_config(env, _toml_entry(env["exe"]))
        assert _run("--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == []
        assert "already registered" in capsys.readouterr().err

    def test_differing_entry_conflicts_without_force(self, env, capsys):
        _seed_config(env, '[mcp_servers.ms-access]\ncommand = "old"\nargs = []\n')
        assert _run("--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "conflict" in capsys.readouterr().err

    def test_force_replaces_in_place_with_a_single_add(self, env, capsys):
        """S9: `codex mcp add` replaces an existing name, so --force never removes first."""
        config = _seed_config(env, '[mcp_servers.ms-access]\ncommand = "old"\nargs = []\n')
        before = config.read_bytes()
        assert _run("--force", "--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == [_add_argv(env["exe"])]
        assert "Registered ms-access in Codex user config" in capsys.readouterr().err
        assert config.read_bytes() == before

    def test_honours_codex_home(self, env, tmp_path, monkeypatch, capsys):
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(_toml_entry(env["exe"]))
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        assert _run("--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == []
        assert "already registered" in capsys.readouterr().err

    def test_cli_failure_exits_1_with_its_message(self, env, capsys):
        env["runner"].returncode = 1
        env["runner"].stderr = "error: failed to write config"
        assert _run("--exe-path", str(env["exe"])) == 1
        assert "failed to write config" in capsys.readouterr().err

    def test_malformed_toml_exits_1_without_cli_call(self, env, capsys):
        _seed_config(env, "oops = [\n")
        assert _run("--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "is not valid TOML" in capsys.readouterr().err

    def test_missing_codex_cli_exits_3(self, env, monkeypatch, capsys):
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)
        assert _run("--exe-path", str(env["exe"])) == 3
        assert env["runner"].calls == []
        assert "codex not found on PATH" in capsys.readouterr().err

    def test_missing_executable_exits_3(self, env, tmp_path, capsys):
        assert _run("--exe-path", str(tmp_path / "nope.exe")) == 3
        assert env["runner"].calls == []
        assert "ms-access-mcp executable not found" in capsys.readouterr().err

    def test_non_dict_entry_conflicts_then_force_replaces(self, env, capsys):
        """S11: a non-object [mcp_servers.ms-access] is a differing entry."""
        config = _seed_config(env, '[mcp_servers]\nms-access = "junk"\n')
        before = config.read_bytes()
        assert _run("--exe-path", str(env["exe"])) == 1
        assert env["runner"].calls == []
        assert "conflict" in capsys.readouterr().err
        assert config.read_bytes() == before

        assert _run("--force", "--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == [_add_argv(env["exe"])]
        assert config.read_bytes() == before


class TestCodexHarnessCliFailures:
    """S8: a CLI that hangs or cannot be launched is one Error line and exit 1."""

    def test_timeout_exits_1_naming_the_command(self, env, capsys):
        env["runner"].script = [subprocess.TimeoutExpired([CODEX, "mcp", "add"], 120)]
        assert _run("--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "codex mcp add timed out after 120s" in err
        assert len(env["runner"].calls) == 1
        assert not (env["home"] / ".codex" / "config.toml").exists()

    def test_oserror_exits_1_naming_the_command(self, env, capsys):
        env["runner"].script = [OSError("cannot execute")]
        assert _run("--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "cannot run codex mcp add: cannot execute" in err
        assert not (env["home"] / ".codex" / "config.toml").exists()


class TestCodexUnreadableConfig:
    """S10: an unreadable config.toml exits 1 with no write and no CLI call."""

    def test_unreadable_config_exits_1(self, env, capsys):
        config = env["home"] / ".codex" / "config.toml"
        config.mkdir(parents=True)
        assert _run("--exe-path", str(env["exe"])) == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "cannot read" in err
        assert "config.toml" in err
        assert env["runner"].calls == []
        assert config.is_dir()
        assert list(config.parent.glob("*.bak-*")) == []


class TestCodexRemove:
    def test_remove_existing_calls_remove(self, env, capsys):
        _seed_config(env, _toml_entry(env["exe"]))
        assert _run("--remove") == 0
        assert env["runner"].calls == [_remove_argv()]
        assert "Removed ms-access from Codex user config" in capsys.readouterr().err

    def test_remove_absent_is_noop(self, env, capsys):
        assert _run("--remove") == 0
        assert env["runner"].calls == []
        assert "not registered" in capsys.readouterr().err

    def test_remove_does_not_require_the_server_executable(self, env, tmp_path):
        _seed_config(env, _toml_entry(env["exe"]))
        assert _run("--remove", "--exe-path", str(tmp_path / "nope.exe")) == 0
        assert env["runner"].calls == [_remove_argv()]


def _toml_entry_with_env(exe: Path, value: str) -> str:
    """The TOML that `codex mcp add ... --env ACCESS_MCP_ALLOWED_DIRS=<value> -- ...` produces."""
    return (
        "[mcp_servers.ms-access]\n"
        f"command = {json.dumps(_command(exe))}\n"
        f'args = {json.dumps(["mcp", "--profile", "core"])}\n'
        f'env = {{ ACCESS_MCP_ALLOWED_DIRS = {json.dumps(value)} }}\n'
    )


class TestCodexAllowDirs:
    """S1-S4: --allow-dir travels as --env and is compared through the TOML env table."""

    def test_env_flag_is_inserted_before_the_separator(self, env):
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        assert env["runner"].calls == [
            [
                CODEX,
                "mcp",
                "add",
                "ms-access",
                "--env",
                f"ACCESS_MCP_ALLOWED_DIRS={env['project'].resolve()}",
                "--",
                _command(env["exe"]),
                "mcp",
                "--profile",
                "core",
            ]
        ]

    def test_two_folders_are_semicolon_joined(self, env):
        first = env["project"] / "data"
        second = env["project"] / "backups"
        first.mkdir()
        second.mkdir()
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", "data", "--allow-dir", "backups") == 0
        [call] = env["runner"].calls
        assert call[5] == f"ACCESS_MCP_ALLOWED_DIRS={first.resolve()};{second.resolve()}"

    def test_missing_folder_exits_1_without_cli_call(self, env, capsys):
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", "nope") == 1
        err = capsys.readouterr().err
        assert err.count("Error:") == 1
        assert "nope" in err
        assert env["runner"].calls == []

    def test_without_flag_the_argv_is_unchanged(self, env):
        assert _run("--exe-path", str(env["exe"])) == 0
        assert env["runner"].calls == [_add_argv(env["exe"])]

    def test_identical_env_entry_is_noop(self, env, capsys):
        _seed_config(env, _toml_entry_with_env(env["exe"], str(env["project"].resolve())))
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        assert env["runner"].calls == []
        assert "already registered" in capsys.readouterr().err

    def test_differing_env_entry_conflicts_then_force_replaces(self, env, capsys):
        _seed_config(env, _toml_entry_with_env(env["exe"], "C:/elsewhere"))
        assert _run("--exe-path", str(env["exe"]), "--allow-dir", ".") == 1
        assert env["runner"].calls == []
        assert "conflict" in capsys.readouterr().err

        assert _run("--force", "--exe-path", str(env["exe"]), "--allow-dir", ".") == 0
        [call] = env["runner"].calls
        assert call[4:6] == ["--env", f"ACCESS_MCP_ALLOWED_DIRS={env['project'].resolve()}"]
