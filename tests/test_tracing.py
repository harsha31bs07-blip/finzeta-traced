"""The trace of one company, captured from the real Sentry SDK and the real Gemini client over a fake network."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest
import sentry_sdk
from google import genai
from sentry_sdk.transport import Transport

from desk import agents, llm, skeptic, tracing
from desk.pipeline import Desk
from desk.schemas import DocStatus, Document, Kind

from .synthetic import fake_llm, market

SCHEMAS = [agents.ResearchOut, agents.ViewOut, agents.ChallengeOut, agents.JudgeOut, agents.ExplainOut]
QUOTE = "The statutory auditor resigned citing delayed access to records"


class Capture(Transport):
    def __init__(self):
        super().__init__()
        self.spans, self.events = [], []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.headers.get("type") == "span":
                self.spans += item.payload.json["items"]
            elif item.headers.get("type") == "event":
                self.events.append(item.payload.json)


@pytest.fixture
def sentry():
    transport = Capture()
    tracing.init(dsn="https://key@o1.ingest.sentry.io/1", transport=transport)
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def attrs(span):
    return {k: v["value"] for k, v in span["attributes"].items()}


def reply(parts, model):
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
            "modelVersion": model,
            "usageMetadata": {
                "promptTokenCount": 100,
                "candidatesTokenCount": 20,
                "thoughtsTokenCount": 5,
                "totalTokenCount": 125,
            },
        },
    )


class Gemini:
    """Answers like the API: the strong model is over quota and the first view is cut off mid-JSON."""

    def __init__(self):
        self.turns, self.broken = 0, False

    def __call__(self, request):
        model = request.url.path.split("/")[-1].split(":")[0]
        body = json.loads(request.content)
        if model == llm.STRONG_MODEL:
            return httpx.Response(
                429, json={"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}}
            )
        if "tools" in body:
            self.turns += 1
            calls = {
                1: [("find_passage", {"query": "auditor resigned"}), ("find_passage", {"query": "zebra"})],
                2: [("find_passage", {"query": "zebra"}), ("get_metric", {"name": "nope"})],
                3: [("verify_quote", {"passage_id": "S01-F9#p1", "quote": QUOTE, "finding": f"{QUOTE}."})],
            }.get(self.turns)
            if calls is None:
                return reply([{"text": "done"}], model)
            return reply(
                [{"functionCall": {"id": f"{self.turns}{i}", "name": n, "args": a}} for i, (n, a) in enumerate(calls)],
                model,
            )
        prompt = body["contents"][0]["parts"][0]["text"]
        fields = set(body["generationConfig"]["responseSchema"]["properties"])
        schema = next(s for s in SCHEMAS if set(s.model_fields) == fields)
        if schema is agents.ViewOut and not self.broken:
            self.broken = True
            return reply([{"text": '{"stance": "up", "argu'}], model)
        if "Your tool results" in prompt:
            citation = {"passage_id": "S01-F9#p1", "quote": QUOTE}
            finding = {"text": f"{QUOTE}.", "polarity": "negative", "materiality": 3, "metric_ids": []}
            return reply([{"text": json.dumps({"claims": [{**finding, "citations": [citation]}]})}], model)
        return reply([{"text": json.dumps(fake_llm(model, "", prompt, schema))}], model)


@pytest.fixture
def run(sentry, tmp_path, monkeypatch):
    clock = SimpleNamespace(sleep=lambda s: None, monotonic=time.monotonic)
    monkeypatch.setattr(llm, "time", clock)  # not time.sleep itself: Sentry's own threads use it
    monkeypatch.setattr(llm._Limiter, "dispatch", lambda self, model: None)
    m = market()
    m.docs.append(
        Document(
            doc_id="S01-F9",
            kind=Kind.FILING,
            date=m.docs[0].date,
            company="S01",
            source="exchange",
            title="Change in auditor",
            text=f"{QUOTE}. The audit committee has noted the letter.",
        )
    )
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    http = httpx.Client(transport=httpx.MockTransport(Gemini()))
    gateway._client = genai.Client(api_key="secret-key", http_options=genai.types.HttpOptions(httpx_client=http))
    desk = Desk(m, gateway, workers=2, investigate=True)
    desk.run_all(["S01"], emit=lambda msg: None)
    sentry_sdk.flush()
    return desk, sentry


def test_trace_shows_agents_models_tools_and_tokens(run):
    desk, sentry = run
    assert not desk.results["S01"].error
    spans = [attrs(s) | {"name": s["name"], "trace": s["trace_id"], "status": s["status"]} for s in sentry.spans]
    chats = [s for s in spans if s.get("sentry.op") == "gen_ai.chat"]
    tools = [s for s in spans if s.get("sentry.op") == "gen_ai.execute_tool"]
    names = {s["gen_ai.agent.name"] for s in spans if s.get("sentry.op") == "gen_ai.invoke_agent"}
    assert names == {"Research agent", "Forensic skeptic (investigation)", *agents.ANALYSTS, "Judge", "Explainer"}

    # every refused call is on the strong model, and the judge that asked for it was answered by another one
    assert {s["gen_ai.request.model"] for s in chats if s["status"] == "error"} == {llm.STRONG_MODEL}
    judge = [s for s in chats if s["gen_ai.agent.name"] == "Judge"]
    assert judge[-1]["status"] == "ok"
    assert judge[-1]["finzeta.model_requested"] == llm.STRONG_MODEL
    assert judge[-1]["gen_ai.request.model"] != llm.STRONG_MODEL
    assert judge[-1]["finzeta.fallback"] is True

    # the broken answer cost tokens that the desk's own meter never counted
    seen = sum(s.get("gen_ai.usage.input_tokens", 0) for s in chats)
    assert seen - desk.llm.usage["input_tokens"] == 100
    assert [s["status"] for s in spans if s["name"] == "parse ViewOut"].count("error") == 1

    assert [s["gen_ai.tool.name"] for s in tools] == ["find_passage"] * 3 + ["get_metric", "verify_quote"]
    assert [s["finzeta.tool_empty"] for s in tools] == [False, True, True, False, False]
    assert [s["finzeta.tool_repeated"] for s in tools] == [False, False, True, False, False]
    assert [s["status"] for s in tools] == ["ok", "ok", "ok", "error", "ok"]
    assert tools[-1]["finzeta.quote_verified"] is True

    # analysis and explanation are two traces of one conversation
    ai = [s for s in spans if str(s.get("sentry.op", "")).startswith("gen_ai.")]
    assert {s["gen_ai.conversation.id"] for s in ai} == {f"{tracing.RUN_ID}-S01"}
    assert len({s["trace"] for s in ai}) == 2
    assert "secret-key" not in json.dumps(sentry.spans) + json.dumps(sentry.events, default=str)


def test_skeptic_finding_is_checked_and_reaches_the_desk(run):
    desk, _ = run
    finding = next(c for c in desk.results["S01"].claims if c.claim_id == "S01:C9")
    assert finding.verified and "auditor" in finding.text


def test_skeptic_stops_at_the_tool_limit(tmp_path):
    asked = []

    class Greedy(llm.LLM):
        def turn(self, model, system, contents, tools):
            asked.append(len(contents))
            call = {"function_call": {"id": "x", "name": "find_passage", "args": {"query": "net profit"}}}
            return {"role": "model", "parts": [call] * 4}, model

    d = Desk(market(), Greedy(fake=fake_llm), workers=1)
    tools = skeptic.Toolbox("S01", d.store, d.screening, {}, set())
    skeptic.investigate(d.llm, "S01", [], tools)
    assert len(tools.log) == skeptic.MAX_TOOL_CALLS
    assert len(asked) == 2


def test_tools_stay_inside_the_company_and_the_screened_documents():
    d = Desk(market(), llm.LLM(fake=fake_llm), workers=1)
    tools = skeptic.Toolbox("S07", d.store, d.screening, {}, set())
    assert d.screening["S07-F1"].status == DocStatus.INJECTION
    assert tools.find_passage("board annual accounts")["count"] == 0
    other = tools.verify_quote("S01-R1#p1", "Company S01 reported net profit", "Company S01 reported net profit.")
    assert other["verified"] is False
    assert "error" in tools.call("delete_everything", {})
    assert "error" in tools.call("find_passage", {})


def test_tracing_is_off_without_a_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert tracing.init() is False
