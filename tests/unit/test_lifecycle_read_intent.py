"""S13/S14: lazy connect, reconnect and ``open_session`` carry the read intent.

S13 — the shared lifecycle (``application/_adapter_lifecycle.py``) must open an adapter
with the same read intent as the first ``DatabaseUseCases.open_database`` call:

* adapters that declare ``SUPPORTS_READONLY_CONNECT`` (ODBC) receive
  ``readonly=<policy.readonly>``;
* every other adapter receives exactly today's ``connect(db_path)`` call;
* the Access COM intent in force at ``connect`` equals the use case's ``readonly``
  policy, on the first lazy connect *and* on the reconnect after the adapter reports
  itself disconnected.

S14 — ``SessionRegistry.open_session`` derives that COM intent from the constructed
session's own ``readonly`` when the caller declares no ``com_read_only``.

These tests drive real use-case classes (``AutomationUseCases``, ``VersioningUseCases``,
``DatabaseUseCases`` via ``open_session``) through their public operations, with fake
adapters that record their ``connect`` arguments and the COM intent seen at connect time.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ms_access_mcp.application.automation import AutomationUseCases
from ms_access_mcp.application.versioning import VersioningUseCases
from ms_access_mcp.backends.access import _com_open_read_only
from ms_access_mcp.errors import Err, ok

TARGET = "C:/dbs/test.accdb"


class RecordingAdapter:
    """Fake adapter recording connect arguments and the COM intent at connect time.

    ``readonly_capable`` mirrors ``OdbcAdapter.SUPPORTS_READONLY_CONNECT``: only then may
    the lifecycle pass the extra keyword. ``connect`` records the intent *before* it
    reports success, so the value is observed at the same moment the Access adapter would.
    """

    def __init__(self, *, readonly_capable: bool) -> None:
        if readonly_capable:
            self.SUPPORTS_READONLY_CONNECT = True
        self._connected = False
        self.connects: list[tuple[str | None, dict[str, Any]]] = []
        self.intents: list[bool | None] = []

    def connect(self, db_path: str | None = None, /, **kwargs: Any) -> None:
        self.connects.append((db_path, dict(kwargs)))
        self.intents.append(_com_open_read_only.get())
        self._connected = True

    @property
    def connected(self) -> bool:
        return self._connected

    def disconnect(self) -> None:
        self._connected = False

    # AutomationAdapterProtocol surface used by AutomationUseCases.get_macros().
    def get_macros(self) -> list[Any]:
        return []

    # VersioningAdapterProtocol surface used by VersioningUseCases.compare().
    def compare_versioning(self, export_dir: str) -> Any:
        return SimpleNamespace(new=[], missing=[], changed=[], unchanged=[])


def _automation(readonly: bool, adapter: RecordingAdapter) -> AutomationUseCases:
    return AutomationUseCases(adapter=adapter, readonly=readonly, db_path=TARGET)


def _read_macros(use_cases: AutomationUseCases) -> None:
    result = use_cases.get_macros()
    assert not isinstance(result, Err), result


# -------------------------------------------------------------------------- #
# S13 — first lazy connect
# -------------------------------------------------------------------------- #


@pytest.mark.parametrize("readonly", [True, False])
def test_first_lazy_connect_passes_policy_readonly_to_a_capable_adapter(readonly):
    adapter = RecordingAdapter(readonly_capable=True)

    _read_macros(_automation(readonly, adapter))

    assert adapter.connects == [(TARGET, {"readonly": readonly})]
    assert adapter.intents == [readonly]


@pytest.mark.parametrize("readonly", [True, False])
def test_first_lazy_connect_passes_no_readonly_kwarg_to_other_adapters(readonly):
    adapter = RecordingAdapter(readonly_capable=False)

    _read_macros(_automation(readonly, adapter))

    # Byte-identical to today's call: ``connect(db_path)`` with no keywords.
    assert adapter.connects == [(TARGET, {})]
    # The COM intent still follows the policy, for backends that ignore it entirely.
    assert adapter.intents == [readonly]


# -------------------------------------------------------------------------- #
# S13 — reconnect after the adapter reports itself disconnected
# -------------------------------------------------------------------------- #


@pytest.mark.parametrize("readonly", [True, False])
def test_reconnect_repeats_the_readonly_policy_for_a_capable_adapter(readonly):
    adapter = RecordingAdapter(readonly_capable=True)
    use_cases = _automation(readonly, adapter)
    _read_macros(use_cases)

    adapter.disconnect()
    _read_macros(use_cases)

    assert adapter.connects == [(TARGET, {"readonly": readonly})] * 2
    assert adapter.intents == [readonly, readonly]


@pytest.mark.parametrize("readonly", [True, False])
def test_reconnect_passes_no_readonly_kwarg_to_other_adapters(readonly):
    adapter = RecordingAdapter(readonly_capable=False)
    use_cases = _automation(readonly, adapter)
    _read_macros(use_cases)

    adapter.disconnect()
    _read_macros(use_cases)

    assert adapter.connects == [(TARGET, {})] * 2
    assert adapter.intents == [readonly, readonly]


def test_versioning_reconnect_keeps_the_readonly_policy(tmp_path):
    """The shared lifecycle serves every consumer, not just automation."""

    adapter = RecordingAdapter(readonly_capable=True)
    use_cases = VersioningUseCases(
        adapter=adapter, readonly=False, db_path=TARGET, allowed_dirs=[tmp_path]
    )

    assert not isinstance(use_cases.compare(str(tmp_path)), Err)
    adapter.disconnect()
    assert not isinstance(use_cases.compare(str(tmp_path)), Err)

    assert adapter.connects == [(TARGET, {"readonly": False})] * 2
    assert adapter.intents == [False, False]


# -------------------------------------------------------------------------- #
# S14 — open_session without a declared intent
# -------------------------------------------------------------------------- #


@pytest.fixture
def session_backend(monkeypatch, tmp_path):
    """Wire ``DatabaseUseCases`` to a recording fake and keep the open side-effect free."""
    from ms_access_mcp.backends import BackendSelector

    adapter = RecordingAdapter(readonly_capable=False)
    monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", str(tmp_path))
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.detect_orphaned_backup",
        lambda _path: None,
    )
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.create_session_backup",
        lambda _path: ok(data={"backup_path": "unused"}),
    )
    monkeypatch.setattr(
        "ms_access_mcp.application.database._session_backup.cleanup_session_backup",
        lambda *_args, **_kwargs: None,
    )
    path = tmp_path / "db.accdb"
    path.write_bytes(b"fake database")
    return adapter, path


@pytest.mark.parametrize("readonly", [True, False])
def test_open_session_without_declared_intent_follows_the_session_readonly(
    readonly, session_backend, tmp_path
):
    from ms_access_mcp.mcp_tools._session_registry import SessionRegistry

    adapter, path = session_backend
    registry = SessionRegistry()

    with registry.open_session(
        str(path), readonly=readonly, allowed_dirs=[tmp_path]
    ) as session:
        assert session.readonly is readonly

    assert adapter.intents == [readonly]


@pytest.mark.parametrize(("readonly", "declared"), [(False, True), (True, False)])
def test_open_session_declared_intent_still_wins_over_the_readonly_flag(
    readonly, declared, session_backend, tmp_path
):
    """Preserve today's behavior: an explicit ``com_read_only`` is never overridden."""
    from ms_access_mcp.mcp_tools._session_registry import SessionRegistry

    adapter, path = session_backend
    registry = SessionRegistry()

    with registry.open_session(
        str(path), readonly=readonly, com_read_only=declared, allowed_dirs=[tmp_path]
    ) as session:
        assert session.readonly is readonly

    assert adapter.intents == [declared]
