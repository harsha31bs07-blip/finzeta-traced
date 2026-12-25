"""Show the trace of one made-up company, with no key: the real Sentry SDK and Gemini client over a fake network.

    python -m tests.trace_demo           print the spans
    python -m tests.trace_demo --send    send them to the project in SENTRY_DSN instead (environment "trace-demo")

The fake network refuses every call to the judge's model, so the trace shows a Lite model answering for the judge.
"""

import json
import sys
import tempfile
from pathlib import Path

import pytest

from desk import tracing

from . import test_tracing as fixture

PARSE = "desk.parse"  # shown only when it failed: the model answered, but the desk could not use it
SHOWN = ("desk.company", "desk.verify", "gen_ai.invoke_agent", "gen_ai.chat", "gen_ai.decide", "gen_ai.execute_tool")


def line(span: dict) -> str:
    """Describe one span: its name, whether it failed, and its tokens or tool result."""
    a = fixture.attrs(span)
    text = span["name"] + ("  ERROR" if span["status"] == "error" else "")
    if span["status"] == "error" and "error.type" in a:
        text += f" {a['error.type']}"
    if "gen_ai.usage.input_tokens" in a:
        text += f"  tokens {a['gen_ai.usage.input_tokens']} in, {a['gen_ai.usage.output_tokens']} out"
    if a.get("sentry.op") == "gen_ai.decide" and "gen_ai.output.messages" in a:  # named after the model that was asked
        said = json.loads(a["gen_ai.output.messages"])[0]["answers"]
        text += f"  {said['lean']['choice']}, signed_by {said['signed_by']['choice']}"
    if a.get("finzeta.fallback"):
        text += f"  [answers for {a['finzeta.model_requested']}]"
    return text + ("  [empty]" if a.get("finzeta.tool_empty") else "")


def tree(spans: list[dict]) -> list[str]:
    """Indent the shown spans under their nearest shown parent, in the order they started."""
    by_id = {s["span_id"]: s for s in spans}
    ops = {i: fixture.attrs(s).get("sentry.op") for i, s in by_id.items()}
    shown = {i for i, op in ops.items() if op in SHOWN or (op == PARSE and by_id[i]["status"] == "error")}
    out = []
    for s in sorted(spans, key=lambda s: s["start_timestamp"]):
        if s["span_id"] in shown:
            depth, up = 0, s.get("parent_span_id")
            while up in by_id:
                depth, up = depth + (up in shown), by_id[up].get("parent_span_id")
            out.append("  " * depth + line(s))
    return out


def wasted(spans: list[dict], desk) -> str:
    """Compare the tokens Sentry saw with the desk's own meter, which counts only the answers it could use."""
    kinds = ("input_tokens", "output_tokens")
    seen = sum(fixture.attrs(s).get(f"gen_ai.usage.{k}", 0) for s in spans for k in kinds if "chat" in s["name"])
    used = sum(desk.llm.usage[k] for k in kinds)
    return f"Tokens in the trace: {seen}. On the desk's own meter: {used}. Spent on an unusable answer: {seen - used}."


def main(args: list[str]) -> None:
    """Trace one company, then print the spans or leave them in Sentry."""
    capture = fixture.Capture()
    if "--send" in args:
        if not tracing.init(environment="trace-demo"):
            sys.exit("SENTRY_DSN is not set")
    else:
        tracing.init(dsn="https://key@o1.ingest.sentry.io/1", transport=capture)
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        desk = fixture.trace_one_company(Path(folder), patch)
    fixture.sentry_sdk.get_global_scope().set_client(None)
    if capture.spans:
        print("\n".join([*tree(capture.spans), "", wasted(capture.spans, desk)]))
    else:
        print(f'Sent to environment "trace-demo": gen_ai.conversation.id:{tracing.RUN_ID}-S01')


if __name__ == "__main__":
    main(sys.argv[1:])
