# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Check a commit message: Conventional Commits subject + DCO ``Signed-off-by`` trailer.

Used as a pre-commit ``commit-msg`` hook (``check_commit_msg.py <file>``) and in CI on PR
commits (``check_commit_msg.py --range origin/main..HEAD``).
"""

from __future__ import annotations

import re
import subprocess
import sys

TYPES = "build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test"
SUBJECT = re.compile(rf"^({TYPES})(\([a-z0-9._/-]+\))?!?: \S.{{0,98}}$")
SIGNOFF = re.compile(r"^Signed-off-by: .+ <.+@.+>$", re.MULTILINE)


def problems(message: str) -> list[str]:
    lines = [ln for ln in message.splitlines() if not ln.startswith("#")]
    subject = lines[0] if lines else ""
    out = []
    if subject.startswith(("Merge ", 'Revert "', "fixup! ", "squash! ")):
        return out
    if not SUBJECT.match(subject):
        out.append(
            f"subject '{subject}' is not a Conventional Commit: '<type>(<scope>): <summary>' "
            f"with type in {TYPES.replace('|', ', ')} and at most 100 characters"
        )
    if not SIGNOFF.search("\n".join(lines)):
        out.append("missing 'Signed-off-by: Name <email>' trailer (use git commit -s)")
    return out


def main(argv: list[str]) -> int:
    if argv[:1] == ["--range"]:
        shas = subprocess.run(
            ["git", "rev-list", "--no-merges", argv[1]], capture_output=True, text=True, check=True
        ).stdout.split()
        messages = {
            sha: subprocess.run(
                ["git", "log", "-1", "--format=%B", sha], capture_output=True, text=True, check=True
            ).stdout
            for sha in shas
        }
    else:
        with open(argv[0], encoding="utf-8") as fh:
            messages = {"commit": fh.read()}
    failed = False
    for sha, msg in messages.items():
        for p in problems(msg):
            print(f"{sha[:12]}: {p}")
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
