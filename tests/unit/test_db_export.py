"""Unit tests for application/db_export.py — CSV streaming, xlsx writing and staging."""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import pytest

from ms_access_mcp.application import db_export as db_export_module
from ms_access_mcp.application.db_export import export_data
from ms_access_mcp.backends.access import AccessAdapter
from ms_access_mcp.errors import Err, Ok
from ms_access_mcp.models import QueryResult


class TestCsvExportStreaming:
    def test_csv_streaming_preserves_exact_output_bytes(self, tmp_path):
        class StreamRows:
            def __init__(self):
                self.rows = [{"id": 1, "name": "Ada"}, {"id": 2, "name": "Zoë"}]

            def __iter__(self):
                return iter(self.rows)

            def __len__(self):
                raise AssertionError("CSV export must count while writing, not materialize rows")

            def __getitem__(self, _index):
                raise AssertionError("CSV export must stream rather than index the row set")

            def __deepcopy__(self, _memo):
                return self

        rows = StreamRows()

        class Adapter:
            def execute_query(self, sql, params=None, limit=None):
                assert sql == "SELECT * FROM [Users]"
                assert params is None and limit is None
                return QueryResult(success=True, rows=rows, count=2, columns=["id", "name"])

        output_path = tmp_path / "users.csv"
        result = export_data(
            Adapter(),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(output_path),
            format="csv",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 2
        assert output_path.read_bytes() == b"id,name\r\n1,Ada\r\n2,Zo\xc3\xab\r\n"


class _FakeAccessXlsxAdapter(AccessAdapter):
    def __init__(self, action):
        self._action = action
        self.calls: list[tuple[str, Path, str | None]] = []

    def export_table_to_xlsx(self, table_or_query, target_path, sheet_name=None):
        path = Path(target_path)
        self.calls.append((table_or_query, path, sheet_name))
        return self._action(path)


class TestXlsxExportS2:
    def test_docmd_success_is_staged_verified_and_moved_into_place(self, tmp_path):
        def write(path: Path) -> int:
            path.write_bytes(b"workbook-bytes")
            return 7

        adapter = _FakeAccessXlsxAdapter(write)
        target = tmp_path / "out.xlsx"
        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
            sheet_name="Data$",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 7
        assert target.read_bytes() == b"workbook-bytes"
        assert len(adapter.calls) == 1
        table, staged, sheet = adapter.calls[0]
        assert table == "Customers"
        assert staged != target
        assert staged.parent == target.parent
        assert sheet == "Data"
        assert list(tmp_path.iterdir()) == [target]

    def test_docmd_missing_file_returns_empty_error(self, tmp_path):
        adapter = _FakeAccessXlsxAdapter(lambda _path: 5)
        target = tmp_path / "out.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "file is empty" in result.message.lower()
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_docmd_zero_byte_file_returns_empty_error_and_cleans_staging(self, tmp_path):
        def write_empty(path: Path) -> int:
            path.write_bytes(b"")
            return 5

        adapter = _FakeAccessXlsxAdapter(write_empty)
        target = tmp_path / "out.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "file is empty" in result.message.lower()
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_docmd_failure_preserves_existing_target_and_sanitizes_message(self, tmp_path):
        def fail_after_partial(path: Path) -> int:
            path.write_bytes(b"partial")
            raise RuntimeError("COM failed; PWD=topsecret; State=1")

        adapter = _FakeAccessXlsxAdapter(fail_after_partial)
        target = tmp_path / "out.xlsx"
        target.write_bytes(b"old-workbook")

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "topsecret" not in result.message
        assert "PWD=" not in result.message
        assert target.read_bytes() == b"old-workbook"
        assert list(tmp_path.iterdir()) == [target]

    def test_docmd_empty_staging_preserves_existing_target(self, tmp_path):
        def write_empty(path: Path) -> int:
            path.write_bytes(b"")
            return 5

        adapter = _FakeAccessXlsxAdapter(write_empty)
        target = tmp_path / "out.xlsx"
        target.write_bytes(b"old-workbook")

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "file is empty" in result.message.lower()
        assert target.read_bytes() == b"old-workbook"
        assert list(tmp_path.iterdir()) == [target]

    def test_docmd_pre_existing_zero_byte_placeholder_is_replaced(self, tmp_path):
        def write(path: Path) -> int:
            path.write_bytes(b"fresh-workbook")
            return 5

        adapter = _FakeAccessXlsxAdapter(write)
        target = tmp_path / "out.xlsx"
        target.touch()

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 5
        assert target.read_bytes() == b"fresh-workbook"
        assert list(tmp_path.iterdir()) == [target]

    def test_access_path_does_not_require_openpyxl(self, tmp_path, monkeypatch):
        """PRESERVE: the Access DoCmd route writes the workbook without openpyxl."""
        monkeypatch.setitem(sys.modules, "openpyxl", None)

        def write(path: Path) -> int:
            path.write_bytes(b"access-workbook")
            return 2

        adapter = _FakeAccessXlsxAdapter(write)
        target = tmp_path / "out.xlsx"
        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 2
        assert target.read_bytes() == b"access-workbook"


class _FakeRowsAdapter:
    """Non-Access adapter exposing the same row source as CSV/JSON."""

    def __init__(self, rows, count=None, error: Exception | None = None):
        self.rows = rows
        self.count = len(rows) if count is None else count
        self.error = error
        self.sqls: list[tuple[str, object, object]] = []

    def execute_query(self, sql, params=None, limit=None):
        self.sqls.append((sql, params, limit))
        if self.error is not None:
            raise self.error
        return QueryResult(success=True, rows=self.rows, count=self.count, columns=[])


class _FakeDaoAdapter:
    """Returns dates as text unless the caller asks for native ones, like ``DaoAdapter``."""

    def execute_query(self, sql, params=None, limit=None, native_dates=False):
        zoned = datetime(2023, 1, 1, 8, 30, tzinfo=UTC)
        rows = [{"when": zoned if native_dates else zoned.isoformat()}]
        return QueryResult(success=True, rows=rows, count=1, columns=["when"])


class _FailedQueryAdapter:
    def execute_query(self, sql, params=None, limit=None):
        return QueryResult(success=False, rows=[], count=0, columns=[], error="no such table: Nope")


@pytest.mark.parametrize("export_format", ["csv", "json", "xlsx"])
def test_a_failed_query_is_an_error_and_writes_nothing(tmp_path, export_format):
    target = tmp_path / f"out.{export_format}"

    result = export_data(
        _FailedQueryAdapter(),
        policy=None,
        allowed_dirs=[tmp_path],
        table_or_query="Nope",
        output_path=str(target),
        format=export_format,
    )

    assert isinstance(result, Err)
    assert "no such table: Nope" in result.message
    assert list(tmp_path.iterdir()) == []


def _export_dao(tmp_path, export_format):
    target = tmp_path / f"out.{export_format}"
    result = export_data(
        _FakeDaoAdapter(),
        policy=None,
        allowed_dirs=[tmp_path],
        table_or_query="Orders",
        output_path=str(target),
        format=export_format,
    )
    assert isinstance(result, Ok), result
    return target


def test_xlsx_asks_dao_for_real_dates_and_drops_the_time_zone(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    workbook = openpyxl.load_workbook(_export_dao(tmp_path, "xlsx"))
    try:
        cell = workbook.active["A2"]
        assert (cell.value, cell.data_type) == (datetime(2023, 1, 1, 8, 30), "d")
    finally:
        workbook.close()


@pytest.mark.parametrize("export_format", ["csv", "json"])
def test_csv_and_json_keep_dao_dates_as_text(tmp_path, export_format):
    assert "2023-01-01T08:30:00+00:00" in _export_dao(tmp_path, export_format).read_text(encoding="utf-8-sig")


class TestXlsxExportOpenpyxlNonAccess:
    def test_dates_before_the_excel_epoch_are_text(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        target = tmp_path / "out.xlsx"

        result = export_data(
            _FakeRowsAdapter([{"when": datetime(1850, 5, 4)}, {"when": date(1850, 5, 4)}]),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Old",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        workbook = openpyxl.load_workbook(target)
        try:
            assert [row[0].value for row in workbook.active.iter_rows(min_row=2)] == ["1850-05-04T00:00:00", "1850-05-04"]
        finally:
            workbook.close()

    def test_money_is_a_number_and_non_finite_numbers_are_text(self, tmp_path):
        """A Currency column must be summable; NaN and infinity have no xlsx number form."""
        openpyxl = pytest.importorskip("openpyxl")
        values = [Decimal("32.3800"), Decimal("-0.01"), Decimal("NaN"), float("inf")]
        target = tmp_path / "out.xlsx"

        result = export_data(
            _FakeRowsAdapter([{"price": value} for value in values]),
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Prices",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        workbook = openpyxl.load_workbook(target)
        try:
            cells = [row[0] for row in workbook.active.iter_rows(min_row=2)]
            assert [(cell.value, cell.data_type) for cell in cells] == [
                (32.38, "n"),
                (-0.01, "n"),
                ("NaN", "s"),
                ("inf", "s"),
            ]
        finally:
            workbook.close()

    def test_writes_sheet_header_rows_and_value_types(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        rows = [
            {
                "id": 1,
                "name": "Ada",
                "active": True,
                "born": datetime(2020, 1, 2, 3, 4, 5),
                "day": date(2020, 1, 2),
                "clock": time(3, 4, 5),
                "empty": None,
                "price": Decimal("12.34"),
                "blob": b"hi",
                "formula": "=1+1",
            },
            {
                "id": 2.5,
                "name": "Zoë",
                "active": False,
                "born": datetime(2021, 2, 3, 4, 5, 6),
                "day": date(2021, 2, 3),
                "clock": time(4, 5, 6),
                "empty": None,
                "price": Decimal("0.10"),
                "blob": b"\xff",
                "formula": "plain",
            },
        ]
        adapter = _FakeRowsAdapter(rows)
        target = tmp_path / "out.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
            sheet_name="Data",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 2
        assert adapter.sqls == [("SELECT * FROM [Customers]", None, None)]
        assert list(tmp_path.iterdir()) == [target]

        workbook = openpyxl.load_workbook(target, data_only=False)
        try:
            assert workbook.sheetnames == ["Data"]
            sheet = workbook["Data"]
            assert [cell.value for cell in sheet[1]] == list(rows[0].keys())
            assert all(cell.data_type == "s" for cell in sheet[1])
            assert sheet.max_row == 3
            assert sheet.cell(2, 1).value == 1 and sheet.cell(2, 1).data_type == "n"
            assert sheet.cell(3, 1).value == 2.5 and sheet.cell(3, 1).data_type == "n"
            assert sheet.cell(2, 2).value == "Ada" and sheet.cell(2, 2).data_type == "s"
            assert sheet.cell(2, 3).value is True and sheet.cell(2, 3).data_type == "b"
            assert sheet.cell(3, 3).value is False and sheet.cell(3, 3).data_type == "b"
            assert sheet.cell(2, 4).value == datetime(2020, 1, 2, 3, 4, 5)
            assert sheet.cell(2, 4).data_type == "d"
            assert sheet.cell(2, 5).value == datetime(2020, 1, 2)
            assert sheet.cell(2, 5).data_type == "d"
            assert sheet.cell(2, 6).value == time(3, 4, 5)
            assert sheet.cell(2, 6).data_type == "d"
            assert sheet.cell(2, 7).value is None and sheet.cell(2, 7).data_type == "n"
            assert sheet.cell(2, 8).value == 12.34 and sheet.cell(2, 8).data_type == "n"
            assert sheet.cell(2, 9).value == "b'hi'" and sheet.cell(2, 9).data_type == "s"
            assert sheet.cell(2, 10).value == "=1+1" and sheet.cell(2, 10).data_type == "s"
        finally:
            workbook.close()

    def test_leading_equals_text_is_stored_as_text(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        adapter = _FakeRowsAdapter([{"v": "=SUM(A1:A2)"}, {"v": "=1+1"}])
        target = tmp_path / "formula.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        workbook = openpyxl.load_workbook(target, data_only=False)
        try:
            sheet = workbook.active
            assert sheet.title == "Sheet1"
            assert sheet["A2"].value == "=SUM(A1:A2)"
            assert sheet["A2"].data_type == "s"
            assert sheet["A3"].value == "=1+1"
            assert sheet["A3"].data_type == "s"
        finally:
            workbook.close()

    def test_row_count_is_the_real_number_of_rows_written(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        adapter = _FakeRowsAdapter([{"id": 1}, {"id": 2}], count=99)
        target = tmp_path / "count.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Ok)
        assert result.rowcount == 2
        workbook = openpyxl.load_workbook(target)
        try:
            assert workbook.active.max_row == 3
        finally:
            workbook.close()

    def test_reuses_build_select_quoting_and_csv_progress(self, tmp_path, monkeypatch):
        recorded: list[tuple[int, int | None, str]] = []
        rows = [{"id": 1}, {"id": 2}, {"id": 3}]
        adapter = _FakeRowsAdapter(rows, count=3)
        target = tmp_path / "progress.xlsx"
        monkeypatch.setattr(db_export_module, "_EXPORT_PROGRESS_EVERY_ROWS", 2)

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Order Details",
            output_path=str(target),
            format="xlsx",
            on_progress=lambda progress, total, message: recorded.append((progress, total, message)),
        )

        assert isinstance(result, Ok)
        assert adapter.sqls == [("SELECT * FROM [Order Details]", None, None)]
        assert recorded == [
            (2, 3, "Exported 2 rows"),
            (3, 3, "Exported 3 rows"),
        ]

    def test_missing_openpyxl_names_the_extra_and_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setitem(sys.modules, "openpyxl", None)
        adapter = _FakeRowsAdapter([{"id": 1}])
        target = tmp_path / "out.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        message = result.message.lower()
        assert "xlsx" in message
        assert "openpyxl" in message
        assert "extra" in message
        assert "install" in message
        assert adapter.sqls == []
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_illegal_character_returns_error_without_half_written_file(self, tmp_path):
        adapter = _FakeRowsAdapter([{"id": 1, "bad": "oops\x01text"}])
        target = tmp_path / "illegal.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "xlsx" in result.message.lower()
        assert "character" in result.message.lower()
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_illegal_character_preserves_existing_target(self, tmp_path):
        adapter = _FakeRowsAdapter([{"id": 1, "bad": "oops\x01text"}])
        target = tmp_path / "existing.xlsx"
        target.write_bytes(b"old-workbook")

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "character" in result.message.lower()
        assert target.read_bytes() == b"old-workbook"
        assert list(tmp_path.iterdir()) == [target]

    def test_over_row_limit_returns_clear_error_and_cleans_staging(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_export_module, "_XLSX_MAX_ROWS", 3)
        adapter = _FakeRowsAdapter([{"id": 1}, {"id": 2}, {"id": 3}])
        target = tmp_path / "too-many.xlsx"

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        message = result.message.lower()
        assert "limit" in message
        assert "3" in result.message
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_row_source_failure_preserves_existing_target_and_cleans_staging(self, tmp_path):
        adapter = _FakeRowsAdapter([], error=RuntimeError("query failed; PWD=topsecret"))
        target = tmp_path / "out.xlsx"
        target.write_bytes(b"old-workbook")

        result = export_data(
            adapter,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Users",
            output_path=str(target),
            format="xlsx",
        )

        assert isinstance(result, Err)
        assert "topsecret" not in result.message
        assert target.read_bytes() == b"old-workbook"
        assert list(tmp_path.iterdir()) == [target]
