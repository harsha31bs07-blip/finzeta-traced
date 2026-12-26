"""Bring the judge back for verdicts that a stand-in signed while the judge's own model was missing.

A trace keeps the whole file that a verdict was based on. Once that model has calls again, this reads the file from
Sentry, asks only that model, and records its answer in a new trace that links to the old one. The first verdict stays.
Needs SENTRY_ORG, SENTRY_PROJECT and a read-only SENTRY_AUTH_TOKEN, and SENTRY_DSN to record the answers.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass

import sentry_sdk

from . import tracing
from .agents import QUESTIONS, VERDICT_QUESTION, JudgeOut, record_verdict
from .llm import LLM, STRONG_MODEL, UNTRUSTED_RULE, QuotaExhaustedError, is_stand_in
from .receipt import spans

_RULE = "\n\n" + UNTRUSTED_RULE
_MASKS = ("[email]", "[phone]", "[key]", "[Filtered]")


@dataclass(frozen=True)
class Case:
    """One signed verdict: the file it was based on, who signed, and what they said."""

    company: str
    trace: str
    judge_span: str
    conversation: str
    first_model: str
    first_lean: str
    system: str
    prompt: str
    later_lean: str | None  # the judge's answer, when it has been back already


def _text(messages: str) -> str:
    """The text of messages as Sentry stores them: a JSON list with one content string each."""
    return "".join(m["content"] for m in json.loads(messages))


def _file(row: dict) -> tuple[str, str] | None:
    """The instructions and the file of one verdict, or None unless the trace holds both whole and unmasked."""
    try:
        system, prompt = _text(row["gen_ai.system_instructions"]), _text(row["gen_ai.input.messages"])
    except (KeyError, TypeError, ValueError):
        return None
    whole = system.endswith(_RULE) and prompt.endswith(VERDICT_QUESTION)
    return (system.removesuffix(_RULE), prompt) if whole and not any(m in prompt for m in _MASKS) else None


def cases(environment: str, *, own: bool = False, **period: str) -> tuple[list[Case], int]:
    """The verdicts that waited for the judge, oldest first, and how many had no whole file.

    With `own`, the verdicts that the judge signed itself follow: asked again, they show how steady it is.
    """
    judge = "gen_ai.agent.name:Judge"
    asked = {
        (r["trace"], r["id"]): r
        for r in spans(
            f"span.op:gen_ai.invoke_agent {judge}",
            ["finzeta.company", "finzeta.lean", "gen_ai.conversation.id"],
            environment=environment,
            **period,
        )
    }
    back = {
        r["finzeta.countersigns"]: r["finzeta.lean"]
        for r in spans("has:finzeta.countersigns", ["finzeta.countersigns", "finzeta.lean"])
    }
    answers = spans(
        f"span.op:gen_ai.chat span.status:ok {judge}",
        [
            "parent_span",
            "gen_ai.response.model",
            "finzeta.model_requested",
            "gen_ai.system_instructions",
            "gen_ai.input.messages",
        ],
        environment=environment,
        **period,
    )
    waited, signed, unreadable = [], [], 0
    # The last answer signs: one before it was cut off. With two signatures the parent is no Judge span.
    for key, r in {(r["trace"], r["parent_span"]): r for r in answers}.items():
        verdict, wanted = asked.get(key), r["finzeta.model_requested"]
        stood_in = is_stand_in(r["gen_ai.response.model"])
        if not verdict or not verdict["finzeta.lean"] or not wanted or is_stand_in(wanted) or not (stood_in or own):
            continue
        if (file := _file(r)) is None:
            unreadable += 1
            continue
        (waited if stood_in else signed).append(
            Case(
                verdict["finzeta.company"],
                r["trace"],
                r["parent_span"],
                verdict["gen_ai.conversation.id"],
                r["gen_ai.response.model"],
                verdict["finzeta.lean"],
                *file,
                back.get(r["parent_span"]),
            )
        )
    return waited + signed, unreadable


def countersign(llm: LLM, case: Case) -> str:
    """Ask the judge's own model about the file from the trace. Nobody may stand in this time."""
    with (
        tracing.company_run("countersign", case.company, conversation=case.conversation),
        tracing.agent("Judge", case.company, links=[{"trace_id": case.trace, "span_id": case.judge_span}]),
    ):
        with tracing.decision(STRONG_MODEL, case.prompt, QUESTIONS) as shown:
            answer, used = llm.json_and_model(case.system, case.prompt, JudgeOut, exact_model=STRONG_MODEL)
            record_verdict(shown, used, answer)
        tracing.note(
            lean=answer.lean,
            strength=answer.strength,
            stand_in=False,
            countersigns=case.judge_span,
            countersigns_trace=case.trace,
            first_model=case.first_model,
            first_lean=case.first_lean,
            same_lean=answer.lean == case.first_lean,
        )
    return answer.lean


def run(environment: str, *, own: bool = False, only_list: bool = False, **period: str) -> bool:
    """Bring the judge back for each waiting verdict, once. Return whether every one has its answer."""
    found, unreadable = cases(environment, own=own, **period)
    # Two tries: a failed call can count towards the 20 a day, and the next run goes on where this one stopped.
    llm = LLM(cache_path=os.environ.get("DESK_CACHE", "runs/countersign.jsonl.gz"), exact_tries=2)
    said, stopped = {c: c.later_lean for c in found if c.later_lean}, ""
    try:
        for case in [] if only_list else [c for c in found if c not in said]:
            said[case] = countersign(llm, case)
    except QuotaExhaustedError:
        stopped = f"{STRONG_MODEL} has no calls left today. Run this again after its reset."
    except Exception as exc:  # an overloaded model would fail for the next file too
        reason = tracing._clean(" ".join(str(exc).split()))[:160]
        stopped = f"Stopped at a failed call ({type(exc).__name__}: {reason}). Run this again later."
    finally:
        sentry_sdk.flush(15)
    for c in found:
        later = said.get(c, "waits")
        note = "" if c not in said else "same" if later == c.first_lean else "DIFFERENT"
        print(f"{c.company:12} {c.first_model:22} {c.first_lean:6} | the judge: {later:6} {note}".rstrip())
    for title, group in (
        ("Signed by a stand-in", [c for c in found if is_stand_in(c.first_model)]),
        ("Signed by the judge itself, asked again", [c for c in found if not is_stand_in(c.first_model)]),
    ):
        if group:
            done = [c for c in group if c in said]
            same = sum(said[c] == c.first_lean for c in done)
            print(f"{title}: {len(group)}. The judge came back for {len(done)}: {same} same, {len(done) - same} not.")
    if unreadable:
        print(f"Left out: {unreadable}, because their trace does not hold the whole file.")
    if stopped:
        print(stopped)
    return len(said) == len(found)
