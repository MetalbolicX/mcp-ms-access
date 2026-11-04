"""Access Trusted Locations: list, check, add and remove (odd/tasks/trusted-locations.md).

``list`` and ``check`` are read-only and exposed to MCP; ``add`` and ``remove`` are
reached only from the CLI, because trusting a folder lets any code in files there run
without a prompt.
"""

from __future__ import annotations

from ..backends.office_registry import RegistryPort
from ..errors import Err, Ok, err, ok

__all__ = ["OFFICE_VERSIONS", "detect_office_version"]

OFFICE_VERSIONS = ("16.0", "15.0", "14.0")


def detect_office_version(registry: RegistryPort) -> Ok | Err:
    """Return the first Office version whose HKCU Access key exists."""
    for version in OFFICE_VERSIONS:
        if registry.subkeys("HKCU", f"Software\\Microsoft\\Office\\{version}\\Access") is not None:
            return ok(data=version)
    return err(
        "Microsoft Access settings not found: no HKCU\\Software\\Microsoft\\Office\\<ver>\\Access "
        f"key for {', '.join(OFFICE_VERSIONS)}"
    )
