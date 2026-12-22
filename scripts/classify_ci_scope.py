#!/usr/bin/env python3
"""Fail-closed classifier for pull request CI scope and fast-paths."""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_TAG_RE = re.compile(r"^v[0-9]", re.IGNORECASE)
_RELEASE_MOD_ITEM_RE = re.compile(r"^\s+-\s+([A-Za-z0-9_./-]+)\s*(?:#.*)?$")
_ROOT_EXACT_DOCS = frozenset({"LICENSE", "NOTICE"})
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_DYNAMIC_IMPORT_NAMES = frozenset({"import_module", "__import__", "spec_from_file_location"})
_ALWAYS_FULL_SCOPE_PATHS = frozenset({
    ".github/workflows/ci.yml", "scripts/classify_ci_scope.py", "scripts/run_unittest_parallel.py", "pyproject.toml",
})
_STATIC_DYNAMIC_DISPATCH: dict[tuple[str, str, tuple[str, ...]], tuple[tuple[str, ...], tuple[str, ...]]] = {
    ("code_mower.adapters", "import_module", ("module_name",)): ((), ("code_mower.adapters",)),
    ("code_mower.lane_configs", "import_module", ("module_name",)): ((), ("code_mower.lane_configs",)),
    ("code_mower.audit_labeler_lib", "spec_from_file_location", ("'_code_mower_src_decisions'", "src_mod")): (("code_mower.decisions",), ()),
    ("code_mower.migration_install", "import_module", ("module_name",)): (("code_mower.release_readiness",), ()),
    ("code_mower.cli", "import_module", ("plugin.target_for_command(command)[0]",)): (("code_mower.integration_plugins",), ()),
}
ALLOWED_EXCLUDE_TEST_PREFIXES: tuple[str, ...] = (
    "test_acp", "test_context_graph", "test_jira", "test_release_campaigns", "test_slack",
)
_ALLOWED_EXCLUDE_PREFIX_SET = frozenset(ALLOWED_EXCLUDE_TEST_PREFIXES)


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
    return bool(path) and path == path.strip() and "\\" not in path and not any(ord(c) < 32 or ord(c) == 127 for c in path) and not any(p in {"", ".", ".."} for p in path.split("/"))


def is_docs_only_path(path: str) -> bool:
    parts = path.split("/")
    if not _is_safe_repo_path(path) or any(p.startswith(".") for p in parts):
        return False
    if len(parts) == 1:
        return path in _ROOT_EXACT_DOCS or (path.endswith(".md") and len(path) > 3)
    return parts[0] == "docs" and (path == "docs/docs-manifest.yml" or (parts[-1].endswith(".md") and len(parts[-1]) > 3))


def _is_release_ref(ref: str) -> bool:
    return bool(ref) and (ref.lower().startswith(("release/", "release-", "refs/heads/release/", "refs/heads/release-", "refs/tags/v")) or bool(_RELEASE_TAG_RE.match(ref)))


def _path_to_module(path: Path, base: Path) -> str:
    rel = path.relative_to(base).with_suffix("")
    return ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)


def _is_visible_rel(path: Path, base: Path) -> bool:
    return not any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(base).parts)


def _collect_unshadowed_str_consts(tree: ast.Module) -> dict[str, str]:
    top_consts, blocked, top_assigns = {}, set(), set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str) and name not in top_consts and name not in blocked:
                top_consts[name] = stmt.value.value
                top_assigns.add(id(stmt.targets[0]))
            else:
                blocked.add(name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and id(node) not in top_assigns:
            blocked.add(node.id)
        elif isinstance(node, ast.arg):
            blocked.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            blocked.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            blocked.update((a.asname or a.name.split(".", 1)[0]) for a in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            blocked.add(node.name)
    return {k: v for k, v in top_consts.items() if k not in blocked}


def _resolve_dynamic_arg(expr: ast.expr | None, consts: dict[str, str]) -> tuple[str | None, str | None]:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str) and not expr.value.startswith("."):
        return expr.value, None
    if isinstance(expr, ast.Name) and expr.id in consts and not consts[expr.id].startswith("."):
        return consts[expr.id], None
    if isinstance(expr, ast.JoinedStr) and expr.values:
        chunks = [
            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str)
            else (consts[v.value.id] if isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name) and v.value.id in consts else None)
            for v in expr.values
        ]
        if all(c is not None for c in chunks) and not (joined := "".join(chunks)).startswith("."):  # type: ignore[arg-type]
            return joined, None
        first = expr.values[0]
    elif isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        first = expr.left
    else:
        return None, None
    return (None, first.value[:-1]) if isinstance(first, ast.Constant) and isinstance(first.value, str) and first.value.startswith("code_mower.") and first.value.endswith(".") else (None, None)


def _parse_module_imports(
    path: Path, mod: str, pkg: str, dynamic_dispatch: dict[tuple[str, str, tuple[str, ...]], tuple[tuple[str, ...], tuple[str, ...]]]
) -> tuple[set[str], set[str], bool]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    consts = _collect_unshadowed_str_consts(tree)
    dyn_aliases: dict[str, str] = {n: n for n in _DYNAMIC_IMPORT_NAMES}
    imports, prefixes, opaque = set(), set(), False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level > 0:
                if (keep := len(pkg_parts := (pkg.split(".") if pkg else [])) - node.level + 1) < 0:
                    raise ValueError(f"invalid relative import in {path}")
                base = ".".join([*pkg_parts[:keep], *(base.split(".") if base else [])])
            if base:
                imports.add(base)
                imports.update(f"{base}.{a.name}" for a in node.names if a.name != "*")
            if node.level == 0 and node.module in {"importlib", "importlib.util", "builtins"}:
                dyn_aliases.update({a.asname or a.name: a.name for a in node.names if a.name in _DYNAMIC_IMPORT_NAMES})
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            rhs = node.value
            if (canon := dyn_aliases.get(rhs.id if isinstance(rhs, ast.Name) else (rhs.attr if isinstance(rhs, ast.Attribute) else ""))):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                dyn_aliases.update({tgt.id: canon for tgt in targets if isinstance(tgt, ast.Name)})
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if (canon := dyn_aliases.get(fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else ""), "")) in _DYNAMIC_IMPORT_NAMES:
                exact, pfx = (None, None) if canon == "spec_from_file_location" else _resolve_dynamic_arg(node.args[0] if node.args else None, consts)
                if exact:
                    imports.add(exact)
                elif pfx:
                    prefixes.add(pfx)
                elif not node.keywords and (call_key := (mod, canon, tuple(ast.unparse(a) for a in node.args))) in dynamic_dispatch:
                    imports.update(dynamic_dispatch[call_key][0])
                    prefixes.update(dynamic_dispatch[call_key][1])
                else:
                    opaque = True
    return imports, prefixes, opaque


def _resolve_imports(raw_imports: set[str], raw_prefixes: set[str], known_mods: set[str]) -> set[str]:
    resolved: set[str] = set()
    for imp in raw_imports | raw_prefixes:
        parts = imp.split(".")
        resolved.update(c for i in range(1, len(parts) + 1) if (c := ".".join(parts[:i])) in known_mods)
    for pfx in raw_prefixes:
        resolved.update(m for m in known_mods if m.startswith(pfx + "."))
    return resolved


def _load_release_required_paths(repo_root: Path) -> frozenset[str] | None:
    rel_yml = repo_root / "release.yml"
    if not rel_yml.is_file():
        return frozenset()
    try:
        lines = rel_yml.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    in_section, required = False, set()
    for line in lines:
        if not (stripped := line.strip()) or stripped.startswith("#"):
            continue
        if not in_section:
            in_section = line == "required_modules:"
            continue
        if not line[0].isspace():
            break
        if not (match := _RELEASE_MOD_ITEM_RE.match(line)) or not _is_safe_repo_path(item := match.group(1)):
            return None
        required.add(f"src/code_mower/{item}")
    return frozenset(required) if required else None


def _build_dynamic_dispatch(src_root: Path) -> dict[tuple[str, str, tuple[str, ...]], tuple[tuple[str, ...], tuple[str, ...]]] | None:
    dispatch = dict(_STATIC_DYNAMIC_DISPATCH)
    if (plugins_py := src_root / "code_mower" / "integration_plugins.py").is_file():
        try:
            tree = ast.parse(plugins_py.read_text(encoding="utf-8"), filename=str(plugins_py))
        except (OSError, UnicodeDecodeError, SyntaxError):
            return None
        dispatch[("code_mower.integration_plugins", "import_module", ("module_path",))] = (tuple(sorted({n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.startswith("code_mower.")})), ())
    return dispatch


def _classify_code_scope(paths: list[str], repo_root: Path | None) -> tuple[bool, bool, bool, tuple[str, ...]]:
    if repo_root is None or any(p in _ALWAYS_FULL_SCOPE_PATHS for p in paths):
        return True, True, True, ()
    src_root, tests_dir, scripts_dir = repo_root / "src", repo_root / "tests", repo_root / "scripts"
    if not (src_root / "code_mower").is_dir() or not tests_dir.is_dir() or (dynamic_dispatch := _build_dynamic_dispatch(src_root)) is None:
        return True, True, True, ()

    changed_mods, changed_paths, changed_test_stems = set(), frozenset(paths), set()
    only_scoped_py, has_non_py_code = True, False
    for path in paths:
        parts = path.split("/")
        if path.startswith("src/code_mower/") and path.endswith(".py"):
            rel = Path(path[4:]).with_suffix("")
            changed_mods.add(".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts))
        elif len(parts) == 2 and parts[0] == "tests" and parts[1].startswith("test_") and path.endswith(".py"):
            changed_test_stems.add(parts[1][:-3])
            changed_mods.add(parts[1][:-3])
        elif len(parts) == 2 and parts[0] == "scripts" and path.endswith(".py"):
            changed_mods.update((f"scripts.{parts[1][:-3]}", parts[1][:-3]))
            only_scoped_py = False
        else:
            only_scoped_py, has_non_py_code = False, True

    mod_files = {_path_to_module(p, src_root): p for p in (src_root / "code_mower").rglob("*.py") if _is_visible_rel(p, src_root)}
    for p in tests_dir.rglob("*.py"):
        if _is_visible_rel(p, tests_dir) and (mod := _path_to_module(p, tests_dir)):
            mod_files.setdefault(mod, p)
    for p in (scripts_dir.glob("*.py") if scripts_dir.is_dir() else ()):
        mod_files[f"scripts.{p.stem}"] = p
        mod_files.setdefault(p.stem, p)
    known_mods, cache = set(mod_files) | changed_mods, {}

    def load_deps(mod: str, py_file: Path) -> tuple[set[str], bool] | None:
        key = str(py_file)
        if key not in cache:
            pkg = mod if py_file.name == "__init__.py" else (mod.rsplit(".", 1)[0] if "." in mod else "")
            try:
                raw_imps, raw_pfxs, opaque = _parse_module_imports(py_file, mod, pkg, dynamic_dispatch)
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                cache[key] = None
            else:
                cache[key] = (_resolve_imports(raw_imps, raw_pfxs, known_mods), opaque)
        return cache[key]

    def seeds_affected(seed_files: list[Path]) -> bool:
        if any(sf.relative_to(repo_root).as_posix() in changed_paths for sf in seed_files) or not (existing := [p for p in seed_files if p.is_file()]):
            return True
        visited, stack = set(), []
        for sf in existing:
            mod = _path_to_module(sf, src_root) if sf.is_relative_to(src_root) else (_path_to_module(sf, tests_dir) if sf.is_relative_to(tests_dir) else f"scripts.{sf.stem}")
            if mod in changed_mods or (loaded := load_deps(mod, sf)) is None or loaded[1]:
                return True
            stack.extend(loaded[0])
        while stack:
            if (cur := stack.pop()) in changed_mods:
                return True
            if cur not in visited:
                visited.add(cur)
                if (target := mod_files.get(cur)) is not None:
                    if (loaded := load_deps(cur, target)) is None or loaded[1]:
                        return True
                    stack.extend(loaded[0] - visited)
        return False

    board_seeds = [
        scripts_dir / "qualify_board.py", tests_dir / "board_qualification_fixtures.py",
        tests_dir / "test_session_current.py", tests_dir / "test_role_eligibility.py",
        *sorted(p for p in tests_dir.rglob("test_board*.py") if _is_visible_rel(p, tests_dir)),
    ]
    rehearsal_seeds = [
        scripts_dir / "rehearse_release.py", scripts_dir / "fresh_clone_rehearsal.py",
        scripts_dir / "smoke_easy_mode.py", scripts_dir / "release_candidate.py", scripts_dir / "render_release.py",
        src_root / "code_mower" / "__init__.py", src_root / "code_mower" / "cli.py", src_root / "code_mower" / "versioning.py",
    ]
    release_required = _load_release_required_paths(repo_root)
    run_board = has_non_py_code or seeds_affected(board_seeds)
    run_graph = has_non_py_code or seeds_affected([tests_dir / "test_context_graph_lifecycle.py"])
    run_rehearsal = has_non_py_code or release_required is None or bool(changed_paths & release_required) or seeds_affected(rehearsal_seeds)
    excluded = tuple(
        prefix for prefix in ALLOWED_EXCLUDE_TEST_PREFIXES
        if only_scoped_py and not any(stem.startswith(prefix) for stem in changed_test_stems)
        and not seeds_affected(sorted(p for p in tests_dir.rglob(f"{prefix}*.py") if _is_visible_rel(p, tests_dir)))
    )
    return run_board, run_graph, run_rehearsal, excluded


def classify_raw_diff_scope(raw: bytes, repo_root: Path | None = None, *, include_all: bool = True) -> CIScope:
    if not raw or not raw.endswith(b"\x00"):
        return _full_run_scope("empty or malformed diff")
    tokens = raw[:-1].split(b"\x00")
    if len(tokens) % 2 != 0:
        return _full_run_scope("odd raw diff token count")
    paths, all_docs_only = [], True
    for idx in range(0, len(tokens), 2):
        try:
            fields, path = tokens[idx].decode("utf-8").split(" "), tokens[idx + 1].decode("utf-8")
        except UnicodeDecodeError:
            return _full_run_scope("non-utf8 diff entry")
        if len(fields) != 5 or not fields[0].startswith(":"):
            return _full_run_scope("malformed raw diff header")
        if not _is_safe_repo_path(path):
            return _full_run_scope(f"unsafe diff path: {path!r}")
        old_mode, new_mode, status = fields[0][1:], fields[1], fields[4]
        valid_regular = (status == "A" and old_mode == "000000" and new_mode in _REGULAR_FILE_MODES) or (
            status == "M" and old_mode == new_mode and new_mode in _REGULAR_FILE_MODES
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
    if not include_all:
        return _full_run_scope(f"{len(paths)} changed file(s)")
    run_board, run_graph, run_rehearsal, exclude = _classify_code_scope(paths, repo_root)
    return CIScope(False, run_board, run_graph, run_rehearsal, exclude, f"{len(paths)} changed file(s)")


def classify_raw_diff(raw: bytes) -> tuple[bool, str]:
    scope = classify_raw_diff_scope(raw, include_all=False)
    return scope.docs_only, scope.reason


def classify_ci_scope(
    event_name: str, head_ref: str, pr_head_sha: str, base_ref: str = "", repo_root: Path | None = None,
    *, github_ref: str = "", github_ref_name: str = "", github_ref_type: str = "", include_all: bool = True,
) -> CIScope:
    if event_name != "pull_request":
        return _full_run_scope(f"non-pull_request event: {event_name or '<empty>'}")
    if github_ref_type.lower() == "tag" or any(_is_release_ref(r) for r in (head_ref, base_ref, github_ref, github_ref_name)):
        return _full_run_scope(f"release ref ({head_ref} -> {base_ref})")
    if not _HEX_SHA_RE.match(pr_head_sha):
        return _full_run_scope("invalid PR head SHA")
    resolved_root = repo_root if repo_root is not None else Path.cwd()
    try:
        parents = subprocess.check_output(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd=str(resolved_root), text=True).strip().split()
        if len(parents) != 3 or not all(_HEX_SHA_RE.match(p) for p in parents) or parents[2] != pr_head_sha:
            return _full_run_scope("HEAD is not a 2-parent merge commit matching PR head SHA")
        raw = subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-renames", "--raw", "-z", parents[1], parents[0], "--"], cwd=str(resolved_root))
    except (OSError, subprocess.CalledProcessError):
        return _full_run_scope("git inspection failed")
    return classify_raw_diff_scope(raw, repo_root=resolved_root, include_all=include_all)


def classify_pull_request(
    event_name: str, head_ref: str, pr_head_sha: str, base_ref: str = "", repo_root: Path | None = None
) -> tuple[bool, str]:
    scope = classify_ci_scope(event_name, head_ref, pr_head_sha, base_ref=base_ref, repo_root=repo_root, include_all=False)
    return scope.docs_only, scope.reason


def format_github_outputs(scope: CIScope) -> list[str]:
    if not all(prefix in _ALLOWED_EXCLUDE_PREFIX_SET for prefix in scope.exclude_test_prefixes):
        scope = _full_run_scope("non-allowlisted exclude prefix")
    validated = " ".join(p for p in ALLOWED_EXCLUDE_TEST_PREFIXES if p in scope.exclude_test_prefixes)
    return [
        f"docs_only={_bool_str(scope.docs_only)}", f"run_board={_bool_str(scope.run_board)}",
        f"run_graph_containment={_bool_str(scope.run_graph_containment)}",
        f"run_release_rehearsal={_bool_str(scope.run_release_rehearsal)}", f"exclude_test_prefixes={validated}",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-outputs", action="store_true", help="Emit all CI scope outputs instead of legacy docs_only only.")
    args = parser.parse_args(argv)
    scope = classify_ci_scope(
        os.environ.get("EVENT_NAME", ""), os.environ.get("HEAD_REF", ""), os.environ.get("PR_HEAD_SHA", ""), os.environ.get("BASE_REF", ""),
        github_ref=os.environ.get("GITHUB_REF", ""), github_ref_name=os.environ.get("GITHUB_REF_NAME", ""), github_ref_type=os.environ.get("GITHUB_REF_TYPE", ""),
        include_all=args.all_outputs,
    )
    all_lines = format_github_outputs(scope)
    print(f"ci scope: {' '.join(all_lines)} ({scope.reason})", file=sys.stderr)
    print("\n".join(all_lines if args.all_outputs else all_lines[:1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
