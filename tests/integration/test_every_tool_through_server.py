"""Every ``full``-profile tool through the real MCP server on scratch fixture copies.

The live test calls all 131 tools with valid arguments and checks the shared result
contract (no SDK execution error, JSON-serializable structured dict with a boolean
``success``, and the expected effect where cheap).  Known failures carry
``xfail(strict=True)`` so fixing one makes pytest fail until its mark is removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from ms_access_mcp.server import build_server
from tests.helpers.every_tool_cases import CASES, Case, resolve_arguments
from tests.helpers.fake_registry import FakeRegistry

FIXTURE = Path(__file__).parent.parent / "fixtures" / "test_db.accdb"
FIXTURE_SHA256 = "8e1cdd683fb9cc5003dbce77e436f4537ed428defaf9755642504430de4b14e9"
SQLITE_DRIVER = "SQLite3 ODBC Driver"
# Driver 0.99991 reads uninitialized memory for every option left out; supply all.
SQLITE_OPTIONS = (
    "StepAPI=0;SyncPragma=NORMAL;NoTXN=0;Timeout=1000;ShortNames=0;LongNames=0;NoCreat=0;NoWCHAR=0;"
    "FKSupport=1;JournalMode=;OEMCP=0;LoadExt=;BigInt=0;JDConv=0;"
)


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


def _create_jet3_mdb(base: Path) -> Path:
    cscript = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "SysWOW64" / "cscript.exe"
    assert cscript.is_file(), "32-bit cscript.exe is required to build the Jet 3 fixture"
    mdb = base / "jet3.mdb"
    vbs = base / "make_jet3.vbs"
    script = (
        'Set e = CreateObject("DAO.PrivateDBEngine.36")\n'
        f'Set db = e.CreateDatabase("{mdb.as_posix()}", ";LANGID=0x0409;CP=1252;COUNTRY=0", 32)\n'
        'db.Execute "CREATE TABLE [T1] ([id] INTEGER, [name] TEXT(50))"\n'
        "db.Execute \"INSERT INTO [T1] ([id], [name]) VALUES (1, 'alpha')\"\n"
        "db.Execute \"INSERT INTO [T1] ([id], [name]) VALUES (2, 'beta')\"\n"
        "db.Close\n"
    )
    vbs.write_bytes(script.encode("utf-16-le"))
    done = subprocess.run(
        [str(cscript), "//nologo", str(vbs)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0 and mdb.is_file(), (
        f"failed to create Jet 3 fixture: returncode={done.returncode} stderr={done.stderr!r}"
    )
    return mdb


class _McpRunner:
    """Keep one MCP ``Client`` session (and its event loop) alive across test cases."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._client: Any = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="every-tool-mcp-client", daemon=True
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

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float) -> Any:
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
    def __init__(self, paths: dict[str, Path], sqlite_link_connect: str, shared: dict[str, Any]) -> None:
        self.paths = paths
        self.results: dict[str, dict[str, Any]] = {}
        self.sqlite_link_connect = sqlite_link_connect
        self._shared = shared
        self.runner: _McpRunner | None = None

    def report_text(self, name: str) -> str:
        """Return genuine Access report text for fixture setup through the shared adapter."""
        adapter = self._shared.get("adapter")
        if adapter is None or not getattr(adapter, "connected", False):
            return ""
        try:
            # Setup-only: use the correct acReport=3 export on the STA thread so the
            # import tool is tested with valid report text, not the broken export sibling.
            from ms_access_mcp.backends.access import vba as access_vba

            dispatcher = adapter._dispatcher  # noqa: SLF001
            return str(
                dispatcher.call(
                    lambda: access_vba.save_object_to_text(
                        dispatcher.access_app, 3, name
                    )
                )
            )
        except Exception:
            return ""


def _setup_paths(base: Path) -> dict[str, Path]:
    paths: dict[str, Path] = {}

    def copy_fixture(name: str, filename: str) -> Path:
        target = base / filename
        shutil.copy2(FIXTURE, target)
        paths[name] = target
        return target

    copy_fixture("main", "main.accdb")
    copy_fixture("compact", "compact.accdb")
    copy_fixture("salvage", "salvage.accdb")
    copy_fixture("repair_cli", "repair_cli.accdb")
    copy_fixture("deploy_source", "deploy_source.accdb")
    copy_fixture("deploy_target", "deploy_target.accdb")
    copy_fixture("import_all", "import_all.accdb")

    paths["create_db"] = base / "created.accdb"
    paths["jet3"] = _create_jet3_mdb(base)
    paths["jet3_out"] = base / "converted.mdb"

    paths["sqlite_target"] = base / "migration_target.db"
    paths["export_csv"] = base / "orders_export.csv"
    paths["schema_sql"] = base / "schema.sql"
    paths["export_object_dir"] = base / "export_object"
    paths["export_all_dir"] = base / "export_all"
    paths["export_all_form_file"] = paths["export_all_dir"] / "forms" / "forms_McpForm.txt"
    paths["ddl_dir"] = base / "ddl_export"
    paths["documentation_out"] = base / "documentation_report.md"
    paths["link_source"] = base / "link_source.db"
    return paths


def _create_sqlite_link_source(path: Path) -> str:
    connection = sqlite3.connect(path)
    connection.executescript(
        "create table pets(id integer primary key, name text); "
        "insert into pets values (1, 'through-server');"
    )
    connection.close()
    return f"ODBC;DRIVER={{{SQLITE_DRIVER}}};Database={path};{SQLITE_OPTIONS}"


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Any:
    base = tmp_path_factory.mktemp("every_tool")
    paths = _setup_paths(base)
    sqlite_link_connect = _create_sqlite_link_source(paths["link_source"])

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
        mp.delenv("ACCESS_MCP_ALLOW_DOC_WRITE", raising=False)

        from ms_access_mcp import doctor
        from ms_access_mcp.backends import BackendSelector
        from ms_access_mcp.mcp_tools import maintenance as maintenance_tools

        fake = FakeRegistry()
        fake.add_key("HKCU", "Software\\Microsoft\\Office\\16.0\\Access")
        fake.add_key(
            "HKCU",
            "Software\\Microsoft\\Office\\16.0\\Access\\Security\\Trusted Locations\\Location0",
            {"Path": str(base) + "\\", "Description": "through-server scratch"},
        )
        mp.setattr(maintenance_tools, "_trusted_location_registry", lambda: fake)
        mp.setattr(doctor, "_trusted_location_registry", lambda: fake)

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
        context = _Workspace(paths, sqlite_link_connect, shared)
        context.runner = runner
        yield context
    finally:
        try:
            close_shared()
        finally:
            if runner is not None:
                runner.close()
            # Wait briefly for any Access process we started to exit, then report only.
            deadline = time.monotonic() + 15.0
            remaining = _access_pids() - baseline_pids
            while remaining and time.monotonic() < deadline:
                time.sleep(0.5)
                remaining = _access_pids() - baseline_pids
            if remaining:
                print(f"LEFTOVER_ACCESS_PIDS: {sorted(remaining)}")
            assert not remaining, f"leftover MSACCESS.EXE PIDs: {sorted(remaining)}"
            mp.undo()
            assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


_CASE_PARAMS = [
    pytest.param(
        name,
        case,
        id=name,
        marks=(
            [pytest.mark.xfail(strict=True, reason=case.xfail_reason)]
            if case.xfail_reason
            else []
        ),
    )
    for name, case in CASES.items()
]


def test_every_tool_in_full_profile_has_a_case() -> None:
    async def list_tool_names() -> list[str]:
        async with Client(build_server("full")) as client:
            listed = await client.list_tools()
            return [tool.name for tool in listed.tools]

    tool_names = asyncio.run(list_tool_names())
    assert len(tool_names) == len(set(tool_names)), "duplicate tool names in full profile"
    assert set(CASES) == set(tool_names), (
        f"missing cases: {sorted(set(tool_names) - set(CASES))}; "
        f"extra cases: {sorted(set(CASES) - set(tool_names))}"
    )


@pytest.mark.com_integration
@pytest.mark.skipif(os.name != "nt", reason="Windows-only test")
@pytest.mark.skipif(not _has_access(), reason="Requires Microsoft Access (msaccess.exe)")
@pytest.mark.parametrize(("tool_name", "case"), _CASE_PARAMS)
def test_every_tool_through_server(
    workspace: _Workspace, tool_name: str, case: Case
) -> None:
    assert workspace.runner is not None
    arguments = resolve_arguments(case, workspace)
    result = workspace.runner.call_tool(tool_name, arguments, case.timeout)
    payload = result.structured_content
    if isinstance(payload, dict):
        workspace.results[tool_name] = payload
    else:
        workspace.results[tool_name] = {"success": False, "structured_content": payload}

    texts = [
        str(getattr(block, "text", ""))
        for block in (getattr(result, "content", None) or [])
    ]
    assert not any("Error executing tool" in text for text in texts), (
        f"{tool_name} raised through the MCP SDK: {texts}"
    )
    assert isinstance(payload, dict), (
        f"{tool_name}: structured_content is not a dict: {payload!r}; content={texts}"
    )
    assert isinstance(payload.get("success"), bool), (
        f"{tool_name}: success is not a boolean: {payload!r}"
    )
    try:
        json.dumps(payload)
    except (TypeError, ValueError) as exc:  # pragma: no cover - asserted contract
        raise AssertionError(f"{tool_name}: structured_content is not JSON: {exc}") from exc

    if case.expect_error is not None:
        assert payload.get("success") is False, f"{tool_name}: expected refusal, got {payload}"
        assert payload.get("error") == case.expect_error, (
            f"{tool_name}: expected exact refusal {case.expect_error!r}, got {payload.get('error')!r}"
        )
        assert getattr(result, "is_error", False) is True, result
        return

    assert payload.get("success") is True, f"{tool_name} arguments={arguments}: {payload}"
    assert getattr(result, "is_error", False) is False, result
    if case.check is not None:
        case.check(workspace, payload)
