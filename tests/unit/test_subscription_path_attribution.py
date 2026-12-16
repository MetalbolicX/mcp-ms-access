"""Schema notices name every open database when the call does not say which (review R1-path-attribution).

With no ``path`` argument, the wrapper used to take the first open session in the global
registry, which could be a different database from the one the call changed. A missed notice
leaves a client's cached schema stale; an extra notice only causes a re-read, so every open
database is notified instead.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from ms_access_mcp.mcp_tools import _subscriptions
from ms_access_mcp.mcp_tools._session_registry import registry


class _OpenSession:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path


def _success(**_kwargs: Any) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text='{"success": true}')],
        structured_content={"success": True},
    )


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    captured: list[str] = []
    monkeypatch.setattr(_subscriptions, "_notify", lambda ctx, uris: captured.extend(uris))
    return captured


@pytest.fixture
def two_open_databases():
    sessions = [_OpenSession("C:\\data\\first.accdb"), _OpenSession("C:\\data\\second.accdb")]
    for session in sessions:
        registry.track(session)
    yield [session._db_path for session in sessions]
    for session in sessions:
        registry.close_session(session)


def _create_table(path: str = "", params: dict | None = None, confirm: bool = False) -> CallToolResult:
    return _success()


def test_no_path_notifies_every_open_database(sent, two_open_databases):
    wrapped = _subscriptions.notify_schema_change(_create_table, name="create_table")

    wrapped(path="", params={"table": "Orders"}, confirm=True)

    for db_path in two_open_databases:
        assert _subscriptions.tables_uri(db_path) in sent
    assert len(set(sent)) == len(sent)


def test_an_explicit_path_notifies_only_that_database(sent, two_open_databases):
    wrapped = _subscriptions.notify_schema_change(_create_table, name="create_table")

    wrapped(path="C:\\data\\third.accdb", params={"table": "Orders"}, confirm=True)

    assert _subscriptions.tables_uri("C:\\data\\third.accdb") in sent
    for db_path in two_open_databases:
        assert _subscriptions.tables_uri(db_path) not in sent
