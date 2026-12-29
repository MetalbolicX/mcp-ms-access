"""MCP maintenance tools — backup, dev copy, compact/repair, diagnose, trusted locations.

recover_access is intentionally CLI-only; it would damage a multi-user Access
session and is exposed only via the maintenance CLI group. Adding or removing an
Access Trusted Location is CLI-only too: trusting a folder lets any code in files
there run without a prompt, so no MCP agent may widen macro trust.
"""

from __future__ import annotations

import sys
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult

from ..application.maintenance import MaintenanceUseCases
from ..safety import allowed_dirs_from_env
from ._registry import ADDITIVE, DESTRUCTIVE, OVERWRITE, READ_ONLY, ToolRegistry, register_tools
from ._session_registry import registry
from .core import _progress_sink, _result_to_dict, to_mcp_result

__all__ = ["register", "to_mcp_result", "_TOOLS"]


def _new_maintenance(readonly: bool = True, db_path: str | None = None) -> MaintenanceUseCases:
    return registry.track(MaintenanceUseCases(readonly=readonly, db_path=db_path, allowed_dirs=allowed_dirs_from_env()))


def maintenance_backup(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
    ctx: Context | None = None,
) -> CallToolResult:
    """Create a timestamped backup of the database file.

    Args:
        path: Absolute path to the .accdb or .mdb file.
        params: Optional dict with ``retention`` (how many backups of this file to keep).
        confirm: Accepted for the shared confirm gate; a backup is not destructive.
        ctx: Injected by the SDK (never part of the argument schema). Carries the
            request context used for progress notifications.

    Progress (spec S3): progress over the bytes copied and hashed, ``total`` = file size
    in bytes, at most about 20 notifications per file plus a final one, then one
    notification per pruned backup. Nothing is sent when the caller requested no
    progress.
    """
    retention = (params or {}).get("retention")
    uc = _new_maintenance(readonly=True)
    result = uc.backup(path, retention=retention, on_progress=_progress_sink(ctx))
    return to_mcp_result(_result_to_dict(result))


def maintenance_dev_copy_status(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Check whether an active dev copy exists and return its manifest."""
    uc = _new_maintenance(readonly=True)
    result = uc.dev_copy_status()
    return to_mcp_result(_result_to_dict(result))


def maintenance_dev_copy_create(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Create a development copy of the production database."""
    source = (params or {}).get("source")
    uc = _new_maintenance(readonly=True)
    result = uc.create_dev_copy(source=source)
    return to_mcp_result(_result_to_dict(result))


def maintenance_dev_copy_deploy(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Deploy the dev copy over the production database (destructive)."""
    p = params or {}
    dev_path = p.get("dev_path", "")
    target = p.get("target", "")
    uc = _new_maintenance(readonly=False)
    result = uc.deploy_dev_copy(dev_path, target, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def maintenance_compact_repair(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Compact or repair the database safely (destructive).

    The original is copied to a uniquely named work file, which is compacted to
    a second temporary file and checked against the work copy (tables, row
    counts, links, saved queries and format version).  The original is never
    opened by Access or DAO; it is replaced atomically only after a final check
    that it is still not open elsewhere and still has the copied content hash.
    Any failure removes both temporary files and their lock files and leaves
    the original untouched.  Passwords and encryption are preserved.  DAO's
    compact operation rebuilds and repairs in one pass, so all three modes run
    it.
    """
    p = params or {}
    mode = p.get("mode", "compact")
    uc = _new_maintenance(readonly=False, db_path=path)
    result = uc.compact_repair(path, mode, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def maintenance_discard_dev_copy(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Discard the active dev copy without deploying to production.

    Deletes the dev copy file and removes its manifest.
    Does NOT modify the production database.
    """
    uc = _new_maintenance(readonly=False)
    result = uc.discard_dev_copy(confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def maintenance_diagnose_environment(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Run environment diagnostics and return check results.

    With a database ``path`` the result also reports whether that database's
    folder is an Access Trusted Location.
    """
    uc = _new_maintenance(readonly=True)
    result = uc.diagnose_environment(path)
    return to_mcp_result(_result_to_dict(result))


def _trusted_location_registry():
    """Build the registry port trusted-location tools read (patched in tests)."""
    from ..backends.office_registry import WinRegistry

    return WinRegistry()


def _trusted_locations_unavailable() -> str | None:
    """Why trusted-location tools cannot run here, or None on Windows."""
    if sys.platform != "win32":
        return "Trusted Locations are only available on Windows with Microsoft Access"
    return None


def maintenance_trusted_locations_list() -> CallToolResult:
    """List every Access Trusted Location Access honours (read-only)."""
    reason = _trusted_locations_unavailable()
    if reason:
        return to_mcp_result({"success": False, "error": reason})
    from ..application.trusted_locations import list_locations

    return to_mcp_result(_result_to_dict(list_locations(_trusted_location_registry())))


def maintenance_trusted_locations_check(path: str) -> CallToolResult:
    """Report whether *path* (or a file's folder) is a Trusted Location (read-only)."""
    reason = _trusted_locations_unavailable()
    if reason:
        return to_mcp_result({"success": False, "error": reason})
    from ..application.trusted_locations import check_path

    return to_mcp_result(_result_to_dict(check_path(_trusted_location_registry(), path)))


def maintenance_repair_with_access_cli(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Repair via msaccess.exe /compact CLI (Rung 3 recovery).

    Runs ``msaccess.exe /compact`` on a temporary copy of the database, so the
    original is never changed.  Success requires a new, non-empty target file
    that opens.  Access is found in Program Files (including Click-to-Run),
    the App Paths registry entry and PATH.  Confirm gate required.
    """
    uc = _new_maintenance(readonly=False)
    result = uc.repair_with_access_cli(path, confirm=confirm)
    return to_mcp_result(_result_to_dict(result))


def maintenance_salvage_database(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
    ctx: Context | None = None,
) -> CallToolResult:
    """Salvage data from a corrupt .accdb (Rung 4 recovery).

    Renames the corrupt file to ``<name>.corrupt-<timestamp>.accdb``, creates
    a fresh .accdb, then copies tables row-by-row from the corrupt file.
    Per-table errors are recorded; the operation is not aborted on table loss.
    Confirm gate required.

    Progress (spec S4): one notification per table processed, 1-based, ``total`` = number
    of tables, message naming the table. Nothing is sent when the caller requested no
    progress.
    """
    uc = _new_maintenance(readonly=False)
    result = uc.salvage_database(path, confirm=confirm, on_progress=_progress_sink(ctx))
    return to_mcp_result(_result_to_dict(result))


def convert_legacy_database(
    path: str,
    params: dict[str, Any] | None = None,
    confirm: bool = False,
) -> CallToolResult:
    """Convert an Access 95/97 (Jet 3) .mdb file to Jet 4 format.

    Jet 3 files cannot be opened by ACE (the modern Access runtime).  This tool
    uses the 32-bit JRO.JetEngine CompactDatabase via a WOW64 script bridge
    to produce a Jet 4 .mdb that ACE can open.

    Parameters
    ----------
    path:
        Absolute path to the source Jet 3 .mdb file.
    params:
        Optional dict with ``dst`` key — absolute path for the converted file.
        If omitted, the output is written alongside the source as
        ``<name>.jet4.mdb``. An existing file is never replaced.
    """
    from pathlib import Path

    from ..backends.jet3_bridge import convert_jet3_to_jet4
    from ..safety import allowed_dirs_from_env, is_path_allowed

    src = path
    allowed = allowed_dirs_from_env()
    if not is_path_allowed(src, allowed):
        return to_mcp_result({"success": False, "error": f"Source path not allowed: {src}"})

    p = params or {}
    dst_param = p.get("dst")
    if dst_param:
        dst = dst_param
    else:
        src_path = Path(src)
        dst = str(src_path.with_name(src_path.stem + ".jet4.mdb"))

    if not is_path_allowed(dst, allowed, must_exist=False):
        return to_mcp_result({"success": False, "error": f"Destination path not allowed: {dst}"})
    if Path(dst).exists():
        return to_mcp_result({"success": False, "error": f"Destination already exists: {dst}"})

    result = convert_jet3_to_jet4(src, dst)
    return to_mcp_result(_result_to_dict(result))


_TOOLS: ToolRegistry = {
    "maintenance_backup": (
        maintenance_backup,
        "Create a timestamped backup of the database file.",
        DESTRUCTIVE,
    ),
    "maintenance_dev_copy_status": (
        maintenance_dev_copy_status,
        "Check whether an active dev copy exists and return its manifest.",
        READ_ONLY,
    ),
    "maintenance_dev_copy_create": (
        maintenance_dev_copy_create,
        "Create a development copy of the production database.",
        ADDITIVE,
    ),
    "maintenance_dev_copy_deploy": (
        maintenance_dev_copy_deploy,
        "Deploy the dev copy over the production database (destructive).",
        DESTRUCTIVE,
    ),
    "maintenance_discard_dev_copy": (
        maintenance_discard_dev_copy,
        "Discard the active dev copy without deploying to production.",
        DESTRUCTIVE,
    ),
    "maintenance_compact_repair": (
        maintenance_compact_repair,
        "Compact or repair a database safely: compacts a work copy, verifies it, then atomically replaces the original (destructive).",
        DESTRUCTIVE,
    ),
    "maintenance_diagnose_environment": (
        maintenance_diagnose_environment,
        "Run environment diagnostics and return check results.",
        READ_ONLY,
    ),
    "maintenance_trusted_locations_list": (
        maintenance_trusted_locations_list,
        "List every Access Trusted Location Access honours (read-only).",
        READ_ONLY,
    ),
    "maintenance_trusted_locations_check": (
        maintenance_trusted_locations_check,
        "Report whether a folder (or a file's folder) is an Access Trusted Location (read-only).",
        READ_ONLY,
    ),
    "maintenance_repair_with_access_cli": (
        maintenance_repair_with_access_cli,
        "Repair a temporary copy with msaccess.exe /compact, verify the new target opens and leave the original unchanged (confirm required).",
        # Writes a uniquely named temp target; the original is never changed.
        OVERWRITE,
    ),
    "maintenance_salvage_database": (
        maintenance_salvage_database,
        "Salvage data from a corrupt .accdb by copying tables to a fresh DB (Rung 4, confirm required).",
        DESTRUCTIVE,
    ),
    "convert_legacy_database": (
        convert_legacy_database,
        "Convert an Access 95/97 (Jet 3) .mdb to Jet 4 format via 32-bit JRO bridge.",
        # Never replaces a file (checked here, and JRO refuses too); the label stays conservative.
        OVERWRITE,
    ),
}


def register(mcp: MCPServer) -> None:
    """Register all maintenance tools with the MCPServer instance."""
    register_tools(mcp, _TOOLS)
