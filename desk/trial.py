"""Test the desk's judge on invented cases with a known direction."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import sentry_sdk

from . import agents, guard, tracing
from .llm import FAST_MODEL, LLM, SIGNERS, STRONG_MODEL, RefusedError, _is_open
from .quant import FORMULAS
from .schemas import Claim, Document, Kind, Metric, View
from .store import Store
from .verify import check_claim

CASES = json.loads(Path(__file__).with_name("trial_cases.json").read_text(encoding="utf-8"))
RECORDED = Path(__file__).with_name("trial_recorded.json")
VALUES = {"ret_5d": 0.0011, "rel_20d": 0.0008, "rel_60d": -0.0012, "vol_ratio": 1.0031, "volume_z": 0.0214}
DAY = date(2026, 12, 9)
MARKS = {
    "ready": "Marks ready-made: each claim comes with its direction and weight",
    "none": "No marks: the judge has to see the direction and the weight itself",
    "agent": "Marked by the desk's research agent, which got the bare filings",
}
READER = "research agent"
_MARK = re.compile(r"^(- \[\S+\]) \(\w+, materiality \d\)", re.M)


def _metrics(name: str, *, days: bool = False) -> list[Metric]:
    """The same flat market for every company. The citation check needs the length of each window."""
    length = {"ret_5d": "5 trading days, ", "rel_20d": "20 trading days, "}
    return [
        Metric(
            company=name,
            metric_id=f"{name}:{key}",
            name=key,
            value=value,
            formula=FORMULAS[key],
            window=(length.get(key, "60 trading days, ") if days else "") + f"daily closes to {DAY}",
        )
        for key, value in VALUES.items()
    ]


def read(gateway: LLM, case: dict) -> list[Claim]:
    """Let the desk's research agent mark the bare filings, and keep the claims that pass the desk's citation check."""
    name = case["id"]
    docs = [
        Document(
            doc_id=f"{name}-F{i}", kind=Kind.FILING, date=DAY, company=name, source="exchange filing", text=c["text"]
        )
        for i, c in enumerate(case["claims"], 1)
    ]
    store, metrics = Store(docs), _metrics(name, days=True)
    evidence = [(d, store.passages[p]) for d in docs for p in store.by_doc[d.doc_id]]
    # No other model may mark the files under this agent's name.
    exact = SimpleNamespace(json=lambda *question: gateway.json_and_model(*question, exact_model=FAST_MODEL)[0])
    with tracing.company_run("trial", name):
        drafts = agents.research(exact, name, "", evidence, metrics)
    screening, by_id = guard.screen(docs, DAY), {m.metric_id: m for m in metrics}
    return [c for c in (check_claim(d, store, screening, by_id) for d in drafts) if c.verified]


def _cited(case: dict, claims: list[Claim]) -> dict[int, str]:
    """Which of the agent's claims stands for which filing. One that also cites the serious filing stands for neither:
    the analysts cite routine filings only."""
    serious = {i for i, c in enumerate(case["claims"], 1) if c["materiality"] > 1}
    names: dict[int, str] = {}
    for claim in claims:
        filings = {int(c.doc_id.rsplit("-F", 1)[1]) for c in claim.citations}
        if len(filings) == 1 or not filings & serious:
            for i in filings:
                names.setdefault(i, claim.claim_id)
    return names


def prompt(case: dict, marks: str = "ready", read_claims: list[Claim] | None = None) -> tuple[str, str]:
    """Give every company the same flat market and three analysts who cite only routine filings."""
    name = case["id"]
    if marks == "agent":
        claims, names = read_claims or [], _cited(case, read_claims or [])
    else:
        claims = [
            Claim(company=name, claim_id=f"{name}:C{i}", verified=True, **c) for i, c in enumerate(case["claims"], 1)
        ]
        names = {i: c.claim_id for i, c in enumerate(claims, 1)}
    # A filing that the research agent left out has no claim to cite.
    routine = [f" [{names[i]}]" if i in names else "" for i, c in enumerate(case["claims"], 1) if c["materiality"] == 1]
    analysts = list(agents.ANALYSTS)
    views = []
    for i, (who, view) in enumerate(zip(analysts, case["analysts"], strict=True)):
        objection = (
            "The filing you cite is routine as well"
            if view["stance"] == "neutral"
            else "Your view is not strong enough. The filings leave no room for doubt"
        )
        views.append(
            View(
                agent=who,
                stance=view["stance"],
                argument=f"{view['text']}{routine[i]}.",
                challenge=f"to {analysts[(i + 1) % len(analysts)]}: {objection}{routine[i + 1]}.",
            )
        )
    system, question = agents.judge_prompt(name, 0.52, 0.52, claims, _metrics(name), views)
    return system, _MARK.sub(r"\1", question) if marks == "none" else question


def ask(
    gateway: LLM, model: str, case: dict, rep: int, marks: str = "ready", read_claims: list[Claim] | None = None
) -> str:
    """Trace a verdict separately from the attempts it took to get one."""
    system, question = prompt(case, marks, read_claims)
    with tracing.company_run("trial", case["id"]), tracing.agent("Judge", case["id"]):
        answer, used = gateway.json_and_model(system, question, agents.JudgeOut, exact_model=model, repetition=rep)
        right = answer.lean == case["expected"]
        tracing.note(
            model_used=used,
            lean=answer.lean,
            strength=answer.strength,
            expected=case["expected"],
            case_kind=case["kind"],
            right=right,
            rep=rep,
        )
        if not right:
            tracing.failed("wrong_verdict")
        return answer.lean


def run(models: list[str] | None, reps: int, workers: int, marks: str = "ready") -> None:
    """Ask each selected judge independently, alternating kinds in case quota runs out."""
    gateway = LLM(cache_path=os.environ.get("DESK_CACHE", "runs/trial.jsonl.gz"), check_defaults=False)
    votes = {m: {} for m in models or (*SIGNERS, STRONG_MODEL)}
    errors = {}
    ready, stopped = [], set()
    for model in (*votes, *([READER] if marks == "agent" else [])):
        try:
            if gateway.mode == "live" and gateway.fake is None:
                if _is_open(model):
                    gateway.open_client()
                else:
                    gateway.client()
            ready.append(model)
        except RuntimeError as exc:
            errors[model] = str(exc).split(" (or run with")[0]  # replay is no way to run a trial
            stopped.add(model)

    judges = [m for m in ready if m != READER]

    def attempt(who, call):
        if who in stopped:
            return None
        try:
            return call()
        except RefusedError as exc:
            stopped.add(who)
            reason = tracing._clean(" ".join(str(exc).split()))  # the reply may quote the key
            errors[who] = f"stopped: {reason[:200]}"
        except Exception as exc:
            errors.setdefault(who, type(exc).__name__)
        return None

    # The file has six blocks of 15. Take one case from each block in turn.
    ordered = [case for offset in range(15) for case in CASES[offset::15]]
    claims = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        if marks == "agent" and judges:  # each file is read once, so every judge gets the same marks
            found = pool.map(lambda c: attempt(READER, lambda: read(gateway, c)), ordered)
            claims = {c["id"]: f for c, f in zip(ordered, found, strict=True) if f is not None}
            ordered = [c for c in ordered if c["id"] in claims]
        jobs = [(m, c, rep) for rep in range(reps) for c in ordered for m in judges]
        leans = pool.map(
            lambda j: attempt(j[0], lambda: ask(gateway, *j, marks=marks, read_claims=claims.get(j[1]["id"]))), jobs
        )
        for (model, case, rep), lean in zip(jobs, leans, strict=True):
            if lean is not None:
                votes[model][case["id"], rep] = lean
    sentry_sdk.flush(15)
    if READER in errors:
        print(f"The research agent ({FAST_MODEL}) read {len(claims)} of {len(CASES)} files. {errors[READER]}\n")
    report(votes, dict.fromkeys(votes, reps), errors=errors)
    if not judges or (marks == "agent" and READER not in ready):
        print("\nThe saved verdicts need no key: python -m desk trial --recorded")


def record(path: Path, marks: str = "ready") -> None:
    """Keep just the verdicts, crediting the model that answered. Undated logs use the snapshot date."""
    snapshot = date.fromtimestamp(path.stat().st_mtime).isoformat()
    saved = json.loads(RECORDED.read_text(encoding="utf-8")) if RECORDED.exists() else []
    rows = [r for r in saved if r["marks"] != marks]
    with path.open(encoding="utf-8") as source:
        for line in source:
            r = json.loads(line)
            rows.append(
                {
                    "marks": marks,
                    "case": r["case"],
                    "model": r.get("served") or r["model"],
                    "rep": r.get("rep", 0),
                    "lean": r["out"]["lean"],
                    "strength": r["out"]["strength"],
                    "date": r.get("date") or snapshot,
                }
            )
    rows.sort(key=lambda r: (list(MARKS).index(r["marks"]), r["model"], r["rep"], r["case"]))
    RECORDED.write_text("[\n  " + ",\n  ".join(map(json.dumps, rows)) + "\n]\n", encoding="utf-8")
    print(f"Saved {sum(r['marks'] == marks for r in rows)} verdicts in {RECORDED.name}")


def recorded() -> None:
    """Score the saved answers without starting Sentry or an API client."""
    saved = json.loads(RECORDED.read_text(encoding="utf-8"))
    for marks, title in MARKS.items():
        votes, reps = {}, {}
        for r in (r for r in saved if r["marks"] == marks):
            model = r["model"]
            votes.setdefault(model, {})[r["case"], r["rep"]] = r["lean"]
            reps[model] = max(reps.get(model, 0), r["rep"] + 1)
        if votes:
            print(f"{title}\n")
            report(votes, reps)
            print()


def report(votes: dict, reps: dict, *, errors: dict | None = None) -> None:
    """Show correct directions per repetition and list wrong verdicts separately from missing answers."""
    width = max(len(m) for m in ("Model", *votes))
    print(f"{'Model':<{width}}  Empty files left alone  Evidence found  Stood against the crowd  No answer")
    wrong = []
    for model, answers in votes.items():
        scores = []
        for rep in range(reps[model]):
            right, asked = Counter(), Counter()
            for case in CASES:
                lean = answers.get((case["id"], rep))
                kind = case["kind"].split("_")[0]
                asked[kind] += lean is not None
                right[kind] += lean == case["expected"]
                if lean not in (None, case["expected"]):
                    wrong.append(f"{model} #{rep + 1} {case['id']} expected {case['expected']}, given {lean}")
            scores.append((right, asked))
        empty, found, stood = (", ".join(f"{r[k]}/{n[k]}" for r, n in scores) for k in ("loud", "gun", "against"))
        total = len(CASES) * reps[model]
        missing = total - len(answers)
        status = f"  incomplete ({len(answers)}/{total} answered)" if missing else ""
        if errors and model in errors:
            status += f"  {errors[model]}"
        print(f"{model:<{width}}  {empty:<22}  {found:<14}  {stood:<23}  {missing}{status}")
    if wrong:
        print("\nWrong verdicts")
        print("\n".join(wrong))
