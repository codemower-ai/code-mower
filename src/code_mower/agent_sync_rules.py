#!/usr/bin/env python3
"""Sync evergreen Code Mower global builder rules across local and hosted AI tools (#1290)."""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from . import file_locks

SYNC_RULES_SCHEMA, SYNC_STATE_SCHEMA = "code_mower.agent_sync_rules.v1", "code_mower.agent_rules_state.v1"
STATE_FILENAME, LOCK_FILENAME = "agent-rules-state.json", ".agent-sync-rules.lock"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR = 0, 1, 2
BEGIN_MARKER, END_MARKER = "<!-- BEGIN CODE_MOWER_GLOBAL_RULES -->", "<!-- END CODE_MOWER_GLOBAL_RULES -->"
MAX_RULE_BYTES, MAX_STATE_BYTES, LOCK_TIMEOUT_SECONDS = 2 * 1024 * 1024, 128 * 1024, 10.0
SYSTEM_SYSTEMD_DIR = Path("/etc/systemd/system")
DEFAULT_TOOLS: tuple[str, ...] = ("antigravity", "claude", "codex", "grok-build", "grok-bot", "muse")
TOOL_ALIASES: Mapping[str, str] = {"cursor": "grok-build"}
SUPPORTED_TOOLS: frozenset[str] = frozenset(DEFAULT_TOOLS) | frozenset(TOOL_ALIASES)
AUDIT_RUNNER_GUARDED_TOOLS: frozenset[str] = frozenset({"claude", "codex"})
_FALSY_ENV = frozenset({"", "0", "false"})


@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    display_name: str
    builder_token: str
    pr_label: str
    hosted: bool = False
    frontmatter: str | None = None
    extra_note: str | None = None


TOOL_SPECS: Mapping[str, ToolSpec] = {
    "antigravity": ToolSpec("antigravity", "Antigravity", "antigravity", "builder:antigravity", frontmatter="---\ntrigger: always_on\n---\n"),
    "claude": ToolSpec("claude", "Claude Code", "claude", "builder:claude"),
    "codex": ToolSpec("codex", "Codex", "codex", "builder:codex"),
    "grok-build": ToolSpec("grok-build", "Grok Build (formerly Cursor)", "cursor", "builder:cursor", extra_note="If the repo's `code-mower.yml` maps `grok-build` directly, `CODE_MOWER_BUILDER:grok-build` / `builder:grok-build` may also be used."),
    "grok-bot": ToolSpec("grok-bot", "Grok Bot", "grok-bot", "builder:grok-bot", hosted=True, extra_note="If a `Co-Authored-By:` trailer is present, place `CODE_MOWER_BUILDER:grok-bot` directly above it with no blank line."),
    "muse": ToolSpec("muse", "Muse", "muse", "builder:muse", hosted=True),
}


class AgentSyncError(ValueError):
    """Expected CLI, validation, path-safety, concurrency, or marker error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _lstat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentSyncError("FS_ERROR", f"unable to inspect path: {path.name}") from exc


def _resolve_home(home: Path | None, env: Mapping[str, str]) -> Path:
    try:
        return home if home is not None else (Path(raw) if (raw := str(env.get("HOME") or env.get("USERPROFILE") or "").strip()) else Path.home())
    except (RuntimeError, OSError) as exc:
        raise AgentSyncError("CONFIG_ERROR", "unable to resolve home directory") from exc


def _expand_env_dir(raw: str, home: Path) -> tuple[Path, Path]:
    d = home if raw == "~" else ((home / raw[2:]) if raw.startswith(("~/", "~\\")) else Path(raw))
    return (home if d.is_relative_to(home) else d.parent), d


def _resolve_state_location(*, env: Mapping[str, str], home: Path) -> tuple[Path, Path]:
    for key, sub in (("CODE_MOWER_CONFIG_DIR", ""), ("XDG_CONFIG_HOME", "code-mower")):
        if raw := str(env.get(key) or "").strip():
            root, base = _expand_env_dir(raw, home)
            return root, (base / sub / STATE_FILENAME if sub else base / STATE_FILENAME)
    return home, home / ".config" / "code-mower" / STATE_FILENAME


def resolve_state_path(*, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Resolve `agent-rules-state.json` honoring `CODE_MOWER_CONFIG_DIR`, `XDG_CONFIG_HOME`, and `HOME`."""
    return _resolve_state_location(env=(eff := os.environ if env is None else env), home=_resolve_home(home, eff))[1]


def _inspect_dir_chain(root: Path, directory: Path, *, label: str) -> bool:
    if (root_st := _lstat_or_none(root)) is not None and stat.S_ISLNK(root_st.st_mode):
        raise AgentSyncError("UNSAFE_PATH", f"refusing symlinked root directory for {label}")
    rel_parts = directory.relative_to(root).parts if directory.is_relative_to(root) else ()
    for node in ([root.joinpath(*rel_parts[:i]) for i in range(1, len(rel_parts) + 1)] if rel_parts else [directory]):
        if (st := _lstat_or_none(node)) is None:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise AgentSyncError("UNSAFE_PATH" if stat.S_ISLNK(st.st_mode) else "CONFIG_ERROR", f"invalid directory for {label}")
    return True


def _inspect_path_under(root: Path, target: Path, *, max_bytes: int, label: str) -> os.stat_result | None:
    if not _inspect_dir_chain(root, target.parent, label=label) or (st := _lstat_or_none(target)) is None:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        raise AgentSyncError("FILE_TOO_LARGE" if (not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode)) else "UNSAFE_PATH", f"invalid target file for {label}")
    return st


@contextmanager
def _sync_lock(state_root: Path, lock_path: Path) -> Iterator[None]:
    _inspect_path_under(state_root, lock_path, max_bytes=4096, label=LOCK_FILENAME)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _inspect_path_under(state_root, lock_path, max_bytes=4096, label=LOCK_FILENAME)
        with os.fdopen(os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600), "r+", encoding="utf-8") as fh, file_locks.exclusive_handle_lock(fh, timeout_seconds=LOCK_TIMEOUT_SECONDS):
            yield
    except (file_locks.FileLockError, OSError) as exc:
        raise AgentSyncError("LOCK_TIMEOUT" if isinstance(exc, file_locks.FileLockError) else "FS_ERROR", f"unable to lock {LOCK_FILENAME}") from exc


def _atomic_write_text(root: Path, target: Path, content: str, *, default_mode: int, dir_mode: int = 0o755, label: str, max_bytes: int, expected_fp: tuple[int, int, int, int] | None = None, expected_bytes: bytes | None = None, check_concurrent: bool = False) -> None:
    encoded = content.encode("utf-8")
    if len(encoded) > max_bytes:
        raise AgentSyncError("FILE_TOO_LARGE", f"rendered content exceeds size limit for {label}")
    existing = _inspect_path_under(root, target, max_bytes=max_bytes, label=label)
    if check_concurrent and expected_fp is None and existing is not None:
        raise AgentSyncError("CONCURRENT_MODIFICATION", f"target created concurrently during sync for {label}; rerun safely")
    mode, tmp_path = (stat.S_IMODE(existing.st_mode) if existing is not None else default_mode), None
    try:
        target.parent.mkdir(parents=True, exist_ok=True, mode=dir_mode)
        _inspect_dir_chain(root, target.parent, label=label)
        with tempfile.NamedTemporaryFile(mode="wb", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False) as fh:
            tmp_path = Path(fh.name)
            os.fchmod(fh.fileno(), mode) if hasattr(os, "fchmod") else os.chmod(tmp_path, mode)
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        if check_concurrent and expected_fp is not None:
            with os.fdopen(os.open(str(target), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)), "r+b") as lock_fh, file_locks.exclusive_handle_lock(lock_fh, timeout_seconds=LOCK_TIMEOUT_SECONDS):
                cur_st, fd_st = _inspect_path_under(root, target, max_bytes=max_bytes, label=label), os.fstat(lock_fh.fileno())
                cur_fp = (cur_st.st_dev, cur_st.st_ino, cur_st.st_mtime_ns, cur_st.st_size) if cur_st is not None else None
                if cur_st is None or cur_fp != expected_fp or (fd_st.st_dev, fd_st.st_ino) != (cur_st.st_dev, cur_st.st_ino) or (expected_bytes is not None and lock_fh.read() != expected_bytes):
                    raise AgentSyncError("CONCURRENT_MODIFICATION", f"target modified concurrently during sync for {label}; rerun safely")
                os.replace(tmp_path, target)
        elif check_concurrent:
            try:
                os.link(tmp_path, target)
            except FileExistsError:
                raise AgentSyncError("CONCURRENT_MODIFICATION", f"target created concurrently during sync for {label}; rerun safely") from None
            except OSError:
                try:
                    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
                except FileExistsError:
                    raise AgentSyncError("CONCURRENT_MODIFICATION", f"target created concurrently during sync for {label}; rerun safely") from None
                try:
                    with os.fdopen(fd, "wb") as new_fh:
                        new_fh.write(encoded)
                        new_fh.flush()
                        os.fsync(new_fh.fileno())
                except OSError:
                    target.unlink(missing_ok=True)
                    raise
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, target)
        tmp_path = None
    except (AgentSyncError, file_locks.FileLockError, OSError) as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise exc if isinstance(exc, AgentSyncError) else AgentSyncError("LOCK_TIMEOUT" if isinstance(exc, file_locks.FileLockError) else "FS_ERROR", f"failed to write {label}") from exc


def _service_is_audit_runner(entry: os.DirEntry[str], suffix: str) -> bool:
    name = entry.name.lower()
    if fnmatch.fnmatchcase(name, "actions.runner.*audit*"):
        return True
    with suppress(OSError):
        st = os.lstat(entry.path) if (name.startswith("actions.runner.") and name.endswith(suffix)) else None
        return st is not None and not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode) and st.st_size <= 65536 and "code-mower-audit" in Path(entry.path).read_bytes().decode("utf-8", errors="ignore").lower()
    return False


def detect_audit_runner_host(*, home: Path, env: Mapping[str, str]) -> list[str]:
    """Detect whether this host runs self-hosted Code Mower audit runners."""
    reasons = [r for cond, r in ((str(env.get("CODE_MOWER_LOCAL_AUDIT_LANE") or "").strip().lower() not in _FALSY_ENV, "env:CODE_MOWER_LOCAL_AUDIT_LANE"), (_lstat_or_none(home / "code-mower-audit-runners") is not None, "dir:code-mower-audit-runners")) if cond]
    for svc_dir, suffix, tag in ((home / "Library/LaunchAgents", ".plist", "launch_agent:actions.runner.*audit*"), (home / ".config/systemd/user", ".service", "systemd_unit:actions.runner.*audit*"), (SYSTEM_SYSTEMD_DIR, ".service", "systemd_unit:actions.runner.*audit*")):
        if tag not in reasons and (st := _lstat_or_none(svc_dir)) is not None and stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            with suppress(OSError):
                if any(_service_is_audit_runner(e, suffix) for e in os.scandir(svc_dir)):
                    reasons.append(tag)
    return reasons


def render_evergreen_rules(spec: ToolSpec, *, hosted_heading: str | None = None) -> str:
    """Render evergreen Code Mower global builder rules including shared-skill guardrails."""
    title = hosted_heading or f"Code Mower Global Builder Rules ({spec.display_name})"
    extra = f"   - {spec.extra_note}\n" if spec.extra_note else ""
    return f"""# {title}

Applies in any repo configured with Code Mower (`code-mower.yml`, `.code-mower/AGENT_RULES.md`, or `.github/workflows/code-mower-gate.yml`).

1. **Repo truth first:** Read `.code-mower/AGENT_RULES.md` and `code-mower.yml` for active `blocker_severities`, `p2_round_limit`, `protected_paths`, and lane profiles; use the installed `code-mower` CLI and never hardcode stale template versions.
2. **Builder provenance (strict):**
   - End every commit with a blank line followed by `CODE_MOWER_BUILDER:{spec.builder_token}`, preserving it across amends, rebases, and squashes.
{extra}   - Apply `{spec.pr_label}` on PRs and never self-audit your own PR or strip/mislabel provenance to evade independent cross-vendor review.
3. **PR sizing & local preflight:** Keep PRs `<= 600` changed lines and `<= 15` files; commit first, run focused tests/linters, then run `code-mower preflight --builder {spec.builder_token}` before every push (advisory only; never replaces peer audits or `code-mower/gate`).
4. **Merge authorization clarity:** Squash-merge only when explicitly asked by the repo owner or covered by a standing repo/user merge-authority contract — and only when required CI checks and `code-mower/gate` report `SUCCESS` on the exact current head SHA. Never use `gh pr merge --admin` or bypass branch protection.
5. **Owner-only merges on protected paths:** Any PR touching `.github/workflows/`, `code-mower.yml`, `CODEOWNERS`, or gate code must be approved and merged by the repo owner (never silently self-merged by a builder), matching the Hosted Cloud Gate's protected-path hold.
6. **Never hand-edit verdict or override labels:** Never manually add or remove `*-audit-done`, `*-audit-blocked`, or `gate:override` labels; always route Code Mower workflow upgrades through `code-mower upgrade` (never hand-edit managed workflows or open per-agent workflow upgrade PRs).
"""


def _ensure_frontmatter(text: str, frontmatter: str, nl: str, *, label: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return frontmatter.replace("\r\n", "\n").replace("\n", nl) + nl + text
    if (end_idx := next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") in {"---", "..."}), None)) is None:
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"unterminated YAML frontmatter in {label}")
    try:
        parsed = yaml.safe_load("".join(lines[1:end_idx]))
    except yaml.YAMLError as exc:
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"invalid YAML frontmatter in {label}") from exc
    if parsed is not None and not isinstance(parsed, dict):
        raise AgentSyncError("MALFORMED_FRONTMATTER", f"YAML frontmatter must be a mapping in {label}")
    if (mapping := {} if parsed is None else parsed).get("trigger") == "always_on":
        return text
    if "trigger" not in mapping and not any(ln.lstrip().startswith("{") for ln in lines[1:end_idx]):
        return lines[0] + f"trigger: always_on{nl}" + "".join(lines[1:])
    trig_idxs = [i for i in range(1, end_idx) if lines[i].startswith("trigger:") and (i + 1 == end_idx or not lines[i + 1].startswith((" ", "\t")))]
    if len(trig_idxs) == 1:
        return "".join([*lines[: trig_idxs[0]], f"trigger: always_on{nl}", *lines[trig_idxs[0] + 1 :]])
    return f"---{nl}{yaml.safe_dump({**mapping, 'trigger': 'always_on'}, sort_keys=False).replace('\r\n', '\n').replace('\n', nl)}---{nl}" + "".join(lines[end_idx + 1 :])


def merge_delimited_block(existing_text: str | None, body: str, *, label: str, frontmatter: str | None = None) -> str:
    """Insert or replace ONLY the `BEGIN/END CODE_MOWER_GLOBAL_RULES` block, preserving surrounding text."""
    nl = "\r\n" if (existing_text and "\r\n" in existing_text) else "\n"
    block = f"{BEGIN_MARKER}{nl}{body.strip().replace('\r\n', '\n').replace('\n', nl)}{nl}{END_MARKER}"
    if not existing_text:
        return f"{(frontmatter.replace('\r\n', '\n').replace('\n', nl) + nl) if frontmatter else ''}{block}{nl}"
    base = _ensure_frontmatter(existing_text, frontmatter, nl, label=label) if frontmatter else existing_text
    lines = base.splitlines(keepends=True)
    if any((BEGIN_MARKER in ln and ln.strip() != BEGIN_MARKER) or (END_MARKER in ln and ln.strip() != END_MARKER) for ln in lines):
        raise AgentSyncError("MALFORMED_MARKERS", f"marker must appear on its own line in {label}")
    begins, ends = [i for i, ln in enumerate(lines) if ln.strip() == BEGIN_MARKER], [i for i, ln in enumerate(lines) if ln.strip() == END_MARKER]
    if not begins and not ends:
        return f"{base}{'' if base.endswith(f'{nl}{nl}') else (nl if base.endswith(nl) else f'{nl}{nl}')}{block}{nl}"
    if len(begins) != 1 or len(ends) != 1 or begins[0] > ends[0]:
        raise AgentSyncError("MALFORMED_MARKERS", f"unbalanced or duplicated Code Mower markers in {label}")
    return "".join(lines[: begins[0]]) + f"{block}{nl}" + "".join(lines[ends[0] + 1 :])


def parse_tools_arg(raw_tools: Sequence[str] | str | None) -> tuple[list[str], set[str], set[str]]:
    """Return `(canonical_tools, explicit_canonical, explicit_raw)` from CLI `--tools` input."""
    if raw_tools is None:
        return list(DEFAULT_TOOLS), set(), set()
    tokens = [part.strip().lower() for item in ([raw_tools] if isinstance(raw_tools, str) else list(raw_tools)) for part in item.split(",") if part.strip()]
    if not tokens:
        raise AgentSyncError("INVALID_TOOLS", "at least one tool name is required for --tools")
    ordered, explicit_raw = [], set()
    for token in tokens:
        if token not in SUPPORTED_TOOLS:
            raise AgentSyncError("UNKNOWN_TOOL", f"unsupported tool {token!r}; expected one of: {', '.join(sorted(SUPPORTED_TOOLS))}")
        explicit_raw.add(token)
        if (canonical := TOOL_ALIASES.get(token, token)) not in ordered:
            ordered.append(canonical)
    return ordered, set(ordered), explicit_raw


def _read_hosted_state(state_root: Path, state_path: Path) -> dict[str, str]:
    if _inspect_path_under(state_root, state_path, max_bytes=MAX_STATE_BYTES, label=STATE_FILENAME) is None:
        return {}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise AgentSyncError("INVALID_STATE", "agent-rules-state.json is unreadable or invalid JSON") from exc
    if not isinstance(data, dict) or data.get("schema") != SYNC_STATE_SCHEMA or not isinstance(data.get("hosted_hashes"), dict):
        raise AgentSyncError("INVALID_STATE", f"agent-rules-state.json must have schema {SYNC_STATE_SCHEMA!r}")
    return {k: v for k, v in data["hosted_hashes"].items() if isinstance(k, str) and isinstance(v, str)}


def _persist_hosted_updates(state_root: Path, state_path: Path, updates: Mapping[str, str]) -> None:
    if updates:
        with _sync_lock(state_root, state_path.parent / LOCK_FILENAME):
            _atomic_write_text(state_root, state_path, json.dumps({"schema": SYNC_STATE_SCHEMA, "hosted_hashes": dict(sorted({**_read_hosted_state(state_root, state_path), **updates}.items()))}, indent=2, sort_keys=True) + "\n", default_mode=0o600, dir_mode=0o700, label=STATE_FILENAME, max_bytes=MAX_STATE_BYTES)


def _sync_local_target(*, spec: ToolSpec, scope: str, root: Path, target: Path, dry_run: bool, check: bool) -> dict[str, Any]:
    label, existing_text, existing_bytes = f"{spec.tool_id}:{target.name}", None, None
    if (existing_st := _inspect_path_under(root, target, max_bytes=MAX_RULE_BYTES, label=label)) is not None:
        try:
            existing_bytes, existing_text = (b := target.read_bytes()), b.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AgentSyncError("FS_ERROR", f"unable to read {label} as UTF-8") from exc
    desired = merge_delimited_block(existing_text, render_evergreen_rules(spec), label=label, frontmatter=spec.frontmatter)
    if len(desired.encode("utf-8")) > MAX_RULE_BYTES:
        raise AgentSyncError("FILE_TOO_LARGE", f"rendered content exceeds size limit for {label}")
    changed = existing_text != desired
    diff = (list(difflib.unified_diff((existing_text or "").splitlines(), desired.splitlines(), fromfile=str(target), tofile=str(target), lineterm="")) or [f"--- {target}", f"+++ {target}", "@@ -1 +1 @@", "# Line-ending or trailing-newline difference only"]) if (changed and dry_run) else []
    if not changed:
        status = "up_to_date"
    elif check or dry_run:
        status = "drifted" if check else ("would_create" if existing_text is None else "would_update")
    else:
        fp = (existing_st.st_dev, existing_st.st_ino, existing_st.st_mtime_ns, existing_st.st_size) if existing_st is not None else None
        _atomic_write_text(root, target, desired, default_mode=0o644, label=label, max_bytes=MAX_RULE_BYTES, expected_fp=fp, expected_bytes=existing_bytes, check_concurrent=True)
        status = "created" if existing_text is None else "updated"
    entry: dict[str, Any] = {"tool": spec.tool_id, "display_name": spec.display_name, "kind": "local", "scope": scope, "path": str(target), "status": status, "changed": changed, "drifted": changed if check else False}
    return {**entry, "diff": "\n".join(diff) + "\n"} if diff else entry


def _process_hosted(*, tool_id: str, state_key: str, display_name: str, snippet: str, hosted_hashes: dict[str, str], pending_updates: dict[str, str], print_hosted: bool, dry_run: bool, check: bool) -> dict[str, Any]:
    digest = hashlib.sha256(snippet.encode("utf-8")).hexdigest()
    changed, should_print = (hosted_hashes.get(state_key) != digest), (hosted_hashes.get(state_key) != digest or print_hosted)
    if not dry_run and not check and changed:
        pending_updates[state_key] = digest
    entry: dict[str, Any] = {"tool": tool_id, "display_name": display_name, "kind": "hosted", "state_key": state_key, "sha256": digest, "status": "changed" if changed else ("printed" if should_print else "unchanged"), "changed": changed, "printed": should_print}
    return {**entry, "snippet": snippet} if should_print else entry


def _skip_entry(spec: ToolSpec, scope: str, target: Path, *, status: str, reason: str, guard_reasons: list[str] | None = None) -> dict[str, Any]:
    return {"tool": spec.tool_id, "display_name": spec.display_name, "kind": "local", "scope": scope, "path": str(target), "status": status, "reason": reason, "changed": False, "drifted": False, **({"guard_reasons": list(guard_reasons)} if guard_reasons is not None else {})}


def run_sync_rules(*, tools: Sequence[str] | str | None = None, dry_run: bool = False, check: bool = False, print_hosted: bool = False, force: bool = False, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None, _pending_out: dict[str, str] | None = None) -> tuple[dict[str, Any], int]:
    """Synchronize or drift-check evergreen Code Mower global builder rules."""
    effective_env, project_root = (os.environ if env is None else env), (Path.cwd() if cwd is None else cwd)
    resolved_home = _resolve_home(home, effective_env)
    selected_tools, explicit_canonical, explicit_raw = parse_tools_arg(tools)
    audit_reasons = detect_audit_runner_host(home=resolved_home, env=effective_env)
    state_root, state_path = _resolve_state_location(env=effective_env, home=resolved_home)
    claude_root, claude_dir = _expand_env_dir(r, resolved_home) if (r := str(effective_env.get("CLAUDE_CONFIG_DIR") or "").strip()) else (resolved_home, resolved_home / ".claude")
    codex_root, codex_dir = _expand_env_dir(r, resolved_home) if (r := str(effective_env.get("CODEX_HOME") or "").strip()) else (resolved_home, resolved_home / ".codex")
    blocked_explicit = bool(audit_reasons and not force and any(t in AUDIT_RUNNER_GUARDED_TOOLS and t in explicit_canonical for t in selected_tools))
    hosted_hashes: dict[str, str] | None = None
    pending_updates, drifted_count, results, seen_paths = {}, 0, [], set()
    local_cfgs: Mapping[str, tuple[Path, Path, Path]] = {"antigravity": (resolved_home, resolved_home / ".gemini", resolved_home / ".gemini/config/rules/code-mower-builder.md"), "claude": (claude_root, claude_dir, claude_dir / "CLAUDE.md"), "codex": (codex_root, codex_dir, codex_dir / "AGENTS.md")}

    def _hosted_state() -> dict[str, str]:
        nonlocal hosted_hashes
        hosted_hashes = _read_hosted_state(state_root, state_path) if hosted_hashes is None else hosted_hashes
        return hosted_hashes

    def _add_local(spec: ToolSpec, scope: str, root: Path, target: Path) -> None:
        nonlocal drifted_count
        if (key := os.path.abspath(str(target))) in seen_paths:
            return
        seen_paths.add(key)
        _inspect_path_under(root, target, max_bytes=MAX_RULE_BYTES, label=f"{spec.tool_id}:{target.name}")
        if not dry_run and not check:
            with _sync_lock(state_root, state_path.parent / LOCK_FILENAME):
                entry = _sync_local_target(spec=spec, scope=scope, root=root, target=target, dry_run=False, check=False)
        else:
            entry = _sync_local_target(spec=spec, scope=scope, root=root, target=target, dry_run=dry_run, check=check)
        drifted_count += int(bool(entry["drifted"]))
        results.append(entry)

    for tool_id in selected_tools:
        spec, is_explicit = TOOL_SPECS[tool_id], tool_id in explicit_canonical
        if tool_id in AUDIT_RUNNER_GUARDED_TOOLS and audit_reasons and not force:
            results.append(_skip_entry(spec, "user", local_cfgs[tool_id][2], status="blocked_audit_runner", reason="headless_audit_runner_guard", guard_reasons=audit_reasons))
        elif blocked_explicit:
            results.append({"tool": spec.tool_id, "display_name": spec.display_name, "kind": "hosted", "status": "skipped", "reason": "aborted_audit_runner_guard", "changed": False, "printed": False} if spec.hosted else _skip_entry(spec, "user", local_cfgs[tool_id][2] if tool_id in local_cfgs else (resolved_home / ".grok/RULES.md"), status="skipped", reason="aborted_audit_runner_guard"))
        elif spec.hosted:
            results.append(_process_hosted(tool_id=tool_id, state_key=tool_id, display_name=spec.display_name, snippet=render_evergreen_rules(spec), hosted_hashes=_hosted_state(), pending_updates=pending_updates, print_hosted=print_hosted, dry_run=dry_run, check=check))
        elif tool_id in local_cfgs:
            root, cfg_dir, target = local_cfgs[tool_id]
            _add_local(spec, "user", root, target) if (_inspect_dir_chain(root, cfg_dir, label=tool_id) or is_explicit) else results.append(_skip_entry(spec, "user", target, status="skipped", reason="config_dir_missing"))
        elif tool_id == "grok-build":
            user_grok = resolved_home / ".grok"
            has_user_grok, explicit_grok = _inspect_dir_chain(resolved_home, user_grok, label="grok-build"), "grok-build" in explicit_raw
            _add_local(spec, "user", resolved_home, user_grok / "RULES.md") if (has_user_grok or explicit_grok) else results.append(_skip_entry(spec, "user", user_grok / "RULES.md", status="skipped", reason="config_dir_missing"))
            if os.path.abspath(str(project_root)) != os.path.abspath(str(resolved_home)):
                if _inspect_dir_chain(project_root, project_root / ".grok", label="grok-build:project"):
                    _add_local(spec, "project", project_root, project_root / ".grok/RULES.md")
                elif _inspect_dir_chain(project_root, project_root / ".cursor", label="grok-build:project-legacy"):
                    _add_local(spec, "project_legacy", project_root, project_root / ".cursor" / ("RULES.md" if (_lstat_or_none(project_root / ".cursor/AGENT.md") is None and _lstat_or_none(project_root / ".cursor/RULES.md") is not None) else "AGENT.md"))
            if not has_user_grok and not explicit_grok:
                results.append(_process_hosted(tool_id="grok-build", state_key="cursor-ui", display_name="Grok Build (formerly Cursor) — Legacy Cursor User Rules UI", snippet=render_evergreen_rules(spec, hosted_heading="Code Mower Global Builder Rules (Grok Build / Legacy Cursor User Rules)"), hosted_hashes=_hosted_state(), pending_updates=pending_updates, print_hosted=print_hosted, dry_run=dry_run, check=check))

    if pending_updates and not dry_run and not check and not blocked_explicit:
        _pending_out.update(pending_updates) if _pending_out is not None else _persist_hosted_updates(state_root, state_path, pending_updates)
    rc = EXIT_ERROR if blocked_explicit else (EXIT_DRIFT if (check and drifted_count > 0) else EXIT_OK)
    return {"schema": SYNC_RULES_SCHEMA, "ok": rc == EXIT_OK, "dry_run": dry_run, "check": check, "force": force, "audit_runner_detected": bool(audit_reasons), "audit_runner_reasons": audit_reasons, "state_path": str(state_path), "drifted_count": drifted_count, "results": results}, rc


def render_sync_summary(payload: Mapping[str, Any]) -> str:
    """Format a human-readable summary, diffs (`--dry-run`), and hosted copy-paste blocks."""
    lines = [f"Notice: self-hosted audit runner detected ({', '.join(payload['audit_runner_reasons'])}); {'overridden via --force' if payload.get('force') else 'guard active (pass --force to override)'}."] if payload.get("audit_runner_detected") else []
    for item in payload.get("results", []):
        detail = f" ({item['reason']})" if item.get("reason") else ""
        if item["kind"] == "local":
            lines.extend([f"[{item['status']}] {item['display_name']} ({item['scope']}): {item['path']}{detail}", *([item["diff"].rstrip("\n")] if item.get("diff") else [])])
        else:
            sha = f", sha256={item['sha256'][:12]}" if item.get("sha256") else ""
            lines.extend([f"[{item['status']}] {item['display_name']} (hosted{sha}){detail}", *([f"--- Copy into {item['display_name']} ---", item["snippet"].rstrip("\n"), "--- End snippet ---"] if (item.get("printed") and item.get("snippet")) else [])])
    return "\n".join(lines) + ("\n" if lines else "")


def add_sync_rules_arguments(parser: argparse.ArgumentParser) -> None:
    """Register `code-mower agent sync-rules` CLI arguments on a subparser."""
    parser.add_argument("--tools", action="append", default=None, help="Comma-separated tools (antigravity,claude,codex,grok-build,cursor,grok-bot,muse).")
    for flag, help_txt in (("--dry-run", "Print unified diffs without modifying files or state."), ("--check", "Exit non-zero if any managed local rule file has drifted."), ("--json", "Emit structured JSON output."), ("--print-hosted", "Print copy-paste snippets for hosted/GUI tools even if unchanged."), ("--force", "Override the headless audit-runner safety guard for Claude/Codex.")):
        parser.add_argument(flag, action="store_true", help=help_txt)


def run_sync_rules_cli(args: argparse.Namespace, *, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> int:
    """Execute parsed `sync-rules` args, emit output before recording hosted state."""
    pending: dict[str, str] = {}
    payload, rc = run_sync_rules(tools=args.tools, dry_run=bool(args.dry_run), check=bool(args.check), print_hosted=bool(args.print_hosted), force=bool(args.force), env=env, home=home, cwd=cwd, _pending_out=pending)
    state_root, sp = _resolve_state_location(env=(eff := os.environ if env is None else env), home=_resolve_home(home, eff))
    if pending:
        for p, lim, lbl in ((sp, MAX_STATE_BYTES, STATE_FILENAME), (sp.parent / LOCK_FILENAME, 4096, LOCK_FILENAME)):
            _inspect_path_under(state_root, p, max_bytes=lim, label=lbl)
    print(json.dumps(payload, indent=2, sort_keys=True) if args.json else render_sync_summary(payload), end="\n" if args.json else "")
    sys.stdout.flush()
    if pending:
        try:
            _persist_hosted_updates(state_root, sp, pending)
        except AgentSyncError as exc:
            print(f"agent error [{exc.code}]: {exc.message}", file=sys.stderr)
            return EXIT_ERROR
    return rc
