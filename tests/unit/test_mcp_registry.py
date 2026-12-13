"""Unit tests for the shared MCP tool-registration helper."""

import inspect

import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.server.mcpserver.utilities.func_metadata import func_metadata
from mcp.types import CallToolResult, ToolAnnotations

from ms_access_mcp.mcp_tools import _registry


class FakeMcp:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_tool(self, fn, *, name, title=None, description, annotations=None):
        self.calls.append((fn, name, description, annotations))


def test_register_tools_registers_every_entry_with_name_and_description():
    def _a(): ...
    def _b(): ...
    mcp = FakeMcp()
    _registry.register_tools(
        mcp,
        {"alpha": (_a, "A tool", _registry.READ_ONLY), "beta": (_b, "B tool", _registry.DESTRUCTIVE)},
    )
    assert [(call[1], call[2], call[3]) for call in mcp.calls] == [
        ("alpha", "A tool", _registry.READ_ONLY),
        ("beta", "B tool", _registry.DESTRUCTIVE),
    ]
    # Each entry is registered through a callable that still reaches the declared tool.
    assert [inspect.unwrap(call[0]) for call in mcp.calls] == [_a, _b]


def test_register_tools_preserves_insertion_order():
    def _f(): ...
    tools = {f"tool_{i}": (_f, f"desc {i}", _registry.READ_ONLY) for i in range(5)}
    mcp = FakeMcp()
    _registry.register_tools(mcp, tools)
    assert [c[1] for c in mcp.calls] == [f"tool_{i}" for i in range(5)]


def test_register_tools_forwards_the_classification_object_to_add_tool():
    classification = _registry.networked(_registry.ADDITIVE)

    def _f(): ...
    mcp = FakeMcp()
    _registry.register_tools(mcp, {"tool": (_f, "desc", classification)})
    assert mcp.calls[0][3] is classification


def test_presets_set_all_four_hints_explicitly():
    for preset in (_registry.READ_ONLY, _registry.ADDITIVE, _registry.OVERWRITE, _registry.DESTRUCTIVE):
        assert all(getattr(preset, field) is not None for field in (
            "read_only_hint",
            "destructive_hint",
            "idempotent_hint",
            "open_world_hint",
        ))
    assert _registry.READ_ONLY.read_only_hint is True
    assert _registry.ADDITIVE.destructive_hint is False
    assert _registry.OVERWRITE.destructive_hint is True
    assert _registry.DESTRUCTIVE.destructive_hint is True
    assert _registry.DESTRUCTIVE.read_only_hint is False
    assert _registry.DESTRUCTIVE.idempotent_hint is False


def test_networked_marks_only_open_world_and_keeps_the_rest():
    preset = _registry.networked(_registry.OVERWRITE)
    assert isinstance(preset, ToolAnnotations)
    assert preset.open_world_hint is True
    assert preset.read_only_hint is False
    assert preset.destructive_hint is True
    assert preset.idempotent_hint is True
    # The shared preset is not mutated in place.
    assert _registry.OVERWRITE.open_world_hint is False


def test_register_tools_publishes_the_shared_envelope_without_touching_the_tool_annotations():
    """S1/S3 + S2: the envelope is published by a registration-local callable, never in place."""

    def _f(path: str) -> CallToolResult: ...

    declared = dict(_f.__annotations__)
    mcp = FakeMcp()
    _registry.register_tools(mcp, {"tool": (_f, "desc", _registry.READ_ONLY)})

    fn = mcp.calls[0][0]
    # A new callable carries the schema; the declared function keeps what its module wrote.
    assert fn is not _f
    assert inspect.unwrap(fn) is _f
    assert _f.__annotations__ == declared == {"path": str, "return": CallToolResult}
    metadata = func_metadata(fn)
    assert metadata.output_model is _registry.ResultEnvelope
    assert metadata.output_schema == _registry.ResultEnvelope.model_json_schema()
    # Only the return is replaced: the argument schema still comes from the tool's signature.
    assert list(metadata.arg_model.model_fields) == ["path"]
    assert metadata.arg_model.model_fields["path"].annotation is str


def test_register_tools_is_idempotent_and_publishes_the_same_schema_twice():
    """S2: registering the same tool again publishes the same contract and mutates nothing."""

    def _f(path: str) -> CallToolResult: ...

    mcp = FakeMcp()
    _registry.register_tools(mcp, {"tool": (_f, "desc", _registry.READ_ONLY)})
    _registry.register_tools(mcp, {"tool": (_f, "desc", _registry.READ_ONLY)})

    first, second = (func_metadata(call[0]) for call in mcp.calls)
    assert second.output_schema == first.output_schema
    assert second.arg_model.model_json_schema() == first.arg_model.model_json_schema()
    assert _f.__annotations__ == {"path": str, "return": CallToolResult}


def test_register_tools_fails_loudly_when_a_callable_cannot_carry_the_envelope():
    """S2: a callable the registry cannot attach the result schema to is a registration error."""

    mcp = FakeMcp()
    # ``iter`` is callable but exposes no signature, so no outputSchema can be derived for it.
    with pytest.raises(ValueError, match=r"cannot publish the shared outputSchema for tool 'opaque'"):
        _registry.register_tools(mcp, {"opaque": (iter, "desc", _registry.READ_ONLY)})

    assert mcp.calls == []


def test_register_tools_keeps_the_injected_context_out_of_the_input_schema_and_forwards_it():
    """C1/S2 preserve: a gated tool that declares a ``Context`` parameter still gets it."""

    received: list[object] = []

    def _write(path: str, ctx: Context, confirm: bool = False) -> CallToolResult:
        received.append(ctx)
        return CallToolResult(content=[])

    mcp = FakeMcp()
    _registry.register_tools(mcp, {"writer": (_write, "desc", _registry.OVERWRITE)})

    registered = mcp.calls[0][0]
    assert find_context_parameter(registered) == "ctx"
    # The SDK skips the injected parameter, so ``ctx`` is absent from the input schema.
    assert list(func_metadata(registered, skip_names=["ctx"]).arg_model.model_fields) == ["path", "confirm"]
    sentinel = object()
    registered(path="C:/db.accdb", confirm=True, ctx=sentinel)
    assert received == [sentinel]
