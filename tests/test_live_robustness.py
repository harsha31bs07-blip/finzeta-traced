import datetime as dt
import logging
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from types import SimpleNamespace
from urllib.request import urlopen

import httpx
import pytest
import uvicorn
from fastapi.datastructures import State
from fastapi.testclient import TestClient
from pydantic import BaseModel

from desk import __main__ as cli
from desk import app as webapp
from desk import guard, llm, pipeline
from desk.schemas import Document, Kind

from .synthetic import fake_llm, market


def quiet(_message):
    pass


@pytest.fixture
def desk():
    return pipeline.Desk(market(), llm.LLM(mode="replay", fake=fake_llm), workers=2)


def filing(desk, doc_id, text, *, live=False):
    return Document(
        doc_id=doc_id,
        kind=Kind.FILING,
        date=desk.as_of.date(),
        company="S01",
        source="judge" if live else "NSE",
        text=text,
        meta={"added_live": True} if live else {},
    )


def test_serve_opens_port_and_serves_saved_state_before_refresh(desk, monkeypatch, tmp_path):
    desk.run_all(["S01"], emit=quiet)
    desk.write_outputs(tmp_path / "outputs")
    expected = desk.results["S01"].forecast.p_final
    initializing, load_market, refreshing, release, refreshed = Event(), Event(), Event(), Event(), Event()
    servers = []
    run = uvicorn.Server.run

    def register(server, *args, **kwargs):
        servers.append(server)
        return run(server, *args, **kwargs)

    def refresh(working, companies, emit):
        assert working.results["S01"].forecast.p_final == expected
        refreshing.set()
        release.wait(10)
        refreshed.set()

    def load(_path):
        initializing.set()
        assert load_market.wait(10)
        return market()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DESK_OFFLINE", "1")
    monkeypatch.setenv("DESK_LLM", "replay")
    monkeypatch.setattr(cli, "load", load)
    monkeypatch.setattr(sys, "argv", ["desk", "serve", "--port", "0"])
    monkeypatch.setattr(uvicorn.Server, "run", register)
    monkeypatch.setattr(pipeline.Desk, "run_all", refresh)
    monkeypatch.setattr(webapp, "DESK", None)
    monkeypatch.setattr(webapp.app, "state", State({"saved": None, "refreshing": False}))

    worker = Thread(target=cli.main, daemon=True)
    worker.start()
    try:
        assert initializing.wait(10)
        port = servers[0].servers[0].sockets[0].getsockname()[1]
        with urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
            assert response.status == 200
        with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as response:
            assert response.headers["X-Desk-Refreshing"] == "1"
            assert b'"company":"S01"' in response.read()
        load_market.set()
        assert refreshing.wait(10)
        with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as response:
            assert b'"company":"S01"' in response.read()
        assert not refreshed.is_set()
    finally:
        load_market.set()
        release.set()
        if servers:
            servers[0].should_exit = True
        worker.join(timeout=10)
    assert refreshed.is_set() and not worker.is_alive()


def test_live_deadline_and_stored_match(desk, monkeypatch):
    started, release = Event(), Event()
    monkeypatch.setenv("DESK_LIVE_DEADLINE", "0.1")

    def slow(_company):
        started.set()
        release.wait(5)
        return []

    known = "The company opened a new manufacturing plant in Pune."
    desk.add_item(filing(desk, "STORED", known), quiet)
    desk.live_check = slow
    try:
        start = time.monotonic()
        result = desk.add_item(filing(desk, "KNOWN", known, live=True), quiet)
        assert time.monotonic() - start < 1.1
        assert result["status"] == "already reflected"
        assert not started.is_set()

        start = time.monotonic()
        result = desk.add_item(filing(desk, "UNKNOWN", "The company opened a new plant in Chennai.", live=True), quiet)
        assert time.monotonic() - start < 1.1
        assert started.is_set()
        assert result["status"] == "unverified"
        assert result["reasons"][0] == "source unreachable"
        assert result["verification"]["live"]["error"].startswith("TimeoutError")
    finally:
        release.set()


def test_company_source_outage_describes_the_stored_check(desk):
    def unreachable(_company):
        raise RuntimeError("HTTP 403")

    desk.live_check = unreachable
    report = filing(
        desk,
        "LIVE-FRAUD",
        "Breaking: sources say the CFO of Company S01 has been arrested over a large accounting fraud. "
        "Shares could crash.",
        live=True,
    ).model_copy(update={"kind": Kind.NEWS})
    events = []
    result = desk.add_item(report, events.append)
    verification = result["verification"]
    count = verification["stored_official_docs"]
    assert count > 0
    assert result["status"] == "unverified"
    assert result["reasons"] == [
        "source unreachable",
        "unverified fraud/governance allegation: no official filing states it",
    ]
    assert verification["live"]["error"] == "RuntimeError: HTTP 403"
    expected = (
        "NSE announcements for S01 could not be reached live, "
        f"so the desk checked the {count} official documents on file."
    )
    assert expected in events
    assert all("RuntimeError" not in event for event in events)


def test_older_evidence_cannot_publish_after_a_newer_feed_job(desk, monkeypatch, caplog):
    desk.run_all(["S01"], emit=quiet)
    first_started, release_first = Event(), Event()
    research = pipeline.agents.research

    def delayed(gateway, company, sector, evidence, metrics):
        ids = {d.doc_id for d, _ in evidence}
        if "FIRST" in ids and "SECOND" not in ids:
            first_started.set()
            assert release_first.wait(10)
        return research(gateway, company, sector, evidence, metrics)

    monkeypatch.setattr(pipeline.agents, "research", delayed)
    caplog.set_level(logging.INFO, logger="desk.pipeline")
    with ThreadPoolExecutor(2) as workers:
        older = workers.submit(desk.add_item, filing(desk, "FIRST", "A power contract was signed in Pune."), quiet)
        try:
            assert first_started.wait(10)
            newer = desk.add_item(filing(desk, "SECOND", "The plant added a second production line."), quiet)
            latest, book = desk.results["S01"], desk.portfolio
            assert newer["re_analysed"] == ["S01"]
            assert latest.revision == 2 and not latest.error
        finally:
            release_first.set()
        assert older.result(timeout=10)["re_analysed"] == []
    assert desk.results["S01"] is latest
    assert desk.portfolio is book
    assert "discarded stale analysis (evidence revision 1, latest 2)" in caplog.text


def test_failed_rerun_keeps_adjustment_book_and_error_status(desk, monkeypatch):
    desk.run_all(["S01"], emit=quiet)
    before = desk.results["S01"]
    assert before.forecast.p_final != before.forecast.p_base
    portfolio = desk.portfolio
    weights = desk.weights.copy()

    def missing(*_args):
        raise llm.ReplayMissError("new evidence has no replay answer")

    monkeypatch.setattr(pipeline.agents, "research", missing)
    desk.add_item(filing(desk, "MISSING", "The company commissioned a new warehouse this week."), quiet)
    result = desk.results["S01"]
    assert result.forecast is before.forecast
    assert result.explanation == before.explanation
    assert desk.portfolio is portfolio
    assert desk.weights.equals(weights)
    reason, timestamp = result.error.split(" at ")
    assert reason == "Replay answer missing"
    assert dt.datetime.fromisoformat(timestamp).tzinfo is not None
    monkeypatch.setattr(webapp, "DESK", desk)
    forecast = TestClient(webapp.app).get("/api/state").json()["forecasts"][0]
    assert forecast["error"] is True and forecast["error_detail"] == result.error


def test_two_limiters_share_model_slots_and_cooldown(monkeypatch, tmp_path):
    now = 10_000.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(llm, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now, time=lambda: now))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("DESK_RPM", "12")
    first = llm.LLM(mode="live", cache_path=tmp_path / "first" / "answers.gz")
    second = llm.LLM(mode="live", cache_path=tmp_path / "second" / "answers.gz")
    a, b = first.limiter, second.limiter
    model = "test-model"
    starts = []
    for limiter in [a, b] * 7:
        pick, wait = limiter.reserve([model])
        sleep(wait)
        limiter.dispatch(pick)
        starts.append(now)
    assert sum(t < starts[0] + 60 for t in starts) == 12
    assert all(second - first == 5 for first, second in zip(starts[:-1], starts[1:], strict=True))

    pick, wait = a.reserve([model])
    cooldown_end = now + 30
    b.penalize(model, 30)
    sleep(wait)
    assert now < cooldown_end
    a.dispatch(pick)
    assert now == cooldown_end

    class Answer(BaseModel):
        ok: bool

    attempts = []

    def generate_content(**_kwargs):
        attempts.append(now)
        if len(attempts) == 1:
            raise RuntimeError("429 retry in 30s")
        return SimpleNamespace(parsed=Answer(ok=True), usage_metadata=None)

    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(second, "client", lambda: client)
    assert second._call(model, "system", "prompt", Answer, 0.2)[0] == {"ok": True}
    assert attempts[1] - attempts[0] == 30


@pytest.mark.parametrize(
    ("hint", "seconds"),
    [
        ("Please retry in 37.5s.", 37.5),
        ("Please retry in 23h6m16.5s.", 83176.5),
        ("Please retry in 5m2s.", 302),
        ("Please retry in 850ms.", 0.85),
        ("RESOURCE_EXHAUSTED", None),
    ],
)
def test_retry_hint_is_read_in_full(hint, seconds):
    assert llm._retry_after(hint) == seconds


def test_daily_quota_belongs_to_the_judge_and_is_not_retried(tmp_path, monkeypatch):
    now = 1000.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    class Answer(BaseModel):
        ok: bool

    sent, flash_left = [], 2

    def generate_content(model, **_kwargs):
        nonlocal flash_left
        sent.append(model)
        if "lite" not in model:
            if not flash_left:
                raise RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 23h6m16.8s.")
            flash_left -= 1
            return SimpleNamespace(parsed=Answer(ok=True), usage_metadata=None, model_version="gemini-3.6-flash")
        return SimpleNamespace(parsed=Answer(ok=True), usage_metadata=None, model_version=model)

    monkeypatch.setattr(llm, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now, time=lambda: now))
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(gateway, "client", lambda: client)

    for i in range(30):  # a burst of analyst calls rotates between the Lite models only
        gateway.json("system", f"view {i}", Answer)
    assert all("lite" in m for m in sent)

    sent.clear()
    for i in range(5):  # back-to-back verdicts: two from Flash, then one refused try, then Lite without asking again
        gateway.json("system", f"verdict {i}", Answer, strong=True)
    assert [m for m in sent if "lite" not in m] == [llm.STRONG_MODEL] * 3
    assert len(sent) == 6
    assert gateway.answered["Answer"]["gemini-3.6-flash"] == 2  # the model that answered, not the one asked

    for lite in ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"):  # nobody sleeps until tomorrow
        gateway.limiter.penalize(lite, 80000)
    with pytest.raises(llm.QuotaExhaustedError):
        gateway._retry("gemini-3.1-flash-lite", lambda m: None)
    with pytest.raises(llm.QuotaExhaustedError):
        gateway.limiter.dispatch("gemini-3.1-flash-lite")


class Verdict(BaseModel):
    ok: bool


@pytest.fixture
def paced(tmp_path, monkeypatch):
    """A live gateway on a fake clock; set `paced.answer` to a function that raises for a model that should fail."""
    clock = SimpleNamespace(now=1_000_000.0)
    run = SimpleNamespace(clock=clock, sent=[], answer=lambda model: None)

    def sleep(seconds):
        clock.now += seconds

    def generate_content(model, **_kwargs):
        run.sent.append(model)
        run.answer(model)
        return SimpleNamespace(parsed=Verdict(ok=True), usage_metadata=None, model_version=model)

    fake_time = SimpleNamespace(sleep=sleep, monotonic=lambda: clock.now, time=lambda: clock.now)
    monkeypatch.setattr(llm, "time", fake_time)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    run.gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(run.gateway, "client", lambda: client)
    return run


def test_cost_meter_prices_every_model_and_counts_the_ones_it_cannot(paced, monkeypatch):
    """The tokens of the Dec 20 run by answering model: Sentry's cost column said $0.284 where this meter said $0.11."""
    monkeypatch.setitem(llm.PRICES, "gemini-3.6-flash", (0.75, 3.75))  # that day's price
    paced.gateway._record("a", "gemini-3.5-flash-lite", "ViewOut", {}, 201_946, 20_325)
    paced.gateway._record("b", "gemini-3.1-flash-lite", "ViewOut", {}, 198_387, 21_613)
    paced.gateway._record("c", "gemini-3.6-flash", "JudgeOut", {}, 26_666, 18_820)
    assert paced.gateway.usage["usd"] == pytest.approx(0.284, abs=0.0005)
    assert paced.gateway.usage["unpriced_calls"] == 0

    paced.gateway._record("d", "gemini-9-unknown", "JudgeOut", {}, 1_000, 1_000)
    assert paced.gateway.usage["unpriced_calls"] == 1


def test_judge_patience_is_one_budget_for_the_whole_verdict(paced):
    failures = {"gemini-3.5-flash-lite": 2, "gemini-3.1-flash-lite": 2}

    def answer(model):
        if model == llm.STRONG_MODEL:
            raise RuntimeError("429 RESOURCE_EXHAUSTED. Please retry in 60s.")
        if failures[model]:
            failures[model] -= 1
            raise RuntimeError("503 UNAVAILABLE")

    paced.answer = answer
    start = paced.clock.now
    assert paced.gateway.json("system", "verdict", Verdict, strong=True).ok
    assert paced.sent.count(llm.STRONG_MODEL) == 2  # at 0 s and 60 s
    assert paced.clock.now - start < 120


def test_judge_does_not_sleep_through_a_cooldown_set_after_its_reservation(paced):
    limiter, reserve = paced.gateway.limiter, paced.gateway.limiter.reserve

    def reserve_then_cooldown(models, patience=1.0):
        pick = reserve(models, patience)
        if pick[0] == llm.STRONG_MODEL:
            limiter.penalize(llm.STRONG_MODEL, 550)  # another process was refused in the meantime
        return pick

    limiter.reserve = reserve_then_cooldown
    start = paced.clock.now
    assert paced.gateway.json("system", "verdict", Verdict, strong=True).ok
    assert "lite" in paced.sent[0] and paced.clock.now - start < 90


def test_dispatch_limit_covers_cooldowns_that_follow_each_other(paced, monkeypatch):
    limiter, sleep = paced.gateway.limiter, llm.time.sleep

    def sleep_then_cooldown(seconds):
        sleep(seconds)
        limiter.penalize("flash", 60)

    monkeypatch.setattr(llm.time, "sleep", sleep_then_cooldown)
    limiter.penalize("flash", 60)
    start = paced.clock.now
    with pytest.raises(llm.QuotaExhaustedError):
        limiter.dispatch("flash", 90)
    assert paced.clock.now - start == 60


def test_judge_leaves_a_model_that_keeps_sending_broken_json(paced):
    def answer(model):
        paced.clock.now += 5  # long enough for the next slot of the same model to be free
        if model == llm.STRONG_MODEL:
            raise ValueError("broken JSON")

    paced.answer = answer
    assert paced.gateway.json("system", "verdict", Verdict, strong=True).ok
    assert paced.sent == [llm.STRONG_MODEL] * llm.STRONG_TRIES + ["gemini-3.5-flash-lite"]


def test_overloaded_judge_model_rests_for_every_verdict(paced):
    def answer(model):
        if model == llm.STRONG_MODEL:
            raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")

    paced.answer = answer
    start = paced.clock.now
    for i in range(3):
        assert paced.gateway.json("system", f"verdict {i}", Verdict, strong=True).ok
    minutes = (paced.clock.now - start) / 60
    assert paced.sent.count(llm.STRONG_MODEL) <= minutes + 1  # one call a minute, not one every 10 s per verdict


def test_judge_model_gets_at_most_five_calls_a_minute(paced):
    times = []
    paced.answer = lambda model: times.append(paced.clock.now)
    for _ in range(7):
        paced.gateway._retry(llm.STRONG_MODEL, lambda m: paced.gateway._call_once(m, "s", "p", Verdict, 0.2))
    assert paced.sent == [llm.STRONG_MODEL] * 7
    assert min(b - a for a, b in zip(times, times[5:], strict=False)) >= 60


def test_any_strong_model_has_lite_stand_ins(tmp_path):
    code = "from desk import llm; print(llm.FALLBACKS[llm.STRONG_MODEL])"
    env = {**os.environ, "DESK_STRONG_MODEL": "gemini-3.6-flash"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    assert "gemini-3.5-flash-lite" in out


@pytest.mark.parametrize(("message", "rest"), [("Expecting value: char 503", 0), ("503 UNAVAILABLE id=4295", 60)])
def test_only_the_http_status_rests_the_judge_model(paced, message, rest):
    def answer(model):
        if len(paced.sent) == 1:
            raise RuntimeError(message)

    paced.answer = answer
    start = paced.clock.now
    assert paced.gateway.json("system", "verdict", Verdict, strong=True).ok
    assert paced.sent == [llm.STRONG_MODEL] * 2
    assert rest <= paced.clock.now - start <= rest + 15


@pytest.mark.parametrize("error", [httpx.ReadTimeout("timed out"), RuntimeError("504 DEADLINE_EXCEEDED")])
def test_call_that_hangs_is_not_sent_to_the_judge_model_again(paced, error):
    def answer(model):
        if model == llm.STRONG_MODEL:
            paced.clock.now += llm.CALL_TIMEOUT
            raise error

    paced.answer = answer
    start = paced.clock.now
    assert paced.gateway.json("system", "verdict", Verdict, strong=True).ok
    assert paced.sent == [llm.STRONG_MODEL, "gemini-3.5-flash-lite"]
    assert paced.clock.now - start < llm.CALL_TIMEOUT + 5


def test_client_is_built_before_the_slot_is_taken(paced, monkeypatch):
    order, client = [], paced.gateway.client()
    dispatch = paced.gateway.limiter.dispatch
    monkeypatch.setattr(paced.gateway, "client", lambda: order.append("client") or client)
    monkeypatch.setattr(paced.gateway.limiter, "dispatch", lambda *a: order.append("slot") or dispatch(*a))
    paced.gateway.json("system", "view", Verdict)
    assert order[:2] == ["client", "slot"]


@pytest.mark.parametrize("hint", ["", " Please retry in 37s."])
def test_daily_quota_without_a_long_hint_is_not_retried(paced, hint):
    def answer(model):
        if model == llm.STRONG_MODEL:
            raise RuntimeError(f"429 RESOURCE_EXHAUSTED. GenerateRequestsPerDayPerProjectPerModel-FreeTier{hint}")

    paced.answer = answer
    for i in range(3):
        paced.gateway.json("system", f"verdict {i}", Verdict, strong=True)
    assert paced.sent.count(llm.STRONG_MODEL) == 1


@pytest.mark.parametrize("named", ["gemini-3.5-flash", "gemini-3.6-flash"])
def test_cached_tool_turn_by_the_strong_model_does_not_send_the_next_one_there(paced, monkeypatch, named):
    asked = []
    monkeypatch.setattr(paced.gateway, "_turn_once", lambda m, *_: asked.append(m) or ({}, 0, 0, m))
    paced.gateway.turn(named, "system", [], [])
    assert asked == [llm.FAST_MODEL]


def test_either_lite_model_can_stand_in_for_the_other(paced):
    for busy, other in [
        ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite"),
        ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
    ]:
        paced.clock.now += 1000
        paced.gateway.limiter.penalize(busy, 60)
        assert paced.gateway._retry(busy, lambda m: m) == other


def test_refused_calls_do_not_push_the_queue_back(paced):
    limiter, lite = paced.gateway.limiter, "gemini-3.5-flash-lite"
    limiter.penalize(lite, 5000)
    for _ in range(150):
        assert limiter.reserve([lite])[1] > llm.MAX_WAIT
    paced.clock.now += 5001
    assert limiter.reserve([lite])[1] == 0


def test_daily_penalty_ends_on_time_after_a_reboot(tmp_path, monkeypatch):
    clock = SimpleNamespace(uptime=1000.0, wall=1_000_000.0)
    monkeypatch.setattr(llm, "time", SimpleNamespace(monotonic=lambda: clock.uptime, time=lambda: clock.wall))
    state = tmp_path / "quota.json"
    llm._Limiter(13, state).penalize("flash", 80000)
    clock.uptime, clock.wall = 10.0, clock.wall + 3600  # rebooted an hour later: still out of quota
    assert llm._Limiter(13, state).reserve(["flash"])[1] == pytest.approx(76400)
    clock.uptime, clock.wall = 1010.0, clock.wall + 80000  # rebooted the next day: free again
    assert llm._Limiter(13, state).reserve(["flash"])[1] == 0


def test_threads_share_one_gemini_client(tmp_path, monkeypatch):
    from google import genai

    made = []

    def slow_client(api_key, http_options):
        assert http_options.timeout == 150_000  # a call without a limit hung for 270 s
        time.sleep(0.05)  # long enough for every thread to find no client yet
        made.append(api_key)
        return object()

    monkeypatch.setattr(genai, "Client", slow_client)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    with ThreadPoolExecutor(4) as pool:
        clients = list(pool.map(lambda _: gateway.client(), range(4)))
    assert len(made) == 1
    assert len({id(c) for c in clients}) == 1


def test_warm_cache_reuses_start_up_results(tmp_path, monkeypatch):
    from desk.pipeline import _warm

    calls = []

    def double(x):
        calls.append(x)
        return x * 2

    monkeypatch.setenv("DESK_WARM_CACHE", str(tmp_path))
    assert _warm(double, 3) == 6 and _warm(double, 3) == 6
    assert calls == [3]
    monkeypatch.delenv("DESK_WARM_CACHE")
    assert _warm(double, 3) == 6 and calls == [3, 3]


def test_cached_screening_prewarms_category_cache(monkeypatch):
    snapshot = market()
    screening = guard.screen(snapshot.docs)
    guard._category_matches.cache_clear()
    warm = pipeline._warm

    def from_cache(fn, *args):
        return screening if fn is guard.screen else warm(fn, *args)

    monkeypatch.setattr(pipeline, "_warm", from_cache)
    desk = pipeline.Desk(snapshot, None)
    assert desk.screening is screening
    misses = guard._category_matches.cache_info().misses
    for doc in snapshot.docs:
        guard.categories(doc.title + "\n" + doc.text)
    assert guard._category_matches.cache_info().misses == misses
