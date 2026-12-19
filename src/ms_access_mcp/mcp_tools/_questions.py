"""Shared choice-question resolver for tools that ask for a missing input.

Specs ``odd/tasks/mrtr-questions.md`` (T1/S1-S3, S6-S8) and T2. A tool wrapped
with :func:`with_questions` gets one hidden ``Resolve`` parameter per question:
the SDK fills each by running its resolver before the tool body and skips the
parameter from the published ``inputSchema``, so ``tools/list`` is unchanged. On
``2025-11-25`` the resolver asks mid-call bounded by the same 300 s deadline as the
confirm gate; on ``2026-07-28`` it returns an SDK ``Elicit`` marker, so independent
questions are batched into one ``InputRequiredResult`` round.

Every failure falls toward today's behavior (S6): a client without the form
elicitation capability, no request context, or a failed legacy ask makes the
resolver return a plain skip value, never ``MISSING_REQUIRED_CLIENT_CAPABILITY``,
and the tool body sees the input exactly as the caller passed it. Decline, cancel
or an invalid/unknown answer returns the shared cancellation envelope without
running the body.
"""

from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from inspect import Parameter, Signature
from typing import Annotated, Any, Literal, get_args, get_origin

import anyio
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.mcpserver.utilities.context_injection import find_context_parameter
from mcp_types.version import is_version_at_least
from pydantic import BaseModel, create_model

from ._elicitation import (
    ELICITATION_TIMEOUT_SECONDS,
    cancelled_result,
    resolve_marker_annotations,
)

__all__ = [
    "Question",
    "QuestionBinding",
    "apply_questions",
    "choice_binding",
    "with_questions",
]

_log = logging.getLogger(__name__)

_INPUT_REQUIRED_VERSION = "2026-07-28"


class _Skipped:
    """The resolver asked nothing (no capability, no question needed, or fallback)."""


class _Cancelled:
    """The client declined, cancelled, or answered with an unknown value."""


_SKIPPED = _Skipped()
_CANCELLED = _Cancelled()


@dataclass(frozen=True)
class Question:
    """One elicitation question and the answer model the SDK validates against."""

    message: str
    schema: type[BaseModel]
    field: str


@dataclass(frozen=True)
class QuestionBinding:
    """How one hidden resolver parameter asks its question and applies the answer.

    ``build`` receives the real request ``Context`` and the validated tool arguments;
    it returns ``None`` when no question is needed. ``validate`` screens the accepted
    answer model (a choice must be one of the offered values); ``apply`` mutates the
    wrapper's keyword arguments when the answer is approved. ``release`` (optional)
    runs once the wrapper has consumed the outcome.
    """

    parameter: str
    build: Callable[[Context, Mapping[str, Any]], Question | None]
    validate: Callable[[Any], bool]
    apply: Callable[[dict[str, Any], Any], None]
    release: Callable[[Mapping[str, Any]], None] | None = None


def _choice_model(field: str, choices: Sequence[str]) -> type[BaseModel]:
    """Return a one-field answer model that enforces *choices* and renders a string enum."""
    values = tuple(choices)
    fields: dict[str, Any] = {
        field: (Literal[values], ...),
    }
    return create_model("ChoiceAnswer", **fields)


def _choices_from_model(model: type[BaseModel], field: str) -> tuple[str, ...]:
    """Read the fixed choice list from the answer model's Literal field."""
    model_fields = getattr(model, "model_fields", {})
    field_info = model_fields.get(field)
    if field_info is None:
        return ()
    annotation = field_info.annotation
    if get_origin(annotation) is not Literal:
        return ()
    return tuple(str(value) for value in get_args(annotation))


def _allowed_choices(data: Any, field: str) -> tuple[str, ...]:
    """Read the fixed choice list enforced by the answer model."""
    return _choices_from_model(type(data), field)


def _has_invalid_choice(context: Context, question: Question) -> bool:
    """Detect an invalid retry answer before the SDK rejects it as a protocol error.

    The answer model enforces the enum itself, so the SDK would raise a ToolError on
    an unknown value. Returning the shared cancellation sentinel keeps the established
    unknown-answer-is-no-approval behavior on ``2026-07-28`` as well.
    """
    allowed = _choices_from_model(question.schema, question.field)
    if not allowed:
        return False
    responses = getattr(context, "input_responses", None)
    if not isinstance(responses, Mapping):
        return False
    for answer in responses.values():
        if getattr(answer, "action", None) != "accept":
            continue
        content = getattr(answer, "content", None)
        if isinstance(content, Mapping) and question.field in content:
            value = content[question.field]
            if not isinstance(value, str) or value not in allowed:
                return True
    return False


def choice_binding(
    *,
    parameter: str,
    field: str,
    ask: Callable[[Mapping[str, Any]], tuple[str, Sequence[str]] | None],
    apply: Callable[[dict[str, Any], str], None],
) -> QuestionBinding:
    """Build a binding for a one-choice question with a constrained enum schema.

    Args:
        parameter: Hidden resolver parameter name (skipped from ``inputSchema``).
        field: Answer field name published in the question schema.
        ask: Given the validated tool arguments, return ``(message, choices)`` or
            ``None`` when no question is needed.
        apply: Apply the chosen string to the wrapper's keyword arguments.

    Returns:
        The binding handed to :func:`with_questions`.
    """

    def _build(_context: Context, arguments: Mapping[str, Any]) -> Question | None:
        asked = ask(arguments)
        if asked is None:
            return None
        message, choices = asked
        values = tuple(dict.fromkeys(str(choice) for choice in choices))
        if not values:
            return None
        return Question(message=message, schema=_choice_model(field, values), field=field)

    def _validate(data: Any) -> bool:
        value = getattr(data, field, None)
        return isinstance(value, str) and value in _allowed_choices(data, field)

    def _apply(arguments: dict[str, Any], data: Any) -> None:
        value = getattr(data, field, None)
        if isinstance(value, str):
            apply(arguments, value)

    return QuestionBinding(
        parameter=parameter,
        build=_build,
        validate=_validate,
        apply=_apply,
    )


def _supports_form_elicitation(context: Context | None) -> bool:
    """Match the SDK's form-elicitation capability check before asking (S6)."""
    if context is None:
        return False
    try:
        capabilities = context.client_capabilities
    except Exception:
        return False
    if capabilities is None:
        return False
    elicitation = capabilities.elicitation
    if elicitation is None:
        return False
    return elicitation.form is not None or elicitation.url is None


def _uses_input_required(protocol_version: str | None) -> bool:
    """Match the SDK's MRTR switch: elicitation rides ``InputRequiredResult`` at 2026-07-28+."""
    return protocol_version is not None and is_version_at_least(protocol_version, _INPUT_REQUIRED_VERSION)


async def _elicit_under_deadline(context: Context, question: Question) -> Any:
    """Ask one question on the legacy path, bounded by the confirm gate's deadline."""
    with anyio.fail_after(ELICITATION_TIMEOUT_SECONDS):
        return await context.elicit(question.message, question.schema)


def _make_resolver(binding: QuestionBinding, argument_names: Sequence[str], title: str) -> Any:
    """Build the per-question resolver that asks on either protocol path."""

    async def resolver(**kwargs: Any) -> Any:
        context = kwargs.pop("ctx", None)
        if not isinstance(context, Context) or not _supports_form_elicitation(context):
            return _SKIPPED
        question = binding.build(context, kwargs)
        if question is None:
            return _SKIPPED
        if _uses_input_required(context.protocol_version):
            if _has_invalid_choice(context, question):
                return _CANCELLED
            return Elicit(question.message, question.schema)
        try:
            result = await _elicit_under_deadline(context, question)
        except TimeoutError:
            _log.warning("question gate could not ask for %r: timeout", title)
            return _SKIPPED
        except ValueError:
            return _CANCELLED
        except Exception as exc:
            _log.warning("question gate could not ask for %r: %s", title, type(exc).__name__)
            return _SKIPPED
        if getattr(result, "action", None) != "accept":
            return _CANCELLED
        data = getattr(result, "data", None)
        if data is None or not binding.validate(data):
            return _CANCELLED
        return data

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


_BINDINGS_ATTR = "__question_bindings__"


def with_questions(fn: Any, bindings: Sequence[QuestionBinding], *, name: str) -> Any:
    """Declare the questions *fn* can ask, returning *fn* with its signature untouched.

    The module-level tool function stays the declared tool function (its signature and
    ``__annotations__`` are never mutated); :func:`apply_questions` runs at registration
    and wraps it for the published tool.

    Args:
        fn: Tool callable declared in its profile module.
        bindings: Questions the tool can ask.
        name: Tool name, used only in failure logging.

    Returns:
        *fn* itself, carrying the declared bindings.
    """
    if bindings:
        setattr(fn, _BINDINGS_ATTR, (name, tuple(bindings)))
    return fn


def apply_questions(fn: Any, *, name: str) -> Any:
    """Return *fn* wrapped with its declared questions, or *fn* unchanged when none."""
    declared = getattr(fn, _BINDINGS_ATTR, None)
    if not isinstance(declared, tuple) or len(declared) != 2:
        return fn
    stored_name, bindings = declared
    if not bindings:
        return fn
    return _wrap_questions(fn, bindings, name=stored_name or name)


def _wrap_questions(fn: Any, bindings: Sequence[QuestionBinding], *, name: str) -> Any:
    """Wrap *fn* so each binding asks its question through an SDK resolver.

    The wrapper's ``__signature__`` adds one hidden parameter per binding and its
    own ``__annotations__`` carries every ``Resolve`` marker so the registration
    wrappers can preserve them.
    """
    if not bindings:
        return fn
    prepared_signature = getattr(fn, "__signature__", None)
    if prepared_signature is None:
        try:
            prepared_signature = inspect.signature(fn, eval_str=True)
        except (TypeError, ValueError):
            prepared_signature = inspect.signature(fn)
    published_signature = prepared_signature
    context_name = find_context_parameter(fn)
    hidden_names = {binding.parameter for binding in bindings}
    argument_names = [
        parameter.name
        for parameter in published_signature.parameters.values()
        if parameter.name not in hidden_names and parameter.name != context_name
    ]

    marker_annotations: dict[str, Any] = {}
    for binding in bindings:
        resolver = _make_resolver(binding, argument_names, name)
        marker_annotations[binding.parameter] = Annotated[
            AcceptedElicitation[Any] | DeclinedElicitation | CancelledElicitation | None,
            Resolve(resolver),
        ]

    parameters = list(published_signature.parameters.values())
    hidden_parameters = [
        Parameter(
            binding.parameter,
            Parameter.POSITIONAL_OR_KEYWORD,
            default=None,
            annotation=marker_annotations[binding.parameter],
        )
        for binding in bindings
    ]
    if context_name is not None and context_name in published_signature.parameters:
        insert_at = list(published_signature.parameters).index(context_name)
    else:
        insert_at = len(parameters)
    parameters = parameters[:insert_at] + hidden_parameters + parameters[insert_at:]
    published_signature = published_signature.replace(parameters=parameters)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        outcomes: dict[str, Any] = {binding.parameter: kwargs.pop(binding.parameter, None) for binding in bindings}
        accepted: list[tuple[QuestionBinding, Any]] = []
        cancelled = False
        for binding in bindings:
            outcome = outcomes[binding.parameter]
            if outcome is None:
                continue
            if not isinstance(outcome, AcceptedElicitation):
                cancelled = True
                continue
            data = outcome.data
            if isinstance(data, _Cancelled):
                cancelled = True
                continue
            if isinstance(data, _Skipped) or data is None:
                continue
            if not binding.validate(data):
                cancelled = True
                continue
            accepted.append((binding, data))
        try:
            if cancelled:
                return cancelled_result()
            for binding, data in accepted:
                binding.apply(kwargs, data)
            return fn(*args, **kwargs)
        finally:
            for binding in bindings:
                if binding.release is not None:
                    binding.release(kwargs)

    setattr(wrapper, "__signature__", published_signature)
    annotations = resolve_marker_annotations(fn)
    if context_name is not None:
        annotations[context_name] = Context | None
    annotations.update(marker_annotations)
    wrapper.__annotations__ = annotations
    return wrapper
