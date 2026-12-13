"""B2 / S1-S3: every tool publishes one shared ``outputSchema`` for the result envelope.

The published contract is read from the public surface (``build_server("full")`` plus
``list_tools()`` / a ``tools/call`` through the SDK's in-process client), never from
tool internals, so a tool that stops carrying the shared schema fails here.

The envelope is one permissive object: ``success`` is the only required key, ``data``
accepts any JSON value, ``rowcount`` accepts an integer or ``null`` and ``error``
accepts a string or ``null`` (both hold ``None`` by default so a success payload that
omits them validates), and extra keys are allowed so shapes such as ``get_er_diagram``
(``nodes``/``edges``/``node_count``/``edge_count``) and ``analyze_query``
(``statement_type``/``complexity``/...) still validate unchanged.
"""

from __future__ import annotations

import asyncio
import json
import typing
from typing import Any

import pytest
from mcp.client import Client
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.server.mcpserver.utilities.func_metadata import func_metadata
from mcp.types import CallToolResult
from pydantic import ValidationError

from ms_access_mcp.mcp_tools import (
    analysis,
    automation,
    core,
    ddl,
    maintenance,
    migration,
    versioning,
)
from ms_access_mcp.mcp_tools._registry import ResultEnvelope, attach_result_envelope
from ms_access_mcp.server import build_server

_PROFILE_MODULES = (core, automation, maintenance, versioning, ddl, analysis, migration)

#: The exact write-policy refusal ``execute_raw_sql`` returns without opening a database.
_WRITE_POLICY_ERROR = "write policy blocks this; pass confirm=True and enable writes"


def _published_tools() -> dict[str, Any]:
    """Return every tool the "full" profile publishes over ``tools/list``, keyed by name."""
    return {tool.name: tool for tool in asyncio.run(build_server("full").list_tools())}


def _declared_tools() -> dict[str, Any]:
    """Return the (fn, description, annotations) entries the profile modules declare."""
    declared: dict[str, Any] = {}
    for module in _PROFILE_MODULES:
        declared.update(module._TOOLS)
        declared.update(getattr(module, "_DOCUMENTATION_TOOLS", {}))
    return declared


def _wrap_chain(fn: Any) -> list[Any]:
    """Return *fn* and every function reachable through ``__wrapped__`` (no cycles)."""
    chain: list[Any] = []
    current = fn
    while current is not None and current not in chain:
        chain.append(current)
        current = getattr(current, "__wrapped__", None)
    return chain


def _annotation_snapshot() -> dict[str, dict[str, Any]]:
    """Snapshot ``__annotations__`` of every declared tool and of its wrap chain (S2)."""
    snapshot: dict[str, dict[str, Any]] = {}
    for name, (fn, _description, _annotations) in _declared_tools().items():
        for level, target in enumerate(_wrap_chain(fn)):
            snapshot[f"{name}#{level}"] = dict(getattr(target, "__annotations__", {}))
    return snapshot


def _declared_return_offenders() -> list[str]:
    """Return the tools whose wrap chain no longer declares the module-declared return type.

    Every tool module declares ``-> CallToolResult`` and the schema is published from a
    registration-local callable instead, so a ``return`` hint that resolves to anything else
    (the envelope annotation included) is a mutation of a declared function (S2).
    """
    return [
        name
        for name, (fn, _description, _annotations) in _declared_tools().items()
        if not all(
            typing.get_type_hints(target, include_extras=True).get("return") is CallToolResult
            for target in _wrap_chain(fn)
        )
    ]


async def _call(tool_name: str, arguments: dict[str, Any]) -> Any:
    """Call *tool_name* through the in-process client on the core profile."""
    async with Client(build_server("core")) as client:
        return await client.call_tool(tool_name, arguments)


@pytest.fixture(scope="module")
def published_tools() -> dict[str, Any]:
    return _published_tools()


class TestSchemaPublished:
    """S1/S3: one shared schema, published by every tool, requiring only ``success``."""

    def test_every_tool_publishes_the_shared_output_schema(self, published_tools):
        expected = ResultEnvelope.model_json_schema()
        offenders = [name for name, tool in published_tools.items() if tool.output_schema != expected]
        assert offenders == [], f"tools without the shared outputSchema: {sorted(offenders)}"
        # The guard covers the whole surface: every declared tool is published.
        assert set(published_tools) == set(_declared_tools())

    def test_shared_schema_requires_only_success_and_allows_extra_keys(self, published_tools):
        for name, tool in published_tools.items():
            schema = tool.output_schema
            assert schema["type"] == "object", name
            assert schema["required"] == ["success"], name
            assert schema["additionalProperties"] is True, name
            assert set(schema["properties"]) == {"success", "data", "rowcount", "error"}, name
            assert schema["properties"]["success"]["type"] == "boolean", name
            # ``data`` accepts any JSON value: no type constraint is emitted for ``Any``.
            assert "type" not in schema["properties"]["data"], name

    def test_optional_fields_accept_null_and_default_to_it(self):
        schema = ResultEnvelope.model_json_schema()
        for field in ("rowcount", "error"):
            assert schema["properties"][field]["default"] is None
        assert schema["properties"]["rowcount"]["anyOf"] == [{"type": "integer"}, {"type": "null"}]
        assert schema["properties"]["error"]["anyOf"] == [{"type": "string"}, {"type": "null"}]

        envelope = ResultEnvelope.model_validate({"success": True})
        assert (envelope.success, envelope.data, envelope.rowcount, envelope.error) == (True, None, None, None)

    def test_envelope_rejects_a_payload_without_success(self):
        with pytest.raises(ValidationError):
            ResultEnvelope.model_validate({"data": [], "rowcount": 0})


class TestToolCallResults:
    """S2: successful results validate; error results are returned unchanged."""

    def test_successful_call_publishes_an_envelope_that_validates(self):
        result = asyncio.run(_call("list_connections", {}))

        payload = json.loads(result.content[0].text)
        assert result.is_error is False
        assert len(result.content) == 1
        assert result.structured_content == payload
        assert set(payload) == {"success", "data", "rowcount"}
        envelope = ResultEnvelope.model_validate(result.structured_content)
        assert envelope.success is True
        assert isinstance(envelope.rowcount, int)

    def test_error_call_is_returned_unchanged(self):
        result = asyncio.run(_call("execute_raw_sql", {"path": "C:/does-not-exist.accdb", "sql": "SELECT 1"}))
        expected = {"success": False, "error": _WRITE_POLICY_ERROR}

        assert result.is_error is True
        assert len(result.content) == 1
        assert result.content[0].text == json.dumps(expected)
        assert result.structured_content == expected


class TestShapeOutliers:
    """S1: the two tools with their own result shapes still validate against the envelope.

    ``get_er_diagram`` and ``analyze_query`` need Access COM, so the exact dicts their
    bodies publish are validated against the shared model directly.
    """

    def test_er_diagram_shape_validates(self):
        shaped = {
            "success": True,
            "nodes": [{"name": "Customers", "columns": [{"name": "id", "type": "Long"}]}],
            "edges": [{"from": "Orders", "to": "Customers", "from_column": "customer_id"}],
            "node_count": 1,
            "edge_count": 1,
        }

        envelope = ResultEnvelope.model_validate(shaped)

        assert envelope.success is True
        assert envelope.model_extra == {
            "nodes": shaped["nodes"],
            "edges": shaped["edges"],
            "node_count": 1,
            "edge_count": 1,
        }

    def test_analyze_query_shape_validates(self):
        shaped = {
            "success": True,
            "statement_type": "SELECT",
            "tables_involved": ["Customers"],
            "complexity": "low",
            "structure": {"where_clause_present": True, "join_count": 0},
            "schema": {"Customers": {"columns": []}},
            "recommendations": [],
            "is_select": True,
            "connection_name": "default",
            "timing": {"executed": True, "duration_ms": 1.0, "rowcount": 2, "sampled_rows": 2},
        }

        envelope = ResultEnvelope.model_validate(shaped)

        assert envelope.success is True
        assert envelope.model_extra is not None
        assert envelope.model_extra["statement_type"] == "SELECT"
        assert envelope.model_extra["timing"]["rowcount"] == 2

    def test_analyze_query_success_may_carry_an_error_string(self):
        """``analyze_query`` reports a non-SELECT statement as success plus ``error``."""
        envelope = ResultEnvelope.model_validate(
            {"success": True, "statement_type": "UPDATE", "is_select": False, "error": "Not a SELECT statement"}
        )

        assert envelope.success is True
        assert envelope.error == "Not a SELECT statement"


class TestSuccessfulResultsAreValidated:
    """S2: the published schema is enforced for success and skipped for ``isError`` results."""

    @staticmethod
    def _metadata() -> Any:
        def probe(): ...

        return func_metadata(attach_result_envelope(probe))

    def test_success_structured_content_must_validate(self):
        result = CallToolResult(content=[], structured_content={"data": []}, is_error=False)

        with pytest.raises(ValidationError):
            self._metadata().convert_result(result)

    def test_error_result_skips_validation_and_is_returned_unchanged(self):
        result = CallToolResult(content=[], structured_content={"failed": True}, is_error=True)

        assert self._metadata().convert_result(result) is result


class TestAnnotationsNotMutated:
    """S2: registration never rewrites a tool function's annotations."""

    def test_building_a_server_leaves_every_declared_annotations_dict_untouched(self):
        before = _annotation_snapshot()

        asyncio.run(build_server("full").list_tools())

        assert _annotation_snapshot() == before
        # Order-independent: the snapshot itself is still what the modules wrote, even
        # when an earlier test already built a server in this process.
        assert _declared_return_offenders() == []

    def test_two_servers_in_one_process_publish_an_identical_tools_list(self):
        first = _published_tools()
        second = _published_tools()

        assert set(first) == set(second)
        for name, tool in first.items():
            other = second[name]
            assert (
                other.title,
                other.description,
                other.input_schema,
                other.output_schema,
                other.annotations,
            ) == (
                tool.title,
                tool.description,
                tool.input_schema,
                tool.output_schema,
                tool.annotations,
            ), name
        assert _declared_return_offenders() == []


class TestInputSchemaPreserved:
    """S3 preserve: attaching the output schema leaves every argument schema untouched."""

    def test_input_schema_matches_the_plain_argument_schema(self, published_tools):
        declared = _declared_tools()

        for name, tool in published_tools.items():
            fn = declared[name][0]
            # ``structured_output=False`` skips output-schema derivation entirely, so this
            # is the argument schema the tool published before B2.
            # The SDK injects a ``Context``-annotated parameter and keeps it out of the
            # input schema (Tool.from_function); exclude it here the same way.
            injected = find_context_parameter(fn)
            expected = func_metadata(
                fn, skip_names=[injected] if injected else [], structured_output=False
            ).arg_model.model_json_schema(by_alias=True)
            assert tool.input_schema == expected, name
