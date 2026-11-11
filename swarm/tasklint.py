"""Task lint: the prompt mistakes that cost a 20-minute failed run, caught before the run.

Lessons from ChatBook and Programtour (PLAN.md phase L): the 14B follows an exact code line
far better than prose; a quoted "current line" that is not on the base commit sends it
looking for code that does not exist; a prompt that names a missing file or quotes a banned
token sets it up to fail the guard; a task without a reference solution cannot be validated.
`swarm lint` reports these; `run`, `bench` and `validate` refuse to start on an error and
print the warnings; the MCP `write_task` tool returns them.

One function per check. Each returns findings for one task; `lint` runs them all.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from swarm import git
from swarm.config import LintSettings, Target
from swarm.task import Task

ERROR, WARNING = "error", "warning"
QUOTE_MARK = re.compile(r"current lines", re.I)
STEP = re.compile(r"^\s*(\d+)\.\s+(.*)$")
# A step's text mentions code: a call, an arrow function, a dotted name or a backtick.
# A step's text mentions code: a backtick, a call, an arrow function, a props object or a
# dotted name (u.display_name, CB.el); file names and "e.g." are not code.
CODE_IN_PROSE = re.compile(
    r"`[^`]+`|\w\(|=>|\{[^}]*:[^}]*\}"
    r"|\b(?!e\.g\b|i\.e\b)[A-Za-z_]\w*\.(?!md\b|py\b|js\b|json\b|toml\b|txt\b)[A-Za-z_]\w*\b"
)
# A line that shows code without a 4-space indent: `name(...)` on a line that is not a sentence.
CODE_LINE = re.compile(r"\w\(.*\)")
FENCE = re.compile(r"^\s*```")
INDENT = 4  # a line indented this much in a prompt is a code line


@dataclass(frozen=True)
class Finding:
    level: str  # error | warning
    task_id: str
    check: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.task_id}: {self.message} [{self.check}]"


@dataclass
class Block:
    """A run of code lines in the prompt: fenced, or indented by INDENT or more."""

    start: int  # 1-based line in the prompt
    lines: list[str] = field(default_factory=list)


def blocks(prompt: str) -> list[Block]:
    out: list[Block] = []
    lines = prompt.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if FENCE.match(line):
            block = Block(i + 2)
            i += 1
            while i < len(lines) and not FENCE.match(lines[i]):
                block.lines.append(lines[i])
                i += 1
            out.append(block)
            i += 1
            continue
        if line.startswith(" " * INDENT) and line.strip():
            block = Block(i + 1)
            while i < len(lines) and (
                (lines[i].startswith(" " * INDENT) and lines[i].strip())
                or (
                    not lines[i].strip()
                    and i + 1 < len(lines)
                    and lines[i + 1].startswith(" " * INDENT)
                )
            ):
                block.lines.append(lines[i])
                i += 1
            out.append(block)
            continue
        i += 1
    return out


def _words(text: str) -> int:
    return len(text.split())


Check = Callable[[Task, Target, LintSettings, str | None], list[Finding]]


def check_quotes_on_base(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    """Every block that follows a "Current lines" marker must be in one of the task's files
    on the base commit, verbatim (whitespace at the ends of lines aside)."""
    if base_sha is None:
        return []
    found: list[Finding] = []
    lines = task.prompt.split("\n")
    marks = [n for n, line in enumerate(lines, 1) if QUOTE_MARK.search(line)]
    if not marks:
        return []
    sources = {
        rel: text
        for rel in task.files
        if (text := git.file_at(target.repo, base_sha, rel)) is not None
    }
    normalised = {rel: [ln.rstrip() for ln in text.split("\n")] for rel, text in sources.items()}
    for mark in marks:
        quote = next((b for b in blocks(task.prompt) if b.start > mark), None)
        if quote is None or quote.start > mark + 2:
            found.append(
                Finding(
                    WARNING,
                    task.id,
                    "quote-without-block",
                    f"line {mark}: 'Current lines' is not followed by an indented or fenced "
                    "code block",
                )
            )
            continue
        wanted = [ln.rstrip() for ln in quote.lines if ln.strip()]
        if not any(_contains(have, wanted) for have in normalised.values()):
            where = ", ".join(task.files) or "no files named"
            found.append(
                Finding(
                    ERROR,
                    task.id,
                    "quote-not-on-base",
                    f"line {quote.start}: the quoted 'Current lines' are not in {where} on "
                    f"{target.base}; the model would look for code that is not there",
                )
            )
    return found


def _contains(have: list[str], wanted: list[str]) -> bool:
    n = len(wanted)
    return any(have[i : i + n] == wanted for i in range(len(have) - n + 1))


def check_files_on_base(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    """A `fix` task names files that exist on the base commit (a `feat` task may create them)."""
    if base_sha is None or task.type != "fix":
        return []
    return [
        Finding(ERROR, task.id, "missing-file", f"{rel} is not on {target.base}")
        for rel in task.files
        if git.file_at(target.repo, base_sha, rel) is None
    ]


def check_fix_has_code(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    if task.type == "fix" and not blocks(task.prompt):
        return [
            Finding(
                WARNING,
                task.id,
                "fix-without-code",
                "a fix task with no code block: show the exact lines to change (the 14B "
                "follows a line far better than prose)",
            )
        ]
    return []


def check_length(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    found: list[Finding] = []
    words = _words(task.prompt)
    if words > settings.max_words:
        found.append(
            Finding(
                WARNING,
                task.id,
                "prompt-long",
                f"{words} words (limit {settings.max_words}); an 8k context has room for the "
                "prompt, the files and the retries only when each is small",
            )
        )
    for block in blocks(task.prompt):
        if len(block.lines) > settings.max_block_lines:
            found.append(
                Finding(
                    WARNING,
                    task.id,
                    "block-long",
                    f"line {block.start}: a code block of {len(block.lines)} lines (limit "
                    f"{settings.max_block_lines})",
                )
            )
    return found


def check_banned_tokens(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    """A line of the prompt that the target's forbidden_added patterns would reject: the model
    copies what it is shown, and the guard would then block the run."""
    found: list[Finding] = []
    regexes = [re.compile(p) for p in target.forbidden_added]
    for n, line in enumerate(task.prompt.split("\n"), 1):
        for rx in regexes:
            if rx.search(line):
                found.append(
                    Finding(
                        WARNING,
                        task.id,
                        "banned-token",
                        f"line {n}: matches the forbidden pattern {rx.pattern!r}; a line the "
                        "model copies from here would be blocked",
                    )
                )
    return found


def check_solution(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    if task.solution_patch is None:
        return [
            Finding(
                WARNING,
                task.id,
                "no-solution",
                "no solution.patch: `swarm validate` cannot prove the task is solvable",
            )
        ]
    return []


def check_steps_show_code(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    """A numbered step that talks about code (a call, a prop, an arrow function) but shows no
    code line. cb-38 and pt-06 failed 4/4 on exactly this; the exact line fixed both."""
    lines = task.prompt.split("\n")
    steps = [(n, m.group(1)) for n, line in enumerate(lines) if (m := STEP.match(line))]
    if not steps:
        return []
    code_lines = {
        n for b in blocks(task.prompt) for n in range(b.start - 1, b.start - 1 + len(b.lines))
    }
    code_lines |= {n for n, line in enumerate(lines) if _shows_code(line)}
    found: list[Finding] = []
    for k, (start, number) in enumerate(steps):
        end = start + 1  # the step's paragraph: up to a blank line or the next step
        while end < len(lines) and lines[end].strip() and not STEP.match(lines[end]):
            end += 1
        region = range(start, end)
        prose = [lines[n] for n in region if n not in code_lines]
        text = " ".join(prose)
        if CODE_IN_PROSE.search(text) and not any(n in code_lines for n in region):
            found.append(
                Finding(
                    WARNING,
                    task.id,
                    "step-in-prose",
                    f"line {start + 1}: step {number} describes code in prose only; show the "
                    "exact line(s) the model must write",
                )
            )
    return found


def _shows_code(line: str) -> bool:
    """A prompt line that is code rather than a sentence: a call with its arguments, not
    ending like prose. `3. The bio: CB.el('p', {}, u.bio) becomes` counts; `Clicking
    'Unfriend' asks (once).` does not."""
    text = STEP.sub(r"\2", line).strip()
    if not CODE_LINE.search(text):
        return False
    words = text.split()
    return (
        not text.endswith((".", ":")) or (len(words) > 1 and "(" in words[0]) or text.endswith(")")
    )


CHECKS: list[Check] = [
    check_quotes_on_base,
    check_files_on_base,
    check_fix_has_code,
    check_length,
    check_banned_tokens,
    check_solution,
    check_steps_show_code,
]


def lint_task(
    task: Task, target: Target, settings: LintSettings, base_sha: str | None
) -> list[Finding]:
    return [f for check in CHECKS for f in check(task, target, settings, base_sha)]


def lint(tasks: list[Task], target: Target, settings: LintSettings) -> list[Finding]:
    """All checks on every task. The base commit is resolved once; without a repo the checks
    that need it are skipped."""
    base_sha: str | None = None
    if target.repo.is_dir():
        try:
            base_sha = git.rev_parse(target.repo, target.base)
        except git.GitError:
            base_sha = None
    return [f for t in tasks for f in lint_task(t, target, settings, base_sha)]


def report(findings: list[Finding], count: int) -> str:
    errors = sum(f.level == ERROR for f in findings)
    warnings = len(findings) - errors
    lines = [str(f) for f in findings]
    lines.append(f"lint: {count} task(s), {errors} error(s), {warnings} warning(s)")
    return "\n".join(lines)


def errors(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.level == ERROR]
