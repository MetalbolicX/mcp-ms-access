"""Shared MCP tool-registration helper.

Every profile module declares a ``_TOOLS`` dispatch table and a public
``register(mcp)`` entry point (called dynamically by ``server.build_server``).
The registration loop lives here exactly once so the 7 modules cannot drift.

Each entry also carries a ``ToolAnnotations`` classification (spec S2/S3). The
four presets below are the whole vocabulary: label a tool by the *worst* behavior
reachable on any argument path or side effect (spec S4), and only mark a tool
open world when it reaches another server (spec S5).

Registration also publishes the shared result ``outputSchema`` (spec B2/S1):
:func:`attach_result_envelope` registers each tool through a callable whose signature carries
``Annotated[CallToolResult, ResultEnvelope]`` as its return, so no tool signature carries the
schema by hand and no tool function is edited.

Registration is also where the confirm gate asks the human (spec C1/S2): every tool
whose annotation is not :data:`READ_ONLY` and that takes ``confirm`` is registered as
:func:`gate_confirm`'s wrapper instead of the bare function, so no tool body changes.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Annotated, Any, TypeAlias

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, ConfigDict

from ._elicitation import gate_confirm, resolve_marker_annotations
from ._questions import apply_questions
from ._subscriptions import notify_schema_change

ToolFn: TypeAlias = Callable[..., Any]
ToolRegistry: TypeAlias = dict[str, tuple[ToolFn, str, ToolAnnotations]]


# The one published ``outputSchema`` of every tool (odd/tasks/output-schema.md S1).
# Permissive on purpose: ``success`` is the only required key, ``data`` accepts any
# JSON value and extra keys are allowed, so tools with their own result shapes
# (``get_er_diagram`` nodes/edges, ``analyze_query`` statement analysis) validate
# unchanged. ``rowcount`` and ``error`` default to ``None`` because a success payload
# may omit either. The docstring below is published to clients as the schema's
# ``description``, so it stays client-facing.
class ResultEnvelope(BaseModel):
    """Result of every tool: success is always present; data and rowcount on success, error on failure. Some tools add their own keys."""

    model_config = ConfigDict(extra="allow")

    success: bool
    data: Any = None
    rowcount: int | None = None
    error: str | None = None


#: The return annotation that makes the SDK publish :class:`ResultEnvelope` as a tool's
#: ``outputSchema`` and validate non-error ``structuredContent`` against it.
ENVELOPE_RETURN: TypeAlias = Annotated[CallToolResult, ResultEnvelope]

# Reads only: no database, filesystem or object state changes.
READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

# Creates something new without overwriting or deleting (insert, create, compile).
ADDITIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)

# Replaces existing state; repeating the identical call converges.
OVERWRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)

# Deletes or drops state, runs arbitrary SQL or user code, or prunes backups.
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


def networked(preset: ToolAnnotations) -> ToolAnnotations:
    """Return ``preset`` with ``open_world_hint=True`` for tools reaching another server."""
    return preset.model_copy(update={"open_world_hint": True})


#: Words rendered in full uppercase by :func:`derive_title` (spec S3). Every entry is an
#: initialism that actually occurs in a registered tool name: ``execute_raw_sql``,
#: ``set_vba_code``, ``versioning_export_schema_ddl``, ``get_er_diagram`` and
#: ``maintenance_repair_with_access_cli``. Clippings such as ``dev`` are not initialisms
#: and stay capitalized ("Maintenance Dev Copy Status").
ACRONYMS: frozenset[str] = frozenset({"SQL", "VBA", "DDL", "ER", "CLI"})


def derive_title(name: str) -> str:
    """Return the display title for *name*: split on ``_``, capitalize, uppercase acronyms.

    The rule is the whole vocabulary (spec S3): there is no per-tool override table, and
    tool names themselves are unchanged - only the published ``title`` is derived.

    Args:
        name: Registered tool or prompt name, for example ``execute_raw_sql``.

    Returns:
        The derived title, for example ``"Execute Raw SQL"``.
    """
    return " ".join(word.upper() if word.upper() in ACRONYMS else word.capitalize() for word in name.split("_"))


def attach_result_envelope(fn: ToolFn, *, name: str | None = None) -> ToolFn:
    """Return a callable that publishes *fn*'s arguments and the shared result schema (S1-S3).

    The SDK derives a tool's ``outputSchema`` from the signature it reads with
    ``inspect.signature(fn, eval_str=True)``
    (``mcp/server/mcpserver/utilities/func_metadata.py:322``): ``CallToolResult`` alone
    publishes nothing, ``Annotated[CallToolResult, Model]`` publishes ``Model``'s schema and
    validates non-error ``structuredContent`` against it. That is the one place the schema
    lives, for every tool of every profile.

    The registration never edits *fn*: it returns a pass-through callable whose
    ``__signature__`` is *fn*'s own signature with only the return annotation replaced.
    ``inspect.signature`` reads a ``__signature__`` attribute before it follows
    ``__wrapped__``, so the SDK sees the tool's parameters plus the envelope and never
    unwraps to the original. ``fn.__annotations__`` - the same dict ``functools.wraps``
    shares with the wrappers the profile modules decorate their tools with - stays exactly
    as the module wrote it (spec S2).

    Args:
        fn: Registered tool function.
        name: The tool's registered name, used only to name the failure.

    Returns:
        The callable to register.

    Raises:
        ValueError: When *fn* has no signature the schema can be attached to. Registration
            then fails loudly instead of publishing the tool without an ``outputSchema``.
    """
    label = name if name is not None else getattr(fn, "__name__", repr(fn))
    try:
        signature = inspect.signature(fn, eval_str=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"cannot publish the shared outputSchema for tool {label!r}: {exc}") from exc

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    # ``__signature__`` wins over the ``__wrapped__`` chain, so this is the signature the SDK
    # publishes and validates against.
    setattr(wrapper, "__signature__", signature.replace(return_annotation=ENVELOPE_RETURN))
    # The wrapper's own hints carry only the name of an injected context parameter: the SDK
    # finds it with ``typing.get_type_hints`` on the registered callable
    # (``.../utilities/context_injection.py:27``) and keeps it out of the input schema with
    # ``skip_names`` (``.../tools/base.py:89,99-105``). A fresh dict, shared with nothing.
    context_name = find_context_parameter(fn)
    annotations: dict[str, Any] = {} if context_name is None else {context_name: Context | None}
    annotations.update(resolve_marker_annotations(fn))
    wrapper.__annotations__ = annotations
    return wrapper


def register_tools(mcp: MCPServer, tools: ToolRegistry) -> None:
    """Register every (name -> (fn, description, annotations)) entry with the MCPServer instance.

    Each tool is registered through its own envelope callable, so the published
    ``outputSchema`` comes from that callable's signature and the declared tool function is
    left untouched (spec S2). A tool is then registered through the confirm gate exactly
    when it is not :data:`READ_ONLY` and its signature takes ``confirm`` (spec C1/S2); the
    gate's wrapper keeps the published ``inputSchema`` identical because the SDK reads the
    signature the registry prepared.
    """
    for name, (fn, description, classification) in tools.items():
        registered = apply_questions(fn, name=name)
        registered = attach_result_envelope(registered, name=name)
        if classification != READ_ONLY:
            registered = gate_confirm(registered, title=derive_title(name))
            registered = notify_schema_change(registered, name=name)
        mcp.add_tool(
            registered,
            name=name,
            title=derive_title(name),
            description=description,
            annotations=classification,
        )
