"""docs/ is a public page made from Sentry's records. Its numbers must be those of the README.

It may carry no prompt and no answer text.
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
LATER = {"trace_id", "timestamp", "model", "lean"}  # the judge's answer, when it came back to this file
STAND_INS = {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}


@pytest.fixture(scope="module")
def runs():
    text = (DOCS / "signed.js").read_text(encoding="utf-8")
    data = json.loads(text.split("window.SIGNED = ", 1)[1].rstrip().removesuffix(";"))
    return {run["environment"]: run for run in data}


def signers(verdict):
    last = {c["signature"]: c["response_model"] for c in verdict["calls"] if c["status"] == "ok"}
    return [last[n] for n in sorted(last)]


def texts(value):
    """Every string in the data. The longest is an id: a prompt or an answer would stand out."""
    if isinstance(value, dict):
        value = list(value.values())
    return [t for v in value for t in texts(v)] if isinstance(value, list) else [value] * isinstance(value, str)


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


def test_failed_calls_carry_the_code_the_page_explains(runs):
    """ "Overloaded" and "ran out" on the page rest on these: 503 is unavailable, 429 is too many requests."""
    after = {}
    for name, run in runs.items():
        calls = run["judge_model_calls"]
        assert all(("code" in c) != c["ok"] for c in calls)
        came = max((c["at"] + c["took"] for c in calls if c["ok"]), default=0)  # the answer, not its call
        after[name] = [c["code"] for c in calls if c["at"] > came]
        # A record and the chart show the same failed calls of the judge.
        tried = [
            c["code"] for v in run["verdicts"] for c in v["calls"] if "code" in c and c["requested_model"] in JUDGE
        ]
        assert Counter(tried) == Counter(c["code"] for c in calls if c["agent"] == "Judge" and not c["ok"])
    assert Counter(c["code"] for c in runs["before"]["judge_model_calls"] if not c["ok"]) == {429: 31, 503: 5, None: 2}
    assert Counter(after["before"]) == {429: 25}
    late = [c["code"] for c in runs["after-final"]["judge_model_calls"] if not c["ok"]]
    assert Counter(late) == {503: 17, None: 4, 429: 1} and late[-1] == 429
    assert Counter(after["after-v4"]) == {503: 10, 504: 3}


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


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_the_page_counts_what_the_judge_said_later(runs):
    counting = (DOCS / "page.js").read_text(encoding="utf-8").partition("function drawDays")[0]

    def says(environment, answers):
        """The sentence of the page when the judge has given these answers, by company."""
        run = json.loads(json.dumps(runs[environment]))
        for v in run["verdicts"]:
            v.pop("later", None)
            if v["company"] in answers:
                v["later"] = {"lean": answers[v["company"]], "timestamp": "2026-12-25T20:00:00Z"}
        code = f"globalThis.window = {{ SIGNED: {json.dumps([run])} }};\n{counting}\nconsole.log(cameBack(RUNS[0]));"
        out = subprocess.run(["node", "-"], input=code, capture_output=True, text=True, encoding="utf-8", check=True)
        return out.stdout.strip()

    first = {v["company"]: v["leans"][0] for v in runs["before"]["verdicts"]}
    assert says("before", {}) == says("before", {"ONGC": "keep"}) == ""  # the control alone tells nothing
    text = says("before", first | {"ITC": "keep", "ONGC": "keep"})
    assert text.startswith("On 26 December the judge came back. It read all 12 files")  # the day in India
    assert "the same as the stand-in on 11, and something else on 1." in text
    assert text.endswith("about the 3 it had signed itself: the same on 2.")
    text = says("before", {"INFY": "keep", "LT": "keep"})
    assert "It read 2 of the 12 files" in text and text.endswith("the same as the stand-in on 2.")


def test_the_picture_of_sentry_is_the_run_of_the_replay():
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    assert page.count('"sentry-infy.png"') == 2 and "19 model calls, 4 errors" in page  # as the replay counts them
    assert (DOCS / "sentry-infy.png").read_bytes()[16:24] == (875).to_bytes(4, "big") + (1585).to_bytes(4, "big")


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
            assert all(
                c["response_model"] == "gemini-3.6-flash"
                for c in v["calls"]
                if c["status"] == "ok" and c["requested_model"] in JUDGE
            )
            last = [c for c in v["calls"] if c["status"] == "ok"][-1]
            if last["response_model"] != "gemini-3.6-flash":
                assert last["response_model"] == last["requested_model"]
                assert last["response_model"] in STAND_INS


def test_the_replay_is_the_run_behind_the_infosys_card(runs):
    """The page plays this run and says who got the judge's model and who signed."""
    run = json.loads(
        (DOCS / "run.js").read_text(encoding="utf-8").split("window.RUN = ", 1)[1].rstrip().removesuffix(";")
    )
    card = next(v for v in runs["before"]["verdicts"] if v["company"] == run["company"])
    assert (run["trace_id"], run["day"]) == (card["trace_id"], runs["before"]["day"])
    spans = run["spans"]
    assert (run["all_spans"], Counter(s["kind"] for s in spans)) == (101, {"agent": 9, "call": 19, "tool": 5})
    assert {key for s in spans for key in s} == {
        *("kind", "agent", "at", "seconds", "ok", "tool"),
        *("requested", "answered", "read", "wrote", "code"),
    }
    assert [s["code"] for s in spans if s["kind"] == "call" and not s["ok"]] == [503, 503, 429, 429]
    assert set(run) == {"company", "name", "day", "trace_id", "seconds", "all_spans", "spans"}
    assert all(len(text) <= 32 for text in texts(run))
    assert [s["at"] for s in spans] == sorted(s["at"] for s in spans)
    assert max(s["at"] + s["seconds"] for s in spans) <= run["seconds"] + 0.1
    judge = [s for s in spans if s["kind"] == "call" and s["agent"] == "Judge"]
    assert [(s["requested"], s["answered"], s["read"], s["wrote"]) for s in judge] == [
        (c["requested_model"], c["response_model"], c["input_tokens"], c["output_tokens"]) for c in card["calls"]
    ]
    borrowed = [s for s in spans if s["kind"] == "call" and s["agent"] != "Judge" and s["requested"] in JUDGE]
    assert Counter(s["ok"] for s in borrowed) == {True: 3, False: 3}
    assert all(s["agent"].startswith("Forensic skeptic") for s in borrowed)


def test_the_copy_holds_only_public_fields(runs):
    assert len(runs) == 6
    assert all(len(text) <= 32 for text in texts(list(runs.values())))
    for run in runs.values():
        assert set(run) == {"day", "environment", "verdicts", "judge_model_calls"}
        assert all(set(c) - {"code"} == {"agent", "at", "took", "ok"} for c in run["judge_model_calls"])
        for v in run["verdicts"]:
            assert set(v) - {"later"} == {"company", "name", "leans", "trace_id", "judge_span_id", "at", "calls"}
            assert set(v.get("later", LATER)) == LATER
            assert re.fullmatch("[0-9a-f]{32}", v["trace_id"]) and re.fullmatch("[0-9a-f]{16}", v["judge_span_id"])
            assert set(v["leans"]) <= {"keep", "lower", "raise"}
            for call in v["calls"]:
                assert set(call) - {"code"} == set(Chat.model_fields)
                assert ("code" in call) == (call["status"] != "ok")
                assert (
                    Chat.model_validate({k: v for k, v in call.items() if k != "code"}).timestamp.date().isoformat()
                    == run["day"]
                )


def test_the_page_loads_nothing_from_elsewhere():
    page = (DOCS / "index.html").read_text(encoding="utf-8")
    script = "".join((DOCS / name).read_text(encoding="utf-8") for name in ("page.js", "watch.js"))
    assert "default-src 'none'" in page and "unsafe" not in page
    assert not re.search(r"""(?:src|<link[^>]*href)=["']https?:""", page)
    assert not re.search(r"innerHTML|fetch\(|https?:", script)
    assert all((DOCS / name).is_file() for name in re.findall(r'(?:src|href)="([\w.]+)"', page))


def test_the_odds_of_ultratech_are_drawn_where_they_belong(runs):
    """52% by the price model and the judge, 48% by the stand-in: the two pins stand on a line from 46% to 54%."""
    page, style = ((DOCS / name).read_text(encoding="utf-8") for name in ("index.html", "page.css"))
    verdict = next(v for v in runs["before"]["verdicts"] if v["company"] == "ULTRACEMCO")
    assert (verdict["leans"], verdict["later"]["lean"]) == (["lower"], "keep")
    for who, percent, odds in (("standin", 48, 48.0), ("judge", 52, 51.8)):
        assert f'<span class="pin by-{who}"><span class="{who}"><b>{percent}%</b>' in page
        assert f".pin.by-{who} {{ --x: {(odds - 46) / 8 * 100:g}%; }}" in style


def test_the_signature_font_is_embedded_with_its_licence():
    style = (DOCS / "page.css").read_text(encoding="utf-8")
    assert style.count("@font-face") == 1 and "url(data:font/woff;base64," in style and "http" not in style
    assert "SIL Open Font License" in (DOCS / "Kalam-OFL.txt").read_text(encoding="utf-8")
