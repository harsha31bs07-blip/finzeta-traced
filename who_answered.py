"""Who answered? Ask the traces of your own agents, or repeat our finding from the real records, without a key.

    python who_answered.py --recorded                                  # our runs of December 2026
    python who_answered.py --org my-org --project my-project --days 7  # your Sentry project; reads only

One file, standard library only. A live look needs SENTRY_AUTH_TOKEN with the single permission org:read.

A model can be swapped in two places, and a trace shows only one of them by itself:
- at the provider: the call asked for one model and another one answered. Both names are on the model call.
- in your own code: a fallback asks the other model directly. Then asked and answered are the same, and the call looks
  perfect. To see this one, record the model you wanted, and name that attribute with --wanted, or say it here with
  --expect "Judge=gemini-3.5-flash".
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

RECORDED = Path(__file__).with_name("traces") / "model_calls.json"
FIELDS = {  # what is kept of a model call: names, times and counts. Never a prompt or an answer.
    "trace": "trace",
    "run": "parent_span",  # the calls below one agent span are one agent run
    "agent": "gen_ai.agent.name",
    "start": "precise.start_ts",
    "ms": "span.duration",
    "status": "span.status",
    "asked": "gen_ai.request.model",
    "answered": "gen_ai.response.model",
    "in": "tags[gen_ai.usage.input_tokens,number]",
    "out": "tags[gen_ai.usage.output_tokens,number]",
}
# Sentry's own word for a model call, whatever the operation is called. A verdict or an embedding is no agent's answer.
_CALLS = "(gen_ai.operation.type:ai_client !span.op:[gen_ai.decide,gen_ai.evaluate,gen_ai.embeddings])"
_AGENTS = "span.op:gen_ai.invoke_agent"
NAMELESS = "(no agent name)"  # a model call outside any agent, or deeper than one level below it
PAGES = 100  # of 100 records each: a busy project must not keep the reader waiting for an hour
_NUMBERS = {"start": float, "ms": round, "in": int, "out": int}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Stay on the host the user named: a redirect would take the token along."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def fetch(url: str, org: str, project: str, wanted: str | None = None, **params: str) -> list[dict]:
    """The model calls of the project in that period, oldest first; of a busy project only the newest ones."""
    if not url.startswith("https://") or not all(re.fullmatch(r"[\w-]+", slug) for slug in (org, project)):
        raise ValueError("the address must start with https://, and org and project are slugs or numbers")
    fields = FIELDS | ({"wanted": wanted} if wanted else {})
    query = f"({_CALLS} OR {_AGENTS})"
    if project.isdigit():
        params["project"] = project
    else:
        query += f" project:{project}"
    params |= {"dataset": "spans", "query": query, "per_page": "100", "sampling": "HIGHEST_ACCURACY"}
    params["sort"] = "-precise.start_ts"  # without an order, pages repeat rows
    opener, found, agents = urllib.request.build_opener(_NoRedirect), {}, {}
    for page in range(1, PAGES + 1):
        asked = urllib.parse.urlencode({**params, "field": ["id", "span.op", *fields.values()]}, doseq=True)
        request = urllib.request.Request(f"{url.rstrip('/')}/api/0/organizations/{org}/events/?{asked}")
        request.add_header("Authorization", f"Bearer {os.environ['SENTRY_AUTH_TOKEN']}")
        with opener.open(request, timeout=30) as response:
            rows, link = json.load(response)["data"], response.headers.get("Link", "")
        for row in rows:
            if row["span.op"] == "gen_ai.invoke_agent":
                agents[row["trace"], row["id"]] = row[FIELDS["agent"]]
                continue
            call = {name: row.get(field) for name, field in fields.items()}
            for name, kind in _NUMBERS.items():
                call[name] = None if call[name] is None else kind(float(call[name]))
            found[row["trace"], row["id"]] = call
        more = re.search(r'rel="next"; results="true"; cursor="([^"]+)"', link)
        if not more:
            break
        params["cursor"] = more[1]
        if page % 10 == 0:
            print(f"{page * 100:,} records read", file=sys.stderr)
    else:
        print("That is the limit. Older ones are left out: use fewer --days or one --environment.", file=sys.stderr)
    for call in found.values():  # some frameworks name the agent only on the span above its calls
        call["agent"] = call["agent"] or agents.get((call["trace"], call["run"])) or NAMELESS
    return sorted(found.values(), key=lambda call: call["start"])


def save(path: Path, runs: list[dict]) -> None:
    """Write runs as tables, one line per call, so that a diff can be read."""
    parts = []
    for run in runs:
        names = list(run["calls"][0])
        head = json.dumps({k: v for k, v in run.items() if k != "calls"} | {"columns": names})
        rows = ",\n".join(json.dumps([c[n] for n in names], separators=(",", ":")) for c in run["calls"])
        parts.append(f'{head[:-1]}, "calls": [\n{rows}\n]}}')
    path.write_text("[\n" + ",\n".join(parts) + "\n]\n", encoding="utf-8", newline="\n")


def load(path: Path = RECORDED) -> list[dict]:
    """Read what `save` wrote."""
    runs = json.loads(path.read_text(encoding="utf-8"))
    return [{**r, "calls": [dict(zip(r["columns"], c, strict=True)) for c in r["calls"]]} for r in runs]


def served_as(calls: list[dict]) -> dict[str, set[str]]:
    """Every name under which the provider answered for a model, so that an alias is not taken for a stand-in."""
    names: dict[str, set[str]] = collections.defaultdict(set)
    for c in calls:
        if c["status"] == "ok" and c["answered"]:
            names[c["asked"]].add(c["answered"])
    return names


def last_answers(calls: list[dict], expect: dict[str, str], served: dict[str, set[str]]) -> list[dict]:
    """The answer each agent run ended with, the model that was wanted for it, and whether that model gave it."""
    ends: dict[tuple, dict] = {}
    first: dict[tuple, str] = {}
    for c in sorted(calls, key=lambda c: c["start"]):
        first.setdefault((c["trace"], c["run"], c["agent"]), c["asked"])
        if c["status"] == "ok" and c["answered"]:
            ends[c["trace"], c["run"], c["agent"]] = c
    signed = []
    for run, c in ends.items():
        wanted = expect.get(c["agent"]) or c.get("wanted")
        own = None if not wanted else c["answered"] == wanted or c["answered"] in served.get(wanted, ())
        signed.append({**c, "wanted": wanted, "own": own, "flagged": c["asked"] != c["answered"], "first": first[run]})
    return signed


def _counted(names) -> str:
    return ", ".join(f"{name} {n}" for name, n in collections.Counter(names).most_common())


def report(calls: list[dict], expect: dict[str, str], served: dict[str, set[str]], only: str | None = None) -> str:
    """Who gave the last answers, who used up a wanted model, and whether the two names on a call would show it."""
    ends = last_answers(calls, expect, served)
    answers = [c for c in calls if c["status"] == "ok" and c["answered"]]
    lines = [f"{len(calls)} model calls, {len(answers)} answered, {len(ends)} agent runs with an answer", ""]
    lines.append("Who gave the last answer?")
    by_agent: dict[str, list[dict]] = collections.defaultdict(list)
    for e in ends:
        if only in (None, e["agent"]):
            by_agent[e["agent"]].append(e)
    for agent, group in by_agent.items():
        known = [e for e in group if e["own"] is not None]
        verdict = f"the wanted model in {sum(e['own'] for e in known)} of {len(known)}"
        if not known:
            verdict = f"{sum(e['first'] != e['asked'] for e in group)} of {len(group)} asked another first"
        lines.append(f"  {agent:34} {verdict:29} | {_counted(e['answered'] for e in group)}")
    if not any(e["wanted"] for e in ends):
        lines += [
            "",
            "A fallback that went straight to the other model does not show here. To see it, say what you wanted:",
        ]
        lines.append('--expect "AGENT=MODEL" or --wanted ATTRIBUTE.')
        return "\n".join(lines)

    wants: dict[str, set[str]] = collections.defaultdict(set)
    for e in ends:
        if e["wanted"]:
            wants[e["wanted"]].add(e["agent"])
    for model, agents in wants.items():
        took = [c for c in answers if c["answered"] == model or c["answered"] in served.get(model, ())]
        others = sum(c["agent"] not in agents for c in took)
        if others and (only is None or only in agents):
            lines += ["", f"Who got the answers of {model}, wanted by {', '.join(sorted(agents))}?"]
            lines.append(f"  {others} of {len(took)} went to other agents: {_counted(c['agent'] for c in took)}")

        names = sorted(served.get(model, set()) - {model})
        if names and (only is None or only in agents):
            lines += ["", f"{model} answered under another name: {', '.join(names)}. Counted as the same model."]
            lines.append("  An alias, or a swap at the provider? Only you can tell.")

    compared = []
    for agent, group in by_agent.items():
        missed = [e for e in group if e["own"] is False]
        own = [e for e in group if e["own"]]
        if missed or any(e["flagged"] for e in own):
            compared.append(
                f"  {agent:34} flags {sum(e['flagged'] for e in missed)} of {len(missed)} by a stand-in, "
                f"and {sum(e['flagged'] for e in own)} of {len(own)} by the wanted model"
            )
    if compared:
        lines += ["", "Would comparing asked with answered have told you?", *compared]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Read the options, then the records or the project, and print the report."""
    ap = argparse.ArgumentParser(description="Which model really answered for each of your agents?")
    ap.add_argument("--recorded", action="store_true", help="use our real records of December 2026; no key, no network")
    ap.add_argument("--agent", help="show this agent only, for example Judge")
    ap.add_argument("--org", help="the slug in your Sentry address")
    ap.add_argument("--project", help="project slug or number")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--environment")
    ap.add_argument("--url", default="https://sentry.io", help="https://de.sentry.io for data kept in the EU")
    ap.add_argument("--wanted", metavar="ATTRIBUTE", help="the attribute of a model call that holds the wanted model")
    ap.add_argument("--expect", action="append", default=[], metavar="AGENT=MODEL", help="the model you wanted")
    ap.add_argument("--save", type=Path, metavar="FILE", help="keep the calls: names, times and counts, no texts")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # an agent may have a name that this terminal cannot show
    if any("=" not in e for e in a.expect):
        ap.error("--expect needs AGENT=MODEL")
    expect = dict(e.rsplit("=", 1) for e in a.expect)
    if a.recorded:
        runs = load()
    elif a.org and a.project and os.environ.get("SENTRY_AUTH_TOKEN"):
        params = {"statsPeriod": f"{a.days}d"} | ({"environment": a.environment} if a.environment else {})
        try:
            calls = fetch(a.url, a.org, a.project, a.wanted, **params)
        except (OSError, ValueError, KeyError) as e:
            print(f"Sentry gave no records: {e}", file=sys.stderr)
            return 1
        runs = [{"name": f"{a.project}, last {a.days} days", "calls": calls}]
    else:
        ap.error("use --recorded, or --org and --project with SENTRY_AUTH_TOKEN set")
    if a.save and any(r["calls"] for r in runs):
        save(a.save, [r for r in runs if r["calls"]])
    served = served_as([c for r in runs for c in r["calls"]])
    for run in runs:
        calls = run["calls"]
        print(f"== {run['name']}\n{report(calls, expect, served, a.agent) if calls else 'No model calls found.'}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
