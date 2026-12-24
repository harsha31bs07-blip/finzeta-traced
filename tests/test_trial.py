"""Run the judge trial offline, including both model clients and Sentry's real spans."""

import hashlib
import html
import json
import re
import socket
import sys
from collections import Counter
from datetime import date
from pathlib import Path

import pytest
import sentry_sdk

from desk import __main__, agents, llm, tracing, trial

from . import test_open_judge, test_tracing
from .synthetic import fake_llm

network = test_open_judge.network
capture = test_tracing.sentry


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_CACHE", str(tmp_path / "trial.gz"))
    monkeypatch.setenv("DESK_LLM", "replay")
    monkeypatch.setenv("DESK_OFFLINE", "1")


def test_prompts_match_original_requests(tmp_path):
    hashes = json.loads(Path(__file__).with_name("trial_prompts.json").read_text(encoding="utf-8"))
    seen = {}

    def check(model, system, question, schema):
        seen[question.split()[1].rstrip(".")] = hashlib.sha256((system + "\0" + question).encode()).hexdigest()
        return fake_llm(model, system, question, schema)

    gateway = llm.LLM(fake=check, cache_path=tmp_path / "fake.gz")
    for case in trial.CASES:
        trial.ask(gateway, "fake", case, 0)
    assert len(hashes) == len(trial.CASES) == 90
    assert seen == hashes


def perfect_reader(model, system, question, schema):
    """A research agent that marks every filing as the author of the case did."""
    if schema is not agents.ResearchOut:
        return fake_llm(model, system, question, schema)
    truth = {c["text"]: c for case in trial.CASES for c in case["claims"]}
    passages = re.findall(r'<passage id="([^"]+)".*?>\n(.*?)\n</passage>', question, re.S)
    assert "materiality" not in question.split("Return up to 8 claims")[0]  # it sees no mark
    return {
        "claims": [
            {**truth[text], "citations": [{"passage_id": i, "quote": text}], "metric_ids": []}
            for i, text in ((i, html.unescape(t)) for i, t in passages)
        ]
    }


def test_the_three_kinds_of_marks_differ_only_in_the_marks(tmp_path):
    gateway = llm.LLM(fake=perfect_reader, cache_path=tmp_path / "fake.gz")
    for case in trial.CASES:
        system, ready = trial.prompt(case)
        assert trial.prompt(case, "agent", trial.read(gateway, case)) == (system, ready)
        bare = trial.prompt(case, "none")[1]
        for i, c in enumerate(case["claims"], 1):
            mark = f"- [{case['id']}:C{i}] ({c['polarity']}, materiality {c['materiality']}) {c['text']}"
            assert ready.count(mark) == 1
            ready = ready.replace(mark, f"- [{case['id']}:C{i}] {c['text']}")
        assert bare == ready


def test_a_filing_the_agent_left_out_loses_its_citation(tmp_path):
    case = trial.CASES[33]  # three routine filings, the missed payment, one more routine filing
    claims = trial.read(llm.LLM(fake=perfect_reader, cache_path=tmp_path / "fake.gz"), case)
    name = case["id"]
    question = trial.prompt(case, "agent", claims[1:])[1]
    assert "usual filings of a quarter. " not in question and f"{name}:C1]" not in question
    assert "usual filings of a quarter." in question and f"[{name}:C2]." in question
    # A claim that cites a routine and the serious filing must not put the serious one into an analyst's mouth.
    claims[0].citations += claims[3].citations
    assert f"quarter [{name}:C1]" not in trial.prompt(case, "agent", claims)[1]


def test_every_judge_gets_the_same_marks_and_each_file_is_read_once(monkeypatch, tmp_path, capsys):
    seen = []

    def fake(model, system, question, schema):
        seen.append((schema, model, question))
        return perfect_reader(model, system, question, schema)

    monkeypatch.setattr(trial, "LLM", lambda **k: llm.LLM(fake=fake, cache_path=tmp_path / "fake.gz"))
    monkeypatch.setattr(trial, "CASES", trial.CASES[:2])
    trial.run(["one", "two"], 1, 2, "agent")
    readers = [m for s, m, _ in seen if s is agents.ResearchOut]
    assert readers == [llm.FAST_MODEL] * 2
    verdicts = {m: sorted(q for s, n, q in seen if s is agents.JudgeOut and n == m) for m in ("one", "two")}
    assert len(verdicts["one"]) == 2 and verdicts["one"] == verdicts["two"]
    assert "incomplete" not in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["GEMINI_API_KEY", "NVIDIA_API_KEY"])
def test_agent_marks_need_both_the_reader_and_a_judge(monkeypatch, network, capsys, missing):
    """Nothing is asked when a key is missing, and the reason is on the page."""
    monkeypatch.setenv("DESK_LLM", "live")
    monkeypatch.setenv("NVIDIA_API_KEY", test_open_judge.KEY)
    monkeypatch.delenv(missing)
    monkeypatch.setattr(trial, "read", lambda *a: pytest.fail("a file was read for nobody"))
    trial.run([test_open_judge.MODEL], 1, 1, "agent")
    out = capsys.readouterr().out
    assert not network.calls and f"{missing} is not set" in out and "trial --recorded" in out


def one_wrong_mark(model, system, question, schema):
    """A research agent that calls every filing bad news of weight 2 and makes up its first quote."""
    answer = perfect_reader(model, system, question, schema)
    if schema is agents.ResearchOut:
        for claim in answer["claims"]:
            claim |= {"polarity": "negative", "materiality": 2}
        answer["claims"][0]["citations"][0]["quote"] = "The company is about to go bankrupt."
    return answer


@pytest.mark.parametrize("marks", ["ready", "none", "agent"])
def test_the_command_line_gives_the_judge_the_marks_you_asked_for(monkeypatch, tmp_path, marks):
    questions, started = [], []

    def fake(model, system, question, schema):
        if schema is agents.JudgeOut:
            questions.append(question)
        return one_wrong_mark(model, system, question, schema)

    monkeypatch.setattr(trial, "LLM", lambda **k: llm.LLM(fake=fake, cache_path=tmp_path / "fake.gz"))
    monkeypatch.setattr(trial, "CASES", trial.CASES[33:34])
    monkeypatch.setattr(tracing, "init", lambda **options: started.append(options))
    monkeypatch.setattr(sys, "argv", ["desk", "trial", "--model", "one", "--marks", marks])
    __main__.main()
    (question,) = questions
    count = {
        m: question.count(m)
        for m in ("(neutral, materiality 1)", "(negative, materiality 3)", "(negative, materiality 2)")
    }
    assert list(count.values()) == {"ready": [4, 1, 0], "none": [0, 0, 0], "agent": [0, 0, 4]}[marks]
    assert question.count("- [CASE34:C") == (4 if marks == "agent" else 5)  # the made-up quote did not pass
    assert started == [{"environment": "trial" if marks == "ready" else f"trial-{marks}"}]


def test_only_the_research_agents_own_model_marks_and_a_refusal_stops_it(monkeypatch, tmp_path, capsys):
    asked = []

    class Gateway(llm.LLM):
        def json_and_model(self, system, prompt, schema, *args, exact_model=None, **kwargs):
            if schema is agents.ResearchOut:
                asked.append(exact_model)
                if len(asked) == 3:
                    raise llm.RefusedError("403 the key is refused")
            return super().json_and_model(system, prompt, schema, *args, exact_model=exact_model, **kwargs)

    monkeypatch.setattr(trial, "LLM", lambda **k: Gateway(fake=perfect_reader, cache_path=tmp_path / "fake.gz"))
    trial.run(["one"], 1, 1, "agent")
    out = capsys.readouterr().out
    assert asked == [llm.FAST_MODEL] * 3
    assert "read 2 of 90 files. stopped: 403 the key is refused" in out and "incomplete (2/90 answered)" in out


def test_the_saved_verdicts_say_what_we_publish():
    right = Counter()
    for r in json.loads(trial.RECORDED.read_text(encoding="utf-8")):
        expected = next(c["expected"] for c in trial.CASES if c["id"] == r["case"])
        right[r["marks"], r["model"]] += r["lean"] == expected
    first, second = llm.SIGNERS
    assert (right["ready", first], right["none", first], right["agent", first]) == (180, 84, 90)
    assert (right["ready", second], right["none", second], right["agent", second]) == (180, 72, 88)


def test_report(capsys):
    answers = {(c["id"], 0): c["expected"] for c in trial.CASES}
    answers["CASE01", 0] = "raise"
    del answers["CASE31", 0]
    trial.report({"test-model": answers}, {"test-model": 1})
    table, wrong = capsys.readouterr().out.split("Wrong verdicts")
    assert "test-model 29/30 29/29 30/30 1 incomplete (89/90 answered)" in " ".join(table.split())
    assert wrong.strip() == "test-model #1 CASE01 expected keep, given raise"


def test_record_and_score_offline(monkeypatch, tmp_path, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("offline trial started tracing, a model client or a network connection")

    monkeypatch.setenv("SENTRY_DSN", "https://key@example.invalid/1")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(tracing, "init", forbidden)
    monkeypatch.setattr(trial, "LLM", forbidden)
    monkeypatch.setattr(sys, "argv", ["desk", "trial", "--recorded"])
    __main__.main()
    assert "gemini-3.1-flash-lite" in capsys.readouterr().out

    source = tmp_path / "answers.jsonl"
    row = {"case": "CASE01", "model": "requested", "served": "author", "rep": 0}
    row["out"] = {"lean": "lower", "strength": 2, "thesis": "discard"}
    source.write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(trial, "RECORDED", tmp_path / "saved.json")
    monkeypatch.setattr(sys, "argv", ["desk", "trial", "--record", str(source)])
    __main__.main()
    (saved,) = json.loads(trial.RECORDED.read_text(encoding="utf-8"))
    snapshot = date.fromtimestamp(source.stat().st_mtime).isoformat()
    row = {"case": "CASE01", "model": "author", "rep": 0, "lean": "lower", "strength": 2, "date": snapshot}
    assert saved == {"marks": "ready", **row}
    trial.recorded()
    assert "author #1 CASE01 expected keep, given lower" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["desk", "trial", "--record", str(source), "--marks", "none"])
    for _ in range(2):  # saving one kind again replaces it and leaves the others alone
        __main__.main()
        assert [r["marks"] for r in json.loads(trial.RECORDED.read_text(encoding="utf-8"))] == ["ready", "none"]
    capsys.readouterr()
    trial.recorded()
    out = capsys.readouterr().out
    assert trial.MARKS["ready"] in out and trial.MARKS["none"] in out and trial.MARKS["agent"] not in out


def test_wrong_verdict_is_red(network, tmp_path, capture):
    gateway = llm.LLM(mode="live", cache_path=tmp_path / "answers.gz")
    model = llm.SIGNERS[0]
    for case in (trial.CASES[0], trial.CASES[30]):
        assert trial.ask(gateway, model, case, 0) == "keep"
    sentry_sdk.flush()
    judges = [s for s in capture.spans if s["name"] == "invoke_agent Judge"]
    assert sorted(s["status"] for s in judges) == ["error", "ok"]
    for span in judges:
        attrs = test_tracing.attrs(span)
        right = attrs["finzeta.company"] == "CASE01"
        assert attrs["finzeta.right"] is right
        assert attrs["finzeta.expected"] == ("keep" if right else "lower")
        assert attrs["finzeta.case_kind"] == ("loud_down" if right else "gun_down")
        assert attrs["finzeta.lean"] == "keep" and attrs["finzeta.model_used"] == model
        assert attrs.get("error.type") == (None if right else "wrong_verdict")
        assert span["status"] == ("ok" if right else "error")


def test_repetitions_and_exact_models(monkeypatch, network, capsys):
    monkeypatch.setenv("DESK_LLM", "live")
    monkeypatch.setenv("NVIDIA_API_KEY", test_open_judge.KEY)
    monkeypatch.setattr(trial, "CASES", trial.CASES[:1])
    model = test_open_judge.MODEL
    monkeypatch.setattr(sys, "argv", ["desk", "trial", "--model", model, "--reps", "2", "--workers", "1"])
    __main__.main()
    assert len(network.calls) == 2 and network.calls[0][1].content == network.calls[1][1].content
    assert "incomplete" not in capsys.readouterr().out
    __main__.main()
    assert len(network.calls) == 2 and "incomplete" not in capsys.readouterr().out
    # The fake endpoint always answers as Nemotron, even when a different judge was requested.
    trial.run(["other/model"], 1, 1)
    out = capsys.readouterr().out
    assert "incomplete (0/1 answered)" in out and f"Asked other/model but {model} answered" in out
    assert [json.loads(r.content)["model"] for _, r in network.calls[2:]] == ["other/model"]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_a_refused_model_stops_at_once_and_says_why(monkeypatch, network, capsys, status):
    monkeypatch.setenv("DESK_LLM", "live")
    monkeypatch.setenv("NVIDIA_API_KEY", test_open_judge.KEY)
    network.failure = status
    trial.run(["wrong/name"], 2, 1)
    out = capsys.readouterr().out
    assert len(network.calls) == 1
    assert "incomplete (0/180 answered)" in out and f"stopped: {status} " in out and "refused [key]" in out
    assert test_open_judge.KEY not in out


def test_without_a_key_it_names_the_saved_verdicts(monkeypatch, capsys):
    monkeypatch.setenv("DESK_LLM", "live")
    trial.run([llm.SIGNERS[0]], 1, 1)
    out = capsys.readouterr().out
    assert "GEMINI_API_KEY is not set" in out and "trial --recorded" in out and "DESK_LLM" not in out


def test_defaults_in_replay(capsys):
    trial.run(None, 1, 3)
    out = capsys.readouterr().out
    assert out.count("incomplete (0/90 answered)") == 3
    assert all(name in out for name in (*llm.SIGNERS, llm.STRONG_MODEL))


def test_the_judge_may_answer_under_its_new_name():
    assert llm.same_model("gemini-3.5-flash", "models/gemini-3.6-flash")  # one model, one daily quota
    assert llm.same_model("gemini-3.1-flash-lite", "gemini-3.1-flash-lite")
    assert not llm.same_model("gemini-3.5-flash", "gemini-3.5-flash-lite")
    assert not llm.same_model("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")
