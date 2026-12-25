"""The desk's agents: a researcher, three analysts with different mandates, a judge and an explainer.
Agents read and argue; code verifies their citations and bounds what they may change."""

from __future__ import annotations

import math
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import guard, tracing
from .llm import LLM, SIGNERS, STRONG_MODEL, ReplayMissError, is_stand_in, passage_block
from .schemas import (
    Citation,
    Claim,
    DocStatus,
    Document,
    Kind,
    Metric,
    Passage,
    Screening,
    View,
)
from .verify import NOT_PERCENT, matches, numbers

GUARDRAIL = (
    "This is research and education, not investment advice. It describes paper trades only, "
    "promises no returns, and never tells the reader to buy or sell anything."
)
ANON = (
    "Use no outside knowledge or memory about this company or the market: only the evidence passages and "
    "metrics given, which carry their sources. If something is not in the evidence, say it is unknown."
)


# ---- LLM output schemas (kept flat for structured output) ----
# LLM response schemas. No class docstrings: pydantic puts a docstring into model_json_schema(),
# which is part of the replay cache key (llm.LLM._key).
class RCitation(BaseModel):  # noqa: D101
    passage_id: str
    quote: str = Field(description="Exact contiguous text copied from that passage, 15-200 characters")


class RClaim(BaseModel):  # noqa: D101
    text: str = Field(description="One factual sentence")
    polarity: Literal["positive", "negative", "neutral"]
    materiality: int = Field(ge=1, le=3, description="3 = could move the stock over the next weeks")
    citations: list[RCitation]
    metric_ids: list[str]


class ResearchOut(BaseModel):  # noqa: D101
    claims: list[RClaim]


class ViewOut(BaseModel):  # noqa: D101
    stance: Literal["up", "down", "neutral"]
    argument: str = Field(description="3-5 sentences; every fact carries its claim id in brackets, e.g. [A17:C2]")
    claim_ids: list[str]


class ChallengeOut(BaseModel):  # noqa: D101
    target_agent: str
    claim_id: str
    objection: str


class JudgeOut(BaseModel):  # noqa: D101
    lean: Literal["raise", "keep", "lower"]
    strength: int = Field(ge=0, le=2, description="0 none, 1 modest, 2 strong evidence")
    decisive_claim_ids: list[str]
    thesis: str = Field(description="3-4 plain sentences; every fact carries its claim id in brackets")
    strongest_objection: str
    what_would_change: str


class ExplainOut(BaseModel):  # noqa: D101
    headline: str = Field(description="At most 12 plain words")
    plain: str = Field(description="3-5 short sentences for a first-time investor; facts carry claim ids in brackets")
    risk_note: str


ANALYSTS = {
    "Fundamentals analyst": "You judge the business: results, margins, orders, guidance and management commentary. "
    "You argue from the company's own filings and calls.",
    "Forensic skeptic": "You hunt for what could go wrong: weak quality of earnings, governance, debt, contradictions "
    "between what management says and what the numbers show. You distrust hype.",
    "Macro & momentum strategist": "You judge price trend, relative strength against the index, volatility, and how "
    "rates, inflation and market-wide events hit this sector.",
}
STEP = 0.15  # logit units per strength point; the judge can move the model's probability by at most 2 steps
CHALLENGE_ROUNDS = 2  # debate rounds needed before the analysts challenge each other
MAX_EVIDENCE_TIER = 2  # decisive claims must rest on tier-1 (official) or tier-2 evidence


def _metric_table(metrics: list[Metric]) -> str:
    """Format metrics as a prompt-ready bullet list."""
    return "\n".join(f"- {m.metric_id}: {m.value:+.4f} ({m.formula}; {m.window})" for m in metrics) or "- none"


def claim_table(claims: list[Claim]) -> str:
    """Format claims as a prompt-ready bullet list."""
    return (
        "\n".join(f"- [{c.claim_id}] ({c.polarity}, materiality {c.materiality}) {c.text}" for c in claims) or "- none"
    )


def research(
    llm: LLM, company: str, sector: str, evidence: list[tuple[Document, Passage]], metrics: list[Metric]
) -> list[Claim]:
    """Ask the research agent for cited factual claims about one company from its evidence passages."""
    system = (
        "You are the research agent of an AI research desk. Extract the facts that matter for whether "
        f"Company {company} beats the market index over the next four weeks. {ANON}"
    )
    prompt = (
        f"Company: {company} (sector: {sector or 'unknown'})\n\nComputed metrics you may cite by id:\n"
        f"{_metric_table(metrics)}\n\n{passage_block(evidence)}\n\n"
        "Return up to 8 claims. Rules: each claim is one factual sentence about this company or its market; "
        "each cites passages by id with a quote copied character for character from that passage; "
        "price or return facts cite metric ids instead; write a number only if it appears in your quote or "
        "metric; skip anything you cannot quote. Prefer recent, official, material facts."
    )
    with tracing.agent("Research agent", company):
        out = llm.json(system, prompt, ResearchOut)
    return to_claims(company, out.claims[:8])


def to_claims(company: str, found: list[RClaim], first: int = 1) -> list[Claim]:
    """Number the model's claims and turn them into the desk's own type, not yet verified."""
    return [
        Claim(
            claim_id=f"{company}:C{i}",
            company=company,
            text=rc.text,
            polarity=rc.polarity,
            materiality=rc.materiality,
            metric_ids=rc.metric_ids,
            citations=[
                Citation(doc_id=c.passage_id.split("#")[0], passage_id=c.passage_id, quote=c.quote)
                for c in rc.citations
            ],
        )
        for i, rc in enumerate(found, first)
    ]


def debate(llm: LLM, company: str, claims: list[Claim], metrics: list[Metric], rounds: int = 2) -> list[View]:
    """Collect one cited view per analyst, then let each analyst challenge another's weakest point."""
    table, mt = claim_table(claims), _metric_table(metrics)
    views: list[View] = []
    for name, mandate in ANALYSTS.items():
        system = f"You are the {name} on an AI research desk. {mandate} {ANON}"
        prompt = (
            f"Company {company}. Verified claims (the only facts you may use):\n{table}\n\nMetrics:\n{mt}\n\n"
            "Give your stance on whether it beats the index over four weeks and argue it from your mandate. "
            "Cite claim ids in brackets for every fact. If the evidence is thin, say so and lean neutral."
        )
        with tracing.agent(name, company):
            v = llm.json(system, prompt, ViewOut)
            tracing.note(step="view", stance=v.stance)
        views.append(View(agent=name, stance=v.stance, argument=v.argument, claim_ids=v.claim_ids))
    if rounds >= CHALLENGE_ROUNDS:
        for v in views:
            others = "\n\n".join(f"{o.agent} ({o.stance}): {o.argument}" for o in views if o.agent != v.agent)
            system = f"You are the {v.agent} on an AI research desk. {ANALYSTS[v.agent]} {ANON}"
            prompt = (
                f"Company {company}. Verified claims:\n{table}\n\nThe other analysts said:\n{others}\n\n"
                "Challenge the single weakest point in one of their arguments: name the agent, the claim id "
                "it rests on, and your objection in 1-2 sentences, citing claim ids for facts."
            )
            with tracing.agent(v.agent, company):
                c = llm.json(system, prompt, ChallengeOut)
                tracing.note(step="challenge")
            v.challenge_claim_id, v.challenge = c.claim_id, f"to {c.target_agent}: {c.objection}"
    return views


class Signatures(BaseModel):
    """The two judges' votes, empty for a single judge."""

    verdict: str = ""
    sign_1_model: str = ""
    sign_1_lean: str = ""
    sign_2_model: str = ""
    sign_2_lean: str = ""

    @property
    def computed_thesis(self) -> bool:
        """Whether the desk wrote the thesis itself."""
        return self.verdict == "one answer" or (
            self.verdict == "disagreed" and "keep" not in (self.sign_1_lean, self.sign_2_lean)
        )

    @property
    def why_unmoved(self) -> str:
        """Why the odds may not move, when the votes themselves are the reason."""
        return {"disagreed": "The two judges disagreed", "one answer": "Only one judge answered"}.get(self.verdict, "")


def combine_verdicts(first: JudgeOut | None, second: JudgeOut | None) -> tuple[JudgeOut, str]:
    """Require matching leans and take the weaker of the two signatures."""
    if first is None and second is None:
        raise ValueError("Neither judge answered")
    if first is None or second is None:
        model = SIGNERS[0] if first else SIGNERS[1]
        thesis = f"Only {model} answered, so the statistical estimate stands."
        state = "one answer"
    else:
        if first.lean == second.lean:
            return (first if first.strength <= second.strength else second), "agreed"
        if "keep" in (first.lean, second.lean):
            keep = first if first.lean == "keep" else second
            return keep.model_copy(update={"strength": 0, "decisive_claim_ids": []}), "disagreed"
        thesis = f"{SIGNERS[0]} said {first.lean} and {SIGNERS[1]} said {second.lean}, so the odds stay."
        state = "disagreed"
    return JudgeOut(
        lean="keep", strength=0, decisive_claim_ids=[], thesis=thesis, strongest_objection="", what_would_change=""
    ), state


def _two_signatures(llm: LLM, system: str, prompt: str) -> tuple[JudgeOut, Signatures]:
    """Ask each signer once, keeping the gateway's model and cache notes on separate spans."""
    answers = []
    for model in SIGNERS:
        try:
            with (
                tracing.span(f"signature {model}", "desk.signature"),
                tracing.decision(model, prompt, QUESTIONS) as shown,
            ):
                answer, used = llm.json_and_model(system, prompt, JudgeOut, exact_model=model)
                record_verdict(shown, used, answer)
        except ReplayMissError:
            raise
        except Exception:
            if answers == [None]:
                raise
            answer = None
        answers.append(answer)
    first, second = answers
    j, state = combine_verdicts(first, second)
    votes = Signatures(
        verdict=state,
        sign_1_model=SIGNERS[0],
        sign_1_lean=first.lean if first else "no answer",
        sign_2_model=SIGNERS[1],
        sign_2_lean=second.lean if second else "no answer",
    )
    tracing.note(**votes.model_dump())
    return j, votes


VERDICT_QUESTION = (
    "Decide: raise, keep or lower the probability, with strength 0-2. "
    "Only verified, material, official or independently reported claims can justify strength above 0. "
    "Name the decisive claim ids, the strongest objection to your call, and what would change your mind."
)


QUESTIONS = {
    "signed_by": {"type": "choice", "instructions": "Not asked: the model that answered, from gen_ai.response.model."},
    "lean": {
        "type": "choice",
        "instructions": VERDICT_QUESTION,
        "criteria": {
            "raise": "The evidence justifies higher odds",
            "keep": "The odds stay as they are",
            "lower": "The evidence justifies lower odds",
        },
    },
    "strength": {
        "type": "score",
        "instructions": "How strong is the evidence for the move?",
        "criteria": ["none", "modest", "strong"],
    },
}


def record_verdict(shown: Any, model: str, answer: JudgeOut) -> None:
    """Fill in a decision span. Sentry names its row after the model that was asked, so the signer is in the text."""
    answers = {
        "signed_by": {"type": "choice", "choice": model},
        "lean": {"type": "choice", "choice": answer.lean},
        "strength": {"type": "score", "score": answer.strength},
    }
    tracing.decided(shown, model, answers)


def judge_prompt(
    company: str,
    p_base: float,
    base_rate: float,
    claims: list[Claim],
    metrics: list[Metric],
    views: list[View],
) -> tuple[str, str]:
    """Give the desk and the trial the same system instructions and case format."""
    debate_txt = "\n\n".join(f"{v.agent} ({v.stance}): {v.argument}\nChallenge {v.challenge}" for v in views)
    system = (
        "You are the judge of an AI research desk. You weigh the analysts' arguments and decide whether "
        "the evidence justifies moving a statistical model's probability. You are calibrated: most of the "
        f"time evidence is mixed and the right move is 'keep'. {ANON} {GUARDRAIL}"
    )
    prompt = (
        f"Company {company}. Event: beats the index over the next four weeks.\n"
        f"Statistical model probability: {p_base:.2f} (historical base rate {base_rate:.2f}).\n\n"
        f"Verified claims:\n{claim_table(claims)}\n\nMetrics:\n{_metric_table(metrics)}\n\n"
        f"Debate:\n{debate_txt}\n\n{VERDICT_QUESTION}"
    )
    return system, prompt


def judge(
    llm: LLM,
    company: str,
    p_base: float,
    base_rate: float,
    claims: list[Claim],
    metrics: list[Metric],
    views: list[View],
    tier_of: dict[str, int],
) -> tuple[JudgeOut, float, str | Signatures]:
    """Ask the judge to weigh the debate; return its decision and the logit adjustment its valid claims allow."""
    system, prompt = judge_prompt(company, p_base, base_rate, claims, metrics, views)
    with tracing.agent("Judge", company):
        if llm.signatures == 2:
            j, used = _two_signatures(llm, system, prompt)
        else:
            with tracing.decision(STRONG_MODEL, prompt, QUESTIONS) as shown:
                j, used = llm.json_and_model(system, prompt, JudgeOut, strong=True)
                record_verdict(shown, used, j)
        tracing.note(lean=j.lean, strength=j.strength, decisive_claims=len(j.decisive_claim_ids))
        # A stand-in's verdict is not an error: on trial the stand-ins judged well. But the trace must say who ruled.
        if isinstance(used, str):
            tracing.note(stand_in=is_stand_in(used))
        elif used.verdict == "one answer":
            tracing.failed("one_signature")
    # Preserve the original probability supplied to the cached explanation prompt.
    valid = [
        cid
        for cid in j.decisive_claim_ids
        if any(c.claim_id == cid and c.verified and tier_of.get(cid, 3) <= MAX_EVIDENCE_TIER for c in claims)
    ]
    sign = {"raise": 1, "keep": 0, "lower": -1}[j.lean]
    adj = sign * min(j.strength, 2) * STEP if valid else 0.0
    return j, adj, used


def adjustment_gate(
    j: JudgeOut, claims: list[Claim], docs: dict[str, Document], screening: dict[str, Screening]
) -> tuple[float, float, str, list[str]]:
    """Cap the judge's move by the tier and corroboration of its decisive claims; return move, cap, reason, ids."""
    accepted = {did for did, s in screening.items() if s.status == DocStatus.ACCEPTED}
    news = [d for d in docs.values() if d.doc_id in accepted and d.kind == Kind.NEWS and not d.meta.get("added_live")]
    origins = {d.doc_id: screening[d.doc_id].origin or d.doc_id for d in news}
    by_id = {c.claim_id: c for c in claims if c.verified}
    cap, reason, valid = 0.0, "No decisive claim cites eligible verified evidence", []
    for cid in j.decisive_claim_ids:
        c = by_id.get(cid)
        if c is None or not c.citations or any(x.doc_id not in accepted or x.doc_id not in docs for x in c.citations):
            continue
        cited = [docs[x.doc_id] for x in c.citations]
        if any(
            d.meta.get("what_if") or (d.meta.get("added_live") and d.meta.get("verified_by") not in accepted)
            for d in cited
        ):
            continue
        if not any(d.tier == 1 or d.kind == Kind.NEWS for d in cited):
            continue
        valid.append(cid)
        if c.materiality == 1:
            claim_cap, support = STEP, "Decisive support has materiality 1"
        elif any(d.tier == 1 for d in cited):
            claim_cap, support = 2 * STEP, "A material decisive claim cites a tier-1 document"
        else:
            corroborated = False
            for d in cited:
                if d.doc_id in origins:
                    sev, mild = guard.categories(d.title + " " + d.text)
                    if guard.corroborated(d, sev, mild, {}, news, origins)[0]:
                        corroborated = True
                        break
            claim_cap, support = (
                (2 * STEP, "A material decisive claim cites independently corroborated news")
                if corroborated
                else (STEP, "Decisive news lacks independent corroboration")
            )
        if claim_cap > cap:
            cap, reason = claim_cap, support
    sign = {"raise": 1, "keep": 0, "lower": -1}[j.lean]
    return sign * min(j.strength * STEP, cap), cap, reason, valid


def explain(
    llm: LLM, company: str, p_final: float, thesis: str, claims: list[Claim], in_portfolio: float
) -> ExplainOut:
    """Explain the desk's view in plain words for a first-time investor."""
    system = (
        "You explain an AI research desk's view to a first-time investor in India. Short words, no jargon "
        f"(say 'the market index' not 'benchmark'; explain any term you must use). {ANON} {GUARDRAIL}"
    )
    prompt = (
        f"Company {company}: the desk estimates a {p_final:.0%} chance it beats the market index over the next "
        f"four weeks. Paper-portfolio weight: {in_portfolio:.0%}.\nThesis: {thesis}\n\n"
        f"Verified claims:\n{claim_table(claims)}\n\nExplain what this means and why, keeping claim ids in "
        "brackets after facts. Say plainly that a probability is not a promise."
    )
    with tracing.agent("Explainer", company):
        return llm.json(system, prompt, ExplainOut)


def adjust(p_base: float, adj: float) -> float:
    """Shift a probability by `adj` on the logit scale."""
    p = min(max(p_base, 1e-4), 1 - 1e-4)
    return 1 / (1 + math.exp(-(math.log(p / (1 - p)) + adj)))


_REF = re.compile(r"\[([A-Za-z0-9_\-]+:C\d+)\]")
_BRACKETS = re.compile(r"\[([^\[\]\r\n]+)\]")
_ID = re.compile(r"[^\s,:]+:[\w-]+")
_SENTENCE_END = re.compile(
    r"(?<!\b(?:rs|mr|ms|dr|vs))(?<!\b(?:e\.g|i\.e))[.!?][\"”’)]*"
    r"(?:[ \t]+\[[^\[\]\r\n]+\])*(?=\s|$)|\n+",
    re.I,
)
_ADVICE = re.compile(
    r"\b(you should (buy|sell)|buy now|sell now|guarantee\w*|sure[- ]shot|risk[- ]free|"
    r"can'?t lose|will (definitely|surely) (rise|go up))\b",
    re.I,
)


def prompt_thesis(text: str, claims: list[Claim], metrics: list[Metric]) -> str:
    """Retain the original thesis formatting for the cached explanation prompt."""
    by_id = {c.claim_id: c for c in claims if c.verified}
    pool_metric = [m.value for m in metrics] + [m.value * 100 for m in metrics]
    kept = []
    for s in re.split(r"(?<=[.!?])\s+", text.strip()):
        if not s:
            continue
        refs = [by_id[r] for r in _REF.findall(s) if r in by_id]
        bad_ref = any(r not in by_id for r in _REF.findall(s))
        pool = [v for c in refs for v, _ in numbers(c.text)] + pool_metric
        nums = [(v, d) for v, d in numbers(_REF.sub("", s))]
        if not (bad_ref or _ADVICE.search(s) or any(not matches(v, d, pool) for v, d in nums)):
            kept.append(s)
    return " ".join(kept)


def faithful_text(text: str, claims: list[Claim], metrics: list[Metric]) -> tuple[str, list[str]]:
    """Return displayed text and discarded sentences. Each sentence needs a verified reference."""
    pools = {c.claim_id: [v for v, _ in numbers(c.text)] for c in claims if c.verified}
    for m in metrics:
        pools[m.metric_id] = [m.value] if m.name in NOT_PERCENT else [m.value, m.value * 100]

    kept, dropped = [], []
    start = 0
    ends = [end.end() for end in _SENTENCE_END.finditer(text)] + [len(text)]
    for end in ends:
        sentence = text[start:end].strip()
        start = end
        if not sentence:
            continue
        refs = {ref for bracket in _BRACKETS.findall(sentence) for ref in _ID.findall(bracket)}
        pool = [v for ref in refs for v in pools.get(ref, [])]
        prose = _BRACKETS.sub(lambda m: "" if _ID.search(m[1]) else m[0], sentence)
        if (
            not refs
            or refs - pools.keys()
            or _ADVICE.search(prose)
            or any(not matches(v, d, pool) for v, d in numbers(prose))
        ):
            dropped.append(sentence)
        else:
            kept.append(sentence)
    return " ".join(kept), dropped
