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
from typing import Any

import sentry_sdk
import sentry_sdk.ai
from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration

RUN_ID = uuid.uuid4().hex[:8]  # groups the traces of one process


def init(**options: Any) -> bool:
    """Start Sentry when SENTRY_DSN is set. Prompts quote public filings, so they are sent; visitor data is not."""
    options.setdefault("dsn", os.environ.get("SENTRY_DSN"))
    if not options["dsn"]:
        return False
    off = {"mode": "off"}
    sentry_sdk.init(
        traces_sample_rate=1.0,
        integrations=[GoogleGenAIIntegration()],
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


def span(name: str, op: str, **attributes: Any):
    """Start a child span; attributes are stored under `finzeta.`."""
    return sentry_sdk.start_span(name=name, attributes={"sentry.op": op, **_named(attributes)})


def note(**attributes: Any) -> None:
    """Add `finzeta.` attributes to the span that is open now."""
    current = sentry_sdk.get_current_span()
    if current is not None:
        current.set_attributes(_named(attributes))


@contextmanager
def company_run(step: str, company: str) -> Iterator[None]:
    """Open a new trace for one company; its steps share a conversation id, so Sentry shows them as one session."""
    with sentry_sdk.isolation_scope():
        sentry_sdk.new_trace()
        sentry_sdk.ai.set_conversation_id(f"{RUN_ID}-{re.sub(r'[^A-Za-z0-9]+', '-', company)}")
        attributes = {"sentry.op": "desk.company", **_named({"company": company, "run_id": RUN_ID})}
        with sentry_sdk.start_span(name=f"{step} {company}", attributes=attributes, parent_span=None):
            yield


@contextmanager
def agent(name: str, company: str) -> Iterator[None]:
    """Wrap one agent's work; every span inside carries the agent's name."""
    with sentry_sdk.new_scope() as scope:
        scope.set_attribute("gen_ai.agent.name", name)
        attributes = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": name,
            **_named({"company": company}),
        }
        with sentry_sdk.start_span(name=f"invoke_agent {name}", attributes=attributes):
            yield


@contextmanager
def attempt(number: int, requested: str, model: str) -> Iterator[None]:
    """Mark the model call made inside with its attempt number and the model the agent asked for."""
    with sentry_sdk.new_scope() as scope:
        scope.set_attributes(_named({"attempt": number, "model_requested": requested, "fallback": model != requested}))
        yield


@contextmanager
def tool(name: str, description: str, arguments: dict) -> Iterator[Any]:
    """Wrap one tool call; the caller sets the result on the yielded span."""
    attributes = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.tool.description": description,
        "gen_ai.tool.call.arguments": json.dumps(arguments, default=str),
    }
    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes=attributes) as s:
        yield s


def _named(attributes: dict[str, Any]) -> dict[str, Any]:
    """Prefix our attribute names and turn mappings into JSON, which is how Sentry stores structured values."""
    return {f"finzeta.{k}": json.dumps(v) if isinstance(v, dict) else v for k, v in attributes.items()}
