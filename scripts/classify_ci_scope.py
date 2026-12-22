#!/usr/bin/env python3
"""Fail-closed classifier for pull request CI scope and fast-paths."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_TAG_RE = re.compile(r"^v[0-9]")
_ROOT_EXACT_DOCS = frozenset({"LICENSE", "NOTICE"})
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_SHARED_CI_PATHS = (".github/workflows/ci.yml", "scripts/classify_ci_scope.py", "pyproject.toml")

_BOARD_PATTERNS = (
    "src/code_mower/board*", "src/code_mower/ui*", "src/code_mower/*_ui*",
    "src/code_mower/static*", "src/code_mower/*_static*",
    "tests/*board*", "scripts/qualify_board.py", *_SHARED_CI_PATHS,
)
_GRAPH_CONTAINMENT_PATTERNS = (
    "src/code_mower/context_graph*", "src/code_mower/*graph*", "tests/test_context_graph*", *_SHARED_CI_PATHS,
)
_RELEASE_REHEARSAL_PATTERNS = (
    "release*", "src/code_mower/release*", "src/code_mower/migration*", "src/code_mower/package*",
    "src/code_mower/calibration*", "src/code_mower/templates/*", "templates/calibration*",
    "src/code_mower/slack_setup.py", "src/code_mower/slack_readiness.py",
    "code-mower-package-manifest.json", "MANIFEST.in", "scripts/render_release.py",
    "scripts/release_candidate.py", "scripts/rehearse_release.py",
    "scripts/fresh_clone_rehearsal.py", "scripts/smoke_easy_mode.py", *_SHARED_CI_PATHS,
)
ALLOWED_EXCLUDE_TEST_PREFIXES: tuple[str, ...] = (
    "test_acp", "test_context_graph", "test_jira", "test_release_campaigns", "test_slack",
)
_ALLOWED_EXCLUDE_PREFIX_SET = frozenset(ALLOWED_EXCLUDE_TEST_PREFIXES)
_DYNAMIC_IMPORT_NAMES = frozenset({"import_module", "__import__", "spec_from_file_location"})


class CIScope(NamedTuple):
    docs_only: bool
    run_board: bool
    run_graph_containment: bool
    run_release_rehearsal: bool
    exclude_test_prefixes: tuple[str, ...]
    reason: str


def _full_run_scope(reason: str) -> CIScope:
    return CIScope(False, True, True, True, (), reason)


def _bool_str(value: bool) -> str:
    return "true" if value else "false"


def _is_safe_repo_path(path: str) -> bool:
    if not path or path != path.strip() or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    return not any(p in {"", ".", ".."} for p in path.split("/"))


def is_docs_only_path(path: str) -> bool:
    if not _is_safe_repo_path(path):
        return False
    parts = path.split("/")
    if any(p.startswith(".") for p in parts):
        return False
    if len(parts) == 1:
        return path in _ROOT_EXACT_DOCS or (path.endswith(".md") and len(path) > 3)
    return parts[0] == "docs" and (path == "docs/docs-manifest.yml" or (parts[-1].endswith(".md") and len(parts[-1]) > 3))


def _matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _is_release_ref(ref: str) -> bool:
    lowered = ref.lower()
    return bool(ref) and (
        lowered.startswith(("release/", "release-", "refs/heads/release/", "refs/heads/release-", "refs/tags/v"))
        or bool(_RELEASE_TAG_RE.match(ref))
    )


def _path_to_module(path: Path, base: Path) -> str:
    rel = path.relative_to(base).with_suffix("")
    return ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)


def _parse_module_imports(path: Path, pkg: str) -> tuple[set[str], bool]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: set[str] = set()
    unresolved_dynamic = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level > 0:
                pkg_parts = pkg.split(".") if pkg else []
                keep = len(pkg_parts) - node.level + 1
                if keep < 0:
                    raise ValueError(f"invalid relative import in {path}")
                base = ".".join([*pkg_parts[:keep], *(base.split(".") if base else [])])
            if base:
                imports.add(base)
                imports.update(f"{base}.{a.name}" for a in node.names if a.name != "*")
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if name in _DYNAMIC_IMPORT_NAMES:
                arg0 = node.args[0] if node.args else None
                if name != "spec_from_file_location" and isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and not arg0.value.startswith("."):
                    imports.add(arg0.value)
                else:
                    unresolved_dynamic = True
    return imports, unresolved_dynamic


def _resolve_known_imports(raw_imports: set[str], known_mods: set[str]) -> set[str]:
    resolved: set[str] = set()
    for imp in raw_imports:
        parts = imp.split(".")
        resolved.update(c for i in range(1, len(parts) + 1) if (c := ".".join(parts[:i])) in known_mods)
    return resolved


def _compute_exclude_test_prefixes(paths: list[str], repo_root: Path | None) -> tuple[str, ...]:
    if repo_root is None:
        return ()
    src_root, tests_dir = repo_root / "src", repo_root / "tests"
    if not (src_root / "code_mower").is_dir() or not tests_dir.is_dir():
        return ()
    changed_mods: set[str] = set()
    changed_test_stems: set[str] = set()
    for path in paths:
        parts = path.split("/")
        if path.startswith("src/code_mower/") and path.endswith(".py"):
            rel = Path(path[4:]).with_suffix("")
            changed_mods.add(".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts))
        elif len(parts) == 2 and parts[0] == "tests" and parts[1].startswith("test_") and path.endswith(".py"):
            stem = parts[1][:-3]
            changed_test_stems.add(stem)
            changed_mods.add(stem)
        else:
            return ()
    mod_files: dict[str, tuple[Path, bool]] = {
        _path_to_module(p, src_root): (p, False) for p in (src_root / "code_mower").rglob("*.py")
    }
    for p in tests_dir.rglob("*.py"):
        mod_name = _path_to_module(p, tests_dir)
        if mod_name and mod_name not in mod_files:
            mod_files[mod_name] = (p, True)
    known_mods = set(mod_files) | changed_mods
    cache: dict[str, tuple[set[str], bool] | None] = {}

    def load_deps(mod: str, py_file: Path, is_test: bool) -> tuple[set[str], bool] | None:
        key = str(py_file)
        if key not in cache:
            pkg = mod if py_file.name == "__init__.py" else (mod.rsplit(".", 1)[0] if "." in mod else "")
            try:
                raw_imps, dyn = _parse_module_imports(py_file, pkg)
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                cache[key] = None
            else:
                cache[key] = (_resolve_known_imports(raw_imps, known_mods), dyn and is_test)
        return cache[key]

    excluded: list[str] = []
    for prefix in ALLOWED_EXCLUDE_TEST_PREFIXES:
        if any(stem.startswith(prefix) for stem in changed_test_stems):
            continue
        test_files = sorted(
            p for p in tests_dir.rglob(f"{prefix}*.py")
            if not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(tests_dir).parts)
        )
        if not test_files:
            continue
        visited: set[str] = set()
        stack: list[str] = []
        affected = False
        for tf in test_files:
            loaded = load_deps(_path_to_module(tf, tests_dir), tf, True)
            if loaded is None or loaded[1]:
                affected = True
                break
            stack.extend(loaded[0])
        while stack and not affected:
            cur = stack.pop()
            if cur in changed_mods:
                affected = True
                break
            if cur in visited:
                continue
            visited.add(cur)
            entry = mod_files.get(cur)
            if entry is not None:
                loaded = load_deps(cur, entry[0], entry[1])
                if loaded is None or loaded[1]:
                    affected = True
                    break
                stack.extend(loaded[0] - visited)
        if not affected:
            excluded.append(prefix)
    return tuple(excluded)


def classify_raw_diff_scope(raw: bytes, repo_root: Path | None = None) -> CIScope:
    if not raw or not raw.endswith(b"\x00"):
        return _full_run_scope("empty or malformed diff")
    tokens = raw[:-1].split(b"\x00")
    if len(tokens) % 2 != 0:
        return _full_run_scope("odd raw diff token count")
    paths: list[str] = []
    all_docs_only = True
    for idx in range(0, len(tokens), 2):
        try:
            fields = tokens[idx].decode("utf-8").split(" ")
            path = tokens[idx + 1].decode("utf-8")
        except UnicodeDecodeError:
            return _full_run_scope("non-utf8 diff entry")
        if len(fields) != 5 or not fields[0].startswith(":"):
            return _full_run_scope("malformed raw diff header")
        if not _is_safe_repo_path(path):
            return _full_run_scope(f"unsafe diff path: {path!r}")
        old_mode, new_mode, status = fields[0][1:], fields[1], fields[4]
        valid_regular = (
            (status == "A" and old_mode == "000000" and new_mode in _REGULAR_FILE_MODES)
            or (status == "M" and old_mode in _REGULAR_FILE_MODES and new_mode in _REGULAR_FILE_MODES)
            or (status == "D" and old_mode in _REGULAR_FILE_MODES and new_mode == "000000")
        )
        if not valid_regular:
            return _full_run_scope(f"disallowed change ({status} {old_mode}->{new_mode}): {path}")
        valid_docs = (status == "A" and old_mode == "000000" and new_mode == "100644") or (
            status == "M" and old_mode == "100644" and new_mode == "100644"
        )
        if not (valid_docs and is_docs_only_path(path)):
            all_docs_only = False
        paths.append(path)
    if not paths:
        return _full_run_scope("empty diff")
    if all_docs_only:
        return CIScope(True, False, False, False, ALLOWED_EXCLUDE_TEST_PREFIXES, f"{len(paths)} doc file(s)")
    return CIScope(
        False,
        any(_matches_any(p, _BOARD_PATTERNS) for p in paths),
        any(_matches_any(p, _GRAPH_CONTAINMENT_PATTERNS) for p in paths),
        any(_matches_any(p, _RELEASE_REHEARSAL_PATTERNS) for p in paths),
        _compute_exclude_test_prefixes(paths, repo_root),
        f"{len(paths)} changed file(s)",
    )


def classify_raw_diff(raw: bytes) -> tuple[bool, str]:
    scope = classify_raw_diff_scope(raw)
    return scope.docs_only, scope.reason


def classify_ci_scope(
    event_name: str,
    head_ref: str,
    pr_head_sha: str,
    base_ref: str = "",
    repo_root: Path | None = None,
    *,
    github_ref: str = "",
    github_ref_name: str = "",
    github_ref_type: str = "",
) -> CIScope:
    if event_name != "pull_request":
        return _full_run_scope(f"non-pull_request event: {event_name or '<empty>'}")
    if github_ref_type.lower() == "tag" or any(_is_release_ref(r) for r in (head_ref, base_ref, github_ref, github_ref_name)):
        return _full_run_scope(f"release ref ({head_ref} -> {base_ref})")
    if not _HEX_SHA_RE.match(pr_head_sha):
        return _full_run_scope("invalid PR head SHA")
    resolved_root = repo_root if repo_root is not None else Path.cwd()
    cwd = str(resolved_root)
    try:
        parents = subprocess.check_output(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd=cwd, text=True).strip().split()
        if len(parents) != 3 or not all(_HEX_SHA_RE.match(p) for p in parents) or parents[2] != pr_head_sha:
            return _full_run_scope("HEAD is not a 2-parent merge commit matching PR head SHA")
        raw = subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-renames", "--raw", "-z", parents[1], parents[0], "--"], cwd=cwd)
    except (OSError, subprocess.CalledProcessError):
        return _full_run_scope("git inspection failed")
    return classify_raw_diff_scope(raw, repo_root=resolved_root)


def classify_pull_request(
    event_name: str, head_ref: str, pr_head_sha: str, base_ref: str = "", repo_root: Path | None = None
) -> tuple[bool, str]:
    scope = classify_ci_scope(event_name, head_ref, pr_head_sha, base_ref=base_ref, repo_root=repo_root)
    return scope.docs_only, scope.reason


def format_github_outputs(scope: CIScope) -> list[str]:
    if not all(prefix in _ALLOWED_EXCLUDE_PREFIX_SET for prefix in scope.exclude_test_prefixes):
        scope = _full_run_scope("non-allowlisted exclude prefix")
    validated = " ".join(p for p in ALLOWED_EXCLUDE_TEST_PREFIXES if p in scope.exclude_test_prefixes)
    return [
        f"docs_only={_bool_str(scope.docs_only)}",
        f"run_board={_bool_str(scope.run_board)}",
        f"run_graph_containment={_bool_str(scope.run_graph_containment)}",
        f"run_release_rehearsal={_bool_str(scope.run_release_rehearsal)}",
        f"exclude_test_prefixes={validated}",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-outputs", action="store_true", help="Emit all CI scope outputs instead of legacy docs_only only.")
    args = parser.parse_args(argv)
    scope = classify_ci_scope(
        os.environ.get("EVENT_NAME", ""), os.environ.get("HEAD_REF", ""), os.environ.get("PR_HEAD_SHA", ""), os.environ.get("BASE_REF", ""),
        github_ref=os.environ.get("GITHUB_REF", ""), github_ref_name=os.environ.get("GITHUB_REF_NAME", ""), github_ref_type=os.environ.get("GITHUB_REF_TYPE", ""),
    )
    all_lines = format_github_outputs(scope)
    print(f"ci scope: {' '.join(all_lines)} ({scope.reason})", file=sys.stderr)
    for line in (all_lines if args.all_outputs else all_lines[:1]):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
