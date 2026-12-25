"""Say whether a branch changes `[project].version`: `changed=true` or `changed=false`.

Usage: version_changed.py <base commit>, from the top of the checkout. The version at the
merge base of that commit and `HEAD` is compared with the one in the working tree. A version
that cannot be read is an error, never "unchanged".

Standard library only: CI runs it with the runner's own `python3`.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path


def git(*args: str) -> str:
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if done.returncode:
        why = done.stderr.strip() or f"exit {done.returncode}"
        raise RuntimeError(f"git {' '.join(args)}: {why}")
    return done.stdout


def version(pyproject: str) -> str:
    return tomllib.loads(pyproject)["project"]["version"]


def main(argv: list[str]) -> int:
    try:
        (base,) = argv
        merge_base = git("merge-base", base, "HEAD").strip()
        before = version(git("show", f"{merge_base}:pyproject.toml"))
        after = version(Path("pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError, KeyError) as err:
        print(f"version_changed: {type(err).__name__}: {err}", file=sys.stderr)
        return 1
    print(f"changed={'true' if before != after else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
