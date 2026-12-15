"""Shorter pytest output for the model's feedback (PLAN.md phase R).

A hidden-test run that fails 13 tests on one mistake prints 13 near-identical tracebacks, a
list of the 13 names, and long paths into the run folder. Clipped to the feedback budget, the
model sees the first two tracebacks, "[7530 chars omitted]", and the name list: the one fact
that matters (all 13 fail on the same error) is gone. `dedupe` groups the failures by their
error lines, shows one complete example per distinct error with the names that share it, and
drops the run-folder paths. The full output stays in `iter-N/gates.log`.

`failed_tests` reads the failing test ids, so the runner can say in one line that an attempt
fixed none of the tests the previous one failed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SECTION_HEADER = re.compile(r"^=+ (FAILURES|ERRORS) =+\s*$")
SUMMARY_HEADER = re.compile(r"^=+ short test summary info =+\s*$")
TEST_HEADER = re.compile(r"^_{3,} (.+?) _{3,}\s*$")
COUNT_LINE = re.compile(r"^=*\s*\d+ (failed|passed|error|errors|skipped)\b.* in [\d.]+s")
FAILED_LINE = re.compile(r"^(FAILED|ERROR) (\S+)")
# Hidden tests run from runs/<id>/iter-N/acceptance/: that prefix is noise to the model.
RUN_PATH = re.compile(r"[^\s:'\"]*[\\/]acceptance[\\/]")
QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
NUMBER = re.compile(r"\d+")
MAX_NAMES = 8


def shorten_paths(text: str) -> str:
    return RUN_PATH.sub("", text)


@dataclass
class Group:
    signature: str
    names: list[str] = field(default_factory=list)
    example: list[str] = field(default_factory=list)


def _signature(section: list[str]) -> str:
    """What makes two failures "the same error": their `E ` lines with quoted values and
    numbers blanked (a parametrised test fails on "Message" and on "Unfriend" alike)."""
    lines = [ln[1:].strip() for ln in section if ln.startswith("E ")] or [
        ln.strip() for ln in section[1:] if ln.strip()
    ][-1:]
    return "\n".join(NUMBER.sub("N", QUOTED.sub("Q", ln)) for ln in lines if ln)


def _sections(lines: list[str]) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for line in lines:
        m = TEST_HEADER.match(line)
        if m:
            out.append((m.group(1), [line]))
        elif out:
            out[-1][1].append(line)
    return out


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMES])
    more = len(names) - MAX_NAMES
    return shown + (f" and {more} more" if more > 0 else "")


def dedupe(output: str, same_as: int | None = None) -> str:
    """The pytest output with each distinct failure shown once. Output that is not a pytest
    failure report comes back with only the run-folder paths shortened. With `same_as`, the
    failing tests are exactly those of attempt `same_as`, and the names are replaced by one
    line saying so."""
    text = shorten_paths(output)
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if SECTION_HEADER.match(ln)), None)
    if start is None:
        return text
    end = next((i for i in range(start, len(lines)) if SUMMARY_HEADER.match(lines[i])), len(lines))
    body = [ln for ln in lines[start + 1 : end] if not SECTION_HEADER.match(ln)]
    sections = _sections(body)
    if not sections:
        return text
    groups: dict[str, Group] = {}
    for name, section in sections:
        group = groups.setdefault(_signature(section), Group(_signature(section)))
        group.names.append(name)
        if not group.example:
            group.example = [ln.rstrip() for ln in section]
    count = next((ln.strip() for ln in reversed(lines) if COUNT_LINE.match(ln.strip())), "")
    out = [ln for ln in lines[:start] if ln.strip()]
    total = sum(len(g.names) for g in groups.values())
    out.append(
        f"{total} failing test(s), {len(groups)} distinct error(s); one full example of each "
        "below (the harness keeps the complete output)."
    )
    if same_as is not None:
        out.append(
            f"These are exactly the tests that failed in attempt {same_as}: the last change "
            "fixed none of them."
        )
    for k, group in enumerate(groups.values(), 1):
        if same_as is None:
            who = f"{len(group.names)} test(s): {_names(group.names)}"
        else:
            who = f"{len(group.names)} test(s)"
        out.append(f"\n--- error {k} of {len(groups)}, {who}")
        out += group.example
    if count:
        out.append("\n" + count)
    return "\n".join(out)


def failed_tests(output: str) -> list[str]:
    """The ids pytest lists as FAILED or ERROR in its short summary, run paths shortened."""
    found: set[str] = set()
    for line in shorten_paths(output).splitlines():
        m = FAILED_LINE.match(line.strip())
        if m:
            found.add(m.group(2))
    return sorted(found)
