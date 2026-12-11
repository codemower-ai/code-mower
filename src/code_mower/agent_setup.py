#!/usr/bin/env python3
"""Default AI builder detection, user config, and git hook setup (`code-mower agent`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NoReturn

from .builder_lineage import ContractError, normalize_builder_trailer_token

AGENT_CONFIG_SCHEMA, AGENT_SETUP_SCHEMA = "code_mower.agent_config.v1", "code_mower.agent_setup.v1"
AGENT_STATUS_SCHEMA, AGENT_ERROR_SCHEMA = "code_mower.agent_status.v1", "code_mower.agent_error.v1"
MANAGED_HOOK_MARKER, CONFIG_FILENAME, MAX_CONFIG_BYTES = "# CODE_MOWER_MANAGED_HOOK", "agent.json", 64 * 1024
EXIT_OK, EXIT_ERROR = 0, 2

_SAFE_BUILDER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_HOOK_BUILDER_RE = re.compile(r'^BUILDER="([a-z0-9][a-z0-9_-]*)"$', re.MULTILINE)
_FALSY_ENV_VALUES = frozenset({"", "0", "false"})
_HEURISTIC_EXACT = {
    "CLAUDECODE": "claude", "CLAUDE_CODE_ENTRYPOINT": "claude",
    "CODEX_SANDBOX": "codex", "CODEX_CI": "codex", "CODEX_THREAD_ID": "codex",
    "CURSOR_AGENT": "cursor", "CURSOR_TRACE_ID": "cursor",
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
        normalize_builder_trailer_token(canonical)
    except (preflight.PreflightError, ContractError) as exc:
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
    matched = {
        canonicalize_builder(vendor)
        for key, val in env.items()
        if isinstance(val, str) and val.strip().lower() not in _FALSY_ENV_VALUES
        and (vendor := _HEURISTIC_EXACT.get(key)) is not None
    }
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


def render_commit_msg_hook(builder: str) -> str:
    """Render an idempotent POSIX `commit-msg` hook managed by Code Mower."""
    canonical = canonicalize_builder(builder)
    return (
        f"#!/bin/sh\n{MANAGED_HOOK_MARKER}\n# Managed by `code-mower agent setup --install-hook`.\nset -eu\n"
        f'MSG_FILE="${{1:-}}"\nBUILDER="{canonical}"\n'
        '[ -n "$MSG_FILE" ] && [ -f "$MSG_FILE" ] || exit 0\n'
        'GIT_DIR="$(git rev-parse --git-dir 2>/dev/null || true)"\n'
        'if [ -n "$GIT_DIR" ] && { [ -f "$GIT_DIR/MERGE_HEAD" ] || [ -f "$GIT_DIR/SQUASH_MSG" ]; }; then exit 0; fi\n'
        'CLEANUP="$(git config --get commit.cleanup 2>/dev/null || printf default)"\n'
        'case "$CLEANUP" in\n'
        '  strip|scissors) MODE="$CLEANUP" ;;\n'
        '  whitespace|verbatim) MODE="none" ;;\n'
        '  *) MODE="default" ;;\n'
        'esac\n'
        'CC="$(git config --get core.commentString 2>/dev/null || git config --get core.commentChar 2>/dev/null || printf "#")"\n'
        '[ -n "$CC" ] || CC="#"\n'
        'TMPL="$(git config --path --get commit.template 2>/dev/null || true)"\n'
        '[ -n "$TMPL" ] && [ -f "$TMPL" ] && [ -r "$TMPL" ] || TMPL=""\n'
        'TMP_FILE="$(mktemp "${MSG_FILE}.code-mower.XXXXXX")"\ntrap \'rm -f "$TMP_FILE"\' EXIT\n'
        'if CM_BUILDER="$BUILDER" CM_MODE="$MODE" CM_CC="$CC" CM_TMPL="$TMPL" awk \'\n'
        '  function is_git_hdr(ln, p,   r) {\n'
        '    if (index(ln, p " ") != 1) return 0\n'
        '    r = substr(ln, length(p) + 2)\n'
        '    return (r ~ /^(Please enter the commit message|On branch |HEAD detached|Changes to be committed:|Changes not staged for commit:|Untracked files:|Interactive rebase in progress|You are currently )/)\n'
        '  }\n'
        '  function norm_body(arr, n, strip_c, p,   i, ln, out, started, blanks) {\n'
        '    out = ""; started = 0; blanks = ""\n'
        '    for (i = 1; i <= n; i++) {\n'
        '      ln = arr[i]; sub(/[ \\t]+$/, "", ln)\n'
        '      if (strip_c && index(ln, p) == 1) continue\n'
        '      if (ln == "") { if (started) blanks = blanks "\\n"; continue }\n'
        '      out = out (started ? blanks "\\n" : "") ln; blanks = ""; started = 1\n'
        '    }\n'
        '    return out\n'
        '  }\n'
        '  BEGIN { builder = ENVIRON["CM_BUILDER"]; mode = ENVIRON["CM_MODE"]; cc = ENVIRON["CM_CC"]; tmpl = ENVIRON["CM_TMPL"] }\n'
        '  { sub(/\\r$/, ""); L[++N] = $0 }\n'
        '  END {\n'
        '    if (cc == "auto") {\n'
        '      cc = "#"\n'
        '      for (i = 1; i <= N; i++) {\n'
        '        c = substr(L[i], 1, 1)\n'
        '        if (index("#;@!$%^&|:", c) > 0 && (L[i] ~ /^. -+ >8 -+/ || is_git_hdr(L[i], c))) { cc = c; break }\n'
        '      }\n'
        '    }\n'
        '    cut = N + 1; strip_c = (mode == "strip")\n'
        '    if (mode != "none") {\n'
        '      sc = N + 1\n'
        '      for (i = 1; i <= N; i++) if (index(L[i], cc " ") == 1 && L[i] ~ /-+ >8 -+/) { sc = i; break }\n'
        '      if (mode == "scissors") { cut = sc }\n'
        '      else {\n'
        '        seen_c = (sc <= N); has_hdr = (sc <= N); first_c = sc; i = sc - 1\n'
        '        while (i >= 1) {\n'
        '          if (L[i] ~ /^[ \\t]*$/) i--\n'
        '          else if (index(L[i], cc) == 1) { seen_c = 1; first_c = i; if (is_git_hdr(L[i], cc)) has_hdr = 1; i-- }\n'
        '          else break\n'
        '        }\n'
        '        if (seen_c && (mode == "strip" || has_hdr)) { cut = first_c; strip_c = 1 }\n'
        '      }\n'
        '    }\n'
        '    bn = cut - 1; while (bn > 0 && L[bn] ~ /^[ \\t]*$/) bn--\n'
        '    body_norm = norm_body(L, bn, strip_c, cc)\n'
        '    if (bn == 0 || body_norm == "") exit 42\n'
        '    if (tmpl != "") {\n'
        '      tn = 0; while ((getline tln < tmpl) > 0) { sub(/\\r$/, "", tln); T[++tn] = tln }; close(tmpl)\n'
        '      if (body_norm == norm_body(T, tn, strip_c, cc)) exit 42\n'
        '    }\n'
        '    first_nb = 1; while (first_nb <= bn && L[first_nb] ~ /^[ \\t]*$/) first_nb++\n'
        '    if (L[first_nb] ~ /^(fixup|squash|amend)! /) exit 42\n'
        '    pcount = 0; in_p = 0; pstart = 1\n'
        '    for (i = 1; i <= bn; i++) {\n'
        '      if (L[i] ~ /^[ \\t]*$/) in_p = 0\n'
        '      else if (!in_p) { in_p = 1; pcount++; pstart = i }\n'
        '    }\n'
        '    is_tr = 0; has_same = 0\n'
        '    if (pcount >= 2) {\n'
        '      is_tr = 1; u = 0\n'
        '      for (i = pstart; i <= bn; i++) {\n'
        '        ln = L[i]\n'
        '        if (ln ~ /^[ \\t]+[^ \\t]/) {\n'
        '          if (u == 0) { is_tr = 0; break }\n'
        '          sub(/^[ \\t]+/, "", ln); sub(/[ \\t]+$/, "", ln); U[u] = U[u] " " ln\n'
        '        } else if (ln ~ /^[A-Za-z][A-Za-z0-9_-]*[ \\t]*:/) {\n'
        '          sub(/^[ \\t]+/, "", ln); sub(/[ \\t]+$/, "", ln); U[++u] = ln\n'
        '        } else { is_tr = 0; break }\n'
        '      }\n'
        '      if (is_tr) for (j = 1; j <= u; j++) {\n'
        '        if (tolower(U[j]) ~ /^code_mower_builder[ \\t]*:/) {\n'
        '          val = tolower(U[j]); sub(/^[^:]*:[ \\t]*/, "", val)\n'
        '          k = split(val, parts, ",")\n'
        '          for (m = 1; m <= k; m++) {\n'
        '            tok = parts[m]; sub(/^[ \\t]+/, "", tok); sub(/[ \\t]+$/, "", tok); gsub(/[ \\t_]+/, "-", tok)\n'
        '            if (tok == builder) has_same = 1\n'
        '          }\n'
        '        } else if (U[j] !~ /^[A-Za-z][A-Za-z0-9_-]*[ \\t]*:[ \\t]*[^ \\t]/) { is_tr = 0; break }\n'
        '      }\n'
        '    }\n'
        '    if (is_tr && has_same) exit 42\n'
        '    for (i = 1; i <= bn; i++) print L[i]\n'
        '    if (!is_tr) print ""\n'
        '    print "CODE_MOWER_BUILDER:" builder\n'
        '    for (i = cut; i <= N; i++) print L[i]\n'
        '  }\n'
        '\' "$MSG_FILE" > "$TMP_FILE"; then mv "$TMP_FILE" "$MSG_FILE"; trap - EXIT\n'
        'else rc=$?; [ "$rc" -eq 42 ] && exit 0; exit "$rc"; fi\n'
    )


def _git_stdout(cwd: Path, *args: str) -> str | None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _resolve_hook_path(repo_root: Path) -> Path | None:
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir() or not (top := _git_stdout(root, "rev-parse", "--show-toplevel")):
        return None
    toplevel = Path(top).resolve()
    if not (raw := _git_stdout(toplevel, "rev-parse", "--git-path", "hooks/commit-msg")):
        return None
    return Path(raw) if Path(raw).is_absolute() else Path(os.path.abspath(toplevel / raw))


def inspect_hook_status(repo_root: Path) -> tuple[str, Path | None, str | None]:
    """Inspect `commit-msg` hook status in `repo_root`."""
    if (hook_path := _resolve_hook_path(repo_root)) is None:
        return "not_in_repo", None, None
    if hook_path.parent.is_symlink() or hook_path.is_symlink() or (hook_path.exists() and not hook_path.is_file()):
        return "foreign", hook_path, None
    if not hook_path.exists():
        return "not_installed", hook_path, None
    try:
        text = hook_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "foreign", hook_path, None
    if MANAGED_HOOK_MARKER not in {line.strip() for line in text.splitlines()}:
        return "foreign", hook_path, None
    match = _HOOK_BUILDER_RE.search(text)
    is_exec = bool(hook_path.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH))
    return ("installed" if is_exec else "installed_not_executable"), hook_path, (match.group(1) if match else None)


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
    return parser


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    try:
        args = _build_parser().parse_args(raw_argv)
        want_json = bool(args.json)
        payload = run_agent_setup(builder=args.builder, install_hook=args.install_hook, repo_root=args.repo_root, env=env) if args.command == "setup" else run_agent_status(repo_root=args.repo_root, env=env)
    except AgentSetupError as exc:
        msg = json.dumps({"schema": AGENT_ERROR_SCHEMA, "error_code": exc.code, "message": exc.message}, indent=2, sort_keys=True) if want_json else f"agent error [{exc.code}]: {exc.message}"
        print(msg, file=sys.stdout if want_json else sys.stderr)
        return EXIT_ERROR
    if want_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif payload["schema"] == AGENT_SETUP_SCHEMA:
        hook_line = f"\nHook installed: {payload['hook_path']}" if payload["hook_installed"] else ""
        print(f"Configured default builder: {payload['builder']} (source: {payload['detected_source']})\nConfig written: {payload['config_path']}{hook_line}")
    else:
        hook_detail = f" ({payload['hook_path']})" if payload["hook_path"] else ""
        print(f"Builder: {payload['builder'] or 'none'} (source: {payload['source']})\nConfig: {payload['config_path'] or 'unresolved'} ({'present' if payload['config_exists'] else 'missing'})\nHook: {payload['hook_status']}{hook_detail}")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
