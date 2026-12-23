"""Run the judge trial offline, including both model clients and Sentry's real spans."""

import hashlib
import json
import socket
import sys
from datetime import date
from pathlib import Path

import pytest
import sentry_sdk

from desk import __main__, llm, tracing, trial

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


def test_report(capsys):
    answers = {(c["id"], 0): c["expected"] for c in trial.CASES}
    answers["CASE01", 0] = "raise"
    del answers["CASE31", 0]
    trial.report({"test-model": answers}, {"test-model": 1})
    table, wrong = capsys.readouterr().out.split("Wrong verdicts")
    assert "test-model 29/30 29/30 30/30 1 incomplete (89/90 answered)" in " ".join(table.split())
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
    assert saved == {"case": "CASE01", "model": "author", "rep": 0, "lean": "lower", "strength": 2, "date": snapshot}
    trial.recorded()
    assert "author #1 CASE01 expected keep, given lower" in capsys.readouterr().out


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
