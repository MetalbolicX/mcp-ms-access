"""harness_config — register the ms-access server with other agent harnesses.

opencode keeps its own module (opencode_config). This module covers harnesses
that share the common ``mcpServers`` JSON shape (Pi, Claude Code project scope)
and reuses opencode_config's backup + atomic-write primitives for them.

Results carry a status token in ``message`` so the CLI owns the wording:
"registered", "unchanged", "removed", "absent".
"""

from __future__ import annotations

import json
import os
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
