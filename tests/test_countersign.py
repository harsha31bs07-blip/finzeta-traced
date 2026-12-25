"""The judge comes back: a verdict goes into a trace through the real SDK, and is judged again from that trace alone."""

import json
import ssl
import sys
from types import SimpleNamespace

import httpx
import pytest
import sentry_sdk

from desk import __main__, agents, countersign, llm, receipt, tracing
from desk.schemas import Citation, Claim

from .test_receipt import render
from .test_tracing import attrs, reply, sentry  # noqa: F401 - a fixture

SPENT = "Quota exceeded for GenerateRequestsPerDayPerProjectPerModel-FreeTier"
TLS = ssl.create_default_context()  # reading the certificates again for every client takes a second each
OWN = "gemini-3.6-flash"  # the name under which Google answers for the judge's model


def verdict(lean):
    out = {"lean": lean, "strength": 1, "decisive_claim_ids": ["S01:C1"], "thesis": "t"}
    return {**out, "strongest_objection": "o", "what_would_change": "w"}


@pytest.fixture
def world(sentry, monkeypatch, tmp_path):  # noqa: F811
    """One fake network: Google's models, and Sentry's API over the spans that the SDK has sent so far."""
    for name, value in {"SENTRY_ORG": "desk", "SENTRY_PROJECT": "123", "SENTRY_AUTH_TOKEN": "private"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("DESK_CACHE", str(tmp_path / "countersign.gz"))
    monkeypatch.setenv("DESK_LLM", "live")
    clock = SimpleNamespace(now=10_000.0)
    monkeypatch.setattr(
        llm,
        "time",
        SimpleNamespace(
            sleep=lambda s: setattr(clock, "now", clock.now + s), time=lambda: clock.now, monotonic=lambda: clock.now
        ),
    )
    w = SimpleNamespace(cut=[], judge=503, lean="lower", calls=[], change=lambda rows: rows, pages=1, clock=clock)

    def google(request):
        model = request.url.path.split("/")[-1].split(":")[0]
        w.calls.append((model, json.loads(request.content)))
        if model != llm.STRONG_MODEL:
            if w.cut:
                return reply([{"text": '{"lean": "ra'}], w.cut.pop())
            return reply([{"text": json.dumps(verdict("keep"))}], model)
        if isinstance(w.judge, int):
            message = SPENT if w.judge == 429 else "overloaded, key fake-gemini-key"
            return httpx.Response(w.judge, json={"error": {"code": w.judge, "message": message, "status": "X"}})
        return reply([{"text": json.dumps(verdict(w.lean))}], OWN)

    def api(request):
        assert request.method == "GET" and request.headers["authorization"] == "Bearer private"
        params, rows = request.url.params, []
        for s in sentry.spans:
            row = {**attrs(s), "trace": s["trace_id"], "id": s["span_id"], "parent_span": s.get("parent_span_id")}
            row |= {"span.op": row.get("sentry.op"), "span.status": s["status"], "span.duration": 5.0}
            row |= {"precise.start_ts": s["start_timestamp"], "timestamp": "2026-12-25T08:05:00Z"}
            row["gen_ai.input.messages"] = row.get("gen_ai.request.messages")  # Sentry serves it under both names
            rows.append(row)
        query = params["query"]
        if " OR " in query:
            rows = [r for r in rows if r["trace"] in query or r.get("finzeta.countersigns", "?") in query]
        elif query == "has:finzeta.countersigns":
            assert "environment" not in params  # an answer may be in any environment
            rows = [r for r in rows if "finzeta.countersigns" in r]
        else:
            assert params["environment"] == "before"
            op = "gen_ai.chat" if "gen_ai.chat" in query else "gen_ai.invoke_agent"
            rows = [r for r in rows if r["span.op"] == op and r.get("gen_ai.agent.name") == "Judge"]
            rows = [r for r in rows if op != "gen_ai.chat" or r["span.status"] == "ok"]
        rows = [{k: r.get(k) for k in params.get_list("field")} for r in w.change(rows)]
        page = int(params.get("cursor", 0))
        more = str(page + 1 < w.pages).lower()
        link = f'<https://sentry.io/x>; rel="next"; results="{more}"; cursor="{page + 1}"'
        return httpx.Response(200, json={"data": rows[page :: w.pages]}, headers={"Link": link})

    def serve(request):
        return api(request) if request.url.host == "sentry.io" else google(request)

    monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: httpx.MockTransport(serve))
    monkeypatch.setattr("httpx._transports.default.create_ssl_context", lambda **_: TLS)
    receipt._live.cache_clear()
    w.spans = sentry.spans
    w.folder = tmp_path
    return w


def sign(world, *companies):
    """The desk's own judge rules, and what happens is up to `world.judge`."""
    desk = llm.LLM(cache_path=world.folder / "run.gz")
    for company in companies:
        claim = Claim(
            claim_id=f"{company}:C1",
            company=company,
            text="The auditor resigned.",
            polarity="negative",
            materiality=3,
            agent="Research agent",
            citations=[Citation(passage_id="p1", doc_id="d1", quote="The auditor resigned")],
            verified=True,
        )
        with tracing.company_run("analyse", company):
            agents.judge(desk, company, 0.51, 0.5, [claim], [], [], {f"{company}:C1": 1})
    sentry_sdk.flush()
    world.clock.now += 7200  # the overload is over
    signed = [s for s in world.spans if s["name"] == "invoke_agent Judge"]
    first, world.calls[:] = list(world.calls), []
    return signed, first


def test_the_judge_reads_the_same_file_out_of_the_trace(world, monkeypatch, capsys):
    signed, first = sign(world, "S01", "S02")
    assert {attrs(s)["finzeta.model_used"] for s in signed} == {"gemini-3.5-flash-lite"}

    assert countersign.run("before", only_list=True) is False and not world.calls
    assert capsys.readouterr().out.count("waits") == 2

    world.judge = "back"
    monkeypatch.setattr(tracing, "RUN_ID", "days-later")
    assert countersign.run("before") is True
    assert [model for model, _ in world.calls] == [llm.STRONG_MODEL] * 2  # nobody stood in, nothing was asked twice
    stand_in = [body for model, body in first if model != llm.STRONG_MODEL]
    for key in ("contents", "systemInstruction"):  # to the letter what the stand-in had read
        assert [body[key] for _, body in world.calls] == [body[key] for body in stand_in]
    out = capsys.readouterr().out
    assert "Signed by a stand-in: 2. The judge came back for 2: 0 same, 2 not." in out

    back = [s for s in world.spans if "finzeta.countersigns" in attrs(s)]
    for old, new in zip(signed, back, strict=True):
        a = attrs(new)
        assert a["finzeta.countersigns"] == old["span_id"] and a["finzeta.countersigns_trace"] == old["trace_id"]
        assert [(x["trace_id"], x["span_id"]) for x in new["links"]] == [(old["trace_id"], old["span_id"])]
        assert new["trace_id"] != old["trace_id"]
        assert a["gen_ai.conversation.id"] == attrs(old)["gen_ai.conversation.id"]
        assert (a["finzeta.first_lean"], a["finzeta.lean"], a["finzeta.same_lean"]) == ("keep", "lower", False)
        assert (a["finzeta.model_used"], a["finzeta.stand_in"]) == (OWN, False)
        assert attrs(old)["finzeta.lean"] == "keep"  # the first verdict stays

    world.calls.clear()
    sent = len(world.spans)
    (world.folder / "countersign.gz").unlink()  # Sentry alone remembers who has been back
    assert countersign.run("before") is True and not world.calls and len(world.spans) == sent


def test_every_verdict_is_a_decision_that_names_its_signer(world):
    sign(world, "S01")
    world.judge = "back"
    countersign.run("before")
    rows = [s for s in world.spans if attrs(s).get("gen_ai.operation.name") == "decide"]
    judges = [s for s in world.spans if s["name"] == "invoke_agent Judge"]
    for row, judge, signer, lean in zip(rows, judges, ("gemini-3.5-flash-lite", OWN), ("keep", "lower"), strict=True):
        a = attrs(row)
        assert (a["sentry.op"], a["gen_ai.agent.name"], row["status"]) == ("gen_ai.decide", "Judge", "ok")
        assert (a["gen_ai.request.model"], a["gen_ai.response.model"]) == (llm.STRONG_MODEL, signer)
        assert a["gen_ai.conversation.id"] == attrs(judges[0])["gen_ai.conversation.id"]
        (asked,), (said,) = json.loads(a["gen_ai.input.messages"]), json.loads(a["gen_ai.output.messages"])
        calls = [s for s in world.spans if s["trace_id"] == row["trace_id"] and attrs(s)["sentry.op"] == "gen_ai.chat"]
        assert {s["parent_span_id"] for s in (row, *calls)} == {judge["span_id"]}  # beside the calls, not above them
        assert row["start_timestamp"] <= min(s["start_timestamp"] for s in calls)
        assert asked["state"] in attrs(calls[-1])["gen_ai.request.messages"].encode().decode("unicode_escape")
        kinds = [{key: v["type"] for key, v in x.items()} for x in (asked["questions"], said["answers"])]
        assert kinds[0] == kinds[1]
        assert said["answers"]["signed_by"]["choice"] == signer and said["answers"]["lean"]["choice"] == lean
        assert asked["questions"]["strength"]["criteria"][said["answers"]["strength"]["score"]] == "modest"
        assert not any("usage" in key or key.startswith("finzeta.") for key in a)  # tokens stay on the calls


def test_a_verdict_that_never_came_is_a_failed_decision(world):
    sign(world, "S01")
    assert countersign.run("before") is False  # still overloaded
    (row,) = [s for s in world.spans if s["name"] == f"decide {llm.STRONG_MODEL}"][1:]
    assert row["status"] == "error" and "gen_ai.output.messages" not in attrs(row)


def test_who_signed_shows_both(world, monkeypatch):
    signed, _ = sign(world, "S01")
    trace, judge = signed[0]["trace_id"], signed[0]["span_id"]
    monkeypatch.setattr(receipt, "time", SimpleNamespace(monotonic=lambda: 30))
    ids = {"trace_id": trace, "judge_span_id": judge, "judge_model": "gemini-3.5-flash-lite"}

    def shown():
        receipt._live.cache_clear()
        record = receipt.receipt(trace, judge)
        plain = {**record, "calls": [c.model_dump(mode="json") for c in record["calls"]]}
        plain["later"] = record["later"] and record["later"].model_dump(mode="json")
        return render(plain, **ids)

    summary, text = shown()
    assert summary == "Sentry's record matches this page." and "came back" not in text
    world.judge = "back"
    countersign.run("before")
    summary, text = shown()
    assert summary.endswith("The judge has since read the same file: it says lower, not keep.")
    assert f"The judge came back\nAnswered: {OWN}\n25 Dec 2026, 13:35:00 IST" in text


def test_it_stops_when_the_calls_are_used_up_and_goes_on_later(world, capsys):
    sign(world, "S01", "S02", "S03")
    world.judge = 429
    assert countersign.run("before") is False
    assert [model for model, _ in world.calls] == [llm.STRONG_MODEL]  # one refusal is enough, for all three files
    assert "no calls left today" in capsys.readouterr().out
    assert not any("finzeta.countersigns" in attrs(s) for s in world.spans)

    world.calls.clear()
    world.clock.now += 90_000  # the next day
    world.judge, world.lean = "back", "keep"
    assert countersign.run("before") is True and len(world.calls) == 3
    assert "The judge came back for 3: 3 same, 0 not." in capsys.readouterr().out


def test_an_overload_costs_two_calls_and_no_secret(world, capsys):
    sign(world, "S01", "S02")
    assert countersign.run("before") is False
    out = capsys.readouterr().out
    assert len(world.calls) == 2 and "Stopped at a failed call" in out and "503" in out
    assert "fake-gemini-key" not in out


@pytest.mark.parametrize(
    "field, broken",
    [
        ("gen_ai.input.messages", lambda text: text[: len(text) // 2]),
        ("gen_ai.input.messages", lambda text: text.replace("change your mind.", "...")),
        ("gen_ai.input.messages", lambda text: text.replace("The auditor", "[phone]")),
        ("gen_ai.system_instructions", lambda text: text.replace("exact quotes", "...")),
        ("gen_ai.system_instructions", lambda text: None),
    ],
)
def test_a_file_that_is_not_whole_is_not_judged(world, capsys, field, broken):
    sign(world, "S01")
    world.judge = "back"
    world.change = lambda rows: [{**r, field: broken(r[field])} if r.get(field) else r for r in rows]
    countersign.run("before")
    assert not world.calls and "Left out: 1" in capsys.readouterr().out


def test_only_stand_ins_wait_and_the_judges_own_verdicts_are_a_control(world, monkeypatch, capsys):
    world.judge = "back"
    sign(world, "S01")
    assert countersign.run("before") is True and not world.calls  # it signed this one itself
    assert countersign.run("before", own=True) is True and len(world.calls) == 1
    assert "Signed by the judge itself, asked again: 1. The judge came back for 1: 1 same" in capsys.readouterr().out
    monkeypatch.setattr(llm, "SIGNATURES", "2")  # two small models, asked on purpose: nobody waits
    world.spans.clear()
    sign(world, "S02")
    assert countersign.run("before", own=True) is True and not world.calls
    world.spans.clear()
    with tracing.company_run("trial", "S03"), tracing.agent("Judge", "S03"):  # so is a small model on trial
        llm.LLM(cache_path=world.folder / "trial.gz").json_and_model(
            "system", "file", agents.JudgeOut, exact_model="gemini-3.1-flash-lite"
        )
    sentry_sdk.flush()
    world.calls.clear()
    assert countersign.run("before", own=True) is True and not world.calls
    assert "Left out" not in capsys.readouterr().out


def test_a_cut_off_answer_signs_nothing(world):
    world.cut = ["gemini-3.5-flash-lite"]  # its call is ok, but the answer broke off: the desk asked the other one
    sign(world, "S01")
    chats = [s for s in world.spans if s["name"].startswith("chat") and s["status"] == "ok"]
    models = [attrs(s)["gen_ai.response.model"] for s in chats]
    assert models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    found, _ = countersign.cases("before")
    assert [(c.first_model, c.first_lean) for c in found] == [(models[1], "keep")]


def test_a_verdict_without_our_names_does_not_wait(world):
    sign(world, "S01")
    world.change = lambda rows: [{**r, "finzeta.model_requested": None} for r in rows]
    assert countersign.cases("before") == ([], 0)
    world.change = lambda rows: [{**r, "finzeta.lean": None} for r in rows]  # the judge span failed in the end
    assert countersign.cases("before") == ([], 0)


def test_every_page_is_read_once(world):
    sign(world, "S01", "S02", "S03")
    world.pages = 3
    found, unreadable = countersign.cases("before")
    assert [c.company for c in found] == ["S01", "S02", "S03"] and not unreadable


def test_the_command_needs_a_token_and_reports_unfinished_work(world, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["desk", "countersign", "--environment", "before", "--start", "2026-12-17"])
    with pytest.raises(SystemExit, match="2"):
        __main__.main()
    assert "--start and --end belong together" in capsys.readouterr().err
    sign(world, "S01")
    monkeypatch.setattr(sys, "argv", ["desk", "countersign", "--environment", "before"])
    with pytest.raises(SystemExit, match="1"):
        __main__.main()
    monkeypatch.setattr(sys, "argv", ["desk", "countersign", "--environment", "before", "--list"])
    with pytest.raises(SystemExit, match="0"):
        __main__.main()
    monkeypatch.delenv("SENTRY_AUTH_TOKEN")
    with pytest.raises(SystemExit, match="2"):
        __main__.main()
    assert "set SENTRY_AUTH_TOKEN first" in capsys.readouterr().err
