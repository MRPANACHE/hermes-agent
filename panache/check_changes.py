#!/usr/bin/env python3
"""Every file that differs from the maker's release is named by a change register.

    python3 panache/check_changes.py --base <release commit>

One register per change: ``panache/changes/<ID>.json``. Standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

REGISTER_DIR = "panache/changes"
KEYS = {"id", "title", "why", "files", "tests", "until"}
# Our own CI and the registers themselves need no register.
OWN_PREFIX = "panache/"
OWN_FILES = {".github/workflows/panache-ci.yaml"}


def _git_paths(repo: Path, *args: str) -> set[str]:
    out = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout
    return {path for path in out.decode("utf-8", "surrogateescape").split("\0") if path}


def _is_paths(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def read_register(path: Path) -> dict:
    """One register, or ValueError saying what is wrong with it."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != KEYS:
        raise ValueError(f"needs exactly these keys: {', '.join(sorted(KEYS))}")
    if data["id"] != path.stem:
        raise ValueError(f"id must equal the file name ({path.stem})")
    if not all(isinstance(data[key], str) and data[key] for key in ("title", "why")):
        raise ValueError("title and why must be non-empty text")
    if not (_is_paths(data["files"]) and _is_paths(data["tests"])):
        raise ValueError("files and tests must be lists of paths")
    if not (data["until"] is None or isinstance(data["until"], str)):
        raise ValueError("until must be null or text")
    return data


def check(repo: Path, base: str) -> tuple[list[str], list[str]]:
    """``(errors, warnings)`` for HEAD of ``repo`` against the release ``base``."""
    # Two trees, not a merge base: extra parents on a merge commit must not matter.
    changed = _git_paths(repo, "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--")
    present = _git_paths(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD")
    errors: list[str] = []
    warnings: list[str] = []
    files: set[str] = set()
    tests: set[str] = set()
    for path in sorted((repo / REGISTER_DIR).glob("*.json")):
        name = f"{REGISTER_DIR}/{path.name}"
        try:
            data = read_register(path)
        except ValueError as exc:
            errors.append(f"{name}: {exc}")
            continue
        for listed in sorted({*data["files"], *data["tests"]} - present):
            errors.append(f"{name}: names a file that does not exist: {listed}")
        files.update(data["files"])
        tests.update(data["tests"])
    for path in sorted(changed - files - tests - OWN_FILES):
        if not path.startswith(OWN_PREFIX):
            errors.append(f"{path} differs from the release but no register names it")
    # Not an error: the maker may have taken our fix over, and an update must not stall on that.
    for path in sorted((files & present) - changed):
        warnings.append(f"{path} is registered but no longer differs from the release")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="the maker's release commit")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    errors, warnings = check(args.repo, args.base)
    for message in warnings:
        print(f"::warning::{message}")
    for message in errors:
        print(f"::error::{message}")
    print(f"change register: {len(errors)} errors, {len(warnings)} warnings")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
