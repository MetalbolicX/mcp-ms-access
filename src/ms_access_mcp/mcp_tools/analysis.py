"""MCP Analysis tools — ER diagram, query analysis, SQL generation."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult
from pydantic import BaseModel, PrivateAttr

from ..application.analysis import QueryAnalyzerService
from ..application.database import DatabaseUseCases
from ..application.documentation import EvidenceDoc
from ..application.documentation_limits import ensure_evidence_within_limit
from ..application.documentation_render import ReportDoc, render_document
from ..application.documentation_runtime import run_documentation_inspection
from ..application.documentation_save import DocumentationSaveService, DocumentationWritePolicy
from ..safety import allowed_dirs_from_env, is_path_allowed
from ._progress import progress_callback
from ._questions import Question, QuestionBinding, with_questions
from ._registry import ADDITIVE, OVERWRITE, READ_ONLY, ToolRegistry, register_tools
from ._session_registry import SessionOpenError, registry
from .core import _result_to_dict, to_mcp_result

__all__ = ["register", "_TOOLS"]


class _ToolSession:
    def __init__(self, path: str) -> None:
        self.path = path
        self.stack = ExitStack()
        self.database: DatabaseUseCases | None = None

    def open(self, *, readonly: bool):
        if self.database is None:
            self.database = self.stack.enter_context(
                registry.open_session(self.path, readonly=readonly, allowed_dirs=allowed_dirs_from_env())
            )
        return self.database


_active_session: ContextVar[_ToolSession | None] = ContextVar("analysis_tool_session", default=None)


def _connected_tool(function: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(function)
    def wrapped(path: str, *args: Any, **kwargs: Any) -> Any:
        session = _ToolSession(path)
        token = _active_session.set(session)
        try:
            return function(path, *args, **kwargs)
        except SessionOpenError as exc:
            return to_mcp_result(_result_to_dict(exc.result))
        finally:
            _active_session.reset(token)
            session.stack.close()

    return wrapped


def _new_db(readonly: bool = True) -> DatabaseUseCases:
    """Return this tool call's opened database session when one is active."""
    session = _active_session.get()
    if session is not None:
        return session.open(readonly=readonly)
    return registry.track(DatabaseUseCases(readonly=readonly, allowed_dirs=allowed_dirs_from_env()))


# =============================================================================
# ER Diagram Tool
# =============================================================================


def get_er_diagram(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Get the database schema as nodes and edges for ER diagram visualization.

    Returns tables as nodes with columns, record counts, and relationships as edges.
    Read-only operation — no confirm required.
    """
    from ..errors import Err

    uc = _new_db(readonly=True)
    result = uc.get_er_diagram()
    if isinstance(result, Err):
        return to_mcp_result({"success": False, "error": result.message})

    data = result.data
    return to_mcp_result(
        {
            "success": True,
            "nodes": data.get("nodes", []),
            "edges": data.get("edges", []),
            "node_count": data.get("node_count", 0),
            "edge_count": data.get("edge_count", 0),
        }
    )


# =============================================================================
# Query Analysis Tool
# =============================================================================


def analyze_query(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Analyze query performance and return complexity, timing, and schema analysis.

    Args:
        params: dict with keys:
            - sql: SQL statement to analyze
            - params: Optional list of query parameters
            - dry_run: If True, skip execution (structural analysis only)
            - sample_size: Number of rows to sample (0 = full execution)
            - connection_name: Connection name (default "default")
    """
    p = params or {}
    sql = p.get("sql", "")
    query_params = p.get("params")
    dry_run = p.get("dry_run", False)
    sample_size = p.get("sample_size", 0)
    _connection_name = p.get("connection_name", "default")

    if not sql:
        return to_mcp_result({"success": False, "error": "sql parameter is required"})

    uc = _new_db(readonly=True)
    result = QueryAnalyzerService.analyze(
        sql=sql,
        params=query_params,
        db_use_cases=uc,
        dry_run=dry_run,
        sample_size=sample_size,
        connection_name=_connection_name,
    )
    return to_mcp_result(result)


# =============================================================================
# Generate SQL Tool
# =============================================================================


def generate_sql(path: str, params: dict[str, Any] | None = None, confirm: bool = False) -> CallToolResult:
    """Generate SQL DDL script for the database schema.

    Args:
        params: dict with keys:
            - output_path: Path to write the SQL script (required)
            - tables: Optional list of table names to generate (all if empty)
            - connection_name: Connection name (default "default")
    """
    p = params or {}
    output_path = p.get("output_path", "")

    if not output_path:
        return to_mcp_result({"success": False, "error": "output_path is required"})

    uc = _new_db(readonly=True)
    connection_name = p.get("connection_name", "default")

    result = uc.generate_sql(output_path=output_path, connection_name=connection_name)
    return to_mcp_result(_result_to_dict(result))


# =============================================================================
# Documentation Tools
# =============================================================================


def documentation_inspect(
    path: str,
    tables: list[str] | None = None,
    queries: list[str] | None = None,
    connection_ref: str | None = None,
    include_query_sql: bool = False,
    include_app_logic: bool = False,
    include_app_logic_source: bool = False,
    ctx: Context | None = None,
) -> CallToolResult:
    """Inspect Access metadata into versioned documentation evidence.

    ``include_query_sql`` defaults to ``False``: saved-query SQL is then emitted as an
    ``excluded`` fact instead of its text, because SQL source text is untrusted and may
    contain credentials. Set it to ``True`` to emit readable saved-query SQL.

    ``include_app_logic`` defaults to ``False`` and keeps the emitted evidence
    byte-identical to v1. Set it to ``True`` to add the Tier 1 engine-level inventory
    (DAO Forms/Reports/Scripts/Modules containers and startup database properties) plus
    the Tier 2 instantiation-level content catalogue read from a disposable offline copy.

    ``include_app_logic_source`` defaults to ``False``; set it to ``True`` (together with
    ``include_app_logic``) to embed the raw, untrusted Tier 2 source text. Only the
    catalogue hash and byte size are emitted by default.

    ``ctx`` is injected by the SDK and never part of the argument schema. It carries the
    request context used by the progress notifications described below.

    Progress (spec S5): one ``notifications/progress`` per stage this server process
    observes -- baseline snapshot, supervised worker run, evidence decode -- 1-based with
    total = 3. The per-object extraction loop runs inside the owned child process, so it is
    deliberately not reported per object: that would need new inter-process plumbing.
    Nothing is sent when the caller requested no progress.
    """
    del connection_ref  # Credentials are resolved by the existing path/session policy.
    try:
        # The facade carries the constructor-injected backend/allowed-dir policy to an
        # owned child, which performs the source open. The MCP callback therefore never
        # opens the source itself and its active sessions are untouched.
        database = _new_db(readonly=True)
        backend, allowed_dirs = database.inspection_context()
        evidence = run_documentation_inspection(
            path,
            backend=backend,
            allowed_dirs=allowed_dirs,
            tables=tables,
            queries=queries,
            include_query_sql=include_query_sql,
            include_app_logic=include_app_logic,
            include_app_logic_source=include_app_logic_source,
            on_progress=progress_callback(ctx),
        )
        data = evidence.to_dict()
        data["status"] = evidence.status
        # Re-check the whole emitted payload (status metadata included) against the
        # evidence cap; the outer JSON-RPC wrapper allowance is unchanged.
        ensure_evidence_within_limit(data)
        return to_mcp_result({"success": True, "data": data})
    except Exception as exc:
        return to_mcp_result({"success": False, "error": str(exc)})


def documentation_render(
    evidence: dict[str, Any],
    kind: Literal["database", "er"] = "database",
    language: str = "en",
    interpretations: list[dict[str, str]] | None = None,
    ctx: Context | None = None,
) -> CallToolResult:
    """Render documentation evidence deterministically without database I/O.

    ``ctx`` is injected by the SDK and never part of the argument schema. It carries the
    request context used by the progress notifications described below.

    Progress (spec S5): one ``notifications/progress`` per output section, 1-based with
    total = the number of sections the report is built from, and a message naming the
    section. Nothing is sent when the caller requested no progress.
    """
    try:
        rendered = render_document(
            EvidenceDoc.from_dict(evidence),
            kind=kind,
            language=language,
            interpretations=interpretations,
            on_progress=progress_callback(ctx),
        )
        return to_mcp_result({"success": True, "data": rendered.to_dict()})
    except Exception as exc:
        return to_mcp_result({"success": False, "error": str(exc)})


def documentation_save(
    report: dict[str, Any],
    output_path: str,
    confirm: bool,
    overwrite: bool = False,
    expected_fingerprint: str | None = None,
    ctx: Context | None = None,
) -> CallToolResult:
    """Save a rendered report under separate operator and per-call authorization.

    ``ctx`` is injected by the SDK and never part of the argument schema. It carries the
    request context used by the progress notifications described below.

    Progress (spec S5): one ``notifications/progress`` per save stage (destination
    validation, atomic write), 1-based with total = 2. Nothing is sent when the caller
    requested no progress.
    """
    import os

    allowed = os.environ.get("ACCESS_MCP_ALLOW_DOC_WRITE", "").casefold() in {"1", "true"}
    if not allowed:
        return to_mcp_result(
            {"success": False, "error": "Documentation save permission denied: operator doc-write is not enabled."}
        )
    if not confirm:
        return to_mcp_result({"success": False, "error": "Documentation save requires explicit confirm=True."})
    try:
        document = ReportDoc.from_dict(report)
        result = DocumentationSaveService(DocumentationWritePolicy(allowed=allowed)).save(
            document.markdown,
            output_path,
            confirm=confirm,
            overwrite=overwrite,
            expected_fingerprint=expected_fingerprint,
            on_progress=progress_callback(ctx),
        )
        return to_mcp_result({"success": True, "data": result.__dict__})
    except Exception as exc:
        return to_mcp_result({"success": False, "error": str(exc)})


# =============================================================================
# Overwrite question (S4-S8)
# =============================================================================

#: Matches ``application/documentation_save.py``'s rejected database suffixes.
_DATABASE_SUFFIXES = frozenset({".mdb", ".accdb", ".accde", ".mdw", ".mde"})

#: Random per-process key: the overwrite question shows a private version code instead
#: of the file's content fingerprint, and codes are not comparable across runs (S10).
_OVERWRITE_CODE_KEY = secrets.token_bytes(32)
_OVERWRITE_CODE_HEX_CHARS = 12


def _overwrite_version_code(fingerprint: str) -> str:
    """Return the short private code shown for the question-time file fingerprint."""
    digest = hmac.new(_OVERWRITE_CODE_KEY, fingerprint.encode("ascii"), hashlib.sha256).hexdigest()
    return digest[:_OVERWRITE_CODE_HEX_CHARS]


def _overwrite_answer_model(fingerprint: str) -> type[BaseModel]:
    """Model the overwrite answer, carrying the round's question-time fingerprint."""

    class OverwriteAnswer(BaseModel):
        approve: bool
        _fingerprint: str = PrivateAttr(default=fingerprint)

    return OverwriteAnswer


def _overwrite_question_binding() -> QuestionBinding:
    """Ask before replacing an existing report, approved only if unchanged (S4/S5)."""

    def _build(_ctx: Context, arguments: Mapping[str, Any]) -> Question | None:
        output_path = arguments.get("output_path")
        if not isinstance(output_path, str) or not output_path:
            return None
        if arguments.get("overwrite") is True:
            return None
        if arguments.get("expected_fingerprint") is not None:
            return None
        allowed = os.environ.get("ACCESS_MCP_ALLOW_DOC_WRITE", "").casefold() in {"1", "true"}
        if not allowed:
            return None
        destination = Path(output_path).resolve(strict=False)
        if destination.suffix.casefold() in _DATABASE_SUFFIXES:
            return None
        if not is_path_allowed(destination, allowed_dirs_from_env(), must_exist=False):
            return None
        if not destination.exists() or not destination.is_file():
            return None
        try:
            fingerprint = DocumentationSaveService.fingerprint(destination)
        except OSError:
            return None
        # The private version code is part of the question rendering, so the SDK's
        # question digest pins it: a changed file yields a different code and question,
        # and the old approval is discarded instead of applied to the new content (S5).
        return Question(
            message=f"Overwrite {output_path}? (file version {_overwrite_version_code(fingerprint)})",
            schema=_overwrite_answer_model(fingerprint),
            field="approve",
        )

    def _validate(data: Any) -> bool:
        return getattr(data, "approve", None) is True

    def _apply(arguments: dict[str, Any], data: Any) -> None:
        fingerprint = getattr(data, "_fingerprint", None)
        if isinstance(fingerprint, str):
            arguments["overwrite"] = True
            arguments["expected_fingerprint"] = fingerprint

    return QuestionBinding(
        parameter="question_overwrite",
        build=_build,
        validate=_validate,
        apply=_apply,
    )


documentation_save = with_questions(
    documentation_save,
    [_overwrite_question_binding()],
    name="documentation_save",
)


# =============================================================================
# Tool Registry
# =============================================================================


_TOOLS: ToolRegistry = {
    "get_er_diagram": (
        get_er_diagram,
        "Get the database schema as nodes and edges for ER diagram visualization. "
        "Returns tables as nodes with columns, record counts, and relationships as edges.",
        READ_ONLY,
    ),
    "analyze_query": (
        analyze_query,
        "Analyze query performance and return complexity, timing, and schema analysis. "
        "Supports structural analysis (dry_run) and execution timing.",
        READ_ONLY,
    ),
    "generate_sql": (
        generate_sql,
        "Generate SQL DDL script for the database schema. Writes ALTER/CREATE statements to the specified output path.",
        OVERWRITE,
    ),
}

for _tool_name, (_tool, _description, _annotations) in tuple(_TOOLS.items()):
    _wrapped_tool = _connected_tool(_tool)
    _TOOLS[_tool_name] = (_wrapped_tool, _description, _annotations)
    globals()[_tool.__name__] = _wrapped_tool

_DOCUMENTATION_TOOLS: ToolRegistry = {
    "documentation_inspect": (
        documentation_inspect,
        "Inspect Access metadata into documentation evidence.",
        ADDITIVE,
    ),
    "documentation_render": (
        documentation_render,
        "Render documentation evidence as Markdown.",
        READ_ONLY,
    ),
    "documentation_save": (
        documentation_save,
        "Save a rendered report with explicit authorization.",
        OVERWRITE,
    ),
}


def register(mcp: MCPServer) -> None:
    """Register all analysis tools with the MCP server."""
    register_tools(mcp, {**_TOOLS, **_DOCUMENTATION_TOOLS})
