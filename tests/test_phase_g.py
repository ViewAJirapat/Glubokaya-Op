"""Phase G: per-run Ollama log, `swarm clean --failed`, `swarm bench-table`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarm import bench, cli, dispatch, git
from swarm.config import Config, EngineSpec
from swarm.engines import log_since
from swarm.runner import FAILED, PASSED, run_task
from swarm.task import Task, find_tasks
from tests.conftest import quiet


def _task(cfg: Config) -> Task:
    return find_tasks(cfg.target(None).tasks_dir, ["demo-001"])[0]


def test_log_since_reads_the_new_part_and_its_end(tmp_path: Path) -> None:
    log = tmp_path / "server.log"
    assert log_since(None, 0) == "" and log_since(log, 0) == ""
    log.write_bytes(b"old\n")
    offset = log.stat().st_size
    with log.open("ab") as fh:
        fh.write(b"new one\nnew two\n")
    assert log_since(log, offset) == "new one\nnew two\n"
    assert log_since(log, offset, limit=8) == "new two\n"
    assert log_since(log, 10_000) == "old\nnew one\nnew two\n"  # rotated: all of it


def test_each_run_keeps_its_slice_of_the_ollama_log(cfg: Config, tmp_path: Path) -> None:
    log = tmp_path / "ollama.log"
    log.write_text("before the run\n", encoding="utf-8")
    cfg.settings.ollama_log = log
    spec = cfg.engine("talker")
    spec.env["FAKE_OLLAMA_LOG"] = str(log)
    s = run_task(cfg, cfg.target(None), _task(cfg), spec, max_iterations=1, log=quiet)
    assert s.status == PASSED, s.error
    kept = (cfg.runs_dir / s.run_id / "ollama.log").read_text(encoding="utf-8")
    assert "truncated = 1" in kept and "before the run" not in kept

    cfg.settings.ollama_log = None  # no server log configured: no file
    s = run_task(cfg, cfg.target(None), _task(cfg), cfg.engine("noop"), max_iterations=1, log=quiet)
    assert not (cfg.runs_dir / s.run_id / "ollama.log").exists()


def test_clean_failed_removes_failed_worktrees_and_branches_only(cfg: Config) -> None:
    target = cfg.target(None)
    failed = run_task(cfg, target, _task(cfg), cfg.engine("noop"), max_iterations=1, log=quiet)
    oracle = EngineSpec(name="oracle", kind="oracle")
    kept = run_task(cfg, target, _task(cfg), oracle, keep_worktree=True, log=quiet)
    assert failed.status == FAILED and failed.worktree and Path(failed.worktree).is_dir()
    assert kept.status == PASSED and kept.worktree and Path(kept.worktree).is_dir()

    lines: list[str] = []
    assert dispatch.clean_failed(cfg, target, lines.append) == 1
    assert not Path(failed.worktree).exists()
    assert failed.branch not in git.branches(target.repo, "agent")
    run_dir = cfg.runs_dir / failed.run_id
    assert (run_dir / "final.patch").is_file() and (run_dir / "iter-1" / "prompt.md").is_file()
    assert json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["worktree"] is None
    assert Path(kept.worktree).is_dir() and kept.branch in git.branches(target.repo, "agent")
    assert lines[-1] == "1 failed run(s) cleaned"
    assert dispatch.clean_failed(cfg, target, quiet) == 0  # nothing left to clean


def test_clean_failed_refuses_branches_too(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["-t", "demo", "clean", "--failed", "--branches"]) == 2
    assert "do not mix" in capsys.readouterr().err


def _bench(path: Path, engine: str, runs: list[tuple[str, str, int]], env: dict[str, str]) -> Path:
    data = {
        "engine": engine,
        "model": "m",
        "environment": env,
        "runs": [
            {"task_id": t, "status": st, "iterations": it, "seconds": 60.0} for t, st, it in runs
        ],
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_bench_table_is_the_markdown_engine_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    once = _bench(tmp_path / "a.json", "old", [("t1", PASSED, 2), ("t2", FAILED, 4)], {})
    three = _bench(
        tmp_path / "b.json",
        "new",
        [("t1", PASSED, 1), ("t1", PASSED, 2), ("t1", FAILED, 4), ("t3", PASSED, 1)],
        {"gpu": "GTX 1080 Ti", "OLLAMA_FLASH_ATTENTION": "1"},
    )
    text = bench.markdown([bench.load(once), bench.load(three)])
    head, rule, old, new = text.splitlines()
    assert head == "| Engine | t1 | t2 | t3 | Pass | Always | Time | Setup |"
    assert rule == "|---|---|---|---|---|---|---|---|"
    assert old == "| `old` | 1/1 (retry) | 0/1 | - | **1/2** | 1/2 | 2m00s | not recorded |"
    assert new == (
        "| `new` | 2/3 (1 first try) | - | 1/1 | **3/4** | 1/2 | 4m00s "
        "| gpu GTX 1080 Ti, OLLAMA_FLASH_ATTENTION 1 |"
    )
    assert cli.main(["bench-table", str(once), str(three)]) == 0
    assert capsys.readouterr().out.strip() == text
