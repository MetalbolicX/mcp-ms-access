"""S11: read-only Access COM opens must not run AutoExec / startup-form code.

Every automation/versioning/maintenance MCP tool opens the database through
``AccessAdapter.connect`` (``backends/access/__init__.py``), which used to call
``OpenCurrentDatabase`` without touching ``AutomationSecurity``.  In a trusted
location that lets AutoExec macros and startup-form VBA run during a *read* tool.

These tests pin, with an ordered-recording fake ``Access.Application``:

* a read-only open sets ``AutomationSecurity = 3`` (msoAutomationSecurityForceDisable)
  **before** ``OpenCurrentDatabase``;
* a writable open on a fresh instance performs exactly today's call sequence
  (``Visible = False`` then ``OpenCurrentDatabase``, no ``AutomationSecurity`` touch);
* a read-only open followed by a writable open on a *reused* instance restores the
  instance's own prior value before the writable open, so the force-disabled level
  never leaks;
* one real read tool (``get_forms``) and one real write tool (``run_macro``) prove
  through the public ``mcp_tools`` entry point that their own intent — not the
  session's ``readonly`` flag — reaches ``connect``;
* the READ_ONLY core tools, which open through ``DatabaseUseCases.open_database``
  with no declared intent of their own, supply the session's ``readonly`` policy as
  the intent — but only when nothing is declared, so a ``readonly=True`` session's
  write tools keep their explicit ``com_read_only=False``;
* the session ``readonly`` flag keeps its existing meaning (the new intent keyword
  is consumed by the session registry and never reaches ``DatabaseUseCases``).
"""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from ms_access_mcp.backends.access import AccessAdapter
from ms_access_mcp.backends.dispatcher import ComDispatcher

TARGET = "C:/dbs/test.accdb"

# Distinct marker for an ``AutomationSecurity`` read, so the recorded sequence shows
# both the read of the instance's prior value and the write of a new level.
READ = "<read>"


# -------------------------------------------------------------------------- #
# Fakes
# -------------------------------------------------------------------------- #


class _FakeAllForms:
    """Empty ``CurrentProject.AllForms`` collection (``Count`` is 0)."""

    def __init__(self) -> None:
        self.Count = 0


class _FakeCurrentProject:
    """Minimal ``CurrentProject`` used by the adapter's connect bookkeeping."""

    def __init__(self) -> None:
        self.AllForms = _FakeAllForms()
        self.Connection = object()


class _FakeDoCmd:
    """Minimal ``DoCmd`` that records ``RunMacro``."""

    def __init__(self, events: list[tuple[Any, ...]]) -> None:
        self._events = events

    def RunMacro(self, macro_name: str) -> None:  # noqa: N802 - COM shape
        self._events.append(("RunMacro", macro_name))


class FakeAccessApp:
    """Ordered-recording stand-in for the late-bound ``Access.Application`` dispatch.

    ``AutomationSecurity`` and ``Visible`` are properties so reads and writes land in
    ``events`` in call order; ``OpenCurrentDatabase`` records the open itself.
    """

    def __init__(self, automation_security: int = 2) -> None:
        self.events: list[tuple[Any, ...]] = []
        self._automation_security = automation_security
        self._visible = True
        self._current_project = _FakeCurrentProject()
        self._docmd = _FakeDoCmd(self.events)

    @property
    def Visible(self) -> bool:  # noqa: N802 - COM shape
        return self._visible

    @Visible.setter
    def Visible(self, value: bool) -> None:  # noqa: N802 - COM shape
        self.events.append(("Visible", value))
        self._visible = value

    @property
    def AutomationSecurity(self) -> int:  # noqa: N802 - COM shape
        self.events.append(("AutomationSecurity", READ))
        return self._automation_security

    @AutomationSecurity.setter
    def AutomationSecurity(self, value: int) -> None:  # noqa: N802 - COM shape
        self.events.append(("AutomationSecurity", value))
        self._automation_security = value

    @property
    def CurrentProject(self) -> _FakeCurrentProject:  # noqa: N802 - COM shape
        return self._current_project

    @property
    def DoCmd(self) -> _FakeDoCmd:  # noqa: N802 - COM shape
        return self._docmd

    def CurrentDb(self) -> object:  # noqa: N802 - COM shape
        return object()

    def OpenCurrentDatabase(  # noqa: N802 - COM shape
        self, target: str, exclusive: bool = False, password: str = ""
    ) -> None:
        self.events.append(("OpenCurrentDatabase", target))

    def CloseCurrentDatabase(self) -> None:  # noqa: N802 - COM shape
        self.events.append(("CloseCurrentDatabase",))

    def Quit(self, *args: Any) -> None:  # noqa: N802 - COM shape
        self.events.append(("Quit", *args))


class FakeDispatcher:
    """Synchronous stand-in for ``ComDispatcher`` (same shape as the existing fakes)."""

    def __init__(self) -> None:
        self._started = False
        self._access_app: Any = None
        self._current_db: Any = None
        self._ado_conn: Any = None
        self._db_path: str | None = None
        self._access_pid: int | None = None
        self.shutdown_calls = 0

    def start(self) -> None:
        self._started = True

    def set_db_path(self, db_path: str) -> None:
        self._db_path = db_path

    @property
    def access_app(self) -> Any:
        return self._access_app

    @property
    def current_db(self) -> Any:
        return self._current_db

    @property
    def ado_conn(self) -> Any:
        return self._ado_conn

    @property
    def db_path(self) -> str | None:
        return self._db_path

    def call(self, fn, *args, **kwargs):
        if not self._started:
            msg = "Dispatcher has not been started"
            raise RuntimeError(msg)
        return fn(*args, **kwargs)

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self._started = False

    def capture_access_pid(self) -> None:
        pass


@pytest.fixture
def fake_com(monkeypatch):
    """Install a fake ``win32com.client`` whose ``Dispatch`` returns one fake app.

    Returns the fake app, so tests can inspect the recorded call order.  Repeated
    ``connect()`` calls return the *same* app object, which is the reused-instance
    scenario the leak rule must survive.
    """
    app = FakeAccessApp()
    _install_fake_win32com(monkeypatch, lambda _prog_id: app)
    monkeypatch.setattr(ComDispatcher, "_dismiss_access_dialogs", staticmethod(lambda: None))
    return app


def _install_fake_win32com(monkeypatch, dispatch) -> None:
    client = types.ModuleType("win32com.client")
    client.__dict__["Dispatch"] = dispatch
    win32com = types.ModuleType("win32com")
    win32com.__dict__["client"] = client
    monkeypatch.setitem(sys.modules, "win32com", win32com)
    monkeypatch.setitem(sys.modules, "win32com.client", client)


def _make_adapter(app: FakeAccessApp, db_path: str = TARGET) -> AccessAdapter:
    """A real ``AccessAdapter`` whose dispatcher runs ``_do`` synchronously."""
    adapter = AccessAdapter(db_path)
    adapter._dispatcher = FakeDispatcher()
    adapter._dispatcher._access_app = None
    return adapter


def _index_of(events: list[tuple[Any, ...]], event: tuple[Any, ...]) -> int:
    assert event in events, f"{event!r} missing from {events!r}"
    return events.index(event)


# -------------------------------------------------------------------------- #
# Adapter-level ordering (S11)
# -------------------------------------------------------------------------- #


class TestReadOnlyOpenOrdering:
    """The force-disable must land before ``OpenCurrentDatabase``."""

    def test_read_only_open_force_disables_before_open(self, fake_com):
        from ms_access_mcp.backends.access import com_read_only_open

        adapter = _make_adapter(fake_com)

        with com_read_only_open(True):
            adapter.connect()

        assert fake_com.events == [
            ("Visible", False),
            ("AutomationSecurity", READ),
            ("AutomationSecurity", 3),
            ("OpenCurrentDatabase", TARGET),
        ]
        assert _index_of(fake_com.events, ("AutomationSecurity", 3)) < _index_of(
            fake_com.events, ("OpenCurrentDatabase", TARGET)
        )
        assert adapter.connected is True

    def test_explicit_writable_intent_does_not_force_disable(self, fake_com):
        from ms_access_mcp.backends.access import com_read_only_open

        adapter = _make_adapter(fake_com)

        with com_read_only_open(False):
            adapter.connect()

        assert ("AutomationSecurity", 3) not in fake_com.events


class TestWritableOpenUnchanged:
    """A fresh writable instance keeps exactly today's call sequence."""

    def test_writable_open_on_a_fresh_instance_performs_todays_sequence(self, fake_com):
        adapter = _make_adapter(fake_com)

        adapter.connect()

        # Nothing declared and nothing remembered: no AutomationSecurity access at all.
        assert fake_com.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", TARGET),
        ]

    def test_declared_writable_intent_on_a_fresh_instance_performs_todays_sequence(
        self, fake_com
    ):
        from ms_access_mcp.backends.access import com_read_only_open

        adapter = _make_adapter(fake_com)

        with com_read_only_open(False):
            adapter.connect()

        assert fake_com.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", TARGET),
        ]


class TestInstanceReuseLeak:
    """A read-only open never leaks the force-disabled level into a writable open."""

    def test_reused_instance_restores_prior_value_before_a_writable_open(self, fake_com):
        from ms_access_mcp.backends.access import com_read_only_open

        adapter = _make_adapter(fake_com)
        with com_read_only_open(True):
            adapter.connect()
        first_open_end = len(fake_com.events)

        with com_read_only_open(False):
            adapter.connect()

        second_segment = fake_com.events[first_open_end:]
        assert second_segment == [
            ("Visible", False),
            ("AutomationSecurity", 2),
            ("OpenCurrentDatabase", TARGET),
        ]
        assert fake_com.AutomationSecurity == 2

    def test_restore_uses_the_instances_own_prior_value(self, fake_com):
        from ms_access_mcp.backends.access import com_read_only_open

        # Low (1) is a legitimate environment default; the restore must not invent 2.
        fake_com.AutomationSecurity = 1
        fake_com.events.clear()
        adapter = _make_adapter(fake_com)

        with com_read_only_open(True):
            adapter.connect()
        first_open_end = len(fake_com.events)
        with com_read_only_open(False):
            adapter.connect()

        second_segment = fake_com.events[first_open_end:]
        assert ("AutomationSecurity", 1) in second_segment
        assert ("AutomationSecurity", 3) not in second_segment
        assert _index_of(second_segment, ("AutomationSecurity", 1)) < _index_of(
            second_segment, ("OpenCurrentDatabase", TARGET)
        )
        assert fake_com.AutomationSecurity == 1

    def test_intent_scope_does_not_leak_into_a_later_session(self, fake_com, monkeypatch):
        from ms_access_mcp.backends.access import com_read_only_open

        adapter = _make_adapter(fake_com)
        with com_read_only_open(True):
            adapter.connect()

        # A brand new instance (fresh Dispatch) with no declared intent stays untouched.
        second_app = FakeAccessApp()
        _install_fake_win32com(monkeypatch, lambda _prog_id: second_app)
        second_adapter = _make_adapter(second_app)
        second_adapter.connect()

        assert second_app.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", TARGET),
        ]


# -------------------------------------------------------------------------- #
# Public tool entry points (S11, end to end with fakes)
# -------------------------------------------------------------------------- #


def _install_session_backend(monkeypatch, tmp_path, app: FakeAccessApp) -> AccessAdapter:
    """Point the tool session path at a real adapter wired to the fake COM app."""
    from ms_access_mcp.backends import BackendSelector

    _install_fake_win32com(monkeypatch, lambda _prog_id: app)
    monkeypatch.setattr(ComDispatcher, "_dismiss_access_dialogs", staticmethod(lambda: None))
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    monkeypatch.setenv("ACCESS_MCP_ENABLE_VBA_WRITES", "1")
    adapter = AccessAdapter(str(tmp_path / "db.accdb"))
    adapter._dispatcher = FakeDispatcher()
    monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
    return adapter


class TestPublicToolIntent:
    """The tool's own read intent — not the session readonly flag — reaches connect."""

    def test_get_forms_read_tool_force_disables_before_open(self, monkeypatch, tmp_path):
        from ms_access_mcp.mcp_tools.automation import get_forms

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = get_forms(str(path))

        assert result.is_error is False
        assert _index_of(app.events, ("OpenCurrentDatabase", str(path))) > _index_of(
            app.events, ("AutomationSecurity", 3)
        )
        assert app.events[:3] == [
            ("Visible", False),
            ("AutomationSecurity", READ),
            ("AutomationSecurity", 3),
        ]

    def test_run_macro_write_tool_keeps_startup_code_enabled(self, monkeypatch, tmp_path):
        from ms_access_mcp.mcp_tools.automation import run_macro

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = run_macro(str(path), {"name": "AutoExec"}, confirm=True)

        assert result.is_error is False
        # Writable tool: the open is byte-identical to today's sequence.
        assert app.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", str(path)),
            ("RunMacro", "AutoExec"),
        ]


class TestCoreToolIntent:
    """Core tools open through ``DatabaseUseCases.open_database`` (no own intent)."""

    def test_core_read_open_force_disables_before_open(self, monkeypatch, tmp_path):
        from ms_access_mcp.application.database import DatabaseUseCases, Ok

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = DatabaseUseCases(readonly=True, allowed_dirs=[tmp_path]).open_database(str(path))

        assert isinstance(result, Ok)
        assert app.events[:3] == [
            ("Visible", False),
            ("AutomationSecurity", READ),
            ("AutomationSecurity", 3),
        ]
        assert _index_of(app.events, ("AutomationSecurity", 3)) < _index_of(
            app.events, ("OpenCurrentDatabase", str(path))
        )

    def test_core_write_open_performs_todays_sequence(self, monkeypatch, tmp_path):
        from ms_access_mcp.application.database import DatabaseUseCases, Ok

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        # The session backup machinery writes outside tmp_path; keep this test pure.
        monkeypatch.setattr(
            "ms_access_mcp.application.database._session_backup.detect_orphaned_backup",
            lambda _path: None,
        )
        monkeypatch.setattr(
            "ms_access_mcp.application.database._session_backup.create_session_backup",
            lambda _path: Ok(data={"backup_path": "unused"}),
        )
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = DatabaseUseCases(readonly=False, allowed_dirs=[tmp_path]).open_database(str(path))

        assert isinstance(result, Ok)
        assert app.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", str(path)),
        ]

    def test_declared_writable_intent_wins_over_the_readonly_policy(
        self, monkeypatch, tmp_path
    ):
        """A write tool's explicit ``False`` must not be overridden by ``readonly=True``."""
        from ms_access_mcp.application.database import DatabaseUseCases, Ok
        from ms_access_mcp.backends.access import com_read_only_open

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        with com_read_only_open(False):
            result = DatabaseUseCases(readonly=True, allowed_dirs=[tmp_path]).open_database(
                str(path)
            )

        assert isinstance(result, Ok)
        assert ("AutomationSecurity", 3) not in app.events
        assert app.events == [
            ("Visible", False),
            ("OpenCurrentDatabase", str(path)),
        ]

    def test_connect_access_core_read_tool_force_disables_before_open(
        self, monkeypatch, tmp_path
    ):
        from ms_access_mcp.mcp_tools.core import connect_access

        app = FakeAccessApp()
        _install_session_backend(monkeypatch, tmp_path, app)
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = connect_access(str(path))

        assert result.is_error is False
        assert app.events[:3] == [
            ("Visible", False),
            ("AutomationSecurity", READ),
            ("AutomationSecurity", 3),
        ]
        assert _index_of(app.events, ("AutomationSecurity", 3)) < _index_of(
            app.events, ("OpenCurrentDatabase", str(path))
        )

    def test_get_tables_core_read_tool_force_disables_before_open(self, monkeypatch, tmp_path):
        from ms_access_mcp.mcp_tools.core import get_tables

        app = FakeAccessApp()
        adapter = _install_session_backend(monkeypatch, tmp_path, app)
        # Table listing is a DAO/ODBC capability; stub it so the tool completes and the
        # assertion stays about the open, not about the Access adapter's read surface.
        adapter.get_tables = lambda: []  # type: ignore[method-assign]
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        result = get_tables(str(path))

        assert result.is_error is False
        assert app.events[:3] == [
            ("Visible", False),
            ("AutomationSecurity", READ),
            ("AutomationSecurity", 3),
        ]
        assert _index_of(app.events, ("AutomationSecurity", 3)) < _index_of(
            app.events, ("OpenCurrentDatabase", str(path))
        )


class TestSessionReadonlyFlagPreserved:
    """The new intent keyword is consumed by the registry, not forwarded onwards."""

    def test_session_readonly_flag_keeps_its_meaning(self, monkeypatch, tmp_path):
        from ms_access_mcp.backends import BackendSelector
        from ms_access_mcp.mcp_tools._session_registry import registry

        class FakeAdapter:
            connected = False

            def connect(self, path, **_kwargs):
                self.connected = True

            def disconnect(self):
                self.connected = False

        adapter = FakeAdapter()
        monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
        monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
        path = tmp_path / "db.accdb"
        path.write_bytes(b"fake database")

        with registry.open_session(
            str(path),
            backend="com",
            readonly=True,
            com_read_only=False,
            allowed_dirs=[tmp_path],
        ) as session:
            assert session.readonly is True
        assert adapter.connected is False
