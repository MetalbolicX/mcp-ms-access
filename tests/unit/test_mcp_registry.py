"""Unit tests for the shared MCP tool-registration helper."""

from mcp.server.mcpserver.utilities.func_metadata import func_metadata
from mcp.types import ToolAnnotations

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
    assert mcp.calls == [
        (_a, "alpha", "A tool", _registry.READ_ONLY),
        (_b, "beta", "B tool", _registry.DESTRUCTIVE),
    ]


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


def test_register_tools_attaches_the_shared_result_envelope():
    """S1/S3: registration publishes ``ResultEnvelope`` once, without replacing the callable."""

    def _f(): ...

    mcp = FakeMcp()
    _registry.register_tools(mcp, {"tool": (_f, "desc", _registry.READ_ONLY)})

    fn = mcp.calls[0][0]
    # The same callable is registered: argument schemas keep coming from its own signature.
    assert fn is _f
    assert fn.__annotations__["return"] is _registry.ENVELOPE_RETURN
    metadata = func_metadata(fn)
    assert metadata.output_model is _registry.ResultEnvelope
    assert metadata.output_schema == _registry.ResultEnvelope.model_json_schema()
    # Idempotent: a second registration leaves the annotation exactly as it was.
    _registry.register_tools(mcp, {"tool": (_f, "desc", _registry.READ_ONLY)})
    assert fn.__annotations__["return"] is _registry.ENVELOPE_RETURN
