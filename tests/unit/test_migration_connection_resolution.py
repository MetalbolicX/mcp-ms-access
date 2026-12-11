"""upload_schema / transfer_data resolve one connection argument, never report "Ambiguous".

Regression: the tools forwarded both ``connection_string`` and ``connection_ref`` with their
``""`` defaults, and ``MigrationUseCases._resolve_connect_arg`` treats any two non-``None``
values as ambiguous, so every call failed with "Ambiguous: both connection_ref and
connection_string are set". These tests call the real tools and the real resolution and record
what resolution returned. Every later step that would touch a database or server is stubbed
(``_get_connector``, ``extract_schema``); upload_schema stops earlier, at its empty schema.
"""

from __future__ import annotations

from typing import Any

import pytest

from ms_access_mcp.application import migration as app_migration
from ms_access_mcp.application.migration import MigrationUseCases
from ms_access_mcp.errors import Err
from ms_access_mcp.mcp_tools import migration

STOP = "stopped after connection resolution"
PROFILE_STRING = "Driver={SQLite3 ODBC Driver};Database=C:\\dw\\warehouse.db"
LITERAL_STRING = "Driver={SQLite3 ODBC Driver};Database=C:\\dw\\literal.db"


@pytest.fixture
def resolution(monkeypatch) -> list[tuple[Any, Any]]:
    """Record every resolution result and stop each call right after it."""
    seen: list[tuple[Any, Any]] = []
    real_resolve = MigrationUseCases._resolve_connect_arg

    def spy(self, connection_string, connection_ref):
        outcome = real_resolve(self, connection_string, connection_ref)
        seen.append(outcome)
        return outcome

    monkeypatch.setattr(MigrationUseCases, "_resolve_connect_arg", spy)
    monkeypatch.setattr(MigrationUseCases, "_get_connector", lambda self, *a, **k: Err(STOP))
    monkeypatch.setattr(MigrationUseCases, "extract_schema", lambda self, *a, **k: Err(STOP))
    monkeypatch.setattr(app_migration, "resolve_profile", lambda name: PROFILE_STRING if name == "dw" else None)
    return seen


def _call(tool: str, params: dict[str, Any]) -> dict[str, Any]:
    fn, _description, _annotations = migration._TOOLS[tool]
    result = fn(path="dummy.accdb", params={"target_type": "sqlite", **params}, confirm=True)
    return result.structured_content


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_connection_ref_alone_resolves_the_profile(tool, resolution):
    envelope = _call(tool, {"connection_ref": "dw"})

    assert resolution == [(PROFILE_STRING, None)]
    assert envelope["success"] is False
    assert not envelope["error"].startswith("Ambiguous")


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_connection_string_alone_resolves_the_literal(tool, resolution):
    envelope = _call(tool, {"connection_string": LITERAL_STRING})

    assert resolution == [(LITERAL_STRING, None)]
    assert envelope["success"] is False
    assert not envelope["error"].startswith("Ambiguous")


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_both_set_is_still_ambiguous(tool, resolution):
    envelope = _call(tool, {"connection_ref": "dw", "connection_string": LITERAL_STRING})

    assert envelope["success"] is False
    assert envelope["error"].startswith("Ambiguous: both connection_ref and connection_string are set.")


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_literal_with_a_password_is_still_rejected(tool, resolution):
    envelope = _call(tool, {"connection_string": "Driver={SQL Server};PWD=hunter2"})

    assert envelope["success"] is False
    assert envelope["error"].startswith("connection_string contains a credential token")
    assert "hunter2" not in envelope["error"]


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_unknown_profile_is_still_reported(tool, resolution):
    envelope = _call(tool, {"connection_ref": "missing"})

    assert envelope["success"] is False
    assert envelope["error"].startswith("Profile 'missing' not found.")


@pytest.mark.parametrize("tool", ["upload_schema", "transfer_data"])
def test_neither_set_is_still_required(tool, resolution):
    envelope = _call(tool, {})

    assert envelope == {"success": False, "error": "connection_string is required"}
    assert resolution == []
