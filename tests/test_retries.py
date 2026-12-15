"""Phase R: de-duplicated pytest feedback, the unchanged-failures line, stop when stuck."""

from __future__ import annotations

from swarm import pytestfeed
from swarm.config import Config
from swarm.guard import GuardReport
from swarm.runner import FAILED, build_feedback, run_task
from swarm.task import Task, find_tasks
from swarm.verify import StageResult
from tests.conftest import quiet

RUN = r"..\..\runs\t-1--e--20261215\iter-2\acceptance"
PYTEST = f"""..FFF.                                                       [100%]
================================== FAILURES ===================================
_______________________ test_unfriend_asks[erin] ________________________
{RUN}\\test_profile.py:37: in test_unfriend_asks
    assert res.errors == []
E   assert ['CB.el: cannot show a plain object (at /ui/page.js:103:16)'] == []
_______________________ test_unfriend_asks[dan] ________________________
{RUN}\\test_profile.py:37: in test_unfriend_asks
    assert res.errors == []
E   assert ['CB.el: cannot show a plain object (at /ui/page.js:110:4)'] == []
_______________________ test_title ________________________
{RUN}\\test_profile.py:50: in test_title
    assert title == "Profile"
E   AssertionError: assert 'Home' == 'Profile'
=========================== short test summary info ===========================
FAILED {RUN}\\test_profile.py::test_unfriend_asks[erin] - assert
FAILED {RUN}\\test_profile.py::test_unfriend_asks[dan] - assert
FAILED {RUN}\\test_profile.py::test_title - AssertionError
3 failed, 3 passed in 0.52s
"""


def test_dedupe_groups_failures_by_error_and_drops_run_paths() -> None:
    text = pytestfeed.dedupe(PYTEST)
    assert "3 failing test(s), 2 distinct error(s)" in text
    assert "error 1 of 2, 2 test(s): test_unfriend_asks[erin], test_unfriend_asks[dan]" in text
    assert "error 2 of 2, 1 test(s): test_title" in text
    assert text.count("cannot show a plain object") == 1  # one example per error
    assert "acceptance" not in text and "test_profile.py:37: in test_unfriend_asks" in text
    assert "short test summary info" not in text and text.endswith("3 failed, 3 passed in 0.52s")
    assert len(text) < len(PYTEST)


def test_dedupe_leaves_other_output_alone_and_marks_unchanged_failures() -> None:
    ruff = "src/a.py:1:1: F401 `os` imported but unused\nFound 1 error."
    assert pytestfeed.dedupe(ruff) == ruff
    same = pytestfeed.dedupe(PYTEST, same_as=2)
    assert "exactly the tests that failed in attempt 2" in same
    assert "test_unfriend_asks[erin], test_unfriend_asks[dan]" not in same
    assert "error 1 of 2, 2 test(s)\n" in same


def test_failed_tests_reads_the_summary() -> None:
    assert pytestfeed.failed_tests(PYTEST) == [
        "test_profile.py::test_title",
        "test_profile.py::test_unfriend_asks[dan]",
        "test_profile.py::test_unfriend_asks[erin]",
    ]
    assert pytestfeed.failed_tests("all good\n3 passed in 0.1s") == []


def test_feedback_uses_the_short_form() -> None:
    report = GuardReport(changes=[" M src/a.py"])
    acc = StageResult("hidden acceptance tests", False, 1, 0.5, PYTEST, detail="3/6 passed")
    text = build_feedback(report, [], acc, 6000, "full")
    assert "2 distinct error(s)" in text and "FAILED: hidden acceptance tests" in text
    again = build_feedback(report, [], acc, 6000, "full", same_failures_as=1)
    assert "exactly the tests that failed in attempt 1" in again


def _task(cfg: Config) -> Task:
    return find_tasks(cfg.target(None).tasks_dir, ["demo-001"])[0]


def test_a_run_that_repeats_its_diff_stops(cfg: Config) -> None:
    spec = cfg.engine("repeater")
    s = run_task(cfg, cfg.target(None), _task(cfg), spec, max_iterations=4, log=quiet)
    assert s.status == FAILED and s.iterations == 3
    assert s.error == "stuck: same diff 3 times"
    first, second, third = s.records
    assert first.failed_tests and first.failed_tests == third.failed_tests
    feedback = (cfg.runs_dir / s.run_id / "iter-2" / "feedback.md").read_text(encoding="utf-8")
    assert feedback.startswith("WARNING: attempt 2 produced exactly the same code")
    assert "exactly the tests that failed in attempt 1" in feedback
    assert not (cfg.runs_dir / s.run_id / "iter-4").exists()


def test_stop_when_stuck_zero_keeps_going(cfg: Config) -> None:
    cfg.settings.stop_when_stuck = 0
    spec = cfg.engine("repeater")
    s = run_task(cfg, cfg.target(None), _task(cfg), spec, max_iterations=4, log=quiet)
    assert s.status == FAILED and s.iterations == 4 and s.error is None
