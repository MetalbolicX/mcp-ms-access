"""harness_config — register the ms-access server with other agent harnesses.

opencode keeps its own module (opencode_config). This module covers harnesses
that share the common ``mcpServers`` JSON shape (Pi, Claude Code project scope)
and reuses opencode_config's backup + atomic-write primitives for them.

Files a harness owns and rewrites itself (Claude Code's ~/.claude.json, Codex's
config.toml) are only read here, for conflict detection; changes go through the
harness's own CLI.

Results carry a status token in ``message`` so the CLI owns the wording:
"registered", "unchanged", "removed", "absent".
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

from .opencode_config import Err, Ok, Result, entry_from, load, write_atomic

SERVER_NAME = "ms-access"
CLI_TIMEOUT_SECONDS = 120

#: Environment variable the server reads to allow database access outside its CWD.
ALLOWED_DIRS_ENV = "ACCESS_MCP_ALLOWED_DIRS"

#: Pi built-ins this server needs enabled in the project that registers it.
PI_BUILTINS = ("mcp", "codemode")


def server_argv(exe_path: Path, profile: str, *, module_mode: bool) -> tuple[str, list[str]]:
    """Split the launch argv shared with opencode into (command, args)."""
    command = entry_from(exe_path, profile, module_mode=module_mode).command
    return command[0], list(command[1:])


def same_entry(existing: object, entry: dict) -> bool:
    """Compare only the keys we write, so user additions (exposure, env, ...) do not conflict.

    An existing value that is not an object can never match, so it counts as a
    differing entry: a conflict without --force, replaced with it.
    """
    if not isinstance(existing, dict):
        return False
    return {key: existing.get(key) for key in entry} == entry


def _conflict(target: Path | str) -> Err:
    return Err(message=f"conflict: existing {SERVER_NAME} entry in {target} differs; pass --force to overwrite")


def _read_error(path: Path, exc: OSError) -> Err:
    """Name the unreadable harness config; nothing is written and no CLI runs."""
    return Err(message=f"cannot read {path}: {exc.strerror or exc}")


# =============================================================================
# Target resolution
# =============================================================================


def pi_target(global_scope: bool, cwd: Path) -> Path:
    """Pi reads ~/.pi/agent/mcp.json (or $PI_CODING_AGENT_DIR/mcp.json) and .pi/mcp.json."""
    if not global_scope:
        return cwd / ".pi" / "mcp.json"
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR")
    if agent_dir:
        return Path(agent_dir).expanduser() / "mcp.json"
    return Path.home() / ".pi" / "agent" / "mcp.json"


def pi_settings_target(cwd: Path) -> Path:
    """Pi reads project settings from .pi/settings.json in the project directory."""
    return cwd / ".pi" / "settings.json"


def _pi_extensions(extensions: list) -> list:
    """Drop the negative built-in overrides, then append the missing positive ones."""
    disabled = {f"-builtin:{name}" for name in PI_BUILTINS}
    enabled = [f"+builtin:{name}" for name in PI_BUILTINS]
    kept = [item for item in extensions if item not in disabled]
    return kept + [item for item in enabled if item not in kept]


def enable_pi_builtins(target: Path) -> Result:
    """Ensure the project settings enable the Pi built-ins in PI_BUILTINS.

    A ``-builtin:<name>`` entry in project settings overrides the user setting,
    so a project whose global config disables MCP needs the ``+`` entries here.
    Other keys and entries are preserved; an already-enabled file is not
    written, and a malformed one is a read error naming it.
    """
    existed = target.exists()
    try:
        config = load(target)
    except json.JSONDecodeError as exc:
        return Err(message=f"{target} is not valid JSON: {exc.msg} at line {exc.lineno} col {exc.colno}")
    except OSError as exc:
        return _read_error(target, exc)
    if not isinstance(config, dict):
        return Err(message=f"{target.name} has no usable settings object")
    extensions = config.get("extensions", [])
    if not isinstance(extensions, list):
        return Err(message=f"{target.name} has no usable extensions list")

    new_extensions = _pi_extensions(extensions)
    if new_extensions == extensions:
        return Ok(message="unchanged")
    new_config = {**config, "extensions": new_extensions}
    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(target, new_config, backup=existed)
    return Ok(message="enabled")


def env_blocks_restore(existing: object) -> bool:
    """Whether a previous entry's env must not be passed back on a command line.

    ALLOWED_DIRS_ENV holds folder paths, not secrets, so an entry whose env holds
    only that key is safe to re-add (S6 of per-project-configure).
    """
    if not isinstance(existing, dict):
        return False
    env = existing.get("env")
    if not isinstance(env, dict):
        return bool(env)
    return any(key != ALLOWED_DIRS_ENV for key in env)


# =============================================================================
# mcpServers JSON file transaction
# =============================================================================


def _load_servers_file(target: Path) -> dict | Err:
    try:
        config = load(target)
    except json.JSONDecodeError as exc:
        return Err(message=f"{target.name} is not valid JSON: {exc.msg} at line {exc.lineno} col {exc.colno}")
    except OSError as exc:
        return _read_error(target, exc)
    if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
        return Err(message=f"{target.name} has no usable mcpServers object")
    return config


def register_json(target: Path, entry: dict, *, force: bool = False) -> Result:
    """Merge mcpServers.ms-access into target, backing up and replacing atomically.

    An identical entry is a no-op; a differing one is refused unless force.
    """
    existed = target.exists()
    config = _load_servers_file(target)
    if isinstance(config, Err):
        return config

    existing = config.get("mcpServers", {}).get(SERVER_NAME)
    if existing is not None and same_entry(existing, entry):
        return Ok(message="unchanged")
    if existing is not None and not force:
        return _conflict(target)

    new_config = json.loads(json.dumps(config))
    new_config.setdefault("mcpServers", {})[SERVER_NAME] = entry
    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(target, new_config, backup=existed)
    return Ok(message="registered")


def claude_state_path() -> Path:
    """Claude Code keeps user and local scope servers in $CLAUDE_CONFIG_DIR/.claude.json or ~/.claude.json."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        return Path(config_dir).expanduser() / ".claude.json"
    return Path.home() / ".claude.json"


def _is_windows() -> bool:
    """Seam for the Windows-only case-insensitive projects lookup (S12)."""
    return os.name == "nt"


def project_key(projects: dict, posix_path: str, *, case_insensitive: bool) -> str | None:
    """Return the ``projects`` key that holds posix_path, or None.

    Claude Code keys local scope by the project directory as a posix path. An
    exact match wins; on Windows the drive-letter case can differ between the
    two writers, so the fallback compares casefolded paths.
    """
    if posix_path in projects:
        return posix_path
    if not case_insensitive:
        return None
    folded = posix_path.casefold()
    return next((key for key in projects if isinstance(key, str) and key.casefold() == folded), None)


def claude_existing(scope: str, cwd: Path) -> object | Err:
    """Read the current ms-access entry for a Claude Code user/local scope, without writing.

    Local scope lives under projects[<cwd as posix path>], the key Claude Code uses.
    """
    path = claude_state_path()
    state = _load_servers_file(path)
    if isinstance(state, Err):
        return state
    servers: object = state.get("mcpServers")
    if scope == "local":
        projects = state.get("projects")
        key = (
            project_key(projects, cwd.resolve().as_posix(), case_insensitive=_is_windows())
            if isinstance(projects, dict)
            else None
        )
        project = projects.get(key) if isinstance(projects, dict) and key is not None else None
        servers = project.get("mcpServers") if isinstance(project, dict) else None
    return servers.get(SERVER_NAME) if isinstance(servers, dict) else None


def codex_config_path() -> Path:
    """Codex keeps MCP servers in $CODEX_HOME/config.toml or ~/.codex/config.toml."""
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def codex_existing() -> object | Err:
    """Read [mcp_servers.ms-access] from the Codex user config, without writing.

    Codex owns the file and rewrites it while running, so it is never modified here.
    """
    path = codex_config_path()
    if not path.exists():
        return None
    try:
        with path.open("rb") as handle:
            config = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        return Err(message=f"{path.name} is not valid TOML: {exc}")
    except OSError as exc:
        return _read_error(path, exc)
    servers = config.get("mcp_servers")
    return servers.get(SERVER_NAME) if isinstance(servers, dict) else None


# =============================================================================
# Harness CLI delegation
# =============================================================================


def run_cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a harness CLI; argv[0] must already be resolved (no PATHEXT lookup with shell=False)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=CLI_TIMEOUT_SECONDS)


def _describe_command(argv: list[str]) -> str:
    """Name a harness command by program and subcommand, not by JSON-laden arguments."""
    return " ".join([Path(argv[0]).stem, *argv[1:3]])


def _run_checked(argv: list[str]) -> Err | None:
    command = _describe_command(argv)
    try:
        result = run_cli(argv)
    except subprocess.TimeoutExpired as exc:
        return Err(message=f"{command} timed out after {(exc.timeout or CLI_TIMEOUT_SECONDS):g}s")
    except OSError as exc:
        return Err(message=f"cannot run {command}: {exc.strerror or exc}")
    if result.returncode == 0:
        return None
    detail = (result.stderr or result.stdout or "").strip()
    return Err(message=f"{command} failed (exit {result.returncode}): {detail}")


def register_via_cli(
    existing: object,
    entry: dict,
    *,
    force: bool,
    add_argv: list[str],
    where: str,
    remove_argv: list[str] | None = None,
    restore_argv: list[str] | None = None,
    restore_note: str | None = None,
) -> Result:
    """Apply the conflict rules to a harness-owned config, then add through its CLI.

    ``remove_argv`` is for CLIs that refuse to add over an existing name (Claude
    Code); Codex replaces in place and passes None. When a forced add fails after
    an actual removal, ``restore_argv`` re-adds the previous entry so the user is
    not left without one; ``restore_note`` explains why no restore is attempted
    (for example an entry holding environment variables, which must not travel
    on a command line), and the message keeps the restore attempt's own detail.
    """
    if existing is not None and same_entry(existing, entry):
        return Ok(message="unchanged")
    if existing is not None and not force:
        return _conflict(where)
    removed = False
    if existing is not None and remove_argv is not None:
        failure = _run_checked(remove_argv)
        if failure is not None:
            return failure
        removed = True
    failure = _run_checked(add_argv)
    if failure is None:
        return Ok(message="registered")
    if not removed:
        return failure
    if restore_argv is None:
        if restore_note is None:
            return failure
        return Err(
            message=f"{failure.message}; the previous {SERVER_NAME} entry {restore_note} "
            f"and is now missing from {where}"
        )
    restore_failure = _run_checked(restore_argv)
    if restore_failure is None:
        return Err(message=f"{failure.message}; the previous {SERVER_NAME} entry was restored")
    return Err(
        message=f"{failure.message}; the previous {SERVER_NAME} entry could not be restored "
        f"and is now missing from {where} (restore attempt: {restore_failure.message})"
    )


def remove_via_cli(existing: object, remove_argv: list[str]) -> Result:
    """Remove through the harness CLI; an absent entry is a no-op."""
    if existing is None:
        return Ok(message="absent")
    return _run_checked(remove_argv) or Ok(message="removed")


def remove_json(target: Path) -> Result:
    """Delete only mcpServers.ms-access from target; absent file or entry is a no-op."""
    if not target.exists():
        return Ok(message="absent")
    config = _load_servers_file(target)
    if isinstance(config, Err):
        return config
    if SERVER_NAME not in config.get("mcpServers", {}):
        return Ok(message="absent")

    new_config = json.loads(json.dumps(config))
    del new_config["mcpServers"][SERVER_NAME]
    write_atomic(target, new_config, backup=True)
    return Ok(message="removed")
