"""Repeat the finding with no key: who answers the judge when the other agents may use its model?

    python -m tests.quota_demo           print both runs, counted from their spans
    python -m tests.quota_demo --send    send both to the project in SENTRY_DSN, as two environments: use a scratch
                                         project, because the token counts are made up and every refused call
                                         arrives as an error event

The desk analyses 15 made-up companies twice, with one difference: in the first run it gets the fallback table it had
before the fix, so an agent whose own model is busy may use the judge's. The network is fake but keeps the free tier's
limits for that model: 20 calls a day and 5 a minute. A call refused for the minute limit still uses one of the day's 20
(REFUSED_COUNT): the live runs show that failed calls count, not that refused ones do. As in the live runs, four workers
share the models, and a call takes the average time of the live run of Dec 17, on a clock that jumps instead of waiting.
The counts are this simulation's, not the live ones, and they depend on these settings. The models and the pace are
fixed (PINNED): DESK_FAST_MODEL, DESK_STRONG_MODEL, DESK_RPM and DESK_STRONG_RPM do not change them.
"""

import json
import sys
import tempfile
from collections import deque
from contextlib import contextmanager
from heapq import heappop, heappush
from itertools import count
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest
from google import genai

from desk import agents, llm, pipeline, tracing

from . import test_tracing as fixture
from .synthetic import SECTORS, market

OWN = ("gemini-3.5-flash", "gemini-3.6-flash")  # two names of the judge's model, which share one quota
SHARED = {
    "gemini-3.5-flash-lite": ["gemini-3.1-flash-lite", *OWN],
    "gemini-3.5-flash": ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
}
RUNS = {"demo-shared": SHARED, "demo-reserved": llm.FALLBACKS}  # environment name -> fallback table
COMPANIES = dict(zip([f"S{i:02}" for i in range(1, 16)], [*SECTORS.values()] * 2, strict=False))
WORKERS, LITE_SECONDS, OWN_SECONDS, REFUSED_SECONDS = 4, 3.0, 42.0, 0.1
DAY, MINUTE = 20, 5  # calls the judge's model allows a day and a minute
REFUSED_COUNT = (
    True  # does a call refused for the minute limit use one of the day's? F10 shows it only for failed calls
)
# The settings that the fallback tables and the limits above were written for. The desk reads them once, when it is
# imported, and some modules keep a copy, so each copy is reset while a run is on.
PINNED = {"FAST_MODEL": "gemini-3.5-flash-lite", "STRONG_MODEL": "gemini-3.5-flash", "STRONG_RPM": 5.0}
HEAD = "The judge's own model is"
ROWS = {
    "verdicts": "Verdicts",
    "green": "  with a green span",
    "own": "  given by the judge's own model",
    "taken": "Its answers that went to other agents",
    "failed": "Failed calls to it",
}


class Clock:
    """Virtual time for parallel workers: one runs until it sleeps, then the one that wakes first goes on."""

    def __init__(self):
        self.now, self.asleep, self.order = 1_000_000.0, [], count()

    def queue(self, seconds: float = 0.0) -> Event:
        """Add a sleeper; its event is set when it may run on."""
        turn = Event()
        heappush(self.asleep, (self.now + seconds, next(self.order), turn))
        return turn

    def wake_next(self) -> None:
        """Jump to the time of the next sleeper and let it run."""
        if self.asleep:
            self.now, _, turn = heappop(self.asleep)
            turn.set()

    def sleep(self, seconds: float) -> None:
        """Stand in for time.sleep."""
        turn = self.queue(seconds)
        self.wake_next()
        turn.wait()

    @contextmanager
    def pool(self, workers: int):
        """Stand in for ThreadPoolExecutor, whose workers would take turns in a different order each time."""

        def run_all(work, items):
            todo, done = deque(enumerate(items)), {}

            def worker(turn):
                turn.wait()
                try:
                    while todo:
                        i, item = todo.popleft()
                        done[i] = work(item)
                finally:
                    self.wake_next()

            threads = [Thread(target=worker, args=[self.queue()]) for _ in range(workers)]
            for t in threads:
                t.start()
            self.wake_next()
            for t in threads:
                t.join()
            return [done[i] for i in sorted(done)]

        yield SimpleNamespace(map=run_all)


class FreeTier(fixture.Gemini):
    """Answers like the API, which allows the judge's model 20 calls a day and 5 a minute."""

    def __init__(self, clock: Clock):
        self.broken, self.clock, self.calls, self.spent = True, clock, [], 0  # spent: the day's calls that are used up

    def __call__(self, request):
        model = request.url.path.split("/")[-1].split(":")[0]
        refusal, seconds = None, LITE_SECONDS
        if model in OWN:
            model, seconds = OWN[1], OWN_SECONDS  # Google answers with the newer name
            self.calls.append(self.clock.now)
            if self.spent >= DAY:
                refusal = "Quota exceeded: RequestsPerDayPerProjectPerModel. Please retry in 23h5m33.9s."
            else:
                if sum(self.clock.now - t < 60 for t in self.calls) > MINUTE:
                    refusal = "Quota exceeded: RequestsPerMinutePerProjectPerModel. Please retry in 30s."
                if refusal is None or REFUSED_COUNT:
                    self.spent += 1
        self.clock.sleep(REFUSED_SECONDS if refusal else seconds)
        return fixture.refuse(refusal) if refusal else self.answer(json.loads(request.content), model)


def analyse(run: str, folder: Path, patch: pytest.MonkeyPatch) -> None:
    """Analyse the companies under one fallback table; no key is read, so the real quota file is not touched."""
    clock = Clock()
    patch.setattr(llm, "time", SimpleNamespace(sleep=clock.sleep, monotonic=lambda: clock.now, time=lambda: clock.now))
    patch.setattr(llm, "FALLBACKS", RUNS[run])
    if run == next(iter(RUNS)):  # the desk as it was: a stand-in's verdict looked fine in the trace
        patch.setattr(agents, "unsigned", lambda reason: None)
    patch.setattr(pipeline, "ThreadPoolExecutor", clock.pool)
    patch.setattr(tracing, "RUN_ID", f"{tracing.RUN_ID}-{run}")  # the two runs are separate conversations
    for module in [m for name, m in sys.modules.items() if name.startswith("desk.")]:
        for name, value in PINNED.items():
            if hasattr(module, name):
                patch.setattr(module, name, value)
    for name in ("DESK_RPM", "DESK_WARM_CACHE", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        patch.delenv(name, raising=False)
    gateway = llm.LLM(mode="live", cache_path=folder / "answers.gz")
    http = httpx.Client(transport=httpx.MockTransport(FreeTier(clock)), event_hooks=tracing.HTTP_HOOKS)
    gateway._client = genai.Client(api_key="no-key", http_options=genai.types.HttpOptions(httpx_client=http))
    desk = pipeline.Desk(market(sectors=COMPANIES), gateway, workers=WORKERS, investigate=True)
    desk.run_all(list(COMPANIES), emit=lambda msg: None)
    fixture.sentry_sdk.flush()


def tally(spans: list[dict]) -> dict[str, int]:
    """Answer the README's questions from the spans alone, with the README's filters."""
    rows = [(s["status"], fixture.attrs(s)) for s in spans]
    judge = [
        (status, a)
        for status, a in rows
        if a.get("sentry.op") == "gen_ai.invoke_agent" and a["gen_ai.agent.name"] == "Judge"
    ]
    calls = [
        (status, a) for status, a in rows if a.get("sentry.op") == "gen_ai.chat" and a["gen_ai.request.model"] in OWN
    ]
    return {
        "verdicts": len(judge),
        "green": sum(status == "ok" for status, _ in judge),
        "own": sum(a["finzeta.model_used"] in OWN for _, a in judge),
        "taken": sum(status == "ok" and a["gen_ai.agent.name"] != "Judge" for status, a in calls),
        "failed": sum(status == "error" for status, _ in calls),
    }


def simulate(run: str, send: bool = False) -> dict[str, int]:
    """Analyse the companies under one fallback table; count the answers from the spans, or send them to Sentry."""
    capture = fixture.Capture()
    if not send:
        tracing.init(dsn="https://key@o1.ingest.sentry.io/1", transport=capture)
    elif not tracing.init(environment=run):
        sys.exit("SENTRY_DSN is not set")
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        analyse(run, Path(folder), patch)
    fixture.sentry_sdk.get_global_scope().set_client(None)
    return tally(capture.spans)


def main(args: list[str]) -> dict[str, dict[str, int]]:
    """Analyse the companies under both tables, then print the counts or leave the spans in Sentry."""
    counts = {run: simulate(run, "--send" in args) for run in RUNS}
    if "--send" in args:
        print(f"Sent to the environments {' and '.join(RUNS)}.")
        return counts
    print(f"{HEAD:<40}{'shared':>8}{'reserved':>10}")
    for key, label in ROWS.items():
        shared, reserved = (c[key] for c in counts.values())
        print(f"{label:<40}{shared:>8}{reserved:>10}")
    return counts


if __name__ == "__main__":
    main(sys.argv[1:])
