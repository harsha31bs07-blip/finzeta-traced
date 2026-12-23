"""Runs the desk end to end, and re-runs it when a new item arrives in the feed."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import os
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

import pandas as pd
import sentry_sdk
from pydantic import model_serializer

from . import agents, guard, portfolio, quant, skeptic, tracing
from .data import Market
from .live import (
    _VALUE,
    fetch_official,
    is_rate_hike,
    is_rate_item,
    live_deadline,
    official_docs,
    rate_directions,
    rate_setter_is_rbi,
    spell_points,
    verify_official,
)
from .llm import FAST_MODEL, LLM, STRONG_MODEL, ReplayMissError, is_stand_in
from .schemas import Claim, DocStatus, Document, Forecast, Kind, Passage
from .sources import HIKES_2022_23
from .sources.rbi import repo_decision
from .store import Store
from .verify import check_claim, faithfulness

HORIZON = 20
TARGET = "beats the NIFTY 50 index over the next 20 trading days (about 4 weeks)"
LIVE_FULL = 6  # companies re-analysed in full during a live re-run; the rest refresh in the background
EVEN_ODDS = 0.5  # at or above this probability the call is "outperform"
SCENARIO_PRIOR_EVENTS = 3  # rate scenarios: shrink by n / (n + 3) past decisions, so one event counts a quarter
SCENARIO_CAP = 0.10  # rate scenarios: at most 10 probability points per company
log = logging.getLogger(__name__)


def _rate_move(doc: Document) -> tuple[str, float | None] | None:
    """Identify an unambiguous hike or cut using the verification grammar, also allowing shorthand."""
    text = spell_points(guard.normalize(doc.title + " " + doc.text))
    directions = rate_directions(text)
    if len(directions) != 1 or "hold" in directions or not rate_setter_is_rbi(text):
        return None
    sizes = {abs(float(m["value"].replace("−", "-"))) for m in _VALUE.finditer(text) if m["bps"]}
    bp = sizes.pop() if len(sizes) == 1 else None
    return directions.pop(), bp if bp is not None and math.isfinite(bp) else None


def _failure_reason(e: Exception) -> str:
    """A short, user-safe reason for a failed analysis (never the raw exception text)."""
    if isinstance(e, ReplayMissError):
        return "Replay answer missing"
    if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
        return "Model quota exhausted"
    if "GEMINI_API_KEY is not set" in str(e):
        return "No model key configured"
    return type(e).__name__


SIGNATURE_FIELDS = set(agents.Signatures.model_fields)


class DeskForecast(Forecast, agents.Signatures):
    """A forecast plus the cap on the agents' adjustment and the reason for it."""

    adjustment_cap: float = 0.0
    adjustment_reason: str = "No judge decision available"
    judge_model: str = ""  # the model that wrote the verdict; empty without one, and in runs before Dec 22 2026
    judge_stand_in: bool = False  # it was not the judge's own model
    trace_id: str = ""
    judge_span_id: str = ""

    @model_serializer(mode="wrap")
    def _serialize(self, handler) -> dict:
        """Keep the original output shape when the desk used one judge."""
        data = handler(self)
        if not self.verdict:
            for name in SIGNATURE_FIELDS:
                data.pop(name, None)
        return data


def _warm(fn: Callable, *args):
    """Reuse a start-up result computed at image build time for identical inputs (`DESK_WARM_CACHE`, a folder)."""
    root = os.environ.get("DESK_WARM_CACHE")
    if not root:
        return fn(*args)
    from joblib import Memory

    return Memory(root, verbose=0).cache(fn)(*args)


@dataclass
class CompanyResult:
    """Everything the desk produced for one company, keyed by the evidence it used."""

    company: str
    evidence_key: str
    claims: list[Claim]
    forecast: Forecast
    explanation: dict = field(default_factory=dict)
    dropped_text: list[str] = field(default_factory=list)
    error: str = ""
    explanation_inputs: tuple[float, str] | None = None
    explanation_drops: int = 0
    revision: int = 0
    attempt: int = 0


@dataclass
class _Admission:
    """What `Desk.add_item` learned while storing an item: the stored item and the state before it."""

    doc: Document
    fresh: list[Document]
    before_p: dict[str, float]
    before_w: pd.Series
    rate_records: list[Document]
    retry: list[str]
    old: dict[str, DocStatus]
    screening: dict
    affected: list[str]


class FeedBusyError(Exception):
    """All live-feed job slots are in use."""


class Desk:
    """Runs the research pipeline for every company and re-runs it when a feed item arrives."""

    def __init__(
        self,
        market: Market,
        llm: LLM,
        horizon: int = HORIZON,
        rounds: int = 2,
        workers: int = 4,
        investigate: bool | None = None,
    ):
        """Initialize market state, document screening, and forecast bookkeeping."""
        self.investigate = os.environ.get("DESK_INVESTIGATE") == "1" if investigate is None else investigate
        self.m, self.llm, self.h, self.rounds, self.workers = market, llm, horizon, rounds, workers
        self.store = Store(market.docs)
        self.screening = _warm(guard.screen, market.docs)
        for d in market.docs:
            guard.categories(d.title + "\n" + d.text)
        self.lock = threading.RLock()
        self.results: dict[str, CompanyResult] = {}
        self._revisions: dict[str, int] = {}
        self._attempt = 0
        self.pending_refreshes = 0
        self._refreshing: set[str] = set()  # companies a background refresh is still working on
        self.weights = pd.Series(dtype=float)
        self._explanation_weights = pd.Series(dtype=float)
        self.portfolio: dict = {}
        self.feed_log: list[dict] = []
        self.jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()
        self._live_slots = threading.BoundedSemaphore(4)
        self.live_check = (
            None  # company | None -> fresh official documents (NSE filings / RBI releases), set by serve()
        )
        self._quant()

    # ---------- numbers ----------
    def _quant(self) -> None:
        """Build quant features, labels, forecasts, and calibration from market data."""
        prices = self.m.prices if "volume" in self.m.prices else self.m.prices.assign(volume=0.0)
        close, vol = quant.wide(prices, "close"), quant.wide(prices, "volume")
        self.close = close
        self.idx = quant.index_series(close, self.m.index)
        self.panel = quant.feature_panel(close, vol, self.idx)
        self.labels = quant.labels(close, self.idx, self.h)
        self.oos = _warm(quant.walk_forward, self.panel, self.labels, self.h)
        self.calibration = quant.fit_shrink(self.oos)
        self.base = quant.base_forecasts(self.panel, self.labels, self.h, self.calibration["k"])
        self.as_of = self.base.attrs["as_of"]
        self.metrics = {c: quant.metrics_for(c, self.base.loc[c], close, self.as_of) for c in self.base.index}
        hikes = sorted(
            {
                d.date
                for d in self.m.docs
                if d.kind == Kind.MACRO and (d.meta["repo_bps"] > 0 if "repo_bps" in d.meta else is_rate_hike(d))
            }
            | {dt.date.fromisoformat(x) for x in HIKES_2022_23}
        )
        self.rate_sens, self.rate_hike_events = portfolio.rate_sensitivity(close, self.m.sector, self.idx, hikes)
        self.backtest = portfolio.backtest(
            close,
            self.oos,
            self.panel,
            self.m.sector,
            self.idx,
            self.calibration["k"],
            holdout_start=self.calibration.get("holdout_start"),
        )

    @property
    def companies(self) -> list[str]:
        """Company codes in the market, in model order."""
        return list(self.base.index)

    def _evidence(self, company: str) -> tuple[list[tuple[Document, Passage]], str]:
        """Return current company evidence and its revision key."""
        with self.lock:
            ev = self.store.evidence(company, self.screening, as_of=self.as_of.date())
        key = hashlib.sha256(json.dumps([p.passage_id for _, p in ev] + [self.rounds]).encode()).hexdigest()[:16]
        return ev, key

    # ---------- one company ----------
    def analyse(self, company: str, emit: Callable[[str], None] = lambda msg: None) -> CompanyResult | None:
        """Research, debate and judge one company in its own trace."""
        with tracing.company_run("analyse", company):
            return self._analyse(company, emit)

    def _analyse(self, company: str, emit: Callable[[str], None]) -> CompanyResult | None:
        """Research, debate and judge one company; reuse the last result when its evidence is unchanged."""
        with self.lock:
            ev, key = self._evidence(company)
            revision = self._revisions.get(company, 0)
            screening = self.screening
            prev = self.results.get(company)
            if prev and prev.revision == revision and prev.evidence_key == key and not prev.error:
                return prev
            self._attempt += 1
            attempt = self._attempt
        row, mets = self.base.loc[company], self.metrics[company]
        metric_map = {m.metric_id: m for m in mets}
        sector = str(self.m.sector.get(company, "Unknown"))
        fc = DeskForecast(
            company=company,
            sector=sector,
            horizon_days=self.h,
            target=TARGET,
            p_base=round(float(row.p_base), 4),
            p_final=round(float(row.p_base), 4),
            direction="outperform" if row.p_base >= EVEN_ODDS else "underperform",
        )
        claims: list[Claim] = []
        try:
            emit(f"{company}: research agent reads {len(ev)} accepted passages")
            drafts = agents.research(self.llm, company, sector, ev, mets)
            with tracing.span("check citations", "desk.verify"):
                claims = [check_claim(c, self.store, screening, metric_map) for c in drafts]
                report = faithfulness(claims)
                tracing.note(**{k: report[k] for k in ("claims", "verified", "dropped", "drop_reasons")})
            verified = [c for c in claims if c.verified]
            emit(f"{company}: {len(verified)}/{len(claims)} claims passed citation checks")
            if self.investigate:
                claims += self._investigate(company, verified, ev, screening, metric_map, emit)
                verified = [c for c in claims if c.verified]
            views = agents.debate(self.llm, company, verified, mets, self.rounds)
            emit(f"{company}: debate - " + ", ".join(f"{v.agent.split()[0]} {v.stance}" for v in views))
            tier_of = {
                c.claim_id: min((self.store.docs[x.doc_id].tier for x in c.citations), default=1) for c in verified
            }
            with tracing.judge_ids() as ids:
                j, prompt_adj, author = agents.judge(
                    self.llm, company, float(row.p_base), float(row.base_rate), verified, mets, views, tier_of
                )
            judge_model = author if isinstance(author, str) else ""
            votes = author if isinstance(author, agents.Signatures) else None
            computed = votes is not None and votes.computed_thesis
            explanation_inputs = (
                round(agents.adjust(float(row.p_base), prompt_adj), 4),
                j.thesis if computed else agents.prompt_thesis(j.thesis, verified, mets),
            )
            adj, cap, reason, decisive = agents.adjustment_gate(j, verified, self.store.docs, screening)
            if votes and votes.why_unmoved:
                reason = votes.why_unmoved
            p_final = agents.adjust(float(row.p_base), adj)
            dropped: list[str] = []

            def display(text: str) -> str:
                """Keep faithful explanation text and record removed content."""
                clean, removed = agents.faithful_text(text, verified, mets)
                dropped.extend(removed)
                return clean

            fc = fc.model_copy(
                update={
                    "p_final": round(p_final, 4),
                    "adjustment": adj,
                    "adjustment_cap": cap,
                    "adjustment_reason": reason,
                    "judge_model": judge_model,
                    "judge_stand_in": is_stand_in(judge_model),
                    **ids,
                    **(votes.model_dump() if votes else {}),
                    "direction": "outperform" if p_final >= EVEN_ODDS else "underperform",
                    "thesis": j.thesis if computed else display(j.thesis),
                    "decisive_claim_ids": decisive,
                    "strongest_objection": display(j.strongest_objection),
                    "what_would_change": display(j.what_would_change),
                    "views": [
                        v.model_copy(update={"argument": display(v.argument), "challenge": display(v.challenge)})
                        for v in views
                    ],
                }
            )
            tracing.note(p_base=round(float(row.p_base), 4), p_final=round(p_final, 4), adjustment=adj, lean=j.lean)
            by = f"stand-in judge {judge_model}" if is_stand_in(judge_model) else "judge"
            emit(f"{company}: {by} {j.lean} ({adj:+.2f} logit) -> {p_final:.0%}")
            res = CompanyResult(company, key, claims, fc, dropped_text=dropped, explanation_inputs=explanation_inputs)
        except Exception as e:
            sentry_sdk.capture_exception(e)
            tracing.failed(e)
            error = f"{_failure_reason(e)} at {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}"
            res = CompanyResult(company, key, claims, fc, error=error)
        return self._store_result(company, res, revision, attempt, emit)

    def _investigate(
        self,
        company: str,
        verified: list[Claim],
        evidence: list[tuple[Document, Passage]],
        screening: dict,
        metrics: dict,
        emit: Callable[[str], None],
    ) -> list[Claim]:
        """Run the skeptic's tool search; the desk carries on without it when it fails."""
        read = {p.passage_id for _, p in evidence}
        tools = skeptic.Toolbox(company, self.store, screening, metrics, read)
        try:
            found = skeptic.investigate(self.llm, company, verified, tools)
        except Exception as e:
            sentry_sdk.capture_exception(e)
            emit(f"{company}: skeptic's search failed ({_failure_reason(e)}); continuing without it")
            return []
        ok = sum(c.verified for c in found)
        emit(f"{company}: skeptic used {len(tools.log)} tool calls, {ok}/{len(found)} findings passed citation checks")
        return found

    def _store_result(
        self, company: str, res: CompanyResult, revision: int, attempt: int, emit: Callable[[str], None]
    ) -> CompanyResult | None:
        """Keep an analysis unless newer evidence or attempt overtook it; a failure keeps the old forecast."""
        with self.lock:
            prev = self.results.get(company)
            latest = self._revisions.get(company, 0)
            if revision != latest or (prev and prev.attempt > attempt):
                msg = f"{company}: discarded stale analysis (evidence revision {revision}, latest {latest})"
                log.info(msg)
                emit(msg)
                return None
            if res.error:
                emit(f"{company}: analysis failed ({res.error})" + ("; keeping the previous forecast" if prev else ""))
                if prev is not None:
                    res = replace(prev, error=res.error)
            res.revision = revision
            res.attempt = attempt
            self.results[company] = res
        return res

    def explain(self, company: str, result: CompanyResult | None = None) -> None:
        """Write the plain-language explanation of one company's forecast in its own trace."""
        with tracing.company_run("explain", company):
            self._explain(company, result)

    def _explain(self, company: str, result: CompanyResult | None) -> None:
        """Write the plain-language explanation of one company's forecast."""
        with self.lock:
            r = self.results.get(company)
            if r is None or r.error or (result is not None and r is not result) or not self._current(r):
                return
            w = float(self._explanation_weights.get(company, 0.0))
        verified = [c for c in r.claims if c.verified]
        p, thesis = r.explanation_inputs or (r.forecast.p_final, r.forecast.thesis)
        removed = []
        try:
            ex = agents.explain(self.llm, company, p, thesis, verified, w)
            mets = self.metrics[company]
            plain, dropped = agents.faithful_text(ex.plain, verified, mets)
            head, dropped_head = agents.faithful_text(ex.headline, verified, mets)
            risk, dropped_risk = agents.faithful_text(ex.risk_note, verified, mets)
            explanation = {
                "headline": head or f"{r.forecast.p_final:.0%} chance to beat the index",
                "plain": plain,
                "risk_note": risk or agents.GUARDRAIL,
            }
            removed = dropped + dropped_head + dropped_risk
        except Exception as e:  # explanation is optional: fall back to the guardrail text
            tracing.failed(e)
            explanation = {
                "headline": f"{r.forecast.p_final:.0%} chance to beat the index",
                "plain": "",
                "risk_note": agents.GUARDRAIL,
                "error": str(e)[:200],
            }
        with self.lock:
            if not self._current(r):
                return
            if r.explanation_drops:
                del r.dropped_text[-r.explanation_drops :]
            r.explanation = explanation
            r.dropped_text.extend(removed)
            r.explanation_drops = len(removed)

    def _current(self, r: CompanyResult) -> bool:
        """Check that a result is still the current company revision."""
        return r is self.results.get(r.company) and r.revision == self._revisions.get(r.company, 0)

    def _finish_analyses(self, results: list[CompanyResult | None]) -> list[CompanyResult]:
        """Keep current results and rebuild the portfolio when needed."""
        with self.lock:
            current = []
            for r in results:
                if r is not None:
                    if self._current(r):
                        current.append(r)
                    else:
                        log.info("%s: discarded stale portfolio update (evidence revision %s)", r.company, r.revision)
            if any(not r.error for r in current) or (current and not self.portfolio):
                self.build_portfolio()
            return current

    # ---------- whole desk ----------
    def run_all(self, companies: list[str] | None = None, emit: Callable[[str], None] = print) -> None:
        """Analyse the companies in parallel, build the paper portfolio, then explain each forecast."""
        names = companies or self.companies
        with ThreadPoolExecutor(self.workers) as ex:
            results = list(ex.map(lambda c: self.analyse(c, emit), names))
        current = self._finish_analyses(results)
        with ThreadPoolExecutor(self.workers) as ex:
            list(ex.map(lambda r: self.explain(r.company, r), current))

    def build_portfolio(self) -> None:
        """Build the paper portfolio from the current forecasts within the risk limits."""
        p = pd.Series({c: r.forecast.p_final for c, r in self.results.items()})
        vol = self.base["vol_20d"].reindex(p.index).fillna(0.3)
        beta = self.base["beta_60d"].reindex(p.index).fillna(1.0)
        # The explainer cache key includes the original unbraked book's weight and probability.
        explanation_p = pd.Series(
            {c: r.explanation_inputs[0] if r.explanation_inputs else p[c] for c, r in self.results.items()}
        )
        self._explanation_weights = portfolio.build(explanation_p, vol, self.m.sector)
        brake = self.backtest.get("brake", {"drawdown": 0.0, "exposure_scale": 1.0})
        w = portfolio.build(p, vol, self.m.sector) * brake["exposure_scale"]
        self.weights = w
        self.portfolio = {
            "as_of": str(pd.Timestamp(self.as_of).date()),
            "positions": [
                {
                    "company": c,
                    "sector": str(self.m.sector.get(c, "Unknown")),
                    "weight": round(float(v), 4),
                    "p_final": round(float(p[c]), 4),
                    "vol_20d": round(float(vol[c]), 4),
                }
                for c, v in w.sort_values(ascending=False).items()
            ],
            "cash": round(float(1 - w.sum()), 4),
            "checks": portfolio.checks(w, self.m.sector),
            "stress": portfolio.stress(w, beta, self.m.sector, self.rate_sens),
            "limits": portfolio.LIMITS,
            "rate_sensitivity": self.rate_sens,
            "brake": brake,
            "backtest": self.backtest,
        }

    # ---------- live feed ----------
    def _rate_reactions(self, records: list[Document], direction: str) -> tuple[dict[str, float], int]:
        """Estimate company reactions for matching rate decisions."""
        dates = {dt.date.fromisoformat(d) for d in HIKES_2022_23} if direction == "hike" else set()
        for record in records:
            bps = record.meta.get("repo_bps")
            if bps is not None:
                recorded = "hike" if bps > 0 else "cut" if bps < 0 else "hold"
            elif decision := repo_decision(record):
                recorded = decision.direction
            else:
                move = _rate_move(record)
                recorded = move[0] if move else None
            if recorded == direction:
                dates.add(record.date)
        return portfolio.rate_sensitivity(self.close, self.m.sector, self.idx, sorted(dates))

    def _reflection(self, doc_id: str) -> dict | None:
        """Where a stored RBI decision already sits in the book: read-only, no analysis and no model call."""
        record = self.store.docs.get(doc_id)
        decision = repo_decision(record) if record else None
        if decision is None:
            return None
        sector = self.m.sector
        with self.lock:
            cites = []
            for company, r in self.results.items():
                claims = [x for x in r.claims if x.verified and any(c.doc_id == doc_id for c in x.citations)]
                if not claims:
                    continue
                f = r.forecast
                decisive_ids = set(f.decisive_claim_ids)
                claim = next((x for x in claims if x.claim_id in decisive_ids), claims[0])
                decisive = claim.claim_id in decisive_ids
                company_sector = str(sector.get(company, ""))
                cites.append(
                    {
                        "company": company,
                        "sector": company_sector,
                        "sector_reaction": self.rate_sens.get(company_sector),
                        "p_base": f.p_base,
                        "p_final": f.p_final,
                        "probability_move": round(f.p_final - f.p_base, 4),
                        "weight": float(self.weights.get(company, 0.0)),
                        "claim_id": claim.claim_id,
                        "claim": claim.text,
                        "decisive": decisive,
                        "other_decisive": len(decisive_ids - {claim.claim_id}),
                    }
                )
            top = sorted(
                cites,
                key=lambda row: (
                    not row["decisive"],
                    not row["probability_move"],
                    bool(row["other_decisive"]),
                    -abs(row["probability_move"]),
                    row["company"],
                ),
            )[:5]
            stress = next(
                (s for s in self.portfolio.get("stress", []) if s["scenario"] == f"RBI rate {decision.direction}"), None
            )
            return {
                "doc_id": doc_id,
                "date": decision.date.isoformat(),
                "direction": decision.direction,
                "bps": decision.bps,
                "rate": decision.rate,
                "cited_by_count": len(cites),
                "decisive_count": sum(row["decisive"] for row in cites),
                "moved_count": sum(row["decisive"] and row["probability_move"] != 0 for row in cites),
                "companies": len(self.results),
                "top": top,
                "stress": stress,
            }

    def _rate_scenario(
        self,
        direction: str,
        bp: float | None,
        events: int,
        reaction: dict[str, float],
        before: dict[str, float],
        weights: pd.Series,
    ) -> dict:
        """Build forecast changes for a rate scenario."""
        p = pd.Series(before, dtype=float)
        sector = self.m.sector
        vol = self.base["vol_20d"].reindex(p.index).fillna(0.3)
        beta = self.base["beta_60d"].reindex(p.index).fillna(1.0)
        scale = self.backtest.get("brake", {}).get("exposure_scale", 1.0)
        labels = self.labels if self.h == HORIZON else quant.labels(self.close, self.idx, HORIZON)
        shrink = events / (events + SCENARIO_PRIOR_EVENTS)
        after, scenario_weights = portfolio.rate_scenario(
            p, labels["excess"], vol, sector, reaction, scale, shrink=shrink, cap=SCENARIO_CAP
        )
        movers = []
        for company in p.index:
            w0, w1 = float(weights.get(company, 0.0)), float(scenario_weights.get(company, 0.0))
            if after[company] != p[company] or w0 != w1:
                name = str(sector.get(company, ""))
                movers.append(
                    {
                        "company": company,
                        "sector": name,
                        "sector_reaction": reaction.get(name),
                        "before": float(p[company]),
                        "after": float(after[company]),
                        "weight_before": w0,
                        "weight_after": w1,
                    }
                )
        movers.sort(
            key=lambda c: (-abs(c["after"] - c["before"]), -abs(c["weight_after"] - c["weight_before"]), c["company"])
        )
        return {
            "direction": direction,
            "bp": bp,
            "events": events,
            "shrink": round(shrink, 3),
            "assumption": (
                "the initial sector move persists through the 4-week horizon; because few past decisions exist, "
                f"each change is shrunk toward no change by {events}/({events}+{SCENARIO_PRIOR_EVENTS}) "
                f"and capped at {SCENARIO_CAP * 100:.0f} points"
            ),
            "companies": movers[:8],
            "stress_before": portfolio.stress(weights, beta, sector, reaction, rate_direction=direction),
            "stress_after": portfolio.stress(scenario_weights, beta, sector, reaction, rate_direction=direction),
        }

    def start_item(self, doc: Document) -> str:
        """Process a feed item in a background thread; return the job id to poll."""
        with self._jobs_lock:
            if sum(not record["done"] for record in self.jobs.values()) >= 4:
                raise FeedBusyError("The desk is busy with other re-runs. Try again in a minute.")
            job = uuid.uuid4().hex[:10]
            while job in self.jobs:
                job = uuid.uuid4().hex[:10]
            self.jobs[job] = {"events": [], "done": False, "result": None}
            try:
                threading.Thread(target=self._run_item, args=(job, doc), daemon=True).start()
            except Exception:
                del self.jobs[job]
                raise
            if len(self.jobs) > 200:
                oldest_finished = next(key for key, record in self.jobs.items() if record["done"])
                del self.jobs[oldest_finished]
        return job

    def _run_item(self, job: str, doc: Document) -> None:
        """Run a live item job and store its result or error."""

        def emit(message: str) -> None:
            """Append a progress message to the live job events."""
            with self._jobs_lock:
                self.jobs[job]["events"].append(message)

        try:
            result = self.add_item(doc, emit)
        except Exception:  # a failed job must still finish; the details stay in the server log
            log.exception("feed item %s failed", doc.doc_id)
            emit("error: the desk could not finish this item")
            result = {
                "error": "The desk could not finish this item. Nothing was measured; the server log has the details."
            }
        with self._jobs_lock:
            self.jobs[job].update(result=result, done=True)

    def job_status(self, job: str) -> dict | None:
        """Read a consistent snapshot of a job's progress and result."""
        with self._jobs_lock:
            record = self.jobs.get(job)
            if record is None:
                return None
            return {**record, "events": record["events"].copy()}

    def _official(self, doc: Document) -> list[Document]:
        """Return accepted official documents matching the item."""
        return [
            d
            for d in official_docs(doc, list(self.store.docs.values()))
            if self.screening[d.doc_id].status == DocStatus.ACCEPTED
        ]

    def _fetch_item(self, doc: Document, emit: Callable[[str], None]) -> tuple[list[Document], dict | None]:
        """Check official records first, then fetch live evidence if needed."""
        deadline = live_deadline()
        with self.lock:
            official = self._official(doc)
        match = verify_official(doc, official, self.as_of.date())
        fetch = self.live_check
        rate_item = is_rate_item(doc)
        if match is not None or fetch is None:
            emit(
                f"verify-first: checking the {len(official)} official documents on file for "
                f"{'RBI' if rate_item else doc.company}"
            )
            return [], None
        what = "the RBI press-release feed" if rate_item else f"NSE announcements for {doc.company}"
        emit(f"verify-first: checking {what} live ...")
        try:
            fetched = fetch_official(fetch, None if rate_item else doc.company, deadline, self._live_slots)
        except Exception as e:
            if not doc.company:
                emit(f"live check unavailable ({type(e).__name__}); using the official documents on file")
            return [], {"source": what, "error": f"{type(e).__name__}: {e}"[:140]}
        return official_docs(doc, fetched), {"source": what}

    def _check_item(
        self, doc: Document, fetched: list[Document], info: dict, injections: dict[str, list[str]]
    ) -> tuple[Document, list[Document]]:
        """Verify against the current store and any new clean primary records before admission."""
        official = self._official(doc)
        info["stored_official_docs"] = len(official)
        match = verify_official(doc, official, self.as_of.date(), include_rate_date_miss=True)
        date_miss = None
        if match and match.date_mismatch:
            date_miss, match = match.doc, None
        fresh = []
        if info["live"] is not None and not info["live"].get("error"):
            new = {d.doc_id: d for d in fetched if d.doc_id not in self.store.docs}
            info["live"]["new_official_items"] = len(new)
            info["live"]["unread_attachments"] = sum("pdf_error" in d.meta for d in fetched)
            for d in new.values():
                injections[d.doc_id] = guard.injection_reasons(d.title + "\n" + d.text)
            fresh = [d for d in new.values() if not injections[d.doc_id]]
            if match is None and fresh:
                match = verify_official(doc, official + fresh, self.as_of.date())
        if match is not None:
            record = match.doc
            info.update(quote=match.quote, official_url=record.meta.get("url"))
            if match.unchecked:
                info["unchecked"] = list(match.unchecked)
            if match.historical:
                info["historical_doc"] = record.doc_id
                return doc, []
            doc = doc.model_copy(update={"meta": {**doc.meta, "verified_by": record.doc_id}})
            info["verified_by"] = record.doc_id
            info["already_reflected"] = record.doc_id in self.store.docs
            if info["already_reflected"]:
                return doc, []
            info.update(official_date=record.date.isoformat(), official_title=record.title)
            record = record.model_copy(update={"meta": {**record.meta, "live_quote": match.quote}})
            return doc, [record]
        if date_miss and (decision := repo_decision(date_miss)):
            info["rate_date_miss"] = {
                "doc_id": date_miss.doc_id,
                "date": decision.date.isoformat(),
                "direction": decision.direction,
                "bps": decision.bps,
                "rate": decision.rate,
            }
        if not is_rate_item(doc):
            sev, mild = guard.categories(doc.title + " " + doc.text)
            # A relevant clarification can answer a claim without admitting the submission as evidence.
            return doc, [d for d in fresh if (sev or mild) and guard.official_event(doc, d, sev, mild)[0]]
        return doc, []

    def _duplicate(self, doc: Document) -> Document | None:
        """Find an existing document matching the live item's identity and text."""
        title, body = guard.normalize(doc.title), guard.normalize(doc.text)
        account = guard.normalize(doc.author or doc.source)
        return next(
            (
                d
                for d in self.store.docs.values()
                if d.kind == doc.kind
                and d.company == doc.company
                and d.date == doc.date
                and bool(d.meta.get("added_live")) == bool(doc.meta.get("added_live"))
                and (doc.kind != Kind.SOCIAL or guard.normalize(d.author or d.source) == account)
                and guard.normalize(d.title) == title
                and guard.normalize(d.text) == body
            ),
            None,
        )

    def _pending_record_analyses(self, doc_id: str, evidence_keys: dict[str, str]) -> list[str]:
        """Find forecasts still awaiting a successful analysis with this live record."""
        record = self.store.docs[doc_id]
        if "live_quote" not in record.meta:
            return []
        pending = []
        for company, key in evidence_keys.items():
            if record.company not in (None, company):
                continue
            result = self.results.get(company)
            if company in self._refreshing or (
                result and not result.error and result.evidence_key == key and self._current(result)
            ):
                continue  # up to date, or a background refresh is already analysing it
            if any(d.doc_id == doc_id for d, _ in self._evidence(company)[0]):
                pending.append(company)
        return pending

    def _duplicate_entry(self, doc: Document, dup: Document, emit: Callable[[str], None]) -> dict:
        """The feed entry to show for a resubmitted item: the earlier result when there is one."""
        emit(f"duplicate of {dup.doc_id}: nothing changes")
        if doc.kind != Kind.SOCIAL:
            earlier = next((entry for entry in reversed(self.feed_log) if entry["doc_id"] == dup.doc_id), None)
            if earlier is not None:
                return {**earlier, "duplicate_of": dup.doc_id, "changes": []}
        return {"doc_id": dup.doc_id, "duplicate": True, "changes": []}

    def _admit(
        self,
        doc: Document,
        blocked: list[str],
        eligible: bool,
        move: tuple[str, float | None] | None,
        fetched: list[Document],
        check: dict,
        emit: Callable[[str], None],
    ) -> _Admission:
        """Check the item against the official record and store it (the caller holds the lock)."""
        injections = {k: v.reasons if v.status == DocStatus.INJECTION else [] for k, v in self.screening.items()}
        injections[doc.doc_id] = blocked
        fresh: list[Document] = []
        if eligible:
            doc, fresh = self._check_item(doc, fetched, check, injections)
            live = check["live"]
            if live is not None:
                if not live.get("error"):
                    emit(f"checked {live['source']}: {live['new_official_items']} new official items")
                elif doc.company:
                    emit(
                        f"{live['source']} could not be reached live, so the desk checked the "
                        f"{check['stored_official_docs']} official documents on file."
                    )
        before_p = {c: r.forecast.p_final for c, r in self.results.items()}
        before_w = self.weights.copy()
        rate_records = self._official(doc) if move else []
        before_keys = {c: self._evidence(c)[1] for c in self.companies}
        retry: list[str] = []
        if check.get("already_reflected"):
            retry = self._pending_record_analyses(check["verified_by"], before_keys)
            check["already_reflected"] = not retry
        old = {k: v.status for k, v in self.screening.items()}
        for d in [doc, *fresh]:
            self.m.docs.append(d)
            self.store.add(d)
        screening = self.screening = guard.screen(self.m.docs, injections=injections)
        affected = [c for c in self.companies if self._evidence(c)[1] != before_keys[c]]
        for c in affected:
            self._revisions[c] = self._revisions.get(c, 0) + 1
        return _Admission(doc, fresh, before_p, before_w, rate_records, retry, old, screening, affected)

    @staticmethod
    def _verdict(doc: Document, s, check: dict, retry: list[str]) -> tuple[str, list[str]]:
        """The status word and reasons shown for an item once its verification is known."""
        if check.get("historical_doc"):
            return "historical", [f"historical filing {check['historical_doc']} predates this submission"]
        if check.get("already_reflected"):
            return "already reflected", [f"already reflected in {check['verified_by']}"]
        if retry:
            return s.status.value, [f"verified against official document {check['verified_by']}"]
        if check["verified_by"]:
            return s.status.value, [f"verified against new official document {check['verified_by']}"]
        if s.status == DocStatus.UNVERIFIED and check["live"] and check["live"].get("error"):
            return s.status.value, ["source unreachable", *s.reasons]
        if s.status == DocStatus.UNVERIFIED and check["live"] and check["live"].get("unread_attachments"):
            n = check["live"]["unread_attachments"]
            note = f"{n} filing attachment(s) could not be read, so the live check is incomplete"
            return s.status.value, [note, *s.reasons]
        if doc.kind == Kind.SOCIAL and s.status == DocStatus.ACCEPTED:
            return "noted", ["social posts are sentiment only and never enter the evidence"]
        return s.status.value, s.reasons

    def _emit_rate_context(self, rate_hike: bool, hike_claim: bool, verified_fresh: bool, emit) -> None:
        """Say how past hikes moved sectors: as evidence for a verified hike, as a what-if for a claimed one."""
        sens = ", ".join(f"{k} {v:+.1%}" for k, v in sorted(self.rate_sens.items(), key=lambda x: x[1]))
        if rate_hike and verified_fresh and self.rate_sens:
            emit(
                f"rate hike: past hikes ({self.rate_hike_events} completed RBI decisions) moved sectors "
                "(excess return vs NIFTY 50, "
                f"day -1 to day +4): {sens}"
            )
        if hike_claim and self.rate_sens:
            emit(
                f"what-if only (unverified, forecasts unchanged): if RBI hiked again, past hikes moved sectors: {sens}"
            )

    def _scenario_fields(
        self,
        move: tuple[str, float | None] | None,
        status: str,
        verified_fresh: bool,
        adm: _Admission,
        emit: Callable[[str], None],
    ) -> dict:
        """The deterministic rate scenario (or the reason there is none) for a hike or cut item."""
        fields: dict = {}
        if verified_fresh and move and (decision := repo_decision(adm.fresh[0])):
            move = decision.direction, abs(decision.bps) if decision.bps is not None else None
        if not move or not (status == "unverified" or (status == "accepted" and verified_fresh)):
            return fields
        direction, bp = move
        reaction, events = self._rate_reactions(adm.rate_records, direction)
        if events and adm.before_p:
            scenario = self._rate_scenario(direction, bp, events, reaction, adm.before_p, adm.before_w)
            fields["scenario"] = scenario
            label = "Scenario only" if status == "unverified" else "Deterministic impact estimate"
            sample = f"{events} past RBI {direction}{'s' if events != 1 else ''}"
            if scenario["companies"]:
                top = scenario["companies"][0]
                emit(f"{label} from {sample}: {top['company']} moves from {top['before']:.1%} to {top['after']:.1%}.")
            else:
                emit(f"{label} from {sample}: no company probability or weight moves.")
        else:
            reason = (
                f"No completed RBI {direction} event windows with usable price history."
                if not events
                else "No current official forecasts are available."
            )
            fields["scenario_reason"] = reason
            emit(f"No rate {direction} scenario: {reason}")
        return fields

    def _refresh_order(self, doc: Document, companies: list[str], rate_hike: bool) -> list[str]:
        """Order companies for re-analysis: the item's own company first, then the most exposed."""
        return sorted(
            dict.fromkeys(companies),
            key=lambda c: (
                c != doc.company,
                self.rate_sens.get(str(self.m.sector.get(c, "")), 0.0)
                if rate_hike
                else -abs(float(self.base.loc[c, "beta_60d"] or 1.0)),
            ),
        )

    def _feed_changes(
        self, current: list[CompanyResult], adm: _Admission, verified_refresh: bool
    ) -> tuple[list[CompanyResult], list[str], list[dict]]:
        """Completed re-analyses, the agent failures among them, and the before/after rows for the feed."""
        with self.lock:
            completed = [r for r in current if self._current(r)]
            failures = sorted({r.error.split(" at ", 1)[0] for r in completed if r.error}) if verified_refresh else []
            changes = [
                {
                    "company": r.company,
                    "before": adm.before_p.get(r.company),
                    "after": r.forecast.p_final,
                    "weight_before": round(float(adm.before_w.get(r.company, 0.0)), 4),
                    "weight_after": round(float(self.weights.get(r.company, 0.0)), 4),
                    "why": (r.forecast.thesis or "").strip() or "No thesis was produced for this forecast.",
                }
                for r in completed
                if not (verified_refresh and r.error)
            ]
        return completed, failures, changes

    def _start_refresh(self, later: list[str]) -> None:
        """Refresh the companies beyond LIVE_FULL in a background thread."""
        with self.lock:
            self.pending_refreshes += 1
            self._refreshing.update(later)
            try:
                threading.Thread(target=self._refresh, args=(later,), daemon=True).start()
            except Exception:
                self.pending_refreshes -= 1
                self._refreshing.difference_update(later)
                raise

    def add_item(self, doc: Document, emit: Callable[[str], None] = print) -> dict:
        """Screen a new document, add it to the store and re-run the companies it affects."""
        text = doc.title + "\n" + doc.text
        blocked = guard.injection_reasons(text)
        move = _rate_move(doc) if not blocked and is_rate_item(doc) and not guard.categories(text)[0] else None
        eligible = bool(
            doc.meta.get("added_live")
            and not blocked
            and doc.kind != Kind.SOCIAL
            and (doc.company or is_rate_item(doc))
        )
        check: dict = {"verified_by": None, "live": None}
        fetched: list[Document] = []
        if eligible:
            with self.lock:
                dup = self._duplicate(doc)
            if dup is None:
                fetched, check["live"] = self._fetch_item(doc, emit)
        with self.lock:
            dup = self._duplicate(doc)
            if dup is not None:
                return self._duplicate_entry(doc, dup, emit)
            adm = self._admit(doc, blocked, eligible, move, fetched, check, emit)
        doc, retry, screening = adm.doc, adm.retry, adm.screening
        s = screening[doc.doc_id]
        status, reasons = self._verdict(doc, s, check, retry)
        emit(f"screen: {status}" + (f" - {'; '.join(reasons)}" if reasons else ""))
        if check.get("unchecked"):
            emit(f"not checked against the record: {', '.join(check['unchecked'])} (the decision itself was)")
        flipped = [k for k, st in adm.old.items() if screening[k].status != st]
        for k in flipped:
            emit(f"re-screened {k}: {adm.old[k].value} -> {screening[k].status.value}")
        hike_item = (
            is_rate_item(doc) and is_rate_hike(doc) and rate_setter_is_rbi(guard.normalize(doc.title + " " + doc.text))
        )
        rate_hike = hike_item and s.status == DocStatus.ACCEPTED
        hike_claim = hike_item and s.status == DocStatus.UNVERIFIED
        verified_fresh = bool(check["verified_by"] and adm.fresh)
        self._emit_rate_context(rate_hike, hike_claim, verified_fresh, emit)
        scenario_fields = self._scenario_fields(move, status, verified_fresh, adm, emit)
        order = self._refresh_order(doc, [*adm.affected, *retry], rate_hike)
        now, later = order[:LIVE_FULL], order[LIVE_FULL:]
        if not order:
            emit("no accepted evidence changed: forecasts and portfolio stay exactly as they were")
        current = self._finish_analyses([self.analyse(c, emit) for c in now])
        for r in current:
            self.explain(r.company, r)
        verified_refresh = verified_fresh or bool(retry)
        completed, failures, changes = self._feed_changes(current, adm, verified_refresh)
        entry = {
            "doc_id": doc.doc_id,
            "kind": doc.kind.value,
            "company": doc.company,
            "status": status,
            "reasons": reasons,
            "re_screened": flipped,
            "re_analysed": [r.company for r in completed],
            "queued": later,
            "changes": changes,
            "verification": check,
            "fresh_official": [d.doc_id for d in adm.fresh],
            "what_if": {"sector_excess_return": self.rate_sens, "stress": self.portfolio.get("stress")}
            if hike_claim
            else None,
            **scenario_fields,
        }
        if check.get("already_reflected"):
            entry["reflected"] = self._reflection(check["verified_by"])
        if failures:
            entry["pending_note"] = (
                f"Verified. New forecast pending: the research agents could not run ({', '.join(failures)})."
            )
        self.feed_log.append(entry)
        if later:
            emit(f"{len(later)} more companies refresh in the background")
            self._start_refresh(later)
        emit("done")
        return entry

    def _refresh(self, names: list[str]) -> None:
        """Reanalyze companies, explain current results, and clear the refresh count."""
        try:
            current = self._finish_analyses([self.analyse(c) for c in names])
            for r in current:
                self.explain(r.company, r)
        finally:
            with self.lock:
                self.pending_refreshes -= 1
                self._refreshing.difference_update(names)

    # ---------- outputs ----------
    def write_outputs(self, out: str | Path) -> None:
        """Write forecasts, claims, portfolio and run details to an outputs folder."""
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        rows, full, all_claims = [], [], []
        for c in self.companies:
            r = self.results.get(c)
            if r is None:
                continue
            f = r.forecast
            rows.append(
                {
                    "company": c,
                    "sector": f.sector,
                    "target": f.target,
                    "horizon_days": f.horizon_days,
                    "probability": f.p_final,
                    "direction": f.direction,
                    "p_statistical": f.p_base,
                    "agent_adjustment_logit": f.adjustment,
                    "weight": round(float(self.weights.get(c, 0.0)), 4),
                    "decisive_claims": " ".join(f.decisive_claim_ids),
                    "judge_model": f.judge_model,
                    "judge_stand_in": f.judge_stand_in if f.judge_model else "",
                    **f.model_dump(include=SIGNATURE_FIELDS),
                    "thesis": f.thesis,
                }
            )
            full.append(
                {
                    "forecast": f.model_dump(),
                    "claims": [x.model_dump() for x in r.claims],
                    "explanation": r.explanation,
                    "dropped_text": r.dropped_text,
                    "error": r.error,
                }
            )
            all_claims += r.claims
        pd.DataFrame(rows).to_csv(out / "forecasts.csv", index=False)
        (out / "forecasts.json").write_text(json.dumps(full, indent=1, default=str), encoding="utf-8")
        pd.DataFrame(self.portfolio.get("positions", [])).to_csv(out / "portfolio.csv", index=False)
        (out / "portfolio.json").write_text(json.dumps(self.portfolio, indent=1, default=str), encoding="utf-8")
        log = [
            {
                "doc_id": k,
                **v.model_dump(exclude={"doc_id"}),
                "kind": self.store.docs[k].kind.value,
                "company": self.store.docs[k].company,
                "date": str(self.store.docs[k].date),
            }
            for k, v in self.screening.items()
            if v.status != DocStatus.ACCEPTED
        ]
        (out / "manipulation_log.json").write_text(json.dumps(log, indent=1, default=str), encoding="utf-8")
        (out / "citations_report.json").write_text(json.dumps(faithfulness(all_claims), indent=1), encoding="utf-8")
        (out / "calibration.json").write_text(json.dumps(self.calibration, indent=1, default=str), encoding="utf-8")
        (out / "run_meta.json").write_text(
            json.dumps(
                {
                    "as_of": str(pd.Timestamp(self.as_of).date()),
                    "horizon_days": self.h,
                    "target": TARGET,
                    "companies": len(rows),
                    "llm_usage": self.llm.usage,
                    "debate_rounds": self.rounds,
                    "models": {"fast": FAST_MODEL, "strong": STRONG_MODEL, "answered": self.llm.answered},
                    "agent_errors": {c: r.error for c, r in self.results.items() if r.error},
                },
                indent=1,
                default=str,
            ),
            encoding="utf-8",
        )
