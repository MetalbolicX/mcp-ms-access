"""The link tools accept one connection field; an absent or empty one counts as not given."""

from __future__ import annotations

import pytest

from ms_access_mcp.application.database import DatabaseUseCases
from ms_access_mcp.mcp_tools import ddl

SOURCE = "ODBC;DSN=warehouse"
NEEDED = "connect_ref (a saved profile) or connect_string is required."


class _Adapter:
    def __init__(self):
        self.calls = []

    def create_linked_table(self, *args):
        self.calls.append(args)
        return {"success": True}

    refresh_linked_table = recreate_linked_table = create_linked_table


@pytest.fixture
def adapter(monkeypatch):
    fake = _Adapter()
    use_cases = DatabaseUseCases(readonly=False)
    monkeypatch.setattr(use_cases, "_get_adapter", lambda *_args: fake)
    monkeypatch.setattr(ddl, "_new_db", lambda **_kwargs: use_cases)
    monkeypatch.setattr("ms_access_mcp.application.database.resolve_profile", {"saved": SOURCE}.get)
    return fake


def _call(tool, **params):
    return getattr(ddl, tool)("a.accdb", {"name": "pets", **params}, confirm=True).structured_content


@pytest.mark.parametrize("tool", ["create_linked_table", "upsert_linked_table", "refresh_linked_table"])
@pytest.mark.parametrize(
    "given",
    [
        {"connect_string": SOURCE},
        {"connect_string": SOURCE, "connect_ref": ""},
        {"connect_ref": "saved"},
        {"connect_ref": "saved", "connect_string": ""},
    ],
)
def test_one_connection_field_is_enough(adapter, tool, given):
    assert _call(tool, **given)["success"] is True
    assert adapter.calls[0][-1] == SOURCE


@pytest.mark.parametrize("tool", ["create_linked_table", "upsert_linked_table"])
def test_a_new_link_needs_a_connection(adapter, tool):
    assert _call(tool)["error"] == NEEDED
    assert adapter.calls == []


def test_refresh_without_a_connection_keeps_the_saved_one(adapter):
    assert _call("refresh_linked_table")["success"] is True
    assert adapter.calls == [("pets", None)]


@pytest.mark.parametrize("tool", ["create_linked_table", "upsert_linked_table", "refresh_linked_table"])
def test_two_connection_fields_are_still_refused(adapter, tool):
    assert _call(tool, connect_string=SOURCE, connect_ref="saved")["error"].startswith("Ambiguous")
    assert adapter.calls == []
