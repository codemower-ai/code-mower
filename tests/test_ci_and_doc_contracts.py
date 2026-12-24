"""Zero-drift contract tests for CI test references and canonical CLI docs."""

from __future__ import annotations

import ast
import contextlib
import io
import re
import shlex
import sys
import tempfile
import unittest
from collections.abc import Iterable, Sequence
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower import cli, init as code_mower_init  # noqa: E402

CI_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
CLASSIFY_CI_SCOPE_PATH = ROOT / "scripts" / "classify_ci_scope.py"
TEST_FILE_RE = re.compile(r"^/?(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]+\.py$")
LITERAL_TEST_FILE_RE = re.compile(r"(?<![A-Za-z0-9_./-])/?(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]+\.py\b")
DOTTED_TEST_RE = re.compile(
    r"^((?:[a-z_][a-z0-9_]*\.)*test_[A-Za-z0-9_]+)(?:\.[A-Z][A-Za-z0-9_]*(?:\.test_[A-Za-z0-9_]*)?)?$"
)
MAX_CHOICE_EXPANSIONS = 32
IGNORED_TEST_FILENAMES = frozenset({"run_unittest_parallel.py"})
CANONICAL_DOCS = (
    "README.md",
    "docs/try-in-10-minutes.md",
    "docs/install.md",
    "docs/v2-zero-workflow-onboarding.md",
    "docs/launch-command-surface.md",
    "docs/quickstart.md",
)
TOP_LEVEL_FLAGS = frozenset({"--version", "--help", "-h", "--help-all"})
REMOVED_INIT_FLAGS = frozenset(
    {"--easy", "--thin", "--legacy-v1", "--interactive", "--with", "--graphify", "--add-repo"}
)
SHELL_FENCE_LANGS = frozenset({"", "sh", "bash", "shell", "zsh", "console", "shell-session", "terminal"})
SHELL_SEPARATORS = frozenset({"&&", "||", ";", "|", "&"})
FENCE_RE = re.compile(r"^[ \t]*(```+|~~~+)[ \t]*([^\s`~]*)(.*)$")
TABLE_CMD_RE = re.compile(r"^\|\s*`(code-mower(?:\s+[^`]+)?)`\s*\|")
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
CHOICE_PLACEHOLDER_RE = re.compile(r"<([^<>|\s]+(?:\|[^<>|\s]+)+)>")
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")


def _strip_shell_comment(line: str) -> str:
    """Strip an unquoted shell comment starting at a word boundary before ``shlex`` tokenization."""
    quote, escaped = None, False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote is not None:
            quote = None if ch == quote else quote
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line


def _join_shell_lines(block: str) -> list[str]:
    lines, buf = [], ""
    for raw in block.splitlines():
        cleaned = _strip_shell_comment(raw.strip())
        if not buf and not cleaned:
            continue
        if (len(cleaned) - len(cleaned.rstrip("\\"))) % 2 == 1:
            buf += cleaned[:-1] + " "
        else:
            if combined := (buf + cleaned).strip():
                lines.append(combined)
            buf = ""
    if buf.strip():
        lines.append(buf.strip())
    return lines


def _split_shell_segments(line: str) -> list[list[str]]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments, current = [], []
    for token in lexer:
        if token in SHELL_SEPARATORS:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _opt_value(tokens: Sequence[str], names: set[str], default: str) -> str:
    value = default
    for idx, tok in enumerate(tokens):
        if tok in names and idx + 1 < len(tokens):
            value = tokens[idx + 1]
        elif any(tok.startswith(f"{name}=") for name in names):
            value = tok.split("=", 1)[1]
    return value


def _is_discoverable_under(path: Path, root: Path) -> bool:
    if any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(root).parts):
        return False
    parent = path.parent
    while parent != root:
        if not (parent / "__init__.py").is_file():
            return False
        parent = parent.parent
    return True


def _resolve_pattern_module(base: str, pattern: str, repo_root: Path | None, *, allow_nested: bool = False) -> str:
    direct = (Path(base) / pattern).as_posix()
    if Path(pattern).is_absolute() or "\\" in pattern or ".." in Path(pattern).parts or (not allow_nested and "/" in pattern):
        return f"{direct}#invalid_pattern"
    if repo_root is None or Path(base).is_absolute():
        return direct
    root_res, base_dir = repo_root.resolve(), (repo_root / base).resolve()
    if not base_dir.is_relative_to(root_res) or not base_dir.is_dir():
        return direct
    matches = sorted(
        p.resolve().relative_to(root_res).as_posix()
        for p in base_dir.rglob(pattern)
        if p.is_file() and p.resolve().is_relative_to(base_dir) and _is_discoverable_under(p.resolve(), base_dir)
    )
    if matches:
        return matches[0]
    return f"{direct}#undiscoverable" if (cand := (base_dir / pattern).resolve()).is_relative_to(base_dir) and cand.is_file() else direct


def extract_workflow_test_modules(workflow_text: str, *, repo_root: Path | None = ROOT) -> set[str]:
    """Extract repo-relative test file paths from workflow ``run`` blocks using each runner's start dir."""
    data = yaml.safe_load(workflow_text)
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
        raise ValueError("workflow YAML must define a top-level 'jobs' mapping")
    paths: set[str] = set()
    for job in data["jobs"].values():
        if not isinstance(job, dict) or job.get("steps") is None:
            continue
        if not isinstance(job["steps"], list):
            raise ValueError("workflow job 'steps' must be a list")
        job_pp = str((job.get("env") or {}).get("PYTHONPATH", "")) if isinstance(job.get("env"), dict) else ""
        for step in job["steps"]:
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            step_pp = str((step.get("env") or {}).get("PYTHONPATH", job_pp)) if isinstance(step.get("env"), dict) else job_pp
            for line in _join_shell_lines(step["run"]):
                if "test_" not in line:
                    continue
                try:
                    segments = _split_shell_segments(line)
                except ValueError:
                    continue
                for tokens in segments:
                    env: dict[str, str] = {"PYTHONPATH": step_pp} if step_pp else {}
                    idx = 0
                    while idx < len(tokens) and ENV_ASSIGN_RE.match(tokens[idx]):
                        k, v = tokens[idx].split("=", 1)
                        env[k] = v
                        idx += 1
                    cmd = tokens[idx:]
                    if any(tok.endswith("run_unittest_parallel.py") for tok in cmd):
                        base = _opt_value(cmd, {"--start-dir", "-s"}, "tests")
                        pattern = _opt_value(cmd, {"--pattern", "-p"}, "")
                        if pattern and TEST_FILE_RE.match(pattern) and Path(pattern).name not in IGNORED_TEST_FILENAMES:
                            paths.add(_resolve_pattern_module(base, pattern, repo_root, allow_nested=True))
                        skip_next = False
                        for tok in cmd:
                            if skip_next:
                                skip_next = False
                                continue
                            if tok in {"--pattern", "-p", "--start-dir", "-s"}:
                                skip_next = True
                                continue
                            if tok.startswith(("--pattern=", "-p=", "--start-dir=", "-s=")):
                                continue
                            cand = tok.split("=", 1)[1] if tok.startswith("--modules=") else tok
                            if TEST_FILE_RE.match(cand) and Path(cand).name not in IGNORED_TEST_FILENAMES:
                                rel = (Path(base) / cand).as_posix()
                                if repo_root is not None and not Path(base).is_absolute() and (base_dir := (repo_root / base).resolve()).is_relative_to(repo_root.resolve()) and (cand_path := (base_dir / cand).resolve()).is_file() and not (cand_path.is_relative_to(base_dir) and _is_discoverable_under(cand_path, base_dir)):
                                    paths.add(f"{rel}#undiscoverable")
                                else:
                                    paths.add(rel)
                    elif "unittest" in cmd:
                        if "discover" in cmd:
                            base = _opt_value(cmd, {"-s", "--start-directory"}, ".")
                            pattern = _opt_value(cmd, {"-p", "--pattern"}, "")
                            if pattern and TEST_FILE_RE.match(pattern):
                                paths.add(_resolve_pattern_module(base, pattern, repo_root))
                        else:
                            raw_pp = env.get("PYTHONPATH", "")
                            search_dirs = list(dict.fromkeys([*(seg or "." for seg in raw_pp.split(":")), "."])) if raw_pp else ["."]
                            for tok in cmd[cmd.index("unittest") + 1 :]:
                                if tok.startswith("-"):
                                    continue
                                if TEST_FILE_RE.match(tok):
                                    paths.add(Path(tok).as_posix())
                                elif m := DOTTED_TEST_RE.match(tok):
                                    rel_mod = m.group(1).replace(".", "/") + ".py"
                                    cands = list(dict.fromkeys((Path(d) / rel_mod).as_posix() for d in search_dirs))
                                    paths.add(next((c for c in cands if repo_root is not None and (repo_root / c).is_file()), cands[0]))
    return paths


def extract_python_literal_test_modules(source_text: str) -> set[str]:
    """Extract literal ``test_<name>.py`` filenames (under ``tests/``) from Python string constants."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source_text)):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        for match in LITERAL_TEST_FILE_RE.findall(node.value):
            norm = Path(match).as_posix()
            if Path(norm).name in IGNORED_TEST_FILENAMES:
                continue
            found.add(norm if (norm.startswith("tests/") or Path(norm).is_absolute()) else f"tests/{norm}")
    return found


def find_missing_test_modules(paths: Iterable[str], repo_root: Path) -> list[str]:
    root_res = repo_root.resolve()
    return sorted(
        rel for rel in set(paths)
        if Path(rel).is_absolute() or not (p := (repo_root / rel).resolve()).is_relative_to(root_res) or not p.is_file()
    )


def _expand_choice_placeholders(line: str, *, max_expansions: int = MAX_CHOICE_EXPANSIONS) -> list[str]:
    """Expand ``<a|b|...>`` choice placeholders up to ``max_expansions`` (fail closed if exceeded)."""
    pending, expanded = [line], []
    while pending:
        cur = pending.pop(0)
        if match := CHOICE_PLACEHOLDER_RE.search(cur):
            alts = match.group(1).split("|")
            if len(expanded) + len(pending) + len(alts) > max_expansions:
                raise ValueError(f"choice placeholder expansion exceeds limit ({max_expansions}): {line!r}")
            pending.extend(cur[: match.start()] + alt + cur[match.end() :] for alt in alts)
        else:
            expanded.append(cur)
    return expanded


def _extract_code_mower_commands(line: str) -> list[list[str]]:
    """Split shell pipelines/lists and normalize ``[$] [ENV=1 ...] [path/]code-mower`` commands."""
    cleaned = _strip_shell_comment(line.strip())
    if "code-mower" not in cleaned:
        return []
    if cleaned.startswith("$ "):
        cleaned = cleaned[2:].lstrip()
    commands: list[list[str]] = []
    for seg in _split_shell_segments(cleaned):
        idx = 0
        while idx < len(seg) and ENV_ASSIGN_RE.match(seg[idx]):
            idx += 1
        if idx < len(seg) and (seg[idx] == "code-mower" or seg[idx].endswith("/code-mower")):
            commands.append(["code-mower", *seg[idx + 1 :]])
    return commands


def extract_doc_cli_commands(markdown_text: str) -> list[list[str]]:
    """Extract tokenized ``code-mower`` commands from shell fences, tables, and inline init spans."""
    raw_entries: list[tuple[str, bool]] = []
    fence_marker: str | None = None
    in_shell, continuation = False, ""
    for raw in markdown_text.splitlines():
        if match := FENCE_RE.match(raw):
            marker, info, tail = match.group(1), match.group(2).lower(), match.group(3)
            if fence_marker is None:
                fence_marker, in_shell, continuation = marker, info in SHELL_FENCE_LANGS, ""
            elif marker[0] == fence_marker[0] and len(marker) >= len(fence_marker) and not info and not tail.strip():
                if continuation.strip():
                    raw_entries.append((continuation.strip(), False))
                fence_marker, in_shell, continuation = None, False, ""
            continue
        if fence_marker is not None:
            if not in_shell:
                continue
            cleaned = _strip_shell_comment(raw.strip())
            if not continuation and not cleaned:
                continue
            if (len(cleaned) - len(cleaned.rstrip("\\"))) % 2 == 1:
                continuation += cleaned[:-1] + " "
            else:
                if combined := (continuation + cleaned).strip():
                    raw_entries.append((combined, False))
                continuation = ""
            continue
        table_cmd = m.group(1).strip() if (m := TABLE_CMD_RE.match(raw.strip())) else None
        if table_cmd:
            raw_entries.append((table_cmd, False))
        for span in INLINE_CODE_RE.findall(raw):
            cand = span.strip()
            if cand != table_cmd and "code-mower" in cand:
                raw_entries.append((cand, True))
    if fence_marker is not None:
        raise ValueError("unclosed fenced code block in Markdown document")
    commands: list[list[str]] = []
    for line, init_only in raw_entries:
        for expanded in _expand_choice_placeholders(line):
            for cmd in _extract_code_mower_commands(expanded):
                if not init_only or cmd[:2] == ["code-mower", "init"]:
                    commands.append(cmd)
    return commands


def validate_cli_command(tokens: Sequence[str]) -> str | None:
    """Validate a tokenized ``code-mower`` command offline against ``code_mower.cli``."""
    if not tokens or tokens[0] != "code-mower":
        return f"not a code-mower command: {list(tokens)!r}"
    if len(tokens) == 1:
        return None
    subcommand = tokens[1]
    if subcommand in TOP_LEVEL_FLAGS:
        return None if len(tokens) == 2 else f"unexpected trailing args after {subcommand}: {list(tokens)!r}"
    if subcommand not in cli.COMMAND_HANDLERS:
        return f"unknown top-level subcommand {subcommand!r} in {' '.join(tokens)!r}"
    if subcommand != "init":
        return None
    rest = list(tokens[2:])
    if rest[:1] in (["auth"], ["project-context"]):
        return f"unsupported init submode {rest[0]!r} in offline doc check: {' '.join(tokens)!r}"
    if any(arg in {"-h", "--help", "--help-all"} for arg in rest):
        return None if rest in (["-h"], ["--help"]) else f"unexpected args with help: {' '.join(tokens)!r}"
    called: list[object] = []

    def _fake_init_v2(parsed_args: object) -> None:
        if getattr(parsed_args, "apply", False) and getattr(parsed_args, "dry_run", False):
            raise ValueError("choose either --dry-run or --apply")
        called.append(parsed_args)

    def _forbid(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("side-effecting init submode must not execute during offline validation")

    output = io.StringIO()
    with (
        mock.patch.object(code_mower_init, "_init_v2", side_effect=_fake_init_v2),
        mock.patch.object(code_mower_init, "_auth_main", side_effect=_forbid),
        mock.patch.object(cli.code_mower_work_orders, "project_context_main", side_effect=_forbid),
        contextlib.redirect_stdout(output),
        contextlib.redirect_stderr(output),
    ):
        try:
            rc = cli.main(["init", *rest])
        except SystemExit as exc:
            return None if exc.code in (0, None) else f"init parse failed for {' '.join(tokens)!r}: {output.getvalue().strip() or exc.code}"
    return None if rc == 0 and called else f"init rejected {' '.join(tokens)!r}: {output.getvalue().strip() or f'rc={rc}'}"


class CIWorkflowTestContractTests(unittest.TestCase):
    def test_ci_workflow_and_scope_classifier_test_modules_exist(self) -> None:
        ci_mods = extract_workflow_test_modules(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(ci_mods), 10, msg=f"expected >=10 CI test modules, got {sorted(ci_mods)}")
        self.assertIn("tests/test_container_runtime.py", ci_mods)
        self.assertEqual(find_missing_test_modules(ci_mods, ROOT), [])
        scope_mods = extract_python_literal_test_modules(CLASSIFY_CI_SCOPE_PATH.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(scope_mods), 1)
        self.assertEqual(find_missing_test_modules(scope_mods, ROOT), [])

    def test_workflow_helper_resolves_runner_start_dirs_and_catches_missing_modules(self) -> None:
        synthetic = (
            "name: Synthetic CI\njobs:\n  unit:\n    steps:\n      - run: |\n"
            "          python scripts/run_unittest_parallel.py --modules test_present_ok.py tests/test_present_ok.py\n"
            "          python -m unittest discover -s tests/sub -p test_present_ok.py\n"
            "          PYTHONPATH=tests python -m unittest test_present_ok.OkTests.test_case test_missing_dotted.DocTests.test_case\n"
        )
        modules = extract_workflow_test_modules(synthetic)
        self.assertEqual(
            modules,
            {"tests/test_present_ok.py", "tests/tests/test_present_ok.py", "tests/sub/test_present_ok.py", "tests/test_missing_dotted.py"},
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            (repo_root / "tests").mkdir()
            (repo_root / "tests" / "test_present_ok.py").write_text("", encoding="utf-8")
            self.assertEqual(
                find_missing_test_modules(modules, repo_root),
                ["tests/sub/test_present_ok.py", "tests/test_missing_dotted.py", "tests/tests/test_present_ok.py"],
            )
        with self.assertRaises(ValueError):
            extract_workflow_test_modules("name: Missing Jobs\n")

    def test_equals_syntax_classifier_subdirs_and_multi_entry_pythonpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            (repo_root / "src").mkdir()
            (repo_root / "tests" / "sub").mkdir(parents=True)
            (repo_root / "tests" / "sub" / "__init__.py").write_text("", encoding="utf-8")
            (repo_root / "tests" / "no_init").mkdir()
            (repo_root / "tests" / "no_init" / "test_hidden.py").write_text("", encoding="utf-8")
            (repo_root / "tests" / "test_present_ok.py").write_text("", encoding="utf-8")
            (repo_root / "tests" / "sub" / "test_nested_ok.py").write_text("", encoding="utf-8")
            synthetic = (
                "name: Synthetic Extended\njobs:\n  unit:\n    steps:\n      - run: |\n"
                "          python scripts/run_unittest_parallel.py --modules=test_present_ok.py\n"
                "          python scripts/run_unittest_parallel.py --modules=sub/test_nested_ok.py\n"
                "          python scripts/run_unittest_parallel.py --pattern=test_nested_ok.py\n"
                "          python scripts/run_unittest_parallel.py --pattern=sub/test_nested_ok.py\n"
                "          python scripts/run_unittest_parallel.py -p test_nested_ok.py\n"
                "          python scripts/run_unittest_parallel.py --pattern=test_hidden.py\n"
                "          python scripts/run_unittest_parallel.py --modules=test_missing_eq.py\n"
                "          PYTHONPATH=src:tests python -m unittest test_present_ok.OkTests.test_case test_missing_pp.Cases\n"
                "          PYTHONPATH=src python -m unittest tests.sub.test_nested_ok.NestedTests\n"
                "          PYTHONPATH=:src python -m unittest tests.test_present_ok\n"
                "          PYTHONPATH=src: python -m unittest tests.sub.test_nested_ok\n"
            )
            modules = extract_workflow_test_modules(synthetic, repo_root=repo_root)
            self.assertEqual(
                modules,
                {"tests/test_present_ok.py", "tests/sub/test_nested_ok.py", "tests/test_hidden.py", "tests/test_missing_eq.py", "src/test_missing_pp.py"},
            )
            self.assertEqual(find_missing_test_modules(modules, repo_root), ["src/test_missing_pp.py", "tests/test_hidden.py", "tests/test_missing_eq.py"])
            escaped = extract_workflow_test_modules(
                "name: Escape\njobs:\n  u:\n    steps:\n      - run: python scripts/run_unittest_parallel.py -s .. -p test_present_ok.py\n",
                repo_root=repo_root / "tests",
            )
            self.assertEqual((escaped, find_missing_test_modules(escaped, repo_root / "tests")), ({"../test_present_ok.py"}, ["../test_present_ok.py"]))
            undisc = extract_workflow_test_modules(
                "name: Undisc\njobs:\n  u:\n    steps:\n      - run: python scripts/run_unittest_parallel.py --modules=no_init/test_hidden.py\n",
                repo_root=repo_root,
            )
            self.assertEqual(find_missing_test_modules(undisc, repo_root), ["tests/no_init/test_hidden.py#undiscoverable"])
        classifier_src = (
            'REFS = ("test_present_ok.py", "sub/test_nested_ok.py", "tests/test_present_ok.py", '
            '"tests/sub/test_nested_ok.py", "./tests/sub/test_nested_ok.py", "/etc/test_abs.py", "scripts/run_unittest_parallel.py")\n'
        )
        self.assertEqual(
            extract_python_literal_test_modules(classifier_src),
            {"tests/test_present_ok.py", "tests/sub/test_nested_ok.py", "/etc/test_abs.py"},
        )


class CanonicalDocCLIContractTests(unittest.TestCase):
    def test_canonical_docs_commands_are_valid_and_init_flags_parse(self) -> None:
        failures, init_count = [], 0
        for rel_path in CANONICAL_DOCS:
            doc_path = ROOT / rel_path
            self.assertTrue(doc_path.is_file(), msg=f"missing canonical doc: {rel_path}")
            commands = extract_doc_cli_commands(doc_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(commands), 1, msg=f"expected >=1 CLI command in {rel_path}")
            for tokens in commands:
                init_count += int(len(tokens) >= 2 and tokens[1] == "init")
                if error := validate_cli_command(tokens):
                    failures.append(f"{rel_path}: {error}")
        self.assertGreaterEqual(init_count, 20)
        self.assertEqual(failures, [], msg="\n".join(failures))

    def test_doc_contract_catches_removed_init_flags_inline_shell_forms_and_choices(self) -> None:
        synthetic = (
            "Run `FOO=1 .venv/bin/code-mower init --easy` or `cd repo && code-mower init --preset <solo|bogus> --<apply|bogus-flag>`.\n"
            "```\ncd repo && code-mower init --easy\n```\n"
            "```zsh\nFOO=1 .venv/bin/code-mower init --thin\n"
            "code-mower init \\\n  --preset team --unknown-flag\ncode-mower nonexistent-subcommand --json\n```\n"
        )
        commands = extract_doc_cli_commands(synthetic)
        errors = [validate_cli_command(cmd) for cmd in commands]
        self.assertEqual(len(commands), 9)
        self.assertIsNone(errors[1])  # valid 'solo' + '--apply' combination
        for idx, expected in (
            (0, "--easy"), (2, "--bogus-flag"), (3, "bogus"), (4, "bogus"),
            (5, "--easy"), (6, "--thin"), (7, "--unknown-flag"), (8, "nonexistent-subcommand"),
        ):
            self.assertIn(expected, errors[idx] or "")
        for flag in sorted(REMOVED_INIT_FLAGS):
            with self.subTest(flag=flag):
                self.assertIsNotNone(validate_cli_command(["code-mower", "init", flag]))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "should-not-write.env"
            self.assertIsNotNone(validate_cli_command(["code-mower", "init", "auth", "gemini", "--force", "--path", str(target)]))
            self.assertIsNotNone(validate_cli_command(["code-mower", "init", "project-context", "--project-name", "X"]))
            self.assertFalse(target.exists())

    def test_doc_contract_handles_chaining_comments_continuations_vars_hashes_and_fences(self) -> None:
        valid = (
            "Preview `code-mower init --preset <solo|team|regulated>` first.\n```console\n"
            "$ code-mower init \\\n  --preset team --apply --output-dir \"$OUT_DIR\" && code-mower smoke # don't fail\n"
            "code-mower init --preset solo; code-mower doctor #preview\n"
            "code-mower plan from-github-issue owner/repo#123 --post\n"
            "code-mower plan from-issue --title \"#123\" # quoted hash stays\n```\n"
        )
        commands = extract_doc_cli_commands(valid)
        self.assertEqual(len(commands), 9)
        self.assertEqual([c[3] for c in commands[:3]], ["solo", "team", "regulated"])
        self.assertEqual(commands[4], ["code-mower", "smoke"])
        self.assertEqual(commands[6], ["code-mower", "doctor"])
        self.assertIn("owner/repo#123", commands[7])
        self.assertIn("#123", commands[8])
        for cmd in commands:
            self.assertIsNone(validate_cli_command(cmd), msg=cmd)
        with self.assertRaises(ValueError):
            extract_doc_cli_commands("```bash\ncode-mower init --preset team\n")
        with self.assertRaises(ValueError):
            _expand_choice_placeholders("code-mower init " + " ".join("<a|b>" for _ in range(6)))


if __name__ == "__main__":
    unittest.main()
