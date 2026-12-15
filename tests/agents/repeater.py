"""Scripted agent that makes the same wrong edit every attempt: a comment line in the
pagination module, which fixes nothing. The diff is identical each time. Runs in the worktree."""

from pathlib import Path

path = Path("src/shopkit/pagination.py")
text = path.read_text(encoding="utf-8")
if "# looked at this" not in text:
    path.write_text(text + "# looked at this\n", encoding="utf-8")
