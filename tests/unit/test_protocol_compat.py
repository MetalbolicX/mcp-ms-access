"""S4 (F1/F2): both protocol eras serve the same tools and stamp ``resultType`` on the wire.

The two negotiated paths are driven with the SDK's in-process client:

* ``initialize`` / ``2025-11-25`` -- the legacy handshake (``mode="legacy"``).
* ``server/discover`` / ``2026-07-28`` -- the modern per-request envelope
  (``mode="auto"`` probes ``server/discover`` and adopts the result).

The ``resultType`` assertion reads the raw result dict the server serializes for a
``2026-07-28`` request (``mcp.server.runner.modern_on_request`` over a
``DirectDispatcher`` pair, which carries result dicts without wire framing). On the
legacy ``2025-11-25`` wire ``resultType`` is deliberately absent -- absent means
"complete" for clients of older servers (``mcp/server/runner.py`` ``_serialize``) --
so only the modern dict is asserted to carry the tag.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any

import anyio
from mcp.client import Client
from mcp.server.runner import modern_on_request
from mcp.shared.direct_dispatcher import create_direct_dispatcher_pair
from mcp_types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY

from ms_access_mcp.server import build_server

_PROFILE = "core"
_LEGACY_VERSION = "2025-11-25"
_MODERN_VERSION = "2026-07-28"
_MODERN_META = {
    PROTOCOL_VERSION_META_KEY: _MODERN_VERSION,
    CLIENT_INFO_META_KEY: {"name": "protocol-compat-test", "version": "1"},
    CLIENT_CAPABILITIES_META_KEY: {},
}


async def _no_inbound_request(*_args: Any, **_kwargs: Any) -> None:
    """Serve nothing: the client side of these probes never receives requests."""
    return None


async def _no_inbound_notification(*_args: Any, **_kwargs: Any) -> None:
    """Ignore server notifications: no subscription is needed for these probes."""
    return None


async def _tool_names_after_negotiation(mode: str, expected_version: str) -> list[str]:
    """Negotiate *mode*, assert the protocol version, and return the published tool names."""
    async with Client(build_server(_PROFILE), mode=mode) as client:
        assert client.protocol_version == expected_version
        listing = await client.list_tools()
        return sorted(tool.name for tool in listing.tools)


async def _modern_raw_result(method: str, params: dict[str, Any]) -> dict[str, Any]:
    """Return the raw result dict a ``2026-07-28`` request serializes to."""
    server = build_server(_PROFILE)
    low_level = server._lowlevel_server
    async with AsyncExitStack() as stack:
        lifespan_state = await stack.enter_async_context(low_level.lifespan(low_level))
        client_dispatcher, server_dispatcher = create_direct_dispatcher_pair()
        async with anyio.create_task_group() as task_group:
            stack.callback(server_dispatcher.close)
            await task_group.start(
                server_dispatcher.run, modern_on_request(low_level, lifespan_state), _no_inbound_notification
            )
            await task_group.start(client_dispatcher.run, _no_inbound_request, _no_inbound_notification)
            discover = await client_dispatcher.send_raw_request("server/discover", {"_meta": _MODERN_META})
            assert discover["supportedVersions"] == [_MODERN_VERSION]
            result = await client_dispatcher.send_raw_request(method, {**params, "_meta": _MODERN_META})
            task_group.cancel_scope.cancel()
            return result


def test_initialize_and_discover_sessions_list_the_same_tool_names():
    """F1: the legacy handshake and the modern discover path publish identical tool names."""
    legacy_names = asyncio.run(_tool_names_after_negotiation("legacy", _LEGACY_VERSION))
    modern_names = asyncio.run(_tool_names_after_negotiation("auto", _MODERN_VERSION))

    assert legacy_names
    assert legacy_names == modern_names


def test_modern_tool_call_result_carries_result_type_complete():
    """F2: a ``2026-07-28`` tools/call result serializes with ``resultType: "complete"``."""
    raw = asyncio.run(_modern_raw_result("tools/call", {"name": "list_connections", "arguments": {}}))

    assert raw["resultType"] == "complete"
    assert raw["isError"] is False
    assert json.loads(raw["content"][0]["text"])["success"] is True


def test_legacy_tool_call_result_keeps_its_payload():
    """F2 (legacy era): the ``2025-11-25`` call still returns the unchanged text payload."""

    async def run() -> Any:
        async with Client(build_server(_PROFILE), mode="legacy") as client:
            assert client.protocol_version == _LEGACY_VERSION
            return await client.call_tool("list_connections", {})

    result = asyncio.run(run())

    assert result.is_error is False
    assert len(result.content) == 1
    assert json.loads(result.content[0].text)["success"] is True
