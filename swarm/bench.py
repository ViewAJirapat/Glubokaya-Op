"""Bench results per task, the bench file, and `swarm compare` (PLAN.md phase E).

One bench run is noisy: the 14B passes a task on the second try one day and fails it the
next. `swarm bench -r 3` repeats every task; this module groups the runs by task (passed,
first-try passes, mean time, mean iterations when passed), writes them with the totals and
the environment that produced them (GPU, Ollama version, flash attention, KV cache type,
context window), and compares two bench files task by task. Files written before phase E
(runs only) are read too: their groups are computed from the runs.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from swarm import git
from swarm.config import Config, EngineSpec
from swarm.engines import ollama_base
from swarm.runner import PASSED, RunSummary
from swarm.util import run_cmd

ENV_VARS = ("OLLAMA_FLASH_ATTENTION", "OLLAMA_KV_CACHE_TYPE", "OLLAMA_LLM_LIBRARY")


@dataclass
class TaskStats:
    task_id: str
    runs: int
    passed: int
    first_try: int  # passed on iteration 1
    mean_seconds: float
    mean_iterations_passed: float | None  # None when no run passed
    max_sent: int | None = None  # the largest LLM call over the task's runs

    @property
    def pass_rate(self) -> float:
        return self.passed / self.runs if self.runs else 0.0


def _get(run: RunSummary | dict[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(run, dict):
        return run.get(key, default)
    return getattr(run, key, default)


def by_task(runs: list[RunSummary] | list[dict[str, Any]]) -> list[TaskStats]:
    """The runs grouped by task id, in the order the tasks first appear."""
    groups: dict[str, list[Any]] = {}
    for r in runs:
        groups.setdefault(str(_get(r, "task_id")), []).append(r)
    out: list[TaskStats] = []
    for task_id, rs in groups.items():
        passed = [r for r in rs if _get(r, "status") == PASSED]
        sent = [s for r in rs if (s := _get(r, "max_sent")) is not None]
        out.append(
            TaskStats(
                task_id=task_id,
                runs=len(rs),
                passed=len(passed),
                first_try=sum(_get(r, "iterations", 0) == 1 for r in passed),
                mean_seconds=sum(float(_get(r, "seconds", 0.0)) for r in rs) / len(rs),
                mean_iterations_passed=(
                    sum(int(_get(r, "iterations", 0)) for r in passed) / len(passed)
                    if passed
                    else None
                ),
                max_sent=max(sent) if sent else None,
            )
        )
    return out


def totals(stats: list[TaskStats]) -> dict[str, Any]:
    runs = sum(s.runs for s in stats)
    passed = sum(s.passed for s in stats)
    iterations = sum(
        s.mean_iterations_passed * s.passed for s in stats if s.mean_iterations_passed is not None
    )
    return {
        "tasks": len(stats),
        "runs": runs,
        "passed": passed,
        "first_try": sum(s.first_try for s in stats),
        "pass_rate": round(passed / runs, 3) if runs else 0.0,
        "seconds": round(sum(s.mean_seconds * s.runs for s in stats), 1),
        "mean_iterations_passed": round(iterations / passed, 2) if passed else None,
        # tasks that passed every run: the number that says "this engine can be trusted here"
        "always_passed": sum(s.passed == s.runs for s in stats),
    }


def _ollama_version(spec: EngineSpec, timeout: float = 2.0) -> str | None:
    base = ollama_base(spec)
    if base is None:
        return None
    try:
        with urllib.request.urlopen(f"{base}/api/version", timeout=timeout) as reply:
            version = json.loads(reply.read().decode("utf-8")).get("version")
    except (OSError, ValueError):
        return None
    return str(version) if version else None


def _gpu(root: Path) -> str | None:
    try:
        res = run_cmd(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            root,
            timeout=10,
        )
    except OSError:
        return None
    text = res.output.strip()
    return text.splitlines()[0] if res.ok and text else None


def environment(cfg: Config, spec: EngineSpec) -> dict[str, Any]:
    """What produced the numbers. The OLLAMA_* values are the ones the harness sees (its own
    environment, then the engine's `env`); a server started in another window may have its
    own, so they record intent. The Ollama version, GPU and harness commit are facts."""
    env: dict[str, Any] = {k: spec.env.get(k, os.environ.get(k)) for k in ENV_VARS}
    try:
        harness: str | None = git.rev_parse(cfg.root, "HEAD")[:10]
    except git.GitError:
        harness = None
    env.update(
        num_ctx=spec.context_window,
        ollama_version=_ollama_version(spec),
        gpu=_gpu(cfg.root),
        harness=harness,
    )
    return env


def write(
    cfg: Config,
    spec: EngineSpec,
    summaries: list[RunSummary],
    gpu_peak: dict[str, Any] | None = None,
) -> Path:
    stamp = datetime.now()
    path = cfg.runs_dir / f"bench-{spec.name}-{stamp:%Y%m%d-%H%M%S}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    stats = by_task(summaries)
    data = {
        "engine": spec.name,
        "model": spec.model,
        "created": stamp.isoformat(timespec="seconds"),
        "targets": sorted({s.target for s in summaries}),
        "environment": environment(cfg, spec),
        "gpu_peak": gpu_peak,
        "totals": totals(stats),
        "by_task": [asdict(s) for s in stats],
        "runs": [{k: v for k, v in asdict(s).items() if k != "records"} for s in summaries],
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


@dataclass
class Bench:
    path: Path
    engine: str
    model: str | None
    environment: dict[str, Any]
    stats: list[TaskStats]
    gpu_peak: dict[str, Any] | None = None

    @property
    def totals(self) -> dict[str, Any]:
        return totals(self.stats)


class BenchError(Exception):
    pass


def load(path: Path) -> Bench:
    """A bench file, old or new. The groups are recomputed from the runs, so a file written
    before phase E reads the same way as a new one (it just has no environment)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BenchError(f"cannot read bench file {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("runs"), list):
        raise BenchError(f"{path} is not a bench file (no 'runs' list)")
    return Bench(
        path=path,
        engine=str(data.get("engine", "?")),
        model=data.get("model"),
        environment=dict(data.get("environment") or {}),
        stats=by_task(data["runs"]),
        gpu_peak=data.get("gpu_peak") or None,
    )


def _ratio(n: int, d: int) -> str:
    return f"{n}/{d}"


def _secs(sec: float | None) -> str:
    if sec is None:
        return "-"
    whole = round(sec)  # round first: 119.6 s is 2m00s, not 1m60s
    return f"{whole}s" if whole < 90 else f"{whole // 60}m{whole % 60:02d}s"


def _iters(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _cells(s: TaskStats | None) -> tuple[str, str, str, str]:
    if s is None:
        return "-", "-", "-", "-"
    return (
        _ratio(s.passed, s.runs),
        _ratio(s.first_try, s.runs),
        _secs(s.mean_seconds),
        _iters(s.mean_iterations_passed),
    )


def markdown(benches: list[Bench]) -> str:
    """The engine table as Markdown, one row per bench file: per task `passed/runs` (with
    the first-try count when runs repeat), the pass total, the total time, and the
    environment that matters for the GPU. Paste it into README/HANDOVER instead of typing
    the numbers."""
    ids: list[str] = []
    for b in benches:
        ids += [s.task_id for s in b.stats if s.task_id not in ids]
    head = ["Engine", *ids, "Pass", "Always", "Time", "Setup"]
    rows = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for b in benches:
        by = {s.task_id: s for s in b.stats}
        cells = [f"`{b.engine}`"]
        for t in ids:
            s = by.get(t)
            if s is None:
                cells.append("-")
                continue
            cell = f"{s.passed}/{s.runs}"
            if s.runs > 1:
                cell += f" ({s.first_try} first try)"
            elif s.passed and s.first_try == 0:
                cell += " (retry)"
            cells.append(cell)
        tot = b.totals
        env = b.environment
        setup = ", ".join(
            f"{k} {env[k]}"
            for k in ("gpu", "ollama_version", "OLLAMA_FLASH_ATTENTION", "OLLAMA_KV_CACHE_TYPE")
            if env.get(k)
        )
        peak = b.gpu_peak or {}
        if peak.get("gpu_temp") is not None:
            heat = f"peak core {peak['gpu_temp']:.0f} C"
            if peak.get("thermal_slowdown"):
                heat += " (thermal slowdown)"
            setup = f"{setup}, {heat}" if setup else heat
        cells += [
            f"**{tot['passed']}/{tot['runs']}**",
            f"{tot['always_passed']}/{tot['tasks']}",
            _secs(tot["seconds"]),
            setup or "not recorded",
        ]
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def compare(a: Bench, b: Bench) -> str:
    """Task by task, A then B: passed/runs, first-try/runs, mean time, mean iterations when
    passed; `+` where B's pass rate is higher, `-` where it is lower; then the totals and
    every environment value that differs."""
    sa = {s.task_id: s for s in a.stats}
    sb = {s.task_id: s for s in b.stats}
    ids = list(sa) + [t for t in sb if t not in sa]
    width = max([len("TASK")] + [len(t) for t in ids])
    rows = [
        f"A = {a.engine} ({a.model or '-'})  {a.path.name}",
        f"B = {b.engine} ({b.model or '-'})  {b.path.name}",
        "",
        f"{'TASK':<{width}}  {'PASSED A':>8} {'B':>5}   {'1ST A':>5} {'B':>5}   "
        f"{'TIME A':>7} {'B':>7}   {'ITER A':>6} {'B':>4}",
    ]
    for t in ids:
        x, y = sa.get(t), sb.get(t)
        pa, fa, ta, ia = _cells(x)
        pb, fb, tb, ib = _cells(y)
        if x is None or y is None:
            mark = "  (only in A)" if y is None else "  (only in B)"
        elif y.pass_rate != x.pass_rate:
            mark = "  +" if y.pass_rate > x.pass_rate else "  -"
        else:
            mark = ""
        rows.append(
            f"{t:<{width}}  {pa:>8} {pb:>5}   {fa:>5} {fb:>5}   {ta:>7} {tb:>7}   "
            f"{ia:>6} {ib:>4}{mark}"
        )
    xa, xb = a.totals, b.totals
    rows += [
        "",
        f"{'pass rate':<14} A {xa['passed']}/{xa['runs']} ({100 * xa['pass_rate']:.0f}%)"
        f"   B {xb['passed']}/{xb['runs']} ({100 * xb['pass_rate']:.0f}%)",
        f"{'always passed':<14} A {xa['always_passed']}/{xa['tasks']} task(s)"
        f"   B {xb['always_passed']}/{xb['tasks']} task(s)",
        f"{'first try':<14} A {xa['first_try']}/{xa['runs']}   B {xb['first_try']}/{xb['runs']}",
        f"{'total time':<14} A {_secs(xa['seconds'])}   B {_secs(xb['seconds'])}",
    ]
    keys = sorted(set(a.environment) | set(b.environment))
    if not keys:
        rows.append("\nno environment recorded in either file (written before phase E)")
        return "\n".join(rows)
    diff = [k for k in keys if a.environment.get(k) != b.environment.get(k)]
    if diff:
        rows += ["", "environment that differs:"]
        rows += [f"  {k}: A {a.environment.get(k)!r}   B {b.environment.get(k)!r}" for k in diff]
    else:
        rows.append("\nsame environment")
    return "\n".join(rows)
