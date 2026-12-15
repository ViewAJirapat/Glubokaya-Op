"""Phase E: bench results per task, the bench file, and `swarm compare` (swarm/bench.py)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from swarm import bench, cli, dispatch
from swarm.config import Config, EngineSpec
from swarm.runner import FAILED, PASSED, RunSummary
from tests.conftest import quiet


def _run(task: str, status: str, iterations: int, seconds: float, sent: int | None = None):
    return RunSummary(
        f"{task}-{iterations}-{seconds}",
        task,
        "demo",
        "e",
        None,
        "agent/x",
        status=status,
        iterations=iterations,
        max_iterations=4,
        seconds=seconds,
        max_sent=sent,
    )


RUNS = [
    _run("a", PASSED, 1, 30, 4000),
    _run("a", PASSED, 2, 90, 5200),
    _run("a", FAILED, 4, 300),
    _run("b", PASSED, 1, 60),
    _run("b", PASSED, 1, 40),
    _run("b", PASSED, 3, 80),
]


def test_by_task_and_totals() -> None:
    a, b = bench.by_task(RUNS)
    assert (a.task_id, a.runs, a.passed, a.first_try) == ("a", 3, 2, 1)
    assert a.mean_seconds == 140 and a.mean_iterations_passed == 1.5 and a.max_sent == 5200
    assert (b.passed, b.first_try, b.mean_iterations_passed, b.max_sent) == (3, 2, 5 / 3, None)
    t = bench.totals([a, b])
    assert t == {
        "tasks": 2,
        "runs": 6,
        "passed": 5,
        "first_try": 3,
        "pass_rate": 0.833,
        "seconds": 600.0,
        "mean_iterations_passed": 1.6,
        "always_passed": 1,
    }
    never = bench.by_task([_run("c", FAILED, 4, 10)])
    assert never[0].mean_iterations_passed is None
    assert bench.totals(never)["mean_iterations_passed"] is None
    # the same groups from the dicts a bench file holds
    as_dicts = [
        {
            "task_id": r.task_id,
            "status": r.status,
            "iterations": r.iterations,
            "seconds": r.seconds,
            "max_sent": r.max_sent,
        }
        for r in RUNS
    ]
    assert bench.by_task(as_dicts) == [a, b]


def test_table_adds_the_task_section_only_when_tasks_repeat() -> None:
    table = dispatch.table(RUNS)
    assert "1ST TRY" in table and "MEAN TIME" in table
    row = next(line for line in table.splitlines() if line.startswith("a ") and "/3" in line)
    assert "2/3" in row and "1/3" in row and "2m20s" in row and row.endswith("1.5")
    assert "1/2 task(s) passed every run; 3/6 run(s) passed on the first try" in table
    single = dispatch.table([RUNS[0], RUNS[3]])
    assert "1ST TRY" not in single


def test_bench_file_has_tasks_totals_and_environment(cfg: Config) -> None:
    oracle = EngineSpec(name="oracle", kind="oracle")
    target = cfg.target(None)
    tasks = [t for t in dispatch.find_tasks(target.tasks_dir, []) if t.solution_patch][:1]
    summaries = dispatch.run_many(cfg, target, tasks, oracle, repeat=2, log=quiet)
    assert [s.status for s in summaries] == [PASSED, PASSED]
    path = dispatch.write_bench(cfg, oracle, summaries)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) >= {"engine", "created", "targets", "environment", "totals", "by_task", "runs"}
    assert data["targets"] == ["demo"] and len(data["runs"]) == 2
    [stats] = data["by_task"]
    assert stats["task_id"] == tasks[0].id and stats["runs"] == 2 and stats["passed"] == 2
    assert data["totals"]["always_passed"] == 1 and data["totals"]["pass_rate"] == 1.0
    env = data["environment"]
    assert set(env) >= {*bench.ENV_VARS, "num_ctx", "ollama_version", "gpu", "harness"}
    assert env["ollama_version"] is None  # not an Ollama engine
    assert env["harness"] and len(env["harness"]) == 10
    loaded = bench.load(path)
    assert loaded.engine == "oracle" and loaded.totals == data["totals"]


class _Version(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        body = json.dumps({"version": "9.9.9"}).encode()
        self.send_response(200 if self.path == "/api/version" else 404)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def test_environment_reads_the_ollama_version_and_the_engine_env(
    cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = HTTPServer(("127.0.0.1", 0), _Version)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("OLLAMA_FLASH_ATTENTION", "1")
        monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
        spec = EngineSpec(
            name="x",
            kind="aider",
            model="ollama_chat/qwen2.5-coder:14b",
            env={
                "OLLAMA_API_BASE": f"http://127.0.0.1:{server.server_port}",
                "OLLAMA_KV_CACHE_TYPE": "q8_0",
            },
            context_window=8192,
        )
        env = bench.environment(cfg, spec)
    finally:
        server.shutdown()
    assert env["ollama_version"] == "9.9.9" and env["num_ctx"] == 8192
    assert env["OLLAMA_FLASH_ATTENTION"] == "1" and env["OLLAMA_KV_CACHE_TYPE"] == "q8_0"
    down = EngineSpec(
        name="y", kind="aider", model="ollama_chat/m", env={"OLLAMA_API_BASE": "http://127.0.0.1:9"}
    )
    assert bench.environment(cfg, down)["ollama_version"] is None


def _file(path: Path, runs: list[RunSummary], engine: str, env: dict[str, object] | None) -> Path:
    data: dict[str, object] = {
        "engine": engine,
        "model": "m",
        "runs": [
            {
                "task_id": r.task_id,
                "status": r.status,
                "iterations": r.iterations,
                "seconds": r.seconds,
            }
            for r in runs
        ],
    }
    if env is not None:  # None: a file written before phase E
        data["environment"] = env
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_compare_marks_better_and_worse_tasks_and_the_environment(tmp_path: Path) -> None:
    old = _file(tmp_path / "old.json", RUNS, "before", None)
    later = [_run("a", PASSED, 1, 20)] * 3 + [_run("b", FAILED, 4, 99)] * 3
    later.append(_run("c", PASSED, 1, 5))
    new = _file(tmp_path / "new.json", later, "after", {"OLLAMA_FLASH_ATTENTION": "1"})
    text = bench.compare(bench.load(old), bench.load(new))
    rows = {line.split()[0]: line for line in text.splitlines() if line[:2] in {"a ", "b ", "c "}}
    assert rows["a"].endswith("+") and "2/3" in rows["a"] and "3/3" in rows["a"]
    assert rows["b"].endswith("-")
    assert rows["c"].endswith("(only in B)")
    assert "pass rate      A 5/6 (83%)   B 4/7 (57%)" in text
    assert "always passed  A 1/2 task(s)   B 2/3 task(s)" in text
    assert "OLLAMA_FLASH_ATTENTION: A None   B '1'" in text
    same = bench.compare(bench.load(old), bench.load(old))
    assert "+" not in same.split("pass rate")[0].split("TASK")[1]
    assert "written before phase E" in same


def test_compare_on_the_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a = _file(tmp_path / "a.json", RUNS, "x", {"gpu": "A"})
    b = _file(tmp_path / "b.json", RUNS, "x", {"gpu": "A"})
    assert cli.main(["compare", str(a), str(b)]) == 0
    assert "same environment" in capsys.readouterr().out
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    assert cli.main(["compare", str(a), str(tmp_path / "bad.json")]) == 2
    assert "not a bench file" in capsys.readouterr().err


def test_times_round_before_splitting_minutes() -> None:
    assert [dispatch._fmt_seconds(s) for s in (119.6, 89.4, 89.6, 64)] == [
        "2m00s",
        "89s",
        "1m30s",
        "64s",
    ]
    assert bench._secs(119.6) == "2m00s" and bench._secs(None) == "-"
