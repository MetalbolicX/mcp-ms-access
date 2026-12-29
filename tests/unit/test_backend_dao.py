"""Characterization tests for ms_access_mcp.backends.dao (plan 014).

The DAO seam is constructor injection: ``DaoAdapter(db_path, dispatcher=...)``
drives a ``ComDispatcher`` protocol (``start`` / ``open_dao_database`` /
``close_dao_database`` / ``call`` / ``current_db`` / ``is_connected``).
These tests inject a fake dispatcher + fake DAO Database/Recordset graph the
same way ``test_odbc_adapter.py`` fakes its driver boundary — no real
Access/COM is ever touched.

Tests marked ``# characterization: documents current swallow behavior`` pin
behavior the code exhibits TODAY (error swallowing, per-op failure
continuation), not what it ideally should do.
"""

from __future__ import annotations

import sys
from typing import Any, cast

import pytest

from ms_access_mcp.backends.dao import DaoAdapter, DaoOperationError, DaoSession
from ms_access_mcp.backends.dispatcher import DAO_DB_FAIL_ON_ERROR

# ---------------------------------------------------------------------------
# Fake DAO boundary
# ---------------------------------------------------------------------------


class FakeComError(Exception):
    """Simulates a DAO/COM failure."""


class FakeField:
    def __init__(self, name: str, value: Any = None) -> None:
        self.Name = name
        self.Value = value


class FakeFieldCollection:
    """Fields over the recordset's CURRENT row (DAO semantics)."""

    def __init__(self, recordset: FakeRecordset) -> None:
        self._rs = recordset

    @property
    def Count(self) -> int:
        if self._rs.fail_fields_at_eof and self._rs.EOF:
            raise FakeComError("Fields unavailable at EOF")
        return len(self._rs._keys)

    def __call__(self, index: int) -> FakeField:
        name = self._rs._keys[index]
        row = self._rs._rows[self._rs._pos] if self._rs._pos < len(self._rs._rows) else {}
        return FakeField(name, row.get(name))


class FakeRecordset:
    """Recordset over a list of row dicts."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        field_names: list[str] | None = None,
        fail_fields_at_eof: bool = False,
    ) -> None:
        self._rows = rows or []
        self._keys = field_names if field_names is not None else (list(self._rows[0].keys()) if self._rows else [])
        self._pos = 0
        self.fail_fields_at_eof = fail_fields_at_eof
        self.closed = False
        self._fields = FakeFieldCollection(self)

    @property
    def EOF(self) -> bool:
        return self._pos >= len(self._rows)

    @property
    def Fields(self) -> FakeFieldCollection:
        return self._fields

    def MoveNext(self) -> None:
        self._pos += 1

    def Close(self) -> None:
        self.closed = True


class FakeRelation:
    def __init__(self, name: str, table: str, foreign_table: str) -> None:
        self.Name = name
        self.Table = table
        self.ForeignTable = foreign_table


class FakeRelations:
    def __init__(self, relations: list[FakeRelation] | None = None) -> None:
        self._relations = relations or []
        self.deleted: list[str] = []

    @property
    def Count(self) -> int:
        return len(self._relations)

    def __call__(self, index: int) -> FakeRelation:
        return self._relations[index]

    def Delete(self, name: str) -> None:
        self.deleted.append(name)
        self._relations = [r for r in self._relations if r.Name != name]


class FakeTableDefField:
    def __init__(self, name: str) -> None:
        self.Name = name


class FakeTableDef:
    def __init__(
        self,
        name: str,
        attributes: int = 0,
        connect: str = "",
        source_table: str = "",
    ) -> None:
        self.Name = name
        self.Attributes = attributes
        self.Connect = connect
        self.SourceTableName = source_table
        self._fields: dict[str, FakeTableDefField] = {}
        self.refreshed = False

    def Fields(self, name: str) -> FakeTableDefField:
        if name not in self._fields:
            self._fields[name] = FakeTableDefField(name)
        return self._fields[name]

    def RefreshLink(self) -> None:
        self.refreshed = True


class FakeTableDefs:
    """Keyed by the current name, like DAO, so renaming a TableDef is visible."""

    def __init__(self, tdefs: list[FakeTableDef] | None = None) -> None:
        self._tdefs: list[FakeTableDef] = list(tdefs or [])
        self.appended: list[FakeTableDef] = []
        self.deleted: list[str] = []

    @property
    def Count(self) -> int:
        return len(self._tdefs)

    @property
    def names(self) -> list[str]:
        return [t.Name for t in self._tdefs]

    def __call__(self, key: int | str) -> FakeTableDef:
        if isinstance(key, int):
            return self._tdefs[key]
        for tdef in self._tdefs:
            if tdef.Name.casefold() == key.casefold():
                return tdef
        raise FakeComError(f"Item not found: {key}")

    def Append(self, tdef: FakeTableDef) -> None:
        self.appended.append(tdef)
        self._tdefs.append(tdef)

    def Delete(self, name: str) -> None:
        self.deleted.append(name)
        self._tdefs = [t for t in self._tdefs if t.Name != name]


class FakeQueryDef:
    def __init__(self, name: str, sql: str = "") -> None:
        self.Name = name
        self.SQL = sql
        self.Connect = ""


class FakeQueryDefs:
    def __init__(self) -> None:
        self._qdefs: dict[str, FakeQueryDef] = {}
        self.appended: list[FakeQueryDef] = []
        self.deleted: list[str] = []
        self.fail_lookup = False
        self.fail_listing = False

    @property
    def Count(self) -> int:
        return len(self._qdefs)

    def __call__(self, name: int | str) -> FakeQueryDef:
        if isinstance(name, int):
            return list(self._qdefs.values())[name]
        if self.fail_lookup:
            raise FakeComError(f"QueryDef '{name}' not found")
        if name not in self._qdefs:
            self._qdefs[name] = FakeQueryDef(name)
        return self._qdefs[name]

    def Append(self, qdef: FakeQueryDef) -> None:
        self.appended.append(qdef)
        self._qdefs[qdef.Name] = qdef

    def Delete(self, name: str) -> None:
        self.deleted.append(name)
        if name not in self._qdefs:
            raise FakeComError(f"QueryDef '{name}' not found")
        self._qdefs.pop(name)

    def __iter__(self):
        if self.fail_listing:
            raise FakeComError("QueryDefs listing failed")
        return iter(self._qdefs.values())


class FakeDb:
    """Fake DAO Database: records Execute SQL, scripts COM failures."""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.records_affected = 1
        self.recordset_rows: list[dict[str, Any]] | None = None
        self.recordset_field_names: list[str] | None = None
        self.fail_fields_at_eof = False
        self.last_recordset: FakeRecordset | None = None
        self.fail_pred: Any = None  # callable(sql) -> bool, True means raise
        self.fail_open_recordset = False
        self.relations = FakeRelations()
        self.table_defs = FakeTableDefs()
        self.query_defs = FakeQueryDefs()

    def Execute(self, sql: str, options: int = 0) -> None:
        assert options == DAO_DB_FAIL_ON_ERROR
        if self.fail_pred is not None and self.fail_pred(sql):
            raise FakeComError(f"DAO Execute failed: {sql}")
        self.executed.append(sql)

    @property
    def RecordsAffected(self) -> int:
        return self.records_affected

    def OpenRecordset(self, sql: str) -> FakeRecordset:
        if self.fail_open_recordset:
            raise FakeComError(f"OpenRecordset failed: {sql}")
        self.last_recordset = FakeRecordset(
            self.recordset_rows,
            self.recordset_field_names,
            fail_fields_at_eof=self.fail_fields_at_eof,
        )
        return self.last_recordset

    def CreateQueryDef(self, name: str, sql: str) -> FakeQueryDef:
        qdef = FakeQueryDef(name, sql)
        self.query_defs.Append(qdef)
        return qdef

    @property
    def QueryDefs(self) -> FakeQueryDefs:
        return self.query_defs

    @property
    def Relations(self) -> FakeRelations:
        return self.relations

    @property
    def TableDefs(self) -> FakeTableDefs:
        return self.table_defs

    def CreateTableDef(
        self, name: str, attributes: int = 0, source_table: str = "", connect: str = ""
    ) -> FakeTableDef:
        return FakeTableDef(name, attributes, connect, source_table)


class FakeDispatcher:
    """Drop-in for ComDispatcher at the DaoAdapter seam.

    Starts disconnected by default (like the real dispatcher); a successful
    ``open_dao_database`` hands out the fake handle. Pass ``connected=True``
    for a dispatcher that already holds a handle.
    """

    def __init__(self, connected: bool = False) -> None:
        self._db: FakeDb | None = FakeDb() if connected else None
        self.started = 0
        self.open_calls: list[tuple[str, str, bool]] = []
        self.close_calls = 0
        self.shutdown_calls = 0
        self.create_calls: list[tuple[str, str]] = []
        self.unhealthy_marked = False
        self.fail_open: Exception | None = None
        self.fail_close: Exception | None = None
        self.fail_create: Exception | None = None

    @property
    def db(self) -> FakeDb:
        """The fake handle; only valid while the dispatcher is connected."""
        assert self._db is not None, "dispatcher is not connected"
        return self._db

    # -- ComDispatcher protocol -------------------------------------------

    def start(self) -> None:
        self.started += 1

    def open_dao_database(self, db_path: str, password: str = "", read_only: bool = False) -> FakeDb:
        self.open_calls.append((db_path, password, read_only))
        if self.fail_open is not None:
            raise self.fail_open
        if self._db is None:
            self._db = FakeDb()
        return self._db

    def close_dao_database(self) -> None:
        self.close_calls += 1
        if self.fail_close is not None:
            raise self.fail_close
        self._db = None

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def create_dao_database(self, db_path: str, *, format: str = "accdb") -> None:
        self.create_calls.append((db_path, format))
        if self.fail_create is not None:
            raise self.fail_create

    def call(self, fn: Any) -> Any:
        return fn()

    @property
    def current_db(self) -> FakeDb:
        return self.db

    def is_connected(self) -> bool:
        return self._db is not None

    def mark_unhealthy(self) -> None:
        self.unhealthy_marked = True


@pytest.fixture
def dispatcher() -> FakeDispatcher:
    """A dispatcher that already holds a handle (adapter ops work directly)."""
    return FakeDispatcher(connected=True)


def _make_adapter(dispatcher: FakeDispatcher, path: str = "C:\\db\\test.accdb") -> DaoAdapter:
    """Construct a DaoAdapter around the fake boundary (structural, not nominal)."""
    return DaoAdapter(path, dispatcher=cast(Any, dispatcher))


@pytest.fixture
def adapter(dispatcher: FakeDispatcher) -> DaoAdapter:
    return _make_adapter(dispatcher)


# ---------------------------------------------------------------------------
# Connection lifecycle
# ---------------------------------------------------------------------------


class TestLifecycle:
    def test_fresh_adapter_not_connected(self, adapter: DaoAdapter):
        assert adapter.is_connected() is False

    def test_connect_opens_database(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        adapter.connect()

        assert adapter.is_connected() is True
        assert dispatcher.started == 1
        assert dispatcher.open_calls == [("C:\\db\\test.accdb", "", False)]

    def test_connect_with_password_and_path_override(self, dispatcher: FakeDispatcher):
        adapter = _make_adapter(dispatcher, path="C:\\db\\old.accdb")
        adapter.connect(db_path="C:\\db\\new.accdb", password="secret")

        assert dispatcher.open_calls == [("C:\\db\\new.accdb", "secret", False)]
        assert adapter.is_connected() is True

    def test_connect_failure_raises_dao_operation_error(self, dispatcher: FakeDispatcher):
        dispatcher.fail_open = FakeComError("engine unavailable")
        adapter = _make_adapter(dispatcher)

        with pytest.raises(DaoOperationError) as exc_info:
            adapter.connect()

        assert "DAO connect failed for C:\\db\\test.accdb" in str(exc_info.value)
        assert isinstance(exc_info.value.cause, FakeComError)
        assert adapter.is_connected() is False
        assert dispatcher.unhealthy_marked is True
        assert dispatcher.shutdown_calls == 0

    def test_failed_connect_shuts_down_owned_dispatcher(self, monkeypatch: pytest.MonkeyPatch):
        from ms_access_mcp.backends import dao

        owned = FakeDispatcher()
        owned.fail_open = FakeComError("engine unavailable")
        monkeypatch.setattr(dao, "ComDispatcher", lambda: owned)
        adapter = DaoAdapter("C:\\db\\owned.accdb")

        with pytest.raises(DaoOperationError):
            adapter.connect()

        assert owned.shutdown_calls == 1

    def test_disconnect_closes_database(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        adapter.connect()
        adapter.disconnect()

        assert adapter.is_connected() is False
        assert dispatcher.close_calls == 1
        assert dispatcher.shutdown_calls == 0

    def test_disconnect_shuts_down_owned_dispatcher_after_close(self, monkeypatch: pytest.MonkeyPatch):
        events: list[str] = []

        class OwnedDispatcher(FakeDispatcher):
            def close_dao_database(self) -> None:
                events.append("close_database")
                super().close_dao_database()

            def shutdown(self) -> None:
                events.append("shutdown")
                super().shutdown()

        from ms_access_mcp.backends import dao

        owned = OwnedDispatcher(connected=True)
        monkeypatch.setattr(dao, "ComDispatcher", lambda: owned)
        adapter = DaoAdapter("C:\\db\\owned.accdb")
        adapter.disconnect()

        assert events == ["close_database", "shutdown"]

    def test_disconnect_is_idempotent(self, adapter: DaoAdapter):
        adapter.disconnect()
        adapter.disconnect()  # must not raise

        assert adapter.is_connected() is False

    def test_disconnect_swallows_close_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher, caplog: pytest.LogCaptureFixture):
        # characterization: documents current swallow behavior — a failing
        # close_dao_database is logged as a warning and swallowed; the adapter
        # still transitions to disconnected.
        adapter.connect()
        dispatcher.fail_close = FakeComError("close exploded")

        with caplog.at_level("WARNING"):
            adapter.disconnect()

        assert adapter.is_connected() is False
        assert any("close_dao_database failed" in r.message for r in caplog.records)

    def test_create_database_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        assert adapter.create_database("C:\\db\\new.accdb") is True
        assert dispatcher.create_calls == [("C:\\db\\new.accdb", "accdb")]

    def test_create_database_mdb_format(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        assert adapter.create_database("C:\\db\\new.mdb", format="mdb") is True
        assert dispatcher.create_calls == [("C:\\db\\new.mdb", "mdb")]

    def test_create_database_explicit_accdb_format(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        assert adapter.create_database("C:\\db\\new.accdb", format="accdb") is True
        assert dispatcher.create_calls == [("C:\\db\\new.accdb", "accdb")]

    def test_create_database_failure_raises_dao_operation_error(self, dispatcher: FakeDispatcher):
        dispatcher.fail_create = FakeComError("create failed")
        adapter = _make_adapter(dispatcher)

        with pytest.raises(DaoOperationError) as exc_info:
            adapter.create_database("C:\\db\\new.accdb")

        assert "DAO create_database failed for C:\\db\\new.accdb" in str(exc_info.value)
        assert isinstance(exc_info.value.cause, FakeComError)
        assert adapter.is_connected() is False
        assert dispatcher.unhealthy_marked is True


# ---------------------------------------------------------------------------
# Row CRUD
# ---------------------------------------------------------------------------


class TestRowCrud:
    def test_iter_query_yields_ordered_chunks_incrementally(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        dispatcher.db.recordset_rows = [{"id": row_id} for row_id in range(5)]
        opened = []
        original_open = dispatcher.db.OpenRecordset
        dispatcher.db.OpenRecordset = lambda sql: opened.append(original_open(sql)) or opened[-1]

        chunks = adapter.iter_query("SELECT id FROM t", chunk=2)

        assert next(chunks) == [{"id": 0}, {"id": 1}]
        assert opened[0]._pos == 2
        assert next(chunks) == [{"id": 2}, {"id": 3}]
        assert next(chunks) == [{"id": 4}]
        with pytest.raises(StopIteration):
            next(chunks)

    def test_execute_query_not_connected(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        result = adapter.execute_query("SELECT 1")

        assert result.success is False
        assert result.rows == []
        assert result.count == 0
        assert result.columns == []
        assert result.error == "Not connected"

    def test_execute_query_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.recordset_rows = [{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}]

        result = adapter.execute_query("SELECT id, name FROM t")

        assert result.success is True
        assert result.count == 2
        assert result.columns == ["id", "name"]
        assert result.rows == [{"id": 1, "name": "alpha"}, {"id": 2, "name": "beta"}]

    @pytest.mark.parametrize(
        ("sql", "expected_prefix"),
        [
            ("select id from t", "SELECT TOP 5"),
            ("select distinct id from t", "SELECT DISTINCT TOP 5"),
            ("SELECT DISTINCTROW id FROM t", None),
            ("UPDATE t SET id = 1", None),
        ],
    )
    def test_execute_query_limit_rewrites_select_and_slices_all_results(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher, sql: str, expected_prefix: str | None
    ):
        dispatcher.db.recordset_rows = [{"id": row_id} for row_id in range(20)]
        executed: list[str] = []
        original_open = dispatcher.db.OpenRecordset

        def record_open(query: str):
            executed.append(query)
            return original_open(query)

        dispatcher.db.OpenRecordset = record_open

        result = adapter.execute_query(sql, limit=5)

        assert result.success is True
        assert len(result.rows) == 5
        assert result.count == 5
        if expected_prefix is None:
            assert executed == [sql]
        else:
            assert executed[0].upper().startswith(expected_prefix)

    def test_execute_query_empty_recordset(self, adapter: DaoAdapter):
        result = adapter.execute_query("SELECT 1")

        assert result.success is True
        assert result.rows == []
        assert result.count == 0
        assert result.columns == []

    def test_execute_query_empty_recordset_preserves_fields(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.recordset_field_names = ["F1", "F2"]

        result = adapter.execute_query("SELECT F1, F2 FROM t WHERE 1=0")

        assert result.success is True
        assert result.columns == ["F1", "F2"]
        assert result.rows == []
        assert result.count == 0
        assert dispatcher.db.last_recordset is not None
        assert dispatcher.db.last_recordset.closed is True

    def test_execute_query_empty_recordset_falls_back_when_fields_throw(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        dispatcher.db.fail_fields_at_eof = True

        result = adapter.execute_query("SELECT COUNT(*)")

        assert result.success is True
        assert result.columns == []
        assert result.rows == []
        assert result.count == 0
        assert dispatcher.db.last_recordset is not None
        assert dispatcher.db.last_recordset.closed is True

    def test_execute_query_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_open_recordset = True

        result = adapter.execute_query("SELECT 1")

        assert result.success is False
        assert result.error is not None and "OpenRecordset failed" in result.error
        assert result.rows == []
        assert result.count == 0

    # -- Parameter contract (DAO has no binding; non-empty params fail closed) --

    @pytest.mark.parametrize("params", [[1], [None], ("a", "b")], ids=["int", "none-element", "tuple"])
    def test_execute_query_rejects_nonempty_params_without_executing_sql(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher, params: list
    ):
        result = adapter.execute_query("SELECT id FROM t WHERE id = ?", params=params)

        assert result.success is False
        assert result.rows == []
        assert result.count == 0
        assert result.columns == []
        assert result.error is not None and "ODBC" in result.error
        # No recordset was ever opened, so no SQL ran.
        assert dispatcher.db.last_recordset is None

    @pytest.mark.parametrize("params", [None, []], ids=["none", "empty"])
    def test_execute_query_preserves_none_and_empty_params(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher, params: list | None
    ):
        dispatcher.db.recordset_rows = [{"id": 1}]

        result = adapter.execute_query("SELECT id FROM t", params=params)

        assert result.success is True
        assert result.rows == [{"id": 1}]

    def test_execute_query_rejects_params_even_when_disconnected(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        result = adapter.execute_query("SELECT 1", params=[1])

        assert result.success is False
        assert result.error is not None and "ODBC" in result.error

    def test_iter_query_rejects_nonempty_params(self, adapter: DaoAdapter):
        chunks = adapter.iter_query("SELECT id FROM t", params=[1])

        with pytest.raises(DaoOperationError) as exc_info:
            next(chunks)

        assert "ODBC" in str(exc_info.value)

    def test_insert_data_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.records_affected = 3

        result = adapter.insert_data("tbl", {"name": "O'Hara", "active": True, "score": 7})

        assert result.success is True
        assert result.affected == 3
        assert result.error is None
        assert dispatcher.db.executed == [
            "INSERT INTO [tbl] ([name], [active], [score]) VALUES ('O''Hara', -1, 7)"
        ]

    def test_insert_data_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("INSERT")

        result = adapter.insert_data("tbl", {"name": "x"})

        assert result.success is False
        assert result.error is not None and "Execute failed" in result.error
        assert result.affected == 0

    def test_insert_data_not_connected(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        result = adapter.insert_data("tbl", {"name": "x"})

        assert result.success is False
        assert result.error == "Not connected"
        assert result.affected == 0

    def test_update_data_with_dict_where(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.update_data("tbl", {"name": "new"}, {"id": 5})

        assert result.success is True
        assert result.affected == 1
        assert dispatcher.db.executed == ["UPDATE [tbl] SET [name] = 'new' WHERE [id] = 5"]

    def test_update_data_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("UPDATE")

        result = adapter.update_data("tbl", {"name": "new"})

        assert result.success is False
        assert result.affected == 0

    def test_update_data_string_where_sanitized(self, adapter: DaoAdapter):
        result = adapter.update_data("tbl", {"name": "x"}, "1=1; DROP TABLE t")

        assert result.success is False
        assert result.error is not None and "SQL injection blocked" in result.error
        assert result.affected == 0

    def test_delete_data_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.delete_data("tbl", {"id": 5})

        assert result.success is True
        assert result.affected == 1
        assert dispatcher.db.executed == ["DELETE FROM [tbl] WHERE [id] = 5"]

    def test_delete_data_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("DELETE")

        result = adapter.delete_data("tbl")

        assert result.success is False
        assert result.affected == 0

    def test_execute_raw_sql_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.records_affected = 4

        assert adapter.execute_raw_sql("UPDATE t SET a = 1") == 4

    def test_execute_raw_sql_not_connected_raises(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        with pytest.raises(RuntimeError, match="Not connected"):
            adapter.execute_raw_sql("SELECT 1")

    def test_execute_raw_sql_com_failure_propagates(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # characterization: documents current behavior — unlike the dict-returning
        # CRUD methods, execute_raw_sql does not wrap COM errors; the raw
        # exception propagates out of the dispatcher call.
        dispatcher.db.fail_pred = lambda sql: True

        with pytest.raises(FakeComError):
            adapter.execute_raw_sql("SELECT 1")


# ---------------------------------------------------------------------------
# Table / index DDL
# ---------------------------------------------------------------------------


class TestDdl:
    def test_create_table_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.create_table(
            "new_tbl",
            [
                {"name": "id", "type": "Long Integer", "primary_key": True, "is_autoincrement": True},
                {"name": "title", "type": "Text", "size": 100, "required": True},
            ],
        )

        assert result == {"success": True}
        assert dispatcher.db.executed == [
            "CREATE TABLE [new_tbl] ([id] INTEGER NOT NULL, [title] VARCHAR(100) NOT NULL, PRIMARY KEY ([id]))"
        ]

    def test_create_table_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("CREATE TABLE")

        result = adapter.create_table("new_tbl", [{"name": "a"}])

        assert result["success"] is False
        assert "DAO Execute failed" in result["error"]

    def test_create_table_multi_column_primary_key_keeps_requested_order(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        result = adapter.create_table(
            "multi_tbl",
            [
                {"name": "first", "type": "Long Integer", "primary_key": True},
                {"name": "middle", "type": "Text", "size": 20},
                {"name": "last", "type": "Long Integer", "primary_key": True},
            ],
        )

        assert result == {"success": True}
        assert dispatcher.db.executed == [
            "CREATE TABLE [multi_tbl] ([first] INTEGER NOT NULL, [middle] VARCHAR(20), "
            "[last] INTEGER NOT NULL, PRIMARY KEY ([first], [last]))"
        ]

    def test_create_table_table_level_primary_key_list_and_unknown_column(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        result = adapter.create_table(
            "list_tbl",
            [
                {"name": "alpha", "type": "Long Integer"},
                {"name": "beta", "type": "Long Integer"},
            ],
            primary_key=["beta", "alpha"],
        )
        assert result == {"success": True}
        assert dispatcher.db.executed == [
            "CREATE TABLE [list_tbl] ([alpha] INTEGER NOT NULL, [beta] INTEGER NOT NULL, "
            "PRIMARY KEY ([beta], [alpha]))"
        ]

        dispatcher.db.executed.clear()
        bad = adapter.create_table(
            "bad_tbl", [{"name": "alpha", "type": "Long Integer"}], primary_key=["missing"]
        )
        assert bad["success"] is False
        assert "missing" in bad["error"]
        assert dispatcher.db.executed == []

    def test_create_table_without_requested_key_has_no_primary_key(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        result = adapter.create_table("plain_tbl", [{"name": "alpha", "type": "Long Integer"}])

        assert result == {"success": True}
        assert dispatcher.db.executed == ["CREATE TABLE [plain_tbl] ([alpha] INTEGER)"]

    def test_delete_table_drops_referencing_relations_first(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.relations = FakeRelations(
            [
                FakeRelation("rel_keep", "other1", "other2"),
                FakeRelation("rel_drop_t", "tbl", "other"),
                FakeRelation("rel_drop_f", "other", "tbl"),
            ]
        )

        result = adapter.delete_table("tbl")

        assert result == {"success": True}
        assert sorted(dispatcher.db.relations.deleted) == ["rel_drop_f", "rel_drop_t"]
        assert dispatcher.db.executed == ["DROP TABLE [tbl]"]

    def test_delete_table_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("DROP TABLE")

        result = adapter.delete_table("tbl")

        assert result["success"] is False

    def test_create_index_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.create_index("tbl", "idx_name", ["a", "b"], unique=True, ignore_nulls=True)

        assert result == {"success": True}
        assert dispatcher.db.executed == [
            "CREATE UNIQUE INDEX [idx_name] ON [tbl] ([a], [b]) WITH IGNORE NULL"
        ]

    def test_create_index_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: "INDEX" in sql

        result = adapter.create_index("tbl", "idx", ["a"])

        assert result["success"] is False

    def test_drop_index_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.drop_index("tbl", "idx")

        assert result == {"success": True}
        assert dispatcher.db.executed == ["DROP INDEX [idx] ON [tbl]"]

    def test_drop_index_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.fail_pred = lambda sql: sql.startswith("DROP INDEX")

        result = adapter.drop_index("tbl", "idx")

        assert result["success"] is False


# ---------------------------------------------------------------------------
# alter_table — highest-risk method
# ---------------------------------------------------------------------------


class TestAlterTable:
    def test_not_connected(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        result = adapter.alter_table("tbl", [{"action": "drop_column", "params": {"name": "c"}}])

        assert result == {"success": False, "operations": [], "error": "Not connected"}

    def test_all_supported_actions_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.table_defs = FakeTableDefs([FakeTableDef("tbl")])

        operations = [
            {"action": "add_column", "params": {"name": "c1", "type": "Text", "size": 50}},
            {"action": "drop_column", "params": {"name": "c2"}},
            {"action": "modify_column", "params": {"name": "c3", "type": "Long Integer", "nullable": False}},
            {"action": "rename_table", "params": {"new_name": "tbl2"}},
            {"action": "rename_column", "params": {"name": "old", "new_name": "new"}},
        ]

        result = adapter.alter_table("tbl", operations)

        assert result["success"] is True
        assert [r["success"] for r in result["operations"]] == [True] * 5
        assert [r["action"] for r in result["operations"]] == [
            "add_column",
            "drop_column",
            "modify_column",
            "rename_table",
            "rename_column",
        ]
        assert dispatcher.db.executed == [
            "ALTER TABLE [tbl] ADD COLUMN [c1] VARCHAR(50) NULL",
            "ALTER TABLE [tbl] DROP COLUMN [c2]",
            "ALTER TABLE [tbl] ALTER COLUMN [c3] INTEGER NOT NULL",
        ]
        renamed_table = dispatcher.db.table_defs("tbl2")
        assert renamed_table.Name == "tbl2"
        assert renamed_table.Fields("old").Name == "new"

    def test_unknown_action_is_reported_per_op_and_continues(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # characterization: documents current behavior — an unknown action is
        # recorded as a per-op failure and the loop CONTINUES with the
        # remaining operations; overall success reflects every op.
        operations = [
            {"action": "bogus", "params": {}},
            {"action": "drop_column", "params": {"name": "c"}},
        ]

        result = adapter.alter_table("tbl", operations)

        assert result["success"] is False
        assert result["operations"][0] == {"action": "bogus", "success": False, "error": "Unknown action: bogus"}
        assert result["operations"][1]["success"] is True
        assert dispatcher.db.executed == ["ALTER TABLE [tbl] DROP COLUMN [c]"]

    def test_com_failure_in_one_op_continues_with_rest(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # characterization: documents current behavior — a COM failure inside
        # one operation is caught per-op (recorded as success=False) and does
        # NOT abort the remaining operations.
        dispatcher.db.fail_pred = lambda sql: "DROP COLUMN [bad]" in sql
        operations = [
            {"action": "drop_column", "params": {"name": "bad"}},
            {"action": "drop_column", "params": {"name": "good"}},
        ]

        result = adapter.alter_table("tbl", operations)

        assert result["success"] is False
        assert result["operations"][0]["success"] is False
        assert "DROP COLUMN [bad]" in result["operations"][0]["error"]
        assert result["operations"][1] == {"action": "drop_column", "success": True}
        assert dispatcher.db.executed == ["ALTER TABLE [tbl] DROP COLUMN [good]"]

    def test_rename_column_missing_field_raises_per_op(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # Empty TableDefs: any lookup raises KeyError, simulating a missing table.
        dispatcher.db.table_defs = FakeTableDefs([])
        operations = [{"action": "rename_column", "params": {"name": "old", "new_name": "new"}}]

        result = adapter.alter_table("tbl", operations)

        assert result["success"] is False
        assert "tbl" in result["operations"][0]["error"]


# ---------------------------------------------------------------------------
# Query CRUD
# ---------------------------------------------------------------------------


class TestQueryCrud:
    def test_create_query_not_connected(self):
        adapter = _make_adapter(FakeDispatcher())  # disconnected

        result = adapter.create_query("q1", "SELECT 1")

        assert result == {"success": False, "error": "Not connected"}

    def test_create_query_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        result = adapter.create_query("q1", "SELECT 1")

        assert result == {"success": True}
        assert len(dispatcher.db.query_defs.appended) == 1
        assert dispatcher.db.query_defs.appended[0].Name == "q1"
        assert dispatcher.db.query_defs.appended[0].SQL == "SELECT 1"

    def test_create_query_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # CreateQueryDef raising simulates the COM failure:
        dispatcher.db.CreateQueryDef = lambda name, sql: (_ for _ in ()).throw(FakeComError("append denied"))  # type: ignore[method-assign]

        result = adapter.create_query("q1", "SELECT 1")

        assert result["success"] is False
        assert result["error"] == "append denied"

    def test_create_query_existing_name_is_error_and_keeps_sql(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        assert adapter.create_query("q1", "SELECT 1") == {"success": True}

        result = adapter.create_query("q1", "SELECT 2")

        assert result["success"] is False
        assert "already exists" in result["error"].lower()
        assert dispatcher.db.query_defs("q1").SQL == "SELECT 1"

    def test_create_query_only_succeeds_when_query_really_exists_with_sql(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        dispatcher.db.CreateQueryDef = lambda name, sql: FakeQueryDef(name, sql)  # type: ignore[method-assign]

        result = adapter.create_query("q1", "SELECT 1")

        assert result["success"] is False
        assert "not found" in result["error"].lower() or "not created" in result["error"].lower()

    def test_create_query_listing_failure_before_create_is_error_and_creates_nothing(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        dispatcher.db.query_defs.fail_listing = True

        result = adapter.create_query("q1", "SELECT 1")

        assert result["success"] is False
        assert "listing failed" in result["error"].lower()
        assert "q1" not in dispatcher.db.query_defs._qdefs
        assert dispatcher.db.query_defs.appended == []

    def test_create_query_listing_failure_after_create_reports_may_have_been_created(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        original_create = dispatcher.db.CreateQueryDef

        def create_then_fail(name: str, sql: str) -> FakeQueryDef:
            qdef = original_create(name, sql)
            dispatcher.db.query_defs.fail_listing = True
            return qdef

        dispatcher.db.CreateQueryDef = create_then_fail  # type: ignore[method-assign]

        result = adapter.create_query("q1", "SELECT 1")

        assert result["success"] is False
        error = result["error"].lower()
        assert "q1" in error
        assert "may have been created" in error
        assert "could not be checked" in error
        assert "q1" in dispatcher.db.query_defs._qdefs

    def test_create_query_accepts_access_sql_formatting(
        self, adapter: DaoAdapter, dispatcher: FakeDispatcher
    ):
        original_create = dispatcher.db.CreateQueryDef

        def rewrite(name: str, sql: str) -> FakeQueryDef:
            return original_create(name, "SELECT [CustomerID]\r\nFROM Customers;\r\n")

        dispatcher.db.CreateQueryDef = rewrite  # type: ignore[method-assign]

        result = adapter.create_query("q1", "SELECT [CustomerID] FROM [Customers]")

        assert result == {"success": True}

    def test_set_query_sql_happy_path(self, adapter: DaoAdapter):
        adapter.create_query("q1", "SELECT 1")

        result = adapter.set_query_sql("q1", "SELECT 2")

        assert result == {"success": True}

    def test_set_query_sql_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.query_defs.fail_lookup = True

        result = adapter.set_query_sql("missing", "SELECT 2")

        assert result["success"] is False
        assert "not found" in result["error"]

    def test_delete_query_happy_path(self, adapter: DaoAdapter):
        adapter.create_query("q1", "SELECT 1")

        result = adapter.delete_query("q1")

        assert result == {"success": True}

    def test_delete_query_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher.db.query_defs.fail_lookup = True

        result = adapter.delete_query("missing")

        assert result["success"] is False


# ---------------------------------------------------------------------------
# Linked tables
# ---------------------------------------------------------------------------


class TestLinkedTables:
    def _link_fixtures(self, dispatcher: FakeDispatcher) -> None:
        dispatcher.db.table_defs = FakeTableDefs(
            [
                FakeTableDef("local", attributes=0),
                FakeTableDef("MSysObjects", attributes=0x80000000),
                FakeTableDef(
                    "lnk_odbc",
                    attributes=0x20000000,
                    connect="ODBC;DATABASE=db;UID=u;PWD=secret",
                    source_table="src_odbc",
                ),
                FakeTableDef(
                    "lnk_access",
                    attributes=0x40000000,
                    connect=r";DATABASE=C:\db\be.accdb",
                    source_table="src_access",
                ),
            ]
        )

    def test_get_linked_tables_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        self._link_fixtures(dispatcher)

        result = adapter.get_linked_tables()

        assert [t["name"] for t in result] == ["lnk_odbc", "lnk_access"]
        by_name = {t["name"]: t for t in result}
        assert by_name["lnk_odbc"]["type"] == "ODBC"
        assert by_name["lnk_access"]["type"] == "Access"
        assert by_name["lnk_odbc"]["source_table"] == "src_odbc"

    def test_get_linked_tables_disconnected_returns_empty_list(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        dispatcher._db = None

        assert adapter.get_linked_tables() == []

    def test_get_linked_tables_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        # TableDefs iteration raising simulates the COM failure:
        class BoomingTableDefs(FakeTableDefs):
            @property
            def Count(self) -> int:
                raise FakeComError("TableDefs unavailable")

        dispatcher.db.table_defs = BoomingTableDefs([])

        with pytest.raises(DaoOperationError, match="TableDefs unavailable"):
            adapter.get_linked_tables()

    def test_create_linked_table_never_asks_to_save_the_password(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        connect = "ODBC;DATABASE=db;UID=u;PWD=secret"

        assert adapter.create_linked_table("lnk", "src", connect) == {"success": True}

        # The engine leaves the login out of the file unless dbAttachSavePWD (0x20000) is set.
        tdef = dispatcher.db.table_defs.appended[0]
        assert (tdef.Name, tdef.SourceTableName, tdef.Connect, tdef.Attributes) == ("lnk", "src", connect, 0)

    def test_a_local_or_system_table_is_refused_and_kept(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        self._link_fixtures(dispatcher)
        before = dispatcher.db.table_defs.names

        for name in ("local", "MSysObjects"):
            refused = {"success": False, "error": f"'{name}' is a local table, not a link. Nothing was changed."}
            assert adapter.unlink_table(name) == refused
            assert adapter.refresh_linked_table(name, "ODBC;DSN=x") == refused
            assert adapter.recreate_linked_table(name, "src", "ODBC;DSN=x") == refused

        assert dispatcher.db.table_defs.names == before
        assert dispatcher.db.table_defs.deleted == []

    def test_unlink_table_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        self._link_fixtures(dispatcher)

        result = adapter.unlink_table("lnk_odbc")

        assert result == {"success": True}
        assert dispatcher.db.table_defs.deleted == ["lnk_odbc"]

    def test_unlink_table_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        class BoomingTableDefs(FakeTableDefs):
            def Delete(self, name: str) -> None:
                raise FakeComError("delete denied")

        dispatcher.db.table_defs = BoomingTableDefs([FakeTableDef("lnk", 0x20000000)])

        result = adapter.unlink_table("lnk")

        assert result["success"] is False
        assert result["error"] == "delete denied"

    def test_refresh_linked_table_happy_path(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        self._link_fixtures(dispatcher)

        result = adapter.refresh_linked_table("lnk_odbc", "ODBC;DATABASE=db;UID=u2;PWD=newsecret")

        assert result == {"success": True}
        tdef = dispatcher.db.table_defs("lnk_odbc")
        assert tdef.refreshed is True
        assert "UID=u2" in tdef.Connect

    def test_refresh_linked_table_com_failure(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        class BoomingTableDefs(FakeTableDefs):
            def __call__(self, key: int | str) -> FakeTableDef:
                raise FakeComError("no such table")

        dispatcher.db.table_defs = BoomingTableDefs([])

        result = adapter.refresh_linked_table("missing")

        assert result["success"] is False
        assert result["error"] == "no such table"

    def test_recreate_replaces_the_link_and_keeps_it_hidden(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        self._link_fixtures(dispatcher)
        dispatcher.db.table_defs("lnk_odbc").Attributes |= 0x1

        assert adapter.recreate_linked_table("lnk_odbc", "src2", "ODBC;DATABASE=db2") == {"success": True}

        tdef = dispatcher.db.table_defs("lnk_odbc")
        assert (tdef.SourceTableName, tdef.Connect, tdef.Attributes) == ("src2", "ODBC;DATABASE=db2", 0x1)
        assert sorted(dispatcher.db.table_defs.names) == ["MSysObjects", "lnk_access", "lnk_odbc", "local"]

    @pytest.mark.parametrize("fails", ["append", "rename", "attributes", "delete old"])
    def test_a_failed_recreate_leaves_the_old_link(self, adapter: DaoAdapter, dispatcher: FakeDispatcher, fails):
        self._link_fixtures(dispatcher)
        tables = dispatcher.db.table_defs
        before, old = sorted(tables.names), tables("lnk_odbc")

        old.Attributes |= 0x1
        delete = tables.Delete

        def delete_unless_old(name):
            if "_old_" in name:
                raise FakeComError("delete denied")
            delete(name)

        if fails == "delete old":
            tables.Delete = delete_unless_old

        class Stubborn(FakeTableDef):
            def __setattr__(self, key, value):
                denied = {"rename": "Name", "attributes": "Attributes"}.get(fails)
                if key == denied and key in self.__dict__:
                    raise FakeComError(f"{key} denied")
                super().__setattr__(key, value)

        def create(name, attributes=0, source_table="", connect=""):
            if fails == "append":
                raise FakeComError("ODBC--connection failed")
            return Stubborn(name, attributes, connect, source_table)

        dispatcher.db.CreateTableDef = create
        result = adapter.recreate_linked_table("lnk_odbc", "src2", "ODBC;DATABASE=db2")

        assert result["success"] is False
        assert tables("lnk_odbc") is old
        assert old.Attributes == 0x20000001
        assert sorted(tables.names) == before


# ---------------------------------------------------------------------------
# Schema/database-property delegation requires real collaborators — only
# the not-connected / lazy-init seam is safe to characterize here.
# ---------------------------------------------------------------------------


class TestDelegationSeam:
    def test_schema_inspector_lazy_init_uses_dispatcher(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        from ms_access_mcp.backends.schema_inspector import SchemaInspector

        inspector = adapter._schema_inspector

        assert isinstance(inspector, SchemaInspector)
        assert inspector._dispatcher is dispatcher  # type: ignore[attr-defined]
        # Second access reuses the cached instance.
        assert adapter._schema_inspector is inspector

    def test_db_operations_lazy_init_uses_dispatcher(self, adapter: DaoAdapter, dispatcher: FakeDispatcher):
        from ms_access_mcp.backends.db_operations import DbOperations

        ops = adapter._db_operations

        assert isinstance(ops, DbOperations)
        assert adapter._db_operations is ops


# ---------------------------------------------------------------------------
# DaoSession — context manager over a short-lived handle
# ---------------------------------------------------------------------------


class _FakeEngine:
    def __init__(self, db: Any) -> None:
        self._db = db
        self.open_calls: list[tuple[str, bool, bool, str]] = []

    def OpenDatabase(self, path: str, exclusive: bool, read_only: bool, connect: str) -> Any:
        self.open_calls.append((path, exclusive, read_only, connect))
        return self._db


def _patch_win32com(monkeypatch: pytest.MonkeyPatch, engine: _FakeEngine) -> None:
    class FakeClient:
        @staticmethod
        def Dispatch(progid: str) -> _FakeEngine:
            assert progid == "DAO.DBEngine.120"
            return engine

    class FakeWin32Com:
        client = FakeClient()

    monkeypatch.setitem(sys.modules, "win32com", FakeWin32Com())
    monkeypatch.setitem(sys.modules, "win32com.client", FakeWin32Com.client)


class TestDaoSession:
    def test_enter_opens_database_with_password(self, monkeypatch: pytest.MonkeyPatch):
        engine = _FakeEngine(FakeDb())
        _patch_win32com(monkeypatch, engine)

        session = DaoSession("C:\\db\\test.accdb", password="pw", read_only=False)
        with session as s:
            assert s.db is engine._db

        assert engine.open_calls == [("C:\\db\\test.accdb", False, False, ";PWD=pw")]

    def test_default_read_only_and_empty_password(self, monkeypatch: pytest.MonkeyPatch):
        engine = _FakeEngine(FakeDb())
        _patch_win32com(monkeypatch, engine)

        with DaoSession("C:\\db\\test.accdb") as session:
            assert session.read_only is True

        assert engine.open_calls == [("C:\\db\\test.accdb", False, True, "")]

    def test_exit_closes_handle(self, monkeypatch: pytest.MonkeyPatch):
        db = FakeDb()
        engine = _FakeEngine(db)
        _patch_win32com(monkeypatch, engine)

        session = DaoSession("C:\\db\\test.accdb")
        with session:
            pass

        assert session.db is None

    def test_close_is_idempotent(self, monkeypatch: pytest.MonkeyPatch):
        engine = _FakeEngine(FakeDb())
        _patch_win32com(monkeypatch, engine)

        session = DaoSession("C:\\db\\test.accdb")
        with session:
            session.close()
            session.close()  # must not raise

        assert session.db is None

    def test_close_swallows_com_error(self, monkeypatch: pytest.MonkeyPatch):
        # characterization: documents current swallow behavior — a failing
        # db.Close() inside DaoSession._close is swallowed; the handle is
        # still nulled so the session ends disconnected.
        class Unclosable:
            def Close(self) -> None:
                raise FakeComError("close exploded")

        engine = _FakeEngine(Unclosable())
        _patch_win32com(monkeypatch, engine)

        session = DaoSession("C:\\db\\test.accdb")
        with session:
            pass

        assert session.db is None


class TestSalvageSingleRead:
    def test_opens_source_table_once(self, monkeypatch: pytest.MonkeyPatch):
        class SourceField:
            Name = "id"
            Type = 4
            Size = 0

            def __init__(self, recordset: Any) -> None:
                self._recordset = recordset

            @property
            def Value(self) -> int:
                return self._recordset.row["id"]

        class SourceFields:
            Count = 1

            def __init__(self, recordset: Any) -> None:
                self._recordset = recordset

            def __call__(self, index: int) -> SourceField:
                assert index == 0
                return SourceField(self._recordset)

        class SourceRecordset:
            def __init__(self) -> None:
                self.row = {"id": 7}
                self.EOF = False
                self.Fields = SourceFields(self)

            def MoveNext(self) -> None:
                self.EOF = True

            def Close(self) -> None:
                pass

        class SourceTable:
            Name = "Users"

        class SourceDb:
            TableDefs = [SourceTable()]

            def __init__(self) -> None:
                self.select_calls = 0

            def OpenRecordset(self, sql: str, _options: int = 0) -> SourceRecordset:
                assert sql == "SELECT * FROM [Users]"
                self.select_calls += 1
                return SourceRecordset()

            def Close(self) -> None:
                pass

        class DestField:
            Value = None

        class DestFields:
            def __call__(self, index: int) -> DestField:
                assert index == 0
                return DestField()

        class DestRecordset:
            Fields = DestFields()

            def AddNew(self) -> None:
                pass

            def Update(self) -> None:
                pass

            def Close(self) -> None:
                pass

        class FreshDb:
            def Execute(self, _sql: str) -> None:
                pass

            def OpenRecordset(self, _name: str, _options: int) -> DestRecordset:
                return DestRecordset()

            def Close(self) -> None:
                pass

        source_db = SourceDb()

        class Engine:
            def OpenDatabase(self, path: str) -> Any:
                return source_db if path == "corrupt.accdb" else FreshDb()

        class Dispatcher:
            def call(self, fn: Any, **kwargs: Any) -> Any:
                return fn(**kwargs)

        _patch_win32com(monkeypatch, _FakeEngine(FakeDb()))
        adapter = DaoAdapter("", dispatcher=cast(Any, Dispatcher()))

        result = adapter.salvage_tables("corrupt.accdb", "fresh.accdb", engine=Engine())

        assert result == [{"table_name": "Users", "salvaged_rows": 1, "error": None}]
        assert source_db.select_calls == 1
