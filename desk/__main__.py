"""Command line for research, the web app, Market Shock drills, judge trials, countersigning and data snapshots."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from pathlib import Path

from . import tracing
from .data import load
from .llm import LLM
from .pipeline import Desk


def main() -> None:
    """Parse the command line and run one desk command."""
    ap = argparse.ArgumentParser(prog="desk")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "serve", "shocks"):
        p = sub.add_parser(name)
        p.add_argument("--data", default="data")
        p.add_argument("--rounds", type=int, default=2, help="debate rounds (2 = views + challenges)")
        p.add_argument("--workers", type=int, default=4)
        p.add_argument("--companies", nargs="*")
    sub.choices["run"].add_argument("--out", default="outputs")
    sub.choices["shocks"].add_argument("--out", default="outputs")
    sub.choices["serve"].add_argument("--port", type=int)
    pt = sub.add_parser("trial", help="test judges on 90 invented cases with known answers")
    source = pt.add_mutually_exclusive_group()
    source.add_argument("--recorded", action="store_true", help="score the saved verdicts offline")
    source.add_argument("--record", type=Path, metavar="FILE.jsonl", help="save rows with case, model, rep and out")
    source.add_argument("--model", nargs="+", action="extend", metavar="NAME", help="default: both signers and judge")
    pt.add_argument("--marks", choices=("ready", "none", "agent"), default="ready", help="who marks the claims")
    pt.add_argument("--reps", type=int, default=1)
    pt.add_argument("--workers", type=int, default=3)
    pc = sub.add_parser("countersign", help="ask the judge about verdicts in Sentry that a stand-in signed")
    pc.add_argument("--environment", required=True, help="the Sentry environment of the run")
    pc.add_argument("--start", help="UTC, such as 2026-12-17T09:00:00 (default: the last 30 days)")
    pc.add_argument("--end", help="UTC, needed with --start")
    pc.add_argument("--own", action="store_true", help="then ask again about the verdicts the judge signed itself")
    pc.add_argument("--list", action="store_true", help="only show who signed; no model call")
    pf = sub.add_parser("fetch", help="pull the live sources into a snapshot folder")
    pf.add_argument("--out", default="data")
    pf.add_argument("--only", nargs="*", help="universe prices nse rbi news (default: all)")
    pf.add_argument("--period", default="5y", help="price history to pull")
    pf.add_argument("--days", type=int, default=400, help="how far back to pull filings and news")
    a = ap.parse_args()
    if a.cmd == "trial":
        from . import trial

        if a.reps < 1 or a.workers < 1:
            pt.error("--reps and --workers must be positive")
        if a.record:
            trial.record(a.record, a.marks)
        elif a.recorded:
            trial.recorded()
        else:
            tracing.init(environment="trial" if a.marks == "ready" else f"trial-{a.marks}")
            trial.run(a.model, a.reps, a.workers, a.marks)
        return
    if a.cmd == "countersign":
        from .countersign import run

        if bool(a.start) != bool(a.end):
            pc.error("--start and --end belong together")
        missing = [n for n in ("SENTRY_ORG", "SENTRY_PROJECT", "SENTRY_AUTH_TOKEN") if not os.environ.get(n)]
        if missing:
            pc.error(f"set {', '.join(missing)} first; the README says how")
        tracing.init(environment="countersign")
        period = {"start": a.start, "end": a.end} if a.start else {}
        done = run(a.environment, own=a.own, only_list=a.list, **period)
        raise SystemExit(0 if done or a.list else 1)
    tracing.init()

    if a.cmd == "fetch":
        from .fetch import fetch

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        fetch(a.out, a.only, a.period, a.days)
        return

    def make_desk() -> Desk:
        """Build and report the desk from the configured data."""
        desk = Desk(load(a.data), LLM(), rounds=a.rounds, workers=a.workers)
        print(f"as of {desk.as_of.date()}: {len(desk.companies)} companies; calibration k={desk.calibration['k']}")
        return desk

    if a.cmd == "serve":
        from .app import serve

        def initialize() -> Desk:
            """Build the desk and enable live checks unless offline mode is set."""
            desk = make_desk()
            if not os.environ.get("DESK_OFFLINE"):
                from .fetch import live_check

                desk.live_check = live_check
            return desk

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        saved = Path("outputs") if Path(a.data).resolve() == Path("data").resolve() else None
        serve(initialize, port=a.port, saved=saved, companies=a.companies)
        return

    t0 = time.time()
    desk = make_desk()
    if a.cmd == "run":
        desk.run_all(a.companies)
        desk.write_outputs(a.out)
        with tracing.span("cost meter", "desk.meter", run_id=tracing.RUN_ID, **desk.llm.usage):
            pass  # the desk's own totals, to compare with the tokens Sentry saw
        print(
            json.dumps(
                {
                    "seconds": round(time.time() - t0, 1),
                    "usage": desk.llm.usage,
                    "portfolio_checks": desk.portfolio["checks"],
                },
                indent=1,
            )
        )
    elif a.cmd == "shocks":
        from .drills import run_drills
        from .fetch import live_check

        desk.run_all(a.companies, emit=lambda m: None)
        if not os.environ.get("DESK_OFFLINE"):
            desk.live_check = live_check
        res = run_drills(desk)
        Path(a.out).mkdir(parents=True, exist_ok=True)
        (Path(a.out) / "shocks.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
        print(
            json.dumps(
                {
                    k: {
                        "status": v["status"],
                        "re_analysed": len(v["re_analysed"]),
                        "largest_probability_change": v["largest_probability_change"],
                    }
                    for k, v in res.items()
                },
                indent=1,
            )
        )


if __name__ == "__main__":
    main()
