"""Live T3 checks for create_query/save_query, create_table and JSON results.

Every tool call goes through ``Client(build_server("full"))`` on scratch copies of
the fixture database, one fresh test process at a time.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from ms_access_mcp.server import build_server

FIXTURE = Path(__file__).parent.parent / "fixtures" / "test_db.accdb"
FIXTURE_SHA256 = "8e1cdd683fb9cc5003dbce77e436f4537ed428defaf9755642504430de4b14e9"


def _has_access() -> bool:
    if os.name != "nt":
        return False
    if shutil.which("msaccess.exe"):
        return True
    roots = (
        Path(os.environ.get("ProgramFiles", "")),
        Path(os.environ.get("ProgramFiles(x86)", "")),
        Path(os.environ.get("LOCALAPPDATA", "")),
    )
    for root in roots:
        office = root / "Microsoft Office"
        if office.is_dir():
            try:
                next(office.rglob("MSACCESS.EXE"))
                return True
            except StopIteration:
                pass
    return False


def _access_pids() -> set[int]:
    done = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq MSACCESS.EXE", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    pids: set[int] = set()
    for line in done.stdout.splitlines():
        parts = [part.strip('"') for part in line.split(",")]
        if len(parts) >= 2 and parts[0].upper() == "MSACCESS.EXE" and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


class _McpRunner:
    """Keep one MCP ``Client`` session and its event loop alive across tests."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._client: Any = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="create-tools-live-mcp-client", daemon=True
        )
        self._thread.start()
        assert self._ready.wait(60), "MCP client did not become ready"
        if self._error is not None:
            raise self._error

    def _thread_main(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except BaseException as exc:  # pragma: no cover - surfaced in __init__
            self._error = exc
            self._ready.set()
        finally:
            self._loop.close()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        async with Client(build_server("full")) as client:
            self._client = client
            self._ready.set()
            assert self._stop is not None
            await self._stop.wait()

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 90.0) -> Any:
        async def call() -> Any:
            return await asyncio.wait_for(
                self._client.call_tool(name, arguments), timeout=timeout
            )

        future = asyncio.run_coroutine_threadsafe(call(), self._loop)
        return future.result(timeout=timeout + 10)

    def close(self) -> None:
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=30)
        assert not self._thread.is_alive(), "MCP client thread did not stop"


class _Workspace:
    def __init__(self, base: Path, runner: _McpRunner) -> None:
        self.base = base
        self.runner = runner
        self._counter = 0

    def new_db(self, name: str) -> Path:
        self._counter += 1
        target = self.base / f"{self._counter}_{name}.accdb"
        shutil.copy2(FIXTURE, target)
        return target

    def call_tool(
        self, tool: str, arguments: dict[str, Any], timeout: float = 90.0
    ) -> Any:
        result = self.runner.call_tool(tool, arguments, timeout)
        texts = [
            str(getattr(block, "text", ""))
            for block in (getattr(result, "content", None) or [])
        ]
        assert not any("Error executing tool" in text for text in texts), (
            f"{tool} raised through the MCP SDK: {texts}"
        )
        payload = result.structured_content
        assert isinstance(payload, dict), f"{tool}: structured_content is not a dict: {payload!r}"
        return result, payload

    def call(self, tool: str, arguments: dict[str, Any], timeout: float = 90.0) -> Any:
        result, payload = self.call_tool(tool, arguments, timeout)
        assert payload.get("success") is True, f"{tool} {arguments}: {payload}"
        assert getattr(result, "is_error", False) is False, result
        return payload["data"]

    def call_error(
        self, tool: str, arguments: dict[str, Any], timeout: float = 90.0
    ) -> dict[str, Any]:
        result, payload = self.call_tool(tool, arguments, timeout)
        assert payload.get("success") is False, f"{tool} {arguments}: expected error, got {payload}"
        assert getattr(result, "is_error", False) is True, result
        assert isinstance(payload.get("error"), str) and payload["error"], payload
        return payload


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Any:
    if os.name != "nt" or not _has_access():
        pytest.skip("Requires Windows Microsoft Access (msaccess.exe)")

    base = tmp_path_factory.mktemp("create_tools_live")
    mp = pytest.MonkeyPatch()
    baseline_pids = _access_pids()
    runner: _McpRunner | None = None
    try:
        apptemp = base / "apptemp"
        apptemp.mkdir()
        mp.setattr(tempfile, "tempdir", str(apptemp))
        mp.setenv("ACCESS_MCP_ALLOWED_DIRS", str(base))
        mp.setenv("ACCESS_MCP_CREDENTIALS_FILE", str(base / "credentials.json"))
        mp.setenv("ACCESS_MCP_BACKEND", "auto")
        runner = _McpRunner()
        yield _Workspace(base, runner)
    finally:
        try:
            if runner is not None:
                runner.close()
            deadline = time.monotonic() + 15.0
            remaining = _access_pids() - baseline_pids
            while remaining and time.monotonic() < deadline:
                time.sleep(0.5)
                remaining = _access_pids() - baseline_pids
            if remaining:
                print(f"LEFTOVER_ACCESS_PIDS: {sorted(remaining)}")
            assert not remaining, f"leftover MSACCESS.EXE PIDs: {sorted(remaining)}"
        finally:
            mp.undo()
            assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


def _query_map(workspace: _Workspace, db: Path) -> dict[str, str]:
    return {
        item["name"]: item["sql"]
        for item in workspace.call("get_queries", {"path": str(db)})
    }


def _primary_columns(workspace: _Workspace, db: Path, table: str) -> list[list[str]]:
    indexes = workspace.call("get_indexes", {"path": str(db), "table": table})
    return [item["columns"] for item in indexes if item.get("is_primary")]


def test_create_query_accepts_sql_that_access_rewrites(workspace: _Workspace) -> None:
    db = workspace.new_db("rewritten")
    queries = {
        "OddJoin": "SELECT c.CustomerID FROM Customers c "
        "INNER JOIN Orders o ON (c.CustomerID=o.CustomerID)",
        "OddParameters": "PARAMETERS p Text; SELECT * FROM Customers WHERE CustomerID = p",
        "OddDelete": "DELETE FROM Orders WHERE 1=0",
        "OddSubquery": "SELECT * FROM (SELECT CustomerID FROM Customers)",
    }
    for name, sql in queries.items():
        workspace.call(
            "create_query", {"path": str(db), "name": name, "sql": sql, "confirm": True}
        )

    assert set(queries) <= set(_query_map(workspace, db))


def test_create_and_save_query_report_success_only_when_the_query_exists(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("queries")

    workspace.call(
        "create_query",
        {
            "path": str(db),
            "name": "OddCreated",
            "sql": "SELECT [CustomerID] FROM [Customers]",
            "confirm": True,
        },
    )
    queries = _query_map(workspace, db)
    assert "OddCreated" in queries
    assert "CustomerID" in queries["OddCreated"]

    before_invalid = _query_map(workspace, db)
    workspace.call_error(
        "create_query",
        {
            "path": str(db),
            "name": "OddInvalid",
            "sql": "THIS IS NOT VALID SQL",
            "confirm": True,
        },
    )
    assert _query_map(workspace, db) == before_invalid

    workspace.call_error(
        "create_query",
        {
            "path": str(db),
            "name": "OddCreated",
            "sql": "SELECT * FROM [Orders]",
            "confirm": True,
        },
    )
    after_duplicate = _query_map(workspace, db)
    assert "CustomerID" in after_duplicate["OddCreated"]
    assert after_duplicate == before_invalid

    workspace.call(
        "save_query",
        {
            "path": str(db),
            "name": "OddSaved",
            "sql": "SELECT * FROM [Orders]",
            "confirm": True,
        },
    )
    saved = _query_map(workspace, db)
    assert "OddSaved" in saved
    assert "Orders" in saved["OddSaved"]

    before_invalid_save = _query_map(workspace, db)
    workspace.call_error(
        "save_query",
        {
            "path": str(db),
            "name": "OddInvalidSaved",
            "sql": "THIS IS NOT VALID SQL",
            "confirm": True,
        },
    )
    assert _query_map(workspace, db) == before_invalid_save

    workspace.call_error(
        "save_query",
        {
            "path": str(db),
            "name": "OddSaved",
            "sql": "SELECT [OrderID] FROM [Orders]",
            "confirm": True,
        },
    )
    assert _query_map(workspace, db) == before_invalid_save

    workspace.call(
        "save_query",
        {
            "path": str(db),
            "name": "OddSaved",
            "sql": "SELECT [OrderID] FROM [Orders]",
            "overwrite": True,
            "confirm": True,
        },
    )
    updated = _query_map(workspace, db)
    assert "OrderID" in updated["OddSaved"]

    before_invalid_overwrite = _query_map(workspace, db)
    workspace.call_error(
        "save_query",
        {
            "path": str(db),
            "name": "OddSaved",
            "sql": "THIS IS NOT VALID SQL",
            "overwrite": True,
            "confirm": True,
        },
    )
    assert _query_map(workspace, db) == before_invalid_overwrite


def test_create_table_honours_primary_keys_and_supports_relationships(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("tables")

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddParent",
                "columns": [
                    {"name": "id", "type": "Long Integer", "primary_key": True},
                    {"name": "label", "type": "Text", "size": 50},
                ],
            },
            "confirm": True,
        },
    )
    assert _primary_columns(workspace, db, "OddParent") == [["id"]]

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddComposite",
                "columns": [
                    {"name": "first", "type": "Long Integer", "primary_key": True},
                    {"name": "middle", "type": "Text", "size": 20},
                    {"name": "last", "type": "Long Integer", "primary_key": True},
                ],
            },
            "confirm": True,
        },
    )
    assert _primary_columns(workspace, db, "OddComposite") == [["first", "last"]]

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddListKey",
                "columns": [
                    {"name": "alpha", "type": "Long Integer"},
                    {"name": "beta", "type": "Long Integer"},
                ],
                "primary_key": ["beta", "alpha"],
            },
            "confirm": True,
        },
    )
    assert _primary_columns(workspace, db, "OddListKey") == [["beta", "alpha"]]

    tables_before = {item["name"] for item in workspace.call("get_tables", {"path": str(db)})}
    workspace.call_error(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddBadKey",
                "columns": [{"name": "id", "type": "Long Integer"}],
                "primary_key": ["id", "missing_column"],
            },
            "confirm": True,
        },
    )
    tables_after = {item["name"] for item in workspace.call("get_tables", {"path": str(db)})}
    assert "OddBadKey" not in tables_after
    assert tables_after == tables_before

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddNoKey",
                "columns": [{"name": "id", "type": "Long Integer"}],
            },
            "confirm": True,
        },
    )
    assert _primary_columns(workspace, db, "OddNoKey") == []

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddAuto",
                "columns": [
                    {"name": "id", "type": "AutoNumber", "is_autoincrement": True},
                    {"name": "name", "type": "Text", "size": 50},
                ],
            },
            "confirm": True,
        },
    )
    assert _primary_columns(workspace, db, "OddAuto") == [["id"]]
    workspace.call(
        "insert_data",
        {
            "path": str(db),
            "table": "OddAuto",
            "data": {"name": "generated"},
            "confirm": True,
        },
    )
    rows = workspace.call(
        "query_data",
        {"path": str(db), "sql": "SELECT [id], [name] FROM [OddAuto]"},
    )
    assert rows == [{"id": 1, "name": "generated"}]

    workspace.call(
        "create_table",
        {
            "path": str(db),
            "params": {
                "table": "OddChild",
                "columns": [
                    {"name": "id", "type": "Long Integer"},
                    {"name": "parent_id", "type": "Long Integer"},
                ],
            },
            "confirm": True,
        },
    )
    workspace.call(
        "create_relationship",
        {
            "path": str(db),
            "params": {
                "name": "OddRel",
                "source_table": "OddParent",
                "source_column": "id",
                "dest_table": "OddChild",
                "dest_column": "parent_id",
            },
            "confirm": True,
        },
    )
    relationships = workspace.call("get_relationships", {"path": str(db)})
    assert any(item["name"] == "OddRel" for item in relationships), relationships


def test_metadata_tools_serialize_and_extracted_schema_migrates_as_is(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("serialization")

    system_tables = workspace.call("get_system_tables", {"path": str(db)})
    assert isinstance(system_tables, list) and system_tables
    assert all(
        isinstance(item, dict) and str(item.get("name", "")).startswith("MSys")
        for item in system_tables
    ), system_tables

    schema = workspace.call(
        "extract_schema",
        {"path": str(db), "params": {"target_type": "sqlite"}},
    )
    assert schema["source"] == str(db)
    assert isinstance(schema["tables"], list) and schema["tables"]
    assert isinstance(schema["extracted_at"], str)
    datetime.fromisoformat(schema["extracted_at"])

    sqlite_target = workspace.base / "migration_target.db"
    upload = workspace.call(
        "upload_schema",
        {
            "path": str(db),
            "params": {
                "target_type": "sqlite",
                "connection_string": str(sqlite_target),
                "schema_json": schema,
            },
            "confirm": True,
        },
    )
    assert upload["tables_created"], upload
    assert upload["tables_failed"] == [], upload

    transfer = workspace.call(
        "transfer_data",
        {
            "path": str(db),
            "params": {
                "target_type": "sqlite",
                "connection_string": str(sqlite_target),
                "schema_json": schema,
            },
            "confirm": True,
        },
        timeout=120.0,
    )
    assert transfer["success"] is True and transfer["job_id"], transfer

    status = workspace.call(
        "get_migration_status",
        {"path": str(db), "params": {"job_id": transfer["job_id"]}},
    )
    assert status["id"] == transfer["job_id"]
    assert status["status"] == "completed"
    for key in ("started_at", "completed_at"):
        assert isinstance(status[key], str), status
        datetime.fromisoformat(status[key])
