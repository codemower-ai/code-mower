#!/usr/bin/env python3
"""Machine-readable owner/orchestrator decision markers."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence


DECISION_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_DECISION:\s*(.*?)\s*-->",
    flags=re.IGNORECASE | re.DOTALL,
)
AUDIT_FINDINGS_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_FINDINGS:\s*(.*?)\s*-->",
    flags=re.IGNORECASE | re.DOTALL,
)
AUDIT_PUBLICATION_MARKER_RE = re.compile(r"<!--\s*CODE_MOWER_AUDIT_PUBLICATION:\s*(.*?)\s*-->", flags=re.IGNORECASE | re.DOTALL)
AUDIT_FINDINGS_SCHEMA = "codeMower.auditFindings.v1"
AUDIT_PUBLICATION_SCHEMA = "code_mower.auditPublication.v1"
AUDIT_PUBLICATION_STABLE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}:[0-9a-f]{20}$")
AUDIT_PUBLICATION_DISPLAY_ID_RE = re.compile(r"^F[1-9][0-9]{0,3}$")
VALID_DECISION_SCOPES = frozenset({"finding", "topic"})
VALID_DECISION_ACTORS = frozenset({"owner", "orchestrator"})
DEFAULT_DECISION_COMMENT_PAGE_CAP = 10
MAX_DECISION_FIELD_CHARS = 500
MAX_DECISION_RENDERED = 50
FINDING_ID_DIGEST_CHARS = 20
GATE_STATUS_CONTEXT = "code-mower/gate"
DEFAULT_WAIT_TIMEOUT_SECONDS, MAX_WAIT_TIMEOUT_SECONDS = 180.0, 3600.0
DEFAULT_WAIT_INTERVAL_SECONDS, MAX_WAIT_INTERVAL_SECONDS = 5.0, 300.0
_GITHUB_API_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError, urllib.error.URLError)
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEAD_SHA_LINE_RE = re.compile(r"(?im)^\s*Head\s+SHA:\s*`?([0-9a-f]{40})`?\s*$")
_SAFE_WAIVE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_UNSAFE_MARKER_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_REMOTE_REPO_RE = re.compile(r"^(?:https?://(?:[^/@\s]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*?)(?:\.git)?/?$")
_PROTECTED_PATH_TARGETS = frozenset({"protected_path", "protected-path", "protected_paths", "protected-paths"})
_PR_SIZE_TARGETS = frozenset({"pr_size", "pr-size", "pr_size_exceeded", "max_pr_lines", "max_pr_files"})
_TEST_INTEGRITY_TARGETS = frozenset({"test_integrity", "test-integrity", "test_integrity_guard_triggered"})
_TOPIC_WAIVER_TARGETS: Mapping[str, tuple[str, str]] = {
    **{alias: ("protected_path", "D-PROT") for alias in _PROTECTED_PATH_TARGETS},
    **{alias: ("pr_size", "D-SIZE") for alias in _PR_SIZE_TARGETS},
    **{alias: ("test_integrity", "D-TEST") for alias in _TEST_INTEGRITY_TARGETS},
}


@dataclass(frozen=True)
class DecisionRecord:
    id: str
    scope: str
    resolves: str
    by: str
    finding_id: str = ""
    ref: str = ""
    source: str = ""
    author: str = ""
    head_sha: str = ""


@dataclass(frozen=True)
class UnauthorizedDecisionMarker:
    author: str
    comment_id: str


@dataclass(frozen=True)
class AuditFinding:
    severity: str
    title: str
    location: str
    detail: str
    lane: str = ""
    finding_id: str = ""
    title_is_sanitized: bool = False
    blocking: bool | None = None
    head_sha: str = ""

    @property
    def blocker(self) -> bool:
        return self.blocking if self.blocking is not None else self.severity.upper() in {"P0", "P1", "P2"}

    @property
    def primary_file_path(self) -> str:
        return primary_file_path_from_location(self.location)

    @property
    def stable_finding_id(self) -> str:
        if self.finding_id:
            return self.finding_id
        return stable_finding_id(
            self.lane,
            self.title,
            self.primary_file_path,
        )


def _compact(value: object, max_chars: int = MAX_DECISION_FIELD_CHARS) -> str:
    text = " ".join(str(value or "").strip().split())
    return text[:max_chars]


def _marker_value(value: str) -> str:
    text = _compact(value)
    if re.fullmatch(r"[A-Za-z0-9._:/#-]+", text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _validate_marker_text(value: str, *, field: str) -> str:
    if "<!--" in value or "-->" in value or _UNSAFE_MARKER_CTRL_RE.search(value):
        raise ValueError(f"{field} must not contain HTML comment delimiters or control characters")
    return value


def render_decision_marker(record: DecisionRecord) -> str:
    for fname in ("id", "resolves", "finding_id", "head_sha", "ref"):
        _validate_marker_text(str(getattr(record, fname) or ""), field=fname)
    fields = [
        ("id", record.id),
        ("scope", record.scope),
        ("by", record.by),
    ]
    if record.resolves:
        fields.insert(2, ("resolves", record.resolves))
    if record.finding_id:
        fields.append(("finding_id", record.finding_id))
    if record.head_sha:
        fields.append(("head_sha", record.head_sha))
    if record.ref:
        fields.append(("ref", record.ref))
    payload = " ".join(f"{key}={_marker_value(value)}" for key, value in fields)
    return f"<!-- CODE_MOWER_DECISION: {payload} -->"


def render_decision_comment(record: DecisionRecord, *, note: str = "") -> str:
    _validate_marker_text(str(note or ""), field="note")
    marker = render_decision_marker(record)
    visible_note = _compact(note, 1_000)
    target = record.finding_id or record.resolves
    visible = (
        f"Code Mower decision `{record.id}` records `{record.by}` resolution for "
        f"`{target}`"
    )
    if record.ref:
        visible += f" ({record.ref})"
    lines = [visible + "."]
    if visible_note:
        lines.extend(["", visible_note])
    lines.extend(["", marker])
    return "\n".join(lines) + "\n"


def render_decision_comments(records: Sequence[DecisionRecord], *, note: str = "") -> str:
    if not records:
        raise ValueError("at least one decision record is required")
    if len(records) > MAX_DECISION_RENDERED:
        raise ValueError(f"at most {MAX_DECISION_RENDERED} decision records may be rendered in one comment")
    if len(records) == 1:
        return render_decision_comment(records[0], note=note)
    _validate_marker_text(str(note or ""), field="note")
    markers = [render_decision_marker(record) for record in records]
    visible_note = _compact(note, 1_000)
    first = records[0]
    shared_by = first.by if all(r.by == first.by for r in records) else ""
    shared_ref = first.ref if first.ref and all(r.ref == first.ref for r in records) else ""
    noun = "findings" if all(r.scope == "finding" for r in records) else "targets"
    header = (
        f"Code Mower decisions record `{shared_by}` resolutions for {len(records)} {noun}"
        if shared_by
        else f"Code Mower decisions record resolutions for {len(records)} {noun}"
    )
    if shared_ref:
        header += f" ({shared_ref})"
    lines = [header + ":", ""]
    for record in records:
        target = record.finding_id or record.resolves
        item = f"- `{record.id}`: `{target}`"
        if not shared_by:
            item += f" (`{record.by}`)"
        if record.ref and not shared_ref:
            item += f" ({record.ref})"
        lines.append(item)
    if visible_note:
        lines.extend(["", visible_note])
    lines.extend(["", *markers])
    return "\n".join(lines) + "\n"


def _record_from_fields(fields: Mapping[str, str]) -> DecisionRecord | None:
    decision_id = _compact(fields.get("id"))
    scope = _compact(fields.get("scope")).lower()
    resolves = _compact(fields.get("resolves"))
    by = _compact(fields.get("by")).lower()
    finding_id = _compact(fields.get("finding_id"))
    ref = _compact(fields.get("ref"))
    head_sha = _compact(fields.get("head_sha")).lower()
    if "head_sha" in fields and not _FULL_SHA_RE.fullmatch(head_sha):
        return None
    if not decision_id or (not resolves and not finding_id):
        return None
    if scope not in VALID_DECISION_SCOPES:
        return None
    if by not in VALID_DECISION_ACTORS:
        return None
    return DecisionRecord(
        id=decision_id,
        scope=scope,
        resolves=resolves,
        by=by,
        finding_id=finding_id,
        ref=ref,
        head_sha=head_sha,
    )


def parse_decision_markers(text: str) -> tuple[DecisionRecord, ...]:
    records: list[DecisionRecord] = []
    for match in DECISION_MARKER_RE.finditer(text or ""):
        try:
            parts = shlex.split(match.group(1), comments=False, posix=True)
        except ValueError:
            continue
        fields: dict[str, str] = {}
        for part in parts:
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip().lower()
            if key:
                fields[key] = value
        record = _record_from_fields(fields)
        if record is not None:
            records.append(record)
    return tuple(records)


def _login_from_comment(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    if isinstance(user, Mapping):
        login = user.get("login")
        if login:
            return _compact(login)
    author = comment.get("author")
    if isinstance(author, Mapping):
        login = author.get("login")
        if login:
            return _compact(login)
    return _compact(comment.get("user_login") or comment.get("author_login") or "")


def _comment_id_from_comment(comment: Mapping[str, Any]) -> str:
    for key in ("id", "databaseId", "database_id", "comment_id"):
        value = comment.get(key)
        if value not in (None, ""):
            return _compact(value)
    return "unknown"


def _normalized_authorities(authorities: Iterable[str] | None) -> frozenset[str]:
    if authorities is None:
        return frozenset()
    return frozenset(
        norm
        for author in authorities
        if (norm := author.strip().lower()) and norm != "todo_owner_login"
    )


def _configured_owner_login(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        candidates = [part.strip() for part in value.split(",")]
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        candidates = [str(part).strip() for part in value]
    else:
        candidates = [str(value).strip()]
    return tuple(
        candidate
        for candidate in candidates
        if candidate and candidate.lower() != "todo_owner_login"
    )


def decision_authorities_from_config(config: Mapping[str, Any]) -> tuple[str, ...]:
    authorities: list[str] = []
    owner_surface = config.get("owner_surface")
    if isinstance(owner_surface, Mapping):
        authorities.extend(_configured_owner_login(owner_surface.get("owner_login")))
    decisions_config = config.get("decisions")
    if isinstance(decisions_config, Mapping):
        raw_authorities = decisions_config.get("authorities")
        if isinstance(raw_authorities, str):
            authorities.extend(
                item.strip() for item in raw_authorities.split(",") if item.strip()
            )
        elif isinstance(raw_authorities, Sequence) and not isinstance(
            raw_authorities,
            (bytes, bytearray),
        ):
            authorities.extend(
                str(item).strip()
                for item in raw_authorities
                if str(item).strip()
            )
    return tuple(dict.fromkeys(authorities))


def decision_authorities_from_env(raw: str | None = None) -> tuple[str, ...]:
    text = (
        raw
        if raw is not None
        else (
            os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE", "").strip()
            or os.environ.get("CODE_MOWER_DECISION_AUTHORITIES", "")
        )
    )
    return tuple(item.strip() for item in text.split(",") if item.strip())


def decision_comment_is_trusted(
    comment: Mapping[str, Any],
    *,
    authorities: Iterable[str] | None = None,
) -> bool:
    allowed = _normalized_authorities(authorities)
    if not allowed:
        return False
    return _login_from_comment(comment).lower() in allowed


def collect_decision_records_from_comments(
    comments: Iterable[Mapping[str, Any]],
    *,
    trusted_only: bool = True,
    authorities: Iterable[str] | None = None,
    head_sha: str = "",
) -> tuple[DecisionRecord, ...]:
    allowed = _normalized_authorities(authorities) if trusted_only else frozenset()
    if trusted_only and not allowed:
        return ()
    target_sha = _compact(head_sha).lower()
    records: list[DecisionRecord] = []
    seen: set[tuple[str, str, str, str, str, str, str]] = set()
    for comment in comments:
        author = _login_from_comment(comment)
        if trusted_only and not decision_comment_is_trusted(
            comment,
            authorities=allowed,
        ):
            continue
        body = str(comment.get("body") or "")
        source = _compact(
            comment.get("html_url")
            or comment.get("url")
            or (f"comment:{comment.get('id')}" if comment.get("id") else "")
        )
        for record in parse_decision_markers(body):
            if target_sha and record.head_sha and record.head_sha != target_sha:
                continue
            sourced = replace(record, source=source, author=author)
            key = (
                sourced.id,
                sourced.scope,
                sourced.resolves,
                sourced.by,
                sourced.finding_id,
                sourced.ref,
                sourced.head_sha,
            )
            if key in seen:
                continue
            seen.add(key)
            records.append(sourced)
    return tuple(records)


def collect_unauthorized_decision_records_from_comments(
    comments: Iterable[Mapping[str, Any]],
    *,
    authorities: Iterable[str] | None = None,
) -> tuple[UnauthorizedDecisionMarker, ...]:
    allowed = _normalized_authorities(authorities)
    if not allowed:
        return ()
    records: list[UnauthorizedDecisionMarker] = []
    seen_ids: set[tuple[str, str]] = set()
    for comment in comments:
        if decision_comment_is_trusted(comment, authorities=allowed):
            continue
        body = str(comment.get("body") or "")
        if DECISION_MARKER_RE.search(body) is None:
            continue
        author = _login_from_comment(comment) or "unknown"
        comment_id = _comment_id_from_comment(comment)
        if comment_id != "unknown":
            key = (author.lower(), comment_id)
            if key in seen_ids:
                continue
            seen_ids.add(key)
        records.append(
            UnauthorizedDecisionMarker(
                author=author,
                comment_id=comment_id,
            )
        )
    return tuple(records)


def render_decision_registry_context(
    decisions: Sequence[DecisionRecord],
    *,
    unauthorized: Sequence[UnauthorizedDecisionMarker] = (),
) -> str:
    if not decisions and not unauthorized:
        return ""
    lines = [
        "Code Mower decision registry",
        "",
        "Recorded CODE_MOWER_DECISION markers from configured decision authorities:",
        "Coverage matching is exact. A marker covers a blocker only when "
        "`finding_id` equals the audit lane's stable finding fingerprint, "
        "or when `scope=topic` and `resolves` equals the finding title verbatim. "
        "When `head_sha` is set (not `any`), the marker applies ONLY to that exact commit SHA.",
        "",
    ]
    if decisions:
        for decision in decisions[:MAX_DECISION_RENDERED]:
            ref = decision.ref or "none"
            source = decision.source or "unknown"
            finding_id = decision.finding_id or "none"
            author = decision.author or "unknown"
            head_sha_text = decision.head_sha or "any"
            lines.append(
                "- "
                f"id={decision.id}; "
                f"scope={decision.scope}; "
                f"resolves={decision.resolves!r}; "
                f"finding_id={finding_id!r}; "
                f"by={decision.by}; "
                f"author={author}; "
                f"head_sha={head_sha_text}; "
                f"ref={ref}; "
                f"source={source}"
            )
        omitted = len(decisions) - MAX_DECISION_RENDERED
        if omitted > 0:
            lines.extend(["", f"... {omitted} additional decision marker(s) omitted."])
    else:
        lines.append("- none")
    if unauthorized:
        count = len(unauthorized)
        lines.extend(
            [
                "",
                f"Ignored {count} unauthorized CODE_MOWER_DECISION comment(s) "
                "from commenters without decision authority. Report at most one "
                "consolidated P3 finding with title `unauthorized decision marker` "
                "summarizing the listed unauthorized comment(s) (never emit one "
                "finding per marker, and never block merge on it). Marker "
                "payload text is intentionally omitted:",
            ]
        )
        for marker in unauthorized[:MAX_DECISION_RENDERED]:
            author = marker.author or "unknown"
            comment_id = marker.comment_id or "unknown"
            lines.append(
                "- "
                f"author={author}; "
                f"comment_id={comment_id}"
            )
        omitted = len(unauthorized) - MAX_DECISION_RENDERED
        if omitted > 0:
            lines.extend(
                ["", f"... {omitted} additional unauthorized marker(s) omitted."]
            )
    return "\n".join(lines) + "\n"


def _normalized_lane(value: str) -> str:
    return _normalized_identifier(value).replace("_", "-")


def render_audit_findings_marker(
    *,
    lane: str,
    findings: Sequence[Mapping[str, Any]],
    complete: bool,
) -> str:
    lane_text = _normalized_lane(lane)
    entries: list[dict[str, Any]] = []
    for finding in findings:
        severity = _compact(finding.get("severity")).upper()
        title = _compact(finding.get("title"), 1_000)
        file_path = _compact(finding.get("file"), 1_000)
        if severity not in {"P0", "P1", "P2", "P3"}:
            continue
        finding_id = stable_finding_id(lane_text, title, file_path)
        if not finding_id:
            continue
        entry: dict[str, Any] = {
            "severity": severity,
            "title": title,
            "file": file_path,
            "finding_id": finding_id,
        }
        line = finding.get("line")
        if isinstance(line, int) and not isinstance(line, bool) and line >= 1:
            entry["line"] = line
        entries.append(entry)

    _sev_rank = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    entries.sort(key=lambda item: _sev_rank.get(item["severity"], 4))
    payload = {
        "schema": AUDIT_FINDINGS_SCHEMA,
        "lane": lane_text,
        "complete": bool(complete),
        "findings": entries,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii")
    return f"<!-- CODE_MOWER_AUDIT_FINDINGS: {encoded} -->"


def _decode_audit_findings_payload(raw_payload: str) -> Mapping[str, Any] | None:
    token = "".join(str(raw_payload or "").split())
    if not token or not re.fullmatch(r"[A-Za-z0-9_\-=]+", token):
        return None
    token += "=" * (-len(token) % 4)
    try:
        decoded = base64.urlsafe_b64decode(token.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
    except (
        binascii.Error,
        json.JSONDecodeError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
    ):
        return None
    return payload if isinstance(payload, Mapping) else None


def _decode_json_object_no_dupes(raw_json: str) -> Mapping[str, Any] | None:
    def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(res := dict(pairs)) != len(pairs):
            raise ValueError("duplicate JSON key")
        return res

    try:
        payload = json.loads(raw_json, object_pairs_hook=_pairs)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _delta_envelope_info(raw_token: Any, *, lane: str, verdict: str, head_sha: str = "") -> tuple[set[str], set[str]] | None:
    try:
        token, digest = raw_token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        env = _decode_json_object_no_dupes(raw.decode("utf-8"))
    except (AttributeError, binascii.Error, ValueError, UnicodeError):
        return None
    if not isinstance(raw_token, str) or hashlib.sha256(raw).hexdigest() != digest or not isinstance(env, Mapping) or env.get("findings_complete") is not True or _normalized_lane(str(env.get("lane") or "")) != lane or env.get("verdict") != verdict or (head_sha and str(env.get("head_sha") or "").lower() != head_sha.lower()) or not isinstance(fids := env.get("finding_ids"), list) or not all(isinstance(x, str) for x in fids) or len(set(fids)) != len(fids) or not isinstance(bsevs := env.get("blocker_severities"), list) or not all(isinstance(s, str) and s in {"P0", "P1", "P2", "P3"} for s in bsevs) or not {"P0", "P1"}.issubset(bsevs) or len(set(bsevs)) != len(bsevs):
        return None
    return set(fids), set(bsevs)


def _extract_publication_audit_findings(raw_payload: str, *, expected_lane: str) -> tuple[AuditFinding, ...]:
    payload = _decode_json_object_no_dupes(raw_payload)
    if payload is None or payload.get("schema") != AUDIT_PUBLICATION_SCHEMA or payload.get("verdict") != "BLOCKED" or not (lane := _normalized_lane(str(payload.get("lane") or ""))) or (expected_lane and lane != expected_lane) or not isinstance(raw_findings := payload.get("findings"), list) or (payload.get("findings_truncated") is not False and "delta_envelope" not in payload) or ("findings_truncated" in payload and (not isinstance(payload["findings_truncated"], bool) or payload["findings_truncated"])) or ("findings_total" in payload and (isinstance(payload["findings_total"], bool) or not isinstance(payload["findings_total"], int) or payload["findings_total"] != len(raw_findings))) or ((p_sha := str(payload.get("head_sha_start") or "").strip().lower()) and (p_end := str(payload.get("head_sha_end") or "").strip().lower()) and p_end != p_sha):
        return ()
    env_info = _delta_envelope_info(payload["delta_envelope"], lane=lane, verdict="BLOCKED", head_sha=p_sha) if "delta_envelope" in payload else None
    if "delta_envelope" in payload and env_info is None:
        return ()
    env_fids, env_blockers = env_info if env_info is not None else (None, None)
    findings, seen = [], set()
    for raw in raw_findings:
        if not isinstance(raw, Mapping):
            return ()
        sev, title, fpath, fid, line = _compact(raw.get("severity")).upper(), _compact(raw.get("title"), 1_000), _compact(raw.get("file"), 1_000), _compact(raw.get("finding_id"), 1_000), raw.get("line")
        is_blocker = (sev in {"P0", "P1"} or sev in env_blockers or fid in env_fids) if env_info is not None else (sev in {"P0", "P1", "P2"})
        if sev not in {"P0", "P1", "P2", "P3"} or not title or not fpath or not fid or fid in seen or (line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0)) or (env_info is not None and (sev in {"P0", "P1"} or sev in env_blockers) and fid not in env_fids) or (not (AUDIT_PUBLICATION_STABLE_ID_RE.fullmatch(fid) is not None and fid.split(":", 1)[0] == lane) and (is_blocker or AUDIT_PUBLICATION_DISPLAY_ID_RE.fullmatch(fid) is None)):
            return ()
        seen.add(fid)
        findings.append(AuditFinding(severity=sev, title=title, location=f"{fpath}:{line}" if isinstance(line, int) and line >= 1 else fpath, detail="", lane=lane, finding_id=fid, title_is_sanitized=True, blocking=is_blocker, head_sha=p_sha if _FULL_SHA_RE.fullmatch(p_sha) else ""))
    return () if env_fids is not None and not env_fids.issubset(seen) else tuple(findings)


def extract_audit_findings(body: str, *, lane: str = "") -> tuple[AuditFinding, ...]:
    """Extract machine-readable findings from a structured audit marker only."""
    text = body or ""
    marker_matches, pub_matches = list(AUDIT_FINDINGS_MARKER_RE.finditer(text)), list(AUDIT_PUBLICATION_MARKER_RE.finditer(text))
    if len(marker_matches) + len(pub_matches) != 1:
        return ()
    if pub_matches:
        return _extract_publication_audit_findings(pub_matches[0].group(1), expected_lane=_normalized_lane(lane))

    payload = _decode_audit_findings_payload(marker_matches[0].group(1))
    if payload is None:
        return ()
    if payload.get("schema") != AUDIT_FINDINGS_SCHEMA:
        return ()
    if payload.get("complete") is not True:
        return ()

    marker_lane = _normalized_lane(str(payload.get("lane") or ""))
    expected_lane = _normalized_lane(lane)
    if not marker_lane or (expected_lane and marker_lane != expected_lane):
        return ()

    raw_findings = payload.get("findings")
    if not isinstance(raw_findings, list):
        return ()

    head_matches = _HEAD_SHA_LINE_RE.findall(text)
    body_head_sha = head_matches[0].lower() if len(set(m.lower() for m in head_matches)) == 1 else ""
    findings: list[AuditFinding] = []
    for raw_finding in raw_findings:
        if not isinstance(raw_finding, Mapping):
            return ()
        severity = _compact(raw_finding.get("severity")).upper()
        title = _compact(raw_finding.get("title"), 1_000)
        file_path = _compact(raw_finding.get("file"), 1_000)
        finding_id = _compact(raw_finding.get("finding_id"), 1_000)
        expected_finding_id = stable_finding_id(marker_lane, title, file_path)
        if (
            severity not in {"P0", "P1", "P2", "P3"}
            or not title
            or not file_path
            or not expected_finding_id
            or finding_id != expected_finding_id
        ):
            return ()
        line = raw_finding.get("line")
        location = file_path
        if line is not None:
            if isinstance(line, bool) or not isinstance(line, int) or line < 1:
                return ()
            location = f"{file_path}:{line}"
        findings.append(
            AuditFinding(
                severity=severity,
                title=title,
                location=location,
                detail="",
                lane=marker_lane,
                finding_id=finding_id,
                head_sha=body_head_sha,
            )
        )
    return tuple(findings)


def _normalized_match_text(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def _normalized_identifier(text: str) -> str:
    return _compact(text).strip("`[]").casefold()


def stable_finding_id(lane: str, title: str, primary_file_path: str) -> str:
    lane_text = _normalized_identifier(lane).replace("_", "-")
    normalized_title = _normalized_match_text(title)
    file_path = _compact(primary_file_path)
    if not lane_text or not normalized_title or not file_path:
        return ""
    payload = "\0".join((lane_text, normalized_title, file_path))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{lane_text}:{digest[:FINDING_ID_DIGEST_CHARS]}"


def primary_file_path_from_location(location: str) -> str:
    text = _compact(location)
    match = re.match(r"^(?P<path>.+?):\d+(?::\d+)?$", text)
    if not match:
        return text
    return match.group("path")


def decision_matches_finding(decision: DecisionRecord, finding: AuditFinding) -> bool:
    if decision.head_sha:
        d_sha = decision.head_sha.strip().lower()
        if not _FULL_SHA_RE.fullmatch(d_sha) or not finding.head_sha or finding.head_sha.strip().lower() != d_sha:
            return False
    if decision.finding_id and decision.finding_id == finding.stable_finding_id:
        return True
    if finding.title_is_sanitized:
        return False
    return bool(decision.scope == "topic" and decision.resolves == finding.title)


def decision_for_finding(
    finding: AuditFinding,
    decisions: Sequence[DecisionRecord],
) -> DecisionRecord | None:
    for decision in decisions:
        if decision.scope not in VALID_DECISION_SCOPES:
            continue
        if decision_matches_finding(decision, finding):
            return decision
    return None


def audit_blockers_are_decision_covered(
    body: str,
    decisions: Sequence[DecisionRecord],
    *,
    lane: str = "",
) -> bool:
    blockers = [
        finding
        for finding in extract_audit_findings(body, lane=lane)
        if finding.blocker
    ]
    if not blockers:
        return False
    if not decisions:
        return False
    return all(decision_for_finding(finding, decisions) is not None for finding in blockers)


def decision_covered_blocker_ids(
    body: str,
    decisions: Sequence[DecisionRecord],
    *,
    lane: str = "",
) -> tuple[str, ...]:
    ids: list[str] = []
    for finding in extract_audit_findings(body, lane=lane):
        if not finding.blocker:
            continue
        decision = decision_for_finding(finding, decisions)
        if decision is not None:
            ids.append(decision.id)
    return tuple(dict.fromkeys(ids))


def _github_request(
    method: str,
    path: str,
    *,
    token: str,
    body: Mapping[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("utf-8")
        return json.loads(text) if text else None


def _validate_comment_url(posted: Any) -> str:
    if not isinstance(posted, Mapping) or not isinstance(raw_url := posted.get("html_url"), str) or not (html_url := raw_url.strip()):
        raise RuntimeError("GitHub API response omitted comment html_url")
    try:
        parsed_url = urllib.parse.urlsplit(html_url)
    except ValueError as exc:
        raise RuntimeError(f"GitHub API returned malformed comment html_url: {exc}") from exc
    if parsed_url.scheme != "https" or parsed_url.netloc.lower() != "github.com" or not parsed_url.path.startswith("/"):
        raise RuntimeError(f"GitHub API returned non-github.com comment html_url: {html_url!r}")
    return html_url


def _post_issue_comment(repo: str, issue_number: int, body: str, *, token: str = "") -> str:
    if token:
        posted = _github_request(
            "POST",
            f"/repos/{repo}/issues/{issue_number}/comments",
            token=token,
            body={"body": body},
        )
        return _validate_comment_url(posted)
    proc = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "POST", f"repos/{repo}/issues/{issue_number}/comments", "--input", "-"],
        input=json.dumps({"body": body}),
        check=False,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api exited {proc.returncode}")
    try:
        posted = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc
    return _validate_comment_url(posted)


def _load_decide_wait() -> Any:
    try:
        if __package__:
            from . import decide_wait as mod
        else:
            from code_mower import decide_wait as mod
        return mod
    except ImportError as exc:
        raise RuntimeError("--wait requires the installed code-mower package") from exc


def _validate_head_sha(raw: str) -> str:
    if not _FULL_SHA_RE.fullmatch(sha := _compact(raw).lower()):
        raise ValueError("--head-sha must be a 40-character hexadecimal commit SHA")
    return sha


def _waive_finding_slug(waive_id: str) -> str:
    """Keep the digest visible even when the lane name is long."""

    def token(value: str, limit: int) -> str:
        text = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")[:limit].rstrip("-")
        return text if re.search(r"[A-Za-z0-9]", text) else ""

    lane, separator, tail = waive_id.rpartition(":")
    if not separator:
        return token(waive_id, 32) or "finding"
    prefix = token(lane, 20) or "finding"
    digest = token(tail, 8)
    return f"{prefix}-{digest}" if digest else prefix


def _waive_decision_ids(waive_ids: Sequence[str], *, issue_number: int = 0) -> tuple[str, ...]:
    prefix = f"D-WAIVE-{issue_number}-" if issue_number else "D-WAIVE-"
    used: set[str] = set()
    ids: list[str] = []
    for waive_id in waive_ids:
        base = f"{prefix}{_waive_finding_slug(waive_id)}"
        candidate = base
        suffix = 2
        while candidate.lower() in used:
            candidate = f"{base}-{suffix}"
            suffix += 1
        used.add(candidate.lower())
        ids.append(candidate)
    return tuple(ids)


def _validate_repo_slug(raw: str) -> str:
    if not _REPO_SLUG_RE.fullmatch(slug := _compact(raw)) or any(p in {".", ".."} or ".." in p for p in slug.split("/", 1)):
        raise ValueError(f"invalid repository slug {raw!r}; expected owner/repo")
    return slug


def _detect_repo_slug() -> str:
    env_slug, git_slug = "", ""
    if raw_env := os.environ.get("GITHUB_REPOSITORY", "").strip():
        try:
            env_slug = _validate_repo_slug(raw_env)
        except ValueError:
            env_slug = ""
    try:
        proc = subprocess.run(["git", "remote", "get-url", "origin"], check=False, text=True, capture_output=True, timeout=5)
        match = _REMOTE_REPO_RE.fullmatch(proc.stdout.strip()) if proc.returncode == 0 else None
        git_slug = _validate_repo_slug(match.group("slug")) if match else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        git_slug = ""
    if env_slug and git_slug and env_slug.lower() != git_slug.lower():
        return ""
    return git_slug or env_slug


def _fetch_pr_head_sha(repo: str, pr_number: int, *, token: str = "") -> str:
    if token:
        pr_obj = _github_request("GET", f"/repos/{repo}/pulls/{pr_number}", token=token)
        head = pr_obj.get("head") if isinstance(pr_obj, Mapping) else None
        return _validate_head_sha(str(head.get("sha") if isinstance(head, Mapping) else ""))
    proc = subprocess.run(["gh", "api", "--hostname", "github.com", f"repos/{repo}/pulls/{pr_number}", "--jq", ".head.sha"], check=False, text=True, capture_output=True, timeout=20)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh api exited {proc.returncode}")
    return _validate_head_sha(proc.stdout.strip())


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="code-mower decide",
        description="Render or post a Code Mower decision marker comment.",
    )
    parser.add_argument("--id", default=None, help="Decision id, for example ADR-007 (auto-generated for shortcuts).")
    parser.add_argument(
        "--scope",
        choices=sorted(VALID_DECISION_SCOPES),
        default=None,
        help="Whether the decision resolves a finding id/title or broader topic.",
    )
    parser.add_argument(
        "--resolves",
        default=None,
        help=(
            "Verbatim finding title or turnkey waiver target (`protected_path`, `pr_size`, "
            "or `test_integrity`, with aliases) covered by a scope=topic decision. "
            "Required unless --finding-id is set."
        ),
    )
    parser.add_argument(
        "--finding-id",
        default=None,
        help="Stable audit finding fingerprint covered by this decision.",
    )
    parser.add_argument(
        "--by",
        choices=sorted(VALID_DECISION_ACTORS),
        default="owner",
        help="Decision authority recorded in the marker.",
    )
    parser.add_argument("--ref", default="", help="ADR, issue, PR, or URL reference.")
    parser.add_argument("--note", default="", help="Optional visible context paragraph.")
    parser.add_argument("--json", action="store_true", help="Print JSON instead of Markdown.")
    parser.add_argument("--post", action="store_true", help="Post the comment to GitHub.")
    parser.add_argument("--wait", action="store_true", help="After --post on a PR, wait for code-mower/gate success on the exact head SHA.")
    parser.add_argument("--wait-timeout", type=float, default=DEFAULT_WAIT_TIMEOUT_SECONDS, help="Seconds to wait for code-mower/gate success (default: 180).")
    parser.add_argument("--wait-interval", type=float, default=DEFAULT_WAIT_INTERVAL_SECONDS, help="Seconds between code-mower/gate status polls (default: 5).")
    parser.add_argument("--dry-run", action="store_true", help="Render without posting to GitHub.")
    parser.add_argument("--approve-protected-path", action="store_true", help="Shortcut: SHA-bound owner approval for protected paths.")
    parser.add_argument(
        "--waive",
        action="append",
        default=[],
        metavar="FINDING_ID",
        help="Shortcut (repeatable): waive one or more blocking finding_ids as owner in a single comment.",
    )
    parser.add_argument("--head-sha", default="", help="Exact 40-char PR head commit SHA to bind this decision to.")
    parser.add_argument("--repo", default="", help="owner/repo for --post.")
    parser.add_argument("--pr", type=int, default=0, help="Pull request number (alias for --issue).")
    parser.add_argument("--issue", type=int, default=0, help="Issue or PR number for --post.")
    parser.add_argument(
        "--token-env",
        default="GITHUB_TOKEN",
        help="Environment variable containing a GitHub token for --post (falls back to `gh` CLI when GITHUB_TOKEN is unset).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.pr < 0 or args.issue < 0 or (args.pr and args.issue and args.pr != args.issue):
        print("error: --pr and --issue must be positive integers and must agree when both are set", file=sys.stderr)
        return 1
    if (args.dry_run and args.post) or (args.approve_protected_path and args.waive):
        print("error: conflicting flags (--dry-run/--post or --approve-protected-path/--waive)", file=sys.stderr)
        return 1
    if len(args.waive) > MAX_DECISION_RENDERED:
        print(f"error: at most {MAX_DECISION_RENDERED} --waive values may be passed in one command", file=sys.stderr)
        return 1
    for flag, val, cap in (("--wait-timeout", args.wait_timeout, MAX_WAIT_TIMEOUT_SECONDS), ("--wait-interval", args.wait_interval, MAX_WAIT_INTERVAL_SECONDS)):
        if not math.isfinite(val) or val <= 0 or val > cap:
            print(f"error: {flag} must be a finite number in (0, {int(cap)}]", file=sys.stderr)
            return 1
    if args.wait and (not args.post or args.dry_run or not args.pr or args.issue):
        print("error: --wait requires --post and --pr (and cannot be combined with --dry-run or --issue)", file=sys.stderr)
        return 1
    issue_number, token = args.pr or args.issue, os.environ.get(args.token_env, "").strip()
    missing_custom_token = not token and args.token_env != "GITHUB_TOKEN"
    if args.post and missing_custom_token:
        print(f"error: {args.token_env} is required with --post", file=sys.stderr)
        return 1
    try:
        head_sha = _validate_head_sha(args.head_sha) if args.head_sha else ""
        repo = _validate_repo_slug(args.repo) if args.repo else ""
        for fname, raw_val in (("--id", args.id), ("--resolves", args.resolves), ("--finding-id", args.finding_id), ("--ref", args.ref), ("--note", args.note)):
            _validate_marker_text(str(raw_val or ""), field=fname)
        for raw_waive in args.waive:
            _validate_marker_text(str(raw_waive or ""), field="--waive")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.id is not None and not _compact(args.id):
        print("error: --id must be non-empty when provided", file=sys.stderr)
        return 1
    raw_ref, raw_resolves = _compact(args.ref), _compact(args.resolves)
    if _FULL_SHA_RE.fullmatch(raw_ref.lower()) and head_sha and head_sha != raw_ref.lower():
        print("error: --head-sha and --ref must match when both are 40-character SHAs", file=sys.stderr)
        return 1
    topic_waiver = _TOPIC_WAIVER_TARGETS.get(raw_resolves.lower())
    records: tuple[DecisionRecord, ...]
    if args.approve_protected_path or (not args.waive and args.id is None and topic_waiver is not None):
        if _FULL_SHA_RE.fullmatch(raw_ref.lower()):
            head_sha = raw_ref.lower()
        if args.approve_protected_path:
            canonical_target, id_prefix, label = "protected_path", "D-PROT", "--approve-protected-path"
            bad_resolves = bool(raw_resolves and raw_resolves.lower() not in _PROTECTED_PATH_TARGETS)
        else:
            assert topic_waiver is not None
            canonical_target, id_prefix = topic_waiver
            label, bad_resolves = f"--resolves {canonical_target}", False
        if bad_resolves or args.finding_id or (args.scope is not None and args.scope != "topic") or args.by != "owner":
            print(f"error: {label} requires scope=topic, resolves={canonical_target}, by=owner, and no --finding-id", file=sys.stderr)
            return 1
        if not head_sha:
            if missing_custom_token:
                print(f"error: {args.token_env} is required to resolve PR head SHA", file=sys.stderr)
                return 1
            repo = repo or _detect_repo_slug()
            if not issue_number or not repo:
                print(f"error: {label} requires --head-sha <40-hex> or a resolvable --pr and --repo", file=sys.stderr)
                return 1
            try:
                head_sha = _fetch_pr_head_sha(repo, issue_number, token=token)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, urllib.error.URLError) as exc:
                print(f"error: failed to resolve PR head SHA for {label}: {exc}", file=sys.stderr)
                return 1
        decision_id = _compact(args.id) or (f"{id_prefix}-{issue_number}-{head_sha[:7]}" if issue_number else f"{id_prefix}-{head_sha[:7]}")
        records = (
            DecisionRecord(id=decision_id, scope="topic", resolves=canonical_target, by="owner", finding_id="", ref=raw_ref or head_sha, head_sha=head_sha),
        )
    elif args.waive:
        waive_ids = [raw.strip() for raw in args.waive]
        if any(not _SAFE_WAIVE_ID_RE.fullmatch(wid) for wid in waive_ids) or (args.scope is not None and args.scope != "finding"):
            print("error: --waive requires safe finding_id value(s) (no whitespace, control chars, or HTML delimiters) and scope=finding", file=sys.stderr)
            return 1
        if len(waive_ids) > 1:
            if len(set(waive_ids)) != len(waive_ids):
                print("error: duplicate --waive finding_id values are not allowed", file=sys.stderr)
                return 1
            if args.id is not None or args.finding_id is not None or args.resolves is not None:
                print("error: --id, --finding-id, and --resolves cannot be combined with multiple --waive flags", file=sys.stderr)
                return 1
        elif args.finding_id and _compact(args.finding_id) != waive_ids[0]:
            print("error: --waive requires a safe finding_id (no whitespace, control chars, or HTML delimiters), scope=finding, and no conflicting --finding-id", file=sys.stderr)
            return 1
        if not head_sha and _FULL_SHA_RE.fullmatch(raw_ref.lower()):
            head_sha = raw_ref.lower()
        if not head_sha and (args.post or issue_number):
            if missing_custom_token:
                print(f"error: {args.token_env} is required to resolve PR head SHA", file=sys.stderr)
                return 1
            repo = repo or _detect_repo_slug()
            if not issue_number or not repo:
                print(
                    "error: binding --waive to the PR head requires --head-sha <40-hex> "
                    "or a resolvable --repo and --pr/--issue",
                    file=sys.stderr,
                )
                return 1
            try:
                head_sha = _fetch_pr_head_sha(repo, issue_number, token=token)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, urllib.error.URLError) as exc:
                print(f"error: failed to resolve PR head SHA for --waive: {exc}", file=sys.stderr)
                return 1
        ref = raw_ref or head_sha
        if len(waive_ids) == 1:
            waive_id = waive_ids[0]
            fid_slug = _waive_finding_slug(waive_id)
            decision_id = _compact(args.id) or (f"D-WAIVE-{issue_number}-{fid_slug}" if issue_number else f"D-WAIVE-{fid_slug}")
            records = (
                DecisionRecord(id=decision_id, scope="finding", resolves=raw_resolves, by=args.by, finding_id=waive_id, ref=ref, head_sha=head_sha),
            )
        else:
            decision_ids = _waive_decision_ids(waive_ids, issue_number=issue_number)
            records = tuple(
                DecisionRecord(id=did, scope="finding", resolves="", by=args.by, finding_id=wid, ref=ref, head_sha=head_sha)
                for did, wid in zip(decision_ids, waive_ids, strict=True)
            )
    else:
        records = (
            DecisionRecord(id=_compact(args.id), scope=args.scope or "finding", resolves=raw_resolves, by=args.by, finding_id=_compact(args.finding_id), ref=raw_ref or head_sha, head_sha=head_sha),
        )
    if any(not rec.id or (not rec.resolves and not rec.finding_id) for rec in records):
        print(
            "error: --id and either --resolves or --finding-id must be non-empty",
            file=sys.stderr,
        )
        return 1
    body = render_decision_comments(records, note=args.note)
    url, wait_head_sha, gate_status = "", "", ""
    if args.post:
        post_repo = repo or _detect_repo_slug()
        if not post_repo or not issue_number:
            print("error: --repo and --pr/--issue are required with --post", file=sys.stderr)
            return 1
        try:
            if args.wait:
                pin_sha = head_sha or (raw_ref.lower() if _FULL_SHA_RE.fullmatch(raw_ref.lower()) else "")
                url, wait_head_sha, gate_status = _load_decide_wait().run_post_wait(
                    post_repo, args.pr, pin_sha, body, token=token, timeout=args.wait_timeout, interval=args.wait_interval,
                )
            else:
                url = _post_issue_comment(post_repo, issue_number, body, token=token)
        except _GITHUB_API_ERRORS as exc:
            prefix = "error: " if args.wait else "error: failed to post decision comment: "
            print(f"{prefix}{exc}", file=sys.stderr)
            return 1
    if args.json:
        if len(records) == 1:
            payload: dict[str, Any] = {"decision": records[0].__dict__, "marker": render_decision_marker(records[0]), "body": body}
        else:
            payload = {
                "decisions": [rec.__dict__ for rec in records],
                "markers": [render_decision_marker(rec) for rec in records],
                "body": body,
            }
        if args.post:
            payload["comment_url"] = url
        if args.wait:
            payload["gate_status"] = gate_status
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if args.post:
        print(url or "posted")
        if args.wait:
            print(f"{GATE_STATUS_CONTEXT}: {gate_status} ({wait_head_sha})")
        return 0
    print(body, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
