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


def server_argv(exe_path: Path, profile: str, *, module_mode: bool) -> tuple[str, list[str]]:
    """Split the launch argv shared with opencode into (command, args)."""
    command = entry_from(exe_path, profile, module_mode=module_mode).command
    return command[0], list(command[1:])


def same_entry(existing: dict, entry: dict) -> bool:
    """Compare only the keys we write, so user additions (exposure, env, ...) do not conflict."""
    return {key: existing.get(key) for key in entry} == entry


def _conflict(target: Path | str) -> Err:
    return Err(message=f"conflict: existing {SERVER_NAME} entry in {target} differs; pass --force to overwrite")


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


# =============================================================================
# mcpServers JSON file transaction
# =============================================================================


def _load_servers_file(target: Path) -> dict | Err:
    try:
        config = load(target)
    except json.JSONDecodeError as exc:
        return Err(message=f"{target.name} is not valid JSON: {exc.msg} at line {exc.lineno} col {exc.colno}")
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


def claude_existing(scope: str, cwd: Path) -> dict | None | Err:
    """Read the current ms-access entry for a Claude Code user/local scope, without writing.

    Local scope lives under projects[<cwd as posix path>], the key Claude Code uses.
    """
    path = claude_state_path()
    state = _load_servers_file(path)
    if isinstance(state, Err):
        return state
    if scope == "local":
        state = state.get("projects", {}).get(cwd.resolve().as_posix(), {})
    return state.get("mcpServers", {}).get(SERVER_NAME)


def codex_config_path() -> Path:
    """Codex keeps MCP servers in $CODEX_HOME/config.toml or ~/.codex/config.toml."""
    codex_home = os.environ.get("CODEX_HOME")
    if codex_home:
        return Path(codex_home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def codex_existing() -> dict | None | Err:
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
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        return None
    entry = servers.get(SERVER_NAME)
    return entry if isinstance(entry, dict) else None


# =============================================================================
# Harness CLI delegation
# =============================================================================


def run_cli(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a harness CLI; argv[0] must already be resolved (no PATHEXT lookup with shell=False)."""
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def _run_checked(argv: list[str]) -> Err | None:
    result = run_cli(argv)
    if result.returncode == 0:
        return None
    detail = (result.stderr or result.stdout or "").strip()
    return Err(message=f"{' '.join(argv[1:4])} failed (exit {result.returncode}): {detail}")


def register_via_cli(
    existing: dict | None,
    entry: dict,
    *,
    force: bool,
    add_argv: list[str],
    remove_argv: list[str],
    where: str,
) -> Result:
    """Apply the conflict rules to a harness-owned config, then add through its CLI.

    With force, the old entry is removed first because some CLIs refuse to add
    over an existing name.
    """
    if existing is not None and same_entry(existing, entry):
        return Ok(message="unchanged")
    if existing is not None and not force:
        return _conflict(where)
    if existing is not None:
        failure = _run_checked(remove_argv)
        if failure is not None:
            return failure
    return _run_checked(add_argv) or Ok(message="registered")


def remove_via_cli(existing: dict | None, remove_argv: list[str]) -> Result:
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
