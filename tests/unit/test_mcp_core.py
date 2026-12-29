"""Tests for mcp_tools/core.py — verbatim tool names, is_error mapping, execute_raw_sql gate."""

from __future__ import annotations

import json

from mcp.types import TextContent

from ms_access_mcp.mcp_tools.core import (
    _TOOLS,
    to_mcp_result,
)


def _text(result) -> str:
    """Extract the single TextContent text from a CallToolResult.content list."""
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


class TestToMcpResult:
    """Adapter: result dict -> CallToolResult with proper is_error."""

    def test_success_false_becomes_is_error_true(self):
        """{success: false, error} → CallToolResult(is_error=True, text=json)."""
        result = {"success": False, "error": "connection failed"}
        out = to_mcp_result(result)
        assert out.is_error is True
        assert len(out.content) == 1
        parsed = json.loads(_text(out))
        assert parsed["success"] is False
        assert parsed["error"] == "connection failed"

    def test_success_true_becomes_is_error_false(self):
        """{success: true, ...} → CallToolResult(is_error=False, text=json)."""
        result = {"success": True, "data": ["tbl1", "tbl2"], "rowcount": 2}
        out = to_mcp_result(result)
        assert out.is_error is False
        assert len(out.content) == 1
        parsed = json.loads(_text(out))
        assert parsed["success"] is True
        assert parsed["data"] == ["tbl1", "tbl2"]

    def test_missing_success_key_defaults_to_not_error(self):
        """Result without 'success' key treated as success."""
        result = {"data": [1, 2, 3]}
        out = to_mcp_result(result)
        assert out.is_error is False

    def test_explicit_success_false_is_error(self):
        """Explicit success: False is always is_error."""
        result = {"success": False, "error": "explicit false"}
        out = to_mcp_result(result)
        assert out.is_error is True

    def test_dataclass_data_is_serialized_as_plain_json(self):
        from ms_access_mcp.models import FieldInfo, TableInfo

        envelope = {
            "success": True,
            "data": [TableInfo(name="MSysObjects", fields=[FieldInfo(name="Id", type="Long Integer")])],
            "rowcount": 1,
        }
        out = to_mcp_result(envelope)
        parsed = json.loads(_text(out))
        assert out.is_error is False
        assert parsed["data"][0]["name"] == "MSysObjects"
        assert parsed["data"][0]["fields"][0]["name"] == "Id"
        assert out.structured_content == parsed

    def test_datetime_and_date_data_become_iso_text(self):
        from datetime import date, datetime

        envelope = {
            "success": True,
            "data": {
                "started_at": datetime(2024, 1, 2, 3, 4, 5),
                "day": date(2024, 1, 2),
            },
            "rowcount": 1,
        }
        out = to_mcp_result(envelope)
        parsed = json.loads(_text(out))
        assert parsed["data"] == {
            "started_at": "2024-01-02T03:04:05",
            "day": "2024-01-02",
        }
        assert out.structured_content == parsed

    def test_pydantic_schema_is_serialized_and_revalidates_unchanged(self):
        from ms_access_mcp.models import ColumnSchema, TableSchema
        from ms_access_mcp.models.migration import ExtractedSchema

        schema = ExtractedSchema(
            source="test.accdb",
            tables=[
                TableSchema(
                    name="Shippers",
                    columns=[ColumnSchema(name="ShipperID", source_type="Long Integer")],
                    primary_key=["ShipperID"],
                    foreign_keys=[],
                    indexes=[],
                )
            ],
        )
        out = to_mcp_result({"success": True, "data": schema, "rowcount": 0})
        parsed = json.loads(_text(out))
        data = parsed["data"]
        assert data["source"] == "test.accdb"
        assert data["tables"][0]["name"] == "Shippers"
        assert isinstance(data["extracted_at"], str)
        assert ExtractedSchema.model_validate(data).source == "test.accdb"
        assert out.structured_content == parsed


class TestToolNames:
    """All verbatim oracle names are present."""

    EXPECTED_TOOLS = {
        "connect_access",
        "disconnect_access",
        "list_connections",
        "get_tables",
        "get_table_schema",
        "get_indexes",
        "get_relationships",
        "get_queries",
        "create_query",
        "set_query_sql",
        "delete_query",
        "save_query",
        "query_data",
        "insert_data",
        "update_data",
        "delete_data",
        "execute_raw_sql",
        "export_data",
        "get_database_statistics",
        "get_system_tables",
        "get_linked_tables",
    }

    def test_all_verbatim_names_registered(self):
        """Every verbatim oracle name appears in _TOOLS."""
        registered = set(_TOOLS.keys())
        missing = self.EXPECTED_TOOLS - registered
        assert len(missing) == 0, f"Missing tools: {missing}"

    def test_no_extra_tools_registered(self):
        """Only verbatim oracle names are registered."""
        registered = set(_TOOLS.keys())
        extra = registered - self.EXPECTED_TOOLS
        assert len(extra) == 0, f"Extra tools: {extra}"

    def test_tool_count(self):
        """Core profile should have exactly 21 tools."""
        assert len(_TOOLS) == 21


class TestExecuteRawSqlGate:
    """execute_raw_sql requires confirm=True and write policy."""

    def test_execute_raw_sql_gate_returns_error_without_confirm(self):
        """execute_raw_sql without confirm returns CallToolResult(is_error=True)."""
        from ms_access_mcp.mcp_tools.core import execute_raw_sql

        result = execute_raw_sql("", sql="SELECT 1", confirm=False)
        assert result.is_error is True
        content = json.loads(_text(result))
        assert content["success"] is False
        assert "confirm=True" in content["error"]

    def test_execute_raw_sql_describes_write_policy_in_error(self):
        """execute_raw_sql error message mentions write policy."""
        from ms_access_mcp.mcp_tools.core import execute_raw_sql

        result = execute_raw_sql("", sql="SELECT 1", confirm=False)
        content = json.loads(_text(result))
        assert "write policy" in content["error"].lower()

    def test_execute_raw_sql_routes_through_action_facade(self, monkeypatch):
        """execute_raw_sql uses action SQL, not the SELECT-oriented query method."""
        from ms_access_mcp.errors import Ok
        from ms_access_mcp.mcp_tools import core

        calls = []

        class FakeUseCase:
            readonly = False

            def __init__(self, **kwargs):
                pass

            def open_database(self, path):
                return Ok()

            def execute_action_sql(self, sql, confirm=False):
                calls.append(("action", sql, confirm))
                return Ok(rowcount=3)

            def query_data(self, sql):
                calls.append(("query", sql))
                return Ok(rowcount=0)

            def close_database(self):
                pass

        monkeypatch.setattr(core, "DatabaseUseCases", FakeUseCase)
        monkeypatch.setattr(core, "allowed_dirs_from_env", lambda: [])

        result = core.execute_raw_sql("db.accdb", "DELETE FROM T", confirm=True)

        assert result.is_error is False
        assert calls == [("action", "DELETE FROM T", True)]


def test_new_db_session_is_retained_by_registry_until_teardown(monkeypatch):
    import gc

    from ms_access_mcp.mcp_tools import core
    from ms_access_mcp.mcp_tools._session_registry import registry

    class FakeUseCase:
        closed = False

        def __init__(self, **kwargs):
            pass

        def close_database(self):
            self.closed = True
            closed.append(self.closed)

    closed = []
    registry.close_all()
    monkeypatch.setattr(core, "DatabaseUseCases", FakeUseCase)
    monkeypatch.setattr(core, "allowed_dirs_from_env", lambda: [])

    session = core._new_db()
    del session
    gc.collect()
    registry.close_all()

    assert closed == [True]


def test_disconnect_access_closes_tracked_sessions():
    from ms_access_mcp.mcp_tools._session_registry import registry
    from ms_access_mcp.mcp_tools.core import disconnect_access

    class FakeUseCase:
        closed = False

        def close_database(self):
            self.closed = True

    use_case = FakeUseCase()
    registry.track(use_case)

    result = disconnect_access()

    assert result.is_error is False
    assert use_case.closed
