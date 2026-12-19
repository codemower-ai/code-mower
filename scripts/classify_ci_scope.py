#!/usr/bin/env python3
"""Fail-closed classifier for docs-only pull request CI fast-paths."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_ROOT_EXACT_DOCS = frozenset({"LICENSE", "NOTICE"})


def is_docs_only_path(path: str) -> bool:
    if not path or path != path.strip() or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    parts = path.split("/")
    if any(p in {"", ".", ".."} or p.startswith(".") for p in parts):
        return False
    if len(parts) == 1:
        return path in _ROOT_EXACT_DOCS or (path.endswith(".md") and len(path) > 3)
    return parts[0] == "docs" and (path == "docs/docs-manifest.yml" or (parts[-1].endswith(".md") and len(parts[-1]) > 3))


def classify_raw_diff(raw: bytes) -> tuple[bool, str]:
    if not raw or not raw.endswith(b"\x00"):
        return False, "empty or malformed diff"
    tokens = raw[:-1].split(b"\x00")
    if len(tokens) % 2 != 0:
        return False, "odd raw diff token count"
    count = 0
    for idx in range(0, len(tokens), 2):
        try:
            fields = tokens[idx].decode("utf-8").split(" ")
            path = tokens[idx + 1].decode("utf-8")
        except UnicodeDecodeError:
            return False, "non-utf8 diff entry"
        if len(fields) != 5 or not fields[0].startswith(":"):
            return False, "malformed raw diff header"
        old_mode, new_mode, status = fields[0][1:], fields[1], fields[4]
        valid = (status == "A" and old_mode == "000000" and new_mode == "100644") or (
            status == "M" and old_mode == "100644" and new_mode == "100644"
        )
        if not valid:
            return False, f"disallowed change ({status} {old_mode}->{new_mode}): {path}"
        if not is_docs_only_path(path):
            return False, f"non-doc path: {path}"
        count += 1
    return (count > 0), f"{count} doc file(s)"


def classify_pull_request(
    event_name: str, head_ref: str, pr_head_sha: str, base_ref: str = "", repo_root: Path | None = None
) -> tuple[bool, str]:
    if event_name != "pull_request":
        return False, f"non-pull_request event: {event_name or '<empty>'}"
    if any(ref.lower().startswith(("release/", "release-")) for ref in (head_ref, base_ref)):
        return False, f"release branch ({head_ref} -> {base_ref})"
    if not _HEX_SHA_RE.match(pr_head_sha):
        return False, "invalid PR head SHA"
    cwd = str(repo_root) if repo_root is not None else None
    try:
        parents = subprocess.check_output(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd=cwd, text=True).strip().split()
        if len(parents) != 3 or not all(_HEX_SHA_RE.match(p) for p in parents) or parents[2] != pr_head_sha:
            return False, "HEAD is not a 2-parent merge commit matching PR head SHA"
        raw = subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-renames", "--raw", "-z", parents[1], parents[0], "--"], cwd=cwd)
    except (OSError, subprocess.CalledProcessError):
        return False, "git inspection failed"
    return classify_raw_diff(raw)


def main() -> int:
    docs_only, reason = classify_pull_request(
        os.environ.get("EVENT_NAME", ""), os.environ.get("HEAD_REF", ""), os.environ.get("PR_HEAD_SHA", ""), os.environ.get("BASE_REF", "")
    )
    value = "true" if docs_only else "false"
    print(f"ci scope: docs_only={value} ({reason})", file=sys.stderr)
    print(f"docs_only={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
