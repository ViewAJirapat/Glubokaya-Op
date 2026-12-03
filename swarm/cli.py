"""swarm: closed-loop coding-agent harness.

swarm demo-init               create the demo target repo (work/demo_repo)
swarm lint [TASK...]          check task prompts for the mistakes that cost a failed run
swarm validate                every task: base green, hidden tests red, reference solution passes
swarm run TASK [TASK...]      run tasks through an engine, one worktree each
swarm bench                   run all tasks, print a pass-rate table, save JSON
swarm compare A.json B.json   two bench files task by task (pass rate, first try, time)
swarm bench-table FILE...     bench files as the Markdown engine table (README, HANDOVER)
swarm integrate               merge passing agent branches and re-run every gate
swarm archlint [PATH]         check a checkout against the target's architecture rules
swarm docker-build            build the image for targets with sandbox = "docker"
swarm studio [PROJECT]        desktop app: describe an app in a chat; the chief plans it and
                              the harness builds it, with live logs, diffs and a preview
swarm mcp                     MCP server on stdio: Claude Code, Claude Desktop or Antigravity
                              as the chief (plan, write tasks, run, read results; never edit)
swarm gpu-watch               GPU peaks (temperature, power, thermal slowdown) until Ctrl+C
swarm runs | tasks | clean
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from swarm import archlint, bench, dispatch, gpumon, sandbox, tasklint
from swarm import config as config_mod
from swarm.config import SANDBOX_KINDS, Config, EngineSpec, Target
from swarm.engines import EngineError
from swarm.runner import PASSED
from swarm.sandbox import SandboxError
from swarm.task import Task, TaskError, find_tasks

_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def _config_path(arg: str | None) -> Path:
    if arg:
        return Path(arg)
    if env := os.environ.get("SWARM_CONFIG"):
        return Path(env)
    local = Path.cwd() / "swarm.toml"
    return local if local.exists() else Path(__file__).resolve().parent.parent / "swarm.toml"


def _add_run_opts(p: argparse.ArgumentParser, *, engine: bool = True) -> None:
    p.add_argument("tasks", nargs="*", help="task ids or unique prefixes (default: all)")
    if engine:
        p.add_argument("-e", "--engine", help="engine name from swarm.toml")
    p.add_argument("-n", "--max-iterations", type=int)
    p.add_argument(
        "-j",
        "--parallel",
        type=int,
        default=1,
        help="concurrent tasks (keep 1 for a single local GPU)",
    )
    p.add_argument("--keep", action="store_true", help="keep the worktree even on success")
    p.add_argument(
        "--no-budget-check",
        action="store_true",
        help="send the prompt even when it cannot fit the engine's context_window",
    )
    p.add_argument("--no-lint", action="store_true", help="start even when `swarm lint` errors")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="swarm", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("-c", "--config", help="path to swarm.toml")
    ap.add_argument("-t", "--target", help="target name from swarm.toml")
    ap.add_argument(
        "--sandbox", choices=SANDBOX_KINDS, help="override the target's sandbox setting"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("demo-init", help="create the demo target repo from its template")
    p.add_argument("--force", action="store_true", help="delete and recreate it")

    p = sub.add_parser("run", help="run tasks through an engine")
    _add_run_opts(p)
    p.add_argument("--push", action="store_true", help="push passing branches to origin")
    p.add_argument("--pr", action="store_true", help="with --push: open a PR via gh")

    p = sub.add_parser("bench", help="run tasks and report pass rate")
    _add_run_opts(p)
    p.add_argument("-r", "--repeat", type=int, default=1, help="runs per task")

    p = sub.add_parser("compare", help="compare two bench files (runs/bench-*.json)")
    p.add_argument("a", help="the earlier bench file (A)")
    p.add_argument("b", help="the later bench file (B)")

    p = sub.add_parser("bench-table", help="bench files as a Markdown engine table")
    p.add_argument("files", nargs="+", help="runs/bench-*.json, one row each")

    p = sub.add_parser("validate", help="check tasks with their reference solutions")
    _add_run_opts(p, engine=False)

    p = sub.add_parser("integrate", help="merge passing agent branches and re-verify")
    p.add_argument("branches", nargs="*", help="default: newest passing branch per task")

    p = sub.add_parser("clean", help="remove worktrees (and optionally agent branches)")
    p.add_argument("--branches", action="store_true", help="also delete agent/* integration/*")
    p.add_argument(
        "--failed",
        action="store_true",
        help="only failed/errored runs: their worktrees and agent branches (run folders stay)",
    )

    p = sub.add_parser("archlint", help="check import rules ([targets.*.architecture])")
    p.add_argument("path", nargs="?", help="checkout to check (default: the target repo)")
    p.add_argument("--json", action="store_true", help="machine-readable output")

    p = sub.add_parser("studio", help="open Swarm Studio (chat -> plan -> build -> preview)")
    p.add_argument("project", nargs="?", default="todo", help="project name (default: todo)")
    p.add_argument("-e", "--engine", help="worker engine (default: [studio] engine)")
    p.add_argument("--port", type=int, default=0, help="studio port (default: any free one)")
    p.add_argument(
        "--window",
        choices=["auto", "webview", "edge", "browser", "none"],
        default="auto",
        help="desktop window (auto: pywebview if installed, else Edge app mode)",
    )
    p.add_argument(
        "--plan-file",
        help="skip the chief model: every draft is this plan JSON (try the studio without a GPU)",
    )
    p.add_argument(
        "--chief", help="planner: a [chiefs.*] name from swarm.toml (default [studio] chief)"
    )

    sub.add_parser("mcp", help="serve the harness to an MCP client on stdio (see README, MCP)")

    p = sub.add_parser("gpu-watch", help="GPU peaks while anything uses the GPU (Ctrl+C ends)")
    p.add_argument("--seconds", type=float, help="stop after this long (default: Ctrl+C)")

    sub.add_parser("docker-build", help="build the sandbox image (docker/Dockerfile)")
    sub.add_parser("tasks", help="list tasks")
    p = sub.add_parser("lint", help="check task prompts (see swarm/tasklint.py)")
    p.add_argument("tasks", nargs="*", help="task ids or unique prefixes (default: all)")
    p = sub.add_parser("runs", help="list recent runs")
    p.add_argument("--last", type=int, default=20)
    return ap


def _lint(cfg: Config, target: Target, tasks: list[Task], abort: bool) -> bool:
    """Print the lint findings; False when there are errors and `abort` is set."""
    findings = tasklint.lint(tasks, target, cfg.lint)
    if findings:
        log(tasklint.report(findings, len(tasks)))
    bad = tasklint.errors(findings)
    if bad and abort:
        log(f"not starting: {len(bad)} lint error(s) (fix the task, or --no-lint)")
        return False
    return True


def _run_like(cfg: Config, args: argparse.Namespace, spec: EngineSpec) -> int:
    target = cfg.target(args.target)
    tasks = find_tasks(target.tasks_dir, args.tasks)
    if not _lint(cfg, target, tasks, abort=not args.no_lint):
        return 2
    log(f"target {target.name} | engine {spec.label} | {len(tasks)} task(s)")
    monitor = None
    if cfg.settings.gpu_monitor and spec.kind != "oracle":
        csv = cfg.runs_dir / f"gpu-{datetime.now():%Y%m%d-%H%M%S}.csv"
        monitor = gpumon.Monitor(csv).start()
    try:
        summaries = dispatch.run_many(
            cfg,
            target,
            tasks,
            spec,
            parallel=args.parallel,
            repeat=getattr(args, "repeat", 1),
            log=log,
            max_iterations=args.max_iterations,
            keep_worktree=args.keep,
            push=getattr(args, "push", False),
            pr=getattr(args, "pr", False),
            budget_check=not args.no_budget_check,
        )
    finally:
        peak = monitor.stop() if monitor is not None else None
    log("\n" + dispatch.table(summaries))
    if peak is not None and monitor is not None:
        log(f"{peak.text()}\nGPU samples: {monitor.csv_path}")
    if args.cmd == "bench":
        gpu = peak.as_dict() if peak is not None else None
        log(f"saved {dispatch.write_bench(cfg, spec, summaries, gpu)}")
    return 0 if all(s.status == PASSED for s in summaries) else 1


def _gpu_watch(cfg: Config, seconds: float | None) -> int:
    csv = cfg.runs_dir / f"gpu-watch-{datetime.now():%Y%m%d-%H%M%S}.csv"
    monitor = gpumon.Monitor(csv).start()
    if not monitor.running:
        log("no nvidia-smi: nothing to watch")
        return 2
    log(f"watching the GPU every {gpumon.INTERVAL_MS / 1000:.0f}s; Ctrl+C to stop ({csv})")
    try:
        end = None if seconds is None else time.monotonic() + seconds
        while end is None or time.monotonic() < end:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    peak = monitor.stop()
    log(peak.text() if peak is not None else "GPU peak: no samples")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config_mod.load(_config_path(args.config))
        target = cfg.target(args.target)
        if args.sandbox:
            target.sandbox = args.sandbox
        match args.cmd:
            case "demo-init":
                if target.template is None:
                    raise config_mod.ConfigError(f"target {target.name} has no 'template'")
                dispatch.demo_init(cfg, target, target.template, args.force, log)
            case "run" | "bench":
                return _run_like(cfg, args, cfg.engine(args.engine))
            case "compare":
                log(bench.compare(bench.load(Path(args.a)), bench.load(Path(args.b))))
            case "validate":
                return _run_like(cfg, args, EngineSpec(name="oracle", kind="oracle"))
            case "integrate":
                return 0 if dispatch.integrate(cfg, target, args.branches, log) else 1
            case "clean":
                if args.failed:
                    if args.branches:
                        raise config_mod.ConfigError("--failed and --branches do not mix")
                    dispatch.clean_failed(cfg, target, log)
                else:
                    dispatch.clean(cfg, target, args.branches, log)
            case "bench-table":
                log(bench.markdown([bench.load(Path(f)) for f in args.files]))
            case "archlint":
                if target.architecture is None:
                    raise config_mod.ConfigError(f"target {target.name} has no architecture rules")
                where = Path(args.path).resolve() if args.path else target.repo
                if not where.is_dir():
                    raise config_mod.ConfigError(f"not a directory: {where}")
                result = archlint.check(where, target.architecture)
                render = archlint.report_json if args.json else archlint.report
                log(render(result))
                return 0 if result.ok else 1
            case "gpu-watch":
                return _gpu_watch(cfg, args.seconds)
            case "docker-build":
                return 0 if sandbox.build_image(cfg.sandbox, log) else 1
            case "studio":
                from swarm.studio import app

                return app.run(
                    _config_path(args.config),
                    args.project,
                    engine=args.engine,
                    port=args.port,
                    window=args.window,
                    plan_file=Path(args.plan_file) if args.plan_file else None,
                    sandbox=args.sandbox,  # the studio builds its own target
                    chief=args.chief,
                    log=log,
                )
            case "mcp":
                from swarm import mcp

                return mcp.main(cfg)
            case "lint":
                tasks = find_tasks(target.tasks_dir, args.tasks)
                findings = tasklint.lint(tasks, target, cfg.lint)
                log(tasklint.report(findings, len(tasks)))
                return 1 if tasklint.errors(findings) else 0
            case "tasks":
                for t in find_tasks(target.tasks_dir, []):
                    hidden = "hidden tests" if t.acceptance_dir else "NO hidden tests"
                    ref = ", reference solution" if t.solution_patch else ""
                    log(f"{t.id:<28} {t.type:<6} {t.title}  [{hidden}{ref}]")
            case "runs":
                runs = [s for s in dispatch.load_summaries(cfg) if s.target == target.name]
                log(dispatch.table(runs[-args.last :]))
    except (
        config_mod.ConfigError,
        TaskError,
        EngineError,
        SandboxError,
        bench.BenchError,
        FileExistsError,
        PermissionError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0
