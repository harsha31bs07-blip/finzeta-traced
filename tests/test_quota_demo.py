"""The finding, guarded through the trace: only the judge may spend the judge's daily quota."""

from pathlib import Path

from . import quota_demo


def test_the_judge_keeps_its_model_because_the_others_may_not_use_it(capsys):
    shared, reserved = quota_demo.main([]).values()
    assert shared["green"] == shared["verdicts"] == 15  # nothing looks wrong, and yet:
    assert shared["own"] < 15 and shared["taken"] > 0
    assert reserved == {"verdicts": 15, "green": 15, "own": 15, "taken": 0, "failed": 0}
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    assert capsys.readouterr().out in readme  # the README shows this very table
