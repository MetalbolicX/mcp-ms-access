"""Unit tests for application/db_export.py — connection-string hardening.

Plan 057 — SQL injection hardening for the application-layer export path.
"""

from __future__ import annotations

from pathlib import Path

from ms_access_mcp.application import db_export as db_export_module
from ms_access_mcp.application.db_export import _build_iisam_insert_sql, export_data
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


class TestBuildIisamInsertSqlConnectionStringHardening:
    r"""Connection string must not allow path-injection via ';' or '"' characters.

    The IISAM connection string format is:
        [Excel 12.0;HDR=YES;DATABASE=<abs_path>].[<sheet>$]
    A path containing ';' can inject additional connection properties, e.g.
        C:\out;HDR=NO\x.mdb  ->  DATABASE=C:\out;HDR=NO  (HDR overridden!)
    A path containing '"' can close the DATABASE value early and inject.
    """

    def test_path_with_semicolon_is_rejected(self):
        """A path containing ';' in any segment must be rejected before interpolation."""
        result = _build_iisam_insert_sql("Users", r"C:\out;HDR=NO\data.xlsx", "Sheet1")
        # Must return Err (path validation failure)
        assert isinstance(result, Err), (
            f"Expected Err for path with semicolon, got {type(result).__name__}: {result!r}"
        )
        assert "semicolon" in result.message.lower() or ";" in result.message

    def test_path_with_quote_is_rejected(self):
        """A path containing '"' must be rejected before interpolation."""
        result = _build_iisam_insert_sql("Users", r'C:\out"file\data.xlsx', "Sheet1")
        assert isinstance(result, Err), (
            f"Expected Err for path with quote, got {type(result).__name__}: {result!r}"
        )
        assert '"' in result.message

    def test_legal_path_unchanged(self):
        """A legal path without special characters is interpolated normally."""
        result = _build_iisam_insert_sql("Users", r"C:\exports\data.xlsx", "Sheet1")
        # Result must be Ok(str) and contain the absolute path
        assert isinstance(result, Ok), f"Expected Ok, got {type(result).__name__}: {result!r}"
        sql = result.data  # type: ignore[union-attr]
        assert r"C:\exports\data.xlsx" in sql
        assert "INSERT INTO" in sql
        assert "[Sheet1$]" in sql

    def test_closing_bracket_in_path_is_rejected(self):
        result = _build_iisam_insert_sql("t", r"C:\tmp\we]ird\out.xlsx", "Sheet1")
        assert isinstance(result, Err)

    def test_spaced_apostrophe_path_is_accepted(self):
        result = _build_iisam_insert_sql("t", r"C:\my dir\it's out.xlsx", "Sheet1")
        assert isinstance(result, Ok)
        assert r"DATABASE=C:\my dir\it's out.xlsx" in result.data


class _FakeAccessXlsxAdapter(AccessAdapter):
    def __init__(self, action):
        self._action = action
        self.calls: list[tuple[str, Path, str | None]] = []

    def export_table_to_xlsx(self, table_or_query, target_path, sheet_name=None):
        path = Path(target_path)
        self.calls.append((table_or_query, path, sheet_name))
        return self._action(path)


class _FakeSqlXlsxAdapter:
    def __init__(self, action):
        self._action = action
        self.sql_calls: list[str] = []

    def execute_raw_sql(self, sql: str) -> int:
        self.sql_calls.append(sql)
        return self._action(_staging_path_from_sql(sql))


def _staging_path_from_sql(sql: str) -> Path:
    marker = "DATABASE="
    start = sql.index(marker) + len(marker)
    end = sql.index("].", start)
    return Path(sql[start:end])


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

    def test_sql_fallback_success_is_staged_and_moved_into_place(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_export_module.IisamProviderProbe, "_cached", True)

        def write(path: Path) -> int:
            path.write_bytes(b"sql-workbook")
            return 4

        adapter = _FakeSqlXlsxAdapter(write)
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
        assert result.rowcount == 4
        assert target.read_bytes() == b"sql-workbook"
        assert len(adapter.sql_calls) == 1
        sql = adapter.sql_calls[0]
        assert "].[Data$]" in sql
        assert str(target) not in sql
        assert list(tmp_path.iterdir()) == [target]

    def test_sql_fallback_missing_or_empty_file_returns_empty_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_export_module.IisamProviderProbe, "_cached", True)
        target = tmp_path / "out.xlsx"

        missing = _FakeSqlXlsxAdapter(lambda _path: 3)
        result_missing = export_data(
            missing,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )
        assert isinstance(result_missing, Err)
        assert "file is empty" in result_missing.message.lower()
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

        empty = _FakeSqlXlsxAdapter(lambda path: (path.write_bytes(b""), 3)[1])
        result_empty = export_data(
            empty,
            policy=None,
            allowed_dirs=[tmp_path],
            table_or_query="Customers",
            output_path=str(target),
            format="xlsx",
        )
        assert isinstance(result_empty, Err)
        assert "file is empty" in result_empty.message.lower()
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    def test_sql_fallback_failure_preserves_existing_target(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_export_module.IisamProviderProbe, "_cached", True)

        def fail_after_partial(path: Path) -> int:
            path.write_bytes(b"partial")
            raise RuntimeError("SQL failed; PWD=topsecret; State=1")

        adapter = _FakeSqlXlsxAdapter(fail_after_partial)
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
        assert target.read_bytes() == b"old-workbook"
        assert list(tmp_path.iterdir()) == [target]
