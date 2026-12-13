"""Maintenance use cases — backup, dev copy, compact/repair, diagnose, recover.

Constructor-injected backends, immutable result envelopes.
All destructive ops gated via safety.require_acknowledgment + write policy.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..errors import Err, Ok, Result, operation_error
from ..errors import err as _err
from ..errors import ok as _ok
from ..safety import WritePolicy, is_path_allowed
from ._adapter_lifecycle import AdapterLifecycle
from .protocols import MaintenanceAdapterProtocol

__all__ = ["MaintenanceProgress", "MaintenanceUseCases", "kill_access_processes"]

#: A layer-agnostic progress sink: ``(progress, total, message)``. ``total`` is ``None``
#: when the operation cannot know it before the loop starts (spec S1).
MaintenanceProgress = Callable[[int, int | None, str], None]

#: S3: ``maintenance_backup`` reports at most this many notifications while copying/hashing
#: one file, plus one for the final byte count.
_BACKUP_PROGRESS_STEPS = 20


def kill_access_processes(*, timeout: int = 30) -> tuple[list[str], list[str]]:
    """Enumerate MSACCESS.EXE PIDs via tasklist and kill each by PID.

    Never emits /IM. Returns (killed_pids, errors). Skips the kill entirely
    when enumeration yields no PIDs, including enumeration failure.
    """
    pids: list[str] = []
    errors: list[str] = []

    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq MSACCESS.EXE", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        lines = result.stdout.strip().splitlines()
        for line in lines:
            if "MSACCESS.EXE" in line:
                parts = line.split(",")
                if len(parts) >= 2:
                    pids.append(parts[1].strip('"'))
    except Exception as e:
        errors.append(f"Failed to list Access processes: {e}")

    if not pids:
        return pids, errors

    try:
        subprocess.run(
            ["taskkill", "/F"]
            + [arg for pid in pids for arg in ("/PID", pid)],
            check=False,
            capture_output=True,
            timeout=timeout,
        )
    except Exception as e:
        errors.append(f"Failed to kill Access processes: {e}")

    return pids, errors


class MaintenanceUseCases(AdapterLifecycle[MaintenanceAdapterProtocol]):
    """Constructor-injected maintenance operations.

    No globals, no container. Each instance holds a reference to the
    active backend adapter and write policy.
    """

    _backend = "auto"
    _capabilities_name = "MAINTENANCE_CAPS"

    DEFAULT_RETENTION = 5

    def __init__(
        self,
        adapter: MaintenanceAdapterProtocol | None = None,
        readonly: bool = True,
        db_path: str | None = None,
        allowed_dirs: list[Path] | None = None,
    ) -> None:
        self._adapter = adapter
        self._policy = WritePolicy(readonly=readonly)
        self._db_path = db_path
        self._allowed_dirs = allowed_dirs or []

    def _confirm_gate(self, op: str, confirm: bool) -> Err | None:
        if ack := self._policy.require_acknowledgment(op, confirm):
            return _err(ack)
        return None

    def _call_adapter(self, fn: Any, *args: Any, **kwargs: Any) -> Ok | Err:
        if err := self._ensure_adapter():
            return err
        try:
            result = fn(*args, **kwargs)
            return _ok(data=result)
        except Exception as e:
            return operation_error(e)

    def _is_disposable_path(self, path: str) -> bool:
        temp_dir = tempfile.gettempdir()
        if str(path).startswith(temp_dir):
            return True
        disposable_marker = Path(temp_dir) / "ms_access_disposable"
        if disposable_marker.exists():
            marker_dir = str(disposable_marker.parent)
            if str(path).startswith(marker_dir):
                return True
        return False

    def _preflight_backup(self, path: str) -> Ok | Err:
        if not Path(path).exists():
            return _err(f"Cannot backup {path}: source not found")

        backup_dir = Path(tempfile.gettempdir()) / "ms_access_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        basename = Path(path).name
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        backup_file = backup_dir / f"{timestamp}_{basename}"

        try:
            shutil.copy2(path, backup_file)
        except Exception as e:
            return operation_error(e, label=f"Cannot backup {path}")

        sha256 = hashlib.sha256()
        with backup_file.open("rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)  # type: ignore[arg-type]

        manifest = {
            "source_path": path,
            "backup_path": str(backup_file),
            "sha256": sha256.hexdigest(),
            "size_bytes": backup_file.stat().st_size,
            "created_at": datetime.now(UTC).isoformat(),
            "kind": "backup",
        }
        manifest_path = Path(f"{backup_file}.manifest.json")
        with manifest_path.open("w") as f:
            json.dump(manifest, f, indent=2)

        return _ok(data={"backup_path": str(backup_file), "manifest_path": str(manifest_path)})

    # -------------------------------------------------------------------------
    # Public Use Cases
    # -------------------------------------------------------------------------

    def backup(
        self,
        path: str,
        *,
        retention: int | None = None,
        on_progress: MaintenanceProgress | None = None,
    ) -> Result:
        """Copy *path* into the backup folder, manifest it, then apply retention.

        Args:
            path: Source database file.
            retention: How many backups of this file to keep (default ``DEFAULT_RETENTION``).
            on_progress: Optional ``(progress, total, message)`` sink (spec S3). While the
                backup bytes are copied and hashed it reports ``total`` = file size in
                bytes at most about 20 times plus once for the final size; the per-file
                copy itself is one ``shutil.copy2`` call, so the bytes are followed
                through the hash pass over the same file. Each pruned backup then
                reports once, numbered on the same monotonic scale (``size + pruned``).

        Returns:
            ``Ok`` with the backup/manifest paths, the manifest and the retention counts.
        """
        if not Path(path).exists():
            return _err(f"Source not found: {path}")
        if not is_path_allowed(path, self._allowed_dirs):
            return _err(f"Source path not allowed: {path}")

        backup_dir = Path(tempfile.gettempdir()) / "ms_access_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        basename = Path(path).name
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        backup_file = backup_dir / f"{timestamp}_{basename}"

        try:
            shutil.copy2(path, backup_file)
        except Exception as e:
            return operation_error(e, label=f"Cannot backup {path}")

        sha256 = hashlib.sha256()
        size_bytes = backup_file.stat().st_size
        report_bytes = on_progress if size_bytes > 0 else None
        # At most about ``_BACKUP_PROGRESS_STEPS`` notifications over the file, plus final.
        byte_step = -(-size_bytes // _BACKUP_PROGRESS_STEPS) if report_bytes is not None else 0
        next_mark = byte_step
        hashed_bytes = 0
        with backup_file.open("rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)  # type: ignore[arg-type]
                if report_bytes is None:
                    continue
                hashed_bytes += len(chunk)  # type: ignore[arg-type]
                if hashed_bytes >= next_mark and hashed_bytes < size_bytes:
                    while next_mark <= hashed_bytes:
                        next_mark += byte_step
                    report_bytes(hashed_bytes, size_bytes, f"Backed up {hashed_bytes} of {size_bytes} bytes")
        if report_bytes is not None:
            # The final count is its own notification and never repeats a mid-file one.
            report_bytes(size_bytes, size_bytes, f"Backed up {size_bytes} of {size_bytes} bytes")

        manifest = {
            "source_path": path,
            "backup_path": str(backup_file),
            "sha256": sha256.hexdigest(),
            "size_bytes": backup_file.stat().st_size,
            "created_at": datetime.now(UTC).isoformat(),
            "kind": "backup",
        }
        manifest_path = Path(f"{backup_file}.manifest.json")
        with manifest_path.open("w") as f:
            json.dump(manifest, f, indent=2)

        retention_count = retention or self.DEFAULT_RETENTION
        existing_backups = list(backup_dir.glob(f"*_{basename}"))
        existing_with_manifest = [
            bp for bp in existing_backups
            if Path(f"{bp}.manifest.json").exists()
        ]
        existing_with_manifest.sort(key=lambda p: Path(p).stat().st_mtime, reverse=True)

        kept = len(existing_with_manifest)
        pruned = 0
        if len(existing_with_manifest) > retention_count:
            to_remove = existing_with_manifest[retention_count:]
            prune_total = len(to_remove)
            for old_backup in to_remove:
                try:
                    Path(old_backup).unlink()
                    manifest_to_remove = Path(f"{old_backup}.manifest.json")
                    if manifest_to_remove.exists():
                        manifest_to_remove.unlink()
                    pruned += 1
                    if on_progress is not None:
                        # Same monotonic scale as the byte phase: the file size is the base
                        # and the prune count extends the total (spec S3/S1).
                        on_progress(
                            size_bytes + pruned,
                            size_bytes + prune_total,
                            f"Pruned backup {Path(old_backup).name} ({pruned}/{prune_total})",
                        )
                except Exception:
                    pass
            kept = retention_count

        return _ok(
            data={
                "backup_path": str(backup_file),
                "manifest_path": str(manifest_path),
                "manifest": manifest,
                "kept": kept,
                "pruned": pruned,
            }
        )

    def create_dev_copy(self, source: str | None = None) -> Result:
        if source is None:
            if self._db_path is None:
                return _err(
                    "No source path provided and not connected to a database"
                )
            source = self._db_path

        if not Path(source).exists():
            return _err(f"Source not found: {source}")

        if not is_path_allowed(source, self._allowed_dirs):
            return _err(f"Source path not allowed: {source}")

        dev_dir = Path(tempfile.gettempdir()) / "ms_access_dev"
        dev_dir.mkdir(parents=True, exist_ok=True)

        source_md5 = hashlib.md5(source.encode()).hexdigest()[:8]
        source_path = Path(source)
        name, ext = source_path.stem, source_path.suffix
        dev_name = f"{name}_dev{ext}"
        dev_path = dev_dir / source_md5 / dev_name

        manifest_path = dev_dir / f"{source_md5}.json"

        if manifest_path.exists():
            return _err("Dev copy already active")

        dev_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            shutil.copy2(source, dev_path)
        except Exception as e:
            return operation_error(e, label="Cannot create dev copy")

        manifest = {
            "production_path": source,
            "dev_path": str(dev_path),
            "created_at": datetime.now(UTC).isoformat(),
            "db_size_bytes": dev_path.stat().st_size,
            "deployed_at": None,
        }

        with manifest_path.open("w") as f:
            json.dump(manifest, f, indent=2)

        return _ok(
            data={
                "dev_path": str(dev_path),
                "manifest_path": str(manifest_path),
                "production_path": source,
            }
        )

    def deploy_dev_copy(
        self,
        dev_path: str,
        target: str,
        *,
        confirm: bool,
        preflight_backup: bool = True,
    ) -> Result:
        if err := self._confirm_gate("deploy_dev_copy", confirm):
            return err

        if not is_path_allowed(dev_path, self._allowed_dirs):
            return _err(f"Dev copy path not allowed: {dev_path}")

        bak_path: str | None = None

        if not is_path_allowed(target, self._allowed_dirs, must_exist=False):
            return _err(f"Target path not allowed: {target}")

        if preflight_backup and not self._is_disposable_path(target):
            backup_result = self._preflight_backup(target)
            if isinstance(backup_result, Err):
                return backup_result
            bak_path = backup_result.data.get("backup_path")

        try:
            shutil.copy2(dev_path, target)
        except Exception as e:
            return operation_error(e, label="Cannot deploy dev copy")

        dev_dir = Path(tempfile.gettempdir()) / "ms_access_dev"

        for mf in dev_dir.glob("*.json"):
            try:
                with mf.open() as f:
                    manifest = json.load(f)
                if manifest.get("dev_path") == dev_path:
                    mf.unlink()
                    break
            except Exception:
                continue

        return _ok(
            data={
                "target": target,
                "bak_path": bak_path,
                "deployed_at": datetime.now(UTC).isoformat(),
            }
        )

    def dev_copy_status(self) -> Result:
        dev_dir = Path(tempfile.gettempdir()) / "ms_access_dev"

        manifest_files = list(dev_dir.glob("*.json"))
        if not manifest_files:
            return _ok(data={"active": False})

        for manifest_path in manifest_files:
            try:
                with manifest_path.open() as f:
                    manifest = json.load(f)
                return _ok(data={**manifest, "active": True, "manifest_path": manifest_path})
            except Exception:
                continue

        return _ok(data={"active": False})

    def discard_dev_copy(self, *, confirm: bool = False) -> Result:
        """Discard the active dev copy without deploying to production.

        Deletes the dev copy file and removes its manifest.
        Does NOT modify the production database.
        """
        if err := self._confirm_gate("discard_dev_copy", confirm):
            return err

        dev_dir = Path(tempfile.gettempdir()) / "ms_access_dev"
        manifest_files = list(dev_dir.glob("*.json"))

        if not manifest_files:
            return _err("No active dev copy found")

        for manifest_path in manifest_files:
            try:
                with manifest_path.open() as f:
                    manifest = json.load(f)
                dev_path = manifest.get("dev_path")
                if dev_path and Path(dev_path).exists():
                    Path(dev_path).unlink()
                manifest_path.unlink()
                return _ok(
                    data={
                        "dev_path": dev_path,
                        "manifest_path": str(manifest_path),
                        "discarded_at": datetime.now(UTC).isoformat(),
                    }
                )
            except Exception:
                continue

        return _err("No active dev copy found")

    def compact_repair(
        self,
        path: str,
        mode: Literal["compact", "repair", "compact_and_repair"],
        *,
        confirm: bool,
    ) -> Result:
        if mode not in ("compact", "repair", "compact_and_repair"):
            return _err(
                f"Invalid mode: {mode}; must be one of compact|repair|compact_and_repair"
            )

        if err := self._confirm_gate("compact_repair", confirm):
            return err

        # Disposable paths bypass allowed_dirs guard (they go to temp dir)
        if not self._is_disposable_path(path):
            if not is_path_allowed(path, self._allowed_dirs):
                return _err(f"Database path not allowed: {path}")
            backup_result = self._preflight_backup(path)
            if isinstance(backup_result, Err):
                return backup_result

        if err := self._ensure_adapter():
            return err
        assert self._adapter is not None  # noqa: S101 - _ensure_adapter establishes the application invariant

        try:
            result = self._adapter.compact_repair(path, mode)
            return _ok(
                data={
                    "path": path,
                    "mode": mode,
                    "output_path": None,
                    "stats": result if isinstance(result, dict) else None,
                }
            )
        except Exception as e:
            return operation_error(e)

    def diagnose_environment(self, path: str | None = None) -> Result:
        """Run environment checks, plus the trust state of *path*'s folder when known.

        *path* is optional: without it (and without a constructor ``db_path``) the
        result is exactly the environment check list it always was.
        """
        from .. import doctor

        checks = doctor.run_checks(deep=False)
        payload = [
            {
                "name": c.name,
                "passed": c.passed,
                "message": c.message,
                "details": c.details,
            }
            for c in checks
        ]
        target = path or self._db_path
        if target:
            trusted = doctor.check_trusted_location(str(target))
            payload.append({
                "name": trusted.name,
                "passed": trusted.passed,
                "message": trusted.message,
                "details": trusted.details,
            })
        return _ok(data=payload)

    def recover_access(self, *, confirm: bool) -> Result:
        if err := self._confirm_gate("recover_access", confirm):
            return err

        if sys.platform != "win32":
            return _err("recover_access is only available on Windows")

        killed_pids, errors = kill_access_processes()

        reconnected = False
        if err := self._ensure_adapter():
            return err
        assert self._adapter is not None  # noqa: S101 - _ensure_adapter establishes the application invariant
        if hasattr(self._adapter, "recover"):
            try:
                reconnected = self._adapter.recover()
            except Exception as e:
                errors.append(f"Adapter recover failed: {e}")

        return _ok(
            data={
                "killed_pids": killed_pids,
                "reconnected": reconnected,
                "errors": errors if errors else None,
            }
        )

    # -------------------------------------------------------------------------
    # Rung 3 — msaccess.exe /compact CLI escalation
    # -------------------------------------------------------------------------

    def repair_with_access_cli(self, path: str, *, confirm: bool) -> Result:
        """Rung 3: repair via msaccess.exe /compact CLI.

        Runs ``msaccess.exe "<path>" /compact "<target>"`` where target is a
        temp copy; the original is never mutated in place.

        Returns Err if:
        - confirm=False (confirmation required)
        - not on Windows
        - msaccess.exe cannot be located
        - subprocess exits non-zero or times out
        """
        if err := self._confirm_gate("repair_with_access_cli", confirm):
            return err

        if sys.platform != "win32":
            return _err("repair_with_access_cli is only available on Windows")

        if not Path(path).exists():
            return _err(f"File not found: {path}")

        if not is_path_allowed(path, self._allowed_dirs):
            return _err(f"Database path not allowed: {path}")

        # Probe for msaccess.exe — standard Office16 locations + PATH
        candidates: list[str] = []
        office16 = Path(os.environ.get("ProgramFiles", "")) / "Microsoft Office" / "Office16"
        if office16.exists():
            candidates.append(str(office16 / "msaccess.exe"))
        # Also check common alternate locations
        for base in [
            Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft Office" / "Office16",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "MS Access",
        ]:
            if base.exists():
                candidates.append(str(base / "msaccess.exe"))

        exe_path = None
        for candidate in candidates:
            if Path(candidate).exists():
                exe_path = candidate
                break
        if exe_path is None:
            exe_path = shutil.which("msaccess.exe")

        if exe_path is None or not Path(exe_path).exists():
            return _err("msaccess.exe not found; install Microsoft Access or add it to PATH")

        # Target is a temp file — we compact TO the target, Access handles it
        target_dir = Path(tempfile.gettempdir()) / "ms_access_cli_repair"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / f"repair_{Path(path).name}"

        try:
            proc = subprocess.run(
                [exe_path, path, "/compact", str(target)],
                capture_output=True,
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _err("msaccess.exe /compact timed out after 120s")

        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
            return _err(f"msaccess.exe /compact failed (exit {proc.returncode}): {stderr}")

        if not target.is_file():
            return _err(
                f"msaccess.exe /compact exited 0 but produced no output at {target}; "
                "escalating (output verification failed)"
            )

        return _ok(data={"original_path": path, "exe_used": exe_path, "target_path": target})

    # -------------------------------------------------------------------------
    # Rung 4 — salvage_database
    # -------------------------------------------------------------------------

    def salvage_database(
        self,
        path: str,
        *,
        confirm: bool,
        on_progress: MaintenanceProgress | None = None,
    ) -> Result:
        """Rung 4: salvage data from a corrupt Access DB by copying tables to a fresh DB.

        Renames the original to ``<name>.corrupt-<timestamp.<ext>>``, creates a
        fresh database at the original path (matching the original format: .accdb
        or .mdb), then copies tables row-by-row from the corrupt file. Per-table
        try/except — a table that fails to open is recorded as lost, not fatal.

        Args:
            path: Path to the corrupt database file.
            confirm: Must be True (destructive recovery).
            on_progress: Optional ``(progress, total, message)`` sink (spec S4). Reports
                once per table with ``total`` = number of tables and the table's name in
                the message. The row-by-row copy loop itself runs inside the DAO backend
                (:meth:`salvage_tables`), so these notifications follow the per-table
                results the backend returns, in table order.

        Returns ``Ok`` with per-table ``{salvaged_rows, lost_tables}`` report.
        """
        if err := self._confirm_gate("salvage_database", confirm):
            return err

        if not Path(path).exists():
            return _err(f"File not found: {path}")

        if not is_path_allowed(path, self._allowed_dirs):
            return _err(f"Database path not allowed: {path}")

        # Detect original format to create replacement in the same format.
        from ..backends.format_detector import AccessFormat, detect_access_format

        fmt = detect_access_format(Path(path))
        original_ext = Path(path).suffix
        file_format = "mdb" if (fmt == AccessFormat.JET4 and original_ext == ".mdb") else "accdb"

        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        source_path = Path(path)
        name_without_ext = source_path.stem
        corrupt_name = f"{name_without_ext}.corrupt-{timestamp}{original_ext}"
        corrupt_path = source_path.parent / corrupt_name

        # Rename original to .corrupt-*
        try:
            source_path.rename(corrupt_path)
        except Exception as e:
            return operation_error(e, label="Cannot rename original file")

        fresh_adapter = None
        try:
            # Create a fresh database at the original path
            try:
                from typing import Literal, cast

                from ..backends import DATA_READ_CAPS, BackendSelector

                fresh_adapter = BackendSelector.get_adapter(
                    db_path=path,
                    backend=cast(Literal["odbc", "com", "dao", "auto"] | None, "dao"),
                    capabilities=DATA_READ_CAPS,
                )
                cast(Any, fresh_adapter).create_database(path, format=file_format)
            except Exception as e:
                return operation_error(e, label=f"Cannot create fresh database at {path}")

            # Salvage tables from corrupt DB using DAO backend seam
            try:
                table_reports = cast(Any, fresh_adapter).salvage_tables(str(corrupt_path), path)
            except Exception as e:
                return _err(
                    f"Salvage failed after the corrupt database was renamed to {str(corrupt_path)!r} "
                    f"and an empty database was created at {path!r}: {e}. "
                    "Your data is in the .corrupt file — do not re-run salvage against the empty DB."
                )

            lost_tables = [r for r in table_reports if r["error"] is not None]
            if on_progress is not None:
                total_tables = len(table_reports)
                for index, table_report in enumerate(table_reports, start=1):
                    table_name = str(table_report.get("table_name", "<unknown>"))
                    on_progress(index, total_tables, f"Salvaged table {table_name} ({index}/{total_tables})")
            return _ok(data={
                "renamed_path": str(corrupt_path),
                "new_path": path,
                "tables": table_reports,
                "lost_table_count": len(lost_tables),
                "total_tables": len(table_reports),
            })
        finally:
            if fresh_adapter is not None:
                try:
                    fresh_adapter.disconnect()
                except Exception:
                    pass
