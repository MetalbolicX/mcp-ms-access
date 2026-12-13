"""Confirm-gate elicitation: ask the human instead of failing when ``confirm`` is missing.

Spec ``odd/tasks/elicitation-confirm.md`` (C1/S1-S5). Every write tool already refuses
to act unless it is called with ``confirm=True``; this module lets such a call *ask*
instead of refusing: the server sends one ``elicitation/create`` with a single required
boolean, and only an accepted approval is turned into ``confirm=True`` for the real call.

The gate is **central**, at registration (:func:`ms_access_mcp.mcp_tools._registry.register_tools`):
:func:`gate_confirm` returns a wrapper for every non-``READ_ONLY`` tool whose signature has
a ``confirm`` parameter, so no tool body, ``WritePolicy`` or environment gate changes. The
wrapper publishes the signature the registry prepared - the original function's parameters
plus ``Annotated[CallToolResult, ResultEnvelope]`` as the return - because the registry sets
``__signature__`` on the callable it hands over, and ``inspect.signature`` reads that before
it would follow ``__wrapped__`` (``mcp/server/mcpserver/utilities/func_metadata.py:322``).
``functools.wraps`` copies that attribute together with the original's ``__dict__``. Its own
``__annotations__`` holds only the injected ``ctx``, which the SDK finds with
``typing.get_type_hints`` (``.../context_injection.py:27``) and keeps out of the input
schema with ``skip_names`` (``.../tools/base.py:89,99-105``).

Fail toward today's behavior (S5): no ``Context``, no declared elicitation capability, a
non-worker thread, or any failure while sending all leave the call exactly as it was -
the tool runs with ``confirm`` as passed and the caller sees the existing confirm error.
An unanswered request stops waiting after :data:`ELICITATION_TIMEOUT_SECONDS` (S8) and
takes the same fallback, and every send failure or timeout logs one warning naming the
tool and the failure kind, never the argument values (S10).
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from collections.abc import Mapping
from typing import Any

import anyio
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp.types import CallToolResult
from pydantic import BaseModel

from ..credentials import contains_credential

__all__ = [
    "ApprovalRequest",
    "ELICITATION_TIMEOUT_SECONDS",
    "cancelled_result",
    "describe_call",
    "elicit_approval",
    "gate_confirm",
]

_log = logging.getLogger(__name__)

#: S4: the verbatim cancellation envelope of every non-approving outcome.
CANCELLED_MESSAGE = "Cancelled by the user"

#: S8: how long the gate waits for the client's answer before taking the S5 fallback.
ELICITATION_TIMEOUT_SECONDS = 300

#: S3: the longest value rendered before the message abbreviates it.
_MAX_VALUE_CHARS = 60

_REDACTED = "<redacted>"

#: S3: argument names whose *value* is a credential, never shown.
_CREDENTIAL_KEYS = frozenset({"connection_string", "connection_ref"})

#: S3: any argument name containing one of these fragments is a credential, never shown.
_CREDENTIAL_KEY_FRAGMENTS = ("password", "pwd", "secret", "token")


class ApprovalRequest(BaseModel):
    """The one question the gate asks: a single required boolean (S3/S4)."""

    approve: bool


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
    # A tool that already declares an injected context (``transfer_data``) must still
    # receive it, so the wrapper forwards the one the SDK injects into itself.
    context_name = find_context_parameter(fn)
    # The signature the registry prepared publishes the tool's arguments and the shared
    # ``outputSchema``; ``functools.wraps`` copies it, and assigning it again keeps that
    # contract independent of ``__dict__`` propagation.
    prepared_signature = getattr(fn, "__signature__", None)

    @functools.wraps(fn)
    def wrapper(*args: Any, ctx: Context | None = None, **kwargs: Any) -> Any:
        if kwargs.get("confirm") is not True:
            verdict = elicit_approval(ctx, title, kwargs)
            if verdict is False:
                return cancelled_result()
            # ``verdict is None`` means the gate cannot ask (S5): keep ``confirm`` as
            # passed and let the tool's own check produce today's result.
            if verdict is True:
                kwargs["confirm"] = True
        if context_name is not None:
            kwargs[context_name] = ctx
        return fn(*args, **kwargs)

    if prepared_signature is not None:
        setattr(wrapper, "__signature__", prepared_signature)
    # The SDK resolves the injected parameter with ``typing.get_type_hints`` on the
    # registered callable, so the wrapper's own hints must stay resolvable here; the
    # original function's hints resolve in its own module through ``__wrapped__``.
    wrapper.__annotations__ = {"ctx": Context | None}
    return wrapper


def elicit_approval(ctx: Context | None, title: str, arguments: Mapping[str, Any]) -> bool | None:
    """Ask the client to approve the call.

    Args:
        ctx: The tool's injected ``Context``, or ``None`` for a direct/CLI call.
        title: The tool's display title.
        arguments: The validated call arguments, used to describe the call (S3).

    Returns:
        ``True`` for an accepted approval, ``False`` for decline/cancel/no approval
        (S4), and ``None`` when the gate cannot ask and must fall back (S5), including
        when the client did not answer within :data:`ELICITATION_TIMEOUT_SECONDS` (S8).
    """
    if not _supports_elicitation(ctx):
        return None
    message = describe_call(title, arguments)
    try:
        # Sync tools run on an AnyIO worker thread (``func_metadata.call_fn``), so
        # ``from_thread.run`` is what reaches the event loop; the same bridge proves
        # in C4's ``_progress.report_progress``. The helper, not this thread, owns the
        # S8 deadline, so an unanswered request cannot pin the worker forever.
        result = anyio.from_thread.run(_elicit_under_deadline, ctx, message)  # type: ignore[union-attr]
    except TimeoutError:
        # S8/S10: the deadline elapsed. One warning names the tool and the kind; the
        # fallback is S5's (``None``), so the caller sees today's confirm error.
        _log.warning("confirm gate could not ask for %r: timeout", title)
        return None
    except Exception as exc:
        # S10: the kind of failure only, never the argument values.
        _log.warning("confirm gate could not ask for %r: %s", title, type(exc).__name__)
        return None
    if getattr(result, "action", None) != "accept":
        return False
    data = getattr(result, "data", None)
    return getattr(data, "approve", None) is True


async def _elicit_under_deadline(ctx: Context, message: str) -> Any:
    """Await the client's answer, bounded by :data:`ELICITATION_TIMEOUT_SECONDS` (S8).

    Runs on the event loop through ``anyio.from_thread.run``. On expiry the cancel
    scope raises ``TimeoutError`` *and* cancels the pending ``elicitation/create``:
    the SDK then writes the courtesy ``notifications/cancelled`` and drops its waiter
    (``mcp.shared.jsonrpc_dispatcher`` abandon path), so the session stays usable and
    the worker thread blocked in ``from_thread.run`` is released.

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
    """Return the elicitation message for one call (S3).

    The message names the tool's display title and, when the call has one, the database
    path. Every value is abbreviated (including the path), and no credential value is
    ever rendered: credential-named arguments (``connection_string``, ``connection_ref``
    and any name containing ``password``, ``pwd``, ``secret`` or ``token``) are replaced,
    nested keys are treated the same way, and a value that itself looks like a credential
    (:func:`ms_access_mcp.credentials.contains_credential`) is replaced too - the ``path``
    value included (S9).

    Args:
        title: The tool's display title, for example ``"Upload Schema"``.
        arguments: The validated call arguments.

    Returns:
        A short question, for example ``"Approve Upload Schema? path=My Db.accdb, params=..."``.
    """
    details: list[str] = []
    path = arguments.get("path")
    if isinstance(path, str) and path:
        # S9: the path goes through the same screening as every other value, so a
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
    """Recursively replace credential values inside *value* (S3)."""
    if isinstance(value, Mapping):
        return {str(key): _REDACTED if _is_credential_key(str(key)) else _sanitize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(item) for item in value]
    if isinstance(value, str) and contains_credential(value):
        return _REDACTED
    return value


def _is_credential_key(key: str) -> bool:
    """Return whether an argument or params key names a credential (S3)."""
    lowered = key.casefold()
    return lowered in _CREDENTIAL_KEYS or any(fragment in lowered for fragment in _CREDENTIAL_KEY_FRAGMENTS)


def _abbreviate(value: Any) -> str:
    """Render *value* as one short line, truncated at :data:`_MAX_VALUE_CHARS`."""
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    if len(text) > _MAX_VALUE_CHARS:
        return text[: _MAX_VALUE_CHARS - 3] + "..."
    return text
