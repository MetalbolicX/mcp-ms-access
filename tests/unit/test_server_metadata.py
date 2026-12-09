"""S1: the ``initialize`` result carries the installed version and the approved instructions.

These tests drive a real in-memory MCP client session (``initialize`` handshake,
``2025-11-25``) and read the public ``InitializeResult`` only, so they fail when
``build_server`` stops wiring the version or drifts from the approved text.
"""

from __future__ import annotations

import asyncio
from importlib.metadata import version as distribution_version

import pytest
from mcp.client import Client

from ms_access_mcp.server import build_server

# The instructions in spec ``odd/tasks/protocol-metadata.md`` S1 (approved L2, corrected L3):
# four lines joined with "\n", no trailing newline, backticks kept verbatim.
APPROVED_INSTRUCTION_LINES = (
    "Microsoft Access tools for local `.accdb`/`.mdb` databases (Windows only).",
    "Read and inspect tools have no side effects. Tools that change a database, its schema or VBA require `confirm=true`; export tools write files without it. Every tool only touches databases and files inside the allowed folders.",
    "Prefer the read-only tools first, and open a session when you make several calls against the same database.",
    "The available tool set depends on the server profile (core, automation, analysis, ddl, maintenance, migration, versioning, or full for all of them).",
)
APPROVED_INSTRUCTIONS = "\n".join(APPROVED_INSTRUCTION_LINES)


def _initialize(profile: str = "core"):
    """Return the ``InitializeResult`` a legacy (``2025-11-25``) client session observes."""

    async def run():
        server = build_server(profile)
        async with Client(server, mode="legacy") as client:
            result = client.session.initialize_result
            assert result is not None
            return result

    return asyncio.run(run())


def test_initialize_reports_installed_package_version():
    """serverInfo.version is the installed distribution version, never a hard-coded literal."""
    result = _initialize()

    assert result.server_info.name == "ms-access"
    assert result.server_info.version == distribution_version("ms-access-mcp")
    assert result.server_info.version != ""


@pytest.mark.parametrize("profile", ["core", "full"])
def test_initialize_reports_approved_instructions_verbatim(profile):
    """instructions equals the approved text byte for byte, for every profile."""
    result = _initialize(profile)

    assert result.instructions == APPROVED_INSTRUCTIONS
    assert result.instructions.count("\n") == 3


def test_legacy_session_still_negotiates_and_lists_profile_tools():
    """PRESERVE: the metadata arguments do not disturb negotiation or tool registration."""

    async def run():
        server = build_server("core")
        async with Client(server, mode="legacy") as client:
            return client.protocol_version, await client.list_tools()

    protocol_version, listing = asyncio.run(run())

    assert protocol_version == "2025-11-25"
    assert "connect_access" in {tool.name for tool in listing.tools}
