"""Dedicated STA thread dispatcher for all COM operations.

WinCOM objects have apartment affinity — they must be created and used on the same thread.
This dispatcher serializes all COM calls through a single STA thread so that
any async worker can drive the adapter without thread-affinity errors.
"""

from __future__ import annotations

import concurrent.futures
import gc
import logging
import queue
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# DAO DBEngine.Execute option flags
DAO_DB_FAIL_ON_ERROR = 128

# Default locale / version for blank `.accdb` creation
DEFAULT_DB_LOCALE = ";LANGID=0x0409;CP=1252;COUNTRY=0"
DEFAULT_DB_VERSION = 128  # dbVersion120 — .accdb / ACE format

# Jet 4 .mdb format constants
JET4_DB_VERSION = 64  # dbVersion40
JET4_DB_LOCALE = ";LANGID=0x0409;CP=1252;COUNTRY=0"  # same locale as default


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """Return ``exc`` plus every exception reachable through its cause/context chain."""
    chain: list[BaseException] = []
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return chain


class ComDispatcher:
    """Owns a dedicated STA thread for all COM operations.

    WinCOM objects have apartment affinity — they must be created and used on the same thread.
    This dispatcher serializes all COM calls through a single STA thread so that
    any async worker can drive the adapter without thread-affinity errors.
    """

    DISPATCH_TIMEOUT = 120.0  # seconds

    def __init__(self) -> None:
        """Initialize the dispatcher without starting its STA thread."""
        self._call_queue: queue.Queue[tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], concurrent.futures.Future[Any]]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._started = False
        self._stopping = False

        # COM objects — owned by the STA thread only
        self._access_app: Any | None = None
        self._current_db: Any | None = None
        self._ado_conn: Any | None = None
        self._db_path: str | None = None
        self._db_password: str = ""
        self._is_healthy: bool = True
        self._access_pid: int | None = None  # captured at connect for post-shutdown liveness kill

    @property
    def access_app(self) -> Any:
        """Return the Access application owned by the STA thread."""
        return self._access_app

    @property
    def current_db(self) -> Any:
        """Return the current DAO database handle."""
        return self._current_db

    @property
    def ado_conn(self) -> Any:
        """Return the current ADO connection handle."""
        return self._ado_conn

    @property
    def db_path(self) -> str | None:
        """Return the currently configured database path."""
        return self._db_path

    def start(self) -> None:
        """Start the STA dispatcher thread (idempotent, reentrant after shutdown)."""
        if self._started or (self._thread is not None and self._thread.is_alive()):
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run, name="ComDispatcher-STA", daemon=True)
        self._thread.start()
        self._started = True

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Execute fn(*args, **kwargs) on the STA thread. Returns the result.

        Raises TimeoutError if the call takes longer than DISPATCH_TIMEOUT seconds.
        Raises whatever exception fn raises.
        """
        if not self._started or self._thread is None:
            msg = "ComDispatcher has not been started"
            raise RuntimeError(msg)

        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._call_queue.put((fn, args, kwargs, future))
        return future.result(timeout=self.DISPATCH_TIMEOUT)

    def is_connected(self) -> bool:
        """Check if the dispatcher has an active DAO Database handle."""
        return self._current_db is not None

    def is_healthy(self) -> bool:
        """Return True if the dispatcher is in a healthy state."""
        return self._is_healthy

    def mark_unhealthy(self) -> None:
        """Mark the connection as unhealthy. Idempotent."""
        self._is_healthy = False

    def reset_health(self) -> None:
        """Reset the unhealthy flag. Called after a successful reconnect."""
        self._is_healthy = True

    def capture_access_pid(self) -> None:
        """Record the Access process PID for the post-shutdown liveness kill net.

        Called from the STA thread inside connect()'s _do() closure, immediately
        after DispatchEx("Access.Application") succeeds.  Best-effort — the kill
        net degrades to a no-op if this fails.
        """
        if self._access_app is None:
            self._access_pid = None
            return
        try:
            import win32process
            hwnd = self._access_app.hWndAccessApp()
            _, self._access_pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            self._access_pid = None

    def open_dao_database(
        self,
        db_path: str,
        password: str = "",
        read_only: bool = False,
    ) -> Any:
        """Open a DAO Database directly, without Access.Application.

        Runs on the STA thread, replaces any existing handle in
        self._current_db (closing it first), and returns the new handle.
        """

        def _do() -> Any:
            import win32com.client  # type: ignore[import-not-found]

            engine = win32com.client.Dispatch("DAO.DBEngine.120")
            connect_str = f";PWD={password}" if password else ""
            if self._current_db is not None:
                try:
                    self._current_db.Close()
                except Exception:
                    pass
                self._current_db = None
            self._current_db = engine.OpenDatabase(db_path, False, read_only, connect_str)
            self._db_path = db_path
            self._db_password = password
            self._is_healthy = True
            return self._current_db

        return self.call(_do)

    def reopen_dao_database_read_only(self) -> Any:
        """Reopen the dispatcher's current database with engine-level ``ReadOnly=True``.

        Reuses the path and password recorded by the last successful
        ``open_dao_database`` call, so encrypted databases keep their credentials.
        Refuses when there is no live connection: ``close_dao_database`` retains the
        recorded path, so gating on ``_db_path`` alone would silently resurrect a
        fresh handle after close.
        Only the documentation-inspection path calls this; every other tool keeps
        its existing (read-write) open semantics.
        """
        if self._db_path is None or not self.is_connected():
            msg = "ComDispatcher has no live database connection to reopen read-only"
            raise RuntimeError(msg)
        return self.open_dao_database(self._db_path, password=self._db_password, read_only=True)

    def close_dao_database(self) -> None:
        """Close the DAO Database currently held by the dispatcher.

        No-op if no handle is open.
        """
        if not self._started or self._thread is None:
            self._current_db = None
            return

        def _do() -> None:
            if self._current_db is None:
                return
            try:
                self._current_db.Close()
            except Exception:
                pass
            self._current_db = None

        self.call(_do)

    def create_dao_database(self, db_path: str, *, format: str = "accdb") -> Any:
        """Create a blank Access database at db_path on the STA thread.

        Primary: DAO.DBEngine.120.CreateDatabase.
        Fallback: Access.Application.NewCurrentDatabase for hosts without DAO.

        Args:
            db_path: Target file path.
            format: "accdb" (default, dbVersion120) or "mdb" (Jet 4, dbVersion40).

        """
        if sys.platform != "win32":
            msg = (
                "PlatformUnsupported: create_dao_database requires Windows (DAO/COM)"
            )
            raise RuntimeError(msg)

        if format == "mdb":
            db_version = JET4_DB_VERSION
            db_locale = JET4_DB_LOCALE
        else:
            db_version = DEFAULT_DB_VERSION
            db_locale = DEFAULT_DB_LOCALE

        def _do() -> Any:
            import win32com.client  # type: ignore[import-not-found]

            application: Any = None
            dao_error: BaseException | None = None
            try:
                engine = win32com.client.Dispatch("DAO.DBEngine.120")
                new_db = engine.CreateDatabase(db_path, db_locale, db_version)
                try:
                    new_db.Close()
                except Exception:
                    pass
                return new_db
            except Exception as e:
                dao_error = e

            # Fallback: Access.Application.NewCurrentDatabase. DispatchEx starts a
            # private instance (S4): never attach to, or Quit, a user's open Access.
            try:
                application = win32com.client.DispatchEx("Access.Application")
                application.NewCurrentDatabase(db_path)
            except Exception as access_error:
                msg = (
                    f"create_dao_database failed for {db_path}: "
                    f"DAO={dao_error}; Access={access_error}"
                )
                raise RuntimeError(msg) from access_error
            finally:
                if application is not None:
                    try:
                        application.CloseCurrentDatabase()
                    except Exception:
                        pass
                    try:
                        application.Quit(2)  # acQuitSaveNone: avoid the invisible acQuitPrompt modal.
                    except Exception:
                        pass

        return self.call(_do)

    def set_db_path(self, db_path: str) -> None:
        """Set the database path (called by adapter.connect before opening)."""
        self._db_path = db_path

    def shutdown(self) -> None:
        """Signal the dispatcher thread to stop and clean up COM objects.

        FIX (plan 002): do NOT null _access_app/_current_db/_ado_conn/_db_path
        from the caller thread when join times out. The STA thread's _run
        finally block (_release_com_safe) owns handle release. Caller-thread
        nulling after a timed-out join races with the STA thread's finally
        block and can cause access violations.

        FIX (plan 030): after the STA thread joins, poll _access_pid liveness
        and kill by PID if still alive — runs on the caller thread (pure
        process ops, no COM), so apartment rules do not apply. PID-scoped ONLY;
        /IM is never used.
        """
        self._stopping = True
        self._flush_pending_futures()
        # Put a sentinel to wake the thread
        self._call_queue.put((lambda: None, (), {}, concurrent.futures.Future()))
        if self._thread is not None:
            self._thread.join(timeout=15.0)
            if self._thread.is_alive():
                logger.warning("ComDispatcher shutdown timed out; dispatcher thread is still alive")

        # Plan 030: post-shutdown PID liveness kill — caller thread, no COM
        pid = self._access_pid
        if pid is not None and sys.platform == "win32":
            process_gone = False
            for _ in range(20):  # 20 × 250ms = 5s window
                try:
                    result = subprocess.run(
                        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    # tasklist exits 0 when process is found, 1 when no match;
                    # but scan stdout to be robust across locales
                    if str(pid).encode() not in result.stdout.encode():
                        # process is gone — Quit succeeded
                        process_gone = True
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            if not process_gone:
                # Still alive after 5s poll — kill by PID only
                logger.warning("Access process PID %s is still alive after shutdown; killing by PID", pid)
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                except Exception:
                    pass
        self._access_pid = None

        # NOTE: do NOT null _access_app/_current_db/_ado_conn/_db_path here.
        # The STA thread's _run finally block (_release_com_safe) owns release.
        # Nulling from the caller thread after a timed-out join races with
        # the STA thread's finally block.
        self._is_healthy = True
        self._started = False

    def _flush_pending_futures(self) -> None:
        """Cancel all pending futures in the queue to prevent hanging calls."""
        cancelled = 0
        while True:
            try:
                fn, args, kwargs, future = self._call_queue.get_nowait()
                if fn is not None:
                    try:
                        future.cancel()
                        cancelled += 1
                    except Exception:
                        pass
            except queue.Empty:
                break
        if cancelled > 0:
            logger.debug(f"Flushed {cancelled} pending futures during shutdown")

    # ------------------------------------------------------------------ #
    # Internal: runs on the STA thread
    # ------------------------------------------------------------------ #

    def _run(self) -> None:
        """STA thread main loop. Initializes COM and processes call queue."""
        import pythoncom

        pythoncom.CoInitialize()

        try:
            while not self._stopping:
                try:
                    fn, args, kwargs, future = self._call_queue.get(timeout=1.0)
                except queue.Empty:
                    continue

                if self._stopping:
                    break

                try:
                    result = fn(*args, **kwargs)
                    try:
                        future.set_result(result)
                    except concurrent.futures.InvalidStateError:
                        pass
                except Exception as e:
                    # This traceback still holds the frames of the callback that
                    # failed, and those frames hold the apartment's COM handles.
                    # Detach it here, while this thread still owns them, so the
                    # caller never inherits an apartment-local reference.
                    self._detach_sta_traceback(e)
                    try:
                        future.set_exception(e)
                    except concurrent.futures.InvalidStateError:
                        pass
        finally:
            # Clean up COM on the same thread — this is where handle
            # ownership truly lies; _release_com_safe nulls the references.
            self._release_com_safe()
            pythoncom.CoUninitialize()

    @staticmethod
    def _detach_sta_traceback(exc: BaseException) -> None:
        """Detach an STA-thread traceback before the exception reaches the caller.

        An exception traceback keeps every frame it crossed alive, and the frames of
        a dispatched callback hold the apartment's COM handles in their locals (and
        in values still on their value stack). Handing such a traceback to a caller
        transfers ownership of those handles to a thread that does not own them: the
        caller's reference counting or garbage collection then performs the
        ``Release`` outside the owning apartment, after ``CoUninitialize`` may
        already have torn that apartment down — the reported
        "Win32 exception occurred releasing IUnknown" release fault.

        Formatting and detaching the traceback here releases those handles while
        this thread still owns them. The caller keeps the exception type, message,
        args, and its whole cause/context chain; the original STA-side traceback
        text rides along as a PEP 678 note so the diagnostic is not lost.

        This runs inside the STA loop's exception handler, so it must never raise:
        a pathological exception (for example a subclass whose ``add_note`` raises)
        would otherwise kill the loop and strand every queued future until its
        timeout. The note is diagnostic, not load-bearing, so a failure falls back
        to clearing the tracebacks — which is what performs the ownership release —
        and if even that fails the exception is left intact for the caller.
        """
        if exc.__traceback__ is None:
            return
        try:
            sta_traceback = "".join(traceback.format_exception(exc))
            for chained in _exception_chain(exc):
                chained.__traceback__ = None
            exc.add_note(
                "STA thread traceback of the dispatched call, detached so the apartment "
                f"releases its COM handles in the owning apartment:\n{sta_traceback}"
            )
        except Exception:
            # Retry only the ownership-critical part: clear the tracebacks across
            # the chain without adding a note. If that also fails, the caller still
            # receives the original exception rather than losing the STA loop.
            try:
                for chained in _exception_chain(exc):
                    chained.__traceback__ = None
            except Exception:
                pass

    def _release_com_safe(self) -> None:
        """Release all COM objects in order: ADO -> DAO -> Access Application.

        FIX (plan 030): Quit() runs DIRECTLY on the STA thread — no
        ThreadPoolExecutor cross-apartment call that corrupts client RPC state.
        gc.collect() flushes proxy Release() calls before CoUninitialize().
        The post-shutdown liveness kill lives in shutdown(), not here.
        """
        errors: list[str] = []

        # 1. Close ADO connection explicitly
        if self._ado_conn is not None:
            try:
                self._ado_conn.Close()
            except Exception as e:
                errors.append(f"ADO Close: {e}")
            self._ado_conn = None

        # 2. Close DAO database explicitly
        if self._current_db is not None:
            try:
                self._current_db.Close()
            except Exception as e:
                errors.append(f"DAO Close: {e}")
            self._current_db = None

        # 3. Close and quit Access Application via COM — DIRECTLY on STA thread
        if self._access_app is not None:
            try:
                self._access_app.CloseCurrentDatabase()
            except Exception as e:
                errors.append(f"CloseCurrentDatabase: {e}")

            app = self._access_app
            try:
                # Every write path persists what it reports: forms/reports use
                # DoCmd.Close(..., acSaveYes), and VBE writes use DoCmd.Save(5).
                # Save-none is therefore honest and avoids the invisible
                # acQuitPrompt modal that hangs shutdown and triggers the PID kill.
                app.Quit(2)  # acQuitSaveNone; direct STA-thread COM call.
            except Exception as e:
                errors.append(f"Access.Quit(): {e}")

            self._access_app = None

        # 4. Force gc before CoUninitialize so all proxy Release() calls
        #    settle inside this apartment (plan 030 — secondary hazard fix)
        gc.collect()

        if errors:
            logger.warning(f"Cleanup completed with {len(errors)} warning(s): {'; '.join(errors)}")

    @staticmethod
    def _dismiss_access_dialogs() -> None:
        """Dismiss modal dialogs shown by Microsoft Access.

        Uses Win32 API to find and close dialog windows (#32770 class).
        """
        try:
            import win32con
            import win32gui
            import win32process

            access_pids: set[int] = set()

            def collect_access_pids(hwnd: int, _: object) -> None:
                cls = win32gui.GetClassName(hwnd)
                title = win32gui.GetWindowText(hwnd)
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if cls == "OMain" and title and "Access" in title:
                    access_pids.add(pid)

            win32gui.EnumWindows(collect_access_pids, None)

            def dismiss_dialogs(hwnd: int, _: object) -> None:
                import ctypes
                from ctypes import windll

                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                cls = win32gui.GetClassName(hwnd)
                if cls != "#32770":
                    return
                try:
                    windll.user32.SendMessageTimeoutW(
                        hwnd,
                        win32con.WM_COMMAND,
                        1,
                        0,
                        win32con.SMTO_ABORTIFHUNG | win32con.SMTO_NOTIMEOUTIFNOTHUNG,
                        500,
                        ctypes.byref(ctypes.c_ulong()),
                    )
                except Exception:
                    pass
                try:
                    windll.user32.SendMessageTimeoutW(
                        hwnd,
                        win32con.WM_COMMAND,
                        2,
                        0,
                        win32con.SMTO_ABORTIFHUNG | win32con.SMTO_NOTIMEOUTIFNOTHUNG,
                        500,
                        ctypes.byref(ctypes.c_ulong()),
                    )
                except Exception:
                    pass
                try:
                    windll.user32.SendMessageTimeoutW(
                        hwnd,
                        win32con.WM_CLOSE,
                        0,
                        0,
                        win32con.SMTO_ABORTIFHUNG | win32con.SMTO_NOTIMEOUTIFNOTHUNG,
                        500,
                        ctypes.byref(ctypes.c_ulong()),
                    )
                except Exception:
                    pass
                try:
                    win32gui.PostMessage(hwnd, win32con.WM_SYSCOMMAND, win32con.SC_CLOSE, 0)
                except Exception:
                    pass

            for _ in range(4):
                win32gui.EnumWindows(dismiss_dialogs, None)
                time.sleep(0.25)

        except ImportError:
            pass
        except Exception:
            pass
