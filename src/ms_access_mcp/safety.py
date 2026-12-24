"""Safety paths: corrected path guard (oracle bug fix) and write policy."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def is_path_allowed(
    path: str | Path,
    allowed_dirs: list[Path],
    *,
    must_exist: bool = True,
) -> bool:
    """Return True if *path* is inside one of *allowed_dirs* and safe.

    Fixed oracle bug: per-directory try/except with return True inside the
    loop, and return False only after exhausting all allowed dirs.
    The oracle had `return True` inside the for loop while try/except wrapped
    the whole loop — only the first allowed dir was ever checked.

    Args:
        path: Path to check.
        allowed_dirs: List of allowed directory paths.
        must_exist: If True (default), the path must exist to be allowed.
            If False, only the parent directory must exist and be allowed;
            this is the correct mode for output-file paths that don't exist yet.

    """
    p = Path(path).resolve(strict=False)

    # Reject network paths
    if str(p).startswith("\\\\") or str(p).startswith("//"):
        return False

    # On NTFS "file:stream" is hidden data inside a file, so writing to it would touch an
    # existing file while the path itself looks new. Only the drive may contain a colon.
    if os.name == "nt" and any(":" in part for part in p.parts[1:]):
        return False

    # When must_exist=True (default), require the path to exist.
    # When must_exist=False, require the resolved parent directory to exist
    # and be allowed (allows writing new files inside allowed directories).
    if must_exist:
        if not p.exists():
            return False
        check_path = p
    else:
        # must_exist=False: check parent directory instead
        parent = p.parent
        if not parent.exists():
            return False
        # For the allowed-dirs check, use the resolved parent
        check_path = parent

    for allowed in allowed_dirs:
        try:
            check_path.relative_to(Path(allowed).resolve(strict=False))
            return True  # per-directory try/except — the oracle bug fix
        except ValueError:
            continue
    return False


def allowed_dirs_from_env() -> list[Path]:
    """Read ``ACCESS_MCP_ALLOWED_DIRS`` (semicolon-separated on Windows).

    Returns an empty list when unset or empty. Used by the server lifespan and
    MCP core tools to configure the path guard so MCP clients can open databases
    outside the default location.
    """
    raw = os.environ.get("ACCESS_MCP_ALLOWED_DIRS", "")
    if not raw:
        return []
    sep = ";" if os.name == "nt" else ":"
    return [Path(p).expanduser() for p in raw.split(sep) if p.strip()]


@dataclass
class WritePolicy:
    """Controls whether write operations are permitted."""

    readonly: bool = True

    def allow_write(self) -> bool:
        """Return True if writes are permitted."""
        return not self.readonly

    def require_acknowledgment(self, operation: str, confirm: bool = False) -> str | None:
        """Return an error message if a destructive operation lacks confirmation.

        Returns None if the operation is explicitly acknowledged.
        Destructive operations always require acknowledgment regardless of readonly status.
        """
        if not confirm:
            return f"Operation '{operation}' requires explicit confirmation."
        return None
