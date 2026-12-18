"""Confirm-gate elicitation: ask the human instead of failing when ``confirm`` is missing.

Specs ``odd/tasks/elicitation-confirm.md`` (C1/S1-S10) and ``odd/tasks/mrtr-confirm.md``
(C3/S1-S9). Every write tool already refuses to act unless it is called with
``confirm=True``; this module lets such a call *ask* instead of refusing: the server sends
one elicitation with a single required boolean ``approve``, and only an accepted approval
is turned into ``confirm=True`` for the real call.

The gate is **central**, at registration (:func:`ms_access_mcp.mcp_tools._registry.register_tools`):
:func:`gate_confirm` returns a wrapper for every non-``READ_ONLY`` tool whose signature has
a ``confirm`` parameter, so no tool body, ``WritePolicy`` or environment gate changes. The
wrapper publishes the signature the registry prepared - the original function's parameters
plus ``Annotated[CallToolResult, ResultEnvelope]`` as the return - because the registry sets
``__signature__`` on the callable it hands over, and ``inspect.signature`` reads that before
it would follow ``__wrapped__`` (``mcp/server/mcpserver/utilities/func_metadata.py:322``).
``functools.wraps`` copies that attribute together with the original's ``__dict__``. Its own
``__annotations__`` carries the SDK ``Resolve`` marker on the injected ``ctx`` parameter, so
the SDK runs the resolver before the body and keeps the parameter out of the input schema
(``mcp/server/mcpserver/resolve.py:210`` and ``tools/base.py:99-106``).

The resolver uses the SDK's multi round-trip transport: on ``2025-11-25`` it asks the client
mid-call through :func:`_elicit_under_deadline` (bounded by
:data:`ELICITATION_TIMEOUT_SECONDS`); on ``2026-07-28`` it returns an SDK
:class:`~mcp.server.mcpserver.resolve.Elicit` marker, so the call returns
``InputRequiredResult`` and resumes when the client retries with its answer. A client
without the elicitation capability is detected in the resolver itself, before returning a
marker, so the SDK never raises ``MISSING_REQUIRED_CLIENT_CAPABILITY``: the resolver returns
a plain fallback value and the call runs with ``confirm`` as passed (today's confirm error).

Fail toward today's behavior (S4/S5): no ``Context``, no declared elicitation capability, or
any failure while asking all leave the call exactly as it was. On the legacy path an
unanswered request stops waiting after :data:`ELICITATION_TIMEOUT_SECONDS` (S6) and every
send failure or timeout logs one warning naming the tool and the failure kind, never the
argument values (S10).
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from inspect import Parameter, Signature
from typing import Annotated, Any, get_args, get_origin

import anyio
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.types import CallToolResult
from mcp_types.version import is_version_at_least
from pydantic import BaseModel

from ..credentials import contains_credential

__all__ = [
    "ApprovalRequest",
    "ELICITATION_TIMEOUT_SECONDS",
    "active_context",
    "cancelled_result",
    "describe_call",
    "gate_confirm",
    "resolve_marker_annotations",
]

_log = logging.getLogger(__name__)

#: S4: the verbatim cancellation envelope of every non-approving outcome.
CANCELLED_MESSAGE = "Cancelled by the user"

#: S6: how long the legacy gate waits for the client's answer before taking the fallback.
ELICITATION_TIMEOUT_SECONDS = 300

#: First protocol revision that carries elicitation inside ``InputRequiredResult``.
_INPUT_REQUIRED_VERSION = "2026-07-28"

#: S3: the longest value rendered before the message abbreviates it.
_MAX_VALUE_CHARS = 60

_REDACTED = "<redacted>"

#: S3: argument names whose *value* is a credential, never shown.
_CREDENTIAL_KEYS = frozenset({"connection_string", "connection_ref"})

#: S3: any argument name containing one of these fragments is a credential, never shown.
_CREDENTIAL_KEY_FRAGMENTS = ("password", "pwd", "secret", "token")

#: The union members the SDK injects into the gate's resolved parameter.
_ELICITATION_OUTCOMES = (AcceptedElicitation, DeclinedElicitation, CancelledElicitation)

#: The request Context of the current call. The resolver runs before the tool wrapper and
#: sets this so the wrapper can still forward the real ``Context`` when the SDK overwrites
#: the marked ``ctx`` parameter with the resolved outcome (``Tool.run`` applies resolvers
#: after the injected context). AnyIO copies the context into the tool's worker thread.
_current_context: ContextVar[Context | None] = ContextVar("ms_access_mcp_confirm_context", default=None)


class ApprovalRequest(BaseModel):
    """The one question the gate asks: a single required boolean (S5)."""

    approve: bool


def resolve_marker_annotations(fn: Any) -> dict[str, Any]:
    """Return the ``Annotated[..., Resolve(...)]`` hints of *fn*.

    Registration wrappers rebuild ``__annotations__`` and must carry these entries so the
    SDK still finds the resolver on the final registered callable. Reading the wrapper's own
    annotations (never ``__wrapped__``) matches the SDK's
    ``typing.get_type_hints`` discovery (``mcp/server/mcpserver/resolve.py:210``).
    """
    annotations = getattr(fn, "__annotations__", None)
    if not isinstance(annotations, Mapping):
        return {}
    marked: dict[str, Any] = {}
    for name, annotation in annotations.items():
        if get_origin(annotation) is Annotated and any(
            isinstance(metadata, Resolve) for metadata in get_args(annotation)[1:]
        ):
            marked[name] = annotation
    return marked


def active_context(value: Any) -> Any:
    """Return the request ``Context`` when *value* is the gate's resolved outcome.

    The SDK injects the resolver outcome into the ``ctx`` parameter (the marked parameter),
    overwriting the context it injected directly; the resolver records the real context in
    :data:`_current_context`. A direct call (no resolver) passes the context unchanged.
    """
    if isinstance(value, _ELICITATION_OUTCOMES):
        return _current_context.get()
    return value


def gate_confirm(fn: Any, *, title: str) -> Any:
    """Return the confirm-gated wrapper of *fn* (S1-S5), or *fn* itself when it has no ``confirm``.

    Args:
        fn: A tool callable whose signature already carries the shared result envelope
            (:func:`ms_access_mcp.mcp_tools._registry.attach_result_envelope` prepared it).
        title: The tool's published display title, named in the elicitation message.

    Returns:
        The wrapper to register, or *fn* unchanged when the tool takes no ``confirm``.
    """
    if "confirm" not in inspect.signature(fn).parameters:
        return fn
    # Keep every marker the tool's own wrapper declared; the confirm marker is added
    # on the injected ``ctx`` parameter below.
    inherited_markers = resolve_marker_annotations(fn)
    # A tool that already declares an injected context (``transfer_data``) must still
    # receive it, so the wrapper forwards the one the resolver sees.
    context_name = find_context_parameter(fn)
    # The signature the registry prepared publishes the tool's arguments and the shared
    # ``outputSchema``; ``functools.wraps`` copies it, and assigning it again keeps that
    # contract independent of ``__dict__`` propagation.
    prepared_signature = getattr(fn, "__signature__", None)
    published_signature = prepared_signature
    if published_signature is None:
        try:
            published_signature = inspect.signature(fn)
        except (TypeError, ValueError):
            published_signature = None
    if published_signature is not None:
        parameters = list(published_signature.parameters.values())
        # The marked parameter is the injected ``ctx`` every gated wrapper already
        # accepts. It is skipped from the input schema because the SDK finds ``ctx`` as
        # the context parameter and because ``Resolve`` marks it as resolved.
        if context_name is not None and context_name != "ctx":
            parameters = [parameter for parameter in parameters if parameter.name != context_name]
        if "ctx" not in published_signature.parameters:
            parameters.append(Parameter("ctx", Parameter.KEYWORD_ONLY, default=None, annotation=Context | None))
        published_signature = published_signature.replace(parameters=parameters)
    resolved_names = set(inherited_markers) | {context_name, "ctx"}
    argument_names = (
        [
            parameter.name
            for parameter in published_signature.parameters.values()
            if parameter.name not in resolved_names
        ]
        if published_signature is not None
        else [name for name in inspect.signature(fn).parameters if name not in resolved_names]
    )
    resolver = _make_resolver(title, argument_names)
    approval_annotation = Annotated[
        AcceptedElicitation[ApprovalRequest] | DeclinedElicitation | CancelledElicitation | Context | None,
        Resolve(resolver),
    ]

    @functools.wraps(fn)
    def wrapper(*args: Any, ctx: Any = None, **kwargs: Any) -> Any:
        outcome = ctx if isinstance(ctx, _ELICITATION_OUTCOMES) else None
        actual_context = active_context(ctx)
        if outcome is not None:
            if not isinstance(outcome, AcceptedElicitation):
                return cancelled_result()
            data = outcome.data
            if isinstance(data, ApprovalRequest):
                if data.approve is not True:
                    return cancelled_result()
                # Approval only replaces ``confirm``; every later gate still applies.
                kwargs["confirm"] = True
            # Any other plain resolver value is the fallback: keep ``confirm`` as passed.
        if context_name is not None:
            kwargs[context_name] = actual_context
        return fn(*args, **kwargs)

    if published_signature is not None:
        setattr(wrapper, "__signature__", published_signature)
    # The SDK reads the registered callable's own hints for both context injection and
    # ``Resolve(...)`` discovery, so every marker lives on the wrapper itself: the
    # confirm marker on ``ctx`` plus any marker the tool's own wrapper declared.
    annotations = dict(inherited_markers)
    annotations["ctx"] = approval_annotation
    wrapper.__annotations__ = annotations
    return wrapper


def _make_resolver(title: str, argument_names: Sequence[str]) -> Any:
    """Build the per-tool resolver that asks the question on either protocol path."""

    async def resolver(**kwargs: Any) -> Any:
        context = kwargs.pop("ctx", None)
        if isinstance(context, Context):
            _current_context.set(context)
        else:
            context = None
        if kwargs.get("confirm") is True:
            return None
        if context is None or not _supports_elicitation(context):
            return None
        message = describe_call(title, kwargs)
        if _uses_input_required(context.protocol_version):
            # Modern MRTR: the SDK batches this question into ``InputRequiredResult`` and
            # resumes the resolver with the client's answer on the retry round.
            return Elicit(message, ApprovalRequest)
        try:
            result = await _elicit_under_deadline(context, message)
        except TimeoutError:
            # S6/S10: the deadline elapsed. One warning names the tool and the kind; the
            # fallback leaves the call exactly as today.
            _log.warning("confirm gate could not ask for %r: timeout", title)
            return None
        except Exception as exc:
            # S10: the kind of failure only, never the argument values.
            _log.warning("confirm gate could not ask for %r: %s", title, type(exc).__name__)
            return None
        if getattr(result, "action", None) != "accept":
            return ApprovalRequest(approve=False)
        data = getattr(result, "data", None)
        return ApprovalRequest(approve=getattr(data, "approve", None) is True)

    # The resolver receives the real Context and the tool arguments by name; the SDK reads
    # this signature with ``inspect.signature`` and the resolver's own hints.
    setattr(
        resolver,
        "__signature__",
        Signature(
            parameters=[
                Parameter("ctx", Parameter.KEYWORD_ONLY, annotation=Context),
                *(Parameter(name, Parameter.KEYWORD_ONLY) for name in argument_names),
            ]
        ),
    )
    setattr(resolver, "__annotations__", {"ctx": Context})
    return resolver


def _uses_input_required(protocol_version: str | None) -> bool:
    """Match the SDK's MRTR switch: elicitation rides ``InputRequiredResult`` at 2026-07-28+."""
    return protocol_version is not None and is_version_at_least(protocol_version, _INPUT_REQUIRED_VERSION)


async def _elicit_under_deadline(ctx: Context, message: str) -> Any:
    """Await the client's answer on the legacy path, bounded by the S6 deadline.

    The resolver runs on the event loop, so the ``anyio.fail_after`` scope bounds the await
    directly. On expiry the cancel scope raises ``TimeoutError`` *and* cancels the pending
    ``elicitation/create``: the SDK then writes the courtesy ``notifications/cancelled`` and
    drops its waiter (``mcp.shared.jsonrpc_dispatcher`` abandon path), so the session stays
    usable.

    Args:
        ctx: The tool's injected ``Context``.
        message: The already-redacted question.

    Returns:
        The client's ``ElicitationResult``.

    Raises:
        TimeoutError: When the client did not answer within the deadline.
    """
    with anyio.fail_after(ELICITATION_TIMEOUT_SECONDS):
        return await ctx.elicit(message, ApprovalRequest)


def cancelled_result() -> CallToolResult:
    """Return S4's exact cancellation result, mapped by the shared result adapter."""
    # Local import: ``core`` imports ``_registry``, which imports this module.
    from .core import to_mcp_result

    return to_mcp_result({"success": False, "error": CANCELLED_MESSAGE})


def describe_call(title: str, arguments: Mapping[str, Any]) -> str:
    """Return the elicitation message for one call (S5).

    The message names the tool's display title and, when the call has one, the database
    path. Every value is abbreviated (including the path), and no credential value is
    ever rendered: credential-named arguments (``connection_string``, ``connection_ref``
    and any name containing ``password``, ``pwd``, ``secret`` or ``token``) are replaced,
    nested keys are treated the same way, and a value that itself looks like a credential
    (:func:`ms_access_mcp.credentials.contains_credential`) is replaced too - the ``path``
    value included.

    Args:
        title: The tool's display title, for example ``"Upload Schema"``.
        arguments: The validated call arguments.

    Returns:
        A short question, for example ``"Approve Upload Schema? path=My Db.accdb, params=..."``.
    """
    details: list[str] = []
    path = arguments.get("path")
    if isinstance(path, str) and path:
        # The path goes through the same screening as every other value, so a
        # credential-shaped path is redacted; an ordinary path stays abbreviated.
        details.append(f"path={_describe_value('path', path)}")
    for key in sorted(arguments):
        if key in {"confirm", "path"}:
            continue
        details.append(f"{key}={_describe_value(key, arguments[key])}")
    suffix = f" {', '.join(details)}" if details else ""
    return f"Approve {title}?{suffix}"


def _supports_elicitation(ctx: Context | None) -> bool:
    """Return whether *ctx* is a live request whose client declared elicitation (S5)."""
    if ctx is None:
        return False
    try:
        capabilities = ctx.client_capabilities
    except Exception:
        # No request context (a direct/CLI call): nothing to ask.
        return False
    return capabilities is not None and capabilities.elicitation is not None


def _describe_value(key: str, value: Any) -> str:
    """Render one argument value, redacted when it is a credential and always abbreviated."""
    if _is_credential_key(key):
        return _REDACTED
    return _abbreviate(_sanitize(value))


def _sanitize(value: Any) -> Any:
    """Recursively replace credential values inside *value* (S5)."""
    if isinstance(value, Mapping):
        return {str(key): _REDACTED if _is_credential_key(str(key)) else _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str) and contains_credential(value):
        return _REDACTED
    return value


def _is_credential_key(key: str) -> bool:
    """Return whether an argument or params key names a credential (S5)."""
    lowered = key.casefold()
    return lowered in _CREDENTIAL_KEYS or any(fragment in lowered for fragment in _CREDENTIAL_KEY_FRAGMENTS)


def _abbreviate(value: Any) -> str:
    """Render *value* as one short line, truncated at :data:`_MAX_VALUE_CHARS`."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    if len(text) > _MAX_VALUE_CHARS:
        return text[: _MAX_VALUE_CHARS - 3] + "..."
    return text
