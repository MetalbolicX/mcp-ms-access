"""Versioning backend — SaveAsText/LoadFromText wrapper via dispatcher."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, cast

from ..models import (
    CompareResult,
    ExportAllResult,
    ImportAllResult,
    ObjectTextRef,
    SchemaDdlResult,
)
from ..safety import allowed_dirs_from_env, is_path_allowed
from .protocols import VersioningDispatcherProtocol

MODULE_EXT = ".bas"


class VersioningRestoreError(RuntimeError):
    """Raised when an import failed and the previous object could not be restored."""

_ILLEGAL_WINDOWS_FILENAME_CHARS = frozenset('<>:"/\\|?*')
_RESERVED_WINDOWS_DEVICE_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def encode_filename_component(name: str) -> str:
    """Encode an object name into a reversible Windows-safe filename component."""
    parts: list[str] = []
    for ch in name:
        code = ord(ch)
        if ch == "%" or code < 32 or ch in _ILLEGAL_WINDOWS_FILENAME_CHARS:
            for byte in ch.encode("utf-8"):
                parts.append(f"%{byte:02X}")
        else:
            parts.append(ch)
    encoded = "".join(parts)
    if encoded and encoded[-1] in ". ":
        encoded = encoded[:-1] + f"%{ord(encoded[-1]):02X}"
    stem = name.split(".", 1)[0].rstrip(" .").upper()
    if stem in _RESERVED_WINDOWS_DEVICE_NAMES and encoded:
        encoded = f"%{ord(encoded[0]):02X}" + encoded[1:]
    return encoded


def decode_filename_component(encoded: str) -> str:
    """Decode a %XX filename component; names without escapes stay literal."""
    raw = bytearray()
    i = 0
    while i < len(encoded):
        char = encoded[i]
        if (
            char == "%"
            and i + 2 < len(encoded)
            and encoded[i + 1] in _HEX_DIGITS
            and encoded[i + 2] in _HEX_DIGITS
        ):
            raw.append(int(encoded[i + 1 : i + 3], 16))
            i += 3
            continue
        raw.extend(char.encode("utf-8"))
        i += 1
    return raw.decode("utf-8", errors="replace")


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """Write bytes to a same-folder temporary file, verify it, then replace target."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path: str | None = None
    try:
        fd, temp_path = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
        )
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if Path(temp_path).stat().st_size != len(data):
            msg = f"short write to temporary file for {target.name}"
            raise OSError(msg)
        Path(temp_path).replace(target)
        temp_path = None
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink()
            except OSError:
                pass


class VersioningBackend:
    """SaveAsText/LoadFromText operations for forms, reports, macros, queries, and VBA modules.

    Every COM call goes through self._dispatcher.call(_do).
    Disconnected state (dispatcher not started) returns empty/error sentinels.
    """

    def __init__(
        self, dispatcher: VersioningDispatcherProtocol, allowed_dirs: list[Path] | None = None
    ) -> None:
        """Initialize versioning operations with a dispatcher."""
        self._dispatcher = dispatcher
        self._allowed_dirs = allowed_dirs

    # ------------------------------------------------------------------ #
    # Object-kind constants (Access AcObjectType)
    # ------------------------------------------------------------------ #

    _AC_QUERY = 1
    _AC_FORM = 2
    _AC_REPORT = 3
    _AC_MACRO = 4
    _AC_MODULE = 5  # used only for LoadFromText; modules export via VBE

    _KIND_ORDER = ("form", "report", "module", "macro", "query")
    _SUBDIR_NAMES = {
        "form": "forms",
        "report": "reports",
        "module": "modules",
        "macro": "macros",
        "query": "queries",
    }
    _KIND_CODES = {
        "form": _AC_FORM,
        "report": _AC_REPORT,
        "module": None,
        "macro": _AC_MACRO,
        "query": _AC_QUERY,
    }

    # ------------------------------------------------------------------ #
    # Not-connected guard
    # ------------------------------------------------------------------ #

    def _check_connected(self) -> bool:
        return self._dispatcher._started

    def set_allowed_dirs(self, allowed_dirs: list[Path] | None) -> None:
        """Set the allowed folders used when saving a restore-failure backup."""
        self._allowed_dirs = allowed_dirs

    @staticmethod
    def _kind_label(kind: int) -> str:
        return {
            VersioningBackend._AC_QUERY: "query",
            VersioningBackend._AC_FORM: "form",
            VersioningBackend._AC_REPORT: "report",
            VersioningBackend._AC_MACRO: "macro",
            VersioningBackend._AC_MODULE: "module",
        }.get(kind, "object")

    def _save_restore_backup(self, kind: str, name: str, content: str) -> str | None:
        """Save old object text inside an allowed directory, or return None."""
        dirs = [Path(path) for path in (self._allowed_dirs if self._allowed_dirs is not None else allowed_dirs_from_env())]
        if not dirs:
            return None
        safe = encode_filename_component(name)[:80]
        for allowed in dirs:
            root = allowed
            if not root.is_dir():
                continue
            raw_path: str | None = None
            try:
                fd, raw_path = tempfile.mkstemp(
                    prefix=f"versioning_backup_{kind}_{safe}_", suffix=".txt", dir=str(root)
                )
                os.close(fd)
                candidate = Path(raw_path)
                if not is_path_allowed(candidate, dirs, must_exist=False):
                    candidate.unlink(missing_ok=True)
                    raw_path = None
                    continue
                candidate.write_text(content, encoding="utf-8")
                return str(candidate)
            except Exception:
                if raw_path:
                    try:
                        Path(raw_path).unlink(missing_ok=True)
                    except Exception:
                        pass
                continue
        return None

    def _restore_failure_error(
        self,
        kind: str,
        name: str,
        backup: str,
        import_error: BaseException,
        restore_error: BaseException,
    ) -> VersioningRestoreError:
        backup_path = self._save_restore_backup(kind, name, backup)
        if backup_path:
            backup_note = f"the old content was saved to {backup_path}"
        else:
            backup_note = "the backup could not be saved"
        return VersioningRestoreError(
            f"Import failed for {kind} '{name}': import failed ({import_error}); "
            f"the previous version could not be restored ({restore_error}), "
            f"so the object may be damaged; {backup_note}."
        )

    # ------------------------------------------------------------------ #
    # Internal SaveAsText / LoadFromText helpers
    # ------------------------------------------------------------------ #

    def _save_as_text(self, kind: int, name: str) -> str:
        """Export an Access object to text via SaveAsText.

        Writes UTF-16-LE BOM to a temp file, calls SaveAsText on the STA thread,
        reads the result back and strips the BOM.
        Returns empty string on failure.
        """
        temp_path: str | None = None
        try:
            fd, temp_path = tempfile.mkstemp(suffix=".txt", prefix="mcp_exp_")
            os.close(fd)

            def _do() -> None:
                self._dispatcher.access_app.SaveAsText(kind, name, temp_path)

            self._dispatcher.call(_do)

            with Path(temp_path).open("rb") as f:
                raw = f.read()
            return raw.decode("utf-16-le", errors="replace").lstrip("\ufeff")
        except Exception:
            return ""
        finally:
            if temp_path:
                try:
                    Path(temp_path).unlink()
                except Exception:
                    pass

    def _load_from_text(self, kind: int, name: str, text_data: str) -> bool:
        """Import an Access object from text via LoadFromText.

        Writes UTF-16-LE BOM + content to a temp file, calls LoadFromText on the STA thread.
        Returns True on success, False on failure. If the failure cannot be rolled back,
        raises VersioningRestoreError carrying the saved old text path.
        """
        temp_path: str | None = None
        backup = self._save_as_text(kind, name) if self._check_connected() else ""
        try:
            fd, temp_path = tempfile.mkstemp(suffix=".txt", prefix="mcp_imp_")
            os.close(fd)
            with Path(temp_path).open("wb") as f:
                f.write(b"\xff\xfe")
                f.write(text_data.encode("utf-16-le"))

            def _do() -> None:
                self._dispatcher.access_app.LoadFromText(kind, name, temp_path)

            self._dispatcher.call(_do)
            return True
        except Exception as import_error:
            if backup and self._save_as_text(kind, name) != backup:
                restore_path: str | None = None
                try:
                    fd, restore_path = tempfile.mkstemp(suffix=".txt", prefix="mcp_restore_")
                    os.close(fd)
                    with Path(restore_path).open("wb") as f:
                        f.write(b"\xff\xfe")
                        f.write(backup.encode("utf-16-le"))
                    self._dispatcher.call(
                        lambda: self._dispatcher.access_app.LoadFromText(kind, name, restore_path)
                    )
                except Exception as restore_error:
                    raise self._restore_failure_error(
                        self._kind_label(kind), name, backup, import_error, restore_error
                    ) from restore_error
                finally:
                    if restore_path:
                        try:
                            Path(restore_path).unlink()
                        except Exception:
                            pass
            return False
        finally:
            if temp_path:
                try:
                    Path(temp_path).unlink()
                except Exception:
                    pass

    # ------------------------------------------------------------------ #
    # Single-object export/import (SaveAsText family)
    # ------------------------------------------------------------------ #

    def export_form_to_text(self, form_name: str) -> str:
        """Export a form to text, or return an empty string on failure."""
        if not self._check_connected():
            return ""
        return self._save_as_text(self._AC_FORM, form_name)

    def import_form_from_text(self, form_name: str, text_data: str) -> bool:
        """Import form text and return whether the operation succeeded."""
        if not self._check_connected():
            return False
        return self._load_from_text(self._AC_FORM, form_name, text_data)

    def export_report_to_text(self, report_name: str) -> str:
        """Export a report to text, or return an empty string on failure."""
        if not self._check_connected():
            return ""
        return self._save_as_text(self._AC_REPORT, report_name)

    def import_report_from_text(self, report_name: str, text_data: str) -> bool:
        """Import report text and return whether the operation succeeded."""
        if not self._check_connected():
            return False
        return self._load_from_text(self._AC_REPORT, report_name, text_data)

    def export_macro_to_text(self, macro_name: str) -> str:
        """Export a macro to text, or return an empty string on failure."""
        if not self._check_connected():
            return ""
        return self._save_as_text(self._AC_MACRO, macro_name)

    def import_macro_from_text(self, macro_name: str, text_data: str) -> bool:
        """Import macro text and return whether the operation succeeded."""
        if not self._check_connected():
            return False
        return self._load_from_text(self._AC_MACRO, macro_name, text_data)

    def export_query_to_text(self, query_name: str) -> str:
        """Export a query to text, or return an empty string on failure."""
        if not self._check_connected():
            return ""
        return self._save_as_text(self._AC_QUERY, query_name)

    def import_query_from_text(self, query_name: str, text_data: str) -> bool:
        """Import query text and return whether the operation succeeded."""
        if not self._check_connected():
            return False
        return self._load_from_text(self._AC_QUERY, query_name, text_data)

    # ------------------------------------------------------------------ #
    # Module export/import (VBE.CodeModule — not SaveAsText)
    # ------------------------------------------------------------------ #

    def export_module_to_text(self, module_name: str) -> str:
        """Export a VBA module to text, or return an empty string on failure."""
        if not self._check_connected():
            return ""

        def _do() -> str:
            try:
                vbe = self._dispatcher.access_app.VBE
                for i in range(1, vbe.VBProjects.Count + 1):
                    vbp = vbe.VBProjects(i)
                    for j in range(1, vbp.VBComponents.Count + 1):
                        comp = vbp.VBComponents(j)
                        if comp.Name == module_name:
                            cm = comp.CodeModule
                            count = cm.CountOfLines
                            if count > 0:
                                return cm.Lines(1, count)
                            return ""
                return ""
            except Exception:
                return ""

        return self._dispatcher.call(_do)

    def import_module_from_text(self, module_name: str, code: str) -> bool:
        """Import VBA module code and return whether the operation succeeded."""
        if not self._check_connected():
            return False

        def _do() -> bool:
            try:
                vbe = self._dispatcher.access_app.VBE
                target = None
                for i in range(1, vbe.VBProjects.Count + 1):
                    vbp = vbe.VBProjects(i)
                    for j in range(1, vbp.VBComponents.Count + 1):
                        comp = vbp.VBComponents(j)
                        if comp.Name == module_name:
                            target = comp
                            break
                    if target:
                        break

                if target is None:
                    # Lazy import: backends.access imports this module at
                    # package init, so a top-level import would cycle.
                    from .access.vba import load_object_from_text

                    text_data = f"Attribute VB_Name = \"{module_name}\"\r\n{code}"
                    return load_object_from_text(
                        self._dispatcher.access_app,
                        self._AC_MODULE,
                        module_name,
                        text_data,
                    )

                try:
                    cm = target.CodeModule
                    old_count = cm.CountOfLines
                    old_code = cm.Lines(1, old_count) if old_count > 0 else ""
                    try:
                        if old_count > 0:
                            cm.DeleteLines(1, old_count)
                        cm.AddFromString(code)
                        return True
                    except Exception as import_error:
                        if old_code:
                            try:
                                restore_count = cm.CountOfLines
                                if restore_count > 0:
                                    cm.DeleteLines(1, restore_count)
                                cm.AddFromString(old_code)
                            except Exception as restore_error:
                                kind_label = "module"
                                raise self._restore_failure_error(
                                    kind_label, module_name, old_code, import_error, restore_error
                                ) from restore_error
                        return False
                except VersioningRestoreError:
                    raise
                except Exception:
                    return False
            except VersioningRestoreError:
                raise
            except Exception:
                return False

        try:
            return self._dispatcher.call(_do)
        except VersioningRestoreError:
            raise
        except Exception:
            return False

    # ------------------------------------------------------------------ #
    # Safe filename
    # ------------------------------------------------------------------ #

    @staticmethod
    def _safe_filename(name: str) -> str:
        return encode_filename_component(name)

    # ------------------------------------------------------------------ #
    # Batch export
    # ------------------------------------------------------------------ #

    def export_all_versioning(
        self,
        out_dir: Path | str,
        *,
        dedup: bool = True,
        module_ext: str = MODULE_EXT,
        list_forms: Callable[[], Sequence[Any]] | None = None,
        list_reports: Callable[[], Sequence[Any]] | None = None,
        list_modules: Callable[[], Sequence[Any]] | None = None,
        list_macros: Callable[[], Sequence[Any]] | None = None,
        list_queries: Callable[[], Sequence[Any]] | None = None,
    ) -> ExportAllResult:
        """Export requested Access objects and return the batch result."""
        if not self._check_connected():
            return ExportAllResult(
                success=False,
                exported={},
                output_dir=str(out_dir),
                file_count=0,
                error="Not connected to database",
            )

        resolved_lists: dict[str, list[str] | None] = {}
        listers = [
            ("forms", "form", list_forms),
            ("reports", "report", list_reports),
            ("macros", "macro", list_macros),
            ("queries", "query", list_queries),
            ("modules", "module", list_modules),
        ]
        for plural, singular, lister in listers:
            if not callable(lister):
                resolved_lists[plural] = None
                continue
            try:
                resolved_lists[plural] = list(lister())
            except Exception as exc:
                return ExportAllResult(
                    success=False,
                    exported={},
                    output_dir=str(out_dir),
                    file_count=0,
                    error=f"Failed to list {singular}: {exc}",
                )

        out_path = Path(out_dir)
        subdirs = {
            "forms": out_path / "forms",
            "reports": out_path / "reports",
            "modules": out_path / "modules",
            "macros": out_path / "macros",
            "queries": out_path / "queries",
        }
        for sub in subdirs.values():
            sub.mkdir(parents=True, exist_ok=True)

        exported: dict[str, list[str]] = {k: [] for k in subdirs}
        failed: dict[str, list[str]] = {k: [] for k in subdirs}
        errors: list[str] = []
        file_count = 0

        def mark_failed(subdir_name: str, object_name: str) -> None:
            failed[subdir_name].append(object_name)
            errors.append(f"{subdir_name}/{object_name}: export failed")

        def write_if_changed(subdir: Path, filename: str, content: str) -> bool:
            nonlocal file_count
            file_path = subdir / filename
            output_bytes = b"\xff\xfe" + content.encode("utf-16-le")
            if dedup and file_path.exists() and file_path.read_bytes() == output_bytes:
                return False
            atomic_write_bytes(file_path, output_bytes)
            file_count += 1
            return True

        kind_specs = [
            ("forms", "form", self._AC_FORM, ".txt"),
            ("reports", "report", self._AC_REPORT, ".txt"),
            ("macros", "macro", self._AC_MACRO, ".txt"),
            ("queries", "query", self._AC_QUERY, ".txt"),
            ("modules", "module", None, module_ext or MODULE_EXT),
        ]
        for plural, singular, ac_code, ext in kind_specs:
            names = resolved_lists.get(plural)
            if names is None:
                continue
            for object_name in names:
                if plural == "modules":
                    content = self.export_module_to_text(object_name)
                else:
                    assert ac_code is not None  # noqa: S101 - non-module kinds carry a SaveAsText code
                    content = self._save_as_text(ac_code, object_name)
                if content:
                    safe = self._safe_filename(object_name)
                    filename = f"{plural}_{safe}{ext}"
                    if write_if_changed(subdirs[plural], filename, content):
                        exported[plural].append(object_name)
                else:
                    mark_failed(plural, object_name)

        return ExportAllResult(
            success=True,
            exported=exported,
            output_dir=str(out_path),
            file_count=file_count,
            failed=failed,
            errors=errors,
        )

    # ------------------------------------------------------------------ #
    # Batch import
    # ------------------------------------------------------------------ #

    def import_all_versioning(self, input_dir: Path | str) -> ImportAllResult:
        """Import versioned Access objects and return the batch result."""
        if not self._check_connected():
            return ImportAllResult(
                success=False,
                imported={},
                error="Not connected to database",
            )

        input_path = Path(input_dir)
        if not input_path.exists():
            return ImportAllResult(
                success=False,
                imported={},
                error=f"Input directory does not exist: {input_dir}",
            )

        imported: dict[str, list[str]] = {
            "modules": [],
            "forms": [],
            "reports": [],
            "macros": [],
            "queries": [],
        }
        errors: list[str] = []

        # Process in order: modules first (so VBA compiles before dependent objects)
        processing_order = [
            ("modules", None),
            ("forms", self.import_form_from_text),
            ("reports", self.import_report_from_text),
            ("macros", self.import_macro_from_text),
            ("queries", self.import_query_from_text),
        ]

        for subdir_name, import_fn in processing_order:
            subdir = input_path / subdir_name
            if not subdir.is_dir():
                continue

            patterns = [f"{subdir_name}_*.txt"]
            if subdir_name == "modules":
                patterns.append(f"{subdir_name}_*{MODULE_EXT}")
            file_paths = sorted({path for pattern in patterns for path in subdir.glob(pattern)})
            for file_path in file_paths:
                content = self._decode_file(file_path)
                encoded_name = file_path.stem[len(subdir_name) + 1:]
                name = decode_filename_component(encoded_name)
                try:
                    if import_fn is None:
                        ok = self.import_module_from_text(name, content)
                    else:
                        ok = import_fn(name, content)
                    if ok:
                        imported[subdir_name].append(name)
                    else:
                        errors.append(f"{subdir_name}/{name}: import returned False")
                except Exception as e:
                    errors.append(f"{subdir_name}/{name}: {e}")

        return ImportAllResult(
            success=True,
            imported=imported,
            errors=errors if errors else None,
        )

    @staticmethod
    def _decode_file(path: Path) -> str:
        with path.open("rb") as f:
            raw = f.read()
        if raw.startswith(b"\xff\xfe"):
            return raw[2:].decode("utf-16-le", errors="replace")
        return raw.decode("utf-8", errors="replace")

    # ------------------------------------------------------------------ #
    # Compare
    # ------------------------------------------------------------------ #

    @staticmethod
    def _normalize_for_compare(kind: str, text: str) -> list[str]:
        """Normalize only metadata Access regenerates on a round trip."""
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        normalized: list[str] = []
        for line in lines:
            stripped = line.strip()
            if kind in ("form", "report") and stripped.startswith("Checksum ="):
                continue
            if kind == "query" and re.match(r'dbByte\s+"PublishToWeb"\s*=', line):
                continue
            line = line.rstrip()
            if (
                kind in ("form", "report")
                and stripped == "NoSaveCTIWhenDisabled =1"
                and normalized
                and normalized[-1].strip() == "NoSaveCTIWhenDisabled =1"
            ):
                continue
            normalized.append(line)
        while normalized and not normalized[-1]:
            normalized.pop()
        return normalized

    def compare_versioning(self, export_dir: Path | str) -> CompareResult:
        """Compare database objects with exported text and return the differences."""
        if not self._check_connected():
            return CompareResult(new=[], missing=[], changed=[], unchanged=[])

        export_path = Path(export_dir)

        def scan_dir(subdir: Path, prefix: str, module_files: bool = False) -> dict[str, str]:
            result = {}
            if not subdir.is_dir():
                return result
            patterns = [f"{prefix}_*.txt"]
            if module_files:
                patterns.append(f"{prefix}_*{MODULE_EXT}")
            for fp in sorted({path for pattern in patterns for path in subdir.glob(pattern)}):
                encoded_name = fp.stem[len(prefix) + 1:]
                name = decode_filename_component(encoded_name)
                result[name] = VersioningBackend._decode_file(fp)
            return result

        db_objects: dict[str, dict[str, str]] = {}
        exported_objects: dict[str, dict[str, str]] = {}

        def _make_export_fn(k_code: int):
            return lambda n: self._save_as_text(k_code, n)

        for kind_name in self._KIND_ORDER:
            kind_code = self._KIND_CODES.get(kind_name)
            if kind_name == "module":
                export_fn = self.export_module_to_text
            elif kind_code is not None:
                export_fn = _make_export_fn(kind_code)  # noqa: E731
            else:
                continue

            db_names: list[str] = []
            if kind_name == "form":
                db_names = self._list_db_forms()
            elif kind_name == "report":
                db_names = self._list_db_reports()
            elif kind_name == "macro":
                db_names = self._list_db_macros()
            elif kind_name == "query":
                db_names = self._list_db_queries()
            elif kind_name == "module":
                db_names = self._list_db_modules()

            for name in db_names:
                if kind_name not in db_objects:
                    db_objects[kind_name] = {}
                try:
                    content = export_fn(name)
                    if content:
                        db_objects[kind_name][name] = content
                except Exception:
                    pass

            # Exported files: subdir and filename prefix use the plural kind name.
            subdir_name = self._SUBDIR_NAMES[kind_name]
            subdir = export_path / subdir_name
            exported_objects[kind_name] = scan_dir(
                subdir, subdir_name, module_files=kind_name == "module"
            )

        new: list[ObjectTextRef] = []
        missing: list[ObjectTextRef] = []
        changed: list[ObjectTextRef] = []
        unchanged: list[ObjectTextRef] = []

        for kind_name in self._KIND_ORDER:
            db_dict = db_objects.get(kind_name, {})
            ex_dict = exported_objects.get(kind_name, {})

            for name in db_dict:
                if name not in ex_dict:
                    new.append(ObjectTextRef(kind=cast(Literal["form", "report", "module", "macro", "query"], kind_name), name=name))
                elif self._normalize_for_compare(kind_name, db_dict[name]) != self._normalize_for_compare(kind_name, ex_dict[name]):
                    changed.append(ObjectTextRef(kind=cast(Literal["form", "report", "module", "macro", "query"], kind_name), name=name))
                else:
                    unchanged.append(ObjectTextRef(kind=cast(Literal["form", "report", "module", "macro", "query"], kind_name), name=name))

            for name in ex_dict:
                if name not in db_dict:
                    missing.append(ObjectTextRef(kind=cast(Literal["form", "report", "module", "macro", "query"], kind_name), name=name))

        return CompareResult(new=new, missing=missing, changed=changed, unchanged=unchanged)

    def _list_db_forms(self) -> list[str]:
        try:
            def _do() -> list[str]:
                names = []
                all_forms = self._dispatcher.access_app.CurrentProject.AllForms
                for i in range(all_forms.Count):
                    names.append(all_forms(i).Name)
                return names
            return self._dispatcher.call(_do)
        except Exception:
            return []

    def _list_db_reports(self) -> list[str]:
        try:
            def _do() -> list[str]:
                names = []
                all_reports = self._dispatcher.access_app.CurrentProject.AllReports
                for i in range(all_reports.Count):
                    names.append(all_reports(i).Name)
                return names
            return self._dispatcher.call(_do)
        except Exception:
            return []

    def _list_db_macros(self) -> list[str]:
        try:
            def _do() -> list[str]:
                names = []
                all_macros = self._dispatcher.access_app.CurrentProject.AllMacros
                for i in range(all_macros.Count):
                    names.append(all_macros(i).Name)
                return names
            return self._dispatcher.call(_do)
        except Exception:
            return []

    def _list_db_queries(self) -> list[str]:
        try:
            def _do() -> list[str]:
                names = []
                db = getattr(self._dispatcher, "current_db", None)
                if db is None:
                    db = self._dispatcher.access_app.CurrentDb()
                for qdef in db.QueryDefs:
                    name = qdef.Name
                    if name.startswith("~") or name.startswith("MSys"):
                        continue
                    names.append(name)
                return names
            return self._dispatcher.call(_do)
        except Exception:
            return []

    def _list_db_modules(self) -> list[str]:
        try:
            def _do() -> list[str]:
                names = []
                vbe = self._dispatcher.access_app.VBE
                for i in range(1, vbe.VBProjects.Count + 1):
                    vbp = vbe.VBProjects(i)
                    for j in range(1, vbp.VBComponents.Count + 1):
                        comp = vbp.VBComponents(j)
                        if getattr(comp, "Type", 1) == 1:
                            names.append(comp.Name)
                return names
            return self._dispatcher.call(_do)
        except Exception:
            return []

    # ------------------------------------------------------------------ #
    # Schema DDL
    # ------------------------------------------------------------------ #

    def export_schema_ddl(
        self,
        out_dir: Path | str,
        *,
        list_tables: Callable[[], Sequence[Any]] | None = None,
        list_relationships: Callable[[], Sequence[Any]] | None = None,
    ) -> SchemaDdlResult:
        """Export available schema metadata as DDL and return the result."""
        if not self._check_connected():
            return SchemaDdlResult(success=False, error="Not connected")

        try:
            tables = list(list_tables()) if callable(list_tables) else None
        except Exception as exc:
            return SchemaDdlResult(success=False, error=f"Failed to list tables: {exc}")
        try:
            relationships = (
                list(list_relationships()) if callable(list_relationships) else None
            )
        except Exception as exc:
            return SchemaDdlResult(
                success=False, error=f"Failed to list relationships: {exc}"
            )

        out_path = Path(out_dir)
        schema_dir = out_path / "schema"
        schema_dir.mkdir(parents=True, exist_ok=True)

        tables_path = schema_dir / "ddl_tables.sql"
        rels_path = schema_dir / "ddl_relationships.sql"

        tables_exported = 0
        if tables is not None:
            table_ddl_lines: list[str] = []
            for tbl in tables:
                name = tbl.get("name", "") if isinstance(tbl, dict) else getattr(tbl, "name", str(tbl))
                cols = tbl.get("columns", []) if isinstance(tbl, dict) else getattr(tbl, "columns", [])
                col_defs = []
                for col in cols:
                    cname = col.get("name", "") if isinstance(col, dict) else getattr(col, "name", "")
                    ctype = col.get("type", "TEXT") if isinstance(col, dict) else getattr(col, "type", "TEXT")
                    size = col.get("size", 0) if isinstance(col, dict) else getattr(col, "size", 0)
                    if size > 0:
                        col_defs.append(f"  [{cname}] {ctype}({size})")
                    else:
                        col_defs.append(f"  [{cname}] {ctype}")
                if col_defs:
                    table_ddl_lines.append(f"CREATE TABLE [{name}] (\n" + ",\n".join(col_defs) + "\n);\n")
                    tables_exported += 1
            tables_content = "\n".join(table_ddl_lines)
            atomic_write_bytes(tables_path, tables_content.encode("utf-8"))

        rels_exported = 0
        if relationships is not None:
            rel_ddl_lines: list[str] = []
            for rel in relationships:
                rname = rel.get("name", "") if isinstance(rel, dict) else getattr(rel, "name", "")
                tbl = rel.get("table", "") if isinstance(rel, dict) else getattr(rel, "table", "")
                ftbl = rel.get("foreign_table", "") if isinstance(rel, dict) else getattr(rel, "foreign_table", "")
                cols = rel.get("columns", []) if isinstance(rel, dict) else getattr(rel, "columns", [])
                fcols = rel.get("foreign_columns", []) if isinstance(rel, dict) else getattr(rel, "foreign_columns", [])
                if tbl and ftbl and cols and fcols:
                    rel_ddl_lines.append(
                        f"ALTER TABLE [{tbl}] ADD CONSTRAINT [{rname}] "
                        f"FOREIGN KEY ({', '.join(f'[{c}]' for c in cols)}) "
                        f"REFERENCES [{ftbl}]({', '.join(f'[{fc}]' for fc in fcols)});\n"
                    )
                    rels_exported += 1
            rels_content = "\n".join(rel_ddl_lines)
            atomic_write_bytes(rels_path, rels_content.encode("utf-8"))

        return SchemaDdlResult(
            success=True,
            ddl_tables=str(tables_path),
            ddl_relationships=str(rels_path),
            tables_exported=tables_exported,
            relationships_exported=rels_exported,
        )
