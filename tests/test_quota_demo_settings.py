"""The quota demo's choices, each one stated in the README: the timing, the refusals and the fixed models."""

import sys
from pathlib import Path

import pytest

from . import quota_demo

README = " ".join((Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8").split())
SHARED = {"verdicts": 15, "green": 15, "own": 5, "taken": 10, "failed": 7}  # the first column of the README's table


@pytest.mark.parametrize(("workers", "lite", "judge", "own"), [(2, 4, 60, 15), (8, 2, 20, 0)])
def test_the_count_depends_on_the_workers_and_the_call_times(monkeypatch, workers, lite, judge, own):
    monkeypatch.setattr(quota_demo, "WORKERS", workers)
    monkeypatch.setattr(quota_demo, "LITE_SECONDS", float(lite))
    monkeypatch.setattr(quota_demo, "OWN_SECONDS", float(judge))
    counts = quota_demo.simulate("demo-shared")
    assert counts["green"] == counts["verdicts"] == 15 and counts["own"] == own
    assert f"{workers} workers and calls of {lite} s and {judge} s" in README and f"for {own} of the 15" in README


def test_the_demo_ignores_settings_that_change_the_models_or_the_pace(monkeypatch):
    other = {"FAST_MODEL": "gemini-3.1-flash-lite", "STRONG_MODEL": "gemini-3.6-flash", "STRONG_RPM": 60.0}
    # the desk reads these once, when it is imported, and each module keeps its own copy
    for name, module in list(sys.modules.items()):
        if name.startswith("desk."):
            for setting, value in other.items():
                if hasattr(module, setting):
                    monkeypatch.setattr(module, setting, value)
    monkeypatch.setenv("DESK_RPM", "60")
    assert quota_demo.simulate("demo-shared") == SHARED


def test_the_finding_holds_if_a_refusal_for_the_minute_limit_does_not_use_the_day(monkeypatch):
    monkeypatch.setattr(quota_demo, "REFUSED_COUNT", False)
    counts = quota_demo.simulate("demo-shared")
    assert counts["green"] == counts["verdicts"] == 15 and counts["own"] < 15 and counts["taken"] > 0
    assert f"for {counts['own']} of the 15 verdicts instead of {SHARED['own']}" in README
    assert f"{counts['taken']} answers instead of {SHARED['taken']}" in README
