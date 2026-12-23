"""Export use cases — data export to CSV/JSON/XLSX formats."""

from __future__ import annotations

import csv
import inspect
import json
import os
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ..backends.access import AccessAdapter
from ..errors import Err, Ok, Result, err, ok, operation_error
from ..models import QueryResult
from .sql_builder import build_select
from .xlsx_capability import IisamProviderProbe

_ok = ok
_err = err

#: A layer-agnostic progress sink: ``(progress, total, message)``. ``total`` is ``None``
#: when the export cannot know the row count before it starts writing (spec S1/S2).
ExportProgress = Callable[[int, int | None, str], None]

#: S2: at most one ``notifications/progress`` per this many rows written, plus a final one.
_EXPORT_PROGRESS_EVERY_ROWS = 1000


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


def _build_iisam_insert_sql(table_or_query: str, output_path: str, sheet_name: str) -> Result:
    """Build the IISAM INSERT INTO SQL for xlsx export.

    Returns: INSERT INTO [Excel 12.0;HDR=YES;DATABASE=<abs>].[<sheet>$] <select>

    Returns Err if output_path contains ';', '"', or ']' — connection-string
    injection and bracket-escape vectors in the DATABASE= segment.
    """
    if any(ch in os.fspath(output_path) for ch in (';', '"', "]")):
        return _err(
            f"Output path must not contain ';', '\"' or ']' characters "
            f"(connection-string / bracket-escape vectors in the DATABASE= segment). Got: {output_path!r}"
        )
    abs_path = str(Path(output_path).absolute())
    select_clause = build_select(table_or_query, None, None, None)
    return _ok(f"INSERT INTO [Excel 12.0;HDR=YES;DATABASE={abs_path}].[{sheet_name}$] {select_clause}")


def _query_adapter(adapter: Any, sql: str) -> Result:
    """Execute a SELECT on the adapter and return rows."""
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
        result = method(sql, **kwargs)
        if isinstance(result, QueryResult):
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


def _staging_xlsx_path(target: Path) -> Path:
    """Return a fresh, non-existing staging path beside ``target``."""
    return target.absolute().parent / f".{target.name}.{uuid4().hex}.tmp.xlsx"


def _cleanup_staging(staged: Path) -> None:
    """Remove the temporary xlsx path we created; never the pre-existing target."""
    try:
        staged.unlink(missing_ok=True)
    except OSError:
        pass


def _finalize_staged_xlsx(
    staged: Path,
    target: Path,
    output_path: str,
    on_progress: ExportProgress | None,
    affected: Any,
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

    # xlsx routing: AccessAdapter uses DoCmd; probe-gated SQL fallback for DAO/ADO
    if format == "xlsx":
        target = Path(output_path)
        staged = _staging_xlsx_path(target)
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
            return _finalize_staged_xlsx(staged, target, output_path, on_progress, affected)
        if IisamProviderProbe.is_excel_provider_registered():
            if sheet_name_sanitized is None:
                return _err("Sheet name sanitization failed")
            sql_result = _build_iisam_insert_sql(table_or_query, str(staged), sheet_name_sanitized)
            if isinstance(sql_result, Err):
                return sql_result
            sql = sql_result.data  # type: ignore[union-attr]
            try:
                affected = adapter.execute_raw_sql(sql)
            except Exception as exc:
                _cleanup_staging(staged)
                return operation_error(exc, "xlsx export failed")
            return _finalize_staged_xlsx(staged, target, output_path, on_progress, affected)
        msg = (
            "xlsx export on this backend requires either the 'access' "
            "backend or the ACE Excel IISAM provider. Install Microsoft "
            "Access Database Engine 2016 Redistributable, or reconnect "
            "with the 'access' backend."
        )
        return _err(msg)

    try:
        # Fetch the data using the adapter directly
        sql = build_select(table_or_query, None, None, None)
        result = _query_adapter(adapter, sql)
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
                        if on_progress is not None and written_rows % _EXPORT_PROGRESS_EVERY_ROWS == 0:
                            on_progress(written_rows, total_rows, f"Exported {written_rows} rows")
            if on_progress is not None and written_rows > 0 and written_rows % _EXPORT_PROGRESS_EVERY_ROWS != 0:
                on_progress(written_rows, total_rows, f"Exported {written_rows} rows")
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


def _report_final_export_count(on_progress: ExportProgress | None, affected: Any) -> None:
    """Report the single notification an xlsx export can observe (one adapter call)."""
    if on_progress is not None and isinstance(affected, int) and affected > 0:
        on_progress(affected, affected, f"Exported {affected} rows")
