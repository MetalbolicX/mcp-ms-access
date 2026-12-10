"""S1-S3: read-only Access schema as MCP resource templates (``odd/tasks/read-resources.md``).

These tests drive a real in-memory MCP client session and observe only the protocol
surface: ``resources/templates/list``, ``resources/list``, ``resources/read`` and — for
the "same data as the tool" specs — ``tools/call``. The database layer is the real
``DatabaseUseCases`` with a fake backend adapter (the same seam
``tests/unit/test_database.py`` uses), so the real allowed-folder guard
(``is_path_allowed`` inside ``open_database``) and the real session registry run, while
nothing touches Access, COM or the network.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import quote

import pytest
from mcp.client import Client
from mcp.shared.exceptions import MCPError

from ms_access_mcp.backends import BackendSelector
from ms_access_mcp.backends.access import _com_open_read_only
from ms_access_mcp.mcp_tools._session_registry import registry
from ms_access_mcp.models import FieldInfo, QueryInfo, TableInfo
from ms_access_mcp.server import build_server

# S1: the three templates, verbatim.
TABLES_URI = "access://db/{path}/tables"
SCHEMA_URI = "access://db/{path}/tables/{table}"
QUERIES_URI = "access://db/{path}/queries"

# S3: published name per template. Titles follow ``derive_title`` like every tool/prompt.
EXPECTED_TEMPLATES: dict[str, tuple[str, str]] = {
    TABLES_URI: ("database_tables", "Database Tables"),
    SCHEMA_URI: ("database_table_schema", "Database Table Schema"),
    QUERIES_URI: ("database_queries", "Database Queries"),
}

# S1: one table name with a space, so ``{table}`` encoding is exercised end to end.
TABLE_WITH_SPACE = "Order Details"


# =============================================================================
# Fakes and helpers
# =============================================================================


class _FakeAdapter:
    """Backend adapter stand-in that records how it was opened and closed."""

    #: The read-only flag must reach the driver for a read-only session (S2).
    SUPPORTS_READONLY_CONNECT = True

    def __init__(self) -> None:
        #: ``(db_path, connect_kwargs, com_read_only_intent)`` per open.
        self.connects: list[tuple[str, dict[str, object], bool | None]] = []
        self.disconnects = 0

    def connect(self, db_path: str, **kwargs: object) -> None:
        # Read the Access COM intent exactly as the real adapter does: it is set by the
        # shared opener around ``connect`` and consumed on this thread (S2 read intent).
        self.connects.append((db_path, kwargs, _com_open_read_only.get()))

    def disconnect(self) -> None:
        self.disconnects += 1

    def get_tables(self) -> list[TableInfo]:
        return [
            TableInfo(
                name=TABLE_WITH_SPACE,
                fields=[
                    FieldInfo(name="Order ID", type="Long Integer", size=4),
                    FieldInfo(name="Unit Price", type="Currency", size=8),
                ],
                record_count=12,
                primary_key=["Order ID"],
            ),
            TableInfo(
                name="Customers",
                fields=[FieldInfo(name="Customer ID", type="Long Integer", size=4)],
                record_count=3,
                primary_key=["Customer ID"],
            ),
        ]

    def get_queries(self) -> list[QueryInfo]:
        return [
            QueryInfo(
                name="qry Active Customers",
                sql="SELECT * FROM Customers WHERE Active = True",
                type="SELECT",
            )
        ]


def _patch_backend(monkeypatch: pytest.MonkeyPatch) -> _FakeAdapter:
    """Route every real ``open_database`` to one recording fake adapter."""
    adapter = _FakeAdapter()
    monkeypatch.setattr(BackendSelector, "get_adapter", lambda **_kwargs: adapter)
    # Keep the test hermetic: no credential-store lookup for the fake database path.
    monkeypatch.setattr("ms_access_mcp.credentials.resolve_password", lambda _path: "")
    monkeypatch.delenv("ACCESS_MCP_CREDENTIALS_FILE", raising=False)
    return adapter


def _allow(monkeypatch: pytest.MonkeyPatch, *dirs: Path) -> None:
    """Point ``ACCESS_MCP_ALLOWED_DIRS`` at *dirs* (what the tools and resources read)."""
    monkeypatch.setenv("ACCESS_MCP_ALLOWED_DIRS", ";".join(str(directory) for directory in dirs))


def _uri(template: str, **params: str) -> str:
    """Expand a template the way a client must: one percent-encoded segment per value."""
    encoded = {name: quote(value, safe="") for name, value in params.items()}
    # An encoded value never contains a raw "/", which is what keeps the template match
    # unambiguous; assert the property here so a broken helper cannot mask a bug.
    assert not any("/" in value for value in encoded.values())
    return template.format(**encoded)


def _envelope(text: str) -> dict[str, object]:
    """Parse a tool text block or resource body into its result envelope."""
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def _run(profile: str, coroutine_factory):
    """Build a server for *profile*, enter one in-memory client and run the coroutine."""

    async def run():
        server = build_server(profile)
        async with Client(server, mode="legacy") as client:
            return await coroutine_factory(client)

    return asyncio.run(run())


# =============================================================================
# S3: the published template surface
# =============================================================================


@pytest.mark.parametrize("profile", ["core", "full"])
def test_templates_list_is_exactly_the_three_schema_resources(profile):
    """S3: exactly three templates, each with name, title, description and JSON mime type."""

    async def scenario(client):
        templates = await client.list_resource_templates()
        resources = await client.list_resources()
        return templates.resource_templates, resources.resources

    templates, resources = _run(profile, scenario)

    assert {template.uri_template for template in templates} == set(EXPECTED_TEMPLATES)
    for template in templates:
        assert (template.name, template.title) == EXPECTED_TEMPLATES[template.uri_template]
        assert template.mime_type == "application/json"
        assert template.description
    # S3: no static resources and no directory listing.
    assert resources == []


@pytest.mark.parametrize("profile", ["automation", "maintenance", "versioning", "ddl", "analysis", "migration"])
def test_profiles_without_the_read_tools_publish_no_templates(profile):
    """S3: resources exist only where the matching read tools do."""

    async def scenario(client):
        templates = await client.list_resource_templates()
        return templates.resource_templates

    assert _run(profile, scenario) == []


# =============================================================================
# S1: same data as the matching tool, over the same encoded URIs
# =============================================================================


def test_each_template_returns_exactly_the_matching_tool_result(monkeypatch, tmp_path):
    """S1: the resource body is the tool's envelope, byte for byte."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")

    async def scenario(client):
        tables_tool = await client.call_tool("get_tables", {"path": str(db_path)})
        tables_resource = await client.read_resource(_uri(TABLES_URI, path=str(db_path)))
        schema_tool = await client.call_tool("get_table_schema", {"path": str(db_path), "table": TABLE_WITH_SPACE})
        schema_resource = await client.read_resource(_uri(SCHEMA_URI, path=str(db_path), table=TABLE_WITH_SPACE))
        queries_tool = await client.call_tool("get_queries", {"path": str(db_path)})
        queries_resource = await client.read_resource(_uri(QUERIES_URI, path=str(db_path)))
        return (
            tables_tool,
            tables_resource,
            schema_tool,
            schema_resource,
            queries_tool,
            queries_resource,
        )

    (
        tables_tool,
        tables_resource,
        schema_tool,
        schema_resource,
        queries_tool,
        queries_resource,
    ) = _run("core", scenario)

    for tool_result, resource_result, expected_keys in (
        (tables_tool, tables_resource, {"success", "data", "rowcount"}),
        (schema_tool, schema_resource, {"success", "data", "rowcount"}),
        (queries_tool, queries_resource, {"success", "data", "rowcount"}),
    ):
        assert tool_result.is_error is False
        tool_text = tool_result.content[0].text
        resource_content = resource_result.contents[0]
        assert resource_content.text == tool_text
        assert resource_content.mime_type == "application/json"
        assert set(_envelope(resource_content.text)) == expected_keys

    # Three tool calls and three resource reads: one read-only open each, same database.
    assert len(adapter.connects) == 6
    assert {intent for _path, _kwargs, intent in adapter.connects} == {True}
    assert {path for path, _kwargs, _intent in adapter.connects} == {str(db_path)}

    tables_env = _envelope(tables_resource.contents[0].text)
    assert tables_env["rowcount"] == 2
    assert {table["name"] for table in tables_env["data"]} == {TABLE_WITH_SPACE, "Customers"}
    schema_env = _envelope(schema_resource.contents[0].text)
    assert schema_env["data"]["name"] == TABLE_WITH_SPACE
    queries_env = _envelope(queries_resource.contents[0].text)
    assert queries_env["data"][0]["name"] == "qry Active Customers"


def test_encoded_path_round_trips_through_the_template(monkeypatch, tmp_path):
    """S1: drive colon, backslashes and spaces survive ``quote(path, safe="")`` unmangled."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    # A literal "%41" in the file name proves the value is decoded exactly once.
    db_path = tmp_path / "My Db%41.accdb"
    db_path.write_bytes(b"")

    uri = _uri(TABLES_URI, path=str(db_path))
    assert "%20" in uri and "%3A" in uri and "%5C" in uri and "%2541" in uri

    async def scenario(client):
        return await client.read_resource(uri)

    result = _run("core", scenario)

    assert _envelope(result.contents[0].text)["success"] is True
    opened = [path for path, _kwargs, _intent in adapter.connects]
    assert opened == [str(db_path)]


def test_encoded_unc_path_round_trips_and_the_path_guard_refuses_it(monkeypatch, tmp_path):
    """S1+S2: a UNC path decodes intact and is then refused, never opened."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    unc_path = "\\\\fileserver\\share\\My Db.accdb"

    async def scenario(client):
        with pytest.raises(MCPError) as read_error:
            await client.read_resource(_uri(TABLES_URI, path=unc_path))
        tool_result = await client.call_tool("get_tables", {"path": unc_path})
        return read_error.value, tool_result

    read_error, tool_result = _run("core", scenario)

    # The decoded path is the exact value the guard reports, so the round-trip is exact.
    assert read_error.message == f"Path not allowed: {unc_path}"
    assert _envelope(tool_result.content[0].text) == {
        "success": False,
        "error": f"Path not allowed: {unc_path}",
    }
    assert adapter.connects == []


def test_encoded_table_name_round_trips_through_the_template(monkeypatch, tmp_path):
    """S1: ``{table}`` is decoded the same way as ``{path}``."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")

    async def scenario(client):
        found = await client.read_resource(_uri(SCHEMA_URI, path=str(db_path), table=TABLE_WITH_SPACE))
        with pytest.raises(MCPError) as missing:
            await client.read_resource(_uri(SCHEMA_URI, path=str(db_path), table="No Such Table"))
        return found, missing.value

    found, missing = _run("core", scenario)

    assert _envelope(found.contents[0].text)["data"]["name"] == TABLE_WITH_SPACE
    # The use case's own table-not-found text arrives unchanged through the resource, which
    # means the decoded table name reached the use case instead of the path guard.
    assert missing.message == "Table 'No Such Table' not found"
    assert [path for path, _kwargs, _intent in adapter.connects] == [str(db_path), str(db_path)]


# =============================================================================
# S2: the allowed-folder guard, the read-only intent and the closed session
# =============================================================================


def test_path_outside_allowed_dirs_is_a_read_error_carrying_the_tool_message(monkeypatch, tmp_path):
    """S2: an unlisted path errors with the tool's message and never reaches the open."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "elsewhere" / "x.accdb"
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, allowed)

    async def scenario(client):
        with pytest.raises(MCPError) as read_error:
            await client.read_resource(_uri(TABLES_URI, path=str(outside)))
        tool_result = await client.call_tool("get_tables", {"path": str(outside)})
        return read_error.value, tool_result

    read_error, tool_result = _run("core", scenario)

    tool_error = _envelope(tool_result.content[0].text)["error"]
    assert tool_result.is_error is True
    assert read_error.message == tool_error == f"Path not allowed: {outside}"
    assert adapter.connects == []


def test_read_uses_the_read_only_intent_and_closes_the_session(monkeypatch, tmp_path):
    """S2: each read opens read-only through the shared path and closes its session."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")
    tracked_before = registry.snapshot()

    async def scenario(client):
        await client.read_resource(_uri(TABLES_URI, path=str(db_path)))
        await client.read_resource(_uri(QUERIES_URI, path=str(db_path)))
        return registry.snapshot()

    tracked_after = _run("core", scenario)

    assert [intent for _path, _kwargs, intent in adapter.connects] == [True, True]
    assert [kwargs.get("readonly") for _path, kwargs, _intent in adapter.connects] == [True, True]
    # One close per read: the per-call session is released before the read returns.
    assert adapter.disconnects == 2
    assert tracked_after == tracked_before


# =============================================================================
# PRESERVE: the three read tools keep their envelope, guard and session lifetime
# =============================================================================


@pytest.mark.parametrize(
    ("tool", "extra_arguments"),
    [
        ("get_tables", {}),
        ("get_table_schema", {"table": TABLE_WITH_SPACE}),
        ("get_queries", {}),
    ],
)
def test_read_tool_keeps_its_envelope_and_closes_its_session(monkeypatch, tmp_path, tool, extra_arguments):
    """PRESERVE: the refactored read tools still return their envelope and close the session."""
    adapter = _patch_backend(monkeypatch)
    _allow(monkeypatch, tmp_path)
    db_path = tmp_path / "My Db.accdb"
    db_path.write_bytes(b"")
    tracked_before = registry.snapshot()

    async def scenario(client):
        result = await client.call_tool(tool, {"path": str(db_path), **extra_arguments})
        return result, registry.snapshot()

    result, tracked_after = _run("core", scenario)

    assert result.is_error is False
    assert set(_envelope(result.content[0].text)) == {"success", "data", "rowcount"}
    assert result.structured_content is not None
    assert [(path, kwargs.get("readonly"), intent) for path, kwargs, intent in adapter.connects] == [
        (str(db_path), True, True)
    ]
    assert adapter.disconnects == 1
    assert tracked_after == tracked_before
