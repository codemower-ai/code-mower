#!/usr/bin/env python3
"""Strictly read-only MCP server exposing local Code Mower inspection & v4.2.0 Observe tools.

Exposes the five legacy v1 read-only tools plus the eight locked v4.2.0
Observe-only `mower_*` tools returning bounded metadata without mutating GitHub
or local files or spawning inference models. All governance mutations are out of scope.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import errno
import json
import math
import os
import re
import shutil
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, TextIO

from . import __version__, audit_publication, config as code_mower_config, context_contract, policy_profiles, vendor_families
from .provider_runners.verdict_artifacts import (
    AUDIT_BLOCKED_VERDICT_VALUES,
    AUDIT_PASS_VERDICT_VALUES,
    _safe_artifact_slug,
    _verdict_artifact_root,
    is_fixture_verdict_artifact,
    validate_audit_verdict_artifact_payload,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
MCP_VERDICT_SCHEMA = "code_mower.mcpAuditVerdict.v1"
MCP_POLICY_SUMMARY_SCHEMA = "code_mower.mcpPolicySummary.v1"
MCP_GATE_SCHEMA, MCP_CALIBRATION_SCHEMA, MCP_DOCTOR_SCHEMA = (
    "code_mower.mcpGateStatus.v1",
    "code_mower.mcpCalibrationReport.v1",
    "code_mower.mcpDoctorSummary.v1",
)
TOOL_NAME = "audit_verdict_get"
MAX_REQUEST_LINE_BYTES, MAX_ARTIFACT_BYTES, MAX_SCAN_FILES, MAX_REL_PATH_CHARS = 64 * 1024, 1024 * 1024, 200, 256
DEFAULT_PROVIDER_COMMANDS, DEFAULT_GATE_LANES = ("codex", "claude"), ("claude", "codex")
READ_ONLY_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

REPO_SLUG_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/(?P<name>[A-Za-z0-9._-]{1,100})$"
)
HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# Explicit allowlist mapping accepted lane inputs to (canonical_lane, accepted_lane_ids).
ALLOWED_LANES: dict[str, tuple[str, tuple[str, ...]]] = {
    "codex": ("codex", ("codex-audit",)),
    "codex-audit": ("codex", ("codex-audit",)),
    "claude": ("claude", ("claude-audit",)),
    "claude-audit": ("claude", ("claude-audit",)),
    "devin": ("devin-cli", ("devin_cli", "devin-cli-audit", "devin-audit")),
    "devin-cli": ("devin-cli", ("devin_cli", "devin-cli-audit", "devin-audit")),
    "devin_cli": ("devin-cli", ("devin_cli", "devin-cli-audit", "devin-audit")),
    "devin-audit": ("devin-cli", ("devin_cli", "devin-cli-audit", "devin-audit")),
    "devin-cli-audit": ("devin-cli", ("devin_cli", "devin-cli-audit", "devin-audit")),
    "antigravity": ("antigravity", ("antigravity-audit", "antigravity-cli-audit")),
    "antigravity-cli": ("antigravity", ("antigravity-audit", "antigravity-cli-audit")),
    "antigravity-audit": ("antigravity", ("antigravity-audit", "antigravity-cli-audit")),
    "antigravity-cli-audit": ("antigravity", ("antigravity-audit", "antigravity-cli-audit")),
    "gemini": ("gemini-cli", ("gemini-cli-audit", "gemini-audit")),
    "gemini-cli": ("gemini-cli", ("gemini-cli-audit", "gemini-audit")),
    "gemini-audit": ("gemini-cli", ("gemini-cli-audit", "gemini-audit")),
    "gemini-cli-audit": ("gemini-cli", ("gemini-cli-audit", "gemini-audit")),
    "muse": ("muse-cli", ("muse-cli-audit", "muse-audit")),
    "muse-cli": ("muse-cli", ("muse-cli-audit", "muse-audit")),
    "muse-audit": ("muse-cli", ("muse-cli-audit", "muse-audit")),
    "muse-cli-audit": ("muse-cli", ("muse-cli-audit", "muse-audit")),
    "coderabbit": ("coderabbit-cli", ("coderabbit-cli-audit",)),
    "coderabbit-cli": ("coderabbit-cli", ("coderabbit-cli-audit",)),
    "coderabbit-cli-audit": ("coderabbit-cli", ("coderabbit-cli-audit",)),
    "gitar": ("gitar", ("gitar-audit",)),
    "gitar-audit": ("gitar", ("gitar-audit",)),
    "grok-build": ("grok-build", ("grok-build-audit",)),
    "grok-build-audit": ("grok-build", ("grok-build-audit",)),
    "hermes": ("hermes-cli", ("hermes-cli-audit",)),
    "hermes-cli": ("hermes-cli", ("hermes-cli-audit",)),
    "hermes-cli-audit": ("hermes-cli", ("hermes-cli-audit",)),
    "local-llm": ("local-llm", ("local-llm-audit",)),
    "local-llm-audit": ("local-llm", ("local-llm-audit",)),
}

AUDIT_VERDICT_GET_TOOL: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Read-only lookup of a sanitized local Code Mower audit verdict and "
        "bounded structured findings for a repository pull request, exact head SHA, and lane."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["repo", "pr", "head_sha", "lane"],
        "properties": {
            "repo": {
                "type": "string",
                "description": "GitHub repository slug in owner/repo format.",
            },
            "pr": {
                "type": "integer",
                "minimum": 1,
                "description": "Positive pull request number.",
            },
            "head_sha": {
                "type": "string",
                "description": "Exact 40-character lowercase hexadecimal commit SHA.",
            },
            "lane": {
                "type": "string",
                "description": (
                    "Allowlisted audit lane name (e.g. codex, claude, devin-cli, "
                    "antigravity, gemini-cli, muse-cli, coderabbit-cli, gitar, grok-build)."
                ),
            },
        },
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def _ro_tool(name: str, desc: str, props: dict[str, Any], req: tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": props, **({"required": list(req)} if req else {})}
    return {"name": name, "description": desc, "inputSchema": schema, "annotations": dict(READ_ONLY_ANNOTATIONS)}


GATE_TOOL = _ro_tool("gate", "Read-only gate status and policy summary from local config and cached audit verdicts.", {"repo": {"type": "string", "description": "owner/repo slug."}, "pr": {"type": "integer", "minimum": 1, "description": "Positive PR number."}, "head_sha": {"type": "string", "description": "40-char lowercase hex SHA."}, "config_path": {"type": "string", "description": "Optional relative code-mower.yml path."}, "builder": {"type": "string", "description": "Optional builder vendor for author-exclusion."}}, ("repo", "pr", "head_sha"))
CALIBRATION_REPORT_TOOL = _ro_tool("calibration_report", "Read-only loader returning a sanitized calibration report summary from local JSON.", {"report_name": {"type": "string", "description": "JSON filename inside report_dir."}, "report_path": {"type": "string", "description": "Relative JSON path inside report_dir."}})
DOCTOR_TOOL = _ro_tool("doctor", "Read-only local environment, config, verdict cache, and provider readiness summary.", {"cwd": {"type": "string", "description": "Optional existing non-symlink workspace directory."}})
POLICY_SUMMARY_TOOL = _ro_tool("policy_summary", "Read-only summary of effective repository policy.", {
    "cwd": {"type": "string", "description": "Optional existing non-symlink workspace directory."},
    "config_path": {"type": "string", "description": "Relative path to .code-mower/policy.yml or code-mower.yml within cwd."},
})
LEGACY_READ_ONLY_TOOLS = (AUDIT_VERDICT_GET_TOOL, GATE_TOOL, CALIBRATION_REPORT_TOOL, DOCTOR_TOOL, POLICY_SUMMARY_TOOL)
READ_ONLY_TOOLS = LEGACY_READ_ONLY_TOOLS
MAX_MCP_ROOTS = 32


class VerdictLookupError(ValueError):
    """Expected refusal with a fixed public code and non-sensitive message."""

    def __init__(self, code: str, public_message: str) -> None:
        super().__init__(public_message)
        self.code = code
        self.public_message = public_message


def _strict_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise VerdictLookupError("INVALID_ARTIFACT", "duplicate JSON key in verdict artifact")
        result[key] = value
    return result


def validate_verdict_lookup_args(
    *,
    repo: Any,
    pr: Any,
    head_sha: Any,
    lane: Any,
) -> tuple[str, int, str, str, tuple[str, ...]]:
    """Strictly validate inputs for audit_verdict_get."""
    if not isinstance(repo, str) or repo != repo.strip() or "\x00" in repo or "\\" in repo:
        raise VerdictLookupError("INVALID_INPUT", "repo must be an owner/repo slug")
    match = REPO_SLUG_RE.fullmatch(repo)
    if match is None:
        raise VerdictLookupError("INVALID_INPUT", "repo must be an owner/repo slug")
    owner, name = match.group("owner"), match.group("name")
    if owner in {".", ".."} or name in {".", ".."} or ".." in owner or ".." in name:
        raise VerdictLookupError("PATH_TRAVERSAL", "repo slug contains disallowed path traversal")

    if type(pr) is not int or not (1 <= pr < 2**53):
        raise VerdictLookupError("INVALID_INPUT", "pr must be a positive integer")

    if not isinstance(head_sha, str) or HEAD_SHA_RE.fullmatch(head_sha) is None:
        raise VerdictLookupError(
            "INVALID_INPUT",
            "head_sha must be a 40-character lowercase hexadecimal SHA",
        )

    if not isinstance(lane, str) or lane not in ALLOWED_LANES:
        raise VerdictLookupError("INVALID_INPUT", "lane is not an allowlisted audit lane")
    canonical_lane, accepted_lane_ids = ALLOWED_LANES[lane]
    return repo, pr, head_sha, canonical_lane, accepted_lane_ids


def _resolve_cache_root(cache_root: Path | str | None) -> Path:
    raw = (
        Path(cache_root).expanduser()
        if cache_root is not None
        else _verdict_artifact_root(quarantine=False)
    )
    if raw.is_symlink():
        raise VerdictLookupError("PATH_CONTAINMENT", "verdict cache root must not be a symlink")
    return raw.resolve(strict=False)


def _ensure_contained_segment(parent: Path, segment: str, *, resolved_root: Path) -> Path:
    if (
        not segment
        or segment in {".", ".."}
        or "/" in segment
        or "\\" in segment
        or "\x00" in segment
    ):
        raise VerdictLookupError("PATH_TRAVERSAL", "invalid verdict cache path segment")
    candidate = parent / segment
    if candidate.is_symlink():
        raise VerdictLookupError(
            "PATH_CONTAINMENT",
            "symlink inside verdict cache directory is refused",
        )
    if candidate.exists():
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            raise VerdictLookupError(
                "INVALID_ARTIFACT",
                "unable to access verdict cache path",
            ) from None
        if not resolved.is_relative_to(resolved_root):
            raise VerdictLookupError(
                "PATH_CONTAINMENT",
                "verdict cache path escapes configured root",
            )
    return candidate


def _read_contained_json_file(path: Path, *, resolved_root: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise VerdictLookupError(
            "PATH_CONTAINMENT",
            "symlink verdict artifact is refused",
        )
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise VerdictLookupError("INVALID_ARTIFACT", "unable to read verdict artifact") from None
    if not resolved.is_relative_to(resolved_root):
        raise VerdictLookupError(
            "PATH_CONTAINMENT",
            "verdict artifact escapes configured root",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise VerdictLookupError(
                "PATH_CONTAINMENT",
                "symlink verdict artifact is refused",
            ) from None
        raise VerdictLookupError("INVALID_ARTIFACT", "unable to read verdict artifact") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise VerdictLookupError("PATH_CONTAINMENT", "verdict artifact must be a regular file")
        if info.st_size > MAX_ARTIFACT_BYTES:
            raise VerdictLookupError("INVALID_ARTIFACT", "verdict artifact exceeds size limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_ARTIFACT_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise VerdictLookupError("INVALID_ARTIFACT", "verdict artifact exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise VerdictLookupError("INVALID_ARTIFACT", "verdict artifact is not valid JSON") from None
    try:
        return validate_audit_verdict_artifact_payload(payload)
    except ValueError:
        raise VerdictLookupError("INVALID_ARTIFACT", "verdict artifact failed schema validation") from None


def _normalize_stored_pr_number(raw_pr: Any) -> int | None:
    if isinstance(raw_pr, bool) or not isinstance(raw_pr, (int, str)):
        return None
    try:
        parsed = int(raw_pr)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _parse_utc_timestamp(raw_ts: Any) -> tuple[float, str] | None:
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text or len(text) > 64 or "\n" in text or "\r" in text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    utc = parsed.astimezone(timezone.utc)
    return (utc.timestamp(), utc.isoformat().replace("+00:00", "Z"))


def _matching_repo_dirs(resolved_root: Path, repo_slug: str) -> list[Path]:
    """Resolve case-insensitive matches for `<owner>__<repo>` directly under `resolved_root`."""
    _ensure_contained_segment(resolved_root, repo_slug, resolved_root=resolved_root)
    target_folded = repo_slug.casefold()
    try:
        children = sorted(resolved_root.iterdir(), key=lambda p: p.name)
    except OSError:
        raise VerdictLookupError("INVALID_ARTIFACT", "unable to list verdict cache root") from None
    matches: list[Path] = []
    seen_resolved: set[Path] = set()
    for child in children:
        if child.name.casefold() != target_folded:
            continue
        candidate = _ensure_contained_segment(
            resolved_root, child.name, resolved_root=resolved_root
        )
        if not candidate.is_dir():
            raise VerdictLookupError("PATH_CONTAINMENT", "invalid repository cache directory")
        resolved = candidate.resolve(strict=True)
        if resolved not in seen_resolved:
            seen_resolved.add(resolved)
            matches.append(candidate)
    return matches


def audit_verdict_get(
    repo: str,
    pr: int,
    head_sha: str,
    lane: str,
    *,
    cache_root: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only lookup of a sanitized local audit verdict and findings."""
    repo, pr, head_sha, canonical_lane, accepted_lane_ids = validate_verdict_lookup_args(
        repo=repo,
        pr=pr,
        head_sha=head_sha,
        lane=lane,
    )
    resolved_root = _resolve_cache_root(cache_root)
    if not resolved_root.exists():
        return {
            "schema": MCP_VERDICT_SCHEMA,
            "found": False,
            "repo": repo,
            "pr": pr,
            "head_sha": head_sha,
            "lane": canonical_lane,
        }
    if not resolved_root.is_dir():
        raise VerdictLookupError("PATH_CONTAINMENT", "verdict cache root must be a directory")

    repo_slug = _safe_artifact_slug(repo.replace("/", "__"))
    repo_folded = repo.casefold()
    pr_segment = f"pr-{pr}"
    head_slug = _safe_artifact_slug(head_sha[:16])

    repo_dirs = _matching_repo_dirs(resolved_root, repo_slug)
    if not repo_dirs:
        return {
            "schema": MCP_VERDICT_SCHEMA,
            "found": False,
            "repo": repo,
            "pr": pr,
            "head_sha": head_sha,
            "lane": canonical_lane,
        }

    head_dirs: list[Path] = []
    for repo_dir in repo_dirs:
        pr_dir = _ensure_contained_segment(repo_dir, pr_segment, resolved_root=resolved_root)
        if not pr_dir.exists():
            continue
        if not pr_dir.is_dir():
            raise VerdictLookupError("PATH_CONTAINMENT", "invalid pull request cache directory")

        head_dir = _ensure_contained_segment(pr_dir, head_slug, resolved_root=resolved_root)
        if not head_dir.exists():
            continue
        if not head_dir.is_dir():
            raise VerdictLookupError("PATH_CONTAINMENT", "invalid head cache directory")
        head_dirs.append(head_dir)

    if not head_dirs:
        return {
            "schema": MCP_VERDICT_SCHEMA,
            "found": False,
            "repo": repo,
            "pr": pr,
            "head_sha": head_sha,
            "lane": canonical_lane,
        }

    lane_tokens = tuple(f"-{_safe_artifact_slug(lane_id)}-" for lane_id in accepted_lane_ids)
    all_json_entries: list[tuple[Path, Path]] = []
    for head_dir in head_dirs:
        try:
            for entry in head_dir.iterdir():
                if entry.name.endswith(".json"):
                    all_json_entries.append((head_dir, entry))
        except OSError:
            raise VerdictLookupError(
                "INVALID_ARTIFACT", "unable to list verdict cache directory"
            ) from None
    all_json_entries.sort(key=lambda item: (item[1].name, str(item[0])), reverse=True)

    lane_entries = [
        item
        for item in all_json_entries
        if any(token in item[1].name for token in lane_tokens)
    ]
    entries = (lane_entries if lane_entries else all_json_entries)[:MAX_SCAN_FILES]

    best_key: tuple[float, str] | None = None
    best_payload: dict[str, Any] | None = None
    best_created_at: str = ""

    for head_dir, entry in entries:
        # Enforce containment and symlink refusal on every candidate file in head_dir.
        try:
            _ensure_contained_segment(head_dir, entry.name, resolved_root=resolved_root)
            payload = _read_contained_json_file(entry, resolved_root=resolved_root)
        except VerdictLookupError as exc:
            if exc.code in {"PATH_CONTAINMENT", "PATH_TRAVERSAL"}:
                raise
            continue
        stored_repo = payload.get("repo")
        stored_pr = _normalize_stored_pr_number(payload.get("pr_number"))
        if (
            not isinstance(stored_repo, str)
            or stored_repo.casefold() != repo_folded
            or stored_pr != pr
            or payload.get("head_sha_start") != head_sha
            or payload.get("head_sha_end") != head_sha
            or payload.get("lane_id") not in accepted_lane_ids
        ):
            continue
        if (
            payload.get("quarantined") is True
            or payload.get("quarantine_reason")
            or is_fixture_verdict_artifact(payload)
        ):
            continue
        parsed_ts = _parse_utc_timestamp(payload.get("created_at"))
        if parsed_ts is None:
            continue
        ts_value, normalized_created_at = parsed_ts
        key = (ts_value, entry.name)
        if best_key is None or key > best_key:
            best_key = key
            best_payload = payload
            best_created_at = normalized_created_at

    if best_payload is None:
        return {
            "schema": MCP_VERDICT_SCHEMA,
            "found": False,
            "repo": repo,
            "pr": pr,
            "head_sha": head_sha,
            "lane": canonical_lane,
        }

    if "CODE_MOWER_CONTEXT_REVIEW:" in str(best_payload.get("comment_body") or ""):
        raise VerdictLookupError(
            "CONTEXT_BOUND_ARTIFACT",
            "context-bound verdict artifacts require the authorized context path",
        )

    sanitized_findings, finding_count, findings_truncated = (
        audit_publication.extract_sanitized_findings_with_metadata(best_payload)
    )
    try:
        audit_publication.validate_findings(sanitized_findings)
    except audit_publication.Refused:
        raise VerdictLookupError(
            "INVALID_ARTIFACT",
            "sanitized verdict findings failed validation",
        ) from None

    duration = best_payload.get("duration_seconds")
    return {
        "schema": MCP_VERDICT_SCHEMA,
        "found": True,
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "lane": canonical_lane,
        "lane_id": str(best_payload.get("lane_id") or ""),
        "verdict": str(best_payload.get("verdict") or "").upper(),
        "created_at": best_created_at,
        "duration_seconds": duration if isinstance(duration, (int, float)) and not isinstance(duration, bool) else None,
        "finding_count": finding_count,
        "findings_truncated": findings_truncated,
        "findings": sanitized_findings,
    }


def _sanitize_text(raw: Any, *, max_chars: int = 120) -> str:
    if not isinstance(raw, str):
        return ""
    text = audit_publication.LOCAL_PATH_RE.sub(audit_publication.REDACTED_PATH, re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", audit_publication.ANSI_ESCAPE_RE.sub(" ", raw)))
    for pat in audit_publication.SECRET_OR_DENYLIST_PATTERNS:
        text = pat.sub(audit_publication.REDACTED_VALUE, text)
    return " ".join(audit_publication.REDACTED_VALUE if audit_publication._is_high_entropy_token(t) else t for t in text.split())[:max_chars].strip()


def _resolve_root_dir(root: Path | str | None, *, default: Path, label: str) -> Path:
    raw = Path(root).expanduser() if root is not None else default
    if raw.is_symlink():
        raise VerdictLookupError("PATH_CONTAINMENT", f"{label} must not be a symlink")
    return raw.resolve(strict=False)


def _parse_rel_segments(raw_rel: Any, *, label: str, single_segment: bool = False, require_json: bool = False) -> tuple[str, ...]:
    if not isinstance(raw_rel, str) or not raw_rel or raw_rel != raw_rel.strip() or len(raw_rel) > MAX_REL_PATH_CHARS or any(c in raw_rel for c in ("\x00", "\\", ":")):
        raise VerdictLookupError("INVALID_INPUT", f"{label} must be a safe relative path")
    if raw_rel.startswith(("/", "~")) or raw_rel.endswith("/") or "//" in raw_rel:
        raise VerdictLookupError("PATH_TRAVERSAL", f"{label} must stay within configured root")
    parts = tuple(raw_rel.split("/"))
    if (single_segment and len(parts) != 1) or any(not seg or seg in {".", ".."} for seg in parts):
        raise VerdictLookupError("PATH_TRAVERSAL", f"{label} contains disallowed path traversal")
    if require_json and not parts[-1].endswith(".json"):
        raise VerdictLookupError("INVALID_INPUT", f"{label} must reference a .json artifact")
    return parts


def _open_contained_dir_fd(resolved_root: Path, segments: tuple[str, ...], *, label: str, missing_code: str = "NOT_FOUND") -> int:
    dir_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        cur_fd = os.open(resolved_root, dir_flags)
    except OSError as exc:
        code = "PATH_CONTAINMENT" if exc.errno == errno.ELOOP else (missing_code if exc.errno == errno.ENOENT else ("PATH_CONTAINMENT" if exc.errno == errno.ENOTDIR else "INVALID_ARTIFACT"))
        raise VerdictLookupError(code, f"{label} root is invalid or inaccessible") from None
    try:
        if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
            raise VerdictLookupError("PATH_CONTAINMENT", f"{label} root must be a directory")
        for seg in segments:
            try:
                nxt = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                code = "PATH_CONTAINMENT" if exc.errno in {errno.ELOOP, errno.ENOTDIR} else (missing_code if exc.errno == errno.ENOENT else "INVALID_ARTIFACT")
                raise VerdictLookupError(code, f"symlink {label} is refused" if exc.errno == errno.ELOOP else (f"{label} not found" if code == missing_code else f"{label} directory is invalid")) from None
            os.close(cur_fd)
            cur_fd = nxt
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                raise VerdictLookupError("PATH_CONTAINMENT", f"{label} must be a directory")
    except Exception:
        os.close(cur_fd)
        raise
    return cur_fd


def _read_fd_regular_bytes(dir_fd: int, leaf: str, *, max_bytes: int, label: str, missing_code: str = "NOT_FOUND") -> bytes:
    if not leaf or leaf in {".", ".."} or any(c in leaf for c in ("/", "\\", "\x00")):
        raise VerdictLookupError("PATH_TRAVERSAL", f"invalid {label} filename")
    try:
        fd = os.open(leaf, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=dir_fd)
    except OSError as exc:
        code = "PATH_CONTAINMENT" if exc.errno == errno.ELOOP else (missing_code if exc.errno == errno.ENOENT else "INVALID_ARTIFACT")
        raise VerdictLookupError(code, f"symlink {label} is refused" if code == "PATH_CONTAINMENT" else (f"{label} not found" if code == missing_code else f"unable to read {label}")) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise VerdictLookupError("PATH_CONTAINMENT", f"{label} must be a regular file")
        if info.st_size > max_bytes:
            raise VerdictLookupError("INVALID_ARTIFACT", f"{label} exceeds size limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        raise VerdictLookupError("INVALID_ARTIFACT", f"{label} exceeds size limit")
    return raw


def _read_contained_rel_bytes(resolved_root: Path, segments: tuple[str, ...], *, max_bytes: int, label: str, missing_code: str = "NOT_FOUND") -> bytes:
    dir_fd = _open_contained_dir_fd(resolved_root, segments[:-1], label=label, missing_code=missing_code)
    try:
        return _read_fd_regular_bytes(dir_fd, segments[-1], max_bytes=max_bytes, label=label, missing_code=missing_code)
    finally:
        os.close(dir_fd)


def _active_profile_lanes(cfg: Mapping[str, Any]) -> set[str] | None:
    profiles = cfg.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        return None
    prof = profiles.get("recommended") if isinstance(profiles.get("recommended"), Mapping) else (next(iter(profiles.values())) if len(profiles) == 1 else None)
    if not isinstance(prof, Mapping) or not isinstance(prof.get("lanes"), list):
        return None
    return {lid for lid in prof["lanes"] if isinstance(lid, str)}


def _load_config_from_dir_fd(dir_fd: int, *, optional: bool) -> tuple[Mapping[str, Any] | None, int]:
    try:
        raw = _read_fd_regular_bytes(dir_fd, "code-mower.yml", max_bytes=code_mower_config.MAX_TRUSTED_CONFIG_BYTES, label="config file")
    except VerdictLookupError as exc:
        if optional and exc.code == "NOT_FOUND":
            return None, 0
        raise
    try:
        cfg = code_mower_config.load_config_text(raw.decode("utf-8"))
    except (UnicodeDecodeError, code_mower_config.ConfigError):
        raise VerdictLookupError("INVALID_CONFIG", "config file is not valid Code Mower YAML") from None
    return cfg, len(code_mower_config.validate_config(cfg))


def _load_contained_config(resolved_ws: Path, *, config_path: str | None = None) -> tuple[Mapping[str, Any] | None, int]:
    if config_path is not None:
        raw = _read_contained_rel_bytes(resolved_ws, _parse_rel_segments(config_path, label="config file"), max_bytes=code_mower_config.MAX_TRUSTED_CONFIG_BYTES, label="config file")
        try:
            cfg = code_mower_config.load_config_text(raw.decode("utf-8"))
        except (UnicodeDecodeError, code_mower_config.ConfigError):
            raise VerdictLookupError("INVALID_CONFIG", "config file is not valid Code Mower YAML") from None
        return cfg, len(code_mower_config.validate_config(cfg))
    if not resolved_ws.exists():
        return None, 0
    dir_fd = _open_contained_dir_fd(resolved_ws, (), label="workspace directory")
    try:
        return _load_config_from_dir_fd(dir_fd, optional=True)
    finally:
        os.close(dir_fd)


def _is_active_merge_lane(k: str, v: Mapping[str, Any], profile_lanes: set[str] | None) -> bool:
    return v.get("merge_authority") is True and v.get("informational") is not True and (k in profile_lanes if profile_lanes is not None else v.get("enabled_by_default", True) is not False)


def _lane_author_lane(k: str, v: Mapping[str, Any], canon: str | None = None) -> str:
    return next((x.strip() for x in (v.get("author_lane"), v.get("trailer_lane"), v.get("provider"), k, canon) if isinstance(x, str) and x.strip()), canon or k)


def gate_status(repo: str, pr: int, head_sha: str, *, config_path: str | None = None, builder: str | None = None, cache_root: Path | str | None = None, workspace_dir: Path | str | None = None) -> dict[str, Any]:
    """Read-only gate status & policy summary from local config and cached verdicts."""
    repo, pr, head_sha, _, _ = validate_verdict_lookup_args(repo=repo, pr=pr, head_sha=head_sha, lane="claude")
    builder_canonical, builder_family = (None, None)
    if builder is not None:
        resolved_builder = vendor_families.resolve_vendor(builder)
        if resolved_builder is None:
            raise VerdictLookupError("INVALID_INPUT", "builder is not a recognized vendor")
        builder_canonical, builder_family = resolved_builder
    cfg, cfg_issue_count = _load_contained_config(_resolve_root_dir(workspace_dir, default=Path.cwd(), label="workspace directory"), config_path=config_path)
    if cfg is not None and isinstance(cfg.get("repositories"), list):
        slugs = {r["slug"].casefold() for r in cfg["repositories"] if isinstance(r, Mapping) and isinstance(r.get("slug"), str)}
        if slugs and repo.casefold() not in slugs:
            if config_path is not None:
                raise VerdictLookupError("INVALID_CONFIG", "config does not match requested repository")
            cfg, cfg_issue_count = None, 0
    unmapped_required: list[tuple[str, str]] = []
    lane_authors: dict[str, str] = {}
    if cfg is not None:
        if cfg_issue_count:
            raise VerdictLookupError("INVALID_CONFIG", "config file failed validation")
        try:
            ctx_pol = context_contract.normalize_policy(cfg.get("context"))
        except context_contract.ContextError:
            raise VerdictLookupError("INVALID_CONFIG", "config context policy failed validation") from None
        if ctx_pol is not None and ctx_pol.get("required") is True:
            raise VerdictLookupError("CONTEXT_BOUND_ARTIFACT", "context-required repository requires the authorized context path")
        raw_lanes, profile_lanes = (cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}), _active_profile_lanes(cfg)
        for k, v in raw_lanes.items():
            if not (isinstance(k, str) and isinstance(v, Mapping) and _is_active_merge_lane(k, v, profile_lanes)):
                continue
            cand = next((x for x in (v.get("trailer_lane"), k, k.replace("_", "-"), v.get("provider")) if isinstance(x, str) and x in ALLOWED_LANES), None)
            if cand is not None:
                canon = ALLOWED_LANES[cand][0]
                if canon in lane_authors:
                    raise VerdictLookupError("INVALID_CONFIG", "multiple required lanes map to the same verdict lane")
                lane_authors[canon] = _lane_author_lane(k, v, canon)
            else:
                unmapped_required.append((_sanitize_text(k, max_chars=48) or "unmapped-lane", _lane_author_lane(k, v)))
        required_lanes = sorted(lane_authors)
        try:
            blockers, p2_limit = sorted(code_mower_config.effective_blocker_severities_from_config(cfg, include_path_escalations=False)), code_mower_config.p2_cap_config_from_config(cfg).p2_round_limit
        except ValueError:
            raise VerdictLookupError("INVALID_CONFIG", "config audit policy failed validation") from None
        excludes_author = bool(cfg.get("merge_authority_excludes_author", True))
        policy: dict[str, Any] = {"config_loaded": True, "config_valid": True, "blocker_severities": blockers, "p2_round_limit": p2_limit, "merge_authority_excludes_author": excludes_author}
    else:
        excludes_author, required_lanes = True, list(DEFAULT_GATE_LANES)
        lane_authors = {c: c for c in required_lanes}
        policy = {"config_loaded": False, "config_valid": None, "blocker_severities": list(code_mower_config.DEFAULT_BLOCKER_SEVERITIES), "p2_round_limit": code_mower_config.DEFAULT_P2_ROUND_LIMIT, "merge_authority_excludes_author": True}
    excluded_lanes: list[str] = []
    if excludes_author and builder is not None and builder_family != "human":
        kept: list[str] = []
        for canon in required_lanes:
            (excluded_lanes if vendor_families.same_vendor_family(builder, lane_authors.get(canon, canon)) else kept).append(canon)
        required_lanes = kept
        unmapped_names = sorted(name for name, auth in unmapped_required if not vendor_families.same_vendor_family(builder, auth))
    else:
        unmapped_names = sorted(name for name, _ in unmapped_required)
    req_set, lanes_out, blocking, passing, missing = set(required_lanes), {}, [], [], unmapped_names
    for canon in sorted({c for c, _ in ALLOWED_LANES.values()}):
        res, is_req = audit_verdict_get(repo, pr, head_sha, canon, cache_root=cache_root), canon in req_set
        if not res["found"] and not is_req:
            continue
        verdict = res["verdict"] if res["found"] else "MISSING"
        lanes_out[canon] = {"found": res["found"], "required": is_req, "verdict": verdict, "lane_id": res.get("lane_id") if res["found"] else None, "created_at": res.get("created_at") if res["found"] else None, "finding_count": res.get("finding_count", 0) if res["found"] else 0}
        if is_req:
            v_low = verdict.lower()
            (missing if not res["found"] else passing if v_low in AUDIT_PASS_VERDICT_VALUES else blocking if v_low in AUDIT_BLOCKED_VERDICT_VALUES else missing).append(canon)
    eff_families = {vendor_families.resolve_vendor_family(lane_authors.get(c, c)) or lane_authors.get(c, c) for c in required_lanes}
    overall = "BLOCKED" if blocking else ("PENDING" if (missing or not required_lanes or (excludes_author and builder_family is None and len(eff_families) < 2)) else "PASS")
    return {"schema": MCP_GATE_SCHEMA, "read_only": True, "repo": repo, "pr": pr, "head_sha": head_sha, "builder": builder_canonical, "excluded_lanes": excluded_lanes, "lanes": lanes_out, "overall_verdict": overall, "blocking_lanes": blocking, "passing_lanes": passing, "missing_lanes": missing, "policy": policy}


def _fnum(val: Any, *, max_val: float | None = None) -> float | None:
    return None if (isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or float(val) < 0.0 or (max_val is not None and float(val) > max_val)) else round(float(val), 6) + 0.0


def _nint(val: Any) -> int | None: return val if type(val) is int and val >= 0 else None


def _sanitize_cost(raw: Any) -> dict[str, Any] | None:
    return None if not isinstance(raw, Mapping) else {"unit": _sanitize_text(raw.get("unit"), max_chars=32) or None, **{k: _fnum(raw.get(k), max_val=1.0 if k == "coverage_ratio" else None) for k in ("builder_usd", "reviewer_usd", "ci_infra_usd", "measured_total_usd", "coverage_ratio")}, **{k: _nint(raw.get(k)) for k in ("records_total", "builder_measured_count", "reviewer_measured_count", "ci_infra_measured_count", "unmeasured_count", "complete_records", "incomplete_records")}}


def calibration_report_get(*, report_name: str | None = None, report_path: str | None = None, report_dir: Path | str | None = None, cache_root: Path | str | None = None) -> dict[str, Any]:
    """Read-only loader returning a sanitized calibration report summary."""
    if (report_name is None) == (report_path is None):
        raise VerdictLookupError("INVALID_INPUT", "calibration_report requires exactly one of report_name or report_path")
    root = _resolve_root_dir(report_dir if report_dir is not None else cache_root, default=_verdict_artifact_root(quarantine=False), label="calibration report root")
    segs = _parse_rel_segments(report_name if report_name is not None else report_path, label="calibration report", single_segment=report_name is not None, require_json=True)
    raw = _read_contained_rel_bytes(root, segs, max_bytes=MAX_ARTIFACT_BYTES, label="calibration report")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_pairs)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise VerdictLookupError("INVALID_ARTIFACT", "calibration report is not valid JSON") from None
    if not isinstance(payload, Mapping):
        raise VerdictLookupError("INVALID_ARTIFACT", "calibration report must be a JSON object")
    rows: list[dict[str, Any]] = []
    if isinstance(payload.get("vendors"), list):
        for r in payload["vendors"][:50]:
            if isinstance(r, Mapping) and (vid := _sanitize_text(r.get("vendor_id"), max_chars=64)):
                nums = {**{k: _nint(r.get(k)) for k in ("cases_evaluated", "true_positives", "false_negatives", "false_positives", "blocking_false_positives")}, **{k: _fnum(r.get(k), max_val=1.0) for k in ("recall", "precision", "block_rate", "clean_control_fpr")}}
                if any(v is not None for v in nums.values()):
                    rows.append({"vendor_id": vid, **nums})
    elif isinstance(payload.get("metrics"), Mapping) and isinstance(payload["metrics"].get("profiles"), Mapping):
        pols = payload["policy"].get("policies") if isinstance(payload.get("policy"), Mapping) and isinstance(payload["policy"].get("policies"), Mapping) else {}
        for pid_raw, st in sorted(payload["metrics"]["profiles"].items())[:50]:
            if not isinstance(st, Mapping) or not (pid := _sanitize_text(pid_raw, max_chars=64)):
                continue
            caught, missed, rec = _nint(st.get("known_blocked_caught_runs")), _nint(st.get("known_blocked_missed_runs")), _fnum(st.get("recall"), max_val=1.0)
            if rec is None and caught is not None and missed is not None and (caught + missed) > 0:
                rec = round(caught / (caught + missed), 6) + 0.0
            pol = pols.get(pid_raw) if isinstance(pols.get(pid_raw), Mapping) else {}
            nums = {"runs": _nint(st.get("runs")), "recall": rec, "precision": _fnum(st.get("precision"), max_val=1.0), "useful_rate": _fnum(st.get("useful_rate"), max_val=1.0), "block_rate": _fnum(st.get("block_rate"), max_val=1.0), "cost_usd": _fnum(st.get("cost_usd"))}
            if any(v is not None for v in nums.values()):
                rows.append({"vendor_id": pid, **nums, "recommended_role": _sanitize_text(pol.get("recommended_role"), max_chars=48) or None})
    elif isinstance(payload.get("metrics"), Mapping):
        row = {k: _fnum(payload["metrics"].get(k), max_val=1.0) for k in ("recall", "precision", "block_rate", "clean_control_fpr")}
        if any(v is not None for v in row.values()):
            rows.append(row)
    if not rows:
        raise VerdictLookupError("INVALID_ARTIFACT", "calibration report contains no valid metrics")
    raw_cost, raw_drift = payload.get("cost_attribution"), payload.get("drift")
    return {"schema": MCP_CALIBRATION_SCHEMA, "read_only": True, "source_schema": _sanitize_text(payload.get("schema") or payload.get("mode") or "unknown", max_chars=64), "suite_id": _sanitize_text(payload.get("suite_id") or payload.get("corpus_name"), max_chars=80) or None, "repo": _sanitize_text(payload.get("repo"), max_chars=100) or None, "cases_total": _nint(payload.get("cases_total", payload.get("source_item_count"))), "defective_cases_total": _nint(payload.get("defective_cases_total")), "clean_control_cases_total": _nint(payload.get("clean_control_cases_total")), "seeded_defects_total": _nint(payload.get("seeded_defects_total")), "metrics": rows, "cost_attribution": _sanitize_cost(payload.get("cost_summary") if raw_cost is None else raw_cost), "drift": {k: raw_drift[k] if isinstance(raw_drift.get(k), bool) else None for k in ("baseline_compared", "any_invalidated", "any_drift_detected")} if isinstance(raw_drift, Mapping) else None}


def _open_doctor_cwd_fd(cwd: Any, *, workspace_dir: Path | str | None) -> tuple[int, Path]:
    raw_root = Path(workspace_dir).expanduser() if workspace_dir is not None else Path.cwd()
    root = _resolve_root_dir(workspace_dir, default=Path.cwd(), label="workspace directory")
    if cwd is None or cwd == ".":
        segs: tuple[str, ...] = ()
    else:
        if not isinstance(cwd, str) or not cwd or cwd != cwd.strip() or any(c in cwd for c in ("\x00", "\n", "\r")):
            raise VerdictLookupError("INVALID_INPUT", "cwd must be a valid directory path")
        raw_path = Path(cwd)
        if ".." in raw_path.parts:
            raise VerdictLookupError("PATH_TRAVERSAL", "cwd must not contain path traversal")
        if raw_path.is_absolute():
            if raw_path.is_relative_to(root):
                segs = raw_path.relative_to(root).parts
            elif raw_path.is_relative_to(raw_root):
                segs = raw_path.relative_to(raw_root).parts
            else:
                raise VerdictLookupError("PATH_CONTAINMENT", "cwd escapes configured workspace directory")
        else:
            segs = _parse_rel_segments(cwd, label="cwd")
    return _open_contained_dir_fd(root, segs, label="cwd", missing_code="INVALID_INPUT"), root.joinpath(*segs)


def _discover_policy_config(root: Path) -> str:
    policy, legacy = code_mower_config.POLICY_SPEC_REL_PATH, code_mower_config.LEGACY_CONFIG_REL_PATH
    if (root / policy).parent.is_symlink():
        raise VerdictLookupError("PATH_CONTAINMENT", "symlink config directory is refused")
    found = []
    for name in (policy, legacy):
        try:
            (root / name).lstat()  # Count dangling symlinks for ambiguity without following them.
        except FileNotFoundError:
            continue
        found.append(name)
    if len(found) == 2:
        raise VerdictLookupError("INVALID_CONFIG", "ambiguous repository configuration: both .code-mower/policy.yml and code-mower.yml exist")
    if not found:
        raise VerdictLookupError("NOT_FOUND", "no Code Mower config found in workspace")
    return found[0]


def _sanitize_policy(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {_sanitize_policy(k): _sanitize_policy(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_policy(item) for item in value]
    return _sanitize_text(value, max_chars=200) if isinstance(value, str) else value


def policy_summary_get(
    *, cwd: str | None = None, config_path: str | None = None, workspace_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return sanitized effective controls for one workspace policy or legacy config."""
    cwd_fd, target_root = _open_doctor_cwd_fd(cwd, workspace_dir=workspace_dir)
    try:
        if config_path is None:
            config_path = _discover_policy_config(target_root)
        segs = _parse_rel_segments(config_path, label="config file")
        limit = code_mower_config.MAX_TRUSTED_CONFIG_BYTES
        raw = _read_contained_rel_bytes(target_root, segs, max_bytes=limit, label="config file")
        resolved_target = target_root.joinpath(*segs)
        cfg, _, fmt = code_mower_config.load_repo_config_with_source(target_root, config_path=resolved_target)
        # The shared loader reopens the path. Refuse changes detected across that read.
        if not os.path.samestat(os.fstat(cwd_fd), target_root.lstat()) or raw != _read_contained_rel_bytes(
            target_root, segs, max_bytes=limit, label="config file"
        ):
            raise VerdictLookupError("PATH_CONTAINMENT", "workspace or config changed during lookup")
        if fmt == "config_v1" and code_mower_config.validate_config(cfg):
            raise VerdictLookupError("INVALID_CONFIG", "config file failed validation")
        view = _sanitize_policy(policy_profiles.build_control_knobs_view(cfg))
    except VerdictLookupError:
        raise
    except (code_mower_config.ConfigError, ValueError, TypeError, OSError):
        raise VerdictLookupError("INVALID_CONFIG", "failed to load or validate repository policy") from None
    finally:
        os.close(cwd_fd)
    return {
        **view, "schema": MCP_POLICY_SUMMARY_SCHEMA, "view_schema": view["schema"],
        "read_only": True, "source_format": fmt, "gate_publisher": view["gate"]["publisher"],
    }


def _probe_safe_command(cmd: Any) -> bool:
    return bool(isinstance(cmd, str) and cmd and cmd not in {".", ".."} and not any(c in cmd for c in ("/", "\\", "\x00")) and not any(c.isspace() for c in cmd) and shutil.which(cmd) is not None)


def doctor_summary(*, cwd: str | None = None, cache_root: Path | str | None = None, workspace_dir: Path | str | None = None) -> dict[str, Any]:
    """Read-only local environment, config, verdict cache, and provider readiness summary."""
    cwd_fd, _ = _open_doctor_cwd_fd(cwd, workspace_dir=workspace_dir)
    try:
        resolved_cache, checks = _resolve_cache_root(cache_root), [{"name": "cli_version", "status": "pass", "detail": f"code-mower {__version__}"}]
        cfg_present, cfg_valid, cfg_issue_count, configured_lanes, providers, req_keys = False, None, 0, [], {}, []
        try:
            cfg, issue_count = _load_config_from_dir_fd(cwd_fd, optional=True)
        except VerdictLookupError as exc:
            if exc.code in {"PATH_CONTAINMENT", "PATH_TRAVERSAL"}:
                raise
            cfg_present, cfg_valid, cfg_issue_count = True, False, 1
            checks.append({"name": "config", "status": "fail", "detail": exc.public_message})
        else:
            if cfg is None:
                checks.append({"name": "config", "status": "warn", "detail": "code-mower.yml not found"})
            else:
                cfg_present, cfg_issue_count, cfg_valid, profile_lanes = True, issue_count, issue_count == 0, _active_profile_lanes(cfg)
                for k, v in sorted((cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}).items()):
                    if isinstance(k, str) and isinstance(v, Mapping):
                        safe_k = _sanitize_text(k, max_chars=48) or "lane"
                        configured_lanes.append(safe_k)
                        if v.get("driver") == "local_cli":
                            pcfg = v.get("provider_config")
                            raw_cmd = pcfg.get("command") if isinstance(pcfg, Mapping) and isinstance(pcfg.get("command"), str) and pcfg.get("command") else v.get("provider")
                            providers[safe_k] = {"available": _probe_safe_command(raw_cmd)}
                            if _is_active_merge_lane(k, v, profile_lanes) and safe_k not in req_keys:
                                req_keys.append(safe_k)
                checks.append({"name": "config", "status": "pass" if cfg_valid else "fail", "detail": "code-mower.yml is valid" if cfg_valid else f"code-mower.yml has {cfg_issue_count} validation issue(s)"})
    finally:
        os.close(cwd_fd)
    cache_exists, cache_is_dir = resolved_cache.exists(), resolved_cache.exists() and resolved_cache.is_dir()
    cache_readable = cache_is_dir and os.access(resolved_cache, os.R_OK)
    checks.append({"name": "verdict_cache", "status": "pass" if cache_readable else ("warn" if not cache_exists else "fail"), "detail": "verdict cache directory is readable" if cache_readable else ("verdict cache directory does not exist yet" if not cache_exists else "verdict cache path is not a readable directory")})
    if not cfg_present:
        providers, expected_keys = {cmd: {"available": _probe_safe_command(cmd)} for cmd in DEFAULT_PROVIDER_COMMANDS}, list(DEFAULT_PROVIDER_COMMANDS)
    else:
        expected_keys = req_keys
    avail_req = sum(1 for k in expected_keys if providers.get(k, {}).get("available"))
    checks.append({"name": "provider_binaries", "status": "pass" if (not expected_keys or avail_req == len(expected_keys)) else "warn", "detail": f"{avail_req}/{len(expected_keys)} required reviewer provider binaries available on PATH"})
    statuses = {c["status"] for c in checks}
    return {"schema": MCP_DOCTOR_SCHEMA, "read_only": True, "cli_version": __version__, "status": "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass"), "checks": checks, "config": {"present": cfg_present, "valid": cfg_valid, "issue_count": cfg_issue_count, "lanes": configured_lanes}, "verdict_cache": {"exists": cache_exists, "is_dir": cache_is_dir, "readable": cache_readable}, "providers": providers}


def _jsonrpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


@dataclass(frozen=True)
class _ToolSpec:
    definition: dict[str, Any]
    required: frozenset[str]
    optional: frozenset[str]
    handler: Callable[["ReadOnlyMcpServer", dict[str, Any]], dict[str, Any]]
    observe: bool = False


def _sanitize_mcp_roots(raw_roots: Any) -> tuple[Any, ...]:
    if isinstance(raw_roots, str) and raw_roots.strip():
        return (raw_roots.strip(),)
    if not isinstance(raw_roots, Sequence) or isinstance(raw_roots, (bytes, bytearray)):
        return ()
    return tuple(
        item.strip() if isinstance(item, str) else {"uri": item["uri"].strip()}
        for item in raw_roots[:MAX_MCP_ROOTS]
        if (isinstance(item, str) and item.strip())
        or (isinstance(item, Mapping) and isinstance(item.get("uri"), str) and item["uri"].strip())
    )


class ReadOnlyMcpServer:
    """Read-only JSON-RPC MCP server exposing legacy v1 and v4.2.0 Observe-only tools."""

    def __init__(self, *, cache_root: Path | str | None = None, verdict_dir: Path | str | None = None, workspace_dir: Path | str | None = None, report_dir: Path | str | None = None, fleet_config: Path | str | None = None, mcp_roots: Sequence[Any] | None = None, pr_fetcher: Callable[[str, int], Mapping[str, Any] | None] | None = None, pr_list_fetcher: Callable[[str], Sequence[Mapping[str, Any]]] | None = None, open_prs_fetcher: Callable[[str], Sequence[Mapping[str, Any]]] | None = None, health_runner: Callable[..., Any] | None = None, evaluations_source: Any = None, agent_thread_fetcher: Callable[[str, int], Mapping[str, Any] | None] | None = None, agent_repo_threads_fetcher: Callable[[str], Any] | None = None, agent_policy_fetcher: Callable[[str], Mapping[str, Any] | None] | None = None) -> None:
        if cache_root is not None and verdict_dir is not None and Path(cache_root) != Path(verdict_dir):
            raise ValueError("cache_root and verdict_dir cannot differ")
        self.cache_root = self.verdict_dir = cache_root if cache_root is not None else verdict_dir
        self.workspace_dir, self.report_dir = workspace_dir, report_dir
        self.fleet_config = Path(fleet_config).expanduser() if fleet_config is not None else None
        self._mcp_roots: tuple[Any, ...] = _sanitize_mcp_roots(mcp_roots)
        self._client_supports_roots, self._roots_req_seq, self._pending_roots_req_id = False, 0, None
        self._pr_fetcher, self._pr_list_fetcher, self._open_prs_fetcher = pr_fetcher, pr_list_fetcher, open_prs_fetcher
        self._health_runner, self._evaluations_source = health_runner, evaluations_source
        self._agent_thread_fetcher, self._agent_repo_threads_fetcher, self._agent_policy_fetcher = agent_thread_fetcher, agent_repo_threads_fetcher, agent_policy_fetcher
        from .mcp_observe_registry import build_observe_tool_specs
        self._tools: dict[str, _ToolSpec] = {
            "audit_verdict_get": _ToolSpec(AUDIT_VERDICT_GET_TOOL, frozenset({"repo", "pr", "head_sha", "lane"}), frozenset(), lambda s, a: audit_verdict_get(repo=a["repo"], pr=a["pr"], head_sha=a["head_sha"], lane=a["lane"], cache_root=s.cache_root)),
            "gate": _ToolSpec(GATE_TOOL, frozenset({"repo", "pr", "head_sha"}), frozenset({"config_path", "builder"}), lambda s, a: gate_status(repo=a["repo"], pr=a["pr"], head_sha=a["head_sha"], config_path=a.get("config_path"), builder=a.get("builder"), cache_root=s.cache_root, workspace_dir=s.workspace_dir)),
            "calibration_report": _ToolSpec(CALIBRATION_REPORT_TOOL, frozenset(), frozenset({"report_name", "report_path"}), lambda s, a: calibration_report_get(report_name=a.get("report_name"), report_path=a.get("report_path"), report_dir=s.report_dir, cache_root=s.cache_root)),
            "doctor": _ToolSpec(DOCTOR_TOOL, frozenset(), frozenset({"cwd"}), lambda s, a: doctor_summary(cwd=a.get("cwd"), cache_root=s.cache_root, workspace_dir=s.workspace_dir)),
            "policy_summary": _ToolSpec(POLICY_SUMMARY_TOOL, frozenset(), frozenset({"cwd", "config_path"}),
                                        lambda s, a: policy_summary_get(workspace_dir=s.workspace_dir, **a)),
            **build_observe_tool_specs(_ToolSpec),
        }

    @property
    def mcp_roots(self) -> tuple[Any, ...]:
        return self._mcp_roots

    def set_mcp_roots(self, roots: Any) -> None:
        self._mcp_roots = _sanitize_mcp_roots(roots)

    def _maybe_roots_list_request(self, message: Any) -> dict[str, Any] | None:
        if not (self._client_supports_roots and isinstance(message, dict) and message.get("jsonrpc") == "2.0" and "id" not in message):
            return None
        method, params = message.get("method"), message.get("params")
        should_request = method == "notifications/initialized" or (method == "notifications/roots/list_changed" and not (isinstance(params, dict) and "roots" in params))
        if not should_request:
            return None
        self._roots_req_seq += 1
        self._pending_roots_req_id = f"cm-roots-{self._roots_req_seq}"
        return {"jsonrpc": "2.0", "id": self._pending_roots_req_id, "method": "roots/list", "params": {}}

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid Request")
        if "method" not in message and "id" in message:
            if self._pending_roots_req_id is not None and message.get("id") == self._pending_roots_req_id:
                self._pending_roots_req_id = None
                if "error" not in message and isinstance(message.get("result"), dict) and isinstance(message["result"].get("roots"), list):
                    self.set_mcp_roots(message["result"]["roots"])
                else:
                    self._mcp_roots = ()
                return None
            if "result" in message or "error" in message:
                return None
        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message
        if not isinstance(method, str) or not method:
            return None if is_notification else _jsonrpc_error(request_id, -32600, "Invalid Request")

        if is_notification:
            if method == "notifications/roots/list_changed":
                self._pending_roots_req_id = None
                if isinstance(message.get("params"), dict) and "roots" in message["params"]:
                    self.set_mcp_roots(message["params"].get("roots"))
                else:
                    self._mcp_roots = ()
            return None

        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "Invalid params")

        if method == "initialize":
            caps = params.get("capabilities")
            self._client_supports_roots = isinstance(caps, Mapping) and isinstance(caps.get("roots"), Mapping)
            if isinstance(params.get("roots"), list):
                self.set_mcp_roots(params["roots"])
            elif isinstance(params.get("workspaceFolders"), list):
                self.set_mcp_roots(params["workspaceFolders"])
            elif isinstance(params.get("rootUri"), str) and params["rootUri"].strip():
                self.set_mcp_roots([params["rootUri"]])
            requested_version = params.get("protocolVersion")
            version = (
                requested_version
                if isinstance(requested_version, str)
                and requested_version in SUPPORTED_PROTOCOL_VERSIONS
                else MCP_PROTOCOL_VERSION
            )
            return _jsonrpc_result(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "code-mower-mcp",
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(request_id, {})

        if method == "tools/list":
            return _jsonrpc_result(request_id, {"tools": [spec.definition for spec in self._tools.values()]})

        if method == "tools/call":
            if set(params) - {"name", "arguments", "_meta"}:
                return _jsonrpc_error(request_id, -32602, "Unexpected parameters in tools/call")
            tool_name = params.get("name")
            spec = self._tools.get(tool_name) if isinstance(tool_name, str) else None
            if spec is None:
                return _jsonrpc_error(request_id, -32601, "Unknown or unsupported tool")
            raw_args = params.get("arguments")
            arguments = {} if raw_args is None and not spec.required else raw_args
            if not isinstance(arguments, dict) or (set(arguments) - (spec.required | spec.optional)) or not spec.required.issubset(arguments) or any(v is None for v in arguments.values()):
                return _jsonrpc_error(request_id, -32602, f"Invalid arguments for {tool_name}")
            if tool_name == "calibration_report" and (("report_name" in arguments) == ("report_path" in arguments)):
                return _jsonrpc_error(request_id, -32602, "calibration_report requires exactly one of: report_name, report_path")
            try:
                result = spec.handler(self, arguments)
            except VerdictLookupError as exc:
                error_payload = {"error": exc.code, "message": exc.public_message}
                return _jsonrpc_result(
                    request_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(error_payload, sort_keys=True)}
                        ],
                        "isError": True,
                    },
                )
            except Exception:
                error_payload = {
                    "error": "INTERNAL_ERROR",
                    "message": "internal read-only tool failure",
                }
                return _jsonrpc_result(
                    request_id,
                    {
                        "content": [
                            {"type": "text", "text": json.dumps(error_payload, sort_keys=True)}
                        ],
                        "isError": True,
                    },
                )
            md = result.get("markdown") if spec.observe else None
            content_text = md if isinstance(md, str) and md.strip() else json.dumps(result, sort_keys=True, allow_nan=False)
            is_err = bool(spec.observe and result.get("ok") is False)
            return _jsonrpc_result(request_id, {"content": [{"type": "text", "text": content_text}], "structuredContent": result, "isError": is_err})

        return None if is_notification else _jsonrpc_error(request_id, -32601, "Method not found")

    def serve_stdio(
        self,
        *,
        stdin: BinaryIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        in_stream = sys.stdin.buffer if stdin is None else stdin
        out_stream = sys.stdout if stdout is None else stdout
        while True:
            raw_line = in_stream.readline(MAX_REQUEST_LINE_BYTES + 1)
            if not raw_line:
                return 0
            if len(raw_line) > MAX_REQUEST_LINE_BYTES:
                # Drain remainder of oversized line so framing stays synchronized.
                while raw_line and not raw_line.endswith(b"\n"):
                    raw_line = in_stream.readline(MAX_REQUEST_LINE_BYTES + 1)
                response = _jsonrpc_error(None, -32600, "Request exceeds size limit")
                out_stream.write(json.dumps(response, sort_keys=True) + "\n")
                out_stream.flush()
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                message = json.loads(stripped.decode("utf-8"), object_pairs_hook=_strict_pairs)
            except (UnicodeDecodeError, ValueError, RecursionError, VerdictLookupError):
                response = _jsonrpc_error(None, -32700, "Parse error")
                out_stream.write(json.dumps(response, sort_keys=True) + "\n")
                out_stream.flush()
                continue
            response = self.handle_message(message)
            if response is not None:
                out_stream.write(json.dumps(response, sort_keys=True) + "\n")
                out_stream.flush()
            elif (server_req := self._maybe_roots_list_request(message)) is not None:
                out_stream.write(json.dumps(server_req, sort_keys=True) + "\n")
                out_stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="code-mower mcp",
        description="Read-only MCP server and local verdict lookup for Code Mower.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    from .mcp_observe_registry import OBSERVE_TOOLS
    serve_help = "Run the read-only MCP server over stdio (" + ", ".join(tool["name"] for tool in (*READ_ONLY_TOOLS, *OBSERVE_TOOLS)) + ")."
    serve_cmd = subparsers.add_parser(
        "serve",
        help=serve_help, description=serve_help,
    )
    serve_cmd.add_argument(
        "--verdict-dir",
        default=None,
        help="Optional verdict cache root directory (defaults to CODE_MOWER_VERDICT_ARTIFACT_DIR or ~/.cache/code-mower-audits/verdicts).",
    )
    serve_cmd.add_argument("--workspace-dir", default=None, help="Optional workspace root directory.")
    serve_cmd.add_argument("--report-dir", default=None, help="Optional calibration report directory.")
    serve_cmd.add_argument("--fleet-config", default=None, help="Optional fleet config JSON path (default ~/.config/code-mower/fleet.json).")

    lookup_cmd = subparsers.add_parser(
        "audit-verdict-get",
        help="Invoke the read-only audit_verdict_get lookup directly and print JSON.",
    )
    lookup_cmd.add_argument("--repo", required=True, help="Repository slug (owner/repo).")
    lookup_cmd.add_argument("--pr", required=True, type=int, help="Positive pull request number.")
    lookup_cmd.add_argument("--head-sha", required=True, help="40-char lowercase hex head SHA.")
    lookup_cmd.add_argument("--lane", required=True, help="Allowlisted audit lane name.")
    lookup_cmd.add_argument(
        "--verdict-dir",
        default=None,
        help="Optional verdict cache root directory.",
    )

    args = parser.parse_args(argv)
    if args.command == "serve":
        server = ReadOnlyMcpServer(cache_root=args.verdict_dir, workspace_dir=args.workspace_dir, report_dir=args.report_dir, fleet_config=args.fleet_config)
        return server.serve_stdio()
    if args.command == "audit-verdict-get":
        try:
            payload = audit_verdict_get(
                repo=args.repo,
                pr=args.pr,
                head_sha=args.head_sha,
                lane=args.lane,
                cache_root=args.verdict_dir,
            )
        except VerdictLookupError as exc:
            print(
                json.dumps({"error": exc.code, "message": exc.public_message}, sort_keys=True),
                file=sys.stderr,
            )
            return 1
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    raise AssertionError(f"unhandled mcp command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
