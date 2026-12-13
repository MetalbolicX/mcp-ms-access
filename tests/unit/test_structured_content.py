"""S2: ``to_mcp_result`` publishes ``structuredContent`` alongside the JSON text block.

The two envelopes the helper produces (``{success: true, ...}`` and
``{success: false, error}``) must keep their single text block and ``is_error``
flag while gaining a ``structuredContent`` object equal to the parsed text.
"""

from __future__ import annotations

import json

from mcp.types import CallToolResult, TextContent

from ms_access_mcp.mcp_tools.core import to_mcp_result


def _text(result: CallToolResult) -> str:
    """Return the single text block's payload."""
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


def test_success_envelope_carries_structured_content():
    """A success envelope keeps its text block and gains structuredContent."""
    envelope = {"success": True, "data": [{"id": 1, "name": "Ana"}], "rowcount": 1}

    result = to_mcp_result(envelope)

    assert _text(result) == json.dumps(envelope)
    assert result.is_error is False
    assert result.structured_content == envelope
    assert result.structured_content == json.loads(_text(result))


def test_error_envelope_carries_structured_content():
    """An error envelope keeps is_error and its text block and gains structuredContent."""
    envelope = {"success": False, "error": "connection failed"}

    result = to_mcp_result(envelope)

    assert _text(result) == json.dumps(envelope)
    assert result.is_error is True
    assert result.structured_content == envelope
    assert result.structured_content == json.loads(_text(result))


def test_structured_content_is_independent_of_the_caller_dict():
    """Mutating the caller's envelope afterwards changes neither representation (review-suggestions S1)."""
    envelope = {"success": True, "data": [{"id": 1, "name": "Ana"}], "rowcount": 1}

    result = to_mcp_result(envelope)
    envelope["data"][0]["name"] = "changed"
    envelope["rowcount"] = 99
    envelope["extra"] = "added later"

    assert result.structured_content == {"success": True, "data": [{"id": 1, "name": "Ana"}], "rowcount": 1}
    assert result.structured_content == json.loads(_text(result))
