"""Two independent judges, over the same fake network as the single judge."""

import csv
import json
import subprocess
import sys

import pytest
import sentry_sdk

from desk import agents, app, llm, pipeline

from . import test_open_judge, test_tracing
from .synthetic import market

network = test_open_judge.network
capture = test_tracing.sentry
A, B = llm.SIGNERS
LEANS = ("raise", "keep", "lower")


def vote(lean, strength, name):
    return agents.JudgeOut(
        lean=lean,
        strength=strength,
        decisive_claim_ids=[f"{name}:C1"],
        thesis=f"Mixed evidence [{name}:C1].",
        strongest_objection=f"Risk [{name}:C1].",
        what_would_change=f"More news [{name}:C1].",
    )


@pytest.mark.parametrize("a", LEANS)
@pytest.mark.parametrize("b", LEANS)
@pytest.mark.parametrize(("left", "right"), [(1, 2), (2, 0), (1, 1)])
def test_combine(a, b, left, right):
    first, second = vote(a, left, "X"), vote(b, right, "Y")
    j, state = agents.combine_verdicts(first, second)
    if a == b:
        assert state == "agreed" and j == (first if left <= right else second)
    else:
        assert (state, j.lean, j.strength, j.decisive_claim_ids) == ("disagreed", "keep", 0, [])
        if "keep" in (a, b):
            keep = first if a == "keep" else second
            assert j == keep.model_copy(update={"strength": 0, "decisive_claim_ids": []})
        else:
            assert f"{A} said {a}" in j.thesis and f"{B} said {b}" in j.thesis


def test_incomplete_votes():
    answer = vote("lower", 2, "X")
    for first, second, model in [(answer, None, A), (None, answer, B)]:
        j, state = agents.combine_verdicts(first, second)
        assert (state, j.lean, j.strength, j.decisive_claim_ids) == ("one answer", "keep", 0, [])
        assert model in j.thesis and "X:C1" not in j.thesis
    with pytest.raises(ValueError, match="Neither"):
        agents.combine_verdicts(None, None)


@pytest.fixture
def two(monkeypatch, tmp_path, network):
    monkeypatch.setattr(llm, "SIGNATURES", "2")
    return llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")


@pytest.mark.parametrize(
    ("a", "b", "state"),
    [
        ("lower", "lower", "agreed"),
        ("lower", "keep", "disagreed"),
        ("raise", "lower", "disagreed"),
        ("no answer", "lower", "one answer"),
        ("raise", "no answer", "one answer"),
    ],
)
def test_two_votes_on_one_trace(two, monkeypatch, capture, tmp_path, a, b, state):
    original = test_tracing.Gemini.answer
    requests = []

    def answer(self, body, model):
        if "lean" not in body["generationConfig"]["responseSchema"]["properties"]:
            return original(self, body, model)
        requests.append(body)
        lean = {A: a, B: b}[model]
        if lean == "no answer":
            return test_tracing.refuse("quota")
        j = vote(lean, 2 if model == A else 1, "S01")
        return test_tracing.reply([{"text": j.model_dump_json()}], model)

    monkeypatch.setattr(test_tracing.Gemini, "answer", answer)
    desk = pipeline.Desk(market(), two, workers=1, investigate=False)
    result = desk.analyse("S01")
    assert not result.error
    f = result.forecast
    assert f.adjustment == (-agents.STEP if state == "agreed" else 0)
    assert (f.p_final == f.p_base) == (state != "agreed")
    assert not f.judge_stand_in and not f.judge_model and f.thesis
    why = {"disagreed": "The two judges disagreed", "one answer": "Only one judge answered"}
    assert f.adjustment_reason == why.get(state, f.adjustment_reason) and (state == "agreed" or f.adjustment_cap == 0)
    assert state != "agreed" or f.adjustment_reason not in why.values()
    assert all(body == requests[0] for body in requests)

    sentry_sdk.flush()
    spans = [test_tracing.attrs(s) for s in capture.spans if s["name"] == "invoke_agent Judge"]
    (judge,) = spans
    assert not {"finzeta.stand_in", "finzeta.model_requested", "finzeta.model_used", "finzeta.cache_hit"} & judge.keys()
    (status,) = [s["status"] for s in capture.spans if s["name"] == "invoke_agent Judge"]
    assert status == ("error" if state == "one answer" else "ok")
    assert judge.get("error.type") == ("one_signature" if state == "one answer" else None)
    votes = {"verdict": state, "sign_1_model": A, "sign_1_lean": a, "sign_2_model": B, "sign_2_lean": b}
    assert {k: judge[f"finzeta.{k}"] for k in votes} == votes
    chats = [test_tracing.attrs(s) for s in capture.spans if s["name"].startswith("chat")]
    chats = [c for c in chats if c["gen_ai.agent.name"] == "Judge"]
    assert len(chats) == len(requests) == (5 if state == "one answer" else 2)
    for model, lean in [(A, a), (B, b)]:
        calls = [c for c in chats if c["gen_ai.request.model"] == model]
        assert all(c["finzeta.model_requested"] == model and not c["finzeta.fallback"] for c in calls)
        if lean == "no answer":
            assert [c["finzeta.attempt"] for c in calls] == [1, 2, 3, 4]
            assert all(c["error.type"] == "429" for c in calls)
        else:
            assert [c["gen_ai.response.model"] for c in calls] == [model]

    desk.write_outputs(tmp_path)
    row = app._forecast_rows(desk.results, {})[0]
    saved = json.loads((tmp_path / "forecasts.json").read_text())[0]["forecast"]
    assert pipeline.DeskForecast.model_validate(saved) == f
    with (tmp_path / "forecasts.csv").open() as stream:
        for record in (row, saved, next(csv.DictReader(stream))):
            assert {k: record[k] for k in votes} == votes


def judge(gateway):
    return agents.judge(gateway, "S01", 0.51, 0.5, [], [], [], {})


def test_cache_and_replay(two):
    verdict = judge(two)
    assert [r["model"] for r in two.cache.values()] == [A, B]
    assert two.usage["calls"] == 2 and two.usage["input_tokens"] == 200 and two.usage["usd"] > 0
    replay = llm.LLM(mode="replay", cache_path=two.cache_path)
    assert judge(replay) == verdict
    assert replay.usage["cache_hits"] == 2 and replay.usage["calls"] == 0
    key = next(k for k, r in replay.cache.items() if r["model"] == B)
    replay.cache[key]["model"] = A  # a fallback under B's key must not sign twice
    with pytest.raises(llm.ReplayMissError):
        judge(replay)
    del replay.cache[key]
    with pytest.raises(llm.ReplayMissError):
        judge(replay)


def test_wrong_author_is_never_used(two, monkeypatch):
    asked = []

    def wrong(model, *args):
        asked.append(model)
        return vote("raise", 2, "X").model_dump(), 1, 2, "other-model"

    monkeypatch.setattr(two, "_call_once", wrong)
    with pytest.raises(llm.RefusedError, match="other-model"):
        judge(two)
    assert asked == [A, B] and not two.cache  # asking again would only spend the quota


def test_single_judge_keeps_its_call_and_cache_key(network, tmp_path, monkeypatch):
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    calls = []

    def send(*args):
        calls.append(args)
        return vote("keep", 0, "X").model_dump(), 1, 2, args[0]

    monkeypatch.setattr(gateway, "_call_once", send)
    assert gateway.signatures == 1 and judge(gateway)[2] == llm.STRONG_MODEL
    ((model, system, prompt, schema, temperature),) = calls
    assert (model, schema, temperature) == ("gemini-3.5-flash", agents.JudgeOut, 0.2)
    assert list(gateway.cache) == [gateway._key(model, system, prompt, schema, temperature)]
    assert judge(gateway)[2] == model and len(calls) == 1


def test_setting_and_demo_pin(monkeypatch):
    monkeypatch.setenv("DESK_SIGNATURES", "invalid")
    code = "from desk import llm; print(llm.SIGNATURES)"
    bad = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=False)
    assert bad.returncode and "DESK_SIGNATURES must be 1 or 2" in bad.stderr
    monkeypatch.setenv("DESK_SIGNATURES", "2")
    assert subprocess.check_output([sys.executable, "-c", code], text=True).strip() == "2"
    assert subprocess.check_output([sys.executable, "-c", "import tests; " + code], text=True).strip() == "1"
