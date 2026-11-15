"""`swarm lint` (swarm/tasklint.py): one test per check, the report, and the hooks."""

from __future__ import annotations

from pathlib import Path

from swarm import tasklint
from swarm.config import Config, LintSettings
from swarm.mcp import Server
from swarm.task import Task, find_tasks
from swarm.tasklint import ERROR, WARNING, Finding, blocks, lint, lint_task, report

S = LintSettings()

PROMPT_OK = """Fix `paginate()` in `src/shopkit/pagination.py`.

1. The page count. Current lines (wrong now):
    pages = total // per_page
New lines:
    pages = max(1, -(-total // per_page))

2. Keep the signature.
"""


def _task(tmp_path: Path, prompt: str, type: str = "fix", files: list[str] | None = None) -> Task:
    d = tmp_path / "t-1"
    d.mkdir(exist_ok=True)
    return Task(
        id="t-1",
        title="t",
        prompt=prompt,
        dir=d,
        type=type,
        files=["src/shopkit/pagination.py"] if files is None else files,
    )


def _checks(findings: list[Finding]) -> list[str]:
    return [f"{f.level}:{f.check}" for f in findings]


def test_blocks_fenced_and_indented() -> None:
    text = "a\n    one\n    two\n\n    three\nb\n```\nfenced\n```\nc\n  not\n"
    found = blocks(text)
    assert [(b.start, b.lines) for b in found] == [
        (2, ["    one", "    two", "", "    three"]),
        (8, ["fenced"]),
    ]
    assert blocks("no code at all") == []


def test_a_good_prompt_has_no_findings(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    task = _task(tmp_path, PROMPT_OK)
    (task.dir / "solution.patch").write_text("x", encoding="utf-8")
    # the quoted line must be on base: the demo repo's pagination.py has this bug line
    base = __import__("swarm.git", fromlist=["git"]).file_at(
        target.repo, target.base, task.files[0]
    )
    assert base is not None
    line = next(ln for ln in base.split("\n") if "per_page" in ln and "=" in ln and "//" in ln)
    task = _task(
        tmp_path, PROMPT_OK.replace("    pages = total // per_page", "    " + line.strip())
    )
    assert lint([task], target, S) == []


def test_quote_not_on_base_is_an_error(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    stale = PROMPT_OK.replace("    pages = total // per_page", "    pages = total * per_page")
    task = _task(tmp_path, stale)  # that line is not in the demo repo
    found = lint([task], target, S)
    assert "error:quote-not-on-base" in _checks(found)
    assert any("not in src/shopkit/pagination.py on main" in f.message for f in found)
    loose = _task(tmp_path, "Current lines (wrong now):\nsome prose instead of a block\n")
    assert "warning:quote-without-block" in _checks(lint([loose], target, S))


def test_missing_file_is_an_error_for_fix_tasks_only(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    fix = _task(tmp_path, "x\n    code\n", files=["src/shopkit/nope.py"])
    assert "error:missing-file" in _checks(lint([fix], target, S))
    feat = _task(tmp_path, "x\n    code\n", type="feat", files=["src/shopkit/nope.py"])
    assert "error:missing-file" not in _checks(lint([feat], target, S))


def test_fix_without_code_and_the_length_limits(tmp_path: Path, cfg: Config) -> None:
    target = cfg.target("demo")
    prose = _task(tmp_path, "Just change the function so that it works.")
    assert "warning:fix-without-code" in _checks(lint_task(prose, target, S, None))
    long = _task(tmp_path, "word " * 451 + "\n    code\n")
    assert "warning:prompt-long" in _checks(lint_task(long, target, S, None))
    block = _task(tmp_path, "x\n" + "    line\n" * 36)
    found = lint_task(block, target, S, None)
    assert "warning:block-long" in _checks(found)
    assert "warning:block-long" not in _checks(
        lint_task(block, target, LintSettings(max_block_lines=40), None)
    )


def test_banned_token_in_the_prompt(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    task = _task(tmp_path, "Add this line:\n    x = 1  # type: ignore\n")
    found = lint_task(task, target, S, None)
    assert "warning:banned-token" in _checks(found)
    assert any("type:" in f.message for f in found)


def test_no_solution_patch_is_a_warning(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    task = _task(tmp_path, "x\n    code\n")
    assert "warning:no-solution" in _checks(lint_task(task, target, S, None))
    (task.dir / "solution.patch").write_text("x", encoding="utf-8")
    assert "warning:no-solution" not in _checks(lint_task(task, target, S, None))


def test_a_step_that_describes_code_in_prose_only(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    before = (
        "1. Busy buttons. Current lines:\n    a()\nNew lines:\n    b()\n\n"
        "2. 'Unfriend' also gets the prop confirm: 'Unfriend ' + u.display_name + '?' "
        "before onclick.\n\n"
        "3. The bio: CB.el('p', {}, u.bio || 'No bio yet') becomes\n"
        "   CB.el('p', {class: 'pre-wrap'}, u.bio || 'No bio yet').\n"
    )
    found = lint_task(_task(tmp_path, before), target, S, None)
    assert [f.check for f in found if f.level == WARNING and f.check == "step-in-prose"]
    assert [f.message[:20] for f in found if f.check == "step-in-prose"] == ["line 6: step 2 descr"]
    after = before.replace(
        "before onclick.\n", "before onclick:\n    CB.el('button', {confirm: 'x', onclick: f})\n"
    )
    assert "warning:step-in-prose" not in _checks(
        lint_task(_task(tmp_path, after), target, S, None)
    )
    plain = "1. Read the docs.\n2. Keep the title.\n"
    assert "warning:step-in-prose" not in _checks(
        lint_task(_task(tmp_path, plain), target, S, None)
    )


def test_report_and_errors() -> None:
    findings = [
        Finding(ERROR, "a", "missing-file", "x is not on main"),
        Finding(WARNING, "b", "no-solution", "no solution.patch"),
    ]
    text = report(findings, 3)
    assert text.splitlines()[0] == "error: a: x is not on main [missing-file]"
    assert text.endswith("lint: 3 task(s), 1 error(s), 1 warning(s)")
    assert tasklint.errors(findings) == findings[:1]


def test_the_demo_tasks_lint_clean_of_errors(cfg: Config) -> None:
    target = cfg.target("demo")
    found = lint(find_tasks(target.tasks_dir, []), target, cfg.lint)
    assert tasklint.errors(found) == []
    assert cfg.lint == LintSettings(450, 35)


def test_mcp_write_task_lints_and_removes_a_bad_task(cfg: Config, tmp_path: Path) -> None:
    target = cfg.target("demo")
    target.tasks_dir = tmp_path / "tasks"
    target.tasks_dir.mkdir()
    server = Server(cfg)

    def call(**arguments: object) -> dict[str, object]:
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "write_task", "arguments": arguments},
            }
        )
        assert reply is not None
        result: dict[str, object] = reply["result"]
        return result

    bad = call(
        target="demo",
        id="t-bad",
        title="x",
        prompt="Edit it.",
        files=["src/nope.py"],
        acceptance={"test_a.py": "def test_a():\n    pass\n"},
    )
    assert bad.get("isError") and "missing-file" in str(bad["content"])
    assert not (target.tasks_dir / "t-bad").exists()
    good = call(
        target="demo",
        id="t-good",
        title="x",
        prompt="Edit it.",
        files=["src/shopkit/pagination.py"],
        acceptance={"test_a.py": "def test_a():\n    pass\n"},
    )
    assert not good.get("isError"), good
    structured = good["structuredContent"]
    assert isinstance(structured, dict) and any("fix-without-code" in s for s in structured["lint"])
    assert (target.tasks_dir / "t-good" / "task.toml").is_file()
