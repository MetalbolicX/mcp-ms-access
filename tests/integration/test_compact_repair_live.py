"""Live T4 checks for compact/repair and the msaccess.exe /compact escalation.

Every tool under test is called through ``Client(build_server("full"))`` on
scratch copies of the fixture database.  Helper actions run in fresh subprocesses
so each DAO/Access lifecycle is isolated and timed out.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from ms_access_mcp.server import build_server

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent.parent / "fixtures" / "test_db.accdb"
FIXTURE_SHA256 = "8e1cdd683fb9cc5003dbce77e436f4537ed428defaf9755642504430de4b14e9"
PASSWORD = "compact-canary-7f3a"
HELPER_TIMEOUT = 180.0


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


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _McpRunner:
    """Keep one MCP ``Client`` session and its event loop alive across tests."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._client: Any = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._thread_main, name="compact-repair-live-mcp-client", daemon=True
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

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 120.0) -> Any:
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
        self.apptemp = base / "apptemp"
        self.runner = runner
        self._counter = 0

    def new_db(self, name: str) -> Path:
        self._counter += 1
        target = self.base / f"{self._counter}_{name}.accdb"
        shutil.copy2(FIXTURE, target)
        return target

    def call_tool(
        self, tool: str, arguments: dict[str, Any], timeout: float = 120.0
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

    def call(
        self, tool: str, arguments: dict[str, Any], timeout: float = 120.0
    ) -> Any:
        result, payload = self.call_tool(tool, arguments, timeout)
        assert payload.get("success") is True, f"{tool} {arguments}: {payload}"
        assert getattr(result, "is_error", False) is False, result
        return payload.get("data")

    def call_error(
        self, tool: str, arguments: dict[str, Any], timeout: float = 120.0
    ) -> dict[str, Any]:
        result, payload = self.call_tool(tool, arguments, timeout)
        assert payload.get("success") is False, f"{tool} {arguments}: expected error, got {payload}"
        assert getattr(result, "is_error", False) is True, result
        assert isinstance(payload.get("error"), str) and payload["error"], payload
        return payload


def _run_helper(action: str, *args: str) -> str:
    done = subprocess.run(
        [sys.executable, "-u", str(Path(__file__)), action, *args],
        capture_output=True,
        text=True,
        timeout=HELPER_TIMEOUT,
        check=False,
    )
    assert done.returncode == 0, (
        f"helper {action} exited {done.returncode}\nstdout={done.stdout}\nstderr={done.stderr}"
    )
    return done.stdout.strip()


def _build_rich(path: Path, other: Path) -> None:
    done = _run_helper("build_rich", str(path), str(other))
    assert "BUILT" in done, done


def _snapshot(path: Path) -> dict[str, Any]:
    return json.loads(_run_helper("snapshot", str(path)))


def _assert_no_compact_artifacts(db: Path) -> None:
    leftovers = sorted(
        item.name
        for item in db.parent.iterdir()
        if item.name.startswith(f"{db.stem}.compact-")
        or item.name.lower().endswith((".laccdb", ".ldb"))
    )
    assert leftovers == [], leftovers


def _assert_original_untouched(db: Path, original: bytes, mtime_ns: int) -> None:
    assert db.read_bytes() == original
    assert db.stat().st_mtime_ns == mtime_ns


def test_compact_repair_compacts_rich_database_through_server(workspace: _Workspace) -> None:
    db = workspace.new_db("rich")
    other = workspace.base / "linked_source.accdb"
    shutil.copy2(FIXTURE, other)
    _build_rich(db, other)
    before = _snapshot(db)
    original_size = db.stat().st_size

    data = workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )

    final_size = db.stat().st_size
    assert data["path"] == str(db)
    assert data["mode"] == "compact"
    assert data["output_path"] is None
    stats = data["stats"]
    assert isinstance(stats, dict), stats
    assert stats["original_size"] == original_size
    assert 0 < stats["compacted_size"] <= final_size < original_size
    _assert_no_compact_artifacts(db)

    backup_dir = workspace.apptemp / "ms_access_backups"
    manifests = list(backup_dir.glob("*.manifest.json"))
    assert any(
        json.loads(item.read_text()).get("source_path") == str(db) for item in manifests
    ), manifests

    after = _snapshot(db)
    for key in ("tables", "links", "queries", "relations", "properties"):
        assert after[key] == before[key], f"{key} changed: before={before[key]!r} after={after[key]!r}"
    assert after["forms"] == before["forms"] == ["frmCompactProbe"]
    assert after["macros"] == before["macros"] == ["mcrCompactProbe"]
    assert after["modules"] == before["modules"] == ["modCompactProbe"]
    assert after["vba"] == before["vba"]
    assert "CompactProbe = 42" in after["vba"]["modCompactProbe"]

    tables = [item["name"] for item in workspace.call("get_tables", {"path": str(db)})]
    assert {"Orders", "Customers"} <= set(tables)
    rows = workspace.call(
        "query_data",
        {"path": str(db), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
    )
    assert rows == [{"n": 6}]


@pytest.mark.parametrize("mode", ["repair", "compact_and_repair"])
def test_compact_repair_other_modes_preserve_rows(workspace: _Workspace, mode: str) -> None:
    db = workspace.new_db(f"mode_{mode}")
    original_size = db.stat().st_size

    data = workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": mode}, "confirm": True},
        timeout=180.0,
    )

    assert data["mode"] == mode
    assert data["stats"]["original_size"] == original_size
    assert 0 < data["stats"]["compacted_size"] <= db.stat().st_size < original_size
    rows = workspace.call(
        "query_data",
        {"path": str(db), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
    )
    assert rows == [{"n": 6}]
    _assert_no_compact_artifacts(db)


def test_compact_repair_failed_verification_leaves_original(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("verify_fail")
    original = db.read_bytes()
    mtime_ns = db.stat().st_mtime_ns

    import ms_access_mcp.backends.compact as compact

    def fail_verify(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("injected verification failure")

    monkeypatch.setattr(compact, "_verify_compacted_database", fail_verify)
    db.chmod(stat.S_IREAD)
    try:
        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
    finally:
        db.chmod(stat.S_IREAD | stat.S_IWRITE)

    assert "injected verification failure" in payload["error"]
    _assert_original_untouched(db, original, mtime_ns)
    _assert_no_compact_artifacts(db)


def test_compact_repair_failed_compact_leaves_original(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("compact_fail")
    original = db.read_bytes()
    mtime_ns = db.stat().st_mtime_ns

    import ms_access_mcp.backends.compact as compact

    def fail_compact(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("injected compact failure")

    monkeypatch.setattr(compact, "_compact_database_files", fail_compact)
    db.chmod(stat.S_IREAD)
    try:
        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
    finally:
        db.chmod(stat.S_IREAD | stat.S_IWRITE)

    assert "injected compact failure" in payload["error"]
    _assert_original_untouched(db, original, mtime_ns)
    _assert_no_compact_artifacts(db)


def test_compact_repair_failed_replace_leaves_original(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("replace_fail")
    original = db.read_bytes()
    mtime_ns = db.stat().st_mtime_ns
    real_replace = os.replace

    def fail_replace(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == db.resolve():
            raise OSError("injected replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_replace)
    db.chmod(stat.S_IREAD)
    try:
        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
    finally:
        db.chmod(stat.S_IREAD | stat.S_IWRITE)

    assert "injected replace failure" in payload["error"]
    _assert_original_untouched(db, original, mtime_ns)
    _assert_no_compact_artifacts(db)


def test_compact_repair_refuses_when_original_opens_after_first_check(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("opened_mid_compact")
    initial = db.read_bytes()
    mtime_ns = db.stat().st_mtime_ns

    import ms_access_mcp.backends.compact as compact

    real_verify = compact._verify_compacted_database
    holder: list[subprocess.Popen[str]] = []

    def verify_while_open(*args: Any, **kwargs: Any) -> None:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(Path(__file__)),
                "hold_and_write",
                str(db),
                "held_later_write",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"
        holder.append(proc)
        real_verify(*args, **kwargs)

    monkeypatch.setattr(compact, "_verify_compacted_database", verify_while_open)
    try:
        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
        assert "open" in payload["error"].lower() or "in use" in payload["error"].lower()
        assert holder, "holder process was not started during verification"
        _assert_original_untouched(db, initial, mtime_ns)
        assert "held_later_write" not in json.loads(_run_helper("list_tables", str(db)))

        proc = holder[0]
        assert proc.stdin is not None
        proc.stdin.write("write\n")
        proc.stdin.flush()
        if proc.stdout is not None:
            assert proc.stdout.readline().strip() == "DONE"
        assert proc.wait(timeout=30) == 0
        assert "held_later_write" in json.loads(_run_helper("list_tables", str(db)))
        _assert_no_compact_artifacts(db)
    finally:
        for proc in holder:
            if proc.poll() is None:
                if proc.stdin is not None:
                    proc.stdin.write("close\n")
                    proc.stdin.flush()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=30)


def test_compact_repair_refuses_when_original_changes_after_copy(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = workspace.new_db("changed_mid_compact")
    initial = db.read_bytes()

    import ms_access_mcp.backends.compact as compact

    real_verify = compact._verify_compacted_database

    def verify_after_original_change(*args: Any, **kwargs: Any) -> None:
        _run_helper("add_table_and_close", str(db), "changed_after_copy")
        real_verify(*args, **kwargs)

    monkeypatch.setattr(compact, "_verify_compacted_database", verify_after_original_change)

    payload = workspace.call_error(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )

    assert "changed" in payload["error"].lower() or "different" in payload["error"].lower()
    assert db.read_bytes() != initial
    assert "changed_after_copy" in json.loads(_run_helper("list_tables", str(db)))
    _assert_no_compact_artifacts(db)


def test_compact_repair_does_not_run_autoexec(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_dir = workspace.base / "startup_case"
    case_dir.mkdir()
    db = case_dir / "startup.accdb"
    _run_helper("build_startup", str(db))
    marker = case_dir / "startup_marker.marker"
    assert not marker.exists()
    original = db.read_bytes()

    import ms_access_mcp.backends.compact as compact

    with monkeypatch.context() as patch:
        patch.setattr(
            compact,
            "_verify_compacted_database",
            lambda *_a, **_k: (_ for _ in ()).throw(
                RuntimeError("injected verification failure")
            ),
        )
        workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
    assert not marker.exists()
    assert db.read_bytes() == original
    _assert_no_compact_artifacts(db)

    workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )
    assert not marker.exists()
    assert "StartupNotes" in json.loads(_run_helper("list_tables", str(db)))
    _assert_no_compact_artifacts(db)

    control_dir = case_dir / "control"
    control_dir.mkdir()
    control_db = control_dir / "startup.accdb"
    shutil.copy2(db, control_db)
    _run_helper("fire_startup_control", str(control_db))
    assert (control_dir / "startup_marker.marker").is_file()
    assert not marker.exists()
    _assert_no_compact_artifacts(db)


@pytest.mark.parametrize("encrypted", [False, True])
def test_compact_repair_keeps_newer_ace_format_header(
    workspace: _Workspace, encrypted: bool
) -> None:
    from ms_access_mcp.credentials import write_entry

    tag = "enc" if encrypted else "plain"
    db = workspace.base / f"v14_{tag}.accdb"
    _run_helper("build_versioned", str(db), "256", "1" if encrypted else "0")
    if encrypted:
        write_entry(str(db), PASSWORD, local=True)
    before_header = db.read_bytes()[:24]

    workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )

    assert db.read_bytes()[:24] == before_header
    assert "version_check" in json.loads(_run_helper("list_tables", str(db)))
    _assert_no_compact_artifacts(db)


def test_compact_repair_password_protected_keeps_password_and_data(
    workspace: _Workspace,
) -> None:
    from ms_access_mcp.credentials import write_entry

    db = workspace.base / "encrypted.accdb"
    _run_helper("build_encrypted", str(db))
    original_size = db.stat().st_size
    write_entry(str(db), PASSWORD, local=True)

    data = workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )

    assert PASSWORD not in json.dumps(data)
    assert data["stats"]["original_size"] == original_size
    assert data["stats"]["compacted_size"] > 0
    assert db.stat().st_size > 0
    assert (workspace.base / ".ms-access-mcp.json").is_file()
    assert not (workspace.base / "userhome" / ".ms-access-mcp" / "credentials.json").exists()
    assert not (workspace.base / "credentials.json").exists()
    check = json.loads(_run_helper("check_encrypted", str(db)))
    assert check["unprotected_open_refused"] is True
    assert check["rows"] == [{"id": 1, "note": "secret row"}]
    assert PASSWORD not in json.dumps(check)

    tables = [item["name"] for item in workspace.call("get_tables", {"path": str(db)})]
    assert "compact_secret" in tables
    _assert_no_compact_artifacts(db)


def test_compact_repair_refuses_when_database_is_open_elsewhere(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("open_elsewhere")
    original = db.read_bytes()

    holder = subprocess.Popen(
        [sys.executable, "-u", str(Path(__file__)), "hold_open", str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        ready = holder.stdout.readline().strip()
        assert ready == "READY", (ready, holder.stderr.read() if holder.stderr else "")

        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
        assert "open" in payload["error"].lower() or "in use" in payload["error"].lower()
        assert db.read_bytes() == original
    finally:
        if holder.stdin is not None:
            holder.stdin.write("\n")
            holder.stdin.flush()
        try:
            holder.wait(timeout=30)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait(timeout=30)
    _assert_no_compact_artifacts(db)


def test_compact_repair_refuses_when_server_holds_cached_connection(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("cached_connection")
    original = db.read_bytes()
    workspace.call("connect_access", {"path": str(db)})
    try:
        payload = workspace.call_error(
            "maintenance_compact_repair",
            {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
            timeout=180.0,
        )
        assert "open" in payload["error"].lower() or "in use" in payload["error"].lower()
        assert db.read_bytes() == original
    finally:
        workspace.call("disconnect_access", {})

    workspace.call(
        "maintenance_compact_repair",
        {"path": str(db), "params": {"mode": "compact"}, "confirm": True},
        timeout=180.0,
    )
    assert db.stat().st_size < len(original)
    tables = [item["name"] for item in workspace.call("get_tables", {"path": str(db)})]
    assert {"Orders", "Customers"} <= set(tables)
    _assert_no_compact_artifacts(db)


def test_compact_repair_cli_command_works(workspace: _Workspace) -> None:
    db = workspace.new_db("cli_compact")
    original_size = db.stat().st_size
    env = dict(os.environ)
    env["ACCESS_MCP_ALLOWED_DIRS"] = str(workspace.base)
    env["ACCESS_MCP_CREDENTIALS_FILE"] = str(workspace.base / "credentials.json")
    env["ACCESS_MCP_BACKEND"] = "auto"
    env["TEMP"] = str(workspace.apptemp)
    env["TMP"] = str(workspace.apptemp)
    env["TMPDIR"] = str(workspace.apptemp)

    done = subprocess.run(
        [
            sys.executable,
            "-u",
            "-m",
            "ms_access_mcp.cli",
            "maintenance",
            "compact-repair",
            str(db),
            "--allow-write",
            "--yes",
            "--json",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == 0, f"stdout={done.stdout}\nstderr={done.stderr}"
    payload = json.loads(done.stdout)
    assert payload["success"] is True, payload
    assert payload["data"]["path"] == str(db)
    assert payload["data"]["stats"]["original_size"] == original_size
    assert 0 < payload["data"]["stats"]["compacted_size"] <= db.stat().st_size < original_size
    rows = workspace.call(
        "query_data",
        {"path": str(db), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
    )
    assert rows == [{"n": 6}]
    _assert_no_compact_artifacts(db)


def test_repair_with_access_cli_produces_new_verified_target(
    workspace: _Workspace,
) -> None:
    db = workspace.new_db("repair_cli")
    original = db.read_bytes()

    stale_dir = Path(tempfile.gettempdir()) / "ms_access_cli_repair"
    stale_dir.mkdir(parents=True, exist_ok=True)
    stale = stale_dir / f"repair_{db.name}"
    shutil.copy2(FIXTURE, stale)
    stale_bytes = stale.read_bytes()

    data = workspace.call(
        "maintenance_repair_with_access_cli",
        {"path": str(db), "params": {}, "confirm": True},
        timeout=180.0,
    )

    assert data["original_path"] == str(db)
    assert isinstance(data["exe_used"], str) and data["exe_used"]
    target = Path(data["target_path"])
    assert target.is_file() and target.stat().st_size > 0
    assert target.resolve() != db.resolve()
    assert target.resolve() != stale.resolve()
    assert stale.read_bytes() == stale_bytes
    assert db.read_bytes() == original

    tables = [item["name"] for item in workspace.call("get_tables", {"path": str(target)})]
    assert {"Orders", "Customers"} <= set(tables)
    rows = workspace.call(
        "query_data",
        {"path": str(target), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
    )
    assert rows == [{"n": 6}]


def test_repair_with_access_cli_timeout_only_ends_its_own_process(
    workspace: _Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ms_access_mcp.application.maintenance as maintenance

    db = workspace.new_db("repair_timeout")
    original = db.read_bytes()
    before_pids = _access_pids()
    monkeypatch.setattr(maintenance, "ACCESS_CLI_REPAIR_TIMEOUT", 0.01)

    payload = workspace.call_error(
        "maintenance_repair_with_access_cli",
        {"path": str(db), "params": {}, "confirm": True},
        timeout=60.0,
    )

    assert "timed out" in payload["error"].lower()
    assert db.read_bytes() == original
    deadline = time.monotonic() + 15.0
    remaining = _access_pids() - before_pids
    while remaining and time.monotonic() < deadline:
        time.sleep(0.5)
        remaining = _access_pids() - before_pids
    assert not remaining, f"leftover MSACCESS.EXE PIDs after timeout: {sorted(remaining)}"
    assert before_pids <= _access_pids()


@pytest.fixture(scope="module")
def workspace(tmp_path_factory: pytest.TempPathFactory) -> Any:
    if os.name != "nt" or not _has_access():
        pytest.skip("Requires Windows Microsoft Access (msaccess.exe)")

    base = tmp_path_factory.mktemp("compact_repair_live")
    mp = pytest.MonkeyPatch()
    baseline_pids = _access_pids()
    runner: _McpRunner | None = None
    try:
        apptemp = base / "apptemp"
        apptemp.mkdir()
        mp.setattr(tempfile, "tempdir", str(apptemp))
        mp.setenv("USERPROFILE", str(base / "userhome"))
        mp.setenv("ACCESS_MCP_ALLOWED_DIRS", str(base))
        mp.setenv("ACCESS_MCP_CREDENTIALS_FILE", str(base / "credentials.json"))
        mp.setenv("ACCESS_MCP_ENABLE_VBA_WRITES", "1")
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
            assert _sha256(FIXTURE) == FIXTURE_SHA256


# ---------------------------------------------------------------------------
# Fresh-process helper entry point
# ---------------------------------------------------------------------------


def _add_root() -> None:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


def _helper_build_rich(path: Path, other: Path) -> None:
    _add_root()
    from ms_access_mcp.backends.access import AccessAdapter

    adapter = AccessAdapter(str(path))
    adapter.connect()
    try:
        def setup() -> None:
            db = adapter._dispatcher.current_db  # noqa: SLF001
            db.CreateQueryDef(
                "CompactSelect",
                "SELECT [CustomerID], [CompanyName] FROM [Customers] ORDER BY [CustomerID]",
            )
            db.CreateQueryDef(
                "CompactParam",
                "PARAMETERS p Long; SELECT * FROM [Orders] WHERE [CustomerID] = p",
            )
            db.TableDefs.Append(
                db.CreateTableDef("lnkCompactOrders", 0, "Orders", f";DATABASE={other}")
            )

            def set_property(name: str, value: Any, kind: int) -> None:
                try:
                    db.Properties(name).Value = value
                except Exception:
                    db.Properties.Append(db.CreateProperty(name, kind, value))

            set_property("AppTitle", "Compact Probe", 10)
            set_property("CompactProbe", "survives", 10)
            set_property("StartupShowDBWindow", False, 1)
            set_property("StartupShowStatusBar", False, 1)
            set_property("StartupAllowShortcutMenus", False, 1)

        adapter._dispatcher.call(setup)  # noqa: SLF001
        assert adapter.create_form("frmCompactProbe", record_source="Orders")
        code = (
            "Option Compare Database\r\nOption Explicit\r\n"
            "Public Function CompactProbe() As Long\r\n"
            "    CompactProbe = 42\r\nEnd Function\r\n"
        )
        assert adapter.set_vba_code("modCompactProbe", code)
        assert adapter.create_macro("mcrCompactProbe")
    finally:
        adapter.disconnect()
    print("BUILT")


def _helper_snapshot(path: Path) -> None:
    _add_root()
    from ms_access_mcp.backends.access import AccessAdapter, com_read_only_open

    adapter = AccessAdapter(str(path))
    with com_read_only_open(True):
        adapter.connect(str(path))
    try:
        def read_dao() -> dict[str, Any]:
            db = adapter._dispatcher.current_db  # noqa: SLF001
            tables: dict[str, int] = {}
            links: dict[str, list[Any]] = {}
            for index in range(db.TableDefs.Count):
                tdef = db.TableDefs(index)
                name = str(tdef.Name)
                if name.startswith("MSys"):
                    continue
                if int(tdef.Attributes) & (0x20000000 | 0x40000000):
                    links[name] = [
                        int(tdef.Attributes) & 0xFFFFFFFF,
                        str(tdef.Connect),
                        str(tdef.SourceTableName),
                    ]
                    continue
                escaped = name.replace("]", "]]")
                rs = db.OpenRecordset(f"SELECT COUNT(*) FROM [{escaped}]", 4)
                try:
                    tables[name] = int(rs.Fields(0).Value)
                finally:
                    rs.Close()
            queries = {
                str(qdef.Name): str(qdef.SQL)
                for index in range(db.QueryDefs.Count)
                for qdef in [db.QueryDefs(index)]
            }
            relations: dict[str, list[Any]] = {}
            for index in range(db.Relations.Count):
                rel = db.Relations(index)
                fields = [
                    str(rel.Fields(field_index).Name)
                    for field_index in range(rel.Fields.Count)
                ]
                relations[str(rel.Name)] = [
                    str(rel.Table),
                    str(rel.ForeignTable),
                    int(rel.Attributes) & 0xFFFFFFFF,
                    fields,
                ]
            properties: dict[str, Any] = {}
            for index in range(db.Properties.Count):
                prop = db.Properties(index)
                name = str(prop.Name)
                if name == "Name":
                    continue
                try:
                    value = prop.Value
                except Exception:
                    continue
                if isinstance(value, (str, bool, int, float)):
                    properties[name] = value
            return {
                "tables": tables,
                "links": links,
                "queries": queries,
                "relations": relations,
                "properties": properties,
            }

        data = adapter._dispatcher.call(read_dao)  # noqa: SLF001
        data["forms"] = sorted(item.name for item in adapter.get_forms())
        data["macros"] = sorted(item.name for item in adapter.get_macros())
        modules = sorted(item.name for item in adapter.get_modules())
        data["modules"] = modules
        data["vba"] = {name: adapter.get_vba_code(name) for name in modules}
    finally:
        adapter.disconnect()
    print(json.dumps(data, sort_keys=True, default=str))


def _helper_build_encrypted(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    try:
        engine.CreateDatabase(
            str(path),
            f";LANGID=0x0409;CP=1252;COUNTRY=0;pwd={PASSWORD}",
            128,
        ).Close()
        db = engine.OpenDatabase(str(path), False, False, f";PWD={PASSWORD}")
        try:
            db.Execute("CREATE TABLE [compact_secret] ([id] LONG, [note] TEXT(50))")
            db.Execute("INSERT INTO [compact_secret] ([id], [note]) VALUES (1, 'secret row')")
        finally:
            db.Close()
    finally:
        del engine
        gc.collect()
        pythoncom.CoUninitialize()
    print("BUILT_ENCRYPTED")


def _helper_check_encrypted(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    try:
        unprotected_refused = False
        try:
            probe = engine.OpenDatabase(str(path), False, True)
        except Exception:
            unprotected_refused = True
        else:
            probe.Close()
        db = engine.OpenDatabase(str(path), False, True, f";PWD={PASSWORD}")
        try:
            rs = db.OpenRecordset("SELECT [id], [note] FROM [compact_secret]", 4)
            rows = []
            try:
                while not rs.EOF:
                    rows.append({"id": int(rs.Fields(0).Value), "note": str(rs.Fields(1).Value)})
                    rs.MoveNext()
            finally:
                rs.Close()
        finally:
            db.Close()
        print(
            json.dumps(
                {"unprotected_open_refused": unprotected_refused, "rows": rows},
                sort_keys=True,
            )
        )
    finally:
        del engine
        gc.collect()
        pythoncom.CoUninitialize()


def _helper_hold_open(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    db = engine.OpenDatabase(str(path), False, False)
    print("READY", flush=True)
    try:
        sys.stdin.readline()
    finally:
        try:
            db.Close()
        finally:
            del db
            del engine
            gc.collect()
            pythoncom.CoUninitialize()


def _helper_add_table_and_close(path: Path, table: str) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    try:
        db = engine.OpenDatabase(str(path), False, False)
        try:
            db.Execute(f"CREATE TABLE [{table}] ([value] LONG)")
            db.Execute(f"INSERT INTO [{table}] ([value]) VALUES (1)")
        finally:
            db.Close()
    finally:
        del engine
        gc.collect()
        pythoncom.CoUninitialize()
    print("ADDED")


def _helper_list_tables(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    try:
        try:
            db = engine.OpenDatabase(str(path), False, True)
        except Exception:
            db = engine.OpenDatabase(str(path), False, True, f";PWD={PASSWORD}")
        try:
            tables = [
                str(db.TableDefs(index).Name)
                for index in range(db.TableDefs.Count)
                if not str(db.TableDefs(index).Name).startswith("MSys")
            ]
        finally:
            db.Close()
        print(json.dumps(tables, sort_keys=True))
    finally:
        del engine
        gc.collect()
        pythoncom.CoUninitialize()


def _helper_hold_and_write(path: Path, table: str) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    db = engine.OpenDatabase(str(path), False, False)
    print("READY", flush=True)
    try:
        line = sys.stdin.readline().strip()
        if line == "write":
            db.Execute(f"CREATE TABLE [{table}] ([value] LONG)")
            db.Execute(f"INSERT INTO [{table}] ([value]) VALUES (1)")
        print("DONE", flush=True)
    finally:
        try:
            db.Close()
        finally:
            del db
            del engine
            gc.collect()
            pythoncom.CoUninitialize()


def _helper_build_versioned(path: Path, version: str, encrypted: str) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    try:
        locale = ";LANGID=0x0409;CP=1252;COUNTRY=0"
        if encrypted == "1":
            locale += f";pwd={PASSWORD}"
        engine.CreateDatabase(str(path), locale, int(version)).Close()
        connect = f";PWD={PASSWORD}" if encrypted == "1" else ""
        db = engine.OpenDatabase(str(path), False, False, connect)
        try:
            db.Execute("CREATE TABLE [version_check] ([id] LONG)")
            db.Execute("INSERT INTO [version_check] ([id]) VALUES (1)")
        finally:
            db.Close()
    finally:
        del engine
        gc.collect()
        pythoncom.CoUninitialize()
    print("BUILT_VERSIONED")


def _helper_build_startup(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    module_source = (
        "Option Compare Database\r\nOption Explicit\r\n\r\n"
        "Public Function StartupMarker() As Boolean\r\n"
        "    Dim markerPath As String\r\n"
        '    markerPath = Application.CurrentProject.Path & "\\startup_marker.marker"\r\n'
        "    Open markerPath For Output As #1\r\n"
        '    Print #1, "startup code ran"\r\n'
        "    Close #1\r\n"
        "    StartupMarker = True\r\n"
        "End Function\r\n"
    )
    macro_source = (
        'Version =196611\r\nColumnsShown =0\r\nBegin\r\n'
        '    Action ="RunCode"\r\n    Argument ="StartupMarker()"\r\nEnd\r\n'
    )
    module_path = path.parent / "startup_marker_module.bas"
    macro_path = path.parent / "startup_macro.txt"
    module_path.write_text(module_source, encoding="utf-8", newline="")
    macro_path.write_text(macro_source, encoding="utf-8", newline="")
    pythoncom.CoInitialize()
    engine = win32com.client.Dispatch("DAO.DBEngine.120")
    app: Any = None
    try:
        engine.CreateDatabase(
            str(path), ";LANGID=0x0409;CP=1252;COUNTRY=0", 128
        ).Close()
        db = engine.OpenDatabase(str(path), False, False)
        try:
            db.Execute("CREATE TABLE [StartupNotes] ([NoteID] LONG, [Note] TEXT(50))")
            db.Execute("INSERT INTO [StartupNotes] ([NoteID], [Note]) VALUES (1, 'startup') ")
        finally:
            db.Close()
        app = win32com.client.DispatchEx("Access.Application")
        app.Visible = False
        app.AutomationSecurity = 3
        app.OpenCurrentDatabase(str(path))
        app.LoadFromText(5, "StartupMarkerModule", str(module_path))
        app.LoadFromText(4, "StartupControl", str(macro_path))
        app.DoCmd.Rename("AutoExec", 4, "StartupControl")
        app.CloseCurrentDatabase()
    finally:
        if app is not None:
            try:
                app.Quit(2)
            except Exception:
                pass
        del engine
        gc.collect()
        pythoncom.CoUninitialize()
    print("BUILT_STARTUP")


def _helper_fire_startup_control(path: Path) -> None:
    import gc

    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    app: Any = None
    try:
        app = win32com.client.DispatchEx("Access.Application")
        app.Visible = False
        app.AutomationSecurity = 1
        app.OpenCurrentDatabase(str(path))
        marker = path.parent / "startup_marker.marker"
        deadline = time.monotonic() + 30.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        if not marker.exists():
            raise RuntimeError("positive control AutoExec did not create the marker")
        app.CloseCurrentDatabase()
        app.Quit(2)
        app = None
    finally:
        if app is not None:
            try:
                app.Quit(2)
            except Exception:
                pass
        gc.collect()
        pythoncom.CoUninitialize()
    print("FIRED")


def _helper_main(argv: list[str]) -> int:
    action, *args = argv
    if action == "build_rich":
        _helper_build_rich(Path(args[0]), Path(args[1]))
    elif action == "snapshot":
        _helper_snapshot(Path(args[0]))
    elif action == "build_encrypted":
        _helper_build_encrypted(Path(args[0]))
    elif action == "check_encrypted":
        _helper_check_encrypted(Path(args[0]))
    elif action == "hold_open":
        _helper_hold_open(Path(args[0]))
    elif action == "hold_and_write":
        _helper_hold_and_write(Path(args[0]), args[1])
    elif action == "add_table_and_close":
        _helper_add_table_and_close(Path(args[0]), args[1])
    elif action == "list_tables":
        _helper_list_tables(Path(args[0]))
    elif action == "build_versioned":
        _helper_build_versioned(Path(args[0]), args[1], args[2])
    elif action == "build_startup":
        _helper_build_startup(Path(args[0]))
    elif action == "fire_startup_control":
        _helper_fire_startup_control(Path(args[0]))
    else:
        raise SystemExit(f"unknown helper action: {action}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_helper_main(sys.argv[1:]))
