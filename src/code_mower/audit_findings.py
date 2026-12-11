#!/usr/bin/env python3
"""Inspect sanitized blocking audit findings for a PR head SHA (`code-mower audit-findings`)."""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import audit_publication, delta_audit, mcp_server
from .provider_runners import comments as pr_comments
from .provider_runners import verdict_artifacts as va

AUDIT_FINDINGS_SCHEMA, AUDIT_FINDINGS_ERROR_SCHEMA = "code_mower.audit_findings.v1", "code_mower.audit_findings_error.v1"
VERDICTS_DIR_ENV = "CODE_MOWER_AUDIT_VERDICTS_DIR"
MAX_GH_RESPONSE_BYTES, MAX_MARKER_BYTES, MAX_SCAN_FILES, MAX_COMMENT_PAGES, GH_TIMEOUT_SECONDS = 8 * 1024 * 1024, 64 * 1024, 200, 50, 30.0
PR_INT_RE, CANONICAL_LANES = re.compile(r"^[1-9][0-9]{0,15}$"), ("claude", "codex")
UNKNOWN_VERDICT_LINE_RE = re.compile(r"(?m)^Verdict:\s*UNKNOWN\s*$")
LANE_ID_MAP = {"claude": "claude", "claude-audit": "claude", "codex": "codex", "codex-audit": "codex"}
PUBLICATION_AUTHORS = frozenset({"github-actions[bot]"})
LANE_DEFAULT_AUTHORS = {
    "claude": frozenset({"claude-audit-bot", "claude-audit-bot[bot]", "github-actions[bot]"}),
    "codex": frozenset({"codex-audit-bot", "codex-audit-bot[bot]", "github-actions[bot]"}),
}
LANE_AUTHOR_ENV_VARS = {"claude": ("CLAUDE_AUDIT_BOT_AUTHORS",), "codex": ("CODEX_BOT_AUTHORS", "CODEX_AUDIT_BOT_AUTHORS")}
SEVERITY_RANK = audit_publication.FINDING_SEVERITY_RANK


def _trusted_lane_authors(lane: str, env: Mapping[str, str] | None) -> frozenset[str]:
    eff = os.environ if env is None else env
    configured = frozenset(tok.strip().casefold() for var in LANE_AUTHOR_ENV_VARS.get(lane, ()) for tok in str(eff.get(var) or "").split(",") if tok.strip())
    return configured if configured else frozenset(a.casefold() for a in LANE_DEFAULT_AUTHORS.get(lane, ()))


def _comment_author_login(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    login = user.get("login") if isinstance(user, Mapping) else None
    return login.strip().casefold() if isinstance(login, str) else ""


class AuditFindingsError(ValueError):
    """Expected CLI, lookup, or GitHub API refusal with a safe public message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _require(cond: bool, code: str, message: str) -> None:
    if not cond:
        raise AuditFindingsError(code, message)


def validate_repo(repo: object) -> str:
    m = mcp_server.REPO_SLUG_RE.fullmatch(repo) if isinstance(repo, str) and repo == repo.strip() and "\x00" not in repo and "\\" not in repo else None
    _require(m is not None and m.group("owner") not in {".", ".."} and m.group("name") not in {".", ".."} and ".." not in m.group("owner") and ".." not in m.group("name"), "INVALID_INPUT", "repo must be a valid owner/repo slug")
    return str(repo)


def validate_pr(pr: object) -> int:
    n = pr if type(pr) is int else (int(pr) if isinstance(pr, str) and PR_INT_RE.fullmatch(pr) else 0)
    _require(1 <= n < 2**53, "INVALID_INPUT", "pr must be a positive integer")
    return n


def validate_sha(sha: object) -> str:
    _require(isinstance(sha, str) and mcp_server.HEAD_SHA_RE.fullmatch(sha) is not None, "INVALID_INPUT", "sha must be a 40-character lowercase hex SHA")
    return str(sha)


def validate_lane(lane: object) -> tuple[str, tuple[str, ...]]:
    norm = lane.strip().lower() if isinstance(lane, str) else ""
    if norm == "all":
        return "all", CANONICAL_LANES
    _require(norm in CANONICAL_LANES, "INVALID_INPUT", "lane must be one of: codex, claude, all")
    return norm, (norm,)


def _run_gh_api(args: Sequence[str], *, max_bytes: int = MAX_GH_RESPONSE_BYTES, timeout: float = GH_TIMEOUT_SECONDS) -> Any:
    try:
        proc = subprocess.Popen(["gh", "api", *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        code, msg = ("GH_NOT_FOUND", "gh CLI not found on PATH") if isinstance(exc, FileNotFoundError) else ("GH_EXEC_ERROR", "failed to launch gh CLI")
        raise AuditFindingsError(code, msg) from exc
    timed_out, oversized, chunks, total = False, False, [], 0

    def _kill() -> None:
        nonlocal timed_out
        timed_out = True
        with contextlib.suppress(OSError):
            proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.daemon = True
    timer.start()
    try:
        with proc.stdout as stream:  # type: ignore[union-attr]
            while chunk := stream.read(65536):
                total += len(chunk)
                if total > max_bytes:
                    oversized = True
                    with contextlib.suppress(OSError):
                        proc.kill()
                    break
                chunks.append(chunk)
        rc = proc.wait()
    finally:
        timer.cancel()
    _require(not timed_out, "GH_TIMEOUT", "gh api request timed out")
    _require(not oversized, "GH_RESPONSE_TOO_LARGE", "gh api response exceeded size limit")
    _require(rc == 0, "GH_API_ERROR", f"gh api request failed with exit code {rc}")
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise AuditFindingsError("INVALID_GITHUB_RESPONSE", "gh api returned invalid JSON") from exc


def _resolve_pr_head_sha(repo: str, pr: int, *, gh_api: Callable[[Sequence[str]], Any]) -> str:
    p = gh_api([f"repos/{repo}/pulls/{pr}"])
    sha = p["head"].get("sha") if isinstance(p, dict) and isinstance(p.get("head"), dict) else None
    _require(isinstance(sha, str) and mcp_server.HEAD_SHA_RE.fullmatch(sha) is not None, "INVALID_GITHUB_RESPONSE", "pull request response missing valid head SHA")
    _require(p.get("number") is None or (type(p["number"]) is int and p["number"] == pr), "INVALID_GITHUB_RESPONSE", "pull request response number mismatch")
    return str(sha)


def _flatten_comments(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list) and (not payload or all(isinstance(x, dict) for x in payload)):
        return payload
    if isinstance(payload, list) and all(isinstance(p, list) for p in payload):
        _require(len(payload) <= MAX_COMMENT_PAGES, "GH_RESPONSE_TOO_LARGE", "comments response exceeded page limit")
        flat = [item for page in payload for item in page]
        if all(isinstance(x, dict) for x in flat):
            return flat
    raise AuditFindingsError("INVALID_GITHUB_RESPONSE", "unexpected comments payload structure")


def _epoch_to_iso(ep: Any) -> str | None:
    if type(ep) is not int or ep <= 0:
        return None
    try:
        return datetime.fromtimestamp(ep, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _parse_positive_id(value: Any) -> int | None:
    if type(value) is int:
        return value if 1 <= value < 2**53 else None
    if isinstance(value, str) and PR_INT_RE.fullmatch(value):
        parsed = int(value)
        return parsed if 1 <= parsed < 2**53 else None
    return None


def _extract_run_id_from_body(body: str) -> int | None:
    matches = list(pr_comments.AUDIT_RUN_TRAILER_RE.finditer(body))
    return _parse_positive_id(matches[0].group(1)) if len(matches) == 1 else None


def _extract_local_run_id(payload: Mapping[str, Any]) -> int | None:
    ids = {
        rid
        for rid in (
            _parse_positive_id(payload.get("source_run_id")),
            _parse_positive_id(payload.get("run_id")),
            _extract_run_id_from_body(str(payload.get("comment_body") or "")),
        )
        if rid is not None
    }
    return next(iter(ids)) if len(ids) == 1 else None


def _parse_utc_timestamp(raw: Any) -> tuple[float, str] | None:
    try:
        return mcp_server._parse_utc_timestamp(raw)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _lane_entry(lane: str, verdict: str, created_at: str | None, artifact: Mapping[str, Any] | None, *, explicit_zero_findings: bool = True) -> dict[str, Any]:
    if artifact is None:
        return {"lane": lane, "verdict": verdict, "created_at": created_at, "findings_available": False, "finding_count": 0, "findings_truncated": False, "findings": []}
    sanitized, total, truncated = audit_publication.extract_sanitized_findings_with_metadata(artifact)
    try:
        audit_publication.validate_findings(sanitized)
    except audit_publication.Refused as exc:
        raise AuditFindingsError("INVALID_ARTIFACT", "sanitized findings failed validation") from exc
    for key in ("findings", "structured_findings"):
        raw = artifact.get(key)
        if (isinstance(raw, list) and len(sanitized) < len(raw)) or (raw is not None and not isinstance(raw, list)):
            truncated, explicit_zero_findings = True, False
    available = bool(sanitized) or (verdict == "PASS" and explicit_zero_findings and not truncated and total == 0)
    return {"lane": lane, "verdict": verdict, "created_at": created_at, "findings_available": available, "finding_count": total, "findings_truncated": truncated, "findings": sanitized}


def _parse_marker_comment(body: str, *, target_sha: str, wanted: set[str], created_at: Any) -> dict[str, Any] | None:
    markers = list(delta_audit.ANY_FINDINGS_MARKER_RE.finditer(body))
    strict = delta_audit.STRICT_FINDINGS_MARKER_RE.fullmatch(markers[0].group(0)) if len(markers) == 1 else None
    if strict is None or not (1 <= len(strict.group(1)) <= MAX_MARKER_BYTES):
        return None
    try:
        tok = strict.group(1)
        raw = base64.urlsafe_b64decode((tok + "=" * (-len(tok) % 4)).encode("ascii"))
        payload = audit_publication.decode(raw.decode("utf-8"), MAX_MARKER_BYTES) if len(raw) <= MAX_MARKER_BYTES else None
    except (binascii.Error, ValueError, UnicodeDecodeError, audit_publication.Refused):
        return None
    if not isinstance(payload, dict):
        return None
    schema, raw_lane = payload.get("schema"), payload.get("lane")
    lane = raw_lane.strip().lower() if isinstance(raw_lane, str) else ""
    if not isinstance(schema, str) or schema not in delta_audit.VALID_FINDINGS_SCHEMAS or lane not in wanted or type(payload.get("complete", True)) is not bool or not isinstance(payload.get("findings"), list):
        return None
    p_sha, h_shas = payload.get("head_sha"), delta_audit.HEAD_SHA_LINE_RE.findall(body)
    if (p_sha is not None and (not isinstance(p_sha, str) or mcp_server.HEAD_SHA_RE.fullmatch(p_sha) is None)) or len(h_shas) > 1 or (p_sha and h_shas and p_sha != h_shas[0]) or (p_sha or (h_shas[0] if h_shas else None)) != target_sha:
        return None
    up = lane.upper()
    blk, ok, req = f"<!-- {up}_AUDIT_STATE: {lane}-audit-blocked -->", f"<!-- {up}_AUDIT_STATE: {lane}-audit-done -->", f"<!-- {up}_AUDIT_STATE: needs-{lane}-audit -->"
    has_blk, has_ok = body.count(blk) == 1 and ok not in body and req not in body, body.count(ok) == 1 and blk not in body and req not in body
    if not has_blk and not has_ok:
        return None
    ts = _parse_utc_timestamp(created_at)
    raw_findings = payload["findings"]
    valid_count = sum(1 for item in raw_findings if isinstance(item, Mapping) and str(item.get("severity") or "").strip().upper() in audit_publication.FINDING_SEVERITIES)
    has_invalid = valid_count < len(raw_findings)
    legacy_total, body_truncated = audit_publication._extract_legacy_comment_totals(body, max(valid_count, len(raw_findings)))
    raw_total = payload.get("findings_total")
    if type(raw_total) is int and 0 <= raw_total <= audit_publication.MAX_FINDING_LINE:
        legacy_total = max(legacy_total, raw_total)
    entry = _lane_entry(
        lane,
        "BLOCKED" if has_blk else "PASS",
        ts[1] if ts else None,
        {"findings": raw_findings, "findings_total": legacy_total, "findings_truncated": (payload.get("complete") is False) or body_truncated or has_invalid},
        explicit_zero_findings=not has_invalid,
    )
    if has_invalid and not entry["findings"]:
        entry["findings_available"] = False
    entry["verdict"] = "BLOCKED" if (has_blk or any(f["severity"] in {"P0", "P1"} for f in entry["findings"])) else "PASS"
    return entry


def _parse_markerless_comment(
    body: str, *, target_sha: str, wanted: set[str], author: str, trusted_by_lane: Mapping[str, frozenset[str]], created_at: Any, has_findings_marker: bool
) -> dict[str, Any] | None:
    header_shas = delta_audit.HEAD_SHA_LINE_RE.findall(body)
    if len(header_shas) != 1 or header_shas[0] != target_sha:
        return None
    has_state_marker = "_AUDIT_STATE:" in body
    has_unknown_line = not has_state_marker and UNKNOWN_VERDICT_LINE_RE.search(body) is not None
    matched: list[tuple[str, str]] = []
    for lane in sorted(wanted):
        trusted_lane = author in trusted_by_lane.get(lane, frozenset())
        if not trusted_lane and author not in PUBLICATION_AUTHORS:
            continue
        up = lane.upper()
        blk, ok, req = f"<!-- {up}_AUDIT_STATE: {lane}-audit-blocked -->", f"<!-- {up}_AUDIT_STATE: {lane}-audit-done -->", f"<!-- {up}_AUDIT_STATE: needs-{lane}-audit -->"
        if trusted_lane and body.count(ok) == 1 and blk not in body and req not in body:
            matched.append((lane, "PASS"))
        elif trusted_lane and body.count(blk) == 1 and ok not in body and req not in body:
            matched.append((lane, "BLOCKED"))
        elif trusted_lane and body.count(req) == 1 and ok not in body and blk not in body:
            matched.append((lane, "UNKNOWN"))
        elif has_unknown_line and re.search(rf"(?mi)^##\s+{re.escape(lane)}\s+audit\b", body) is not None:
            matched.append((lane, "UNKNOWN"))
    if len(matched) != 1:
        return None
    lane, verdict = matched[0]
    ts = _parse_utc_timestamp(created_at)
    iso_ts = ts[1] if ts else None
    if verdict == "UNKNOWN":
        return _lane_entry(lane, "UNKNOWN", iso_ts, None)
    if has_findings_marker:
        legacy_total, body_truncated = audit_publication._extract_legacy_comment_totals(body, 0)
        return {"lane": lane, "verdict": verdict, "created_at": iso_ts, "findings_available": False, "finding_count": legacy_total, "findings_truncated": body_truncated, "findings": []}
    hdr = audit_publication.FINDING_COUNTS_HEADER_RE.search(body)
    entry = _lane_entry(lane, verdict, iso_ts, {"comment_body": body, "verdict": verdict}, explicit_zero_findings=(hdr is not None))
    if entry["finding_count"] > 0 and not entry["findings"]:
        entry["findings_available"] = False
        if hdr is not None:
            counts = {sev: int(val) for sev, val in zip(audit_publication.FINDING_SEVERITIES, hdr.groups(), strict=True) if int(val) > 0}
            if counts:
                entry["severity_counts"] = counts
    return entry


def _extract_local_run_attempt(payload: Mapping[str, Any]) -> int | None:
    attempts = {
        att
        for att in (_parse_positive_id(payload.get("source_run_attempt")), _parse_positive_id(payload.get("run_attempt")))
        if att is not None
    }
    return next(iter(attempts)) if len(attempts) == 1 else None


def _norm_ts(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    parsed = _parse_utc_timestamp(raw)
    return parsed[1] if parsed is not None else raw.strip()


def _comment_sort_key(index: int, comment: Any) -> tuple[str, str, int, int]:
    if not isinstance(comment, Mapping):
        return ("", "", 0, index)
    created, updated = _norm_ts(comment.get("created_at")), _norm_ts(comment.get("updated_at"))
    return (updated or created, created, _parse_positive_id(comment.get("id")) or 0, index)


def _local_matches_published_body(pub_body: str | None, local_body: str, *, pub_comment_id: int | None = None) -> bool:
    if not pub_body or not local_body:
        return False
    if local_body == pub_body:
        return True
    if pub_comment_id is not None and pr_comments.AUDIT_RUN_TRAILER_RE.search(local_body):
        try:
            if pr_comments.bind_actions_run_comment_id(local_body, pub_comment_id) == pub_body:
                return True
        except ValueError:
            pass
    pub_m = list(pr_comments.AUDIT_RUN_TRAILER_RE.finditer(pub_body))
    loc_m = list(pr_comments.AUDIT_RUN_TRAILER_RE.finditer(local_body))
    if len(pub_m) == 1 and len(loc_m) == 1 and pub_m[0].group(1) == loc_m[0].group(1) and "body_sha256=" not in pub_m[0].group(0):
        norm = lambda text: pr_comments.AUDIT_RUN_TRAILER_RE.sub(lambda m: f"<!-- CODE_MOWER_AUDIT_RUN: run_id={m.group(1)} -->", text, count=1)  # noqa: E731
        return norm(pub_body) == norm(local_body)
    return False


def extract_findings_from_pr_comments(
    comments: Sequence[Mapping[str, Any]],
    *,
    pr: int,
    target_sha: str,
    target_lanes: Sequence[str],
    env: Mapping[str, str] | None = None,
    epochs_out: dict[str, int] | None = None,
    run_ids_out: dict[str, int] | None = None,
    run_attempts_out: dict[str, int] | None = None,
    comment_meta_out: dict[str, tuple[int | None, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    wanted, by_lane = set(target_lanes), {}
    trusted_by_lane = {lane: _trusted_lane_authors(lane, env) for lane in wanted}
    any_trusted_marker_author = frozenset().union(*trusted_by_lane.values())
    ordered_comments = [c for _, c in sorted(enumerate(comments), key=lambda pair: _comment_sort_key(pair[0], pair[1]), reverse=True)]
    for comment in ordered_comments:
        if len(by_lane) == len(wanted):
            break
        body = comment.get("body") if isinstance(comment, Mapping) else None
        if not isinstance(body, str) or not body:
            continue
        author = _comment_author_login(comment)
        if not author:
            continue
        if audit_publication.MARKER in body:
            if author not in PUBLICATION_AUTHORS:
                continue
            try:
                meta = audit_publication.metadata(body)
            except audit_publication.Refused:
                continue
            lane = meta["lane"]
            if lane in wanted and lane not in by_lane and meta["pr_number"] == pr and meta["head_sha_start"] == target_sha and meta["head_sha_end"] == target_sha:
                ep = meta.get("created_at")
                if epochs_out is not None and type(ep) is int and ep > 0:
                    epochs_out[lane] = ep
                if run_ids_out is not None and (rid := _parse_positive_id(meta.get("source_run_id"))) is not None:
                    run_ids_out[lane] = rid
                if run_attempts_out is not None and (att := _parse_positive_id(meta.get("source_run_attempt"))) is not None:
                    run_attempts_out[lane] = att
                by_lane[lane] = _lane_entry(lane, meta["verdict"], _epoch_to_iso(ep), meta if "findings" in meta else None)
        elif author in any_trusted_marker_author or author in PUBLICATION_AUTHORS:
            eff_ts = comment.get("updated_at") or comment.get("created_at")
            has_marker = delta_audit.ANY_FINDINGS_MARKER_RE.search(body) is not None or "CODE_MOWER_AUDIT_FINDINGS" in body
            entry = _parse_marker_comment(body, target_sha=target_sha, wanted=wanted, created_at=eff_ts) if has_marker else None
            if entry is not None and author not in trusted_by_lane.get(entry["lane"], frozenset()):
                entry = None
            if entry is None:
                entry = _parse_markerless_comment(body, target_sha=target_sha, wanted=wanted, author=author, trusted_by_lane=trusted_by_lane, created_at=eff_ts, has_findings_marker=has_marker)
            if entry is not None and entry["lane"] not in by_lane:
                if run_ids_out is not None and (rid := _extract_run_id_from_body(body)) is not None:
                    run_ids_out[entry["lane"]] = rid
                if comment_meta_out is not None:
                    comment_meta_out[entry["lane"]] = (_parse_positive_id(comment.get("id")), body)
                by_lane[entry["lane"]] = entry
    return by_lane


def _can_supplement_published(
    pub: Mapping[str, Any],
    local: Mapping[str, Any],
    *,
    pub_epoch: int | None = None,
    pub_run_id: int | None = None,
    local_run_id: int | None = None,
    pub_run_attempt: int | None = None,
    local_run_attempt: int | None = None,
    exact_comment_match: bool = False,
) -> bool:
    if not local.get("findings_available") or local["verdict"] != pub["verdict"]:
        return False
    if pub_run_id is not None:
        if local_run_id != pub_run_id:
            return False
        if pub_run_attempt is not None:
            return local_run_attempt == pub_run_attempt
        return exact_comment_match
    if exact_comment_match:
        return True
    parsed_pub = None if pub_epoch is not None else _parse_utc_timestamp(pub.get("created_at"))
    pub_ts = float(pub_epoch) if pub_epoch is not None else (parsed_pub[0] if parsed_pub is not None else None)
    if pub_ts is None:
        return True
    loc_ts = _parse_utc_timestamp(local.get("created_at"))
    return loc_ts is not None and loc_ts[0] >= pub_ts


def extract_findings_from_local_verdicts(
    *,
    repo: str,
    pr: int,
    target_sha: str,
    target_lanes: Sequence[str],
    verdicts_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    published_lanes: Mapping[str, Mapping[str, Any]] | None = None,
    published_epochs: Mapping[str, int] | None = None,
    published_run_ids: Mapping[str, int] | None = None,
    published_run_attempts: Mapping[str, int] | None = None,
    published_comment_meta: Mapping[str, tuple[int | None, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    eff = os.environ if env is None else env
    cfg = str(eff.get(VERDICTS_DIR_ENV) or eff.get("CODE_MOWER_VERDICT_ARTIFACT_DIR") or "").strip()
    raw = Path(verdicts_dir).expanduser() if verdicts_dir is not None else (Path(cfg).expanduser() if cfg else va._verdict_artifact_root(quarantine=False))
    _require(not raw.is_symlink(), "PATH_CONTAINMENT", "verdicts directory must not be a symlink")
    root = raw.resolve(strict=False)
    if not root.exists():
        return {}
    _require(root.is_dir(), "PATH_CONTAINMENT", "verdicts directory path must be a directory")
    candidates: list[tuple[Path, Path]] = []
    try:
        for repo_dir in mcp_server._matching_repo_dirs(root, va._safe_artifact_slug(repo.replace("/", "__"))):
            pr_dir = mcp_server._ensure_contained_segment(repo_dir, f"pr-{pr}", resolved_root=root)
            _require(not pr_dir.exists() or pr_dir.is_dir(), "PATH_CONTAINMENT", "invalid pull request cache directory")
            for sha_entry in (sorted(pr_dir.iterdir(), key=lambda p: p.name) if pr_dir.is_dir() else ()):
                if len(sha_entry.name) >= 7 and target_sha.startswith(sha_entry.name.lower()):
                    hdir = mcp_server._ensure_contained_segment(pr_dir, sha_entry.name, resolved_root=root)
                    if hdir.is_dir():
                        candidates.extend((hdir, e) for e in hdir.iterdir() if e.name.endswith(".json") and "-audit-" in e.name and not e.name.endswith("raw-output.json"))
    except mcp_server.VerdictLookupError as exc:
        raise AuditFindingsError(exc.code, exc.public_message) from exc
    except OSError as exc:
        raise AuditFindingsError("INVALID_ARTIFACT", "unable to inspect verdicts directory") from exc
    sorted_candidates = sorted(candidates, key=lambda item: (item[1].name, str(item[0])), reverse=True)
    best: dict[str, tuple[tuple[int, int, float, str], dict[str, Any], dict[str, Any] | None, str | None, str]] = {}
    for target_lane in sorted(set(target_lanes)):
        pub = published_lanes.get(target_lane) if published_lanes else None
        pub_epoch = published_epochs.get(target_lane) if published_epochs else None
        pub_rid = published_run_ids.get(target_lane) if published_run_ids else None
        pub_att = published_run_attempts.get(target_lane) if published_run_attempts else None
        pub_cid, pub_body = published_comment_meta.get(target_lane, (None, None)) if published_comment_meta else (None, None)
        lane_entries = [item for item in sorted_candidates if f"{target_lane}-audit-" in item[1].name]
        for hdir, entry in (lane_entries or sorted_candidates)[:MAX_SCAN_FILES]:
            try:
                mcp_server._ensure_contained_segment(hdir, entry.name, resolved_root=root)
                payload = mcp_server._read_contained_json_file(entry, resolved_root=root)
            except mcp_server.VerdictLookupError as exc:
                if exc.code in {"PATH_CONTAINMENT", "PATH_TRAVERSAL"}:
                    raise AuditFindingsError(exc.code, exc.public_message) from exc
                continue
            lane, raw_v, raw_ts = LANE_ID_MAP.get(str(payload.get("lane_id") or "").strip().lower()), str(payload.get("verdict") or "").strip().lower(), str(payload.get("created_at") or "").strip()
            verdict = "PASS" if raw_v in va.AUDIT_PASS_VERDICT_VALUES else ("BLOCKED" if raw_v in va.AUDIT_BLOCKED_VERDICT_VALUES else ("UNKNOWN" if raw_v in {"unknown", "stale"} else ""))
            parsed_ts = _parse_utc_timestamp(raw_ts) if raw_ts else None
            if lane != target_lane or not verdict or (raw_ts and parsed_ts is None) or not isinstance(payload.get("repo"), str) or payload["repo"].casefold() != repo.casefold() or mcp_server._normalize_stored_pr_number(payload.get("pr_number")) != pr or payload.get("head_sha_start") != target_sha or payload.get("head_sha_end") != target_sha or payload.get("quarantined") is True or payload.get("quarantine_reason") or va.is_fixture_verdict_artifact(payload):
                continue
            ts_rank, ts_val, iso_ts = (1, parsed_ts[0], parsed_ts[1]) if parsed_ts else (0, 0.0, None)
            cand_entry: dict[str, Any] | None = None
            exact_run = 0
            explicit_zero = isinstance(payload.get("findings"), list) or (audit_publication.FINDING_COUNTS_HEADER_RE.search(str(payload.get("comment_body") or "")) is not None)
            if pub is not None:
                if verdict == "UNKNOWN":
                    continue
                try:
                    cand_entry = _lane_entry(target_lane, verdict, iso_ts, payload, explicit_zero_findings=explicit_zero)
                except AuditFindingsError:
                    continue
                cand_rid, cand_att = _extract_local_run_id(payload), _extract_local_run_attempt(payload)
                exact_body = _local_matches_published_body(pub_body, str(payload.get("comment_body") or ""), pub_comment_id=pub_cid)
                if not _can_supplement_published(pub, cand_entry, pub_epoch=pub_epoch, pub_run_id=pub_rid, local_run_id=cand_rid, pub_run_attempt=pub_att, local_run_attempt=cand_att, exact_comment_match=exact_body):
                    continue
                if exact_body or (pub_rid is not None and cand_rid == pub_rid and pub_att is not None and cand_att == pub_att):
                    exact_run = 2
                elif pub_rid is not None and cand_rid == pub_rid:
                    exact_run = 1
            rank_key = (exact_run, ts_rank, ts_val, entry.name)
            if target_lane not in best or rank_key > best[target_lane][0]:
                best[target_lane] = (rank_key, payload, cand_entry, iso_ts, verdict)
    results: dict[str, dict[str, Any]] = {}
    for lane, (_, payload, cand_entry, iso_ts, verdict) in best.items():
        if "CODE_MOWER_CONTEXT_REVIEW:" in str(payload.get("comment_body") or ""):
            raise AuditFindingsError("CONTEXT_BOUND_ARTIFACT", "context-bound verdict artifacts require the authorized context path")
        if verdict == "UNKNOWN":
            results[lane] = _lane_entry(lane, "UNKNOWN", iso_ts, None)
        else:
            explicit_zero = isinstance(payload.get("findings"), list) or (audit_publication.FINDING_COUNTS_HEADER_RE.search(str(payload.get("comment_body") or "")) is not None)
            results[lane] = cand_entry if cand_entry is not None else _lane_entry(lane, verdict, iso_ts, payload, explicit_zero_findings=explicit_zero)
    return results


def _merge_supplemented_lane(pub: Mapping[str, Any], local: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(local)
    if pub.get("created_at"):
        merged["created_at"] = pub["created_at"]
    pub_total = pub.get("finding_count") if type(pub.get("finding_count")) is int else 0
    loc_total = local.get("finding_count") if type(local.get("finding_count")) is int else 0
    findings = local.get("findings") or []
    merged_total = max(pub_total, loc_total, len(findings))
    merged["finding_count"] = merged_total
    merged["findings_truncated"] = bool(pub.get("findings_truncated") or local.get("findings_truncated") or len(findings) < merged_total)
    merged["findings_available"] = bool(findings) or (bool(local.get("findings_available")) and merged.get("verdict") == "PASS" and not merged["findings_truncated"] and merged_total == 0)
    if pub.get("severity_counts") and (not local.get("severity_counts") or pub_total > loc_total):
        merged["severity_counts"] = dict(pub["severity_counts"])
    return merged


def fetch_audit_findings(*, repo: str, pr: object, sha: str | None = None, lane: str = "all", verdicts_dir: Path | str | None = None, local_only: bool = False, gh_api: Callable[[Sequence[str]], Any] | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    repo_slug, pr_num, (lane_filter, target_lanes), runner = validate_repo(repo), validate_pr(pr), validate_lane(lane), (_run_gh_api if gh_api is None else gh_api)
    if sha is not None:
        target_sha = validate_sha(sha)
    else:
        _require(not local_only, "INVALID_INPUT", "--sha is required when --local-only is set")
        target_sha = _resolve_pr_head_sha(repo_slug, pr_num, gh_api=runner)
    pr_epochs, pr_run_ids, pr_run_attempts, pr_comment_meta = {}, {}, {}, {}
    pr_lanes = {} if local_only else extract_findings_from_pr_comments(_flatten_comments(runner(["--paginate", "--slurp", f"repos/{repo_slug}/issues/{pr_num}/comments?per_page=100"])), pr=pr_num, target_sha=target_sha, target_lanes=target_lanes, env=env, epochs_out=pr_epochs, run_ids_out=pr_run_ids, run_attempts_out=pr_run_attempts, comment_meta_out=pr_comment_meta)
    needed_lanes = tuple(name for name in target_lanes if name not in pr_lanes or not pr_lanes[name]["findings_available"])
    if not needed_lanes:
        lanes_map, source = pr_lanes, "pr_comment"
    else:
        local_lanes = extract_findings_from_local_verdicts(
            repo=repo_slug, pr=pr_num, target_sha=target_sha, target_lanes=needed_lanes, verdicts_dir=verdicts_dir, env=env,
            published_lanes=pr_lanes, published_epochs=pr_epochs, published_run_ids=pr_run_ids, published_run_attempts=pr_run_attempts, published_comment_meta=pr_comment_meta,
        )
        merged_local = {k: (_merge_supplemented_lane(pr_lanes[k], v) if k in pr_lanes else v) for k, v in local_lanes.items()}
        lanes_map, source = ({**pr_lanes, **merged_local}, "local_verdicts") if merged_local else (pr_lanes, "pr_comment")
        _require(bool(lanes_map), "NO_VERDICTS_FOUND", "no audit verdicts found for target PR head SHA")
    ordered = [lanes_map[name] for name in sorted(lanes_map)]
    flat = sorted(({"lane": e["lane"], **f} for e in ordered for f in e["findings"]), key=lambda x: (SEVERITY_RANK.get(x["severity"], 4), x["lane"], x["finding_id"]))
    return {"schema": AUDIT_FINDINGS_SCHEMA, "ok": True, "repo": repo_slug, "pr": pr_num, "head_sha": target_sha, "lane_filter": lane_filter, "source": source, "lanes": ordered, "findings": flat}


def render_audit_findings_text(report: Mapping[str, Any]) -> str:
    lines = [f"PR {report['repo']}#{report['pr']} @ {report['head_sha']} (source: {report['source']})"]
    for entry in report["lanes"]:
        n = entry["finding_count"]
        lines.append(f"{entry['lane']}: {entry['verdict']} ({n} {'finding' if n == 1 else 'findings'})")
        if not entry["findings_available"]:
            lines.append("  (metadata-only verdict; structured findings unavailable)")
        else:
            lines.extend(f"  [{f['severity']}] {f['file']}:{f['line']} \u2014 {f['title']}" for f in entry["findings"])
            if entry["findings_truncated"]:
                lines.append(f"  ... showing {len(entry['findings'])} of {n} findings (truncated)")
    return "\n".join(lines) + "\n"


class _AuditFindingsArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise AuditFindingsError("INVALID_ARGS", "invalid audit-findings arguments; run 'code-mower audit-findings --help' for usage")


def main(argv: list[str] | None = None, *, gh_api: Callable[[Sequence[str]], Any] | None = None, env: Mapping[str, str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    parser = _AuditFindingsArgumentParser(prog="code-mower audit-findings", description="Inspect sanitized audit verdicts and blocking findings for a PR head SHA.")
    for flag, kw in (("--repo", {"required": True}), ("--pr", {"required": True}), ("--sha", {"default": None}), ("--lane", {"default": "all"}), ("--verdicts-dir", {"default": None}), ("--local-only", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        parser.add_argument(flag, **kw)
    try:
        args = parser.parse_args(raw_argv)
        want_json = bool(args.json)
        report = fetch_audit_findings(repo=args.repo, pr=args.pr, sha=args.sha, lane=args.lane, verdicts_dir=args.verdicts_dir, local_only=bool(args.local_only), gh_api=gh_api, env=env)
    except AuditFindingsError as exc:
        print(json.dumps({"schema": AUDIT_FINDINGS_ERROR_SCHEMA, "ok": False, "error": exc.code, "message": exc.message}, indent=2, sort_keys=True) if want_json else f"audit-findings error [{exc.code}]: {exc.message}", file=sys.stdout if want_json else sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if want_json else render_audit_findings_text(report), end="\n" if want_json else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
