"""``ACCESS_MCP_BACKEND`` chooses the backend when a database is opened."""

from __future__ import annotations

import pytest

from ms_access_mcp import backends
from ms_access_mcp.application.database import DatabaseUseCases
from ms_access_mcp.application.migration import _select_transfer_adapter
from ms_access_mcp.backends.dao import DaoAdapter
from ms_access_mcp.backends.odbc import OdbcAdapter
from ms_access_mcp.errors import Err, Ok


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """Open a database without a driver; return the result and the adapter class used."""
    monkeypatch.setattr(backends.sys, "platform", "win32")
    monkeypatch.setattr(backends, "_is_dao_constructable", lambda: True)
    for adapter in (DaoAdapter, OdbcAdapter):
        monkeypatch.setattr(adapter, "connect", lambda self, *args, **kwargs: True)
    path = tmp_path / "db.accdb"
    path.write_bytes(b"")

    def run(setting: str | None, backend: str = "auto"):
        if setting is None:
            monkeypatch.delenv("ACCESS_MCP_BACKEND", raising=False)
        else:
            monkeypatch.setenv("ACCESS_MCP_BACKEND", setting)
        database = DatabaseUseCases(backend=backend, allowed_dirs=[tmp_path])
        return database.open_database(str(path)), type(database._adapter)

    return run


@pytest.mark.parametrize(
    ("setting", "expected"),
    [
        (None, DaoAdapter),
        ("", DaoAdapter),
        ("  ", DaoAdapter),
        ("auto", DaoAdapter),
        ("dao", DaoAdapter),
        ("odbc", OdbcAdapter),
        ("com", DaoAdapter),  # Access cannot serve the data tools
    ],
)
def test_opening_a_database_follows_the_setting(opened, setting, expected):
    result, adapter = opened(setting)

    assert isinstance(result, Ok)
    assert adapter is expected


@pytest.mark.parametrize(
    ("backend", "setting", "expected"), [("dao", "odbc", DaoAdapter), ("odbc", "dao", OdbcAdapter)]
)
def test_an_explicit_backend_wins_over_the_setting(opened, backend, setting, expected):
    result, adapter = opened(setting, backend)

    assert isinstance(result, Ok)
    assert adapter is expected


def test_an_invalid_setting_is_an_error_that_lists_the_choices(opened):
    result, _ = opened("bogus")

    assert isinstance(result, Err)
    assert result.message == (
        "connect failed: Invalid ACCESS_MCP_BACKEND value: 'bogus'. "
        "Expected one of: auto, com, dao, odbc."
    )


def test_migration_transfer_treats_com_like_auto(monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "win32")
    monkeypatch.setattr(backends, "_is_dao_constructable", lambda: True)
    monkeypatch.setenv("ACCESS_MCP_BACKEND", "com")

    assert type(_select_transfer_adapter("source.accdb")) is DaoAdapter


def test_access_is_still_used_when_asked_for_directly(monkeypatch):
    from ms_access_mcp.backends.access import AccessAdapter

    monkeypatch.setattr(backends.sys, "platform", "win32")
    monkeypatch.setenv("ACCESS_MCP_BACKEND", "com")

    assert type(backends.BackendSelector.get_adapter("a.accdb", backend="com")) is AccessAdapter
    assert (
        type(backends.BackendSelector.get_adapter("a.accdb", capabilities=backends.AUTOMATION_CAPS))
        is AccessAdapter
    )
