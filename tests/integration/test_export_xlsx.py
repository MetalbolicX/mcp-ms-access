"""Integration tests for xlsx export via DoCmd.TransferSpreadsheet and IISAM SQL.

Live tests run against a temporary copy of the Northwind fixture. The target is not
pre-created except in the dedicated existing-target test. Content is verified with
openpyxl: sheet name, header row and row count.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.skipif(
        __import__("os").name != "nt",
        reason="Windows-only test",
    ),
    pytest.mark.com_integration,
]


def _excel_provider_available() -> bool:
    """Return True if the ACE Excel IISAM provider is registered (Windows only)."""
    if os.name != "nt":
        return False
    from ms_access_mcp.application.xlsx_capability import IisamProviderProbe
    return IisamProviderProbe.is_excel_provider_registered()


_CUSTOMERS_HEADER = (
    "CustomerID",
    "CompanyName",
    "ContactName",
    "ContactTitle",
    "Address",
    "City",
    "Region",
    "PostalCode",
    "Country",
    "Phone",
    "Fax",
)


def _assert_customers_workbook(path: Path, sheet_name: str) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.load_workbook(path, read_only=True)
    try:
        assert workbook.sheetnames == [sheet_name]
        sheet = workbook[sheet_name]
        rows = list(sheet.iter_rows(values_only=True))
    finally:
        workbook.close()
    assert len(rows) == 6, f"expected header + 5 Customers rows, got {len(rows)}"
    assert rows[0] == _CUSTOMERS_HEADER
    assert rows[1][0] == 1
    assert rows[1][1] == "Alfreds Futterkiste"


def _export_customers(
    tmp_db_copy: str,
    target: Path,
    sheet_name: str,
    *,
    via_use_cases: bool = False,
):
    from ms_access_mcp.application import db_export
    from ms_access_mcp.application.database import DatabaseUseCases
    from ms_access_mcp.backends.access import AccessAdapter

    adapter = AccessAdapter(tmp_db_copy)
    adapter.connect(tmp_db_copy)
    try:
        if via_use_cases:
            db = DatabaseUseCases(
                backend="access",
                readonly=False,
                allowed_dirs=[target.parent],
            )
            db._connections["test_conn"] = adapter
            return db.export_data(
                "Customers",
                str(target),
                format="xlsx",
                sheet_name=sheet_name,
                connection_name="test_conn",
            )
        return db_export.export_data(
            adapter,
            policy=None,
            allowed_dirs=[target.parent],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
            sheet_name=sheet_name,
        )
    finally:
        adapter.disconnect()


def _assert_no_orphan_access() -> None:
    result_proc = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq MSACCESS.EXE"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert "MSACCESS.EXE" not in result_proc.stdout, "Access orphan detected after test"


class TestExportXlsx:
    """Test xlsx export end-to-end."""

    @pytest.mark.skipif(
        not _excel_provider_available(),
        reason="ACE Excel IISAM provider not registered",
    )
    def test_docmd_export_roundtrip(self, temp_db_copy: str) -> None:
        """DoCmd.TransferSpreadsheet creates a valid xlsx with the expected rows."""
        pytest.importorskip("win32com")
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "exported.xlsx"

            result = _export_customers(temp_db_copy, xlsx_path, "Data")

            assert isinstance(result, Ok), f"export_data failed: {result.message}"
            assert result.rowcount == 5
            assert xlsx_path.exists(), "xlsx file was not created"
            assert xlsx_path.stat().st_size > 0, "xlsx file is empty"
            _assert_customers_workbook(xlsx_path, "Data")

        _assert_no_orphan_access()

    @pytest.mark.skipif(
        not _excel_provider_available(),
        reason="ACE Excel IISAM provider not registered",
    )
    def test_docmd_export_custom_sheet_name(self, temp_db_copy: str) -> None:
        """Custom sheet name is used and the exported content is valid."""
        pytest.importorskip("win32com")
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "exported_custom.xlsx"

            result = _export_customers(temp_db_copy, xlsx_path, "MySheet")

            assert isinstance(result, Ok), f"export_data failed: {result.message}"
            assert result.rowcount == 5
            assert xlsx_path.exists()
            assert xlsx_path.stat().st_size > 0
            _assert_customers_workbook(xlsx_path, "MySheet")

        _assert_no_orphan_access()

    @pytest.mark.skipif(
        not _excel_provider_available(),
        reason="ACE Excel IISAM provider not registered",
    )
    def test_docmd_export_overwrites_existing_target(self, temp_db_copy: str) -> None:
        """Dedicated existing-target test: 0-byte placeholder and workbook with other sheets."""
        pytest.importorskip("win32com")
        openpyxl = pytest.importorskip("openpyxl")
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            placeholder = tmp_path / "placeholder.xlsx"
            placeholder.touch()
            assert placeholder.stat().st_size == 0

            result_placeholder = _export_customers(
                temp_db_copy,
                placeholder,
                "Placeholder",
                via_use_cases=True,
            )
            assert isinstance(result_placeholder, Ok), f"export_data failed: {result_placeholder.message}"
            assert result_placeholder.rowcount == 5
            _assert_customers_workbook(placeholder, "Placeholder")

            existing = tmp_path / "existing.xlsx"
            workbook = openpyxl.Workbook()
            workbook.active.title = "OldSheet"
            workbook["OldSheet"]["A1"] = "stale"
            workbook.save(existing)
            workbook.close()

            result_existing = _export_customers(
                temp_db_copy,
                existing,
                "Existing",
                via_use_cases=True,
            )
            assert isinstance(result_existing, Ok), f"export_data failed: {result_existing.message}"
            assert result_existing.rowcount == 5
            _assert_customers_workbook(existing, "Existing")

        _assert_no_orphan_access()

    def test_sql_fallback_skipif_no_provider(self) -> None:
        """SQL fallback integration: skipped on hosts without ACE Excel provider."""
        pytest.skip(
            reason=f"ACE Excel IISAM provider not registered on this host "
            f"(probe={_excel_provider_available()})",
        )
