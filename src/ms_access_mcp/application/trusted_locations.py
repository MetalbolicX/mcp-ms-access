"""Access Trusted Locations: list, check, add and remove (odd/tasks/trusted-locations.md).

``list`` and ``check`` are read-only and exposed to MCP; ``add`` and ``remove`` are
reached only from the CLI, because trusting a folder lets any code in files there run
without a prompt.
"""

from __future__ import annotations

import ntpath
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..backends.office_registry import RegistryPort
from ..errors import Err, Ok, err, ok

__all__ = ["OFFICE_VERSIONS", "check_path", "detect_office_version", "list_locations"]

OFFICE_VERSIONS = ("16.0", "15.0", "14.0")

_SECURITY = "Access\\Security\\Trusted Locations"


def detect_office_version(registry: RegistryPort) -> Ok | Err:
    """Return the first Office version whose HKCU Access key exists."""
    for version in OFFICE_VERSIONS:
        if registry.subkeys("HKCU", f"Software\\Microsoft\\Office\\{version}\\Access") is not None:
            return ok(data=version)
    return err(
        "Microsoft Access settings not found: no HKCU\\Software\\Microsoft\\Office\\<ver>\\Access "
        f"key for {', '.join(OFFICE_VERSIONS)}"
    )


def user_key(version: str) -> str:
    """HKCU key that holds the user's own Trusted Locations."""
    return f"Software\\Microsoft\\Office\\{version}\\{_SECURITY}"


def _sources(version: str) -> list[tuple[str, str, str]]:
    """(label, hive, key) for every place Access reads Trusted Locations from."""
    user = user_key(version)
    policy = f"Software\\Policies\\Microsoft\\Office\\{version}\\{_SECURITY}"
    return [("HKCU", "HKCU", user), ("HKLM", "HKLM", user), ("HKCU-policy", "HKCU", policy), ("HKLM-policy", "HKLM", policy)]


def _flag(values: dict[str, str | int] | None, name: str) -> bool | None:
    if not values or name not in values:
        return None
    return bool(values[name])


def _read(registry: RegistryPort, version: str) -> dict[str, Any]:
    locations: list[dict[str, Any]] = []
    allow_network = False
    disabled = False
    for label, hive, key in _sources(version):
        root_values = registry.values(hive, key)
        if label.endswith("-policy"):
            disabled = disabled or bool(_flag(root_values, "AllLocationsDisabled"))
        network = _flag(root_values, "AllowNetworkLocations")
        if network is not None:
            allow_network = network if label.endswith("-policy") else (allow_network or network)
        for name in registry.subkeys(hive, key) or []:
            values = registry.values(hive, f"{key}\\{name}") or {}
            if not isinstance(values.get("Path"), str):
                continue
            locations.append({
                "hive": label,
                "key": name,
                "path": os.path.expandvars(str(values["Path"])),
                "allow_subfolders": bool(values.get("AllowSubfolders", 0)),
                "description": str(values.get("Description", "")),
                "date": str(values.get("Date", "")),
            })
    if disabled:
        locations = [loc for loc in locations if loc["hive"] != "HKCU"]
    return {
        "office_version": version,
        "allow_network_locations": allow_network,
        "user_locations_disabled": disabled,
        "locations": locations,
    }


def list_locations(registry: RegistryPort) -> Ok | Err:
    """List every Trusted Location Access honours, plus the network and policy flags."""
    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version
    return ok(data=_read(registry, version.data))


def _windows_long_path(value: str) -> str:
    """Expand 8.3 short names; unchanged off Windows or for paths that do not exist."""
    if sys.platform != "win32":
        return value
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetLongPathNameW(value, buffer, len(buffer))
    return buffer.value if 0 < length < len(buffer) else value


def normalize(value: str, long_path: Callable[[str], str] = _windows_long_path) -> str:
    """Comparison key for a folder: long names, no trailing separator, case-folded."""
    expanded = ntpath.normpath(long_path(os.path.expandvars(value)))
    return ntpath.normcase(expanded).rstrip("\\")


def _folder_of(path: str) -> str:
    return str(Path(path).parent) if Path(path).is_file() else path


def _matches(target: str, location: dict[str, Any], long_path: Callable[[str], str]) -> bool:
    base = normalize(location["path"], long_path)
    return target == base or (location["allow_subfolders"] and target.startswith(base + "\\"))


def check_path(
    registry: RegistryPort,
    path: str,
    *,
    long_path: Callable[[str], str] = _windows_long_path,
) -> Ok | Err:
    """Report whether *path* (or a file's folder) is inside a Trusted Location."""
    version = detect_office_version(registry)
    if isinstance(version, Err):
        return version
    state = _read(registry, version.data)
    folder = _folder_of(path)
    target = normalize(folder, long_path)
    match = None
    for location in state["locations"]:
        if location["path"].startswith("\\\\") and not state["allow_network_locations"]:
            continue
        if _matches(target, location, long_path):
            match = location
            break
    return ok(data={
        "path": folder,
        "is_trusted": match is not None,
        "match": match,
        "user_locations_disabled": state["user_locations_disabled"],
    })
