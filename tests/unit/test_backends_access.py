"""Tests for AccessAdapter export_table_to_xlsx (DoCmd path)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest


class TestAccessAdapterExportTableToXlsx:
    """Test AccessAdapter.export_table_to_xlsx via fake dispatcher."""

    def test_docmd_transfer_spreadsheet_called_with_correct_args(self) -> None:
        """DoCmd.TransferSpreadsheet is called with acExport=1 and the named Excel XML constant 10."""
        import sys

        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

        from ms_access_mcp.backends.access import AC_SPREADSHEET_TYPE_EXCEL12_XML, AccessAdapter

        assert AC_SPREADSHEET_TYPE_EXCEL12_XML == 10

        # Capture what DoCmd.TransferSpreadsheet receives
        captured_args: list[tuple] = []

        docmd_mock = MagicMock()
        docmd_mock.TransferSpreadsheet = lambda *args, **kwargs: captured_args.append((args, kwargs))

        # Create a mock dispatcher with access_app as a plain attribute (not a property)
        mock_dispatcher = MagicMock()
        mock_app = MagicMock()
        mock_app.DoCmd = docmd_mock
        mock_dispatcher.access_app = mock_app

        # Create adapter with __new__ to bypass __init__
        adapter = AccessAdapter.__new__(AccessAdapter)
        adapter._db_path = "fake.accdb"
        adapter._dispatcher = mock_dispatcher
        adapter._connected = True

        # Override call to run synchronously
        def fake_call(fn):
            return fn()

        adapter._dispatcher.call = fake_call

        # Call the method we're testing
        adapter.export_table_to_xlsx("Users", "C:\\temp\\output.xlsx")

        # Assert DoCmd.TransferSpreadsheet was called
        assert len(captured_args) == 1
        args, kwargs = captured_args[0]

        # args[0] = acExport = 1
        # args[1] = acSpreadsheetTypeExcel12Xml = 10
        # args[2] = table_or_query = "Users"
        # args[3] = target_path = "C:\\temp\\output.xlsx"
        # args[4] = hasfieldnames = True
        assert args[0] == 1  # acExport
        assert args[1] == AC_SPREADSHEET_TYPE_EXCEL12_XML == 10
        assert args[2] == "Users"
        assert args[3] == "C:\\temp\\output.xlsx"
        assert args[4] is True  # hasfieldnames

    def test_sheet_name_is_passed_as_range(self) -> None:
        """A requested sheet name is passed as the DoCmd Range argument."""
        import sys

        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

        from ms_access_mcp.backends.access import AccessAdapter

        captured_args: list[tuple] = []
        docmd_mock = MagicMock()
        docmd_mock.TransferSpreadsheet = lambda *args, **kwargs: captured_args.append((args, kwargs))
        mock_dispatcher = MagicMock()
        mock_app = MagicMock()
        mock_app.DoCmd = docmd_mock
        mock_app.DCount = lambda expr, domain: 5
        mock_dispatcher.access_app = mock_app

        adapter = AccessAdapter.__new__(AccessAdapter)
        adapter._db_path = "fake.accdb"
        adapter._dispatcher = mock_dispatcher
        adapter._connected = True
        adapter._dispatcher.call = lambda fn: fn()

        adapter.export_table_to_xlsx("Customers", "C:\\temp\\output.xlsx", "MySheet")

        args, _kwargs = captured_args[0]
        assert len(args) == 6
        assert args[5] == "MySheet"

    def test_docmd_exception_propagates_instead_of_returning_zero(self) -> None:
        """A failed TransferSpreadsheet must not be swallowed as rowcount 0."""
        import sys

        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

        from ms_access_mcp.backends.access import AccessAdapter

        docmd_mock = MagicMock()
        docmd_mock.TransferSpreadsheet = MagicMock(side_effect=RuntimeError("COM failure"))
        mock_dispatcher = MagicMock()
        mock_app = MagicMock()
        mock_app.DoCmd = docmd_mock
        mock_dispatcher.access_app = mock_app

        adapter = AccessAdapter.__new__(AccessAdapter)
        adapter._db_path = "fake.accdb"
        adapter._dispatcher = mock_dispatcher
        adapter._connected = True
        adapter._dispatcher.call = lambda fn: fn()

        with pytest.raises(RuntimeError, match="COM failure"):
            adapter.export_table_to_xlsx("Customers", "C:\\temp\\output.xlsx")

    def test_returns_record_count_from_docmd(self) -> None:
        """export_table_to_xlsx returns the exported row count from Access."""
        import sys

        sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

        from ms_access_mcp.backends.access import AccessAdapter

        docmd_mock = MagicMock()
        docmd_mock.TransferSpreadsheet = lambda *args, **kwargs: None

        mock_dispatcher = MagicMock()
        mock_app = MagicMock()
        mock_app.DoCmd = docmd_mock
        mock_app.DCount = lambda expr, domain: 42
        mock_dispatcher.access_app = mock_app

        adapter = AccessAdapter.__new__(AccessAdapter)
        adapter._db_path = "fake.accdb"
        adapter._dispatcher = mock_dispatcher
        adapter._connected = True

        def fake_call(fn):
            return fn()

        adapter._dispatcher.call = fake_call

        result = adapter.export_table_to_xlsx("Users", "C:\\temp\\output.xlsx")
        assert result == 42


class TestTrustedLocationsPassthrough:
    def test_wrapper_invokes_operation_without_registry_mutation(self):
        from ms_access_mcp.backends.access.trusted_locations import trusted_locations_wrap

        calls = []

        def operation(value):
            calls.append(value)
            return value + 1

        assert trusted_locations_wrap(operation, 4) == 5
        assert calls == [4]
