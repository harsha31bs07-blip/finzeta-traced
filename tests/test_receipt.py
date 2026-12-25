"""Verdict sources through the real route and page renderer, with an offline Sentry API."""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from fastapi.datastructures import State
from fastapi.testclient import TestClient

from desk import app, receipt
from desk.pipeline import DeskForecast

from .test_accessibility import JS, _js_functions, _node

TRACE, JUDGE = "a" * 32, "b" * 16
TOKEN = "private-test-token"
URL = "/api/receipt/S01"


@pytest.fixture
def client(monkeypatch, tmp_path):
    forecast = DeskForecast(
        company="S01",
        horizon_days=20,
        target="index",
        p_base=0.51,
        p_final=0.51,
        direction="outperform",
        trace_id=TRACE,
        judge_span_id=JUDGE,
        judge_model="flash",
    )
    monkeypatch.setattr(app, "DESK", None)
    saved = ({}, {"S01": SimpleNamespace(forecast=forecast)})
    monkeypatch.setattr(app.app, "state", State({"saved": saved, "refreshing": False}))
    monkeypatch.setenv("SENTRY_ORG", "desk")
    monkeypatch.setenv("SENTRY_PROJECT", "123")
    monkeypatch.setenv("SENTRY_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(receipt, "EXPORT", tmp_path / "receipts.json")
    monkeypatch.setattr(receipt, "time", SimpleNamespace(monotonic=lambda: 30))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *_: pytest.fail("unexpected Sentry call"))
    receipt._live.cache_clear()
    return TestClient(app.app)


def span(parent, second, model, answer=None):
    return {
        "trace": TRACE,
        "parent_span": parent,
        "id": str(second),
        "span.op": "gen_ai.chat",
        "timestamp": f"2026-12-17T12:00:0{second}Z",
        "precise.start_ts": 1797508800.0 + second,
        "span.duration": 125.5,
        "gen_ai.request.model": model,
        "gen_ai.response.model": answer or model,  # like the real Sentry: a refused call names the model asked
        "span.status": "ok" if answer else "error",
        "tags[gen_ai.usage.input_tokens,number]": 100,
        "tags[gen_ai.usage.output_tokens,number]": 25,
        "finzeta.model_used": "flash",
        "gen_ai.input.messages": "secret prompt",
    }


def render(record, **models):
    forecast = {"trace_id": TRACE, "judge_span_id": JUDGE, "judge_model": "flash", **models}
    return _node(
        _js_functions("receiptText") + f"\nconsole.log(JSON.stringify(receiptText({json.dumps(forecast)}, "
        f"{json.dumps(record)})));"
    )


@pytest.mark.parametrize("answer", ["flash", "lite"])
def test_source(client, monkeypatch, caplog, answer):
    requests = []

    def sentry(self, request):
        requests.append(request)
        assert request.method == "GET" and request.url.host == "sentry.io"
        assert request.url.path == "/api/0/organizations/desk/events/"
        assert request.headers["authorization"] == f"Bearer {TOKEN}" and TOKEN not in str(request.url)
        params = request.url.params
        assert params["project"] == "123" and params["dataset"] == "spans" and TRACE in params["query"]
        assert "gen_ai.response.model" in params.get_list("field") and "messages" not in str(params)
        return httpx.Response(
            200,
            json={
                "data": [
                    span("another-judge", 5, "other", "other"),
                    {**span(JUDGE, 4, "other", "other"), "trace": "x" * 32},
                    span(JUDGE, 3, "requested", answer),
                    span(JUDGE, 1, "requested"),
                ]
            },
        )

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sentry)
    response = client.get(URL)
    assert response.status_code == 200 and client.get(URL).json() == response.json() and len(requests) == 1
    assert TOKEN not in caplog.text + response.text
    assert "secret prompt" not in response.text and "other" not in response.text and "model_used" not in response.text
    summary, text = render(response.json())
    assert summary == (
        "Sentry's record matches this page." if answer == "flash" else "The record says lite. The page said flash."
    )
    assert all(
        s in text
        for s in (
            TRACE,
            "Asked: requested",
            f"Answered: {answer}",
            "Answered: nobody (error)",
            "17:30:03 IST, took 0.1 s",
        )
    )


def test_two_signatures(client, monkeypatch):
    rows = [{**span(JUDGE, i, None), "span.op": "desk.signature"} for i in (2, 4)] + [
        span("2", 1, "A", "A"),
        span("4", 3, "B", "C"),
        span("elsewhere", 5, "D", "D"),
    ]
    for row in rows:
        row["timestamp"] = "2026-12-17T12:00:00Z"  # Sentry drops the fraction: all of this happened in one second
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *_: httpx.Response(200, json={"data": rows[::-1]})
    )
    result = client.get(URL).json()
    assert [c["response_model"] for c in result["calls"]] == ["A", "C"]
    summary, text = render(result, verdict="agreed", sign_1_model="A", sign_2_model="B")
    assert summary == "The record says C. The page said B." and "Second signature" in text
    partial = {**result, "calls": [{**result["calls"][1], "signature": 1, "response_model": "B"}]}
    summary, text = render(partial, verdict="agreed", sign_1_model="A", sign_2_model="B")
    assert "cannot confirm" in summary and "First signature\nNo call recorded" in text
    assert '${f.trace_id ? `<button type="button" class="ask-who" data-receipt aria-haspopup="dialog">Who signed' in JS
    assert '$("#source").showModal()' in JS.split("async function showReceipt()", 1)[1].split("\n}", 1)[0]


def test_export_or_no_record(client, monkeypatch):
    monkeypatch.delenv("SENTRY_AUTH_TOKEN")
    assert "cannot read Sentry's records" in render(client.get(URL).json())[0]  # nobody looked, so not "no record"
    row = {
        "trace_id": TRACE,
        "judge_span_id": "old",
        "recorded_on": "2026-12-18",
        "calls": [
            {
                "signature": 1,
                "timestamp": "2026-12-17T12:00:00Z",
                "duration_ms": 1,
                "response_model": "flash",
                "status": "ok",
                "prompt": "secret prompt",
            },
        ],
    }
    receipt.EXPORT.write_text(json.dumps([row]))
    assert render(client.get(URL).json())[0].startswith("No record for this verdict.")
    row["judge_span_id"] = JUDGE
    receipt.EXPORT.write_text(json.dumps([row]))
    response = client.get(URL)
    assert "secret prompt" not in response.text and "Copied from Sentry on 18 Dec 2026." in render(response.json())[0]


@pytest.mark.parametrize("status", [200, 403])
def test_sentry_echo_is_never_exposed(client, monkeypatch, caplog, status):
    def echo(*args):
        return httpx.Response(status, json={"data": [span(JUDGE, 1, "flash", TOKEN)]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", echo)
    response = client.get(URL)
    assert response.json() == {"calls": [], "unavailable": True}
    assert TOKEN not in response.text + caplog.text


def test_down_and_unknown(client, monkeypatch, caplog):
    assert client.get("/api/receipt/UNKNOWN").status_code == 404

    def down(*args, **kwargs):
        raise httpx.ReadTimeout(TOKEN)

    monkeypatch.setattr(httpx, "get", down)
    response = client.get(URL)
    assert response.json() == {"calls": [], "unavailable": True}
    assert TOKEN not in response.text + caplog.text


def test_the_drawn_receipt_drops_no_word():
    """receiptNodes only arranges what receiptText says. Every line must still be there, and both verdicts on top."""
    text = "\n".join(
        [
            *("First signature", "Wanted: big", "Asked: small", "Answered: nobody (error)", "17 Dec, took 0.1 s", ""),
            *(
                "Sentry trace abc",
                "",
                "The judge came back",
                "Answered: big",
                "It says keep, the first verdict was lower.",
            ),
        ]
    )
    script = """
    const make = (tag) => ({ tag, kids: [], textContent: "", className: "", append(...k) { this.kids.push(...k); } });
    const document = { createElement: make };
    const words = (e) => [e.textContent, ...e.kids.flatMap(words)].filter(Boolean);
    const classes = (e) => [e.className, ...e.kids.flatMap(classes)].filter(Boolean);
    HELPERS
    const show = (standIn, later) => receiptNodes(TEXT, { judge_stand_in: standIn }, later);
    const both = show(true, { first_lean: "lower", lean: "keep" }), alone = show(false, null);
    console.log(JSON.stringify({ both: words(both), alone: words(alone), marks: classes(both) }));
    """
    out = _node(script.replace("HELPERS", _js_functions("receiptNodes")).replace("TEXT", json.dumps(text)))
    lines = [part for line in text.split("\n") if line for part in line.split(": ", 1)]
    assert out["alone"] == lines
    assert out["both"] == ["The stand-in said", "lower", "The judge, later", "keep", *lines]
    assert out["marks"].count("signer standin") == out["marks"].count("signer") == 1


def test_the_judges_slip_strikes_out_the_signature_only_when_a_stand_in_signed():
    script = """
    const esc = String;
    HELPERS
    const f = { trace_id: "t", judge_model: "flash", judge_stand_in: false };
    console.log(JSON.stringify([f, { ...f, judge_stand_in: true }, { ...f, trace_id: "" },
      { ...f, judge_stand_in: true, verdict: "agreed" }, { judge_model: "" }].map(judgeSlip)));
    """
    own, lite, untraced, two, unknown = _node(script.replace("HELPERS", _js_functions("ruledBy", "judgeSlip")))
    signature, button = ">Judge</span>", "Who signed this?</button>"
    assert signature in own and button in own and "not-judge" not in own
    assert signature in lite and button in lite and 'class="slip not-judge"' in lite
    assert signature in untraced and button not in untraced  # nothing to look up in Sentry
    assert signature not in two and "not-judge" not in two  # two models signed: the text says who
    assert unknown == ""
