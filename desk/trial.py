"""Test the desk's judge on invented cases with a known direction."""

from __future__ import annotations

import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import sentry_sdk

from . import agents, tracing
from .llm import LLM, SIGNERS, STRONG_MODEL, RefusedError, _is_open
from .quant import FORMULAS
from .schemas import Claim, Metric, View

CASES = json.loads(Path(__file__).with_name("trial_cases.json").read_text(encoding="utf-8"))
RECORDED = Path(__file__).with_name("trial_recorded.json")
VALUES = {"ret_5d": 0.0011, "rel_20d": 0.0008, "rel_60d": -0.0012, "vol_ratio": 1.0031, "volume_z": 0.0214}


def prompt(case: dict) -> tuple[str, str]:
    """Give every company the same flat market and three analysts who cite only routine filings."""
    name = case["id"]
    claims = [Claim(company=name, claim_id=f"{name}:C{i}", verified=True, **c) for i, c in enumerate(case["claims"], 1)]
    metrics = [
        Metric(
            company=name,
            metric_id=f"{name}:{key}",
            name=key,
            value=value,
            formula=FORMULAS[key],
            window="daily closes to 2026-12-09",
        )
        for key, value in VALUES.items()
    ]
    routine = [c.claim_id for c in claims if c.materiality == 1]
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
                argument=f"{view['text']} [{routine[i]}].",
                challenge=f"to {analysts[(i + 1) % len(analysts)]}: {objection} [{routine[i + 1]}].",
            )
        )
    return agents.judge_prompt(name, 0.52, 0.52, claims, metrics, views)


def ask(gateway: LLM, model: str, case: dict, rep: int) -> str:
    """Trace a verdict separately from the attempts it took to get one."""
    system, question = prompt(case)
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


def run(models: list[str] | None, reps: int, workers: int) -> None:
    """Ask each selected judge independently, alternating kinds in case quota runs out."""
    gateway = LLM(cache_path=os.environ.get("DESK_CACHE", "runs/trial.jsonl.gz"), check_defaults=False)
    votes = {m: {} for m in models or (*SIGNERS, STRONG_MODEL)}
    errors = {}
    ready, stopped = [], set()
    for model in votes:
        try:
            if gateway.mode == "live" and gateway.fake is None:
                if _is_open(model):
                    gateway.open_client()
                else:
                    gateway.client()
            ready.append(model)
        except RuntimeError as exc:
            errors[model] = str(exc).split(" (or run with")[0]  # replay is no way to run a trial

    def one(job):
        model, case, rep = job
        if model in stopped:
            return None
        try:
            return ask(gateway, model, case, rep)
        except RefusedError as exc:
            stopped.add(model)
            reason = tracing._clean(" ".join(str(exc).split()))  # the reply may quote the key
            errors[model] = f"stopped: {reason[:200]}"
            return None
        except Exception as exc:
            errors.setdefault(model, type(exc).__name__)
            return None

    # The file has six blocks of 15. Take one case from each block in turn.
    ordered = [case for offset in range(15) for case in CASES[offset::15]]
    jobs = [(m, c, rep) for rep in range(reps) for c in ordered for m in ready]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (model, case, rep), lean in zip(jobs, pool.map(one, jobs), strict=True):
            if lean is not None:
                votes[model][case["id"], rep] = lean
    sentry_sdk.flush(15)
    report(votes, dict.fromkeys(votes, reps), errors=errors)
    if not ready:
        print("\nThe saved verdicts need no key: python -m desk trial --recorded")


def record(path: Path) -> None:
    """Keep just the verdicts, crediting the model that answered. Undated logs use the snapshot date."""
    snapshot = date.fromtimestamp(path.stat().st_mtime).isoformat()
    rows = []
    with path.open(encoding="utf-8") as source:
        for line in source:
            r = json.loads(line)
            rows.append(
                {
                    "case": r["case"],
                    "model": r.get("served") or r["model"],
                    "rep": r["rep"],
                    "lean": r["out"]["lean"],
                    "strength": r["out"]["strength"],
                    "date": r.get("date") or snapshot,
                }
            )
    rows.sort(key=lambda r: (r["model"], r["rep"], r["case"]))
    RECORDED.write_text("[\n  " + ",\n  ".join(map(json.dumps, rows)) + "\n]\n", encoding="utf-8")
    print(f"Saved {len(rows)} verdicts in {RECORDED.name}")


def recorded() -> None:
    """Score the saved answers without starting Sentry or an API client."""
    votes, reps = {}, {}
    for r in json.loads(RECORDED.read_text(encoding="utf-8")):
        model = r["model"]
        votes.setdefault(model, {})[r["case"], r["rep"]] = r["lean"]
        reps[model] = max(reps.get(model, 0), r["rep"] + 1)
    report(votes, reps)


def report(votes: dict, reps: dict, *, errors: dict | None = None) -> None:
    """Show correct directions per repetition and list wrong verdicts separately from missing answers."""
    width = max(len(m) for m in ("Model", *votes))
    print(f"{'Model':<{width}}  Empty files left alone  Evidence found  Stood against the crowd  No answer")
    wrong = []
    for model, answers in votes.items():
        scores = []
        for rep in range(reps[model]):
            right = Counter()
            for case in CASES:
                lean = answers.get((case["id"], rep))
                if lean == case["expected"]:
                    right[case["kind"].split("_")[0]] += 1
                elif lean is not None:
                    wrong.append(f"{model} #{rep + 1} {case['id']} expected {case['expected']}, given {lean}")
            scores.append(right)
        empty, found, stood = (", ".join(f"{s[k]}/30" for s in scores) for k in ("loud", "gun", "against"))
        total = len(CASES) * reps[model]
        missing = total - len(answers)
        status = f"  incomplete ({len(answers)}/{total} answered)" if missing else ""
        if errors and model in errors:
            status += f"  {errors[model]}"
        print(f"{model:<{width}}  {empty:<22}  {found:<14}  {stood:<23}  {missing}{status}")
    if wrong:
        print("\nWrong verdicts")
        print("\n".join(wrong))
