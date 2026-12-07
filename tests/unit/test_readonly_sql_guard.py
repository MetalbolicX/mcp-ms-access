"""Read-only session SQL guard (S10).

Pins the read-only contract end to end through public seams only:

* the pure classifier (``application.sql_builder.is_read_query``),
* ``DatabaseUseCases.query_data`` on a read-only session: a non-read statement is
  rejected with exactly ``Only SELECT queries are allowed on a read-only
  connection`` before the adapter sees any SQL,
* ``QueryAnalyzerService.analyze`` when it executes (``dry_run=False``): the same
  rejection, and a SELECT still reaches the adapter unchanged,
* a writable session is not affected (current behavior pinned),
* the ODBC backend opens the driver handle read-only for a read-only session and
  keeps the writable handle exactly as it was.

Adapters are faked at the adapter seam (never at ``DatabaseUseCases``), so the real
facade, policy, dispatch and envelope code all run.
"""

from __future__ import annotations

from typing import Any

import pytest

from ms_access_mcp.application.analysis import QueryAnalyzerService
from ms_access_mcp.application.database import DatabaseUseCases, Err, Ok
from ms_access_mcp.application.sql_builder import is_read_query
from ms_access_mcp.backends.odbc import OdbcAdapter
from ms_access_mcp.models import QueryResult

READ_ONLY_MESSAGE = "Only SELECT queries are allowed on a read-only connection"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _RecordingAdapter:
    """Fake adapter that records every SQL statement handed to it."""

    def __init__(self) -> None:
        self.executed: list[tuple[str, Any, Any]] = []

    def execute_query(self, sql: str, params: Any = None, limit: Any = None) -> QueryResult:
        self.executed.append((sql, params, limit))
        rows = [{"id": 1}]
        return QueryResult(success=True, rows=rows, count=len(rows), columns=["id"])

    def get_tables(self) -> list[Any]:
        return []


def _session(adapter: Any, *, readonly: bool = True) -> DatabaseUseCases:
    db = DatabaseUseCases(readonly=readonly)
    db._connections["default"] = adapter
    return db


class _FakeOdbcConnection:
    """Minimal pyodbc connection stand-in: opening only records the call."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Pure classifier
# ---------------------------------------------------------------------------


class TestReadQueryClassifierAccepts:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM T",
            "select id from t",
            "   \n\t SELECT 1",
            "((SELECT * FROM T))",
            "TRANSFORM Count(*) AS n SELECT x FROM T GROUP BY x PIVOT y",
            "PARAMETERS pText Text; SELECT * FROM T WHERE f = [pText]",
            "select 'into' AS x FROM T",
            "SELECT [into] FROM T",
            "SELECT * FROM T;",
        ],
        ids=[
            "select",
            "lowercase-select",
            "leading-whitespace",
            "leading-parens",
            "transform",
            "parameters-then-select",
            "into-inside-string-literal",
            "into-as-bracketed-name",
            "single-trailing-separator",
        ],
    )
    def test_accepted(self, sql: str):
        assert is_read_query(sql) is True

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1;",
            "SELECT 1 ;  ",
            "SELECT 'a;b' FROM T",
            "SELECT [into] FROM T",
            "SELECT `into` FROM T",
            "SELECT 'it''s' AS x FROM T",
            'SELECT "abc" FROM T',
            "(SELECT 1)",
            "TRANSFORM Count(x) SELECT y FROM T GROUP BY y PIVOT z",
            "\u00a0\u00a0SELECT 1",
            "\u3000SELECT 1",
            "\ufeffSELECT 1",
            "\u200bSELECT 1",
            "\x00SELECT 1",
        ],
        ids=[
            "trailing-separator",
            "trailing-separator-and-spaces",
            "semicolon-inside-string",
            "into-as-bracketed-name",
            "into-as-backticked-name",
            "doubled-quote-escape",
            "double-quoted-literal",
            "leading-parens",
            "transform-pivot",
            "leading-nbsp",
            "leading-ideographic-space",
            "leading-bom",
            "leading-zero-width-space",
            "leading-nul",
        ],
    )
    def test_adversarial_accepted(self, sql: str):
        assert is_read_query(sql) is True


class TestReadQueryClassifierRejects:
    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO T (id) VALUES (1)",
            "update t set x = 1",
            "DELETE FROM T",
            "CREATE TABLE T (id INTEGER)",
            "DROP TABLE T",
            "ALTER TABLE T ADD COLUMN c INTEGER",
            "SELECT * INTO T2 FROM T",
            "SELECT a FROM T; DELETE FROM T",
            "EXEC sp_something",
            "EXECUTE something",
            "PARAMETERS pText Text",
            "",
            "   \n\t ",
        ],
        ids=[
            "insert",
            "update",
            "delete",
            "create-table",
            "drop-table",
            "alter-table",
            "select-into",
            "second-statement",
            "exec",
            "execute",
            "parameters-without-statement",
            "empty",
            "whitespace-only",
        ],
    )
    def test_rejected(self, sql: str):
        assert is_read_query(sql) is False

    @pytest.mark.parametrize(
        "sql",
        [
            "/* x */ DELETE FROM T",
            "-- x\nDELETE FROM T",
            "DELETE FROM T /* x */",
            "/* SELECT */ DELETE FROM T",
            "(DELETE FROM T)",
            "((DELETE FROM T))",
            "(SELECT 1); DELETE FROM T",
            "select*into t2 from t",
            "SELECT a INTO [T2] FROM T",
            "SELECT a FROM (SELECT b INTO T2 FROM T)",
            "SELECT a FROM T UNION SELECT b FROM T INTO X",
            "SELECT 1; ; DELETE FROM T",
            "SELECT 1; [DELETE FROM T]",
            "PARAMETERS a Text; DELETE FROM T",
            "EXEC MyQuery",
            "EXECUTE MyQuery",
            "{call MyProc}",
            "MyQuery",
            "PROCEDURE q AS SELECT 1",
            "CREATE PROCEDURE q AS SELECT 1",
            "\ufeffDELETE FROM T",
        ],
        ids=[
            "leading-block-comment",
            "leading-line-comment",
            "trailing-block-comment",
            "comment-naming-select",
            "wrapped-delete",
            "double-wrapped-delete",
            "wrapped-select-then-delete",
            "select-into-no-spaces",
            "select-into-bracketed-target",
            "select-into-in-subquery",
            "select-into-after-union",
            "double-separator-then-delete",
            "bracketed-second-statement",
            "parameters-then-delete",
            "exec-saved-query",
            "execute-saved-query",
            "odbc-call-escape",
            "bare-saved-query-name",
            "procedure-definition",
            "create-procedure",
            "leading-bom-delete",
        ],
    )
    def test_adversarial_rejected(self, sql: str):
        assert is_read_query(sql) is False


# ---------------------------------------------------------------------------
# query_data on a read-only session
# ---------------------------------------------------------------------------


def test_query_data_rejects_delete_before_it_reaches_the_adapter():
    """A read-only session rejects DELETE with the exact message and no SQL sent."""
    adapter = _RecordingAdapter()

    result = _session(adapter).query_data("DELETE FROM T")

    assert isinstance(result, Err)
    assert result.message == READ_ONLY_MESSAGE
    assert adapter.executed == []


def test_query_data_rejects_select_into_before_it_reaches_the_adapter():
    adapter = _RecordingAdapter()

    result = _session(adapter).query_data("SELECT * INTO T2 FROM T")

    assert isinstance(result, Err)
    assert result.message == READ_ONLY_MESSAGE
    assert adapter.executed == []


def test_query_data_still_runs_select_on_a_read_only_session():
    """Existing SELECT behavior and results are unchanged."""
    adapter = _RecordingAdapter()

    result = _session(adapter).query_data("SELECT id FROM T")

    assert isinstance(result, Ok)
    assert result.data == [{"id": 1}]
    assert result.rowcount == 1
    assert adapter.executed == [("SELECT id FROM T", None, None)]


def test_query_data_runs_a_bom_prefixed_select_unchanged():
    """A leading BOM must not turn a legitimate SELECT into a rejection."""
    adapter = _RecordingAdapter()

    result = _session(adapter).query_data("\ufeffSELECT id FROM T")

    assert isinstance(result, Ok)
    assert adapter.executed == [("\ufeffSELECT id FROM T", None, None)]


def test_query_data_rejects_a_bom_prefixed_delete_before_it_reaches_the_adapter():
    """Skipping leading noise must never make a write shape acceptable."""
    adapter = _RecordingAdapter()

    result = _session(adapter).query_data("\ufeffDELETE FROM T")

    assert isinstance(result, Err)
    assert result.message == READ_ONLY_MESSAGE
    assert adapter.executed == []


# ---------------------------------------------------------------------------
# analyze_query on a read-only session (execute path only)
# ---------------------------------------------------------------------------


def test_analyze_query_rejects_non_read_statement_before_execution():
    """``SELECT ... INTO`` parses as SELECT, so the guard must stop it before execution."""
    adapter = _RecordingAdapter()

    result = QueryAnalyzerService.analyze(
        sql="SELECT * INTO T2 FROM T",
        params=None,
        db_use_cases=_session(adapter),
        dry_run=False,
    )

    assert result["success"] is False
    assert result["error"] == READ_ONLY_MESSAGE
    assert result["timing"]["executed"] is False
    assert result["timing"]["error"] == READ_ONLY_MESSAGE
    assert adapter.executed == []


def test_analyze_query_still_executes_select_on_a_read_only_session():
    adapter = _RecordingAdapter()

    result = QueryAnalyzerService.analyze(
        sql="SELECT id FROM T",
        params=None,
        db_use_cases=_session(adapter),
        dry_run=False,
    )

    assert result["success"] is True
    assert result["timing"]["executed"] is True
    assert result["timing"]["rowcount"] == 1
    assert adapter.executed == [("SELECT id FROM T", None, None)]


def test_analyze_query_does_not_touch_the_adapter_on_a_dry_run():
    """A dry run never executes SQL, so the guard has nothing to reject."""
    adapter = _RecordingAdapter()

    result = QueryAnalyzerService.analyze(
        sql="SELECT id FROM T",
        params=None,
        db_use_cases=_session(adapter),
        dry_run=True,
    )

    assert result["success"] is True
    assert "timing" not in result
    assert adapter.executed == []


# ---------------------------------------------------------------------------
# Writable session is not affected (pin current behavior)
# ---------------------------------------------------------------------------


def test_writable_session_query_data_still_passes_non_select_sql_through():
    adapter = _RecordingAdapter()

    result = _session(adapter, readonly=False).query_data("DELETE FROM T")

    assert isinstance(result, Ok)
    assert adapter.executed == [("DELETE FROM T", None, None)]


# ---------------------------------------------------------------------------
# ODBC backend: read-only driver handle
# ---------------------------------------------------------------------------


def test_odbc_readonly_session_passes_readonly_to_pyodbc_connect(monkeypatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_connect(conn_str: str, **kwargs: Any) -> _FakeOdbcConnection:
        calls.append((conn_str, kwargs))
        return _FakeOdbcConnection()

    monkeypatch.setattr("ms_access_mcp.backends.odbc.pyodbc.connect", fake_connect)
    adapter = OdbcAdapter("readonly.accdb")

    adapter.connect("readonly.accdb", readonly=True)

    expected = "DBQ=readonly.accdb;DRIVER={Microsoft Access Driver (*.mdb, *.accdb)}"
    assert calls == [(expected, {"readonly": True})]
    assert adapter.connected is True


def test_odbc_writable_session_connect_is_unchanged(monkeypatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_connect(conn_str: str, **kwargs: Any) -> _FakeOdbcConnection:
        calls.append((conn_str, kwargs))
        return _FakeOdbcConnection()

    monkeypatch.setattr("ms_access_mcp.backends.odbc.pyodbc.connect", fake_connect)
    adapter = OdbcAdapter("writable.accdb")

    adapter.connect("writable.accdb")

    expected = "DBQ=writable.accdb;DRIVER={Microsoft Access Driver (*.mdb, *.accdb)}"
    assert calls == [(expected, {})]
    assert adapter.connected is True


# ---------------------------------------------------------------------------
# Session wiring: the read-only policy reaches the ODBC handle
# ---------------------------------------------------------------------------


def _wire_odbc_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    """Point ``DatabaseUseCases.open_database`` at a real adapter and a fake driver."""
    db_path = tmp_path / "session.accdb"
    db_path.touch()
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_connect(conn_str: str, **kwargs: Any) -> _FakeOdbcConnection:
        calls.append((conn_str, kwargs))
        return _FakeOdbcConnection()

    monkeypatch.setattr("ms_access_mcp.backends.odbc.pyodbc.connect", fake_connect)
    monkeypatch.setattr(
        "ms_access_mcp.application.database.BackendSelector.get_adapter",
        lambda **_kwargs: OdbcAdapter(str(db_path)),
    )
    monkeypatch.setattr("ms_access_mcp.credentials.resolve_password", lambda _path: None)
    # The session backup machinery writes outside tmp_path; keep this test pure.
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.detect_orphaned_backup",
        lambda _path: None,
    )
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.create_session_backup",
        lambda _path: Ok(data={"backup_path": "unused"}),
    )
    return str(db_path), calls


def test_read_only_session_opens_odbc_handle_read_only(monkeypatch, tmp_path):
    db_path, calls = _wire_odbc_open(monkeypatch, tmp_path)

    result = DatabaseUseCases(readonly=True, allowed_dirs=[tmp_path]).open_database(db_path)

    assert isinstance(result, Ok)
    expected = f"DBQ={db_path};DRIVER={{Microsoft Access Driver (*.mdb, *.accdb)}}"
    assert calls == [(expected, {"readonly": True})]


def test_writable_session_opens_odbc_handle_unchanged(monkeypatch, tmp_path):
    db_path, calls = _wire_odbc_open(monkeypatch, tmp_path)

    result = DatabaseUseCases(readonly=False, allowed_dirs=[tmp_path]).open_database(db_path)

    assert isinstance(result, Ok)
    expected = f"DBQ={db_path};DRIVER={{Microsoft Access Driver (*.mdb, *.accdb)}}"
    assert calls == [(expected, {})]
