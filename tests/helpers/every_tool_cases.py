"""The one case table for calling every ``full``-profile tool through the MCP server.

``CASES`` maps every registered tool name to the arguments it is called with and the
expected outcome.  Path and result references are resolved by the integration test at
run time so this module stays importable without Windows, Access, or a database.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "CASES",
    "Case",
    "PathRef",
    "ResultRef",
    "resolve_arguments",
]


@dataclass(frozen=True)
class PathRef:
    """A scratch path created by the integration test under its ``tmp_path``."""

    name: str


@dataclass(frozen=True)
class ResultRef:
    """A value read from an earlier tool's structured result."""

    tool: str
    parts: tuple[str, ...] = ()
    default: Any = None


@dataclass(frozen=True)
class Case:
    """Arguments and expected outcome for one tool call."""

    arguments: dict[str, Any] | Callable[[Any], dict[str, Any]]
    check: Callable[[Any, dict[str, Any]], None] | None = None
    expect_error: str | None = None
    refusal_reason: str | None = None
    xfail_reason: str | None = None
    timeout: float = 60.0
    extra: dict[str, Any] = field(default_factory=dict)


def _resolve(value: Any, ctx: Any) -> Any:
    if isinstance(value, PathRef):
        return str(ctx.paths[value.name])
    if isinstance(value, ResultRef):
        current: Any = ctx.results.get(value.tool)
        for part in value.parts:
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                current = None
                break
        if current is None:
            return value.default
        return current
    if isinstance(value, dict):
        return {key: _resolve(item, ctx) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, ctx) for item in value]
    if isinstance(value, tuple):
        return tuple(_resolve(item, ctx) for item in value)
    return value


def resolve_arguments(case: Case, ctx: Any) -> dict[str, Any]:
    """Return the case arguments with all references resolved against *ctx*."""
    raw = case.arguments(ctx) if callable(case.arguments) else case.arguments
    resolved = _resolve(raw, ctx)
    assert isinstance(resolved, dict)
    return resolved


# ---------------------------------------------------------------------------
# Cheap result / effect checks shared by many cases
# ---------------------------------------------------------------------------


def _data_list_has(key: str, value: Any) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        data = result.get("data")
        assert isinstance(data, list), data
        values = [
            item.get(key) if isinstance(item, dict) else item
            for item in data
        ]
        assert value in values, values

    return check


def _file_exists(path_name: str) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        path = ctx.paths[path_name]
        assert path.is_file(), f"expected file was not created: {path}"
        assert path.stat().st_size > 0, f"expected non-empty file: {path}"

    return check


def _check_tables(ctx: Any, result: dict[str, Any]) -> None:
    names = [item["name"] for item in result["data"]]
    assert {"Orders", "Customers", "Shippers"} <= set(names), names


def _check_table_schema(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["name"] == "Orders", data
    field_names = [item["name"] for item in data["fields"]]
    assert "OrderID" in field_names, field_names


def _check_indexes(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert any(item.get("is_primary") for item in data), data


def _check_relationships(ctx: Any, result: dict[str, Any]) -> None:
    names = [item["name"] for item in result["data"]]
    assert "CustomersOrders" in names, names


def _check_queries_created(ctx: Any, result: dict[str, Any]) -> None:
    names = [item["name"] for item in result["data"]]
    assert "McpTestQuery" in names and "McpSavedQuery" in names, names


def _tool_success_data(ctx: Any, tool: str, arguments: dict[str, Any]) -> Any:
    result = ctx.runner.call_tool(tool, arguments, 60.0)
    payload = result.structured_content
    assert isinstance(payload, dict) and payload.get("success") is True, (tool, payload)
    return payload["data"]


def _check_query_exists(name: str, sql_part: str) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        queries = _tool_success_data(ctx, "get_queries", {"path": str(ctx.paths["main"])})
        by_name = {item["name"]: item["sql"] for item in queries}
        assert name in by_name, by_name
        assert sql_part in by_name[name], by_name[name]

    return check


def _check_table_primary_key(table: str, columns: list[str]) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        indexes = _tool_success_data(
            ctx, "get_indexes", {"path": str(ctx.paths["main"]), "table": table}
        )
        primary = [item["columns"] for item in indexes if item.get("is_primary")]
        assert primary == [columns], primary

    return check


def _check_relationship_exists(name: str) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        relationships = _tool_success_data(
            ctx, "get_relationships", {"path": str(ctx.paths["main"])}
        )
        assert name in [item["name"] for item in relationships], relationships

    return check


def _check_system_tables(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert isinstance(data, list) and data, data
    assert all(isinstance(item, dict) for item in data), data
    names = [item.get("name", "") for item in data]
    assert any(name.startswith("MSys") for name in names), names


def _check_extract_schema(ctx: Any, result: dict[str, Any]) -> None:
    from datetime import datetime

    data = result["data"]
    assert data["source"] == str(ctx.paths["main"]), data
    assert isinstance(data["tables"], list) and data["tables"], data
    assert isinstance(data["extracted_at"], str), data
    datetime.fromisoformat(data["extracted_at"])


def _check_count_rows(ctx: Any, result: dict[str, Any]) -> None:
    assert result["data"] == [{"n": 6}], result


def _check_statistics(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["success"] is True, data
    assert data["objects"]["tables"] >= 8, data


def _check_empty_dict(ctx: Any, result: dict[str, Any]) -> None:
    # DAO/ODBC database-property reads are the unimplemented stub in
    # backends/db_operations.py:13 and return an empty mapping.
    assert result["data"] == {}, result


def _check_object_metadata(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["name"] == "Orders" and data["type"] == "table", data


def _check_is_connected(ctx: Any, result: dict[str, Any]) -> None:
    assert result["data"] is True, result


def _check_linked_tables(ctx: Any, result: dict[str, Any]) -> None:
    names = [item["name"] for item in result["data"]]
    assert "pets" in names, names


def _check_er_diagram(ctx: Any, result: dict[str, Any]) -> None:
    assert result["node_count"] >= 8, result
    assert result["edge_count"] >= 3, result


def _check_generate_sql(ctx: Any, result: dict[str, Any]) -> None:
    path = ctx.paths["schema_sql"]
    assert path.is_file() and path.stat().st_size > 0, path
    assert "CREATE TABLE" in path.read_text(encoding="utf-8").upper()


def _check_documentation_inspect(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["schema"] == "access.documentation.evidence/1", data.get("schema")
    assert data["data"]["tables"], data


def _check_documentation_render(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["schema"] == "access.documentation.report/1", data.get("schema")
    assert "#" in data["markdown"]


def _check_upload_schema(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert "Shippers" in data["tables_created"], data


def _check_transfer_data(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["success"] is True and data["job_id"], data


def _check_migration_status(ctx: Any, result: dict[str, Any]) -> None:
    from datetime import datetime

    data = result["data"]
    expected_id = ctx.results["transfer_data"]["data"]["job_id"]
    assert data["id"] == expected_id, data
    assert data["status"] == "completed", data
    for key in ("started_at", "completed_at"):
        assert isinstance(data[key], str), data
        datetime.fromisoformat(data[key])


def _check_backup(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert ctx_path_exists(data["backup_path"]), data
    assert ctx_path_exists(data["manifest_path"]), data


def ctx_path_exists(value: str) -> bool:
    from pathlib import Path

    return Path(value).is_file()


def _check_dev_copy_status_inactive(ctx: Any, result: dict[str, Any]) -> None:
    assert result["data"] == {"active": False}, result


def _check_dev_copy_create(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["production_path"] == str(ctx.paths["main"]), data
    assert ctx_path_exists(data["dev_path"]), data


def _check_dev_copy_discard(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["dev_path"], data
    assert not ctx_path_exists(data["dev_path"]), data


def _check_dev_copy_deploy(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["target"] == str(ctx.paths["deploy_target"]), data
    assert ctx.paths["deploy_target"].read_bytes() == ctx.paths["deploy_source"].read_bytes()


def _check_diagnose(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert isinstance(data, list) and data, data
    names = [item["name"] for item in data]
    assert "trusted_location" in names, names


def _check_trusted_list(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["office_version"] == "16.0", data
    assert any(loc["key"] == "Location0" for loc in data["locations"]), data


def _check_trusted_check(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["is_trusted"] is True, data


def _check_salvage(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["total_tables"] >= 8, data
    assert ctx_path_exists(data["renamed_path"]), data
    assert ctx_path_exists(data["new_path"]), data


def _check_compact_repair(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    path = ctx.paths["compact"]
    assert data["path"] == str(path), data
    assert data["mode"] == "compact", data
    assert data["output_path"] is None, data
    stats = data["stats"]
    assert isinstance(stats, dict), data
    assert 0 < stats["compacted_size"] <= path.stat().st_size < stats["original_size"], stats
    tables = _tool_success_data(ctx, "get_tables", {"path": str(path)})
    assert {"Orders", "Customers"} <= {item["name"] for item in tables}, tables
    rows = _tool_success_data(
        ctx,
        "query_data",
        {"path": str(path), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
    )
    assert rows == [{"n": 6}], rows


def _check_repair_access_cli(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    target = Path(data["target_path"])
    assert isinstance(data["target_path"], str), data
    assert target.is_file() and target.stat().st_size > 0, data
    assert target != ctx.paths["repair_cli"], data
    tables = _tool_success_data(ctx, "get_tables", {"path": str(target)})
    assert {"Orders", "Customers"} <= {item["name"] for item in tables}, tables


def _check_create_db(ctx: Any, result: dict[str, Any]) -> None:
    assert ctx_path_exists(str(ctx.paths["create_db"])), ctx.paths["create_db"]


def _check_convert_legacy(ctx: Any, result: dict[str, Any]) -> None:
    assert ctx_path_exists(str(ctx.paths["jet3_out"])), ctx.paths["jet3_out"]


def _check_true_data(ctx: Any, result: dict[str, Any]) -> None:
    assert result["data"] is True, result


def _check_text_nonempty(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert isinstance(data.get("text"), str) and data["text"].strip(), data


def _check_export_object_query(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert isinstance(data.get("data"), str) and data["data"].strip(), data
    assert ctx_path_exists(data["output_path"]), data


def _check_export_all(ctx: Any, result: dict[str, Any]) -> None:
    exported = result["data"]["exported"]
    assert "McpForm" in exported["forms"], exported
    assert "McpReport" in exported["reports"], exported
    assert "McpMacro" in exported["macros"], exported
    assert "McpSavedQuery" in exported["queries"], exported
    assert any(name.startswith("McpModule") for name in exported["modules"]), exported


def _check_schema_ddl(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["tables_exported"] >= 8, data
    from pathlib import Path

    tables_path = Path(data["ddl_tables"])
    rels_path = Path(data["ddl_relationships"])
    assert tables_path.is_file(), data["ddl_tables"]
    assert rels_path.is_file(), data["ddl_relationships"]
    assert "CREATE TABLE" in tables_path.read_text(encoding="utf-8").upper()


def _check_nested_text_contains(needle: str) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        assert needle in str(result.get("data", "")), result

    return check


def _check_contains_key(key: str) -> Callable[[Any, dict[str, Any]], None]:
    def check(ctx: Any, result: dict[str, Any]) -> None:
        data = result.get("data")
        assert isinstance(data, dict) and key in data, data

    return check


def _check_nonempty_dict(ctx: Any, result: dict[str, Any]) -> None:
    data = result.get("data")
    assert isinstance(data, dict) and data, data


def _check_nonempty_list(ctx: Any, result: dict[str, Any]) -> None:
    data = result.get("data")
    assert isinstance(data, list) and data, data


def _check_macro_properties(ctx: Any, result: dict[str, Any]) -> None:
    assert isinstance(result.get("data"), dict), result


def _check_event_procedures(ctx: Any, result: dict[str, Any]) -> None:
    items = result["data"]
    names = [item.get("procedure_name") for item in items]
    assert "cmdTest_Click" in names, items


def _check_procedures(ctx: Any, result: dict[str, Any]) -> None:
    items = result["data"]
    names = [item.get("name") for item in items]
    assert "McpBye" in names, items


def _check_get_procedure(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data.get("name") == "McpBye", data
    assert "McpBye" in data.get("code", ""), data


def _check_import_all(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert "McpForm" in data["imported"]["forms"], data
    assert not data.get("errors"), data


def _check_sql_script(ctx: Any, result: dict[str, Any]) -> None:
    data = result["data"]
    assert data["success"] is True and data["statements"] >= 1, data
    assert not data.get("errors"), data


def _check_nonempty_string(ctx: Any, result: dict[str, Any]) -> None:
    data = result.get("data")
    assert isinstance(data, str) and data.strip(), data


def _migration_schema(ctx: Any) -> dict[str, Any]:
    return {
        "source": str(ctx.paths["main"]),
        "version": "1.0",
        "extracted_at": "2024-01-01T00:00:00",
        "tables": [
            {
                "name": "Shippers",
                "columns": [
                    {
                        "name": "ShipperID",
                        "source_type": "Long Integer",
                        "max_length": None,
                        "allow_null": True,
                        "is_autoincrement": False,
                        "default_value": None,
                    },
                    {
                        "name": "CompanyName",
                        "source_type": "Text",
                        "max_length": 40,
                        "allow_null": True,
                        "is_autoincrement": False,
                        "default_value": None,
                    },
                    {
                        "name": "Phone",
                        "source_type": "Text",
                        "max_length": 24,
                        "allow_null": True,
                        "is_autoincrement": False,
                        "default_value": None,
                    },
                ],
                "primary_key": ["ShipperID"],
                "foreign_keys": [],
                "indexes": [],
            }
        ],
        "relationships": [],
        "unknown_metadata": {
            "primary_keys": False,
            "foreign_keys": False,
            "defaults": False,
            "indexes": False,
            "autoincrement": False,
        },
    }


def _minimal_evidence(source: str) -> dict[str, Any]:
    return {
        "schema": "access.documentation.evidence/1",
        "run": {
            "run_id": "test-run",
            "extractor_version": "1",
            "scope": {"tables": [], "queries": []},
        },
        "source": {
            "path": source,
            "format": "accdb",
            "backend_identity": "dao",
            "acquisition_mode": "copy",
            "consistency_marker": "none",
        },
        "coverage": {
            "tables": {"inspected": [], "excluded": {}, "unsupported": {}, "failed": {}},
            "queries": {"inspected": [], "excluded": {}, "unsupported": {}, "failed": {}},
            "relationships": {"inspected": [], "excluded": {}, "unsupported": {}, "failed": {}},
        },
        "warnings": [],
        "data": {"status": "complete", "tables": [], "relationships": [], "queries": []},
    }


def _minimal_report() -> dict[str, Any]:
    markdown = "# Test Report\n"
    return {
        "schema": "access.documentation.report/1",
        "kind": "database",
        "markdown": markdown,
        "status": "complete",
        "coverage": {"tables": {}, "queries": {}, "relationships": {}},
        "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
    }


def _documentation_render_args(ctx: Any) -> dict[str, Any]:
    inspected = ctx.results.get("documentation_inspect", {})
    evidence = inspected.get("data") if inspected.get("success") else None
    if not isinstance(evidence, dict) or evidence.get("schema") != "access.documentation.evidence/1":
        evidence = _minimal_evidence(str(ctx.paths["main"]))
    return {"evidence": evidence, "kind": "database"}


def _documentation_save_args(ctx: Any) -> dict[str, Any]:
    rendered = ctx.results.get("documentation_render", {})
    report = rendered.get("data") if rendered.get("success") else None
    if not isinstance(report, dict) or report.get("schema") != "access.documentation.report/1":
        report = _minimal_report()
    return {
        "report": report,
        "output_path": str(ctx.paths["documentation_out"]),
        "confirm": True,
    }


def _import_report_args(ctx: Any) -> dict[str, Any]:
    exported = ctx.results.get("export_report_to_text", {})
    text = exported.get("data", {}).get("text") if exported.get("success") else None
    if not isinstance(text, str) or not text.strip():
        # Prepare a genuinely valid report export through the connected adapter so the
        # import tool is tested with valid report text even when export_report_to_text is
        # broken (acMacro=4 instead of acReport=3).
        text = ctx.report_text("McpReport")
    return {
        "path": str(ctx.paths["main"]),
        "params": {"name": "McpReportImported", "text": text},
        "confirm": True,
    }


def _upload_schema_args(ctx: Any) -> dict[str, Any]:
    return {
        "path": str(ctx.paths["main"]),
        "params": {
            "target_type": "sqlite",
            "connection_string": str(ctx.paths["sqlite_target"]),
            "schema_json": _migration_schema(ctx),
        },
        "confirm": True,
    }


def _transfer_data_args(ctx: Any) -> dict[str, Any]:
    return {
        "path": str(ctx.paths["main"]),
        "params": {
            "target_type": "sqlite",
            "connection_string": str(ctx.paths["sqlite_target"]),
            "schema_json": _migration_schema(ctx),
        },
        "confirm": True,
    }


def _linked_args(name: str, *, connect: bool) -> Callable[[Any], dict[str, Any]]:
    def build(ctx: Any) -> dict[str, Any]:
        params: dict[str, Any] = {"name": "pets"}
        if connect:
            params["source_table"] = "pets"
            params["connect_string"] = ctx.sqlite_link_connect
        return {"path": str(ctx.paths["main"]), "params": params, "confirm": True}

    return build


def _form_text_import_args(ctx: Any) -> dict[str, Any]:
    return {
        "path": str(ctx.paths["main"]),
        "params": {
            "name": "McpFormImported",
            "text": ResultRef("export_form_to_text", ("data", "text"), default=""),
        },
        "confirm": True,
    }


def _versioning_export_object_args(ctx: Any) -> dict[str, Any]:
    return {
        "path": str(ctx.paths["main"]),
        "kind": "query",
        "name": "McpSavedQuery",
        "out_dir": str(ctx.paths["export_object_dir"]),
    }


# ---------------------------------------------------------------------------
# The table: every tool of the full profile, in dependency order.
# ---------------------------------------------------------------------------

CASES: dict[str, Case] = {
    # --- core / data / DDL (DAO, no Access.Application process) -----------
    "connect_access": Case({"path": PathRef("main")}),
    "list_connections": Case({}),
    "disconnect_access": Case({}),
    "get_tables": Case({"path": PathRef("main")}, check=_check_tables),
    "get_table_schema": Case(
        {"path": PathRef("main"), "table": "Orders"}, check=_check_table_schema
    ),
    "get_indexes": Case(
        {"path": PathRef("main"), "table": "Orders"}, check=_check_indexes
    ),
    "get_relationships": Case({"path": PathRef("main")}, check=_check_relationships),
    "create_query": Case(
        {
            "path": PathRef("main"),
            "name": "McpTestQuery",
            "sql": "SELECT [CustomerID] FROM [Customers]",
            "confirm": True,
        },
        check=_check_query_exists("McpTestQuery", "CustomerID"),
    ),
    "save_query": Case(
        {
            "path": PathRef("main"),
            "name": "McpSavedQuery",
            "sql": "SELECT * FROM [Orders]",
            "confirm": True,
        },
        check=_check_query_exists("McpSavedQuery", "Orders"),
    ),
    "get_queries": Case({"path": PathRef("main")}, check=_check_queries_created),
    "set_query_sql": Case(
        {
            "path": PathRef("main"),
            "name": "McpTestQuery",
            "sql": "SELECT [CompanyName] FROM [Customers]",
            "confirm": True,
        }
    ),
    "delete_query": Case(
        {"path": PathRef("main"), "name": "McpTestQuery", "confirm": True}
    ),
    "query_data": Case(
        {"path": PathRef("main"), "sql": "SELECT COUNT(*) AS n FROM [Orders]"},
        check=_check_count_rows,
    ),
    "create_table": Case(
        {
            "path": PathRef("main"),
            "params": {
                "table": "McpTestTable",
                "columns": [
                    {"name": "id", "type": "Long Integer", "primary_key": True},
                    {"name": "name", "type": "Text", "size": 255},
                ],
            },
            "confirm": True,
        },
        check=_check_table_primary_key("McpTestTable", ["id"]),
    ),
    "alter_table": Case(
        {
            "path": PathRef("main"),
            "params": {
                "table": "McpTestTable",
                "action": "add",
                "column": "note",
                "type": "Text",
            },
            "confirm": True,
        }
    ),
    "create_index": Case(
        {
            "path": PathRef("main"),
            "params": {
                "table": "McpTestTable",
                "index": "IX_McpTestName",
                "columns": ["name"],
            },
            "confirm": True,
        }
    ),
    "drop_index": Case(
        {
            "path": PathRef("main"),
            "params": {"table": "McpTestTable", "index": "IX_McpTestName"},
            "confirm": True,
        }
    ),
    "insert_data": Case(
        {
            "path": PathRef("main"),
            "table": "McpTestTable",
            "data": {"id": 1, "name": "alpha"},
            "confirm": True,
        }
    ),
    "update_data": Case(
        {
            "path": PathRef("main"),
            "table": "McpTestTable",
            "data": {"name": "beta"},
            "where": "id = 1",
            "confirm": True,
        }
    ),
    "delete_data": Case(
        {
            "path": PathRef("main"),
            "table": "McpTestTable",
            "where": "id = 1",
            "confirm": True,
        }
    ),
    "execute_sql_script": Case(
        {
            "path": PathRef("main"),
            "params": {
                "sql": (
                    "CREATE TABLE [McpChildTable] ([id] INTEGER, "
                    "[parent_id] INTEGER);"
                )
            },
            "confirm": True,
        },
        check=_check_sql_script,
    ),
    "create_relationship": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpTestRel",
                "source_table": "McpTestTable",
                "source_column": "id",
                "dest_table": "McpChildTable",
                "dest_column": "parent_id",
            },
            "confirm": True,
        },
        check=_check_relationship_exists("McpTestRel"),
    ),
    "delete_relationship": Case(
        {"path": PathRef("main"), "params": {"name": "CustomersOrders"}, "confirm": True}
    ),
    "execute_raw_sql": Case(
        {
            "path": PathRef("main"),
            "sql": "INSERT INTO [McpTestTable] ([id], [name]) VALUES (2, 'raw')",
            "confirm": True,
        }
    ),
    "delete_table": Case(
        {
            "path": PathRef("main"),
            "params": {"table": "McpTestTable"},
            "confirm": True,
        }
    ),
    "export_data": Case(
        {
            "path": PathRef("main"),
            "source": "Orders",
            "out": PathRef("export_csv"),
            "format": "csv",
        },
        check=_file_exists("export_csv"),
    ),
    "get_database_statistics": Case(
        {"path": PathRef("main")}, check=_check_statistics
    ),
    "get_system_tables": Case(
        {"path": PathRef("main")},
        check=_check_system_tables,
    ),
    "get_database_properties": Case(
        {"path": PathRef("main")},
        check=_check_empty_dict,
    ),
    "set_database_property": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpTestProperty", "value": "test"},
            "confirm": True,
        },
        expect_error="Database property write is not supported by this backend",
        refusal_reason=(
            "DAO database-property writes are the deliberate honest-refusal stub "
            "(plans/081-action-sql-db-property-honesty.md); ODBC raises unsupported too."
        ),
    ),
    "get_object_metadata": Case(
        {"path": PathRef("main"), "params": {"object_name": "Orders"}},
        check=_check_object_metadata,
    ),
    "is_connected": Case({"path": PathRef("main"), "params": {}}, check=_check_is_connected),
    "create_access_database": Case(
        {
            "path": PathRef("create_db"),
            "params": {"format": "accdb"},
            "confirm": True,
        },
        check=_check_create_db,
    ),
    "create_linked_table": Case(_linked_args("pets", connect=True)),
    "get_linked_tables": Case({"path": PathRef("main")}, check=_check_linked_tables),
    "refresh_linked_table": Case(_linked_args("pets", connect=True)),
    "upsert_linked_table": Case(_linked_args("pets", connect=True)),
    "unlink_table": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "pets"},
            "confirm": True,
        }
    ),
    # --- analysis / documentation / migration -----------------------------
    "get_er_diagram": Case({"path": PathRef("main")}, check=_check_er_diagram),
    "analyze_query": Case(
        {
            "path": PathRef("main"),
            "params": {"sql": "SELECT COUNT(*) AS n FROM [Orders]", "dry_run": True},
        }
    ),
    "generate_sql": Case(
        {
            "path": PathRef("main"),
            "params": {"output_path": PathRef("schema_sql")},
            "confirm": True,
        },
        check=_check_generate_sql,
    ),
    "documentation_inspect": Case(
        {"path": PathRef("main")}, check=_check_documentation_inspect, timeout=120.0
    ),
    "documentation_render": Case(
        _documentation_render_args, check=_check_documentation_render
    ),
    "documentation_save": Case(
        _documentation_save_args,
        expect_error="Documentation save permission denied: operator doc-write is not enabled.",
        refusal_reason=(
            "Writing reports requires the separate operator opt-in "
            "ACCESS_MCP_ALLOW_DOC_WRITE=1, which a normal PC does not set."
        ),
    ),
    "extract_schema": Case(
        {"path": PathRef("main"), "params": {"target_type": "sqlite"}},
        check=_check_extract_schema,
    ),
    "upload_schema": Case(_upload_schema_args, check=_check_upload_schema),
    "transfer_data": Case(_transfer_data_args, check=_check_transfer_data),
    "get_migration_status": Case(
        {
            "path": PathRef("main"),
            "params": {"job_id": ResultRef("transfer_data", ("data", "job_id"))},
        },
        check=_check_migration_status,
    ),
    # --- maintenance file/registry/diagnostic tools (no shared Access) -----
    "maintenance_backup": Case(
        {
            "path": PathRef("main"),
            "params": {"retention": 2},
            "confirm": True,
        },
        check=_check_backup,
    ),
    "maintenance_dev_copy_status": Case(
        {"path": PathRef("main"), "params": {}},
        check=_check_dev_copy_status_inactive,
    ),
    "maintenance_dev_copy_create": Case(
        {"path": PathRef("main"), "params": {"source": PathRef("main")}},
        check=_check_dev_copy_create,
    ),
    "maintenance_discard_dev_copy": Case(
        {"path": PathRef("main"), "params": {}, "confirm": True},
        check=_check_dev_copy_discard,
    ),
    "maintenance_dev_copy_deploy": Case(
        {
            "path": PathRef("main"),
            "params": {
                "dev_path": PathRef("deploy_source"),
                "target": PathRef("deploy_target"),
            },
            "confirm": True,
        },
        check=_check_dev_copy_deploy,
    ),
    "maintenance_diagnose_environment": Case(
        {"path": PathRef("main"), "params": {}}, check=_check_diagnose, timeout=120.0
    ),
    "maintenance_trusted_locations_list": Case({}, check=_check_trusted_list),
    "maintenance_trusted_locations_check": Case(
        {"path": PathRef("main")}, check=_check_trusted_check
    ),
    "maintenance_repair_with_access_cli": Case(
        {
            "path": PathRef("repair_cli"),
            "params": {},
            "confirm": True,
        },
        check=_check_repair_access_cli,
        timeout=150.0,
    ),
    "maintenance_salvage_database": Case(
        {"path": PathRef("salvage"), "params": {}, "confirm": True},
        check=_check_salvage,
        timeout=120.0,
    ),
    "convert_legacy_database": Case(
        {
            "path": PathRef("jet3"),
            "params": {"dst": PathRef("jet3_out")},
            "confirm": True,
        },
        check=_check_convert_legacy,
        timeout=120.0,
    ),
    # --- automation (COM group on the shared Access process) --------------
    "get_forms": Case({"path": PathRef("main"), "params": {}}),
    "create_form": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpForm"},
            "confirm": True,
        }
    ),
    "form_exists": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm"}},
        check=_check_true_data,
    ),
    "open_form": Case({"path": PathRef("main"), "params": {"name": "McpForm"}}),
    "close_form": Case({"path": PathRef("main"), "params": {"name": "McpForm"}}),
    "add_control": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "control_type": "CommandButton",
                "control_name": "cmdTest",
            },
            "confirm": True,
        }
    ),
    "get_form_controls": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm"}},
        check=_data_list_has("name", "cmdTest"),
    ),
    "get_control_properties": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpForm", "control_name": "cmdTest"},
        },
        check=_check_nonempty_dict,
    ),
    "set_control_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "control_name": "cmdTest",
                "property_name": "Caption",
                "value": "Test Button",
            },
            "confirm": True,
        }
    ),
    "set_control_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "control_name": "cmdTest",
                "properties": {"Caption": "Test Button 2", "Visible": True},
            },
            "confirm": True,
        }
    ),
    "get_form_properties": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm"}},
        check=_check_nonempty_dict,
    ),
    "set_form_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "property_name": "Caption",
                "value": "Test Form",
            },
            "confirm": True,
        }
    ),
    "set_form_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "properties": {"HasModule": True, "Caption": "Test Form 2"},
            },
            "confirm": True,
        }
    ),
    "set_control_event_procedure": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "control_name": "cmdTest",
                "event_name": "Click",
                "code": "Private Sub cmdTest_Click()\nEnd Sub",
            },
            "confirm": True,
        }
    ),
    "get_control_event_procedures": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpForm", "control_name": "cmdTest"},
        },
        check=_check_event_procedures,
        xfail_reason='get_control_event_procedures: returned [] after set_control_event_procedure succeeded (ProcOfLine loop in AccessAdapter.get_control_event_procedures)',
    ),
    "get_form_sections": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm"}},
        check=_check_nonempty_list,
        xfail_reason='get_form_sections: returned [] (obj.Section(i) raises for every section in forms.py:685-697)',
    ),
    "get_form_section_properties": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm", "section_id": 0}},
        check=_check_nonempty_dict,
        xfail_reason='get_form_section_properties: returned {} (obj.Section(section_id) raises in forms.py:720)',
    ),
    "set_form_section_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "section_id": 0,
                "property_name": "Height",
                "value": 300,
            },
            "confirm": True,
        },
        xfail_reason='set_form_section_property: operation failed: set_form_section_property returned False (obj.Section(section_id) raises in forms.py:753)',
    ),
    "set_form_section_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpForm",
                "section_id": 0,
                "properties": {"Height": 320},
            },
            "confirm": True,
        }
    ),
    "remove_control": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpForm", "control_name": "cmdTest"},
            "confirm": True,
        }
    ),
    "export_form_to_text": Case(
        {"path": PathRef("main"), "params": {"name": "McpForm"}},
        check=_check_text_nonempty,
    ),
    "import_form_from_text": Case(_form_text_import_args),
    # reports
    "create_report": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpReport", "record_source": "Orders"},
            "confirm": True,
        }
    ),
    "report_exists": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport"}},
        check=_check_true_data,
    ),
    "get_reports": Case(
        {"path": PathRef("main"), "params": {}},
        check=_data_list_has("name", "McpReport"),
    ),
    "get_report_properties": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport"}},
        check=_check_nonempty_dict,
    ),
    "set_report_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "property_name": "Caption",
                "value": "Test Report",
            },
            "confirm": True,
        }
    ),
    "set_report_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "properties": {"Caption": "Test Report 2"},
            },
            "confirm": True,
        }
    ),
    "add_report_control": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "control_type": "CommandButton",
                "control_name": "cmdReport",
            },
            "confirm": True,
        },
        xfail_reason='add_report_control: operation failed: add_report_control returned False (CreateControl is form-only; reports need CreateReportControl at reports.py:355)',
    ),
    "get_report_controls": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport"}},
        check=_data_list_has("name", "cmdReport"),
        xfail_reason='get_report_controls: returned [] because add_report_control created no control',
    ),
    "get_report_control_properties": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpReport", "control_name": "cmdReport"},
        },
        check=_check_nonempty_dict,
        xfail_reason='get_report_control_properties: returned {} because add_report_control created no control',
    ),
    "set_report_control_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "control_name": "cmdReport",
                "property_name": "Caption",
                "value": "Report Button",
            },
            "confirm": True,
        },
        xfail_reason='set_report_control_property: operation failed: set_report_control_property returned False because add_report_control created no control',
    ),
    "set_report_control_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "control_name": "cmdReport",
                "properties": {"Caption": "Report Button 2"},
            },
            "confirm": True,
        }
    ),
    "remove_report_control": Case(
        {
            "path": PathRef("main"),
            "params": {"name": "McpReport", "control_name": "cmdReport"},
            "confirm": True,
        },
        xfail_reason='remove_report_control: operation failed: remove_report_control returned False because add_report_control created no control',
    ),
    "get_report_sections": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport"}},
        check=_check_nonempty_list,
        xfail_reason='get_report_sections: returned [] (obj.Section(i) raises for every section in reports.py:442-454)',
    ),
    "get_report_section_properties": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport", "section_id": 0}},
        check=_check_nonempty_dict,
        xfail_reason='get_report_section_properties: returned {} (obj.Section(section_id) raises in reports.py:475)',
    ),
    "set_report_section_property": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "section_id": 0,
                "property_name": "Height",
                "value": 300,
            },
            "confirm": True,
        },
        xfail_reason='set_report_section_property: operation failed: set_report_section_property returned False (obj.Section(section_id) raises in reports.py:510)',
    ),
    "set_report_section_properties": Case(
        {
            "path": PathRef("main"),
            "params": {
                "name": "McpReport",
                "section_id": 0,
                "properties": {"Height": 320},
            },
            "confirm": True,
        }
    ),
    "export_report_to_text": Case(
        {"path": PathRef("main"), "params": {"name": "McpReport"}},
        check=_check_text_nonempty,
    ),
    "import_report_from_text": Case(_import_report_args),
    # macros
    "create_macro": Case(
        {"path": PathRef("main"), "params": {"name": "McpMacro"}, "confirm": True}
    ),
    "macro_exists": Case(
        {"path": PathRef("main"), "params": {"name": "McpMacro"}},
        check=_check_true_data,
    ),
    "get_macros": Case(
        {"path": PathRef("main"), "params": {}},
        check=_data_list_has("name", "McpMacro"),
    ),
    "get_macro_properties": Case(
        {"path": PathRef("main"), "params": {"name": "McpMacro"}},
        check=_check_macro_properties,
    ),
    "run_macro": Case(
        {"path": PathRef("main"), "params": {"name": "McpMacro"}, "confirm": True}
    ),
    # VBA modules
    "create_module": Case(
        {
            "path": PathRef("main"),
            "params": {"module_name": "McpModule", "module_type": "standard"},
            "confirm": True,
        }
    ),
    "set_vba_code": Case(
        {
            "path": PathRef("main"),
            "params": {
                "module_name": "McpKeepModule",
                "code": "Public Sub McpKeep()\nEnd Sub\n",
            },
            "confirm": True,
        }
    ),
    "add_vba_procedure": Case(
        {
            "path": PathRef("main"),
            "params": {
                "module_name": "McpModule",
                "procedure_name": "McpBye",
                "code": "Public Sub McpBye()\nEnd Sub\n",
            },
            "confirm": True,
        }
    ),
    "vba_list_procedures": Case(
        {"path": PathRef("main"), "params": {"module_name": "McpModule"}},
        check=_check_procedures,
        xfail_reason='vba_list_procedures: returned [] after add_vba_procedure succeeded (ProcOfLine loop in vba.py:322-335)',
    ),
    "vba_get_procedure": Case(
        {
            "path": PathRef("main"),
            "params": {"module_name": "McpModule", "procedure_name": "McpBye"},
        },
        check=_check_get_procedure,
    ),
    "vba_replace_procedure": Case(
        {
            "path": PathRef("main"),
            "params": {
                "module_name": "McpModule",
                "procedure_name": "McpBye",
                "code": "Public Sub McpBye()\n    Dim x As Integer\n    x = 1\nEnd Sub\n",
            },
            "confirm": True,
        }
    ),
    "get_vba_code": Case(
        {"path": PathRef("main"), "params": {"module_name": "McpModule"}},
        check=_check_nested_text_contains("McpBye"),
    ),
    "get_modules": Case(
        {"path": PathRef("main"), "params": {}},
        check=_data_list_has("name", "McpKeepModule"),
    ),
    "get_vba_projects": Case(
        {"path": PathRef("main"), "params": {}},
        check=_check_nonempty_string,
    ),
    "save_database": Case(
        {"path": PathRef("main"), "params": {}, "confirm": True}
    ),
    "compile_vba": Case(
        {"path": PathRef("main"), "params": {}, "confirm": True}, timeout=120.0
    ),
    "rename_module": Case(
        {
            "path": PathRef("main"),
            "params": {
                "module_name": "McpModule",
                "old_name": "McpModule",
                "new_name": "McpModuleRenamed",
            },
            "confirm": True,
        }
    ),
    "module_exists": Case(
        {"path": PathRef("main"), "params": {"module_name": "McpModuleRenamed"}},
        check=_check_true_data,
    ),
    # --- versioning on the main database ----------------------------------
    "versioning_export_object": Case(
        _versioning_export_object_args,
        check=_check_export_object_query,
    ),
    "versioning_export_all": Case(
        {
            "path": PathRef("main"),
            "out_dir": PathRef("export_all_dir"),
        },
        check=_check_export_all,
        timeout=120.0,
    ),
    "versioning_compare": Case(
        {
            "path": PathRef("main"),
            "export_dir": PathRef("export_all_dir"),
        }
    ),
    "versioning_export_schema_ddl": Case(
        {"path": PathRef("main"), "out_dir": PathRef("ddl_dir")},
        check=_check_schema_ddl,
    ),
    "versioning_import_object": Case(
        {
            "path": PathRef("main"),
            "kind": "form",
            "name": "McpVersionImportedForm",
            "file_path": PathRef("export_all_form_file"),
            "confirm": True,
        }
    ),
    "rename_macro": Case(
        {
            "path": PathRef("main"),
            "params": {"old_name": "McpMacro", "new_name": "McpMacroRenamed"},
            "confirm": True,
        }
    ),
    "delete_macro": Case(
        {"path": PathRef("main"), "params": {"name": "McpMacroRenamed"}, "confirm": True}
    ),
    "rename_form": Case(
        {
            "path": PathRef("main"),
            "params": {"old_name": "McpForm", "new_name": "McpFormRenamed"},
            "confirm": True,
        }
    ),
    "delete_form": Case(
        {"path": PathRef("main"), "params": {"name": "McpFormRenamed"}, "confirm": True}
    ),
    "rename_report": Case(
        {
            "path": PathRef("main"),
            "params": {"old_name": "McpReport", "new_name": "McpReportRenamed"},
            "confirm": True,
        }
    ),
    "delete_report": Case(
        {"path": PathRef("main"), "params": {"name": "McpReportRenamed"}, "confirm": True}
    ),
    "delete_module": Case(
        {"path": PathRef("main"), "params": {"module_name": "McpModuleRenamed"}, "confirm": True},
        xfail_reason='delete_module: operation failed: delete_module returned False (vba.py:580 returns False on first remaining document module it cannot save)',
    ),
    # --- compact/import-all on their own scratch databases ----------------
    "maintenance_compact_repair": Case(
        {
            "path": PathRef("compact"),
            "params": {"mode": "compact"},
            "confirm": True,
        },
        check=_check_compact_repair,
        timeout=120.0,
    ),
    "versioning_import_all": Case(
        {
            "path": PathRef("import_all"),
            "input_dir": PathRef("export_all_dir"),
            "confirm": True,
        },
        check=_check_import_all,
        timeout=120.0,
    ),
}
