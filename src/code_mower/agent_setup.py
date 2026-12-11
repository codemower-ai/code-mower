#!/usr/bin/env python3
"""Default AI builder detection, user config, and git hook setup (`code-mower agent`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from . import builder_lineage

AGENT_CONFIG_SCHEMA, AGENT_SETUP_SCHEMA, AGENT_STATUS_SCHEMA, AGENT_ERROR_SCHEMA = "code_mower.agent_config.v1", "code_mower.agent_setup.v1", "code_mower.agent_status.v1", "code_mower.agent_error.v1"
MANAGED_HOOK_MARKER, CONFIG_FILENAME, MAX_CONFIG_BYTES, EXIT_OK, EXIT_ERROR = "# CODE_MOWER_MANAGED_HOOK", "agent.json", 64 * 1024, 0, 2

_SAFE_BUILDER_RE, _HOOK_BUILDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$"), re.compile(r'^BUILDER="([a-z0-9][a-z0-9_-]*)"$', re.MULTILINE)
_SCISSOR_RE, _AUTOSQUASH_RE, _FALSY_ENV_VALUES = re.compile(r"-+ >8 -+"), re.compile(r"^(?:fixup|squash|amend)! "), frozenset({"", "0", "false"})
_HEURISTIC_EXACT = {
    "CLAUDECODE": "claude", "CLAUDE_CODE_ENTRYPOINT": "claude", "CODEX_SANDBOX": "codex", "CODEX_CI": "codex",
    "CODEX_THREAD_ID": "codex", "CURSOR_AGENT": "cursor", "CURSOR_TRACE_ID": "cursor",
    "DEVIN_SESSION_ID": "devin", "ANTIGRAVITY_SESSION_ID": "antigravity", "AGY_SESSION_ID": "antigravity",
}


class AgentSetupError(ValueError):
    """Expected configuration, detection, git, or hook setup error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def canonicalize_builder(raw: object) -> str:
    """Validate and normalize a single builder vendor alias."""
    if not isinstance(raw, str) or not raw.strip():
        raise AgentSetupError("UNKNOWN_BUILDER", "builder vendor must be a non-empty canonical provider name")
    from . import preflight
    try:
        canonical, _ = preflight.normalize_builder_vendor(raw)
        builder_lineage.normalize_builder_trailer_token(canonical)
    except (preflight.PreflightError, builder_lineage.ContractError) as exc:
        raise AgentSetupError("UNKNOWN_BUILDER", "unrecognized builder vendor; pass a canonical provider (e.g. antigravity, codex, claude, cursor, devin, human)") from exc
    if _SAFE_BUILDER_RE.fullmatch(canonical) is None:
        raise AgentSetupError("UNKNOWN_BUILDER", "resolved builder vendor contains unsupported characters")
    return canonical


def resolve_config_path(env: Mapping[str, str] | None = None) -> Path | None:
    """Resolve `${CODE_MOWER_CONFIG_DIR:-~/.config/code-mower}/agent.json` (`None` for isolated env without home)."""
    effective = os.environ if env is None else env
    home = str(effective.get("HOME") or effective.get("USERPROFILE") or "").strip()
    if explicit := str(effective.get("CODE_MOWER_CONFIG_DIR") or "").strip():
        base = (Path(home) / explicit[2:] if len(explicit) > 2 else Path(home)) if (explicit == "~" or explicit.startswith(("~/", "~\\"))) and home else Path(explicit).expanduser()
        return base / CONFIG_FILENAME
    return (Path.home() if env is None else Path(home)) / ".config" / "code-mower" / CONFIG_FILENAME if (env is None or home) else None


def _check_no_symlink(path: Path, code: str) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise AgentSetupError(code, f"refusing to write through symlink path: {path}")


def _atomic_write_text(path: Path, content: str, *, mode: int, dir_mode: int | None, symlink_code: str, write_code: str, error_msg: str) -> None:
    _check_no_symlink(path, symlink_code)
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, **({"mode": dir_mode} if dir_mode is not None else {}))
        _check_no_symlink(path, symlink_code)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as fh:
            tmp_path = Path(fh.name)
            os.chmod(tmp_path, mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise AgentSetupError(write_code, error_msg) from exc


def _read_agent_config(config_path: Path) -> str | None:
    _check_no_symlink(config_path, "INVALID_CONFIG")
    if not config_path.exists():
        return None
    try:
        if not config_path.is_file() or config_path.stat().st_size > MAX_CONFIG_BYTES:
            raise AgentSetupError("INVALID_CONFIG", "agent config path must be a regular file within size limit")
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except AgentSetupError:
        raise
    except (OSError, ValueError) as exc:
        raise AgentSetupError("INVALID_CONFIG", "unable to parse agent.json configuration") from exc
    if not isinstance(data, dict) or data.get("schema") != AGENT_CONFIG_SCHEMA:
        raise AgentSetupError("INVALID_CONFIG", f"agent.json must be a JSON object with schema {AGENT_CONFIG_SCHEMA!r}")
    return canonicalize_builder(data.get("builder"))


def _detect_heuristic_builder(env: Mapping[str, str]) -> str | None:
    matched = {canonicalize_builder(v) for k, val in env.items() if isinstance(val, str) and val.strip().lower() not in _FALSY_ENV_VALUES and (v := _HEURISTIC_EXACT.get(k)) is not None}
    if len(matched) > 1:
        raise AgentSetupError("AMBIGUOUS_BUILDER", f"multiple AI agent environments detected ({', '.join(sorted(matched))}); pass --builder or set CODE_MOWER_BUILDER")
    return next(iter(matched), None)


def resolve_default_builder(env: Mapping[str, str] | None = None) -> tuple[str | None, str]:
    """Resolve default builder in priority order: `CODE_MOWER_BUILDER` > live session sentinel > `agent.json`."""
    effective = os.environ if env is None else env
    if (env_builder := effective.get("CODE_MOWER_BUILDER")) is not None and env_builder.strip():
        return canonicalize_builder(env_builder), "env"
    if (detected := _detect_heuristic_builder(effective)) is not None:
        return detected, "heuristic"
    if (config_path := resolve_config_path(env)) is not None and (configured := _read_agent_config(config_path)) is not None:
        return configured, "config"
    return None, "none"


def write_agent_config(builder: str, *, env: Mapping[str, str] | None = None) -> Path:
    """Atomically write `agent.json` with `0o600` permissions."""
    canonical, config_path = canonicalize_builder(builder), resolve_config_path(env)
    if config_path is None:
        raise AgentSetupError("CONFIG_ERROR", "unable to determine config directory; set CODE_MOWER_CONFIG_DIR or HOME")
    payload = json.dumps({"schema": AGENT_CONFIG_SCHEMA, "builder": canonical}, indent=2, sort_keys=True) + "\n"
    _atomic_write_text(config_path, payload, mode=0o600, dir_mode=0o700, symlink_code="INVALID_CONFIG", write_code="CONFIG_ERROR", error_msg="failed to write agent.json configuration")
    return config_path


def render_commit_msg_hook(builder: str, *, python_executable: str | None = None) -> str:
    """Render a minimal POSIX `commit-msg` hook delegating to Python at commit time."""
    canonical, py_bin = canonicalize_builder(builder), shlex.quote(python_executable or sys.executable)
    return f"#!/bin/sh\n{MANAGED_HOOK_MARKER}\n# Managed by `code-mower agent setup --install-hook`.\nset -eu\nBUILDER=\"{canonical}\"\nexec {py_bin} -m code_mower.cli agent apply-commit-msg \"${{1:-}}\" --fallback-builder \"$BUILDER\"\n"


def _split_raw_lines(raw: bytes) -> list[str]:
    parts = raw.split(b"\n") if raw else []
    return [p.rstrip(b"\r").decode("latin-1") for p in (parts[:-1] if parts and parts[-1] == b"" else parts)]


def _norm_body(lines: list[str], *, strip_comments: bool, comment_char: str) -> str:
    kept = [raw.rstrip(" \t") for raw in lines if not (strip_comments and raw.startswith(comment_char))]
    return "\n".join(ln for i, ln in enumerate(kept) if ln or (i > 0 and kept[i - 1])).strip("\n")


def _inspect_final_trailer_block(body_lines: list[str]) -> tuple[bool, set[str]]:
    paras: list[list[str]] = []
    for ln in body_lines:
        if ln.strip():
            paras[-1].append(ln) if paras and paras[-1] else paras.append([ln])
        elif paras and paras[-1]:
            paras.append([])
    if len(paras := [p for p in paras if p]) < 2:
        return False, set()
    unfolded: list[str] = []
    for ln in paras[-1]:
        if ln[:1] in {" ", "\t"} and ln.strip() and unfolded:
            unfolded[-1] = f"{unfolded[-1]} {ln.strip()}"
        elif builder_lineage._TRAILER_KEY_LINE_RE.match(ln):
            unfolded.append(ln.strip())
        else:
            return False, set()
    if any(not builder_lineage._BUILDER_TRAILER_RE.match(e) and not builder_lineage._TRAILER_LINE_RE.match(e) for e in unfolded):
        return False, set()
    builders: set[str] = set()
    for raw in builder_lineage.extract_commit_builder_trailers("subject\n\n" + "\n".join(paras[-1])):
        for part in raw.split(","):
            if tok := re.sub(r"[\s_]+", "-", part.strip().lower()):
                builders.add(tok)
                try:
                    builders.add(canonicalize_builder(tok))
                except AgentSetupError:
                    pass
    return True, builders


def _detect_comment_char(lines: list[str], raw_cc: str) -> str:
    if raw_cc != "auto":
        return raw_cc or "#"
    for ln in lines:
        if ln and ln[0] in "#;@!$%^&|:" and ln.startswith(f"{ln[0]} ") and _SCISSOR_RE.search(ln):
            return ln[0]
    nb = [ln for ln in lines if ln.strip()]
    if nb and nb[-1] and (c := nb[-1][0]) in "#;@!$%^&|:" and (all(ln.startswith(c) for ln in nb) or (len(nb) >= 2 and nb[-2].startswith(c))):
        return c
    return "#"


def _resolve_hook_builders(fallback_builder: str | None, env: Mapping[str, str] | None) -> list[str]:
    effective = os.environ if env is None else env
    try:
        if (env_builder := effective.get("CODE_MOWER_BUILDER")) is not None and env_builder.strip():
            from . import preflight
            return [canonicalize_builder(p) for p in preflight._parse_builder_list(env_builder)[0]]
        resolved, _ = resolve_default_builder(env=env)
    except Exception as exc:
        if (code := getattr(exc, "code", None)) in {"AMBIGUOUS_BUILDER", "UNKNOWN_BUILDER", "INVALID_CONFIG", "CONFIG_ERROR"}:
            print(f"code-mower commit-msg: skipped ({code}): {exc}", file=sys.stderr)
            return []
        raise
    return [resolved] if resolved is not None else ([canonicalize_builder(fallback_builder)] if fallback_builder else [])


def apply_commit_msg_hook(msg_file: Path | str, *, fallback_builder: str | None = None, repo_root: Path | str = ".", env: Mapping[str, str] | None = None) -> bool:
    """Apply `CODE_MOWER_BUILDER` trailer(s) to `msg_file` at commit time; returns True if modified."""
    msg_path, cwd = Path(msg_file), Path(repo_root).expanduser().resolve()
    if not str(msg_file).strip() or not msg_path.is_file() or not (builders := _resolve_hook_builders(fallback_builder, env)):
        return False
    if (gd_raw := _git_stdout(cwd, "rev-parse", "--git-dir")) and any(((Path(gd_raw) if Path(gd_raw).is_absolute() else cwd / gd_raw) / f).exists() for f in ("MERGE_HEAD", "SQUASH_MSG")):
        return False
    lines = _split_raw_lines(msg_path.read_bytes())
    if not (non_blank := [ln for ln in lines if ln.strip()]):
        return False
    cleanup = (_git_stdout(cwd, "config", "--get", "commit.cleanup") or "default").lower()
    cc = _detect_comment_char(lines, _git_stdout(cwd, "config", "--get", "core.commentString") or _git_stdout(cwd, "config", "--get", "core.commentChar") or "#").encode("utf-8").decode("latin-1")
    if all(ln.startswith(cc) for ln in non_blank) and (cleanup == "strip" or (cleanup == "default" and (len(non_blank) >= 2 or all(ln == cc or ln.startswith(f"{cc} ") for ln in non_blank)))):
        return False

    cut = len(lines)
    if cleanup == "scissors":
        cut = next((i for i, ln in enumerate(lines) if ln.startswith(f"{cc} ") and _SCISSOR_RE.search(ln)), len(lines))
    elif cleanup in {"strip", "default"}:
        cand_cut, idx = len(lines), len(lines) - 1
        while idx >= 0 and (not lines[idx].strip() or lines[idx].startswith(cc)):
            if lines[idx].startswith(cc):
                cand_cut = idx
            idx -= 1
        if cleanup == "strip":
            cut = cand_cut
        elif 0 < cand_cut < len(lines) and not lines[cand_cut - 1].strip():
            pre = lines[:cand_cut]
            while pre and not pre[-1].strip():
                pre.pop()
            if all(_inspect_final_trailer_block(pre)):
                cut = cand_cut

    body_lines = lines[:cut]
    while body_lines and not body_lines[-1].strip():
        body_lines.pop()
    trailer_view = [ln for ln in body_lines if not ln.startswith(cc)] if cleanup == "strip" else body_lines
    first_nb = next((ln for ln in trailer_view if ln.strip()), "")
    if not body_lines or not first_nb or _AUTOSQUASH_RE.match(first_nb):
        return False
    if (tmpl_raw := _git_stdout(cwd, "config", "--path", "--get", "commit.template")) and (tp := Path(tmpl_raw) if Path(tmpl_raw).is_absolute() else (cwd / tmpl_raw)).is_file():
        ts = cleanup in {"strip", "default"}
        if (tn := _norm_body(_split_raw_lines(tp.read_bytes()), strip_comments=ts, comment_char=cc)) and _norm_body(body_lines, strip_comments=ts, comment_char=cc) == tn:
            return False

    is_trailer, existing = _inspect_final_trailer_block(trailer_view)
    if not (missing := [b for b in builders if not (is_trailer and b in existing)]):
        return False
    msg_path.write_bytes(("\n".join([*body_lines, *([] if is_trailer else [""]), *(f"CODE_MOWER_BUILDER:{b}" for b in missing), *lines[cut:]]) + "\n").encode("latin-1"))
    return True


def _git_stdout(cwd: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _resolve_hook_path(repo_root: Path) -> Path | None:
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir() or not (top := _git_stdout(root, "rev-parse", "--show-toplevel")) or not (raw := _git_stdout(Path(top).resolve(), "rev-parse", "--git-path", "hooks/commit-msg")):
        return None
    return Path(raw) if Path(raw).is_absolute() else Path(os.path.abspath(Path(top).resolve() / raw))


def inspect_hook_status(repo_root: Path) -> tuple[str, Path | None, str | None]:
    """Inspect `commit-msg` hook status in `repo_root`."""
    if (hp := _resolve_hook_path(repo_root)) is None:
        return "not_in_repo", None, None
    if not hp.exists() and not hp.is_symlink():
        return ("foreign", hp, None) if hp.parent.is_symlink() else ("not_installed", hp, None)
    if hp.parent.is_symlink() or hp.is_symlink() or not hp.is_file():
        return "foreign", hp, None
    try:
        text = hp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "foreign", hp, None
    if MANAGED_HOOK_MARKER not in {ln.strip() for ln in text.splitlines()}:
        return "foreign", hp, None
    match = _HOOK_BUILDER_RE.search(text)
    return ("installed" if (hp.stat().st_mode & 0o111) else "installed_not_executable"), hp, (match.group(1) if match else None)


def _validate_hook_target(repo_root: Path) -> Path:
    status, hook_path, _ = inspect_hook_status(repo_root)
    if status == "not_in_repo" or hook_path is None:
        raise AgentSetupError("GIT_ERROR", "unable to resolve git hooks directory; pass a valid --repo-root")
    if status == "foreign":
        raise AgentSetupError("HOOK_CONFLICT", f"existing commit-msg hook is not managed by Code Mower ({MANAGED_HOOK_MARKER} missing); refusing to overwrite")
    if hook_path.parent.exists() and not hook_path.parent.is_dir():
        raise AgentSetupError("HOOK_ERROR", f"git hooks directory path is not a directory: {hook_path.parent}")
    return hook_path


def install_commit_msg_hook(builder: str, *, repo_root: Path) -> Path:
    """Install or update the managed `commit-msg` hook without clobbering foreign hooks."""
    canonical, hook_path = canonicalize_builder(builder), _validate_hook_target(repo_root)
    _atomic_write_text(hook_path, render_commit_msg_hook(canonical), mode=0o755, dir_mode=None, symlink_code="HOOK_CONFLICT", write_code="HOOK_ERROR", error_msg="failed to install commit-msg hook")
    return hook_path


def run_agent_setup(*, builder: str | None = None, install_hook: bool = False, repo_root: Path | str = ".", env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Configure default builder in `agent.json` and optionally install the git hook."""
    canonical, source = (canonicalize_builder(builder), "flag") if builder is not None else resolve_default_builder(env=env)
    if canonical is None:
        raise AgentSetupError("MISSING_BUILDER", "could not auto-detect active builder vendor; pass --builder <vendor>")
    if install_hook:
        _validate_hook_target(Path(repo_root))
    config_path = write_agent_config(canonical, env=env)
    hook_path = install_commit_msg_hook(canonical, repo_root=Path(repo_root)) if install_hook else None
    return {"schema": AGENT_SETUP_SCHEMA, "builder": canonical, "detected_source": source, "config_path": str(config_path), "hook_installed": hook_path is not None, "hook_path": str(hook_path) if hook_path else None, "hook_status": "installed" if hook_path else "skipped"}


def run_agent_status(*, repo_root: Path | str = ".", env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Return current detected builder, source, config path, and git hook status."""
    builder, source = resolve_default_builder(env=env)
    config_path = resolve_config_path(env)
    hook_status, hook_path, hook_builder = inspect_hook_status(Path(repo_root))
    return {"schema": AGENT_STATUS_SCHEMA, "builder": builder, "source": source, "config_path": str(config_path) if config_path else None, "config_exists": bool(config_path and config_path.is_file() and not config_path.is_symlink()), "hook_status": hook_status, "hook_path": str(hook_path) if hook_path else None, "hook_builder": hook_builder}


class _AgentArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise AgentSetupError("INVALID_ARGS", "invalid agent CLI arguments; run 'code-mower agent --help' for usage")


def _build_parser() -> argparse.ArgumentParser:
    parser = _AgentArgumentParser(prog="code-mower agent", description="Configure default AI builder identity and git commit hook.")
    sub = parser.add_subparsers(dest="command", required=True)
    setup_p = sub.add_parser("setup", help="Save default AI builder vendor and optionally install commit-trailer hook.")
    setup_p.add_argument("--builder", default=None, help="Canonical AI builder vendor (auto-detected if omitted).")
    setup_p.add_argument("--install-hook", action="store_true", help="Install managed commit-msg git hook.")
    for sub_p in (setup_p, sub.add_parser("status", help="Show detected builder, source, config path, and hook status.")):
        sub_p.add_argument("--repo-root", default=".", help="Path to local git repository (default: current directory).")
        sub_p.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    apply_p = sub.add_parser("apply-commit-msg", help=argparse.SUPPRESS)
    for flag, kw in (("msg_file", {}), ("--fallback-builder", {"default": None}), ("--repo-root", {"default": "."})):
        apply_p.add_argument(flag, **kw)
    return parser


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    try:
        args = _build_parser().parse_args(raw_argv)
        if args.command == "apply-commit-msg":
            apply_commit_msg_hook(args.msg_file, fallback_builder=args.fallback_builder, repo_root=args.repo_root, env=env)
            return EXIT_OK
        want_json = bool(args.json)
        payload = run_agent_setup(builder=args.builder, install_hook=args.install_hook, repo_root=args.repo_root, env=env) if args.command == "setup" else run_agent_status(repo_root=args.repo_root, env=env)
    except AgentSetupError as exc:
        print(json.dumps({"schema": AGENT_ERROR_SCHEMA, "error_code": exc.code, "message": exc.message}, indent=2, sort_keys=True) if want_json else f"agent error [{exc.code}]: {exc.message}", file=sys.stdout if want_json else sys.stderr)
        return EXIT_ERROR
    if want_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload["schema"] == AGENT_SETUP_SCHEMA:
        print(f"Configured default builder: {payload['builder']} (source: {payload['detected_source']})\nConfig written: {payload['config_path']}" + (f"\nHook installed: {payload['hook_path']}" if payload["hook_installed"] else ""))
    else:
        print(f"Builder: {payload['builder'] or 'none'} (source: {payload['source']})\nConfig: {payload['config_path'] or 'unresolved'} ({'present' if payload['config_exists'] else 'missing'})\nHook: {payload['hook_status']}" + (f" ({payload['hook_path']})" if payload["hook_path"] else ""))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
