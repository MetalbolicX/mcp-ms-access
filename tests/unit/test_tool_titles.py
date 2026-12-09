"""S3: every registered tool and prompt publishes a title derived from its name.

The rule is fixed and has no per-tool override table: split the name on ``_``,
capitalize each word, and uppercase every word in the acronym set. The acronym
set is the initialisms the 131 registered names actually contain — ``sql``,
``vba``, ``ddl``, ``er`` and ``cli``. ``dev`` is a clipping, not an initialism,
so ``maintenance_dev_copy_status`` reads "Maintenance Dev Copy Status".
"""

from __future__ import annotations

import asyncio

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
from ms_access_mcp.mcp_tools._registry import derive_title
from ms_access_mcp.profiles import PROFILES
from ms_access_mcp.server import build_server

# The acronym set, restated here so the test states the rule independently of the
# implementation: uppercase these words, capitalize every other word.
ACRONYMS = frozenset({"SQL", "VBA", "DDL", "ER", "CLI"})

_PROFILE_MODULES = (core, automation, maintenance, versioning, ddl, analysis, migration)

# S3 examples that name a registered tool, asserted against the published listing.
SPEC_EXAMPLES = {
    "execute_raw_sql": "Execute Raw SQL",
    "versioning_export_schema_ddl": "Versioning Export Schema DDL",
}

# Every name in the 131 that carries an acronym-set word, so the set itself is covered.
ACRONYM_NAMES = {
    "set_query_sql": "Set Query SQL",
    "execute_sql_script": "Execute SQL Script",
    "generate_sql": "Generate SQL",
    "get_vba_projects": "Get VBA Projects",
    "set_vba_code": "Set VBA Code",
    "add_vba_procedure": "Add VBA Procedure",
    "compile_vba": "Compile VBA",
    "vba_list_procedures": "VBA List Procedures",
    "get_er_diagram": "Get ER Diagram",
    "maintenance_repair_with_access_cli": "Maintenance Repair With Access CLI",
    "maintenance_dev_copy_status": "Maintenance Dev Copy Status",
}


def _expected_title(name: str) -> str:
    """Return the S3 title for *name*, applying the rule from scratch."""
    return " ".join(word.upper() if word.upper() in ACRONYMS else word.capitalize() for word in name.split("_"))


def _titles(profile: str) -> dict[str, str | None]:
    return {tool.name: tool.title for tool in asyncio.run(build_server(profile).list_tools())}


def _declared_tool_names() -> set[str]:
    names: set[str] = set()
    for module in _PROFILE_MODULES:
        names |= set(module._TOOLS)
        documentation_tools = getattr(module, "_DOCUMENTATION_TOOLS", None)
        if documentation_tools is not None:
            names |= set(documentation_tools)
    return names


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_tool_in_every_profile_has_a_derived_title(profile):
    """No tool may publish a missing title or a title the rule would not produce."""
    titles = _titles(profile)

    assert titles, f"profile {profile!r} published no tools"
    assert [name for name, title in titles.items() if title != _expected_title(name)] == []


@pytest.mark.parametrize(("name", "expected"), sorted({**SPEC_EXAMPLES, **ACRONYM_NAMES}.items()))
def test_published_titles_match_the_rule(name, expected):
    """Every acronym-carrying name and the two registered S3 examples resolve as specified."""
    titles = _titles("full")

    assert name in titles
    assert titles[name] == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    sorted(
        {
            "execute_raw_sql": "Execute Raw SQL",
            "versioning_export_schema_ddl": "Versioning Export Schema DDL",
            "list_tables": "List Tables",
        }.items()
    ),
)
def test_spec_examples_resolve_through_the_rule(name, expected):
    """All three S3 examples resolve through the shipped rule, registered tool or not."""
    assert derive_title(name) == expected


def test_tool_names_are_unchanged():
    """Titles are additive: the published names are exactly the declared 131."""
    published = set(_titles("full"))

    assert published == _declared_tool_names()
    assert len(published) == 131


def test_prompts_are_titled_by_the_same_rule():
    """The 5 profile-independent prompts get titles without changing their names."""
    prompts = asyncio.run(build_server("core").list_prompts())

    assert [prompt.name for prompt in prompts] == [
        "analyze_database",
        "develop_new_database",
        "migrate_database",
        "document_database",
        "generate_er_documentation",
    ]
    assert {prompt.name: prompt.title for prompt in prompts} == {
        name: _expected_title(name) for name in (prompt.name for prompt in prompts)
    }
    assert "Generate ER Documentation" in {prompt.title for prompt in prompts}
