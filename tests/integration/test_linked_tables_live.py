"""Linked-table tools against real ODBC sources: SQLite, and PostgreSQL when it is available.

PostgreSQL runs only when ``ACCESS_MCP_TEST_PG_BIN`` names a folder with initdb, pg_ctl and psql.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.client import Client

from ms_access_mcp.application import database as database_module
from ms_access_mcp.application.database import DatabaseUseCases
from ms_access_mcp.credentials import write_profile
from ms_access_mcp.errors import Err, Ok
from ms_access_mcp.server import build_server
from tests.helpers.throwaway_postgres import PG_BIN_VARIABLE, throwaway_postgres

pytestmark = [
    pytest.mark.odbc_integration,
    pytest.mark.skipif(os.name != "nt", reason="requires Windows DAO"),
]
FIXTURE = Path(__file__).parent.parent / "fixtures" / "test_db.accdb"
SQLITE_DRIVER, PG_DRIVER = "SQLite3 ODBC Driver", "PostgreSQL Unicode(x64)"
#: Driver 0.99991 reads uninitialized memory for every option left out: the saved link gets
#: garbage and the process sometimes crashes.
SQLITE_OPTIONS = (
    "StepAPI=0;SyncPragma=NORMAL;NoTXN=0;Timeout=1000;ShortNames=0;LongNames=0;NoCreat=0;NoWCHAR=0;"
    "FKSupport=1;JournalMode=;OEMCP=0;LoadExt=;BigInt=0;JDConv=0;"
)
SAVE_PASSWORD, HIDDEN = 0x20000, 0x1


def _require_driver(name: str) -> None:
    import winreg

    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\ODBC\ODBCINST.INI\{name}"))
    except OSError:
        pytest.skip(f"{name} is not installed")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "front.accdb"
    shutil.copy2(FIXTURE, path)
    use_cases = DatabaseUseCases(backend="dao", readonly=False, allowed_dirs=[tmp_path])
    assert isinstance(use_cases.open_database(str(path)), Ok)
    yield use_cases
    use_cases.close_database()


@pytest.fixture
def sqlite_source(tmp_path):
    _require_driver(SQLITE_DRIVER)

    def make(name: str) -> str:
        connection = sqlite3.connect(tmp_path / f"{name}.db")
        connection.executescript(
            f"create table pets(id integer primary key, name text); insert into pets values (1, '{name}');"
        )
        connection.close()
        return f"ODBC;DRIVER={{{SQLITE_DRIVER}}};Database={tmp_path / name}.db;{SQLITE_OPTIONS}"

    return make


def _names(use_cases) -> list[str]:
    return [link["name"] for link in use_cases.get_linked_tables().data]


def _pet(use_cases, table="pets"):
    result = use_cases.query_data(f"SELECT name FROM [{table}] WHERE id = 1")
    return result.data[0]["name"] if isinstance(result, Ok) else result


def _dao(code: str, *arguments: str) -> dict:
    """Run DAO code in its own process: the engine must not be shared with the server's thread."""
    script = (
        "import json, sys, win32com.client\n"
        "engine = win32com.client.Dispatch('DAO.DBEngine.120')\n"
        f"db = engine.OpenDatabase(sys.argv[1])\n{code}\ndb.Close()\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, *arguments], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout or "{}")


def _stored(folder: Path) -> dict[str, list]:
    """Attributes and connection string of every link, as saved in the closed file."""
    return _dao(
        "print(json.dumps({t.Name: [t.Attributes & 0xFFFFFFFF, t.Connect] for t in db.TableDefs if t.Connect}))",
        str(folder / "front.accdb"),
    )


def _raw_link(folder: Path, connect: str, attributes: int) -> None:
    """Make a hidden link the way other tools do, for example with its password saved."""
    _dao(
        "db.TableDefs.Append(db.CreateTableDef('pets', int(sys.argv[3]), 'pets', sys.argv[2]))\n"
        "db.TableDefs('pets').Attributes = int(sys.argv[3]) | 1",
        str(folder / "front.accdb"), connect, str(attributes),
    )


def test_create_list_read_refresh_replace_and_unlink(database, sqlite_source, tmp_path):
    one, two = sqlite_source("one"), sqlite_source("two")
    assert database.get_linked_tables().data == []  # system tables are not links

    assert isinstance(database.create_linked_table("pets", "pets", one, confirm=True), Ok)
    assert (_names(database), _pet(database)) == (["pets"], "one")
    assert database.get_linked_tables().data[0]["type"] == "ODBC"

    assert isinstance(database.refresh_linked_table("pets", two, confirm=True), Ok)
    assert _pet(database) == "two"

    assert isinstance(database.upsert_linked_table("pets", "pets", one, confirm=True), Ok)
    assert (_names(database), _pet(database)) == (["pets"], "one")

    assert isinstance(database.unlink_table("pets", confirm=True), Ok)
    assert _names(database) == []
    assert (tmp_path / "one.db").exists()


def test_a_local_table_is_never_deleted_or_changed(database, sqlite_source):
    source = sqlite_source("one")

    for result in (
        database.unlink_table("Orders", confirm=True),
        database.upsert_linked_table("Orders", "pets", source, confirm=True),
        database.refresh_linked_table("Orders", source, confirm=True),
    ):
        assert result == Err(message="'Orders' is a local table, not a link. Nothing was changed.")
    assert isinstance(database.create_linked_table("Orders", "pets", source, confirm=True), Err)
    assert database.query_data("SELECT COUNT(*) AS n FROM [Orders]").data == [{"n": 6}]
    assert _names(database) == []


def test_a_failed_replacement_keeps_the_working_link(database, sqlite_source):
    source = sqlite_source("one")
    assert isinstance(database.create_linked_table("pets", "pets", source, confirm=True), Ok)

    assert isinstance(database.upsert_linked_table("pets", "no_such_table", source, confirm=True), Err)

    assert (_names(database), _pet(database)) == (["pets"], "one")


@pytest.mark.parametrize("operation", ["refresh", "upsert"])
@pytest.mark.parametrize("saved", [SAVE_PASSWORD, 0], ids=["password saved", "not saved"])
def test_a_saved_password_is_removed_and_a_hidden_link_stays_hidden(
    database, sqlite_source, tmp_path, operation, saved
):
    source = sqlite_source("one")
    path = str(tmp_path / "front.accdb")
    database.close_database()
    _raw_link(tmp_path, source + "PWD=secret;", saved)
    attributes, connect = _stored(tmp_path)["pets"]
    assert (attributes & SAVE_PASSWORD, attributes & HIDDEN) == (saved, HIDDEN)
    assert ("PWD" in connect) is bool(saved)
    database.open_database(path)

    if operation == "refresh":
        result = database.refresh_linked_table("pets", source, confirm=True)
    else:
        result = database.upsert_linked_table("pets", "pets", source, confirm=True)

    assert isinstance(result, Ok)
    assert _pet(database) == "one"
    database.close_database()
    attributes, connect = _stored(tmp_path)["pets"]
    assert "PWD" not in connect.upper()
    assert (attributes & SAVE_PASSWORD, attributes & HIDDEN) == (0, HIDDEN)
    assert list(_stored(tmp_path)) == ["pets"]


def test_links_work_after_the_odbc_backend_was_used(database, sqlite_source, tmp_path):
    """pyodbc's connection pooling made every later link in the same process fail."""
    other = tmp_path / "other.accdb"
    shutil.copy2(FIXTURE, other)
    odbc = DatabaseUseCases(backend="odbc", allowed_dirs=[tmp_path])
    assert isinstance(odbc.open_database(str(other)), Ok)
    odbc.close_database()

    created = database.create_linked_table("pets", "pets", sqlite_source("one"), confirm=True)

    assert (created, _pet(database)) == (Ok(rowcount=1), "one")


def test_an_access_link_is_listed_and_unlinked(database, tmp_path):
    other = tmp_path / "other.accdb"
    shutil.copy2(FIXTURE, other)

    created = database.create_linked_table("remote_orders", "Orders", f";DATABASE={other}", confirm=True)

    assert isinstance(created, Ok)
    assert [(t["name"], t["type"]) for t in database.get_linked_tables().data] == [("remote_orders", "Access")]
    assert isinstance(database.unlink_table("remote_orders", confirm=True), Ok)
    assert database.query_data("SELECT COUNT(*) AS n FROM [Orders]").data == [{"n": 6}]


@pytest.mark.skipif(PG_BIN_VARIABLE not in os.environ, reason=f"set {PG_BIN_VARIABLE} to run PostgreSQL")
def test_a_postgres_link_never_stores_the_login(database, tmp_path, monkeypatch):
    _require_driver(PG_DRIVER)
    with throwaway_postgres(tmp_path, "create table pets(id int primary key, name text); insert into pets values (1, 'rex')") as port:
        server = f"ODBC;DRIVER={{{PG_DRIVER}}};SERVER=127.0.0.1;PORT={port};DATABASE=postgres;"
        profiles = {"good": server + "UID=ana;PWD={s3;cr}}et};", "bad": server + "UID=ana;PWD={wr;ong}}pw};"}
        monkeypatch.setattr(database_module, "resolve_profile", profiles.get)

        refused = database.create_linked_table("pets", "public.pets", connect_ref="bad", confirm=True)
        assert isinstance(refused, Err)
        assert not any(part in refused.message for part in ("wr;", "ong", "pw}"))

        for act in (database.create_linked_table, database.upsert_linked_table):
            assert isinstance(act("pets", "public.pets", connect_ref="good", confirm=True), Ok)
            assert _pet(database) == "rex"
        assert isinstance(database.refresh_linked_table("pets", connect_ref="good", confirm=True), Ok)
        assert _pet(database) == "rex"
        database.close_database()

    _attributes, connect = _stored(tmp_path)["pets"]
    assert "UID" not in connect.upper()
    assert "PWD" not in connect.upper()
    raw = (tmp_path / "front.accdb").read_bytes()
    for secret in ("s3;cr", "s3%3bcr", "UID=ana"):
        assert secret.encode("utf-16-le") not in raw
        assert secret.encode() not in raw


def _through_the_server(path: Path, steps: list[tuple[str, dict]]) -> list[dict]:
    """Call tools the way a client does, so the published parameters are covered too."""

    async def run() -> list[dict]:
        async with Client(build_server("full")) as client:
            return [
                (await client.call_tool(tool, {"path": str(path), **arguments})).structured_content
                for tool, arguments in steps
            ]

    return asyncio.run(run())


def _link_steps(source_table: str, connection: dict) -> list[tuple[str, dict]]:
    create = {"name": "pets", "source_table": source_table, **connection}
    read = ("query_data", {"sql": "SELECT name FROM [pets] WHERE id = 1"})
    return [
        ("create_linked_table", {"params": create, "confirm": True}), read,
        ("refresh_linked_table", {"params": {"name": "pets", **connection}, "confirm": True}), read,
        ("upsert_linked_table", {"params": create, "confirm": True}), read,
        ("unlink_table", {"params": {"name": "pets"}, "confirm": True}),
        ("get_linked_tables", {}),
    ]


def _assert_every_step_worked(results: list[dict], pet: str) -> None:
    assert [result["success"] for result in results] == [True] * 8, results
    assert [results[i]["data"][0]["name"] for i in (1, 3, 5)] == [pet] * 3
    assert results[7]["data"] == []


def test_the_whole_life_of_a_link_through_the_server(sqlite_source, tmp_path, monkeypatch):
    path = tmp_path / "front.accdb"
    shutil.copy2(FIXTURE, path)
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))

    _assert_every_step_worked(
        _through_the_server(path, _link_steps("pets", {"connect_string": sqlite_source("one")})), "one"
    )


@pytest.mark.skipif(PG_BIN_VARIABLE not in os.environ, reason=f"set {PG_BIN_VARIABLE} to run PostgreSQL")
def test_a_link_without_a_login_is_an_error_and_never_freezes_the_server(tmp_path, monkeypatch):
    _require_driver(PG_DRIVER)
    path = tmp_path / "front.accdb"
    shutil.copy2(FIXTURE, path)
    monkeypatch.setattr("ms_access_mcp.backends.dispatcher.ComDispatcher.DISPATCH_TIMEOUT", 20.0)
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    monkeypatch.setenv("ACCESS_MCP_CREDENTIALS_FILE", str(tmp_path / "credentials.json"))
    with throwaway_postgres(tmp_path, "create table pets(id int primary key, name text); insert into pets values (1, 'rex')") as port:
        write_profile(
            "test-only",
            f"ODBC;DRIVER={{{PG_DRIVER}}};SERVER=127.0.0.1;PORT={port};DATABASE=postgres;UID=ana;PWD={{s3;cr}}}}et}};",
        )
        steps = _link_steps("public.pets", {"connect_ref": "test-only"})
        steps.insert(2, ("refresh_linked_table", {"params": {"name": "pets"}, "confirm": True}))
        steps.insert(3, ("query_data", {"sql": "SELECT COUNT(*) AS n FROM [Orders]"}))
        results = _through_the_server(path, steps)

    needs_login = (
        "Linked table 'pets' needs a login, and the database does not store one. "
        "Read it in Access, where you can log in."
    )
    assert [r["success"] for r in results] == [True, False, False, True, True, False, True, False, True, True], results
    assert [r["error"] for r in results if not r["success"]] == [needs_login] * 4
    assert results[3]["data"] == [{"n": 6}]
    assert results[-1]["data"] == []
