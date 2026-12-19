#!/usr/bin/env python3
"""Zero-setup read-only local retroactive PR replay (`code-mower replay`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from . import __version__, audit_publication, calibration_suite, preflight, prompts as review_prompts
from .provider_registry import REFERENCE_PROVIDERS
from .providers import provenance as provider_provenance

REPLAY_SCHEMA, REPLAY_ERROR_SCHEMA = "code_mower.replayReport.v1", "code_mower.replayError.v1"
VERSION_CHECK_SCHEMA = "code_mower.calibrationVersionCheck.v1"
_BENCH_PROVIDER_LANE_IDS: Mapping[str, str] = {"codex": "codex", "claude": "claude_audit", "antigravity": "antigravity_cli"}
_LANE_CLI_ENV_VARS: Mapping[str, tuple[str, ...]] = {"codex": ("CODEX_CLI_PATH",), "claude": ("CLAUDE_CLI_PATH",), "antigravity": ("ANTIGRAVITY_CLI_COMMAND", "ANTIGRAVITY_CLI_PATH")}
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
EMPTY_TREE_SHA256 = "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_LAST, MAX_LAST, DEFAULT_REF, DEFAULT_MAX_DIFF_BYTES = 5, 25, "HEAD", 120_000
DEFAULT_LANES: tuple[str, ...] = ("claude", "codex")
LINE_TOLERANCE, MAX_SUBJECT_CHARS = 5, 200
EXIT_OK, EXIT_FAILED, EXIT_ERROR = 0, 1, 2
_DIFF_FLAGS = ("diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "--submodule=short", "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none")
_GIT_SAFETY_OPTIONS = ("--no-optional-locks", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", "-c", "fetch.recurseSubmodules=no", "-c", "uploadpack.allowFilter=false", "-c", f"core.attributesFile={os.devnull}")
_PARTIAL_CLONE_KEYS = r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"
DIFF_ONLY_REPLAY_INSTRUCTION = (
    "Review the unified diff directly; flag concrete defects visible in the diff "
    "and do not mark the review incomplete merely because surrounding unchanged files are omitted.\n"
)


class ReplayError(ValueError):
    """Expected local replay configuration, git, or invocation error."""
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class ReplayCommit:
    sha: str
    parents: tuple[str, ...]
    subject: str
    files: tuple[str, ...]
    diff_text: str
    diff_bytes: int
    truncated: bool = False
    error: str | None = None
    empty_tree_sha: str = EMPTY_TREE_SHA
    diff_lossy_utf8: bool = False
    has_gitlink: bool = False
    mode_change_line_counts: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    @property
    def base_sha(self) -> str: return self.parents[0] if self.parents else self.empty_tree_sha


@dataclass(frozen=True)
class ReplayReport:
    schema: str
    ref: str
    lanes: tuple[str, ...]
    dry_run: bool
    read_only: bool
    egress: str
    commits_requested: int
    commits_total: int
    commits_ok: int
    commits_errored: int
    commits_skipped_oversized: int
    severity_counts: dict[str, int]
    findings_total: int
    cross_vendor: dict[str, Any]
    commits: tuple[dict[str, Any], ...]
    commits_incomplete: int = 0
    def to_dict(self) -> dict[str, Any]: return {**(d := asdict(self)), "lanes": list(d["lanes"]), "commits": list(d["commits"])}
    def to_json(self) -> str: return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _check_int(val: Any, name: str, lo: int, hi: int, code: str) -> int:
    if isinstance(val, bool) or type(val) is not int or not (lo <= val <= hi):
        raise ReplayError(code, f"{name} must be an integer between {lo} and {hi}")
    return val

def _check_ref(ref: Any) -> str:
    if not isinstance(ref, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in ref):
        raise ReplayError("INVALID_REF", "git ref must be a clean non-empty string")
    try:
        return preflight.validate_base_ref(ref)
    except preflight.PreflightError as exc:
        raise ReplayError("INVALID_REF", exc.message) from exc

def _normalize_lanes(lanes: Sequence[str]) -> tuple[str, ...]:
    if isinstance(lanes, (str, bytes, bytearray)) or not isinstance(lanes, Sequence) or not lanes:
        raise ReplayError("INVALID_LANES", "lanes must be a non-empty sequence of reviewer lanes")
    resolved: list[str] = []
    for raw in lanes:
        canon = preflight.LANE_ALIASES.get(preflight._canonical_token(raw)) if isinstance(raw, str) and raw.strip() else None
        if canon not in preflight.SUPPORTED_LANES:
            raise ReplayError("INVALID_LANES", f"unsupported replay lane: {raw!r}; choose from {', '.join(preflight.SUPPORTED_LANES)}")
        if canon not in resolved:
            resolved.append(canon)
    return tuple(resolved)


def _git(root: Path, args: Sequence[str], *, max_bytes: int = preflight.MAX_RUNNER_OUTPUT_BYTES, allow_exceeded: bool = False, fail_msg: str = "", fail_code: str = "GIT_ERROR", ok_rcs: tuple[int, ...] = (0,), extra_env: Mapping[str, str] | None = None) -> tuple[bytes, bool]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_PROTOCOL_FROM_USER="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_SSH_COMMAND="/usr/bin/false",
    )
    if extra_env:
        env.update(extra_env)
    try:
        res = preflight._run_bounded_subprocess(["git", *_GIT_SAFETY_OPTIONS, *args], cwd=root, timeout=30, max_stdout_bytes=max_bytes, max_stderr_bytes=64 * 1024, env=env)
    except OSError as exc:
        raise ReplayError("GIT_ERROR", "failed to execute git command") from exc
    if res.timed_out or res.stderr_exceeded or (res.stdout_exceeded and not allow_exceeded):
        raise ReplayError("GIT_ERROR", "git command timed out or exceeded output limit")
    if fail_msg and not res.stdout_exceeded and res.returncode not in ok_rcs:
        raise ReplayError(fail_code, fail_msg)
    return res.stdout, res.stdout_exceeded

def _git_supports_attr_source(iso_git: Path, tip: str, iso_env: Mapping[str, str]) -> bool:
    try:
        _git(iso_git, (f"--attr-source={tip}", "rev-parse", "--git-dir"), fail_msg="attr-source unsupported", extra_env=iso_env)
        return True
    except ReplayError:
        return False


def _collect_commits_with_root(
    repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
) -> tuple[Path, str, list[ReplayCommit]]:
    count, safe_ref = _check_int(last, "last", 1, MAX_LAST, "INVALID_LAST"), _check_ref(ref)
    cap = _check_int(max_diff_bytes, "max_diff_bytes", 1, preflight.MAX_PROMPT_DIFF_BYTES, "INVALID_MAX_DIFF_BYTES")
    path = Path(repo_root).expanduser().resolve()
    if not path.is_dir():
        raise ReplayError("GIT_ERROR", "repository path does not exist or is not a directory")
    top_text = os.fsdecode(_git(path, ("rev-parse", "--show-toplevel"), fail_msg="current directory is not a git repository")[0].rstrip(b"\r\n"))
    if not top_text:
        raise ReplayError("GIT_ERROR", "current directory is not a git repository")
    top = Path(top_text).resolve()
    if _git(top, ("rev-parse", "--is-shallow-repository"), fail_msg="unable to inspect git repository state")[0].decode("utf-8", errors="replace").strip().lower() == "true":
        raise ReplayError("SHALLOW_REPO", "shallow git repositories are not supported for replay; fetch full history first")
    partial_cfg, _ = _git(top, ("config", "--name-only", "--get-regexp", _PARTIAL_CLONE_KEYS), fail_msg="unable to inspect git repository config", ok_rcs=(0, 1))
    if partial_cfg.decode("utf-8", errors="replace").strip():
        raise ReplayError("PARTIAL_CLONE", "partial clone git repositories are not supported for replay; use a full clone")
    obj_fmt = _git(top, ("rev-parse", "--show-object-format"), fail_msg="unable to detect git object format")[0].decode("utf-8", errors="replace").strip().lower()
    if obj_fmt == "sha1":
        sha_re, empty_tree = preflight.HEX_SHA_RE, EMPTY_TREE_SHA
    elif obj_fmt == "sha256":
        sha_re, empty_tree = _HEX_SHA256_RE, EMPTY_TREE_SHA256
    else:
        raise ReplayError("GIT_ERROR", f"unsupported git object format: {obj_fmt!r}")
    tip = _git(top, ("rev-parse", "--verify", "--end-of-options", f"{safe_ref}^{{commit}}"), fail_msg=f"git ref {safe_ref!r} did not resolve to a commit", fail_code="INVALID_REF")[0].decode("utf-8", errors="replace").strip().lower()
    if sha_re.fullmatch(tip) is None:
        raise ReplayError("INVALID_REF", f"git ref {safe_ref!r} did not resolve to a commit")
    obj_dir = os.fsdecode(_git(top, ("rev-parse", "--path-format=absolute", "--git-path", "objects"), fail_msg="unable to locate git object directory")[0].rstrip(b"\r\n"))
    log_raw, _ = _git(top, ("log", "--first-parent", "--no-show-signature", "--no-color", "--format=%H%x1f%P%x1f%s%x00", "-n", str(count), "--end-of-options", tip, "--"), fail_msg="failed to read recent git commit log")

    commits: list[ReplayCommit] = []
    with tempfile.TemporaryDirectory(prefix="cm-replay-git-") as iso_tmp:
        iso_git = Path(iso_tmp) / "gitdir"
        iso_git.mkdir(mode=0o700)
        (iso_git / "refs").mkdir(mode=0o700)
        (iso_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        if obj_fmt == "sha256":
            (iso_git / "config").write_text("[core]\n\trepositoryformatversion = 1\n\tbare = true\n[extensions]\n\tobjectformat = sha256\n", encoding="utf-8")
        else:
            (iso_git / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tbare = true\n", encoding="utf-8")
        iso_env = {"GIT_DIR": str(iso_git), "GIT_OBJECT_DIRECTORY": obj_dir}
        if not _git_supports_attr_source(iso_git, tip, iso_env):
            raise ReplayError(
                "UNSUPPORTED_GIT_VERSION",
                "code-mower replay requires Git 2.41 or newer (--attr-source support) to isolate committed .gitattributes",
            )
        for rec in (r.lstrip("\r\n") for r in log_raw.decode("utf-8", errors="replace").split("\x00")):
            if not rec:
                continue
            parts = rec.split("\x1f", 2)
            if len(parts) != 3:
                raise ReplayError("GIT_ERROR", "unexpected git log record format")
            sha, parents = parts[0].strip().lower(), tuple(p for p in parts[1].strip().lower().split() if p)
            subj = "".join(" " if (ord(c) < 0x20 or ord(c) == 0x7F) else c for c in parts[2]).strip()[:MAX_SUBJECT_CHARS]
            if sha_re.fullmatch(sha) is None or any(sha_re.fullmatch(p) is None for p in parents):
                raise ReplayError("GIT_ERROR", "invalid commit SHA in git log output")
            base_sha = parents[0] if parents else empty_tree
            try:
                f_raw, _ = _git(iso_git, (*_DIFF_FLAGS, "--name-only", "-z", base_sha, sha), fail_msg=f"failed to list files for {sha[:12]}", extra_env=iso_env)
                files = tuple(item.decode("utf-8", errors="replace") for item in f_raw.split(b"\x00") if item)
                d_raw, exceeded = _git(iso_git, (f"--attr-source={sha}", *_DIFF_FLAGS, base_sha, sha), max_bytes=cap, allow_exceeded=True, fail_msg=f"failed to extract diff for {sha[:12]}", extra_env=iso_env)
                if exceeded:
                    has_gitlink = False
                    mode_change_line_counts: dict[str, tuple[int, int]] = {}
                else:
                    raw_z, _ = _git(iso_git, (*_DIFF_FLAGS, "--raw", "-z", base_sha, sha), fail_msg=f"failed to inspect tree metadata for {sha[:12]}", extra_env=iso_env)
                    has_gitlink = preflight._raw_z_diff_has_gitlink(raw_z)

                    def _read_replay_blob(oid: str) -> bytes | None:
                        try:
                            data, over = _git(iso_git, ("cat-file", "blob", oid), max_bytes=cap, allow_exceeded=True, fail_msg="blob read failed", extra_env=iso_env)
                        except ReplayError:
                            return None
                        return None if over else data

                    mode_change_line_counts = preflight._collect_mode_change_line_counts(raw_z, read_blob=_read_replay_blob)
            except ReplayError as exc:
                commits.append(ReplayCommit(sha, parents, subj, (), "", 0, False, error=exc.message, empty_tree_sha=empty_tree))
                continue
            if exceeded:
                commits.append(ReplayCommit(sha, parents, subj, files, "", max(len(d_raw), cap + 1), True, empty_tree_sha=empty_tree, has_gitlink=has_gitlink))
            else:
                try:
                    f_raw.decode("utf-8")
                    diff_text = d_raw.decode("utf-8")
                    lossy_utf8 = False
                except UnicodeDecodeError:
                    diff_text = d_raw.decode("utf-8", errors="replace")
                    lossy_utf8 = True
                commits.append(ReplayCommit(sha, parents, subj, files, diff_text, len(d_raw), False, empty_tree_sha=empty_tree, diff_lossy_utf8=lossy_utf8, has_gitlink=has_gitlink, mode_change_line_counts=mode_change_line_counts))
    if not commits:
        raise ReplayError("GIT_ERROR", f"no commits found for ref {safe_ref!r}")
    return top, safe_ref, commits
def collect_recent_commits(repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES) -> list[ReplayCommit]:
    """Read-only extraction of the last `last` commits and bounded diffs from `ref`."""
    return _collect_commits_with_root(repo_root, last=last, ref=ref, max_diff_bytes=max_diff_bytes)[2]


def _validate_replay_citations(parsed: Mapping[str, Any], diff_text: str, *, lane: str) -> Mapping[str, Any]:
    raw_findings = parsed.get("findings")
    if not isinstance(raw_findings, list):
        return parsed
    normalized_items = []
    for item in raw_findings:
        if not isinstance(item, Mapping):
            normalized_items.append(item)
            continue
        raw_file = item.get("file")
        if lane != "antigravity" and isinstance(raw_file, str):
            while raw_file.startswith("./"):
                raw_file = raw_file[2:]
        normalized_items.append(
            {
                **item,
                "severity": str(item.get("severity") or "").strip().upper(),
                "file": raw_file,
            }
        )
    try:
        preflight.antigravity_cli_audit_pr.validate_antigravity_diff_citations(
            {"findings": normalized_items},
            diff_text,
        )
    except ValueError as exc:
        raise preflight.PreflightError(
            "INVALID_RUNNER_OUTPUT",
            f"replay lane {lane} returned blocking finding citation outside the reviewed diff",
        ) from exc
    return parsed


def _findings_for_internal_matching(
    raw_res: Mapping[str, Any],
    full_findings: Sequence[Mapping[str, Any]],
    diff_text: str,
    *,
    lane: str,
) -> list[dict[str, Any]]:
    """Keep only verified in-diff (file, line) citations eligible for cross-vendor matching."""
    raw_findings = raw_res.get("findings")
    raw_seq = raw_findings if isinstance(raw_findings, list) and len(raw_findings) == len(full_findings) else [None] * len(full_findings)
    valid_lines = preflight.antigravity_cli_audit_pr._reviewed_diff_valid_lines(diff_text) if full_findings else {}
    matched: list[dict[str, Any]] = []
    for raw_item, norm_item in zip(raw_seq, full_findings, strict=True):
        entry = dict(norm_item)
        raw_file = raw_item.get("file") if isinstance(raw_item, Mapping) else entry.get("file")
        line_num = entry.get("line")
        candidate = raw_file if isinstance(raw_file, str) else ""
        if candidate and lane != "antigravity":
            while candidate.startswith("./"):
                candidate = candidate[2:]
        if candidate and type(line_num) is int and candidate in valid_lines and line_num in valid_lines[candidate]:
            entry["file"] = candidate
            matched.append(entry)
    return matched


_ALLOWED_VERDICT_KEYS = frozenset({"schema", "verdict", "summary", "findings"})


def _attach_usage_metrics(parsed: Mapping[str, Any], usage_cost: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in parsed.items() if k in _ALLOWED_VERDICT_KEYS}
    if any(v is not None for v in usage_cost.values()):
        out["usage_metrics"] = dict(usage_cost)
    return out


class _ReplayLaneError(preflight.PreflightError):
    def __init__(self, code: str, message: str, *, usage_metrics: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message)
        self.usage_metrics = usage_metrics if (usage_metrics and any(v is not None for v in usage_metrics.values())) else None


def _apply_billing(entry: dict[str, Any], usage_metrics: Mapping[str, Any] | None, cost_buckets: Mapping[str, float | None] | None) -> dict[str, Any]:
    if usage_metrics is not None:
        entry["usage_metrics"] = dict(usage_metrics)
    if cost_buckets is not None:
        entry["cost"] = {k: v for k, v in cost_buckets.items() if k != "total_usd" and v is not None}
    return entry


def _run_antigravity_replay_subprocess(
    request: preflight.PreflightLaneRequest, *, cwd: Path, tmp_path: Path, model_override: str | None = None
) -> Mapping[str, Any]:
    """Run Antigravity replay CLI and capture outer-envelope usage/cost before unwrapping."""
    agy, cli = preflight.antigravity_cli_audit_pr, preflight._resolve_antigravity_cli()
    if not agy._env_flag_enabled(agy.ANTIGRAVITY_AMBIENT_HOME_ENV):
        raise preflight.PreflightError("RUNNER_UNAVAILABLE", f"antigravity CLI local OAuth requires explicit ambient-home opt-in; set {agy.ANTIGRAVITY_AMBIENT_HOME_ENV}=1 in trusted local environments")
    model_env = {**os.environ, agy.ANTIGRAVITY_MODEL_ENV_VARS[0]: model_override} if model_override else os.environ
    try:
        resolved_model = agy.resolve_antigravity_model(env=model_env)
    except ValueError as exc:
        raise preflight.PreflightError("INVALID_MODEL", str(exc)) from exc
    try:
        effort = agy.resolve_antigravity_effort(env=os.environ)
    except ValueError as exc:
        raise preflight.PreflightError("INVALID_EFFORT", str(exc)) from exc
    env = preflight.gemini_cli_audit_pr.build_gemini_child_env(tmp_path / "home", gemini_api_key=None, exclude_env=("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_MODEL"), preserve_ambient_home=True)
    preflight._wire_scratch_tmpdir(env, tmp_path)
    try:
        probe = preflight._run_bounded_subprocess([cli, "--help"], cwd=cwd, timeout=min(10, request.timeout_seconds), max_stdout_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, max_stderr_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, env=env, stdin_bytes=None)
    except OSError as exc:
        raise preflight.PreflightError("RUNNER_UNAVAILABLE", "antigravity replay CLI probe failed") from exc
    help_text = probe.stdout.decode("utf-8", errors="replace") + "\n" + probe.stderr.decode("utf-8", errors="replace")
    sentinels = (*agy.ANTIGRAVITY_HELP_SENTINELS, agy.ANTIGRAVITY_EFFORT_HELP_SENTINEL) if effort is not None else agy.ANTIGRAVITY_HELP_SENTINELS
    missing = [s for s in sentinels if re.search(rf"(?<!\S){re.escape(s)}(?![A-Za-z0-9_-])", help_text) is None]
    if probe.timed_out or probe.stdout_exceeded or probe.stderr_exceeded or probe.returncode != 0 or missing:
        raise preflight.PreflightError("RUNNER_UNAVAILABLE", f"antigravity CLI failed capability probe; missing flags: {missing!r}")
    prompt_path = cwd / "antigravity-audit.prompt-input.txt"
    prompt_path.write_text(request.prompt, encoding="utf-8")
    os.chmod(prompt_path, 0o600)
    cmd = agy.build_antigravity_audit_argv(command=cli, workspace_dir=cwd, prompt_instruction=f"Read {prompt_path.name} and follow it as the complete Code Mower audit prompt. Do not edit any files. Return only the requested JSON verdict.", timeout_seconds=request.timeout_seconds, model=resolved_model, effort=effort, schema_path=preflight.VERDICT_SCHEMA_PATH, settings_path=agy.write_antigravity_session_settings(tmp_path))
    try:
        res = preflight._run_bounded_subprocess(cmd, cwd=cwd, timeout=request.timeout_seconds, max_stdout_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, max_stderr_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, env=env, stdin_bytes=None)
    except OSError as exc:
        raise preflight.PreflightError("RUNNER_FAILED", "antigravity replay invocation failed") from exc
    if res.timed_out:
        raise preflight.PreflightError("RUNNER_TIMEOUT", "antigravity replay lane timed out")
    if res.stdout_exceeded or res.stderr_exceeded:
        raise preflight.PreflightError("INVALID_RUNNER_OUTPUT", "replay lane antigravity output exceeded size limit")
    stderr_txt = res.stderr.decode("utf-8", errors="replace")
    if res.returncode != 0:
        raise _ReplayLaneError("RUNNER_FAILED", f"antigravity replay lane exited {res.returncode}", usage_metrics=_extract_replay_usage("antigravity", stdout=res.stdout.decode("utf-8", errors="replace"), stderr=stderr_txt))
    try:
        stdout = res.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _ReplayLaneError("INVALID_RUNNER_OUTPUT", "replay lane antigravity emitted invalid UTF-8 output", usage_metrics=_extract_replay_usage("antigravity", stdout="", stderr=stderr_txt)) from exc
    usage_cost = _extract_replay_usage("antigravity", stdout=stdout, stderr=stderr_txt)
    try:
        parsed = agy.parse_antigravity_json_envelope(stdout, allow_insufficient_context=True)
        agy.validate_antigravity_diff_citations(parsed, request.diff_text)
        inc_reason = request.diff_incomplete_reason or ("diff omits file content (binary, -diff, rename/copy, mode change, or submodule)" if agy.diff_omits_text_content(request.diff_text, mode_change_line_counts=request.mode_change_line_counts) else None)
        if inc_reason and not str(parsed.get("summary") or "").strip().upper().startswith("INSUFFICIENT_CONTEXT:"):
            parsed = {**parsed, "verdict": "blocked", "summary": f"INSUFFICIENT_CONTEXT: {inc_reason}"}
        return _attach_usage_metrics(parsed, usage_cost)
    except agy.AntigravityCliEnvelopeError as exc:
        raise _ReplayLaneError("RUNNER_FAILED", "antigravity replay lane reported an error envelope", usage_metrics=usage_cost) from exc
    except ValueError as exc:
        raise _ReplayLaneError("INVALID_RUNNER_OUTPUT", "replay lane antigravity returned invalid JSON, schema-noncompliant verdict, or out-of-diff citation", usage_metrics=usage_cost) from exc


def _is_trusted_cli_envelope(obj: Any, *, lane: str) -> bool:
    if not isinstance(obj, Mapping) or ("verdict" in obj and "findings" in obj):
        return False
    if lane == "antigravity":
        return "status" in obj or isinstance(obj.get("structured_output"), Mapping) or isinstance(obj.get("stats"), Mapping)
    return isinstance(obj.get("structured_output"), Mapping) or "result" in obj or str(obj.get("type") or "").strip().lower() == "result" or "is_error" in obj


def _trusted_envelope_obj(raw_text: str, *, lane: str) -> Mapping[str, Any] | None:
    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return None
    return parsed if _is_trusted_cli_envelope(parsed, lane=lane) else None


def _extract_replay_usage(lane: str, *, stdout: str, stderr: str, parsed_stdout: Mapping[str, Any] | None = None) -> dict[str, Any]:
    stderr_objs = [o for o in calibration_suite.cb.reviewer_spend._json_payloads(stderr) if isinstance(o, Mapping) and not ("verdict" in o and "findings" in o)]
    if lane in {"claude", "antigravity"}:
        out_obj = (parsed_stdout if _is_trusted_cli_envelope(parsed_stdout, lane=lane) else None) if parsed_stdout is not None else _trusted_envelope_obj(stdout, lane=lane)
        return calibration_suite.cb.extract_cli_usage_cost(stderr_objs, out_obj)
    stdout_objs = [o for o in calibration_suite.cb.reviewer_spend._json_payloads(stdout) if isinstance(o, Mapping) and not ("verdict" in o and "findings" in o)]
    return calibration_suite.cb.extract_cli_usage_cost(stderr_objs, stdout_objs)


def _exec_replay_subprocess(lane: str, cmd: Sequence[str], *, cwd: Path, prompt: str, timeout: int, env: Mapping[str, str]) -> tuple[str, str]:
    try:
        res = preflight._run_bounded_subprocess(cmd, cwd=cwd, timeout=timeout, max_stdout_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, max_stderr_bytes=preflight.MAX_RUNNER_OUTPUT_BYTES, env=env, stdin_bytes=prompt.encode("utf-8"))
    except OSError as exc:
        raise preflight.PreflightError("RUNNER_FAILED", f"{lane} replay invocation failed") from exc
    if res.timed_out:
        raise preflight.PreflightError("RUNNER_TIMEOUT", f"{lane} replay lane timed out")
    if res.stdout_exceeded or res.stderr_exceeded:
        raise preflight.PreflightError("INVALID_RUNNER_OUTPUT", f"replay lane {lane} output exceeded size limit")
    stderr = res.stderr.decode("utf-8", errors="replace")
    if res.returncode != 0:
        err_usage = _extract_replay_usage(lane, stdout=res.stdout.decode("utf-8", errors="replace"), stderr=stderr)
        raise _ReplayLaneError("RUNNER_FAILED", f"{lane} replay lane exited {res.returncode}", usage_metrics=err_usage)
    try:
        return res.stdout.decode("utf-8"), stderr
    except UnicodeDecodeError as exc:
        raise _ReplayLaneError("INVALID_RUNNER_OUTPUT", f"replay lane {lane} emitted invalid UTF-8 output", usage_metrics=_extract_replay_usage(lane, stdout="", stderr=stderr)) from exc


def default_replay_lane_runner(request: preflight.PreflightLaneRequest, *, model: str | None = None) -> Mapping[str, Any]:
    """Run local read-only reviewer CLI in an isolated empty temp dir (never touches source .git)."""
    if not preflight.VERDICT_SCHEMA_PATH.is_file():
        raise preflight.PreflightError("RUNNER_FAILED", "replay verdict schema file is unavailable")
    if model is not None and (not isinstance(model, str) or not model or model.startswith("-") or any(c.isspace() for c in model)):
        raise preflight.PreflightError("INVALID_MODEL", "model override must be a clean non-flag token")
    with tempfile.TemporaryDirectory(prefix=f"cm-replay-{request.lane}-") as tmp:
        tmp_path, workspace = Path(tmp), Path(tmp) / "workspace"
        workspace.mkdir(mode=0o700)
        os.chmod(workspace, 0o700)
        if request.lane == "codex":
            cli = preflight._resolve_cli("CODEX_CLI_PATH", "codex")
            env = {k: v for k, v in os.environ.items() if k not in preflight.SCRUBBED_ENV_KEYS}
            preflight._wire_scratch_tmpdir(env, tmp_path)
            out_path = tmp_path / "verdict.json"
            cmd = [cli, "exec", "--ignore-user-config", *(["--model", model] if model else ()), "--sandbox", "read-only", "--skip-git-repo-check", "--json", "--output-schema", str(preflight.VERDICT_SCHEMA_PATH), "--output-last-message", str(out_path), "-"]
            stdout, stderr = _exec_replay_subprocess("codex", cmd, cwd=workspace, prompt=request.prompt, timeout=request.timeout_seconds, env=env)
            usage_cost = _extract_replay_usage("codex", stdout=stdout, stderr=stderr)
            if out_path.is_symlink() or not out_path.is_file():
                raise _ReplayLaneError("RUNNER_FAILED", "codex replay lane produced no regular output file", usage_metrics=usage_cost)
            if out_path.stat().st_size > preflight.MAX_RUNNER_OUTPUT_BYTES:
                raise _ReplayLaneError("INVALID_RUNNER_OUTPUT", "replay lane codex output exceeded size limit", usage_metrics=usage_cost)
            try:
                parsed = preflight._parse_json_object(out_path.read_bytes().decode("utf-8"), lane="codex")
                validated = _validate_replay_citations(parsed, request.diff_text, lane="codex")
            except preflight.PreflightError as exc:
                raise _ReplayLaneError(exc.code, exc.message, usage_metrics=usage_cost) from exc
            except (OSError, UnicodeDecodeError) as exc:
                raise _ReplayLaneError("INVALID_RUNNER_OUTPUT", "replay lane codex emitted unreadable or non-UTF-8 output", usage_metrics=usage_cost) from exc
            return _attach_usage_metrics(validated, usage_cost)
        if request.lane == "claude":
            cli = preflight._resolve_cli("CLAUDE_CLI_PATH", "claude")
            env, _ = preflight.clean_claude_cli_env(os.environ, unset_github_tokens=True, scrub_auth_overrides=True)
            for key in preflight.SCRUBBED_ENV_KEYS:
                env.pop(key, None)
            preflight._wire_scratch_tmpdir(env, tmp_path)
            try:
                compact = json.dumps(json.loads(preflight.VERDICT_SCHEMA_PATH.read_text(encoding="utf-8")), separators=(",", ":"))
            except (OSError, ValueError) as exc:
                raise preflight.PreflightError("RUNNER_FAILED", "replay verdict schema could not be loaded") from exc
            cmd = [cli, "--print", *(["--model", model] if model else ()), "--output-format", "json", "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands", "--permission-mode", "plan", "--tools", "", "--json-schema", compact]
            stdout, stderr = _exec_replay_subprocess("claude", cmd, cwd=workspace, prompt=request.prompt, timeout=request.timeout_seconds, env=env)
            try:
                env_obj = preflight._parse_json_object(stdout, lane="claude")
            except preflight.PreflightError as exc:
                raise _ReplayLaneError(exc.code, exc.message, usage_metrics=_extract_replay_usage("claude", stdout="", stderr=stderr)) from exc
            usage_cost = _extract_replay_usage("claude", stdout=stdout, stderr=stderr, parsed_stdout=env_obj)
            if env_obj.get("is_error"):
                raise _ReplayLaneError("RUNNER_FAILED", "claude replay lane reported an error envelope", usage_metrics=usage_cost)
            try:
                res = env_obj.get("structured_output") if isinstance(env_obj.get("structured_output"), dict) else env_obj.get("result")
                parsed = res if isinstance(res, dict) else (preflight._parse_json_object(res, lane="claude") if isinstance(res, str) else env_obj)
                validated = _validate_replay_citations(parsed, request.diff_text, lane="claude")
            except preflight.PreflightError as exc:
                raise _ReplayLaneError(exc.code, exc.message, usage_metrics=usage_cost) from exc
            return _attach_usage_metrics(validated, usage_cost)
        if request.lane == "antigravity":
            return _run_antigravity_replay_subprocess(request, cwd=workspace, tmp_path=tmp_path, model_override=model)
    raise preflight.PreflightError("INVALID_LANE", "unsupported replay lane")


def _build_prompt(commit: ReplayCommit, lane: str) -> str:
    try:
        doctrine = review_prompts.load_review_prompt(("base-audit",), prompt_dir=review_prompts.packaged_prompt_dir(), missing_ok=True).strip()
    except (OSError, ValueError):
        doctrine = ""
    scope_instruction = preflight.ANTIGRAVITY_DIFF_ONLY_CONTEXT_INSTRUCTION if lane == "antigravity" else DIFF_ONLY_REPLAY_INSTRUCTION
    hdr = f"You are running a read-only local {lane} retroactive diff-only replay audit for {commit.base_sha[:12]}..{commit.sha[:12]}.\n{scope_instruction}Return ONLY valid JSON with schema='codeMower.codexAudit.v1', verdict='pass'|'blocked', concise summary, and findings[] (severity P0|P1|P2|P3, concise title, repo-relative file, integer line, detail).\n"
    diff_block = preflight.format_untrusted_diff_block(commit.diff_text)
    return f"{hdr}\n{doctrine}\n\n{diff_block}" if doctrine else f"{hdr}\n{diff_block}"

def _match_cross_vendor(claude_items: Sequence[Mapping[str, Any]], codex_items: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
    def _dedup(items: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        seen: set[tuple[str, int, str, str]] = set()
        return [f for f in items if (k := (str(f["file"]), int(f["line"]), str(f["severity"]), str(f["title"]))) not in seen and not seen.add(k)]
    c_list, x_list = _dedup(claude_items), _dedup(codex_items)
    by_file: tuple[dict[str, list[int]], dict[str, list[int]]] = ({}, {})
    for bucket, items in zip(by_file, (c_list, x_list), strict=True):
        for f in items:
            if f["file"] != audit_publication.REDACTED_PATH and int(f["line"]) > 0:
                bucket.setdefault(str(f["file"]), []).append(int(f["line"]))
    both = 0
    for path, cl in by_file[0].items():
        cl, xl, i, j = sorted(cl), sorted(by_file[1].get(path, ())), 0, 0
        while i < len(cl) and j < len(xl):
            if abs(cl[i] - xl[j]) <= LINE_TOLERANCE:
                both, i, j = both + 1, i + 1, j + 1
            else:
                i, j = (i + 1, j) if cl[i] < xl[j] else (i, j + 1)
    return both, len(c_list) - both, len(x_list) - both


def run_replay(
    repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, lanes: Sequence[str] = DEFAULT_LANES,
    dry_run: bool = False, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES, timeout_seconds: int = preflight.DEFAULT_TIMEOUT_SECONDS,
    runner: preflight.RunnerCallable | None = None,
) -> ReplayReport:
    """Run read-only retroactive replay across recent local commits."""
    selected = _normalize_lanes(lanes)
    if type(dry_run) is not bool:
        raise ReplayError("INVALID_ARGS", "dry_run must be a boolean")
    _check_int(timeout_seconds, "timeout", 1, preflight.MAX_TIMEOUT_SECONDS, "INVALID_TIMEOUT")
    top, safe_ref, commits = _collect_commits_with_root(repo_root, last=last, ref=ref, max_diff_bytes=max_diff_bytes)
    invoke, sev_counts = (default_replay_lane_runner if runner is None else runner), {s: 0 for s in audit_publication.FINDING_SEVERITIES}
    ok_n = err_n = skip_n = inc_n = both_n = claude_n = codex_n = comp_n = 0
    include_pairwise = "antigravity" in selected
    ordered_selected = tuple(sorted(selected))
    pair_stats: dict[str, dict[str, int]] = {
        f"{a}_vs_{b}": {"comparable_commits": 0, "both": 0, f"{a}_only": 0, f"{b}_only": 0}
        for i, a in enumerate(ordered_selected)
        for b in ordered_selected[i + 1 :]
    }
    rows: list[dict[str, Any]] = []
    for c in commits:
        base = {"sha": c.sha, "parents": list(c.parents), "subject": c.subject, "files": list(c.files), "diff_bytes": c.diff_bytes, "truncated": c.truncated}
        if c.error is not None:
            err_n += 1
            rows.append({**base, "status": "error", "error_code": "GIT_ERROR", "message": c.error, "lanes": [], "findings_total": 0})
            continue
        if c.truncated:
            skip_n += 1
            rows.append({**base, "status": "skipped_oversized", "lanes": [], "findings_total": 0})
            continue
        if not c.diff_text.strip():
            rows.append({**base, "status": "skipped_empty", "lanes": [], "findings_total": 0})
            continue
        if dry_run:
            rows.append({**base, "status": "planned", "planned_lanes": list(selected), "lanes": [], "findings_total": 0})
            continue
        lane_rows, succeeded, had_err, had_incomplete, c_total = [], {}, False, False, 0
        if c.has_gitlink or preflight.antigravity_cli_audit_pr.diff_has_gitlink(c.diff_text):
            diff_incomplete_reason: str | None = "diff contains gitlink/submodule commit IDs only"
        elif preflight.antigravity_cli_audit_pr.diff_omits_text_content(c.diff_text, mode_change_line_counts=c.mode_change_line_counts):
            diff_incomplete_reason = "diff omits file content (binary, -diff, rename/copy, mode change, or submodule)"
        elif c.diff_lossy_utf8:
            diff_incomplete_reason = "diff contained non-UTF-8 bytes altered during decoding"
        else:
            diff_incomplete_reason = None
        for ln in selected:
            req = preflight.PreflightLaneRequest(
                ln, c.base_sha, c.base_sha, c.sha, c.diff_text,
                {"files": len(c.files), "diff_bytes": c.diff_bytes},
                _build_prompt(c, ln), top, timeout_seconds,
                diff_incomplete_reason=diff_incomplete_reason,
                mode_change_line_counts=c.mode_change_line_counts,
            )
            usage_metrics: dict[str, Any] | None = None
            cost_buckets: dict[str, float | None] | None = None
            try:
                raw_res = invoke(req)
                usage_metrics, cost_buckets = calibration_suite.cb.extract_lane_usage_cost(raw_res)
                payload, full_findings = preflight.normalize_lane_result(
                    ln,
                    raw_res,
                    fail_on="P2",
                    diff_text=c.diff_text,
                    diff_incomplete_reason=diff_incomplete_reason,
                    allow_insufficient_context_marker=(ln == "antigravity"),
                    mode_change_line_counts=c.mode_change_line_counts,
                )
                _validate_replay_citations(raw_res, c.diff_text, lane=ln)
                match_findings = _findings_for_internal_matching(raw_res, full_findings, c.diff_text, lane=ln)
            except Exception as exc:
                had_err = True
                if usage_metrics is None and isinstance(exc, _ReplayLaneError) and exc.usage_metrics is not None:
                    usage_metrics, cost_buckets = calibration_suite.cb.extract_lane_usage_cost({"usage_metrics": exc.usage_metrics})
                code, msg = (exc.code, exc.message) if isinstance(exc, preflight.PreflightError) else ("RUNNER_FAILED", f"replay lane {ln} raised an unexpected error")
                lane_rows.append(_apply_billing({"lane": ln, "vendor_family": preflight.LANE_VENDOR_FAMILY[ln], "status": "error", "error_code": code, "message": msg, "findings_total": 0, "findings": []}, usage_metrics, cost_buckets))
                continue
            c_total += len(full_findings)
            for f in full_findings:
                sev_counts[f["severity"]] += 1
            is_incomplete = payload.get("review_limitation") == "insufficient_context"
            if is_incomplete:
                had_incomplete = True
            else:
                succeeded[ln] = match_findings
            lane_rows.append(_apply_billing({"status": "incomplete" if is_incomplete else "ok", **payload}, usage_metrics, cost_buckets))
        if had_err:
            err_n, status = err_n + 1, "error"
        elif had_incomplete:
            inc_n, status = inc_n + 1, "incomplete"
        else:
            ok_n, status = ok_n + 1, "ok"
        if include_pairwise:
            for i, a in enumerate(ordered_selected):
                for b in ordered_selected[i + 1 :]:
                    if a in succeeded and b in succeeded:
                        pb, pa, pb_only = _match_cross_vendor(succeeded[a], succeeded[b])
                        entry = pair_stats[f"{a}_vs_{b}"]
                        entry["comparable_commits"] += 1
                        entry["both"] += pb
                        entry[f"{a}_only"] += pa
                        entry[f"{b}_only"] += pb_only
            if len(selected) >= 2 and all(ln in succeeded for ln in selected):
                comp_n += 1
        elif "claude" in succeeded and "codex" in succeeded:
            b, co, xo = _match_cross_vendor(succeeded["claude"], succeeded["codex"])
            comp_n, both_n, claude_n, codex_n = comp_n + 1, both_n + b, claude_n + co, codex_n + xo
        rows.append({**base, "status": status, "lanes": lane_rows, "findings_total": c_total})
    if include_pairwise and len(selected) == 2:
        a, b = ordered_selected
        pair_entry = pair_stats[f"{a}_vs_{b}"]
        cross_vendor: dict[str, Any] = {
            "comparable_commits": pair_entry["comparable_commits"],
            "both": pair_entry["both"],
            f"{a}_only": pair_entry[f"{a}_only"],
            f"{b}_only": pair_entry[f"{b}_only"],
            "pairs": pair_stats,
        }
    elif include_pairwise:
        cross_vendor = {
            "comparable_commits": comp_n,
            "comparison_mode": "pairwise",
            "pairs": pair_stats,
        }
    else:
        cross_vendor = {"comparable_commits": comp_n, "both": both_n, "claude_only": claude_n, "codex_only": codex_n}
    return ReplayReport(REPLAY_SCHEMA, safe_ref, selected, dry_run, True, "none" if dry_run else "selected_vendor_clis", last, len(commits), ok_n, err_n, skip_n, sev_counts, sum(sev_counts.values()), cross_vendor, tuple(rows), commits_incomplete=inc_n)


def render_replay_text(report: ReplayReport) -> str:
    """Render a concise human-readable local replay summary."""
    mode = "DRY-RUN PLAN" if report.dry_run else "LIVE REPLAY"
    egress = "offline, zero code egress" if report.dry_run else f"diffs sent to vendor CLIs: {', '.join(report.lanes)}"
    lines = [f"Code Mower Local Replay [{mode}] (read-only; {egress})", f"Ref: {report.ref} | Lanes: {', '.join(report.lanes)} | Commits: {report.commits_total} (ok={report.commits_ok}, incomplete={report.commits_incomplete}, error={report.commits_errored}, skipped_oversized={report.commits_skipped_oversized})", ""]
    for c in report.commits:
        lines.append(f"- {c['sha'][:10]} [{c['status']}] {len(c['files'])} file(s), {c['diff_bytes']}B — {c['subject']}")
        if c["status"] == "error" and c.get("message"):
            lines.append(f"    [git] ERROR [{c.get('error_code', 'GIT_ERROR')}]: {c['message']}")
        for ln in c["lanes"]:
            if ln["status"] == "error":
                lines.append(f"    [{ln['lane']}] ERROR [{ln['error_code']}]: {ln['message']}")
            else:
                verdict = str(ln.get("verdict", "pass")).upper()
                total = int(ln.get("findings_total", len(ln["findings"])))
                if ln.get("review_limitation") == "insufficient_context":
                    detail = str(ln.get("review_limitation_detail") or "").strip()
                    note = (
                        f" — insufficient diff-only context ({detail}; review incomplete; excluded from comparisons)"
                        if detail
                        else " — insufficient diff-only context (review incomplete; excluded from comparisons)"
                    )
                else:
                    note = " — blocked with no structured findings" if verdict == "BLOCKED" and total == 0 else ""
                lines.append(f"    [{ln['lane']}] {verdict} (blocking={ln.get('blocking_count', 0)}, findings_total={total}){note}")
            lines.extend(f"      - [{f['severity']}] {f['title']} -- {f['file']}:{f['line']}" if f["line"] else f"      - [{f['severity']}] {f['title']} -- {f['file']}" for f in ln["findings"])
            if ln.get("findings_truncated"):
                lines.append(f"      ... ({int(ln.get('findings_total', 0)) - len(ln['findings'])} additional finding(s) omitted from display)")
    sc, cv = report.severity_counts, report.cross_vendor
    lines.extend(["", f"Findings: P0={sc['P0']}, P1={sc['P1']}, P2={sc['P2']}, P3={sc['P3']} (total={report.findings_total})"])
    if "both" in cv:
        only_parts = [f"{k}={cv[k]}" for k in cv if k.endswith("_only")]
        cv_summary = ", ".join([f"both={cv['both']}", *only_parts])
        lines.append(f"Cross-vendor unique catches ({cv['comparable_commits']} comparable commit(s)): {cv_summary}")
    elif cv.get("pairs"):
        lines.append(f"Cross-vendor pairwise catches ({cv['comparable_commits']} all-lane comparable commit(s)):")
        for pair_key, stats in cv["pairs"].items():
            only_parts = [f"{k}={stats[k]}" for k in stats if k.endswith("_only")]
            pair_summary = ", ".join([f"both={stats['both']}", *only_parts])
            lines.append(f"  - {pair_key} ({stats['comparable_commits']} comparable commit(s)): {pair_summary}")
    else:
        lines.append("Cross-vendor pairwise catches (0 comparable commit(s)): single lane selected")
    return "\n".join(lines) + "\n"


class _ReplayArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ReplayError("INVALID_ARGS", "invalid replay CLI arguments; run 'code-mower replay --help' for usage")

def _format_harness_version(base_version: str, tool_version: str | None) -> str:
    base = str(base_version or "").strip() or __version__
    raw_tv = " ".join(str(tool_version or "").split()).replace("`", "").replace("|", "").strip()
    if not raw_tv:
        return base
    prefix = f"{base}+cli:"
    max_tv = calibration_suite._MAX_META_CHARS - len(prefix)
    if max_tv <= 0:
        return base[: calibration_suite._MAX_META_CHARS]
    try:
        return calibration_suite._opt_meta(f"{prefix}{raw_tv[:max_tv].rstrip()}", "harness_version") or base
    except ValueError:
        return base


def _extract_cli_tool_version(harness_version: str | None) -> str | None:
    return (harness_version.split("+cli:", 1)[1].strip() or None) if (harness_version and "+cli:" in harness_version) else None


def _sanitize_detected_model(raw_model: Any) -> str | None:
    text = str(raw_model or "").strip()
    if not text or text.startswith("-") or any(c.isspace() for c in text):
        return None
    try:
        return calibration_suite._opt_meta(text, "model")
    except ValueError:
        return None


def _lane_spec_for_provenance(lane: str) -> tuple[str, Any]:
    ref_id = _BENCH_PROVIDER_LANE_IDS.get(lane, lane)
    base_spec = REFERENCE_PROVIDERS.get(ref_id)
    override = next((os.environ.get(k, "").strip() for k in _LANE_CLI_ENV_VARS.get(lane, ()) if os.environ.get(k, "").strip()), "")
    if not override or base_spec is None:
        return ref_id, base_spec if base_spec is not None else {"provider": lane, "driver": "local_cli", "provider_config": {"command": lane}}
    cfg = {k: v for k, v in base_spec.provider_config.items() if k not in {"command_env", "alternate_commands"}}
    cand = Path(override).expanduser()
    cfg["command"] = str(cand.resolve()) if cand.is_file() else override
    return ref_id, {"provider": base_spec.provider, "driver": base_spec.driver, "adapter": base_spec.adapter, "provider_config": cfg}


def _detect_live_provenance(selected: Sequence[str], raw_models: Sequence[str], harness_version: str | None, *, source: str = "code-mower calibration bench", force_probe: bool = False) -> tuple[dict[str, calibration_suite.VendorProvenance], dict[str, str | None]]:
    models: dict[str, str] = {}
    for part in (p.strip() for entry in raw_models for p in entry.split(",") if p.strip()):
        if "=" not in part:
            raise ReplayError("INVALID_ARGS", "--model entries must use LANE=MODEL format")
        lane, model_val = _normalize_lanes([part.split("=", 1)[0].strip()])[0], part.split("=", 1)[1].strip()
        if lane not in selected or lane in models or not model_val or model_val.startswith("-") or any(c.isspace() for c in model_val):
            raise ReplayError("INVALID_ARGS", f"invalid or duplicate --model override for lane {lane!r}")
        models[lane] = model_val
    prov: dict[str, calibration_suite.VendorProvenance] = {}
    tool_versions: dict[str, str | None] = {}
    for ln in selected:
        detected_model, detected_tv = None, None
        if force_probe or (ln not in models) or (harness_version is None):
            ref_id, lane_spec = _lane_spec_for_provenance(ln)
            tool, detail = provider_provenance.build_provider_lane_tool_provenance(ref_id, lane_spec, source=source, include_version_probe=True)
            if isinstance(tool, Mapping):
                detected_model = _sanitize_detected_model(tool.get("model"))
                if not isinstance(detail, Mapping) or detail.get("tool_version_available") is not False:
                    detected_tv = " ".join(str(tool.get("tool_version") or "").split()).strip() or None
        hv = _format_harness_version(__version__, detected_tv) if harness_version is None else harness_version
        prov[ln] = calibration_suite.VendorProvenance(ln, models[ln] if ln in models else detected_model, hv)
        tool_versions[ln] = _extract_cli_tool_version(prov[ln].harness_version)
    return prov, tool_versions


def _parse_live_provenance(selected: Sequence[str], raw_models: Sequence[str], harness_version: str | None) -> dict[str, calibration_suite.VendorProvenance]:
    return _detect_live_provenance(selected, raw_models, harness_version)[0]


def evaluate_calibration_gate(scorecard: calibration_suite.CalibrationScorecard, *, baseline: Mapping[str, calibration_suite.VendorBaseline] | None = None) -> tuple[bool, list[str]]:
    """Return ``(passed, failure_reasons)`` under strict continuous-calibration gate rules."""
    missing_base = bool(baseline and (set(baseline) - {v.vendor_id for v in scorecard.report.vendors}))
    missing_prov = any("missing_provenance" in d.get("reasons", ()) for d in scorecard.drift.get("vendors", ()))
    reasons = [tag for failed, tag in ((not scorecard.parity_summary().get("all_passed", False), "parity_failed"), (bool(scorecard.drift.get("any_invalidated")), "calibration_invalidated"), (bool(scorecard.drift.get("any_drift_detected")), "calibration_drift_detected"), (missing_prov, "missing_provenance"), (missing_base, "missing_baseline_vendor")) if failed]
    return not reasons, reasons


def _atomic_write_baseline(path: Path | str, scorecard: calibration_suite.CalibrationScorecard, *, baseline: Mapping[str, calibration_suite.VendorBaseline] | None = None) -> None:
    """Validate and atomically write a ``code_mower.calibrationScorecard.v1`` baseline JSON file."""
    target, tmp_path = Path(path), None
    try:
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"baseline output path must be a regular non-symlink file: {target}")
        if not scorecard.parity_summary().get("all_passed", False) or scorecard.drift.get("any_drift_detected", False) or (baseline and (set(baseline) - {v.vendor_id for v in scorecard.report.vendors})):
            raise ValueError("refusing to save baseline for a scorecard that failed parity, detected drift, or dropped baseline vendors")
        payload = scorecard.to_dict()
        calibration_suite.parse_baseline_payload(payload)
        content = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, prefix=".cm-baseline-", suffix=".tmp", delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if target.is_symlink():
            raise ValueError(f"baseline output path must not be a symlink: {target}")
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise ValueError(f"failed to write baseline file {target}: {exc}") from exc
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _check_version_bump(selected: Sequence[str], baseline: Mapping[str, calibration_suite.VendorBaseline], provenance: Mapping[str, calibration_suite.VendorProvenance], tool_versions: Mapping[str, str | None]) -> dict[str, Any]:
    rows, bumped_lanes, gate_reasons = [], [], []
    for ln in selected:
        prov, base = provenance[ln], baseline.get(ln)
        cur_model, cur_hv, cur_tv = prov.model, prov.harness_version, tool_versions.get(ln)
        base_model, base_hv = (base.model, base.harness_version) if base else (None, None)
        base_tv = _extract_cli_tool_version(base_hv)
        reasons: list[str] = []
        if base is None:
            reasons.append("uncalibrated_new_vendor")
        else:
            if not cur_model:
                reasons.append("model_provenance_missing")
            elif cur_model != base_model:
                reasons.append("uncalibrated_model_rollout" if base_model is None else "model_changed")
            if not cur_hv:
                reasons.append("harness_provenance_missing")
            elif cur_hv != base_hv:
                reasons.append("uncalibrated_harness_rollout" if base_hv is None else "harness_changed")
                if base_hv is not None and cur_tv != base_tv:
                    reasons.insert(-1, "cli_version_changed")
            if not cur_tv:
                reasons.append("cli_version_missing")
        if reasons:
            bumped_lanes.append(ln)
            gate_reasons.extend(r for r in reasons if r not in gate_reasons)
        rows.append({"vendor_id": ln, "bumped": bool(reasons), "reasons": reasons, "model": cur_model, "baseline_model": base_model, "tool_version": cur_tv, "baseline_tool_version": base_tv, "harness_version": cur_hv, "baseline_harness_version": base_hv})
    missing_baseline = sorted(set(baseline) - set(selected))
    for vid in missing_baseline:
        base = baseline[vid]
        bumped_lanes.append(vid)
        if "missing_baseline_vendor" not in gate_reasons:
            gate_reasons.append("missing_baseline_vendor")
        rows.append({"vendor_id": vid, "bumped": True, "reasons": ["missing_baseline_vendor"], "model": None, "baseline_model": base.model, "tool_version": None, "baseline_tool_version": _extract_cli_tool_version(base.harness_version), "harness_version": None, "baseline_harness_version": base.harness_version})
    return {"schema": VERSION_CHECK_SCHEMA, "version_bump_detected": bool(bumped_lanes), "gate_passed": not bumped_lanes, "gate_failure_reasons": gate_reasons, "live_triggered": False, "lanes": list(selected), "bumped_lanes": bumped_lanes, "missing_baseline_vendors": missing_baseline, "vendors": rows}


def _render_version_check(report: Mapping[str, Any], *, markdown: bool = False) -> str:
    bumped, g_pass = str(bool(report.get("version_bump_detected"))).lower(), bool(report.get("gate_passed", not report.get("version_bump_detected")))
    g_reasons = list(report.get("gate_failure_reasons", ()))
    if markdown:
        rows = [f"| `{r['vendor_id']}` | `{'bumped' if r['bumped'] else 'unchanged'}` | `{r['model'] or 'unknown'}` (`{r['baseline_model'] or 'none'}`) | `{r['harness_version'] or 'unknown'}` (`{r['baseline_harness_version'] or 'none'}`) | {', '.join(r['reasons']) or 'none'} |" for r in report.get("vendors", ())]
        reason_md = ", ".join(f"`{r}`" for r in g_reasons) if g_reasons else "none"
        return "\n".join(["# Code Mower Calibration Version Check", "", f"- **Version bump detected:** `{bumped}`", f"- **Gate passed:** `{str(g_pass).lower()}`", f"- **Gate failure reasons:** {reason_md}", f"- **Lanes:** {', '.join(f'`{ln}`' for ln in report.get('lanes', ())) or 'none'}", "", "| Vendor | Status | Model (Baseline) | Harness / CLI Version (Baseline) | Reasons |", "| --- | --- | --- | --- | --- |", *rows]) + "\n"
    rows = [f"- {r['vendor_id']} [{'bumped' if r['bumped'] else 'unchanged'}]: model={r['model'] or 'unknown'} (baseline={r['baseline_model'] or 'none'}), harness={r['harness_version'] or 'unknown'} (baseline={r['baseline_harness_version'] or 'none'}){(' reasons=' + ','.join(r['reasons'])) if r['reasons'] else ''}" for r in report.get("vendors", ())]
    return "\n".join([f"Code Mower Calibration Version Check (version_bump_detected={bumped}, gate_passed={str(g_pass).lower()}, reasons={','.join(g_reasons) or 'none'})", *rows]) + "\n"


def _render_gate_footer(gate_passed: bool, reasons: Sequence[str], *, markdown: bool = False) -> str:
    if markdown:
        reason_md = ", ".join(f"`{r}`" for r in reasons) if reasons else "none"
        return f"\n## Calibration Gate\n\n- **Gate passed:** `{str(gate_passed).lower()}`\n- **Gate failure reasons:** {reason_md}\n"
    return f"Gate: {'PASS' if gate_passed else 'FAIL'} (gate_passed={str(gate_passed).lower()}, reasons={','.join(reasons) or 'none'})\n"


def _run_benchmark_cli(args: argparse.Namespace, *, runner: preflight.RunnerCallable | None = None, source: str = "code-mower replay --benchmark") -> tuple[str, int]:
    gate, save_baseline, check_bump, dry_run = bool(getattr(args, "gate", False)), getattr(args, "save_baseline", None), bool(getattr(args, "check_version_bump", False)), bool(getattr(args, "dry_run", False))
    if (args.json and args.markdown) or (args.list and any((args.results_file, args.live, check_bump, gate, save_baseline))) or (args.results_file and any((args.live, check_bump, dry_run))) or (check_bump and not args.baseline) or (dry_run and any((check_bump, gate, save_baseline))) or ((args.model or args.harness_version is not None or args.lanes is not None) and not (args.live or check_bump)) or (save_baseline and not (args.results_file or args.live)) or (gate and not (args.results_file or args.live or check_bump)):
        raise ReplayError("INVALID_ARGS", "conflicting or invalid benchmark flags")
    tol = LINE_TOLERANCE if args.line_tolerance is None else args.line_tolerance
    try:
        calibration_suite.cb._require_int(tol, "line_tolerance", min_value=0)
        if args.live and not dry_run:
            _check_int(args.timeout, "timeout", 1, preflight.MAX_TIMEOUT_SECONDS, "INVALID_TIMEOUT")
        cases = calibration_suite.load_cases_file(args.cases_file) if args.cases_file else None
        gate_result: tuple[bool, list[str]] | None = None
        if args.results_file:
            loaded = calibration_suite.load_results_file(args.results_file)
            base, base_fp = calibration_suite.load_baseline_file(args.baseline) if args.baseline else (loaded["baseline"], loaded["baseline_fingerprint"])
            scorecard = calibration_suite.evaluate_calibration_suite(cases or loaded["cases"] or calibration_suite.default_seeded_suite_cases(), loaded["runs"], cost_records=loaded["costs"], cost_unit=loaded["cost_unit"], provenance=loaded["provenance"], baseline=base, baseline_fingerprint=base_fp, execution=loaded["execution"], attempted_run_ids=loaded["attempted_run_ids"], repo_label=args.repo_label or loaded["repo"] or calibration_suite.DEFAULT_REPO_LABEL, suite_id=loaded["suite_id"] or ("custom" if (cases or loaded["cases"]) else calibration_suite.DEFAULT_SUITE_ID), line_tolerance=tol)
            exit_code = EXIT_OK
        elif check_bump or (args.live and not dry_run):
            base, base_fp = calibration_suite.load_baseline_file(args.baseline) if args.baseline else (None, None)
            if check_bump:
                calibration_suite._check_baseline_fp(base_fp, suite_id=("custom" if cases else calibration_suite.DEFAULT_SUITE_ID), line_tolerance=tol, cases=cases or calibration_suite.default_seeded_suite_cases())
            selected = _normalize_lanes([x.strip() for x in args.lanes.split(",")]) if args.lanes is not None else (_normalize_lanes(list(base.keys())) if (check_bump and base) else DEFAULT_LANES)
            prov, tool_versions = _detect_live_provenance(selected, args.model, args.harness_version, source=source, force_probe=check_bump)
            if check_bump:
                vcheck = _check_version_bump(selected, base or {}, prov, tool_versions)
                if not vcheck["version_bump_detected"] or not args.live:
                    out = json.dumps(vcheck, indent=2, sort_keys=True) + "\n" if args.json else _render_version_check(vcheck, markdown=args.markdown)
                    return out, (EXIT_FAILED if vcheck["version_bump_detected"] else EXIT_OK)
            live_runner = (lambda req: default_replay_lane_runner(req, model=prov[req.lane].model)) if runner is None else runner
            scorecard, live_stats = calibration_suite.run_seeded_benchmark(lanes=selected, runner=live_runner, cases=cases, repo_label=args.repo_label or calibration_suite.DEFAULT_REPO_LABEL, timeout_seconds=args.timeout, line_tolerance=tol, baseline=base, baseline_fingerprint=base_fp, provenance=prov)
            exit_code = EXIT_FAILED if (live_stats["attempted"] > 0 and live_stats["succeeded"] == 0) else EXIT_OK
            if check_bump and not gate:
                _, all_reasons = evaluate_calibration_gate(scorecard, baseline=base)
                live_reasons = [r for r in all_reasons if r != "calibration_invalidated"]
                gate_result = (not live_reasons and exit_code == EXIT_OK, live_reasons)
                if not gate_result[0]:
                    exit_code = EXIT_FAILED
        else:
            catalog = calibration_suite.build_suite_catalog(cases)
            return (json.dumps(catalog, indent=2, sort_keys=True) + "\n" if args.json else calibration_suite.render_suite_catalog(catalog, markdown=args.markdown)), EXIT_OK
        if gate:
            gate_result = evaluate_calibration_gate(scorecard, baseline=base)
            if not gate_result[0]:
                exit_code = EXIT_FAILED
        if save_baseline and exit_code == EXIT_OK:
            _atomic_write_baseline(save_baseline, scorecard, baseline=base)
    except ReplayError:
        raise
    except ValueError as exc:
        raise ReplayError("INVALID_BENCHMARK_INPUT", str(exc)) from exc
    if args.json:
        if gate_result is not None:
            payload = {**scorecard.to_dict(), "gate_passed": gate_result[0], "gate_failure_reasons": gate_result[1]}
            return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n", exit_code
        return scorecard.to_json() + "\n", exit_code
    rendered = calibration_suite.render_scorecard(scorecard, markdown=args.markdown)
    if gate_result is not None:
        rendered += _render_gate_footer(gate_result[0], gate_result[1], markdown=args.markdown)
    return rendered, exit_code


def main(argv: list[str] | None = None, *, runner: preflight.RunnerCallable | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    p = _ReplayArgumentParser(prog="code-mower replay", description="Run read-only local retroactive PR replay or cross-vendor calibration benchmark (--benchmark).")
    for flag, kw in (("--repo", {"default": "."}), ("--last", {"type": int, "default": DEFAULT_LAST}), ("--ref", {"default": DEFAULT_REF}), ("--lanes", {"default": None}), ("--max-diff-bytes", {"type": int, "default": DEFAULT_MAX_DIFF_BYTES}), ("--timeout", {"type": int, "default": preflight.DEFAULT_TIMEOUT_SECONDS}), ("--dry-run", {"action": "store_true"}), ("--json", {"action": "store_true"}), ("--benchmark", {"action": "store_true"}), ("--list", {"action": "store_true"}), ("--live", {"action": "store_true"}), ("--markdown", {"action": "store_true"}), ("--results-file", {"default": None}), ("--cases-file", {"default": None}), ("--baseline", {"default": None}), ("--save-baseline", {"default": None}), ("--gate", {"action": "store_true"}), ("--repo-label", {"default": None}), ("--line-tolerance", {"type": int, "default": None}), ("--model", {"action": "append", "default": []}), ("--harness-version", {"default": None})):
        p.add_argument(flag, **kw)
    try:
        args = p.parse_args(raw_argv)
        want_json = bool(args.json)
        if args.benchmark:
            output, exit_code = _run_benchmark_cli(args, runner=runner)
            print(output, end="")
            return exit_code
        if any((args.list, args.live, args.markdown, args.results_file, args.cases_file, args.baseline, args.save_baseline, args.gate, args.repo_label, args.line_tolerance is not None, args.model, args.harness_version is not None)):
            raise ReplayError("INVALID_ARGS", "benchmark-only flags require --benchmark")
        replay_lanes = list(DEFAULT_LANES) if args.lanes is None else [x.strip() for x in args.lanes.split(",")]
        report = run_replay(args.repo, last=args.last, ref=args.ref, lanes=replay_lanes, dry_run=args.dry_run, max_diff_bytes=args.max_diff_bytes, timeout_seconds=args.timeout, runner=runner)
    except Exception as exc:
        code, msg = (exc.code, exc.message) if isinstance(exc, ReplayError) else ("INTERNAL_ERROR", "unexpected internal error during replay execution")
        print(json.dumps({"schema": REPLAY_ERROR_SCHEMA, "read_only": True, "error_code": code, "message": msg, "exit_code": EXIT_ERROR}, indent=2, sort_keys=True)) if want_json else print(f"replay error [{code}]: {msg}", file=sys.stderr)
        return EXIT_ERROR
    print(report.to_json() if want_json else render_replay_text(report), end="\n" if want_json else "")
    if report.dry_run:
        return EXIT_FAILED if (report.commits_errored > 0 and not any(c["status"] == "planned" for c in report.commits)) else EXIT_OK
    attempted = sum(1 for c in report.commits if c["status"] in {"ok", "error", "incomplete"})
    succeeded_reviews = sum(1 for c in report.commits for ln in c["lanes"] if ln.get("status") == "ok")
    return EXIT_FAILED if (attempted > 0 and succeeded_reviews == 0) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
