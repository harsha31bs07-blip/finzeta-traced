"""Web app: the desk's results, every claim one click from its source passage, and the live feed."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from . import agents
from .pipeline import SIGNATURE_FIELDS, TARGET, CompanyResult, Desk, DeskForecast, FeedBusyError
from .portfolio import LIMITS
from .receipt import receipt
from .schemas import Claim, DocStatus, Document, Kind
from .verify import citation_span, source_url
from .voice import MAX_AUDIO, MAX_TEXT, Voice, VoiceError

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parent / "static"
# Company logos from Wikimedia Commons (credits.json: source, licence, author); other codes get a monogram.
_CREDITS = STATIC / "logos" / "credits.json"
LOGOS = {c: v["file"] for c, v in json.loads(_CREDITS.read_text(encoding="utf-8")).items()} if _CREDITS.exists() else {}
app = FastAPI(title="FinZeta research desk")
VOICE = Voice()  # Gnani voice; idle without GNANI_API_KEY
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def revalidate_page(request, call_next):
    """Make browsers revalidate the page and its static files (ETag, 304) so a deploy never mixes old and new code."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


app.state.saved = None
app.state.refreshing = False
DESK = None  # set by serve()


class FeedItem(BaseModel):
    """A feed item posted from the web form; the length limits bound untrusted input."""

    kind: Kind = Kind.NEWS
    company: str | None = None
    source: str = Field(default="judge", max_length=80)
    title: str = Field(default="", max_length=200)
    text: str = Field(min_length=10, max_length=6000)


@app.get("/")
def index():
    """Serve the web page."""
    return FileResponse(STATIC / "index.html")


def _forecast_rows(results: dict[str, CompanyResult], weights) -> list[dict]:
    """Convert company forecasts and weights into response rows."""
    rows = []
    for c, r in results.items():
        f = r.forecast
        rows.append(
            {
                "company": c,
                "sector": f.sector,
                "p": f.p_final,
                "p_base": f.p_base,
                "adj": f.adjustment,
                "adjustment_reason": getattr(f, "adjustment_reason", ""),
                "judge_model": getattr(f, "judge_model", ""),
                "judge_stand_in": getattr(f, "judge_stand_in", False),
                **f.model_dump(include=SIGNATURE_FIELDS),
                "direction": f.direction,
                "weight": float(weights.get(c, 0.0)),
                "headline": r.explanation.get("headline", ""),
                "error": bool(r.error),
                **({"error_detail": r.error} if r.error else {}),
            }
        )
    return rows


def _ready_desk() -> Desk:
    """Return the initialized desk or raise an HTTP 503 error."""
    desk = DESK
    if desk is None:
        if app.state.refreshing:
            raise HTTPException(503, "The desk is loading", headers={"Retry-After": "2"})
        raise HTTPException(503, "The desk is unavailable")
    return desk


@app.get("/api/state")
def state(response: Response):
    """Return forecasts, portfolio, blocked items, calibration and usage for the dashboard."""
    if app.state.refreshing:
        response.headers["X-Desk-Refreshing"] = "1"
    d = DESK
    if d is None:
        if app.state.saved is not None:
            return app.state.saved[0]
        d = _ready_desk()
    with d.lock:
        if d.pending_refreshes:
            response.headers["X-Desk-Refreshing"] = "1"
        return _desk_state(d)


def _desk_state(d: Desk) -> dict:
    """Summarize blocked documents and desk status for the API."""
    blocked = [
        {
            "doc_id": k,
            "status": v.status.value,
            "reasons": v.reasons,
            "kind": d.store.docs[k].kind.value,
            "company": d.store.docs[k].company,
            "date": str(d.store.docs[k].date),
            "title": d.store.docs[k].title or d.store.docs[k].text[:90],
        }
        for k, v in d.screening.items()
        if v.status != DocStatus.ACCEPTED
    ]
    return {
        "as_of": str(d.as_of.date()),
        "target": TARGET,
        "forecasts": _forecast_rows({c: d.results[c] for c in d.companies if c in d.results}, d.weights),
        "portfolio": d.portfolio,
        "calibration": d.calibration,
        "blocked": blocked,
        "feed_log": d.feed_log[-20:],
        "usage": d.llm.usage.copy(),
        "companies": d.companies,
        "names": d.m.names,
        "logos": LOGOS,
    }


def _gap_fill(forecast: dict, claims: list[dict], metrics: list[dict]) -> dict:
    """Fill an empty trigger or objection from the desk's own numbers; `computed` names the fields filled."""
    out, computed = dict(forecast), []
    p, base, cap = out["p_final"], out["p_base"], out.get("adjustment_cap")
    if not (out.get("what_would_change") or "").strip():
        edge = LIMITS["min_edge"]
        parts = [
            f"The call turns only if the probability crosses 50% (now {p:.1%}).",
            f"The paper book holds a name only above {0.5 + edge:.1%}: "
            f"it asks for a {edge * 100:.0f}-point edge over a coin flip.",
        ]
        if cap:
            lo, hi = agents.adjust(base, -cap), agents.adjust(base, cap)
            parts.append(
                f"The recorded adjustment cap of {cap:.2f} on the log-odds scale lets the agents move "
                f"the statistical model's {base:.1%} to between {lo:.1%} and {hi:.1%}."
            )
        elif cap == 0:
            parts.append(f"The recorded adjustment cap is zero, so the statistical model's {base:.1%} stands.")
        if reason := (out.get("adjustment_reason") or "").strip():
            parts.append(f"{reason.rstrip('.')}.")
        rel = next((m["metric_id"] for m in metrics if m["metric_id"].endswith(":rel_20d")), None)
        if rel:
            parts.append(f"The desk records the 20-day return against the index [{rel}].")
        out["what_would_change"] = " ".join(parts)
        computed.append("what_would_change")
    if not (out.get("strongest_objection") or "").strip():
        opposing_polarity = "negative" if out["direction"] == "outperform" else "positive"
        against = [c for c in claims if c["verified"] and c["polarity"] == opposing_polarity]
        if against:
            top = max(against, key=lambda c: c["materiality"])
            out["strongest_objection"] = f"{top['text']} [{top['claim_id']}]"
            computed.append("strongest_objection")
    return {**out, "computed": computed}


def _company_result(company: str) -> tuple[Desk | None, CompanyResult]:
    d = DESK
    if d is None and app.state.saved is not None:
        r = app.state.saved[1].get(company)
    else:
        d = d or _ready_desk()
        r = d.results.get(company)
    if r is None:
        raise HTTPException(404, "unknown company")
    return d, r


@app.get("/api/receipt/{company}")
def judge_receipt(company: str):
    """Return Sentry's record for the current verdict, including during saved-dashboard startup."""
    _, r = _company_result(company)
    return receipt(r.forecast.trace_id, r.forecast.judge_span_id)


@app.get("/api/company/{company}")
def company(company: str):
    """Return one company's forecast, claims, metrics and explanation."""
    d, r = _company_result(company)
    metrics = d.metrics.get(company, []) if d else []
    claims, metrics = [c.model_dump() for c in r.claims], [m.model_dump() for m in metrics]
    return {
        "forecast": _gap_fill(r.forecast.model_dump(), claims, metrics),
        "claims": claims,
        "explanation": r.explanation,
        "metrics": metrics,
        "metrics_pending": d is None,  # saved dashboard only: the computed values arrive when the desk is ready
        "dropped_text": r.dropped_text.copy(),
    }


@app.get("/api/passage/{passage_id:path}")
def passage(passage_id: str, quote: str | None = None):
    """Return a cited passage with its source document."""
    desk = _ready_desk()
    p = desk.store.passages.get(passage_id)
    if p is None:
        raise HTTPException(404, "unknown passage")
    d = desk.store.docs[p.doc_id]
    s = desk.screening.get(d.doc_id)
    span = citation_span(p, quote) if quote is not None else None
    return {
        "passage": p.model_dump(),
        "start": span[0] if span else None,
        "end": span[1] if span else None,
        "doc": {
            "doc_id": d.doc_id,
            "kind": d.kind.value,
            "date": str(d.date),
            "company": d.company,
            "source": d.source,
            "title": d.title,
            "text": d.text,
            "tier": d.tier,
            "url": source_url(d),
        },
        "status": s.status.value if s else None,
    }


@app.post("/api/feed")
def feed(item: FeedItem):
    """Queue a new feed item for screening and a live re-run; return the job id."""
    d = _ready_desk()
    if item.company and item.company not in d.companies:
        raise HTTPException(400, "unknown company code")
    doc = Document(
        doc_id=f"LIVE-{uuid.uuid4().hex[:6]}",
        kind=item.kind,
        date=d.as_of.date(),
        company=item.company or None,
        source=item.source,
        title=item.title,
        text=item.text,
        meta={"added_live": dt.datetime.now(dt.timezone.utc).isoformat()},
    )
    try:
        return {"job": d.start_item(doc), "doc_id": doc.doc_id}
    except FeedBusyError as e:
        return PlainTextResponse(str(e), status_code=429)


class SpeakItem(BaseModel):
    """Text to read aloud with Gnani's Indian voices."""

    text: str = Field(min_length=1, max_length=MAX_TEXT)
    lang: str = Field(max_length=12)


def _visitor(request: Request) -> str:
    """The caller's address (Render's proxy puts the real one first in X-Forwarded-For)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")


@app.get("/api/voice")
def voice_status():
    """Whether Gnani voice is configured, so the page knows to offer it."""
    return {"gnani": VOICE.enabled}


@app.post("/api/speak")
def speak(item: SpeakItem, request: Request):
    """MP3 of a summary read by Gnani Timbre (only on a click; the page falls back to the browser's voice on error)."""
    try:
        audio = VOICE.speak(item.text, item.lang, _visitor(request))
    except VoiceError as e:
        return PlainTextResponse(str(e), status_code=e.status)
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/transcribe")
async def transcribe(request: Request, lang: str = "en-IN"):
    """Text of a spoken feed item (WAV body, at most 30 s) by Gnani Prisma; the audio is not stored."""
    if int(request.headers.get("content-length") or 0) > MAX_AUDIO:
        return PlainTextResponse("Send a WAV clip of at most 30 seconds.", status_code=413)
    audio = b""
    async for chunk in request.stream():
        audio += chunk
        if len(audio) > MAX_AUDIO:
            return PlainTextResponse("Send a WAV clip of at most 30 seconds.", status_code=413)
    try:
        return await run_in_threadpool(VOICE.transcribe, audio, lang, _visitor(request))
    except VoiceError as e:
        return PlainTextResponse(str(e), status_code=e.status)


@app.get("/api/jobs/{job}")
def job(job: str):
    """Return the progress events and the result of a feed job."""
    j = _ready_desk().job_status(job)
    if j is None:
        raise HTTPException(404, "unknown job")
    return j


def _read_saved(path: Path, companies: list[str] | None) -> tuple[dict, dict[str, CompanyResult]]:
    """Load saved portfolio and forecast results, optionally filtered by company."""

    def read(name: str):
        """Read and decode a named JSON file from the saved desk directory."""
        return json.loads((path / f"{name}.json").read_text(encoding="utf-8"))

    results = {}
    names = []
    for row in read("forecasts"):
        forecast = DeskForecast.model_validate(row["forecast"])
        c = forecast.company
        names.append(c)
        if not companies or c in companies:
            results[c] = CompanyResult(
                c,
                "",
                [Claim.model_validate(claim) for claim in row["claims"]],
                forecast,
                explanation=row["explanation"],
                dropped_text=row["dropped_text"],
                error=row.get("error", ""),
            )
    meta = read("run_meta")
    portfolio = read("portfolio") if not companies else {}
    weights = {p["company"]: p["weight"] for p in portfolio.get("positions", [])}
    return {
        "as_of": meta["as_of"],
        "target": meta.get("target", TARGET),
        "forecasts": _forecast_rows(results, weights),
        "portfolio": portfolio,
        "calibration": read("calibration"),
        "blocked": [
            {**{k: row[k] for k in ("doc_id", "status", "reasons", "kind", "company", "date")}, "title": row["doc_id"]}
            for row in read("manipulation_log")
        ],
        "feed_log": [],
        "usage": meta["llm_usage"],
        "usage_saved": True,  # the batch run's numbers, shown until the desk has loaded
        "companies": names,
        "names": {},
        "logos": LOGOS,
    }, results


def _initialize_desk(factory: Callable[[], Desk], companies: list[str] | None) -> None:
    """Initialize the desk, restore matching saved results, and publish it."""
    global DESK  # noqa: PLW0603 - publish the initialized desk once
    try:
        desk = factory()
        saved = app.state.saved
        if saved is not None and saved[0]["as_of"] == str(desk.as_of.date()):
            desk.results.update({c: r for c, r in saved[1].items() if c in desk.companies})
            desk.portfolio = saved[0]["portfolio"]
            if desk.portfolio:
                desk.weights = pd.Series({p["company"]: p["weight"] for p in desk.portfolio["positions"]}, dtype=float)
            elif desk.results:
                desk.build_portfolio()
        DESK = desk
        desk.run_all(companies, emit=lambda _message: None)
    except Exception:
        log.exception("Could not initialize or refresh the desk")
    finally:
        app.state.refreshing = False


def serve(
    desk: Desk | Callable[[], Desk],
    host: str = "0.0.0.0",
    port: int | None = None,
    *,
    saved: Path | None = None,
    companies: list[str] | None = None,
) -> None:
    """Serve the saved desk immediately, then initialize and refresh live forecasts."""
    import uvicorn

    global DESK  # noqa: PLW0603 - set the desk used by the routes
    port = int(os.environ.get("PORT", "7860")) if port is None else port
    app.state.saved = None
    app.state.refreshing = False
    if callable(desk):
        factory = desk
        DESK = None
        if saved is not None:
            try:
                app.state.saved = _read_saved(saved, companies)
            except (OSError, ValueError, KeyError, TypeError) as e:
                log.warning("Could not read saved forecasts: %s", type(e).__name__)
        app.state.refreshing = True

        class Server(uvicorn.Server):
            async def startup(self, sockets=None):
                """Start the server and initialize a callable desk after startup."""
                await super().startup(sockets)
                if self.started:
                    threading.Thread(target=_initialize_desk, args=(factory, companies), daemon=True).start()

        Server(uvicorn.Config(app, host=host, port=port)).run()
        return
    DESK = desk
    uvicorn.run(app, host=host, port=port)
