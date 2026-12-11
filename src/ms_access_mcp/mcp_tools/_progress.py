"""Progress reporting shared by the long-running tools (spec C4/S1).

A tool call may ask for ``notifications/progress`` by sending a progress token in
``params._meta.progressToken``. The server-side ``Context.report_progress`` coroutine
sends one notification — and is a no-op when the request carried no token.

Our tool functions are **synchronous**, so the SDK runs them on an AnyIO worker
thread (:meth:`anyio.to_thread.run_sync` in
``mcp/server/mcpserver/utilities/func_metadata.py``), while ``report_progress`` needs
the event loop. :func:`report_progress` bridges the two with
:func:`anyio.from_thread.run`, which is only valid from a thread started by
``to_thread.run_sync`` — exactly the thread a sync tool runs on.

Sending is best effort (S1): a missing context, a missing token, a non-worker thread
and any failure raised while sending all leave the tool result untouched. The
application layer never learns about MCP: tools pass it a plain
``Callable[[int, int, str], None]`` built by :func:`progress_callback`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import anyio

if TYPE_CHECKING:
    from mcp.server.mcpserver import Context

__all__ = ["ProgressCallback", "progress_callback", "report_progress"]

#: A layer-agnostic progress sink: ``(progress, total, message)``.
ProgressCallback = Callable[[int, int, str], None]

_log = logging.getLogger(__name__)


def report_progress(
    ctx: Context | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """Report ``progress`` of ``total`` for the current request; never raises (S1).

    Args:
        ctx: The tool's injected ``Context``, or ``None`` when the tool was called
            directly (CLI, tests) instead of through an MCP request.
        progress: Current progress value.
        total: Optional total, for example the number of tables to transfer.
        message: Optional human-readable message naming the current step.
    """
    if ctx is None:
        return
    try:
        request_context = ctx.request_context
    except Exception:
        # No request context: a direct/CLI call, nothing to report to.
        return
    if not _has_progress_token(request_context):
        # The caller did not ask for progress (S1): send nothing at all.
        return
    try:
        # Blocks the worker thread until the coroutine has run on the event loop, so
        # the notification is sent before the tool moves on (S1).
        anyio.from_thread.run(ctx.report_progress, progress, total, message)
    except Exception:  # pragma: no cover - defensive: progress must never fail the tool
        _log.debug("progress notification could not be sent", exc_info=True)


def progress_callback(ctx: Context | None) -> ProgressCallback | None:
    """Return a sync ``(progress, total, message)`` sink bound to ``ctx``, or ``None``.

    ``None`` means "nothing can be reported" — no context, no request, no progress
    token — so a caller can pass the result straight to the application layer, which
    then skips progress entirely.

    Args:
        ctx: The tool's injected ``Context`` or ``None``.

    Returns:
        A callback forwarding to :func:`report_progress`, or ``None``.
    """
    if not _can_report(ctx):
        return None

    def _report(progress: int, total: int, message: str) -> None:
        report_progress(ctx, progress, total, message)

    return _report


def _can_report(ctx: Context | None) -> bool:
    """Return whether ``ctx`` can carry a progress notification at all."""
    if ctx is None:
        return False
    try:
        request_context = ctx.request_context
    except Exception:
        return False
    return _has_progress_token(request_context)


def _has_progress_token(request_context: Any) -> bool:
    """Return whether the request carries ``params._meta.progressToken``."""
    meta = getattr(request_context, "meta", None)
    if meta is None:
        return False
    token: Any
    if isinstance(meta, Mapping):
        token = meta.get("progress_token")
    else:  # pragma: no cover - a future model-shaped _meta
        token = getattr(meta, "progress_token", None)
    return token is not None
