"""A query on a link that needs a login is refused, because the driver would wait for one forever."""

from __future__ import annotations

import pytest

from ms_access_mcp.backends.dao import DaoAdapter
from tests.unit.test_backend_dao import FakeDispatcher, FakeQueryDef, FakeTableDef, FakeTableDefs

PG = "ODBC;DRIVER={PostgreSQL Unicode(x64)};SERVER=h;PORT=5432;DATABASE=app;"
ODBC_LINK = 0x20000000


def _message(name, kind="Linked table"):
    return (
        f"{kind} '{name}' needs a login, and the database does not store one. "
        "Read it in Access, where you can log in."
    )


@pytest.fixture
def dispatcher():
    return FakeDispatcher(connected=True)


@pytest.fixture
def adapter(dispatcher):
    return DaoAdapter("a.accdb", dispatcher=dispatcher)


def _link(dispatcher, connect, name="pets"):
    dispatcher.db.table_defs = FakeTableDefs([FakeTableDef("Orders"), FakeTableDef(name, ODBC_LINK, connect, "pets")])


def _errors(adapter, sql="SELECT * FROM [pets]"):
    """The error of every operation that can reach a link's data."""
    with pytest.raises(Exception) as streamed:
        list(adapter.iter_query(sql))
    with pytest.raises(Exception) as raw:
        adapter.execute_raw_sql(sql)
    return {
        "query": adapter.execute_query(sql).error,
        "stream": str(streamed.value),
        "raw": str(raw.value),
        "script": adapter.execute_script(sql)["results"][0]["error"] if sql else "",
        "insert": adapter.insert_data("pets", {"id": 1}).error,
        "update": adapter.update_data("pets", {"id": 1}, "id = 2").error,
        "delete": adapter.delete_data("pets", "id = 2").error,
        "refresh": adapter.refresh_linked_table("pets")["error"],
    }


def test_every_operation_on_the_link_is_refused(adapter, dispatcher):
    _link(dispatcher, PG)

    for operation, error in _errors(adapter).items():
        assert _message("pets") in error, operation
    assert dispatcher.db.executed == []


@pytest.mark.parametrize(
    "connect",
    [
        PG + "UID=ana;PWD=x;",
        "ODBC;DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;DATABASE=app;Trusted_Connection=Yes;",
        "ODBC;DRIVER={ODBC Driver 18 for SQL Server};SERVER=h;Authentication=ActiveDirectoryIntegrated;",
        "ODBC;DSN=warehouse;",  # the DSN may hold the login
        "ODBC;DRIVER={SQLite3 ODBC Driver};Database=C:\\\\pets.db;",
        ";DATABASE=C:\\\\other.accdb",
    ],
)
def test_links_that_can_connect_are_not_refused(adapter, dispatcher, connect):
    _link(dispatcher, connect)
    dispatcher.db.recordset_rows = [{"id": 1}]

    assert adapter.execute_query("SELECT * FROM [pets]").success is True


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM Orders WHERE note = 'pets' OR note = \"from pets\" OR note = 'it''s from pets'",
        "SELECT pets, Orders.pets, id AS pets FROM Orders AS pets WHERE pets > 1 ORDER BY pets",
        "SELECT * FROM Orders AS a INNER JOIN Orders AS b ON a.pets = b.pets GROUP BY pets HAVING pets > 1",
        "SELECT [my pets] FROM [pets 2], mypets, pets_total",
        "INSERT INTO Orders (id, pets) VALUES (1, 'from pets')",
        "UPDATE Orders SET pets = 1 WHERE pets = 2",
    ],
)
def test_other_tables_still_work(adapter, dispatcher, sql):
    _link(dispatcher, PG)
    dispatcher.db.recordset_rows = [{"id": 1}]

    assert adapter.execute_query(sql).success is True


@pytest.mark.parametrize(
    "sql",
    [
        "pets",
        "select * from PETS",
        "SELECT * FROM Orders, pets",
        "SELECT * FROM (Orders AS o LEFT JOIN Orders AS b ON (o.id = b.id)) INNER JOIN [pets] ON o.id = pets.id",
        "SELECT * FROM Orders AS o INNER JOIN Orders AS b ON o.id = b.id, pets",
        "SELECT * FROM (SELECT id FROM Orders WHERE id > 1) AS q, pets",
        "SELECT * FROM Orders WHERE id IN (SELECT id FROM pets)",
        "SELECT id FROM Orders UNION SELECT id FROM pets",
        "SELECT * INTO copy FROM pets",
        "INSERT INTO pets (id) SELECT id FROM Orders",
        "UPDATE Orders INNER JOIN pets ON Orders.id = pets.id SET Orders.x = 1",
        "DELETE pets.* FROM pets",
    ],
)
def test_every_way_to_use_the_link_is_refused(adapter, dispatcher, sql):
    _link(dispatcher, PG)

    assert adapter.execute_query(sql).error == _message("pets")


def test_a_link_name_with_special_characters_is_refused(adapter, dispatcher):
    _link(dispatcher, PG, name="mis años-2.x")

    assert adapter.execute_query("SELECT * FROM [mis años-2.x]").error == _message("mis años-2.x")


def test_a_link_saved_with_its_login_is_not_refused(adapter, dispatcher):
    # A server that trusts the connection has a user name and no password.
    _link(dispatcher, PG + "UID=ana;")
    dispatcher.db.table_defs("pets").Attributes |= 0x20000

    assert adapter.execute_query("SELECT * FROM pets").success is True


def test_a_link_made_without_a_login_is_still_refused(adapter, dispatcher):
    assert adapter.create_linked_table("pets", "public.pets", PG)["success"] is True
    dispatcher.db.table_defs("pets").Attributes = ODBC_LINK

    assert adapter.execute_query("SELECT * FROM pets").error == _message("pets")


def test_a_saved_query_that_uses_the_link_is_refused(adapter, dispatcher):
    _link(dispatcher, PG)
    dispatcher.db.query_defs.Append(FakeQueryDef("inner q", "SELECT * FROM PETS"))
    dispatcher.db.query_defs.Append(FakeQueryDef("outer q", "SELECT * FROM [inner q]"))

    assert adapter.execute_query("SELECT * FROM [outer q]").error == _message("pets")


def test_a_pass_through_query_without_a_login_is_refused(adapter, dispatcher):
    query = FakeQueryDef("remote", "SELECT 1")
    query.Connect = PG
    dispatcher.db.query_defs.Append(query)

    assert adapter.execute_query("SELECT * FROM remote").error == _message("remote", "Pass-through query")


def test_a_link_made_with_a_login_works_in_the_same_session(adapter, dispatcher):
    dispatcher.db.recordset_rows = [{"id": 1}]
    assert adapter.create_linked_table("pets", "public.pets", PG + "UID=ana;PWD={a;b};")["success"] is True
    dispatcher.db.table_defs("pets").Attributes = ODBC_LINK
    dispatcher.db.table_defs("pets").Connect = PG + "CA=d;"  # what the engine saves

    assert adapter.execute_query("SELECT * FROM pets").success is True
    adapter.disconnect()
    adapter.connect("a.accdb")
    _link(dispatcher, PG)
    assert adapter.execute_query("SELECT * FROM pets").error == _message("pets")
