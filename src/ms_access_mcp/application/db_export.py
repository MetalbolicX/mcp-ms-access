"""Export use cases — data export to CSV/JSON/XLSX formats."""

from __future__ import annotations

import csv
import datetime as _datetime
import inspect
import json
import math
import os
import re
import time
from collections.abc import Callable
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ..backends.access import AccessAdapter
from ..errors import Err, Ok, Result, err, ok, operation_error
from ..models import QueryResult
from .sql_builder import build_select

_ok = ok
_err = err

#: A layer-agnostic progress sink: ``(progress, total, message)``. ``total`` is ``None``
#: when the export cannot know the row count before it starts writing (spec S1/S2).
ExportProgress = Callable[[int, int | None, str], None]

#: S2: at most one ``notifications/progress`` per this many rows written, plus a final one.
_EXPORT_PROGRESS_EVERY_ROWS = 1000

#: Excel worksheet row limit, including the header row.
_XLSX_MAX_ROWS = 1_048_576

#: Characters openpyxl rejects in worksheet cells (the xlsx specification's forbidden range).
_XLSX_ILLEGAL_CHARACTERS_RE = re.compile(r"[\000-\010]|[\013-\014]|[\016-\037]")

#: Types openpyxl stores natively with their original type; every other value is written
#: as text via ``str(value)``, matching the CSV route and JSON's ``default=str``.
_XLSX_NATIVE_TYPES = (
    bool,
    int,
    float,
    Decimal,
    str,
    _datetime.datetime,
    _datetime.date,
    _datetime.time,
    _datetime.timedelta,
)


class _XlsxRowLimitError(Exception):
    """Internal signal that an export exceeds the worksheet row limit."""


@cache
def _method_signature(method: Any) -> inspect.Signature:
    """Cached inspect.signature lookup for adapter query methods."""
    return inspect.signature(method)


def _sanitize_sheet_name(name: str) -> Result:
    """Validate and sanitize a sheet name for xlsx export.

    Rules:
    - Must not be empty
    - Must be at most 31 characters
    - Must not contain ]
    - Trailing $ is stripped

    Returns Ok with sanitized name, or Err with message.
    """
    if not name or not name.strip():
        return _err("Sheet name must not be empty.")
    # Strip trailing $
    sanitized = name.rstrip("$").strip()
    if not sanitized:
        return _err("Sheet name must not be empty after normalization.")
    if "]" in sanitized:
        return _err(f"Sheet name must not contain ']': {sanitized!r}")
    if len(sanitized) > 31:
        return _err(f"Sheet name must be at most 31 characters: {len(sanitized)} > 31")
    return _ok(sanitized)


def _query_adapter(adapter: Any, sql: str, *, native_dates: bool = False) -> Result:
    """Execute a SELECT on the adapter and return rows.

    ``native_dates`` asks an adapter that renders dates as ISO text (DAO) for real dates.
    """
    try:
        method = getattr(adapter, "query_data", None) or getattr(adapter, "execute_query", None)
        if method is None:
            return _err(f"{type(adapter).__name__} does not support query_data")
        sig = _method_signature(getattr(method, "__func__", method))
        kwargs: dict[str, Any] = {}
        if "params" in sig.parameters:
            kwargs["params"] = None
        if "limit" in sig.parameters:
            kwargs["limit"] = None
        if native_dates and "native_dates" in sig.parameters:
            kwargs["native_dates"] = True
        result = method(sql, **kwargs)
        if isinstance(result, QueryResult):
            if not result.success:
                return _err(result.error or "query failed")
            return _ok(data=result.rows, rowcount=result.count)
        if isinstance(result, dict):
            if "rows" in result:
                return _ok(data=result.get("rows", []), rowcount=result.get("count", 0))
            if "data" in result:
                return _ok(data=result.get("data", []), rowcount=result.get("rowcount", 0))
            return _ok(data=result, rowcount=len(result))
        return _ok(data=result, rowcount=len(result) if result else 0)
    except Exception as e:
        return operation_error(e)


def _fetch_rows(adapter: Any, table_or_query: str, *, native_dates: bool = False) -> Result:
    """Shared row source for CSV, JSON and openpyxl exports (quoted SELECT)."""
    try:
        sql = build_select(table_or_query, None, None, None)
        return _query_adapter(adapter, sql, native_dates=native_dates)
    except Exception as exc:
        return operation_error(exc)


def _import_openpyxl() -> Result:
    """Import openpyxl lazily and explain the optional extra when it is absent."""
    try:
        import openpyxl
    except ImportError:
        return _err(
            "xlsx export requires the optional 'xlsx' extra (openpyxl). "
            'Install it with: pip install "ms-access-mcp[xlsx]" (or uv sync --extra xlsx)'
        )
    return _ok(openpyxl)


def _staging_xlsx_path(target: Path) -> Path:
    """Return a fresh, non-existing staging path beside ``target``."""
    return target.absolute().parent / f".{target.name}.{uuid4().hex}.tmp.xlsx"


def _cleanup_staging(staged: Path) -> None:
    """Remove the temporary xlsx path we created; never the pre-existing target."""
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        pass


#: Exactly the names ``_staging_xlsx_path`` creates (uuid4 hex), and nothing else.
_STAGING_XLSX_NAME_RE = re.compile(r"\..+\.[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\.tmp\.xlsx")

#: A staging file unchanged for this long belongs to a killed export, not a running one.
_STAGING_MAX_AGE_SECONDS = 3600


def _remove_abandoned_staging(target: Path) -> None:
    """Remove staging files a killed export left beside ``target``; never fails the export.

    ``target`` itself is kept even when it is named like a staging file, because a failed
    export must leave it untouched.
    """
    folder = target.absolute().parent
    target_name = os.path.normcase(target.name)
    oldest_allowed = time.time() - _STAGING_MAX_AGE_SECONDS
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if (
                    not _STAGING_XLSX_NAME_RE.fullmatch(entry.name)
                    or os.path.normcase(entry.name) == target_name
                ):
                    continue
                try:
                    if (
                        entry.is_file(follow_symlinks=False)
                        and entry.stat(follow_symlinks=False).st_mtime < oldest_allowed
                    ):
                        _cleanup_staging(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        pass


def _discard_write_only_worksheet(worksheet: Any) -> None:
    """Release an openpyxl write-only worksheet's temporary file after a failure."""
    rows_generator = getattr(worksheet, "_rows", None)
    if rows_generator is not None:
        try:
            rows_generator.close()
        except Exception:
            pass
    writer = getattr(worksheet, "_writer", None)
    if writer is None:
        return
    for method_name in ("close", "cleanup"):
        method = getattr(writer, method_name, None)
        if method is not None:
            try:
                method()
            except Exception:
                pass


#: Excel's day zero, which is also the date Access gives to a time-only value.
_XLSX_FIRST_DATE = (1899, 12, 30)


def _xlsx_cell_value(value: Any) -> Any:
    """Keep native workbook types; stringify unsupported types like CSV/JSON."""
    if isinstance(value, float | Decimal) and not math.isfinite(value):
        return str(value)  # NaN and infinity have no xlsx number form
    if isinstance(value, _datetime.datetime):
        value = value.replace(tzinfo=None)  # xlsx has no time zones; Access stores wall-clock time
    if isinstance(value, _datetime.date) and value.timetuple()[:3] < _XLSX_FIRST_DATE:
        return value.isoformat()  # Excel cannot show earlier dates
    if value is None or isinstance(value, _XLSX_NATIVE_TYPES):
        return value
    return str(value)


def _xlsx_row(worksheet: Any, values: list[Any], write_only_cell: Any, excel_row: int) -> list[Any]:
    """Normalize one xlsx row, forcing every string to a text cell."""
    prepared: list[Any] = []
    for column, raw_value in enumerate(values, 1):
        value = _xlsx_cell_value(raw_value)
        if isinstance(value, str):
            if _XLSX_ILLEGAL_CHARACTERS_RE.search(value):
                raise ValueError(
                    f"value at row {excel_row}, column {column} contains characters "
                    "that cannot be stored in an xlsx worksheet"
                )
            cell = write_only_cell(worksheet, value=value)
            cell.data_type = "s"
            prepared.append(cell)
        else:
            prepared.append(value)
    return prepared


def _write_xlsx_rows(
    openpyxl_module: Any,
    output_path: Path,
    sheet_name: str,
    rows: Any,
    total_rows: int | None,
    on_progress: ExportProgress | None,
) -> Result:
    """Write rows to an xlsx file in openpyxl write-only (streaming) mode."""
    from openpyxl.cell import WriteOnlyCell

    workbook = openpyxl_module.Workbook(write_only=True)
    worksheet: Any = None
    try:
        worksheet = workbook.create_sheet(title=sheet_name)
        row_iterator = iter(rows)
        first_row = next(row_iterator, None)
        written_rows = 0
        if first_row is not None:
            header = list(first_row.keys())
            worksheet.append(_xlsx_row(worksheet, header, WriteOnlyCell, 1))

            def append_data_row(row: Any) -> None:
                nonlocal written_rows
                if written_rows >= _XLSX_MAX_ROWS - 1:
                    raise _XlsxRowLimitError
                if isinstance(row, dict):
                    values = [row.get(column) for column in header]
                else:
                    values = list(row)
                worksheet.append(_xlsx_row(worksheet, values, WriteOnlyCell, written_rows + 2))
                written_rows += 1
                _report_row_batch(on_progress, written_rows, total_rows)

            append_data_row(first_row)
            for row in row_iterator:
                append_data_row(row)
        workbook.save(output_path)
        _report_row_stream_end(on_progress, written_rows, total_rows)
        return _ok(rowcount=written_rows)
    except _XlsxRowLimitError:
        if worksheet is not None:
            _discard_write_only_worksheet(worksheet)
        return _err(
            f"xlsx export exceeds the Excel worksheet limit of {_XLSX_MAX_ROWS:,} rows "
            "(the header row is included)"
        )
    except Exception as exc:
        if worksheet is not None:
            _discard_write_only_worksheet(worksheet)
        return operation_error(exc, "xlsx export failed")


def _export_xlsx_via_openpyxl(
    adapter: Any,
    openpyxl_module: Any,
    staged: Path,
    sheet_name: str,
    table_or_query: str,
    on_progress: ExportProgress | None,
) -> Result:
    """Read rows through the current backend and write them with openpyxl."""
    result = _fetch_rows(adapter, table_or_query, native_dates=True)
    if isinstance(result, Err):
        return result
    rows = result.data if isinstance(result, Ok) else []
    total_rows = _reported_row_count(result) if on_progress is not None else None
    return _write_xlsx_rows(openpyxl_module, staged, sheet_name, rows, total_rows, on_progress)


def _finalize_staged_xlsx(
    staged: Path,
    target: Path,
    output_path: str,
    affected: Any,
    on_progress: ExportProgress | None = None,
    *,
    report_progress: bool = True,
) -> Result:
    """Verify the staged xlsx is non-empty, then atomically replace the target."""
    try:
        size = staged.stat().st_size
    except OSError:
        size = None
    if size is None or size == 0:
        _cleanup_staging(staged)
        return _err(f"xlsx export failed: file is empty or missing: {output_path}")
    try:
        staged.replace(target)
    except Exception as exc:
        _cleanup_staging(staged)
        return operation_error(exc, "xlsx export failed")
    if report_progress:
        _report_final_export_count(on_progress, affected)
    return _ok(rowcount=affected)


def export_data(
    adapter: Any,
    policy: Any,
    allowed_dirs: list[Any],
    table_or_query: str,
    output_path: str,
    format: Literal["csv", "json", "xlsx"] = "csv",
    sheet_name: str = "Sheet1",
    on_progress: ExportProgress | None = None,
) -> Result:
    """Export table or query data to a file.

    Args:
        adapter: Resolved backend adapter
        policy: WritePolicy instance for path and write checks
        allowed_dirs: List of allowed directory paths
        table_or_query: Table name or query name
        output_path: Output file path
        format: Export format ("csv", "json", or "xlsx")
        sheet_name: Sheet name for xlsx export (default "Sheet1");
            must be 1-31 chars; ] not allowed; trailing $ is stripped.
        on_progress: Optional ``(progress, total, message)`` sink (spec S2). Called at
            most once per 1000 rows written plus once for the final count; ``total`` is
            the row count when it is known before writing, else ``None``. Nothing is
            reported for a zero-row export, because progress numbering is 1-based.

    Returns:
        Ok with rowcount, or Err
    """
    from ..safety import is_path_allowed

    if not is_path_allowed(output_path, allowed_dirs, must_exist=False):
        return _err(f"Output path not allowed: {output_path}")

    # Sanitize sheet name for xlsx
    sheet_name_sanitized: str | None = None
    if format == "xlsx":
        sanitized_result = _sanitize_sheet_name(sheet_name)
        if isinstance(sanitized_result, Err):
            return sanitized_result
        sheet_name_sanitized = sanitized_result.data  # type: ignore[assignment]

    # xlsx routing: Access uses DoCmd; every other backend streams rows into openpyxl.
    if format == "xlsx":
        target = Path(output_path)
        staged = _staging_xlsx_path(target)
        _remove_abandoned_staging(target)
        if isinstance(adapter, AccessAdapter):
            try:
                affected = adapter.export_table_to_xlsx(
                    table_or_query,
                    str(staged),
                    sheet_name=sheet_name_sanitized,
                )
            except Exception as exc:
                _cleanup_staging(staged)
                return operation_error(exc, "xlsx export failed")
            return _finalize_staged_xlsx(
                staged, target, output_path, affected, on_progress, report_progress=True
            )

        openpyxl_result = _import_openpyxl()
        if isinstance(openpyxl_result, Err):
            return openpyxl_result
        if sheet_name_sanitized is None:
            return _err("Sheet name sanitization failed")
        write_result = _export_xlsx_via_openpyxl(
            adapter,
            openpyxl_result.data,
            staged,
            sheet_name_sanitized,
            table_or_query,
            on_progress,
        )
        if isinstance(write_result, Err):
            _cleanup_staging(staged)
            return write_result
        return _finalize_staged_xlsx(
            staged, target, output_path, write_result.rowcount, report_progress=False
        )

    if isinstance(adapter, AccessAdapter):
        return _err(
            f"The 'com' backend cannot export {format}. Use format 'xlsx', or open "
            "the database with the auto, dao or odbc backend."
        )

    try:
        result = _fetch_rows(adapter, table_or_query)
        if isinstance(result, Err):
            return result

        rows = result.data if isinstance(result, Ok) else []

        # Export to file
        if format == "csv":
            # The CSV path streams: ``rows`` may be an adapter-side iterator, so the
            # count is never materialized here. ``total`` is what the adapter reported.
            total_rows = _reported_row_count(result) if on_progress is not None else None
            row_iterator = iter(rows)
            first_row = next(row_iterator, None)
            written_rows = 0
            with Path(output_path).open("w", newline="", encoding="utf-8") as f:
                if first_row is not None:
                    writer = csv.DictWriter(f, fieldnames=first_row.keys())
                    writer.writeheader()
                    writer.writerow(first_row)
                    written_rows = 1
                    for row in row_iterator:
                        writer.writerow(row)
                        written_rows += 1
                        _report_row_batch(on_progress, written_rows, total_rows)
            _report_row_stream_end(on_progress, written_rows, total_rows)
            return _ok(rowcount=written_rows)

        # JSON remains a single document; its encoder needs the complete payload.
        json_total = _row_count(rows) if on_progress is not None else None
        with Path(output_path).open("w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2, default=str)

        if on_progress is not None and json_total:
            on_progress(json_total, json_total, f"Exported {json_total} rows")

        return _ok(rowcount=len(rows))
    except Exception as e:
        return operation_error(e)


def _reported_row_count(result: Ok) -> int | None:
    """Return the row count the adapter reported for a streaming export, if any (S2)."""
    reported = result.rowcount
    return reported if isinstance(reported, int) and reported > 0 else None


def _row_count(rows: Any) -> int | None:
    """Return ``len(rows)`` for a materialized row set, or ``None`` when it has no length."""
    try:
        return len(rows)
    except TypeError:
        return None


def _report_row_batch(on_progress: ExportProgress | None, written_rows: int, total_rows: int | None) -> None:
    """Report the periodic streaming progress notification for written rows."""
    if on_progress is not None and written_rows % _EXPORT_PROGRESS_EVERY_ROWS == 0:
        on_progress(written_rows, total_rows, f"Exported {written_rows} rows")


def _report_row_stream_end(on_progress: ExportProgress | None, written_rows: int, total_rows: int | None) -> None:
    """Report the final streaming notification when the last batch was partial."""
    if on_progress is not None and written_rows > 0 and written_rows % _EXPORT_PROGRESS_EVERY_ROWS != 0:
        on_progress(written_rows, total_rows, f"Exported {written_rows} rows")


def _report_final_export_count(on_progress: ExportProgress | None, affected: Any) -> None:
    """Report the single notification an Access xlsx export can observe (one adapter call)."""
    if on_progress is not None and isinstance(affected, int) and affected > 0:
        on_progress(affected, affected, f"Exported {affected} rows")
