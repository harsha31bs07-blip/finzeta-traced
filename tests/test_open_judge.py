"""Exercise both SDKs and their Sentry integrations over a fake network."""

import json
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
import sentry_sdk

from desk import agents, llm, pipeline

from . import test_tracing
from .synthetic import fake_llm, market

capture = test_tracing.sentry
MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
KEY = "fake-nvidia-secret"


@pytest.fixture
def open_model(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", KEY)
    monkeypatch.delenv("DESK_OPEN_BASE_URL", raising=False)
    for module in (agents, llm, pipeline):
        monkeypatch.setattr(module, "STRONG_MODEL", MODEL)
    lite = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    monkeypatch.setitem(llm.FALLBACKS, MODEL, lite)
    monkeypatch.setattr(llm, "STAND_INS", frozenset(lite))
    monkeypatch.setattr(llm, "STRONG_RPM", 30.0)


@pytest.fixture
def network(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    clock = SimpleNamespace(now=10_000.0)

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(llm, "time", SimpleNamespace(sleep=sleep, time=lambda: clock.now, monotonic=lambda: clock.now))
    gemini = test_tracing.Gemini()
    gemini.broken = True  # skip the tracing demo's broken first view
    api = SimpleNamespace(calls=[], failure=None)

    def serve(request):
        body = json.loads(request.content)
        if request.url.host == "generativelanguage.googleapis.com":
            return gemini.answer(body, request.url.path.split("/")[-1].split(":")[0])
        api.calls.append((clock.now, request))
        if api.failure == "timeout":
            raise httpx.ReadTimeout("silent", request=request)
        if isinstance(api.failure, int):
            return httpx.Response(api.failure, json={"error": {"message": f"refused {KEY}"}})
        verdict = fake_llm(MODEL, "", body["messages"][1]["content"], agents.JudgeOut)
        message = {"role": "assistant", "content": json.dumps(verdict)}
        first = api.failure if len(api.calls) == 1 else None
        finish = first if first in ("length", "content_filter") else "stop"
        if first == "empty":
            message["content"] = None
        if first == "refusal":
            message["refusal"] = "I cannot help with that"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": MODEL,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 81, "completion_tokens": 23, "total_tokens": 104},
            },
        )

    transport = httpx.MockTransport(serve)
    monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: transport)
    return api


def analyse(tmp_path, capture):
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    result = pipeline.Desk(market(), gateway, workers=1, investigate=False).analyse("S01")
    assert not result.error
    sentry_sdk.flush()
    assert KEY not in json.dumps(capture.spans) + json.dumps(capture.events, default=str)
    spans = [test_tracing.attrs(s) | {"status": s["status"]} for s in capture.spans]
    chats = [s for s in spans if s.get("sentry.op") == "gen_ai.chat" and s["gen_ai.agent.name"] == "Judge"]
    return result.forecast, chats, gateway.usage


def test_open_verdict(open_model, network, tmp_path, capture):
    forecast, chats, usage = analyse(tmp_path, capture)
    ((_, request),) = network.calls
    assert str(request.url) == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["model"] == MODEL
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert (body["temperature"], body["max_tokens"]) == (0.2, 8192)
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "JudgeOut", "schema": agents.JudgeOut.model_json_schema(), "strict": True},
    }
    assert forecast.judge_model == MODEL and forecast.judge_stand_in is False
    assert usage["unpriced_calls"] == 1
    (chat,) = chats
    assert chat["gen_ai.request.model"] == chat["gen_ai.response.model"] == MODEL
    assert (chat["gen_ai.usage.input_tokens"], chat["gen_ai.usage.output_tokens"]) == (81, 23)


@pytest.mark.parametrize(
    ("failure", "cause", "rest"), [(429, "429", 30), (503, "503", 60), ("timeout", "no_response", 60)]
)
def test_open_failure_uses_lite(open_model, network, tmp_path, capture, failure, cause, rest):
    network.failure = failure
    forecast, chats, _ = analyse(tmp_path, capture)
    assert len(network.calls) == llm.STRONG_TRIES
    assert network.calls[1][0] - network.calls[0][0] == rest
    assert [(c["status"], c.get("error.type")) for c in chats] == [("error", cause)] * llm.STRONG_TRIES + [("ok", None)]
    assert forecast.judge_model in llm.STAND_INS and forecast.judge_stand_in is True


@pytest.mark.parametrize("failure", ["length", "content_filter", "refusal", "empty"])
def test_unusable_verdict_retries_without_gemini_key(open_model, network, tmp_path, monkeypatch, failure):
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("DESK_OPEN_BASE_URL", "https://example.org/v1")
    network.failure = failure  # the JSON is valid in all but the empty answer, and still not a verdict
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    _, used = gateway.json_and_model("judge", "ask", agents.JudgeOut, strong=True)
    assert used == MODEL and len(network.calls) == 2
    assert network.calls[0][1].url.host == "example.org"
    assert network.calls[1][0] - network.calls[0][0] == 2


@pytest.mark.parametrize("key", [None, "hidden\nsecret"])
def test_open_key_checked_before_any_call(open_model, network, tmp_path, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("NVIDIA_API_KEY")
    else:
        monkeypatch.setenv("NVIDIA_API_KEY", key)
    with pytest.raises(RuntimeError, match="NVIDIA_API_KEY") as error:
        llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    assert "secret" not in str(error.value) and not network.calls


def test_default_judge_stays_on_gemini(network, tmp_path, capture, monkeypatch):
    monkeypatch.setattr(llm.LLM, "open_client", lambda self: pytest.fail("default judge used the open client"))
    forecast, _, _ = analyse(tmp_path, capture)
    assert forecast.judge_model == "gemini-3.5-flash" and not network.calls


def test_open_fast_model_refused_in_live_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "FAST_MODEL", MODEL)
    with pytest.raises(RuntimeError, match="DESK_FAST_MODEL"):
        llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")


@pytest.mark.parametrize(
    ("model", "rpm", "expected"), [(MODEL, None, 30), (MODEL, "22", 22), ("models/flash", None, 5)]
)
def test_judge_pace_at_import(monkeypatch, model, rpm, expected):
    monkeypatch.delenv("DESK_STRONG_RPM", raising=False)
    monkeypatch.setenv("DESK_STRONG_MODEL", model)
    if rpm:
        monkeypatch.setenv("DESK_STRONG_RPM", rpm)
    code = "from desk import llm; print(llm._Limiter(13)._gap(llm.STRONG_MODEL))"
    assert float(subprocess.check_output([sys.executable, "-c", code])) == 60 / expected


def test_demos_stay_offline_when_the_shell_picks_an_open_judge(monkeypatch):
    monkeypatch.setenv("DESK_STRONG_MODEL", MODEL)
    code = "import tests; from desk import llm; print(llm.STRONG_MODEL, *sorted(llm.STAND_INS))"
    names = subprocess.check_output([sys.executable, "-c", code], text=True).split()
    assert names == ["gemini-3.5-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]


def test_a_stand_in_is_known_by_its_full_name_too():
    assert llm.is_stand_in("gemini-3.1-flash-lite") and llm.is_stand_in("models/gemini-3.1-flash-lite")
    assert not llm.is_stand_in("gemini-3.6-flash")


def test_a_silent_gemini_call_rests_the_model(network, tmp_path, monkeypatch):
    def silent(request):
        raise httpx.ReadTimeout("silent", request=request)

    rests = []
    monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: httpx.MockTransport(silent))
    monkeypatch.setattr(llm._Limiter, "penalize", lambda self, model, seconds: rests.append((model, seconds)))
    with pytest.raises(httpx.ReadTimeout):
        llm.LLM(mode="live", cache_path=tmp_path / "answers.gz").json("s", "p", agents.JudgeOut, strong=True)
    assert rests[: llm.STRONG_TRIES] == [("gemini-3.5-flash", 60.0)] * llm.STRONG_TRIES
    assert {seconds for _, seconds in rests[llm.STRONG_TRIES :]} == {10.0}
