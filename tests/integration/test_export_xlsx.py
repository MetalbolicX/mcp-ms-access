"""Integration tests for xlsx export.

Access uses DoCmd.TransferSpreadsheet; DAO and ODBC read rows through the backend
and write the workbook with openpyxl. Live tests run against a temporary copy of
the Northwind fixture. Content is verified with openpyxl: sheet name, header row,
row count and typed values.
"""

from __future__ import annotations

import datetime
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.skipif(
        os.name != "nt",
        reason="Windows-only test",
    ),
    pytest.mark.com_integration,
]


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

_ORDERS_HEADER = (
    "OrderID",
    "CustomerID",
    "EmployeeID",
    "OrderDate",
    "RequiredDate",
    "ShippedDate",
    "ShipVia",
    "Freight",
    "ShipName",
    "ShipCity",
    "ShipRegion",
    "ShipPostalCode",
    "ShipCountry",
)


def _assert_customers_workbook(path: Path, sheet_name: str) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.load_workbook(path, data_only=False)
    try:
        assert workbook.sheetnames == [sheet_name]
        sheet = workbook[sheet_name]
        assert [cell.value for cell in sheet[1]] == list(_CUSTOMERS_HEADER)
        assert all(cell.data_type == "s" for cell in sheet[1])
        rows = list(sheet.iter_rows(values_only=True))
        assert len(rows) == 6, f"expected header + 5 Customers rows, got {len(rows)}"
        assert sheet.max_row == 6
        assert isinstance(rows[1][0], int) and rows[1][0] == 1
        assert sheet.cell(row=2, column=1).data_type == "n"
        assert isinstance(rows[1][1], str) and rows[1][1] == "Alfreds Futterkiste"
        assert sheet.cell(row=2, column=2).data_type == "s"
        assert rows[1][6] is None, "empty Region cell must stay empty"
        assert rows[2][0] == 2
    finally:
        workbook.close()


def _assert_orders_workbook(path: Path, sheet_name: str) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.load_workbook(path, data_only=False)
    try:
        assert workbook.sheetnames == [sheet_name]
        sheet = workbook[sheet_name]
        assert [cell.value for cell in sheet[1]] == list(_ORDERS_HEADER)
        assert sheet.max_row == 7, "expected header + 6 Orders rows"
        assert isinstance(sheet["A2"].value, int) and sheet["A2"].value == 1
        assert sheet["A2"].data_type == "n"
        assert sheet["B2"].value is None
        assert sheet["D2"].value == datetime.datetime(2023, 1, 1)
        assert sheet["D2"].data_type == "d"
        assert sheet["H2"].value == 32.38
        assert sheet["H2"].data_type == "n"
    finally:
        workbook.close()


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


def _export_with_adapter(adapter, tmp_db_copy: str, target: Path, table: str, sheet_name: str):
    from ms_access_mcp.application import db_export

    adapter.connect(tmp_db_copy)
    try:
        return db_export.export_data(
            adapter,
            policy=None,
            allowed_dirs=[target.parent],
            table_or_query=table,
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

    def test_dao_export_roundtrip(self, temp_db_copy: str) -> None:
        """DAO reads rows through the backend and openpyxl writes the workbook."""
        pytest.importorskip("win32com")
        from ms_access_mcp.backends.dao import DaoAdapter
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "dao.xlsx"

            result = _export_with_adapter(
                DaoAdapter(temp_db_copy), temp_db_copy, xlsx_path, "Customers", "CustomersData"
            )

            assert isinstance(result, Ok), f"export_data failed: {result.message}"
            assert result.rowcount == 5
            assert xlsx_path.stat().st_size > 0
            _assert_customers_workbook(xlsx_path, "CustomersData")

        _assert_no_orphan_access()

    def test_odbc_export_roundtrip(self, temp_db_copy: str) -> None:
        """ODBC reads rows through the backend and openpyxl writes the workbook."""
        pytest.importorskip("pyodbc")
        from ms_access_mcp.backends.odbc import OdbcAdapter
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "odbc.xlsx"

            result = _export_with_adapter(
                OdbcAdapter(temp_db_copy), temp_db_copy, xlsx_path, "Customers", "OdbcData"
            )

            assert isinstance(result, Ok), f"export_data failed: {result.message}"
            assert result.rowcount == 5
            assert xlsx_path.stat().st_size > 0
            _assert_customers_workbook(xlsx_path, "OdbcData")

        _assert_no_orphan_access()

    def test_odbc_export_preserves_date_and_decimal_types(self, temp_db_copy: str) -> None:
        """ODBC dates stay dates and Currency (Decimal) values stay numbers."""
        pytest.importorskip("pyodbc")
        from ms_access_mcp.backends.odbc import OdbcAdapter
        from ms_access_mcp.errors import Ok

        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "odbc_orders.xlsx"

            result = _export_with_adapter(
                OdbcAdapter(temp_db_copy), temp_db_copy, xlsx_path, "Orders", "OrdersData"
            )

            assert isinstance(result, Ok), f"export_data failed: {result.message}"
            assert result.rowcount == 6
            assert xlsx_path.stat().st_size > 0
            _assert_orders_workbook(xlsx_path, "OrdersData")

        _assert_no_orphan_access()
