#!/usr/bin/env python3
"""Guard generated workflow templates against packaging regressions."""

from __future__ import annotations

import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MUTABLE_ACTION_RE = re.compile(r"uses:\s+[^@\s]+@(?:v\d|release/)")
RUNNER_CONTEXT_RE = re.compile(r"\$\{\{\s*runner\.")
STATIC_WORKFLOW_SOURCES = (
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    "src/code_mower/package.py",
)
WORKFLOW_TEMPLATE_DIRS = (
    "src/code_mower/templates/workflows",
)


def _workflow_source_paths() -> tuple[str, ...]:
    sources = set(STATIC_WORKFLOW_SOURCES)
    for rel_dir in WORKFLOW_TEMPLATE_DIRS:
        sources.update(
            str(path.relative_to(ROOT))
            for path in (ROOT / rel_dir).glob("*.yml.j2")
        )
    return tuple(sorted(sources))


WORKFLOW_SOURCES = _workflow_source_paths()


def _job_env_runner_context_errors(rel_path: str, text: str) -> list[str]:
    errors: list[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line != "    env:":
            continue
        for child_index in range(index + 1, len(lines)):
            child = lines[child_index]
            if child.strip() and len(child) - len(child.lstrip(" ")) <= 4:
                break
            if RUNNER_CONTEXT_RE.search(child):
                errors.append(
                    f"{rel_path}:{child_index + 1}: runner context is not valid "
                    "in job-level env; move it to step env or use github.workspace"
                )
    return errors


def main() -> int:
    errors: list[str] = []

    for rel_path in WORKFLOW_SOURCES:
        path = ROOT / rel_path
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if MUTABLE_ACTION_RE.search(line):
                errors.append(f"{rel_path}:{line_no}: mutable GitHub action tag: {line.strip()}")
        errors.extend(_job_env_runner_context_errors(rel_path, text))

    if errors:
        print("package workflow guard failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print("package workflow guard passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
