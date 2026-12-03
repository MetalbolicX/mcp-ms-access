"""Spec S1-S7: every registered MCP tool publishes complete ``ToolAnnotations``.

These tests read the public surface (``build_server("full")`` + ``list_tools()``)
and never reach into tool internals, so they fail when a module stops registering
or when a classification drifts out of policy.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ms_access_mcp.mcp_tools import (
    analysis,
    automation,
    core,
    ddl,
    maintenance,
    migration,
    versioning,
)
from ms_access_mcp.server import build_server

_HINT_FIELDS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")
_WIRE_FIELDS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# S5 "network only": the closed set of tools that may reach another server.
_EXPECTED_OPEN_WORLD = frozenset({
    "create_linked_table",
    "refresh_linked_table",
    "upsert_linked_table",
    "upload_schema",
    "transfer_data",
})

# S6 name-consistency guard vocabulary.
_DESTRUCTIVE_TOKENS = frozenset({"delete", "drop", "remove", "unlink", "discard"})
_DESTRUCTIVE_EXPLICIT = frozenset({"execute_raw_sql", "execute_sql_script", "run_macro"})

_PROFILE_MODULES = (core, automation, maintenance, versioning, ddl, analysis, migration)


def _full_tools() -> dict[str, Any]:
    """Return every tool the "full" profile publishes, keyed by tool name."""
    server = build_server("full")
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


def _declared_tool_names() -> set[str]:
    """Return the tool names the profile modules declare in their registries."""
    names: set[str] = set()
    for module in _PROFILE_MODULES:
        names |= set(module._TOOLS)
        documentation_tools = getattr(module, "_DOCUMENTATION_TOOLS", None)
        if documentation_tools is not None:
            names |= set(documentation_tools)
    return names


def _annotation_value(tool: Any, field: str) -> bool | None:
    annotations = getattr(tool, "annotations", None)
    return None if annotations is None else getattr(annotations, field, None)


def _read_only_by_name(name: str) -> bool:
    tokens = set(name.split("_"))
    return bool(tokens & {"get", "list"}) or name.endswith("_exists") or name == "is_connected"


def _destructive_by_name(name: str) -> bool:
    return name in _DESTRUCTIVE_EXPLICIT or bool(set(name.split("_")) & _DESTRUCTIVE_TOKENS)


@pytest.fixture(scope="module")
def full_tools() -> dict[str, Any]:
    return _full_tools()


class TestAnnotationsPublished:
    """S1: annotations exist and every hint is set explicitly."""

    def test_every_tool_publishes_all_four_hints(self, full_tools):
        offenders = []
        for name, tool in full_tools.items():
            annotations = getattr(tool, "annotations", None)
            if annotations is None:
                offenders.append(f"{name} (annotations missing)")
                continue
            missing = [field for field in _HINT_FIELDS if getattr(annotations, field, None) is None]
            if missing:
                offenders.append(f"{name} ({', '.join(missing)} unset)")
        assert offenders == [], f"tools without a complete classification: {offenders}"

    def test_full_profile_matches_declared_registries(self, full_tools):
        """A module cannot silently stop registering tools in the "full" profile."""
        declared = _declared_tool_names()
        published = set(full_tools)
        assert published - declared == set(), (
            f"tools published but not declared in any registry: {sorted(published - declared)}"
        )
        assert declared - published == set(), (
            f"tools declared but not published in the full profile: {sorted(declared - published)}"
        )
        assert len(full_tools) == len(declared)


class TestNameConsistency:
    """S6: name vocabulary and classification agree."""

    def test_read_only_names_are_read_only(self, full_tools):
        offenders = [
            name
            for name, tool in full_tools.items()
            if _read_only_by_name(name) and _annotation_value(tool, "read_only_hint") is not True
        ]
        assert offenders == [], (
            "read-only name vocabulary classified as writable (read_only_hint != true): "
            f"{sorted(offenders)}"
        )

    def test_destructive_names_are_destructive(self, full_tools):
        offenders = []
        for name, tool in full_tools.items():
            if not _destructive_by_name(name):
                continue
            if _annotation_value(tool, "destructive_hint") is not True:
                offenders.append(f"{name} (destructive_hint != true)")
            elif _annotation_value(tool, "read_only_hint") is not False:
                offenders.append(f"{name} (read_only_hint != false)")
        assert offenders == [], f"destructive name vocabulary misclassified: {offenders}"


class TestOpenWorld:
    """S5: only tools reaching another server are open world."""

    def test_open_world_set_is_exactly_the_networked_tools(self, full_tools):
        actual = {
            name for name, tool in full_tools.items() if _annotation_value(tool, "open_world_hint") is True
        }
        assert actual == set(_EXPECTED_OPEN_WORLD), (
            f"unexpected open-world tools: {sorted(actual - _EXPECTED_OPEN_WORLD)}; "
            f"missing open-world tools: {sorted(_EXPECTED_OPEN_WORLD - actual)}"
        )


class TestWireContract:
    """S7: the serialized ``tools/list`` payload carries camelCase annotation keys."""

    def test_annotations_serialize_with_camel_case_keys(self, full_tools):
        offenders = []
        for name, tool in full_tools.items():
            payload = tool.model_dump(by_alias=True, exclude_none=True)
            annotations = payload.get("annotations")
            if not isinstance(annotations, dict):
                offenders.append(f"{name} (annotations not serialized)")
                continue
            missing = [field for field in _WIRE_FIELDS if field not in annotations]
            if missing:
                offenders.append(f"{name} ({', '.join(missing)} missing)")
            stale = [field for field in _HINT_FIELDS if field in annotations]
            if stale:
                offenders.append(f"{name} (snake_case keys leaked: {', '.join(stale)})")
        assert offenders == [], f"wire annotation contract broken: {offenders}"
