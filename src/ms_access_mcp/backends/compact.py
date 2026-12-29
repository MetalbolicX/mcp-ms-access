"""Safe DAO compact/repair helpers for Access database files.

The original file is never opened by Access or DAO and is never written to
except by the final atomic replace.  A uniquely named work copy is compacted to
a second unique file, verified against that work copy, and the original is
checked again (exclusive availability and content hash) immediately before the
atomic replace.  Any failure removes both temporary files and their lock files
and leaves the original untouched.
"""

from __future__ import annotations

import gc
import hashlib
import os
import shutil
import stat
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from ..errors import strip_password

__all__ = ["COMPACT_MODES", "compact_repair_database", "file_is_exclusively_available"]

#: Option names accepted by the maintenance tool and CLI (kept stable).
COMPACT_MODES = ("compact", "repair", "compact_and_repair")

_LINK_ATTRIBUTES = 0x20000000 | 0x40000000
_DAO_SNAPSHOT = 4
_HEADER_VERSION_BYTES = 24


def _sanitize_error(exc: BaseException, password: str) -> str:
    """Return an error message with the database password removed."""
    message = strip_password(str(exc))
    if password:
        message = message.replace(password, "<redacted>")
    return message


def _open_exclusive(path: Path) -> BinaryIO | None:
    """Open *path* for reading with no sharing, or return None when it is in use.

    While the returned file is open, no other process can open the database.
    """
    if sys.platform != "win32":
        return path.open("rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    generic_read = 0x80000000
    open_existing = 3
    file_attribute_normal = 0x80
    invalid_handle = ctypes.c_void_p(-1).value
    handle = create_file(
        str(path),
        generic_read,
        0,
        None,
        open_existing,
        file_attribute_normal,
        None,
    )
    if handle is None or handle == invalid_handle:
        return None
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        close_handle(handle)
        raise
    return os.fdopen(descriptor, "rb")


def file_is_exclusively_available(path: Path) -> bool:
    """Return True when no other handle has the file open (Windows sharing check)."""
    handle = _open_exclusive(path)
    if handle is None:
        return False
    handle.close()
    return True


def _unique_temp_path(source: Path, label: str) -> Path:
    """Return a fresh temporary database path in the source folder."""
    for _ in range(20):
        candidate = source.with_name(
            f"{source.stem}.compact-{label}-{uuid.uuid4().hex}{source.suffix}"
        )
        if not candidate.exists():
            return candidate
    msg = "Could not choose a unique temporary file name for compacting"
    raise RuntimeError(msg)


def _cleanup_temp_database(path: Path) -> None:
    """Remove a temporary database and any lock files that belong to it."""
    candidates = (path, path.with_suffix(".laccdb"), path.with_suffix(".ldb"))
    for candidate in candidates:
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _sha256_of(handle: BinaryIO) -> str:
    """Return the SHA-256 hex digest of an open file."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _file_sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of *path*."""
    with path.open("rb") as handle:
        return _sha256_of(handle)


def _header_version(path: Path) -> bytes:
    """Return the fixed header prefix that carries the Access format version."""
    with path.open("rb") as handle:
        return handle.read(_HEADER_VERSION_BYTES)


def _open_database(engine: Any, path: Path, password: str = "", *, read_only: bool = True) -> Any:
    """Open a DAO Database handle with an optional password."""
    connect = f";PWD={password}" if password else ""
    return engine.OpenDatabase(str(path), False, read_only, connect)


def _close_quietly(database: Any) -> None:
    """Close a DAO Database handle without masking an earlier error."""
    try:
        database.Close()
    except Exception:
        pass


def _database_opens(engine: Any, path: Path, password: str = "") -> bool:
    """Return True when the database can be opened with *password* (empty means unprotected)."""
    try:
        database = _open_database(engine, path, password, read_only=True)
    except Exception:
        return False
    _close_quietly(database)
    return True


def _snapshot_database(engine: Any, path: Path, *, password: str = "") -> dict[str, Any]:
    """Read local table row counts, linked table definitions and saved queries."""
    database = _open_database(engine, path, password, read_only=True)
    try:
        tables: dict[str, int] = {}
        links: dict[str, list[Any]] = {}
        for index in range(database.TableDefs.Count):
            table_def = database.TableDefs(index)
            name = str(table_def.Name)
            if name.startswith("MSys"):
                continue
            attributes = int(table_def.Attributes)
            if attributes & _LINK_ATTRIBUTES:
                links[name] = [
                    attributes & 0xFFFFFFFF,
                    str(table_def.SourceTableName),
                    str(table_def.Connect),
                ]
                continue
            escaped = name.replace("]", "]]")
            recordset = database.OpenRecordset(
                f"SELECT COUNT(*) FROM [{escaped}]", _DAO_SNAPSHOT
            )
            try:
                tables[name] = int(recordset.Fields(0).Value)
            finally:
                recordset.Close()
        queries: dict[str, str] = {}
        for index in range(database.QueryDefs.Count):
            query_def = database.QueryDefs(index)
            queries[str(query_def.Name)] = str(query_def.SQL)
        return {"tables": tables, "links": links, "queries": queries}
    finally:
        _close_quietly(database)


def _compare_snapshots(original: dict[str, Any], copied: dict[str, Any]) -> None:
    """Raise when the compacted copy differs from the original."""
    if original["tables"] != copied["tables"]:
        names = sorted(set(original["tables"]) | set(copied["tables"]))
        msg = f"table row counts differ ({', '.join(names)})"
        raise RuntimeError(msg)
    if original["queries"] != copied["queries"]:
        names = sorted(set(original["queries"]) | set(copied["queries"]))
        msg = f"saved queries differ ({', '.join(names)})"
        raise RuntimeError(msg)
    if original["links"] != copied["links"]:
        names = sorted(set(original["links"]) | set(copied["links"]))
        msg = f"linked tables differ ({', '.join(names)})"
        raise RuntimeError(msg)


def _verify_compacted_database(
    engine: Any,
    source: Path,
    destination: Path,
    *,
    password: str = "",
    encrypted: bool = False,
) -> None:
    """Open the compacted copy and check it matches the work copy before replacing."""
    source_password = password if encrypted else ""
    destination_password = password if encrypted else ""
    if encrypted and _database_opens(engine, destination, ""):
        msg = "the compacted copy is not password-protected"
        raise RuntimeError(msg)
    if not _database_opens(engine, destination, destination_password):
        msg = "the compacted copy does not open"
        raise RuntimeError(msg)
    original = _snapshot_database(engine, source, password=source_password)
    copied = _snapshot_database(engine, destination, password=destination_password)
    _compare_snapshots(original, copied)


def _compact_database_files(
    engine: Any,
    source: Path,
    destination: Path,
    *,
    password: str = "",
    encrypted: bool = False,
) -> None:
    """Run DAO DBEngine.CompactDatabase from source to a fresh destination file."""
    if encrypted:
        if any(character in password for character in ";{}"):
            msg = (
                "The database password contains characters that cannot be preserved "
                "safely during compacting; refusing before changing anything."
            )
            raise RuntimeError(msg)
        password_token = f";pwd={password}"
        # Pass 0 (no explicit target version) so DAO keeps the source format; the
        # caller also compares the header version before and after.
        engine.CompactDatabase(
            str(source),
            str(destination),
            password_token,
            0,
            password_token,
        )
        return
    engine.CompactDatabase(str(source), str(destination))


def _check_original_ready(source: Path, expected_hash: str) -> None:
    """Refuse if the original is open elsewhere or changed after it was copied.

    Hashing a large database takes seconds, so the file stays locked meanwhile;
    only the moment between releasing it and the replace is unprotected.
    """
    handle = _open_exclusive(source)
    if handle is None:
        msg = (
            f"Database is open by another process or session: {source.name}. "
            "Close it before replacing it."
        )
        raise RuntimeError(msg)
    with handle:
        current_hash = _sha256_of(handle)
    if current_hash != expected_hash:
        msg = (
            "The database changed after it was copied; the original was left unchanged. "
            "Run compact/repair again."
        )
        raise RuntimeError(msg)


def compact_repair_database(
    path: str,
    mode: str,
    *,
    password: str = "",
) -> dict[str, int]:
    """Compact a database through DAO, verify the new copy and replace the original.

    DAO's ``CompactDatabase`` is the only compact/repair operation supported by
    the ACE DAO engine (``RepairDatabase`` reports that it is not supported for
    this type of object); it rebuilds and repairs in one pass, so all three
    accepted mode names run the same operation.  The original is copied to a
    uniquely named work file, the work copy is compacted to a second temporary
    file and verified, and only then is the original checked again (not open
    elsewhere and same content hash as when copied) and atomically replaced.
    """
    if mode not in COMPACT_MODES:
        msg = f"Invalid mode: {mode}; must be one of compact|repair|compact_and_repair"
        raise ValueError(msg)
    source = Path(path)
    if not source.is_file():
        msg = f"File not found: {path}"
        raise RuntimeError(msg)
    if not file_is_exclusively_available(source):
        msg = (
            f"Database is open by another process or session: {source.name}. "
            "Close it before compacting or repairing."
        )
        raise RuntimeError(msg)

    original_size = source.stat().st_size
    work_path = _unique_temp_path(source, "work")
    output_path = _unique_temp_path(source, "out")
    pythoncom_module: Any = None
    engine: Any = None
    try:
        try:
            shutil.copy2(source, work_path)
            work_path.chmod(work_path.stat().st_mode | stat.S_IWRITE)
        except Exception as exc:
            detail = _sanitize_error(exc, password)
            msg = f"Cannot copy {source.name} for compacting: {detail}"
            raise RuntimeError(msg) from None

        expected_hash = _file_sha256(work_path)
        source_header = _header_version(work_path)

        if sys.platform == "win32":
            try:
                import pythoncom  # type: ignore[import-not-found]

                pythoncom.CoInitialize()
                pythoncom_module = pythoncom
            except Exception:
                pythoncom_module = None

        try:
            import win32com.client  # type: ignore[import-not-found]

            engine = win32com.client.Dispatch("DAO.DBEngine.120")
            encrypted = bool(password) and not _database_opens(engine, work_path, "")
            if encrypted and any(character in password for character in ";{}"):
                msg = (
                    "The database password contains characters that cannot be preserved "
                    "safely during compacting; refusing before changing anything."
                )
                raise RuntimeError(msg)
            try:
                _compact_database_files(
                    engine,
                    work_path,
                    output_path,
                    password=password if encrypted else "",
                    encrypted=encrypted,
                )
            except Exception as exc:
                detail = _sanitize_error(exc, password)
                msg = f"Compacting {source.name} failed: {detail}; the original was left unchanged."
                raise RuntimeError(msg) from None

            if not output_path.is_file() or output_path.stat().st_size == 0:
                msg = "The compacted copy is missing or empty; the original was left unchanged."
                raise RuntimeError(msg)

            try:
                _verify_compacted_database(
                    engine,
                    work_path,
                    output_path,
                    password=password if encrypted else "",
                    encrypted=encrypted,
                )
            except Exception as exc:
                detail = _sanitize_error(exc, password)
                msg = (
                    f"Compacted copy verification failed: {detail}; "
                    "the original was left unchanged."
                )
                raise RuntimeError(msg) from None

            if _header_version(output_path) != source_header:
                msg = (
                    "Compacted copy changed the database format version; "
                    "the original was left unchanged."
                )
                raise RuntimeError(msg)
        finally:
            engine = None
            gc.collect()
            if pythoncom_module is not None:
                try:
                    pythoncom_module.CoUninitialize()
                except Exception:
                    pass

        _cleanup_temp_database(work_path)
        _check_original_ready(source, expected_hash)
        try:
            output_path.replace(source)
        except Exception as exc:
            detail = _sanitize_error(exc, password)
            msg = (
                f"Could not replace {source.name} with the compacted copy: {detail}; "
                "the original was left unchanged."
            )
            raise RuntimeError(msg) from None
        return {"original_size": original_size, "compacted_size": source.stat().st_size}
    finally:
        _cleanup_temp_database(work_path)
        _cleanup_temp_database(output_path)
