"""Live S5 checks for versioning exports, imports, compare and schema DDL.

Every tool call goes through ``Client(build_server("full"))`` on scratch copies of
the fixture database.  One Access process is kept alive for the module, as in
``test_every_tool_through_server.py``.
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
            target=self._thread_main, name="versioning-live-mcp-client", daemon=True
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
    def __init__(self, base: Path, runner: _McpRunner, shared: dict[str, Any]) -> None:
        self.base = base
        self.runner = runner
        self._shared = shared
        self._counter = 0

    def new_db(self, name: str) -> Path:
        self._counter += 1
        target = self.base / f"{self._counter}_{name}.accdb"
        shutil.copy2(FIXTURE, target)
        return target

    def adapter(self, path: Path) -> Any:
        from ms_access_mcp.backends import BackendSelector

        adapter = BackendSelector.get_adapter(str(path), backend="com")
        adapter.connect(str(path))
        return adapter

    def call_tool(self, tool: str, arguments: dict[str, Any], timeout: float = 90.0) -> Any:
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

    def call_error(self, tool: str, arguments: dict[str, Any], timeout: float = 90.0) -> dict[str, Any]:
        result, payload = self.call_tool(tool, arguments, timeout)
        assert payload.get("success") is False, f"{tool} {arguments}: expected error, got {payload}"
        assert getattr(result, "is_error", False) is True, result
        assert isinstance(payload.get("error"), str) and payload["error"], payload
        return payload


def _read_export_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Any:
    if os.name != "nt" or not _has_access():
        pytest.skip("Requires Windows Microsoft Access (msaccess.exe)")

    base = tmp_path_factory.mktemp("versioning_live")
    mp = pytest.MonkeyPatch()
    baseline_pids = _access_pids()
    shared: dict[str, Any] = {"adapter": None, "path": None, "close": None, "state": None}
    runner: _McpRunner | None = None
    try:
        apptemp = base / "apptemp"
        apptemp.mkdir()
        mp.setattr(tempfile, "tempdir", str(apptemp))
        mp.setenv("ACCESS_MCP_ALLOWED_DIRS", str(base))
        mp.setenv("ACCESS_MCP_CREDENTIALS_FILE", str(base / "credentials.json"))
        mp.setenv("ACCESS_MCP_ENABLE_VBA_WRITES", "1")
        mp.setenv("ACCESS_MCP_BACKEND", "auto")

        from ms_access_mcp.backends import BackendSelector

        original_get_adapter = BackendSelector.get_adapter

        def close_shared() -> None:
            closer = shared.get("close")
            shared["adapter"] = None
            shared["path"] = None
            shared["close"] = None
            shared["state"] = None
            if callable(closer):
                closer()

        def patched_get_adapter(
            db_path: str,
            backend: Any = None,
            capabilities: Any = None,
        ) -> Any:
            if backend != "com":
                return original_get_adapter(
                    db_path=db_path, backend=backend, capabilities=capabilities
                )
            if shared.get("adapter") is not None and shared.get("path") != db_path:
                close_shared()
            if shared.get("adapter") is None:
                adapter = original_get_adapter(
                    db_path=db_path, backend="com", capabilities=capabilities
                )
                real_connect = adapter.connect
                real_disconnect = adapter.disconnect
                state = {"path": None}

                def connect(path: str | None = None, password: str = "", **kwargs: Any) -> None:
                    target = path if path is not None else db_path
                    if adapter.connected and state["path"] == target:
                        return
                    if adapter.connected:
                        real_disconnect()
                    real_connect(target, password=password, **kwargs)
                    state["path"] = target

                def disconnect() -> None:
                    # Keep one Access.Application alive for the whole COM group.
                    return None

                adapter.connect = connect
                adapter.disconnect = disconnect
                shared.update(
                    adapter=adapter,
                    path=db_path,
                    close=real_disconnect,
                    state=state,
                )
            return shared["adapter"]

        mp.setattr(BackendSelector, "get_adapter", staticmethod(patched_get_adapter))

        runner = _McpRunner()
        yield _Workspace(base, runner, shared)
    finally:
        try:
            close_shared()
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


def _create_query(adapter: Any, name: str, sql: str) -> None:
    dispatcher = adapter._dispatcher  # noqa: SLF001 - live test setup on the shared adapter
    dispatcher.call(lambda: dispatcher.current_db.CreateQueryDef(name, sql))


def _create_macro(adapter: Any, name: str, marker: str) -> None:
    from ms_access_mcp.backends.access.vba import load_object_from_text

    xml = (
        '<?xml version="1.0" encoding="UTF-16" standalone="no"?>\r\n'
        '<UserInterfaceMacro MinimumClientDesignVersion="14.0.0000.0000" '
        'xmlns="http://schemas.microsoft.com/office/accessservices/2009/11/application">'
        f'<Statements><Action Name="MessageBox"><Argument Name="Message">="{marker}"'
        "</Argument></Action></Statements></UserInterfaceMacro>"
    )
    escaped = (
        xml.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\015")
        .replace("\n", "\\012")
    )
    text = (
        'Version =196611\r\nPublishOption =1\r\nColumnsShown =0\r\nBegin\r\n'
        f'    Comment ="_AXL:{escaped}"\r\nEnd\r\n'
    )
    dispatcher = adapter._dispatcher  # noqa: SLF001 - live test setup on the shared adapter
    created = dispatcher.call(
        lambda: load_object_from_text(dispatcher.access_app, 4, name, text)
    )
    assert created is True, f"failed to create macro {name}"


def _create_form(adapter: Any, name: str, marker: str, *, with_module: bool = False) -> None:
    assert adapter.create_form(name) is True
    assert adapter.set_form_property(name, "Caption", marker) is True
    if with_module:
        assert adapter.add_control(name, "CommandButton", "cmdOddMarker") is True
        assert adapter.set_form_property(name, "HasModule", True) is True
        assert (
            adapter.set_control_event_procedure(
                name,
                "cmdOddMarker",
                "Click",
                'Private Sub cmdOddMarker_Click()\r\n    Debug.Print "form module"\r\nEnd Sub',
            )
            is True
        )


def _create_report(adapter: Any, name: str, marker: str, *, with_module: bool = False) -> None:
    assert adapter.create_report(name) is True
    assert adapter.set_report_property(name, "Caption", marker) is True
    if with_module:
        assert adapter.set_report_property(name, "HasModule", True) is True


def _create_module(adapter: Any, name: str, marker: str) -> None:
    assert adapter.create_module(name, module_type=1) is True
    assert adapter.set_vba_code(name, f"Public Sub OddMarkerProc()\r\n' {marker}\r\nEnd Sub\r\n") is True


def test_export_object_writes_real_text_for_every_kind(workspace: _Workspace) -> None:
    db = workspace.new_db("export_object")
    adapter = workspace.adapter(db)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    _create_macro(adapter, "OddMacro", "ODD_MACRO_MARKER")
    _create_report(adapter, "OddReport", "ODD_REPORT_MARKER")
    _create_form(adapter, "OddForm", "ODD_FORM_MARKER")
    _create_module(adapter, "OddModule", "ODD_MODULE_MARKER")

    out_dir = workspace.base / "export_object"
    cases = [
        ("query", "OddQuery", "ODD_QUERY_MARKER", "queries_OddQuery.txt"),
        ("macro", "OddMacro", "ODD_MACRO_MARKER", "macros_OddMacro.txt"),
        ("report", "OddReport", "ODD_REPORT_MARKER", "reports_OddReport.txt"),
        ("form", "OddForm", "ODD_FORM_MARKER", "forms_OddForm.txt"),
        ("module", "OddModule", "ODD_MODULE_MARKER", "modules_OddModule.bas"),
    ]
    for kind, name, marker, filename in cases:
        data = workspace.call(
            "versioning_export_object",
            {"path": str(db), "kind": kind, "name": name, "out_dir": str(out_dir)},
        )
        assert data["kind"] == kind
        assert data["name"] == name
        assert marker in data["data"], f"{kind} export did not contain {marker!r}: {data['data'][:300]!r}"
        path = Path(data["output_path"])
        assert path.name == filename
        assert marker in _read_export_text(path)
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(item[3] for item in cases)


def test_failed_or_missing_export_is_an_error_and_preserves_earlier_file(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("export_failure")
    adapter = workspace.adapter(db)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    out_dir = workspace.base / "export_failure"

    first = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(out_dir)},
    )
    target = Path(first["output_path"])
    good_bytes = target.read_bytes()
    assert good_bytes
    assert sorted(p.name for p in out_dir.iterdir()) == [target.name]

    from ms_access_mcp.backends.versioning import VersioningBackend

    original_save = VersioningBackend._save_as_text

    def empty_for_query(self: Any, kind: int, name: str) -> str:
        if kind == 1 and name == "OddQuery":
            return ""
        return original_save(self, kind, name)

    with monkeypatch.context() as ctx:
        ctx.setattr(VersioningBackend, "_save_as_text", empty_for_query)
        payload = workspace.call_error(
            "versioning_export_object",
            {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(out_dir)},
        )
        assert "OddQuery" in payload["error"]
    assert target.read_bytes() == good_bytes
    assert sorted(p.name for p in out_dir.iterdir()) == [target.name]

    with monkeypatch.context() as ctx:
        def boom(self: Any, name: str) -> str:
            raise RuntimeError("forced export failure")

        ctx.setattr(VersioningBackend, "export_query_to_text", boom)
        payload = workspace.call_error(
            "versioning_export_object",
            {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(out_dir)},
        )
        assert "forced export failure" in payload["error"]
    assert target.read_bytes() == good_bytes
    assert sorted(p.name for p in out_dir.iterdir()) == [target.name]

    payload = workspace.call_error(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "NoSuchQuery", "out_dir": str(out_dir)},
    )
    assert "NoSuchQuery" in payload["error"]
    assert not (out_dir / "queries_NoSuchQuery.txt").exists()
    assert sorted(p.name for p in out_dir.iterdir()) == [target.name]


def test_export_all_lists_objects_reports_failures_and_skips_document_modules(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("export_all")
    adapter = workspace.adapter(db)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    _create_macro(adapter, "OddMacro", "ODD_MACRO_MARKER")
    _create_report(adapter, "OddReport", "ODD_REPORT_MARKER", with_module=True)
    _create_form(adapter, "OddForm", "ODD_FORM_MARKER", with_module=True)
    _create_module(adapter, "OddModule", "ODD_MODULE_MARKER")

    from ms_access_mcp.backends.access import AccessAdapter

    original_form_names = AccessAdapter._versioning_form_names

    def form_names_with_missing(self: Any) -> list[str]:
        return list(original_form_names(self)) + ["GhostForm"]

    out_dir = workspace.base / "export_all"
    with monkeypatch.context() as ctx:
        ctx.setattr(AccessAdapter, "_versioning_form_names", form_names_with_missing)
        data = workspace.call(
            "versioning_export_all", {"path": str(db), "out_dir": str(out_dir)}
        )

    exported = data["exported"]
    assert "OddForm" in exported["forms"], exported
    assert "OddReport" in exported["reports"], exported
    assert "OddMacro" in exported["macros"], exported
    assert "OddQuery" in exported["queries"], exported
    assert exported["modules"] == ["OddModule"], exported
    assert "GhostForm" in data["failed"]["forms"], data.get("failed")
    assert any("GhostForm" in error for error in data["errors"]), data.get("errors")
    module_files = sorted(p.name for p in (out_dir / "modules").iterdir())
    assert module_files == ["modules_OddModule.bas"], module_files
    for kind, name, marker, filename in [
        ("forms", "OddForm", "ODD_FORM_MARKER", "forms_OddForm.txt"),
        ("reports", "OddReport", "ODD_REPORT_MARKER", "reports_OddReport.txt"),
        ("macros", "OddMacro", "ODD_MACRO_MARKER", "macros_OddMacro.txt"),
        ("queries", "OddQuery", "ODD_QUERY_MARKER", "queries_OddQuery.txt"),
        ("modules", "OddModule", "ODD_MODULE_MARKER", "modules_OddModule.bas"),
    ]:
        text = _read_export_text(out_dir / kind / filename)
        assert marker in text, f"{kind}/{name} file missing marker {marker!r}: {text[:300]!r}"


def test_export_schema_ddl_contains_tables_and_relationships(workspace: _Workspace) -> None:
    db = workspace.new_db("schema_ddl")
    out_dir = workspace.base / "schema_ddl"
    data = workspace.call(
        "versioning_export_schema_ddl", {"path": str(db), "out_dir": str(out_dir)}
    )
    assert data["tables_exported"] >= 8, data
    assert data["relationships_exported"] >= 4, data
    tables_file = out_dir / "schema" / "ddl_tables.sql"
    rels_file = out_dir / "schema" / "ddl_relationships.sql"
    assert Path(data["ddl_tables"]) == tables_file
    assert Path(data["ddl_relationships"]) == rels_file
    tables_text = _read_export_text(tables_file)
    rels_text = _read_export_text(rels_file)
    assert "CREATE TABLE [Orders]" in tables_text, tables_text[:500]
    assert "CREATE TABLE [Customers]" in tables_text, tables_text[:500]
    assert "CustomersOrders" in rels_text, rels_text
    assert "REFERENCES [Customers]" in rels_text, rels_text


def test_export_all_listing_failure_is_error_and_keeps_earlier_files(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("export_all_listing_failure")
    adapter = workspace.adapter(db)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    out_dir = workspace.base / "export_all_listing_failure"
    workspace.call("versioning_export_all", {"path": str(db), "out_dir": str(out_dir)})
    query_file = out_dir / "queries" / "queries_OddQuery.txt"
    before_bytes = query_file.read_bytes()
    before_files = sorted(
        item.relative_to(out_dir).as_posix() for item in out_dir.rglob("*") if item.is_file()
    )

    class BadDB:
        @property
        def QueryDefs(self) -> Any:
            raise RuntimeError("query listing exploded")

    with monkeypatch.context() as ctx:
        ctx.setattr(adapter._dispatcher, "_current_db", BadDB())
        payload = workspace.call_error(
            "versioning_export_all", {"path": str(db), "out_dir": str(out_dir)}
        )
    assert "query" in payload["error"].lower(), payload["error"]
    assert "query listing exploded" in payload["error"]
    assert query_file.read_bytes() == before_bytes
    assert sorted(
        item.relative_to(out_dir).as_posix() for item in out_dir.rglob("*") if item.is_file()
    ) == before_files


def test_schema_ddl_listing_failure_is_error_and_empty_relationships_succeed(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("schema_ddl_listing_failure")
    out_dir = workspace.base / "schema_ddl_listing_failure"
    data = workspace.call(
        "versioning_export_schema_ddl", {"path": str(db), "out_dir": str(out_dir)}
    )
    tables_file = Path(data["ddl_tables"])
    rels_file = Path(data["ddl_relationships"])
    tables_bytes = tables_file.read_bytes()
    rels_bytes = rels_file.read_bytes()
    assert tables_bytes and rels_bytes

    from ms_access_mcp.backends.access import AccessAdapter

    def failing_relationship_lister(self: Any) -> list[Any]:
        raise RuntimeError("relationship listing exploded")

    with monkeypatch.context() as ctx:
        ctx.setattr(AccessAdapter, "_schema_ddl_relationships", failing_relationship_lister)
        payload = workspace.call_error(
            "versioning_export_schema_ddl", {"path": str(db), "out_dir": str(out_dir)}
        )
    assert "relationship" in payload["error"].lower(), payload["error"]
    assert "relationship listing exploded" in payload["error"]
    assert tables_file.read_bytes() == tables_bytes
    assert rels_file.read_bytes() == rels_bytes

    def failing_table_lister(self: Any) -> list[Any]:
        raise RuntimeError("table listing exploded")

    with monkeypatch.context() as ctx:
        ctx.setattr(AccessAdapter, "_schema_ddl_tables", failing_table_lister)
        payload = workspace.call_error(
            "versioning_export_schema_ddl", {"path": str(db), "out_dir": str(out_dir)}
        )
    assert "table" in payload["error"].lower(), payload["error"]
    assert "table listing exploded" in payload["error"]
    assert tables_file.read_bytes() == tables_bytes
    assert rels_file.read_bytes() == rels_bytes

    empty_db = workspace.base / "schema_ddl_empty.accdb"
    workspace.call(
        "create_access_database",
        {"path": str(empty_db), "params": {"format": "accdb"}, "confirm": True},
    )
    empty_out = workspace.base / "schema_ddl_empty"
    empty = workspace.call(
        "versioning_export_schema_ddl", {"path": str(empty_db), "out_dir": str(empty_out)}
    )
    assert empty["tables_exported"] == 0, empty
    assert empty["relationships_exported"] == 0, empty
    assert Path(empty["ddl_tables"]).is_file()
    assert Path(empty["ddl_relationships"]).is_file()
    assert Path(empty["ddl_relationships"]).read_bytes() == b""


def test_export_object_encodes_names_so_space_and_underscore_do_not_collide(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("name_collision")
    adapter = workspace.adapter(db)
    _create_query(adapter, "A_B", 'SELECT "UNDERSCORE_MARKER" AS marker')
    _create_query(adapter, "A B", 'SELECT "SPACE_MARKER" AS marker')
    out_dir = workspace.base / "name_collision"
    underscore = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "A_B", "out_dir": str(out_dir)},
    )
    underscore_path = Path(underscore["output_path"])
    underscore_bytes = underscore_path.read_bytes()
    assert underscore_path.name == "queries_A_B.txt"
    assert "UNDERSCORE_MARKER" in underscore["data"]

    space = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "A B", "out_dir": str(out_dir)},
    )
    space_path = Path(space["output_path"])
    assert space_path != underscore_path
    assert space_path.name == "queries_A B.txt"
    assert "SPACE_MARKER" in space["data"]
    assert underscore_path.read_bytes() == underscore_bytes
    assert sorted(p.name for p in out_dir.iterdir()) == ["queries_A B.txt", "queries_A_B.txt"]


def test_export_all_import_all_round_trip_preserves_encoded_query_names(
    workspace: _Workspace,
) -> None:
    source = workspace.new_db("encoded_names_source")
    adapter = workspace.adapter(source)
    markers = {
        "A/B": "MARK_SLASH",
        "A_B": "MARK_UNDERSCORE",
        "A B": "MARK_SPACE",
        "50% off?": "MARK_PERCENT",
        "CON": "MARK_DEVICE",
    }
    for name, marker in markers.items():
        _create_query(adapter, name, f'SELECT "{marker}" AS marker')
    export_dir = workspace.base / "encoded_names_export"
    exported = workspace.call(
        "versioning_export_all", {"path": str(source), "out_dir": str(export_dir)}
    )
    assert set(exported["exported"]["queries"]) == set(markers)
    expected_files = [
        "queries_A%2FB.txt",
        "queries_A_B.txt",
        "queries_A B.txt",
        "queries_50%25 off%3F.txt",
        "queries_%43ON.txt",
    ]
    assert sorted(p.name for p in (export_dir / "queries").iterdir()) == sorted(expected_files)

    new_db = workspace.base / "encoded_names_new.accdb"
    workspace.call(
        "create_access_database",
        {"path": str(new_db), "params": {"format": "accdb"}, "confirm": True},
    )
    imported = workspace.call(
        "versioning_import_all",
        {"path": str(new_db), "input_dir": str(export_dir), "confirm": True},
        timeout=120.0,
    )
    assert not imported.get("errors"), imported
    assert set(imported["imported"]["queries"]) == set(markers)

    compared = workspace.call(
        "versioning_compare",
        {"path": str(new_db), "export_dir": str(export_dir)},
    )
    assert compared["new"] == [], compared
    assert compared["missing"] == [], compared
    assert compared["changed"] == [], compared
    unchanged_queries = {
        item["name"] for item in compared["unchanged"] if item["type"] == "query"
    }
    assert unchanged_queries == set(markers)

    for index, (name, marker) in enumerate(markers.items()):
        check_dir = workspace.base / f"encoded_names_check_{index}"
        check = workspace.call(
            "versioning_export_object",
            {"path": str(new_db), "kind": "query", "name": name, "out_dir": str(check_dir)},
        )
        assert marker in check["data"], (name, check["data"])


def test_export_all_import_all_round_trip_into_empty_database(workspace: _Workspace) -> None:
    source = workspace.new_db("roundtrip_source")
    adapter = workspace.adapter(source)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    _create_macro(adapter, "OddMacro", "ODD_MACRO_MARKER")
    _create_report(adapter, "OddReport", "ODD_REPORT_MARKER")
    _create_form(adapter, "OddForm", "ODD_FORM_MARKER")
    _create_module(adapter, "OddModule", "ODD_MODULE_MARKER")

    export_dir = workspace.base / "roundtrip_export"
    exported = workspace.call(
        "versioning_export_all", {"path": str(source), "out_dir": str(export_dir)}
    )
    assert not any((exported.get("failed") or {}).values()), exported.get("failed")
    assert not exported.get("errors"), exported.get("errors")

    new_db = workspace.base / "roundtrip_new.accdb"
    workspace.call(
        "create_access_database",
        {"path": str(new_db), "params": {"format": "accdb"}, "confirm": True},
    )
    imported = workspace.call(
        "versioning_import_all",
        {"path": str(new_db), "input_dir": str(export_dir), "confirm": True},
        timeout=120.0,
    )
    assert not imported.get("errors"), imported
    assert "OddForm" in imported["imported"]["forms"]
    assert "OddReport" in imported["imported"]["reports"]
    assert "OddMacro" in imported["imported"]["macros"]
    assert "OddQuery" in imported["imported"]["queries"]
    assert "OddModule" in imported["imported"]["modules"]

    forms = workspace.call("get_forms", {"path": str(new_db), "params": {}})
    reports = workspace.call("get_reports", {"path": str(new_db), "params": {}})
    macros = workspace.call("get_macros", {"path": str(new_db), "params": {}})
    modules = workspace.call("get_modules", {"path": str(new_db), "params": {}})
    assert "OddForm" in [item["name"] for item in forms], forms
    assert "OddReport" in [item["name"] for item in reports], reports
    assert "OddMacro" in [item["name"] for item in macros], macros
    assert "OddModule" in [item["name"] for item in modules], modules
    query_check_dir = workspace.base / "roundtrip_query_check"
    query_export = workspace.call(
        "versioning_export_object",
        {
            "path": str(new_db),
            "kind": "query",
            "name": "OddQuery",
            "out_dir": str(query_check_dir),
        },
    )
    assert "ODD_QUERY_MARKER" in query_export["data"]

    compared = workspace.call(
        "versioning_compare",
        {"path": str(new_db), "export_dir": str(export_dir)},
    )
    assert compared["new"] == [], compared
    assert compared["missing"] == [], compared
    assert compared["changed"] == [], compared
    unchanged = {(item["type"], item["name"]) for item in compared["unchanged"]}
    assert {
        ("form", "OddForm"),
        ("report", "OddReport"),
        ("macro", "OddMacro"),
        ("query", "OddQuery"),
        ("module", "OddModule"),
    } <= unchanged, unchanged


def test_failed_import_leaves_existing_object_unchanged(workspace: _Workspace) -> None:
    db = workspace.new_db("import_failure")
    adapter = workspace.adapter(db)
    _create_query(adapter, "OddQuery", 'SELECT "ODD_QUERY_MARKER" AS marker')
    _create_form(adapter, "OddForm", "ODD_FORM_MARKER")

    bad = workspace.base / "bad_import.txt"
    bad.write_text("this is not a valid Access object definition", encoding="utf-8")

    query_before_dir = workspace.base / "import_failure_query_before"
    query_before = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(query_before_dir)},
    )
    assert "ODD_QUERY_MARKER" in query_before["data"]
    payload = workspace.call_error(
        "versioning_import_object",
        {
            "path": str(db),
            "kind": "query",
            "name": "OddQuery",
            "file_path": str(bad),
            "confirm": True,
        },
    )
    assert "OddQuery" in payload["error"]
    query_after_dir = workspace.base / "import_failure_query_after"
    query_after = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(query_after_dir)},
    )
    assert query_after["data"] == query_before["data"]

    before_dir = workspace.base / "import_failure_before"
    before = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "form", "name": "OddForm", "out_dir": str(before_dir)},
    )
    payload = workspace.call_error(
        "versioning_import_object",
        {
            "path": str(db),
            "kind": "form",
            "name": "OddForm",
            "file_path": str(bad),
            "confirm": True,
        },
    )
    assert "OddForm" in payload["error"]
    after_dir = workspace.base / "import_failure_after"
    after = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "form", "name": "OddForm", "out_dir": str(after_dir)},
    )
    assert after["data"] == before["data"]

    input_dir = workspace.base / "import_failure_all"
    (input_dir / "queries").mkdir(parents=True)
    shutil.copy2(bad, input_dir / "queries" / "queries_OddQuery.txt")
    imported = workspace.call(
        "versioning_import_all",
        {"path": str(db), "input_dir": str(input_dir), "confirm": True},
    )
    assert any("OddQuery" in error for error in (imported.get("errors") or [])), imported
    query_after_all_dir = workspace.base / "import_failure_query_after_all"
    query_after_all = workspace.call(
        "versioning_export_object",
        {"path": str(db), "kind": "query", "name": "OddQuery", "out_dir": str(query_after_all_dir)},
    )
    assert query_after_all["data"] == query_before["data"]
