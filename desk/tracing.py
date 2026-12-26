"""Sentry Agent Tracing for the desk: one trace per company, one span per agent, tool, wait and check.

Nothing is sent unless SENTRY_DSN is set: without `init` the SDK hands out no-op spans. The Google GenAI integration
records every model call that reaches the API (prompt, answer, tokens); this module adds what it cannot know.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
import sentry_sdk
import sentry_sdk.ai
from sentry_sdk.integrations.argv import ArgvIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

RUN_ID = uuid.uuid4().hex[:8]  # groups the traces of one process
_JUDGE_IDS: ContextVar[dict[str, str] | None] = ContextVar("judge_ids", default=None)
_ESCAPED = r"\\+(?:u(?:00a0|20[0-2][0-9a-f])|[nrt])"  # a special space or dash, or a line break, inside JSON text
_GAP = rf"(?:[ ()/\xa0\u2000-\u202f-]|{_ESCAPED})"
_AFTER_LABEL = rf"(?:\W|{_ESCAPED}){{0,5}}"
_BEFORE = r"(\\+(?:u[0-9a-fA-F]{4}|[nrtbf])|(?<!\\))"  # an escape in front of an address stays: JSON remains JSON
_BREAK = rf"(?:\s|{_ESCAPED}){{0,3}}"
_PRIVATE = [
    (re.compile(rf"{_BEFORE}[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), r"\1[email]"),
    # an address that the PDF text split at the @; "1,000 shares @ Rs.10.50" is not one
    (re.compile(rf"{_BEFORE}[\w.+-]+{_BREAK}@{_BREAK}[\w-]+(?:\.[\w-]+)*\.[a-z]{{2,}}\b"), r"\1[email]"),
    (
        re.compile(
            rf"(?i)(?:\+ ?91(?:(?:{_GAP}|\s){{0,3}}\d){{10}}(?!\d)"  # an Indian number, or one with a phone label
            rf"|(?:\b|(?<=\\[nrt]))(?:tele(?:phone|fax)?|phone|ph|tel|fax|mob(?:ile)?|epabx)\b{_AFTER_LABEL}"
            rf"(?:(?:nos?|number)\b{_AFTER_LABEL})?"
            rf"\d(?:\d|{_GAP}){{6,}}\d)(?: ?(?:[,/&]|&amp;) ?\d(?:\d|{_GAP}){{5,}}\d)*"
        ),
        "[phone]",
    ),
    (
        re.compile(
            r"(?i)(?:[a-z]:[\\/]+users[\\/]+[^\\/\"\n]{1,64}|/(?:home|users)/(?:[^/\"\n]{1,64}(?=/)|[^/\s\"']+))"
        ),
        "~",
    ),
]
_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GNANI_API_KEY", "NVIDIA_API_KEY", "SENTRY_AUTH_TOKEN")
_DROPPED = ("abs_path", "process.command_args")  # they name folders of the machine that runs the desk


def init(**options: Any) -> bool:
    """Start Sentry when SENTRY_DSN is set. Prompts quote public filings, so they are sent, without contact details.

    Nothing about visitors or this machine is sent: web requests are not traced, and `_clean` sees every span and event.
    """
    options.setdefault("dsn", os.environ.get("SENTRY_DSN"))
    if not options["dsn"]:
        return False
    off = {"mode": "off"}
    sentry_sdk.init(
        traces_sample_rate=1.0,
        integrations=[GoogleGenAIIntegration()],
        disabled_integrations=[ArgvIntegration, FastApiIntegration, StarletteIntegration],
        server_name="desk",
        before_send=lambda event, _hint: _clean(event),
        before_send_span=lambda span, _hint: _clean_span(span),
        data_collection={
            "gen_ai": {"inputs": True, "outputs": True},
            "user_info": False,
            "cookies": off,
            "http_headers": {"request": off},
            "http_bodies": [],
            "url_query_params": off,
            "stack_frame_variables": False,
        },
        **options,
    )
    return True


def _clean(value: Any) -> Any:
    """Copy a span or event without contact details, API keys, local folders or the command line."""
    if isinstance(value, str):
        for name in _KEYS:
            if key := os.environ.get(name, "").strip():
                value = value.replace(key, "[key]")
        for pattern, label in _PRIVATE:
            value = pattern.sub(label, value)
        return value
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if k not in _DROPPED}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _clean_span(span: dict) -> dict:
    """Clean a span, or empty it when that fails: the SDK would send the original after an error here."""
    try:
        return _clean(span)
    except Exception:
        return {**span, "name": "span removed: cleaning failed", "attributes": {}}


def span(name: str, op: str, **attributes: Any):
    """Start a child span; attributes are stored under `finzeta.`."""
    return sentry_sdk.start_span(name=name, attributes={"sentry.op": op, **_named(attributes)})


def note(**attributes: Any) -> None:
    """Add `finzeta.` attributes to the span that is open now."""
    current = sentry_sdk.get_current_span()
    if current is not None:
        current.set_attributes(_named(attributes))


def failed(error: Exception | str) -> None:
    """Mark the open span as failed when the desk carries on: after an error it handled, or for a reason it names."""
    current = sentry_sdk.get_current_span()
    if current is not None:
        current.status = "error"
        current.set_attribute("error.type", error if isinstance(error, str) else type(error).__name__)


@contextmanager
def company_run(step: str, company: str, *, conversation: str | None = None) -> Iterator[None]:
    """Open a new trace for one company; its steps share a conversation id, so Sentry shows them as one session.

    A step of a later process can name the conversation it belongs to.
    """
    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        sentry_sdk.ai.set_conversation_id(conversation or f"{RUN_ID}-{re.sub(r'[^A-Za-z0-9]+', '-', company)}")
        attributes = {"sentry.op": "desk.company", **_named({"company": company, "run_id": RUN_ID})}
        with sentry_sdk.start_span(name=f"{step} {company}", attributes=attributes, parent_span=None):
            yield


@contextmanager
def judge_ids() -> Iterator[dict[str, str]]:
    """Collect the sampled Judge span for this call only, including when companies run concurrently."""
    ids: dict[str, str] = {}
    token = _JUDGE_IDS.set(ids)
    try:
        yield ids
    finally:
        _JUDGE_IDS.reset(token)


@contextmanager
def agent(name: str, company: str, *, links: list[dict[str, str]] | None = None) -> Iterator[None]:
    """Wrap one agent's work; every span inside carries the agent's name. Links point at spans of other traces."""
    with sentry_sdk.new_scope() as scope:
        scope.set_attribute("gen_ai.agent.name", name)
        attributes = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": name,
            **_named({"company": company}),
        }
        with sentry_sdk.start_span(name=f"invoke_agent {name}", attributes=attributes, links=links) as current:
            if name == "Judge" and current.sampled and (ids := _JUDGE_IDS.get()) is not None:
                ids.update(trace_id=current.trace_id, judge_span_id=current.span_id)
            yield


@contextmanager
def decision(wanted: str, state: str, questions: dict[str, dict]) -> Iterator[Any]:
    """Record a verdict as Sentry's own decision span: the file, the questions, who was asked, and who answered.

    It is no parent of the model calls, so their place in the trace stays as it is, and it carries no tokens: they are
    already counted on those calls.
    """
    asked = [{"type": "evaluation", "state": state, "questions": questions}]
    attributes = {
        "sentry.op": "gen_ai.decide",
        "gen_ai.operation.name": "decide",
        "gen_ai.request.model": wanted,
        "gen_ai.input.messages": json.dumps(asked),
    }
    with sentry_sdk.start_span(name=f"decide {wanted}", attributes=attributes, active=False) as current:
        yield current


def decided(current: Any, model: str, answers: dict[str, dict]) -> None:
    """Add the answers to a decision span, and the model that really gave them."""
    current.set_attribute("gen_ai.response.model", model)
    current.set_attribute("gen_ai.output.messages", json.dumps([{"type": "evaluation", "answers": answers}]))


@contextmanager
def attempt(number: int, requested: str, model: str) -> Iterator[None]:
    """Mark the model call made inside with its attempt number and the model the agent asked for."""
    with sentry_sdk.new_scope() as scope:
        scope.set_attributes(_named({"attempt": number, "model_requested": requested, "fallback": model != requested}))
        yield


@contextmanager
def tool(name: str, description: str, arguments: dict, call_id: str | None = None) -> Iterator[Any]:
    """Wrap one tool call; the caller sets the result on the yielded span."""
    attributes = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.tool.description": description,
        "gen_ai.tool.call.arguments": json.dumps(arguments, default=str),
        **({"gen_ai.tool.call.id": call_id} if call_id else {}),
    }
    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes=attributes) as s:
        yield s


def _call_started(_request: httpx.Request) -> None:
    """Count the call as unanswered until an answer arrives: a timeout or a hang-up leaves this in place."""
    sentry_sdk.get_current_scope().set_attribute("error.type", "no_response")


def _call_answered(response: httpx.Response) -> None:
    """Give a refused or unfinished model call its cause. The SDK marks the call as failed, but does not say why.

    The scope is the one `attempt` opened, so the cause reaches this call's spans and no others.
    """
    response.read()  # an answer that breaks off raises here and stays unanswered; the client reads it again from memory
    scope = sentry_sdk.get_current_scope()
    if response.status_code < 400:
        scope.remove_attribute("error.type")
        return
    spent = response.status_code == 429 and "PerDay" in response.text
    scope.set_attribute("error.type", "429_per_day" if spent else str(response.status_code))


HTTP_HOOKS = {"request": [_call_started], "response": [_call_answered]}


def _named(attributes: dict[str, Any]) -> dict[str, Any]:
    """Prefix our attribute names and turn mappings into JSON, which is how Sentry stores structured values."""
    return {f"finzeta.{k}": json.dumps(v) if isinstance(v, dict) else v for k, v in attributes.items()}
