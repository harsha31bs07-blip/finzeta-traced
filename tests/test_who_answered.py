"""The tool that asks a Sentry project who answered, and the real records that our post and README quote."""

import collections
import io
import json
import re
import urllib.error
import urllib.parse

import pytest

import who_answered as who

DAYS = ["before", "after", "after-final", "after-v3", "after-v4"]  # one judge, on Gemini
SMALL = {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}


@pytest.fixture(scope="module")
def runs():
    return {r["environment"]: r["calls"] for r in who.load()}


@pytest.fixture(scope="module")
def served(runs):
    return who.served_as([c for calls in runs.values() for c in calls])


def verdicts(calls, served):
    return [e for e in who.last_answers(calls, {}, served) if e["agent"] == "Judge"]


def call(agent="Judge", asked="big", answered="big", start=1.0, run="r1", status="ok", **more):
    row = {"trace": "t1", "run": run, "agent": agent, "start": start, "ms": 5, "status": status}
    return row | {"asked": asked, "answered": answered, "in": 1, "out": 1} | more


# ---------- the numbers of the post, from the real records ----------
def test_the_judge_signed_what_we_say_it_signed(runs, served):
    signed = [sum(e["own"] for e in verdicts(runs[day], served)) for day in DAYS]
    assert signed == [3, 15, 2, 13, 1]
    assert all(len(verdicts(runs[day], served)) == 15 for day in [*DAYS, "open-judge"])
    assert sum(e["own"] for e in verdicts(runs["open-judge"], served)) == 15


def test_the_other_agents_took_what_we_say_they_took(runs):
    took = [
        collections.Counter(
            c["agent"] for c in runs[day] if c["status"] == "ok" and c["answered"] == "gemini-3.6-flash"
        )
        for day in DAYS
    ]
    assert [t.total() - t["Judge"] for t in took] == [15, 0, 0, 0, 0]
    assert took[0].total() == 18
    assert took[0]["Forensic skeptic (investigation)"] == 8


def test_comparing_asked_with_answered_has_it_backwards(runs, served):
    signed = [e for day in DAYS for e in verdicts(runs[day], served)]
    stand_ins, own = [e for e in signed if not e["own"]], [e for e in signed if e["own"]]
    assert {e["answered"] for e in stand_ins} == SMALL
    assert (sum(e["flagged"] for e in stand_ins), len(stand_ins)) == (0, 41)
    assert (sum(e["flagged"] for e in own), len(own)) == (33, 34)
    tried = {(c["trace"], c["run"]) for day in DAYS for c in runs[day] if c["asked"] not in SMALL}
    assert sum((e["trace"], e["run"]) not in tried for e in stand_ins) == 18  # no call to the judge's model at all


def test_calls_and_tokens_of_december_20(runs):
    table = collections.defaultdict(lambda: [0, 0, 0])
    analysts = {"Fundamentals analyst", "Forensic skeptic", "Macro & momentum strategist"}
    for c in runs["after-v3"]:
        if c["status"] == "ok":
            row = table["Three analysts" if c["agent"] in analysts else c["agent"]]
            row[0], row[1], row[2] = row[0] + 1, row[1] + c["in"], row[2] + c["out"]
    assert table == {
        "Research agent": [15, 86605, 12406],
        "Forensic skeptic (investigation)": [99, 204955, 11016],
        "Three analysts": [90, 94781, 15389],
        "Judge": [15, 30605, 19420],
        "Explainer": [15, 10053, 2527],
    }


def test_the_records_hold_no_texts(runs):
    names = {*who.FIELDS, "wanted"}
    for calls in runs.values():
        for c in calls:
            assert set(c) == names
            assert re.fullmatch("[0-9a-f]{32}", c["trace"]) and re.fullmatch("[0-9a-f]{16}", c["run"])
            assert c["status"] in {"ok", "error"}
            assert all(re.fullmatch(r"[\w./-]+", c[k]) for k in ("asked", "answered", "wanted"))
    assert len({c["agent"] for calls in runs.values() for c in calls}) == 7


# ---------- the tool on any project ----------
def test_a_fallback_in_your_own_code_needs_the_wanted_model():
    calls = [call(asked="small", answered="small")]
    assert who.last_answers(calls, {}, who.served_as(calls))[0]["own"] is None
    assert "--expect" in who.report(calls, {}, who.served_as(calls))
    assert who.last_answers(calls, {"Judge": "big"}, who.served_as(calls))[0]["own"] is False
    noted = [call(asked="small", answered="small", wanted="big")]
    assert "the wanted model in 0 of 1" in who.report(noted, {}, who.served_as(noted))


def test_what_you_say_on_the_command_line_wins():
    calls = [call(asked="small", answered="small", wanted="small")]
    assert who.last_answers(calls, {"Judge": "big"}, who.served_as(calls))[0]["own"] is False


def test_an_alias_is_no_stand_in_and_the_last_answer_counts():
    calls = [
        call(answered="big-2026-12", run="r1"),
        call(answered="big-2026-12", run="r2", start=1.0),  # cut off, so the agent asked again
        call(asked="small", answered="small", run="r2", start=2.0),
        call(asked="small", answered="small", run="r3", start=3.0),
        call(run="r3", start=4.0, status="error"),  # a failed call signs nothing
    ]
    signed = who.last_answers(calls, {"Judge": "big"}, who.served_as(calls))
    assert {e["run"]: e["own"] for e in signed} == {"r1": True, "r2": False, "r3": False}


def test_without_a_wanted_model_only_a_fallback_after_a_failed_call_shows():
    calls = [
        call(run="r1", status="error", answered=None),
        call(run="r1", asked="small", answered="small", start=2.0),
        call(run="r2", asked="small", answered="small", start=3.0),  # went straight to the small model
    ]
    assert "1 of 2 asked another first" in who.report(calls, {}, who.served_as(calls))


def test_another_name_of_the_wanted_model_is_shown_not_hidden():
    calls = [call(answered="other-provider/big")]
    text = who.report(calls, {"Judge": "big"}, who.served_as(calls))
    assert "big answered under another name: other-provider/big" in text


def test_the_report_names_who_used_up_a_model():
    calls = [call(), call(agent="Search", run="r2", wanted="small"), call(agent="Search", run="r3", wanted="small")]
    text = who.report(calls, {"Judge": "big"}, who.served_as(calls))
    assert "2 of 3 went to other agents: Search 2, Judge 1" in text
    assert "Search" not in who.report(calls[:1], {"Judge": "big"}, {}, "Judge")


class FakeSentry:
    """Two pages in Sentry's own shape; numbers come as numbers or text, a refused call has no tokens."""

    def __init__(self, error=None, endless=False, nameless=False):
        self.urls, self.tokens, self.error, self.endless, self.nameless = [], [], error, endless, nameless

    def open(self, request, timeout):
        self.urls.append(request.full_url)
        self.tokens.append(request.get_header("Authorization"))
        if self.error:
            raise urllib.error.HTTPError(request.full_url, self.error, "no", {}, None)
        last = "cursor=" in request.full_url and not self.endless
        above = {"trace": "t", "id": "p", "span.op": "gen_ai.invoke_agent", "gen_ai.agent.name": "Judge"}
        row = {"trace": "t", "id": "2" if last else "1", "parent_span": "p", "span.op": "gen_ai.chat"}
        row["gen_ai.agent.name"] = None if last else "Judge"  # LangGraph and plain OpenAI calls carry no name
        row |= {"precise.start_ts": 1.5 if last else "2.5", "span.duration": 12.4, "span.status": "ok"}
        row |= {"gen_ai.request.model": "big", "gen_ai.response.model": "big", "my.wanted": "big"}
        row |= {"tags[gen_ai.usage.input_tokens,number]": 7.0, "gen_ai.input.messages": "a prompt"}
        if self.nameless:  # a call outside any agent, beside the judge, who wanted a smaller model
            above["gen_ai.agent.name"], row["my.wanted"] = None, "big" if last else "small"
        answer = io.BytesIO(json.dumps({"data": [above, row] if last else [row]}).encode())
        more = "false" if last else "true"
        answer.headers = {
            "Link": '<https://x>; rel="previous"; results="false"; cursor="0:0:1", '
            f'<https://x>; rel="next"; results="{more}"; cursor="0:100:0"'
        }
        return answer


@pytest.fixture
def sentry(monkeypatch):
    def start(**options):
        fake = FakeSentry(**options)
        monkeypatch.setenv("SENTRY_AUTH_TOKEN", "secret-token")
        monkeypatch.setattr(who.urllib.request, "build_opener", lambda handler: fake)
        return fake

    return start


def test_a_project_is_read_page_by_page_and_no_text_is_kept(sentry, tmp_path, capsys):
    fake, kept = sentry(), tmp_path / "calls.json"
    options = ["--org", "o", "--project", "web", "--wanted", "my.wanted", "--environment", "prod", "--save", str(kept)]
    assert who.main(options) == 0
    assert len(fake.urls) == 2 and set(fake.tokens) == {"Bearer secret-token"}
    asked = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.urls[0]).query)
    assert asked["query"][0].endswith(" project:web") and asked["environment"] == ["prod"]
    assert not any("messages" in f for f in asked["field"])
    assert "the wanted model in 1 of 1" in (printed := capsys.readouterr().out) and "secret-token" not in printed
    assert "a prompt" not in kept.read_text(encoding="utf-8")
    calls = who.load(kept)[0]["calls"]
    assert [c["agent"] for c in calls] == ["Judge", "Judge"]
    assert [(c["start"], c["ms"], c["in"], c["out"]) for c in calls] == [(1.5, 12, 7, None), (2.5, 12, 7, None)]


def test_calls_without_any_agent_name_are_no_crash(sentry, capsys):
    sentry(nameless=True)
    assert who.main(["--org", "o", "--project", "1", "--wanted", "my.wanted"]) == 0
    printed = capsys.readouterr().out
    assert "wanted by (no agent name)?" in printed
    assert "1 of 2 went to other agents" in printed and "None" not in printed


def test_a_busy_project_stops_at_a_limit_and_says_so(sentry, monkeypatch, capsys):
    monkeypatch.setattr(who, "PAGES", 20)
    fake = sentry(endless=True)
    assert who.main(["--org", "o", "--project", "1", "--expect", "Judge=big"]) == 0
    shown = capsys.readouterr()
    assert len(fake.urls) == 20 and "sort=-precise.start_ts" in fake.urls[0]  # so the newest ones are kept
    assert "1,000 records read" in shown.err and "Older ones are left out" in shown.err
    assert "the wanted model in 1 of 1" in shown.out


def test_a_name_the_terminal_cannot_show_is_no_crash(monkeypatch):
    screen = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(who.sys, "stdout", screen)
    monkeypatch.setattr(who, "load", lambda: [{"name": "x", "calls": [call(agent="\u88c1\u5224")]}])
    assert who.main(["--recorded"]) == 0
    screen.flush()
    assert b"??" in screen.buffer.getvalue()


def test_a_refusal_is_said_plainly_and_the_token_stays_out(sentry, capsys):
    sentry(error=401)
    assert who.main(["--org", "o", "--project", "1"]) == 1
    said = capsys.readouterr().err
    assert "401" in said and "secret-token" not in said


@pytest.mark.parametrize(
    "options", [["--org", "o/../x", "--project", "1"], ["--org", "o", "--project", "1", "--url", "http://sentry.io"]]
)
def test_the_token_goes_only_where_it_should(sentry, options):
    fake = sentry()
    assert who.main(options) == 1
    assert not fake.urls


def test_a_redirect_is_not_followed():
    assert who._NoRedirect().redirect_request(None, None, 302, "moved", {}, "https://elsewhere") is None


def test_the_command_without_a_key(capsys, monkeypatch):
    monkeypatch.delenv("SENTRY_AUTH_TOKEN", raising=False)
    assert who.main(["--recorded", "--agent", "Judge"]) == 0
    printed = capsys.readouterr().out
    assert "the wanted model in 3 of 15" in printed and "15 of 18 went to other agents" in printed
    assert "flags 0 of 12 by a stand-in, and 2 of 3 by the wanted model" in printed
    with pytest.raises(SystemExit):
        who.main(["--org", "o", "--project", "1"])
