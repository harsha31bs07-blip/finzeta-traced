"""docs/ is a public page made from Sentry's records. Its numbers must be those of the README.

It may carry nothing but models, times, tokens and ids.
"""

import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from desk.receipt import Chat

DOCS = Path(__file__).parent.parent / "docs"
JUDGE = {"gemini-3.5-flash", "gemini-3.6-flash"}
STAND_INS = {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}


@pytest.fixture(scope="module")
def runs():
    text = (DOCS / "signed.js").read_text(encoding="utf-8")
    data = json.loads(text.split("window.SIGNED = ", 1)[1].rstrip().removesuffix(";"))
    return {run["environment"]: run for run in data}


def signers(verdict):
    last = {c["signature"]: c["response_model"] for c in verdict["calls"] if c["status"] == "ok"}
    return [last[n] for n in sorted(last)]


@pytest.mark.parametrize(
    "environment, by_judge, failed, others",
    [
        ("before", 3, 38, 15),
        ("after", 15, 1, 0),
        ("after-final", 2, 22, 0),
        ("after-v3", 13, 3, 0),
        ("after-v4", 1, 13, 0),
    ],
)
def test_each_day_has_the_counts_of_the_readme(runs, environment, by_judge, failed, others):
    run = runs[environment]
    signed = [signers(v) for v in run["verdicts"]]
    assert len({v["company"] for v in run["verdicts"]}) == len(signed) == 15
    assert all(len(models) == 1 and set(models) <= JUDGE | STAND_INS for models in signed)
    assert sum(models[0] in JUDGE for models in signed) == by_judge
    calls = run["judge_model_calls"]
    assert Counter(c["ok"] for c in calls)[False] == failed
    assert sum(c["ok"] and c["agent"] != "Judge" for c in calls) == others
    assert sum(c["ok"] and c["agent"] == "Judge" for c in calls) == by_judge
    assert all(c["agent"] == "Judge" for c in calls) == (environment != "before")


def test_two_signers_disagree_only_on_maruti(runs):
    verdicts = runs["two-signatures"]["verdicts"]
    assert len(verdicts) == 15 and not runs["two-signatures"]["judge_model_calls"]
    assert all(signers(v) == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"] for v in verdicts)
    assert [(v["company"], v["leans"]) for v in verdicts if len(set(v["leans"])) > 1] == [("MARUTI", ["lower", "keep"])]


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_the_page_itself_counts_the_same(runs):
    """The page counts in JavaScript. Run that code, not a copy of it in Python."""
    subprocess.run(["node", "--check", str(DOCS / "page.js")], check=True)
    counting, drawing, _ = (DOCS / "page.js").read_text(encoding="utf-8").partition("function drawDays")
    assert drawing
    code = f"globalThis.window = {{ SIGNED: {json.dumps(list(runs.values()))} }};\n{counting}"
    code += "const names = (r) => r.verdicts.filter(byJudge).map((v) => v.name);"
    code += "console.log(JSON.stringify(RUNS.map((r) => [own(r), agreed(r), names(r)])));"
    out = subprocess.run(["node", "-"], input=code, capture_output=True, text=True, encoding="utf-8", check=True)
    days = json.loads(out.stdout)
    assert [day[0] for day in days] == [3, 15, 2, 13, 1, 0]
    assert days[0][2] == ["HDFC Bank", "ONGC", "Reliance"]
    assert days[5][1] == 14


def test_a_stand_in_record_without_a_try_follows_a_failure(runs):
    """The page says of these cards that earlier calls to the judge's model had failed."""
    for run in list(runs.values())[:5]:
        failed = [c["at"] for c in run["judge_model_calls"] if not c["ok"]]
        untried = [v for v in run["verdicts"] if not any(c["requested_model"] in JUDGE for c in v["calls"])]
        assert len(untried) == {"before": 10, "after-final": 6, "after-v4": 2}.get(run["environment"], 0)
        assert all(min(failed) < v["at"] for v in untried)


def test_wanted_and_answered_tell_who_signed(runs):
    """The page says so in one sentence. "Called" cannot tell: a stand-in answers under its own name."""
    for run in list(runs.values())[:5]:
        for v in run["verdicts"]:
            assert {c["judge_requested"] for c in v["calls"]} == {"gemini-3.5-flash"}
            last = [c for c in v["calls"] if c["status"] == "ok"][-1]
            if last["response_model"] != "gemini-3.6-flash":
                assert last["response_model"] == last["requested_model"]
                assert last["response_model"] in STAND_INS


def test_the_copy_holds_only_public_fields(runs):
    assert len(runs) == 6
    for run in runs.values():
        assert set(run) == {"day", "environment", "verdicts", "judge_model_calls"}
        assert all(set(c) == {"agent", "at", "ok"} for c in run["judge_model_calls"])
        for v in run["verdicts"]:
            assert set(v) == {"company", "name", "leans", "trace_id", "judge_span_id", "at", "calls"}
            assert re.fullmatch("[0-9a-f]{32}", v["trace_id"]) and re.fullmatch("[0-9a-f]{16}", v["judge_span_id"])
            assert set(v["leans"]) <= {"keep", "lower", "raise"}
            for call in v["calls"]:
                assert set(call) == set(Chat.model_fields)
                assert Chat.model_validate(call).timestamp.date().isoformat() == run["day"]


def test_the_page_loads_nothing_from_elsewhere():
    page, script = ((DOCS / name).read_text(encoding="utf-8") for name in ("index.html", "page.js"))
    assert "default-src 'none'" in page and "unsafe" not in page
    assert not re.search(r"""(?:src|<link[^>]*href)=["']https?:""", page)
    assert not re.search(r"innerHTML|fetch\(|https?:", script)
    assert all((DOCS / name).is_file() for name in re.findall(r'(?:src|href)="([\w.]+)"', page))
