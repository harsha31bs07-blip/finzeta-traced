"""Public metadata for the model calls below one Judge span.

Set SENTRY_ORG, SENTRY_PROJECT and a read-only SENTRY_AUTH_TOKEN for live lookups.
Without a token, receipts.json in this folder is read if it exists: an array of nonempty /api/receipt responses with
recorded_on (YYYY-MM-DD) added at export.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from functools import lru_cache
from pathlib import Path

import httpx
from pydantic import BaseModel, Field

EXPORT = Path(__file__).with_name("receipts.json")
_IN = "tags[gen_ai.usage.input_tokens,number]"
_OUT = "tags[gen_ai.usage.output_tokens,number]"
_FIELDS = [
    "trace",
    "id",
    "parent_span",
    "span.op",
    "span.status",
    "timestamp",
    "precise.start_ts",
    "span.duration",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "finzeta.model_requested",
    _IN,
    _OUT,
]


class Chat(BaseModel):
    """Only these fields may leave the server, including for a saved export."""

    signature: int = Field(ge=1, le=2)
    requested_model: str | None = None
    response_model: str | None = None
    judge_requested: str | None = None
    timestamp: dt.datetime
    duration_ms: float = Field(ge=0, allow_inf_nan=False)
    input_tokens: int | None = None
    output_tokens: int | None = None
    status: str | None = None


def _chats(rows: list[dict], trace: str, judge: str) -> list[Chat]:
    """A single judge calls directly. Two judges each have a desk.signature child, including cache hits."""
    # Sentry's timestamp has whole seconds only: two quick signatures would tie and could change places.
    spans = sorted((r for r in rows if r["trace"] == trace), key=lambda r: r["precise.start_ts"])
    children = [r["id"] for r in spans if r["parent_span"] == judge and r["span.op"] == "desk.signature"]
    parents = {span: i for i, span in enumerate(children or [judge], 1)}
    return [
        Chat(
            signature=parents[r["parent_span"]],
            requested_model=r.get("gen_ai.request.model"),
            response_model=r.get("gen_ai.response.model"),
            judge_requested=r.get("finzeta.model_requested"),
            timestamp=r["timestamp"],
            duration_ms=r["span.duration"],
            input_tokens=r.get(_IN),
            output_tokens=r.get(_OUT),
            status=r.get("span.status"),
        )
        for r in spans
        if r["span.op"] == "gen_ai.chat" and r["parent_span"] in parents
    ]


@lru_cache(maxsize=256)
def _live(org: str, project: str, trace: str, judge: str, minute: int) -> list[Chat]:
    """Cache just the projection briefly, since a new trace can still be arriving."""
    token = os.environ["SENTRY_AUTH_TOKEN"]
    query = f"trace:{trace} span.op:[gen_ai.chat,desk.signature]"
    params = {"dataset": "spans", "field": _FIELDS, "statsPeriod": "30d", "per_page": 100}
    if project.isdigit():
        params["project"] = project
    else:
        query += f" project:{project}"
    response = httpx.get(
        f"https://sentry.io/api/0/organizations/{org}/events/",
        headers={"Authorization": f"Bearer {token}"},
        params={**params, "query": query},
        timeout=5,
        follow_redirects=False,
        trust_env=False,
    )
    response.raise_for_status()
    rows = response.json()["data"]
    if token in str(rows):
        raise ValueError("Unexpected credential in response")
    return _chats(rows, trace, judge)


def receipt(trace: str, judge: str) -> dict:
    """Look up this exact verdict. Never substitute another analysis of the company."""
    empty = {"calls": []}
    if not re.fullmatch("[0-9a-f]{32}", trace) or not re.fullmatch("[0-9a-f]{16}", judge):
        return empty
    ids = {"trace_id": trace, "judge_span_id": judge}
    try:
        if os.environ.get("SENTRY_AUTH_TOKEN"):
            org, project = os.environ["SENTRY_ORG"], os.environ["SENTRY_PROJECT"]
            if not all(re.fullmatch(r"[\w-]+", slug) for slug in (org, project)):
                return empty
            calls = _live(org, project, trace, judge, int(time.monotonic() // 60))
            return {**ids, "calls": calls}
        if not EXPORT.is_file():
            return {**empty, "no_access": True}
        for row in json.loads(EXPORT.read_text(encoding="utf-8")):
            if row["trace_id"] == trace and row["judge_span_id"] == judge:
                date = dt.date.fromisoformat(row["recorded_on"])
                return {**ids, "recorded_on": date, "calls": [Chat.model_validate(c) for c in row["calls"]]}
    except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError):
        return {**empty, "unavailable": True}
    return empty
