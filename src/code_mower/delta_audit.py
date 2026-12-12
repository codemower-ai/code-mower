"""Stateful delta re-auditing context for multi-round PR reviews (#1176)."""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from . import audit_publication

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
LANE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
HEAD_SHA_LINE_RE = re.compile(r"^Head SHA:\s*`([0-9a-f]{40})`\s*$", flags=re.MULTILINE)
ANY_FINDINGS_MARKER_RE = re.compile(r"<!--\s*CODE_MOWER_AUDIT_FINDINGS\b[^>]*-->", flags=re.IGNORECASE)
STRICT_FINDINGS_MARKER_RE = re.compile(r"^<!--\s*CODE_MOWER_AUDIT_FINDINGS:\s*([A-Za-z0-9_\-=]+)\s*-->$")
SOLO_POLICY_HEADER_RE = re.compile(
    r"^\s*Findings:\s*P0=\d+,\s*P1=\d+,\s*P2=\d+,\s*P3=\d+\s*"
    r"\(policy profile:\s*solo\s*(?:\u2014|--|-)\s*P0/P1 block;\s*P2/P3 advisory\)\s*$"
)
VALID_FINDINGS_SCHEMAS = frozenset({"codeMower.auditFindings.v1", "code_mower.auditFindings.v1"})
DELTA_CONVERGENCE_SCHEMA = "code_mower.deltaConvergence.v1"
VALID_VERDICTS = frozenset({"PASS", "BLOCKED"})
SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
BLOCKER_SEVERITIES = frozenset({"P0", "P1", "P2"})
DEFAULT_MAX_FINDINGS, MAX_ALLOWED_FINDINGS = 25, 100
DEFAULT_MAX_DIFF_BYTES, MAX_NAME_ONLY_BYTES, MAX_CHANGED_FILES = 60_000, 256 * 1024, 200
MAX_MARKER_TOKEN_BYTES, MAX_DECODED_PAYLOAD_BYTES = 64 * 1024, 64 * 1024
DEFAULT_GIT_TIMEOUT_SECONDS = 15.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
ROUND1_EXHAUSTIVE_REVIEW_GUIDANCE = (
    "Single-pass exhaustive review (Round 1): enumerate ALL distinct P0/P1/P2 findings "
    "in this single pass (ranked by severity P0 -> P1 -> P2, with no artificial count cap) "
    "rather than stopping after 1-2 issues and dribbling remaining defects across follow-up "
    "rounds. Keep every finding concrete and evidence-backed; do not pad with speculative nits."
)
DELTA_AUDIT_REVIEWER_GUIDANCE = (
    "1. Verify whether each prior blocking finding listed in the delta context data is resolved in the current PR.\n"
    "2. Scope your audit to the incremental delta hunk (newly changed code since the prior audited SHA) "
    "and any P0/P1/P2 regressions it introduces — including regressions caused by the delta whose best "
    "reported line is an unchanged caller or consumer line in the PR diff.\n"
    "3. Do not re-litigate unrelated pre-existing stylistic/speculative P2/P3 nits on unchanged code unaffected by the delta; "
    "on unaffected unchanged lines, still report any unresolved prior blocking finding, any newly exposed P0/P1 defect, "
    "or any finding made newly blocking by updated blocker policy or expired decision overrides."
)
DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE = (
    "1. Verify whether each prior blocking finding listed in the delta context data is resolved in the current PR.\n"
    "2. Because the incremental delta cannot be proven complete for the current comparison base "
    "(unavailable, base changed or unrecorded, history rewritten, or truncated) or prior structured findings "
    "are incomplete, audit the full PR diff rather than restricting scrutiny to a partial incremental hunk.\n"
    "3. Enumerate ALL distinct remaining or newly introduced P0/P1/P2 findings in this single pass "
    "(ranked by severity P0 -> P1 -> P2, with no artificial count cap) while keeping every finding concrete "
    "and evidence-backed."
)
_SAFE_GIT_ARGS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "diff.external=", "-c", "core.pager=cat", "-c", "protocol.file.allow=never")
_DIFF_FLAGS = ("diff", "--no-color", "--no-textconv", "--no-relative", "--no-ext-diff", "--ignore-submodules=none")


def _validate_digest(value: object, label: str = "digest") -> str:
    if not isinstance(value, str) or DIGEST_RE.fullmatch(value) is None:
        raise ValueError(f"invalid {label}: expected 64-char lowercase hex SHA-256")
    return value


def compute_policy_digest(
    *,
    policy_profile: Any = None,
    path_profile_rules: Mapping[str, str] | None = None,
    decision_context: str = "",
) -> str:
    """Return a deterministic SHA-256 digest of resolved blocker policy, path rules, and active decisions."""
    from . import policy_profiles

    resolved = (
        policy_profile
        if isinstance(policy_profile, policy_profiles.PolicyProfile)
        else policy_profiles.coerce_optional_policy_profile(policy_profile)
    )
    if resolved is not None:
        profile_payload: dict[str, Any] = {
            "name": resolved.name,
            "blocking_severities": sorted(resolved.blocking_severities),
            "advisory_severities": sorted(resolved.advisory_severities),
            "default_fail_on": resolved.default_fail_on,
            "require_independent_peers": resolved.require_independent_peers,
            "require_audit_evidence": resolved.require_audit_evidence,
        }
    else:
        profile_payload = {
            "name": "",
            "blocking_severities": sorted(BLOCKER_SEVERITIES),
            "advisory_severities": ["P3"],
            "default_fail_on": "P2",
            "require_independent_peers": 1,
            "require_audit_evidence": False,
        }
    normalized_rules = sorted(
        (str(k).strip(), str(v).strip().lower())
        for k, v in (path_profile_rules or {}).items()
    )
    canonical = json.dumps(
        {
            "policy": profile_payload,
            "path_profile_rules": normalized_rules,
            "decision_context": str(decision_context or "").strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _validate_sha(value: object, label: str = "sha") -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise ValueError(f"invalid {label}: expected 40-char lowercase hex SHA")
    return value


def _validate_lane(lane: object) -> str:
    normalized = str(lane or "").strip().lower()
    if not LANE_RE.fullmatch(normalized):
        raise ValueError("invalid lane identifier")
    return normalized


def _sanitize_inline(value: object, *, max_chars: int) -> str:
    text = _CONTROL_CHARS_RE.sub(" ", audit_publication.ANSI_ESCAPE_RE.sub(" ", str(value or "")))
    text = re.sub(r"\s+", " ", text.replace("<!--", "").replace("-->", "").replace("`", "")).strip()
    return text[: max_chars - 3].rstrip() + "..." if len(text) > max_chars else text


def _safe_fence(text: str, *, min_len: int = 3) -> str:
    return "`" * max(min_len, max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0) + 1)


@dataclass(frozen=True)
class PriorFinding:
    finding_id: str
    severity: str
    file: str
    line: int
    title: str

    def __post_init__(self) -> None:
        if self.severity not in SEVERITY_RANK:
            raise ValueError(f"invalid finding severity: {self.severity!r}")
        if type(self.line) is not int or not (0 <= self.line <= audit_publication.MAX_FINDING_LINE):
            raise ValueError(f"invalid finding line: {self.line!r}")
        if not all(isinstance(v, str) and v.strip() for v in (self.finding_id, self.file, self.title)):
            raise ValueError("finding_id, file, and title must be non-empty strings")

    @property
    def is_blocker(self) -> bool:
        return self.severity in BLOCKER_SEVERITIES


class PriorFindingsResult(NamedTuple):
    prev_head_sha: str | None
    findings: tuple[PriorFinding, ...]
    truncated: bool
    findings_available: bool = True
    prior_verdict: str | None = None


@dataclass(frozen=True)
class IncrementalDelta:
    prev_sha: str
    head_sha: str
    history_rewritten: bool
    changed_files: tuple[str, ...] = ()
    changed_files_truncated: bool = False
    diff_text: str = ""
    diff_bytes: int = 0
    truncated: bool = False

    def __post_init__(self) -> None:
        _validate_sha(self.prev_sha, "prev_sha")
        _validate_sha(self.head_sha, "head_sha")
        if type(self.diff_bytes) is not int or self.diff_bytes < 0:
            raise ValueError("diff_bytes must be a non-negative integer")


@dataclass(frozen=True)
class DeltaAuditContext:
    lane: str
    current_head_sha: str
    prev_head_sha: str | None
    prior_findings: tuple[PriorFinding, ...] = ()
    findings_truncated: bool = False
    findings_available: bool = True
    prior_verdict: str | None = None
    delta: IncrementalDelta | None = None
    prior_base_sha: str | None = None
    current_base_sha: str | None = None
    prior_policy_digest: str | None = None
    current_policy_digest: str | None = None
    same_head_retry: bool = False

    def __post_init__(self) -> None:
        _validate_lane(self.lane)
        _validate_sha(self.current_head_sha, "current_head_sha")
        if self.prev_head_sha is not None:
            _validate_sha(self.prev_head_sha, "prev_head_sha")
        if self.prior_base_sha is not None:
            _validate_sha(self.prior_base_sha, "prior_base_sha")
        if self.current_base_sha is not None:
            _validate_sha(self.current_base_sha, "current_base_sha")
        if self.prior_policy_digest is not None:
            _validate_digest(self.prior_policy_digest, "prior_policy_digest")
        if self.current_policy_digest is not None:
            _validate_digest(self.current_policy_digest, "current_policy_digest")
        if self.prior_verdict is not None and self.prior_verdict not in {"PASS", "BLOCKED"}:
            raise ValueError(f"invalid prior_verdict: {self.prior_verdict!r}")
        if self.delta is not None and (self.prev_head_sha is None or self.delta.prev_sha != self.prev_head_sha or self.delta.head_sha != self.current_head_sha):
            raise ValueError("delta SHAs must match context SHAs")


def _sanitize_findings_list(raw_items: Sequence[Any], *, max_findings: int, upstream_truncated: bool = False) -> tuple[tuple[PriorFinding, ...], bool] | None:
    parsed: list[PriorFinding] = []
    seen_ids: set[str] = set()
    synth = 1
    for item in raw_items:
        if not isinstance(item, Mapping) or not isinstance(item.get("severity"), str):
            return None
        severity = item["severity"].strip().upper()
        line = 0 if item.get("line", 0) is None else item.get("line", 0)
        if severity not in SEVERITY_RANK or type(line) is not int or not (0 <= line <= audit_publication.MAX_FINDING_LINE):
            return None
        raw_id = item.get("finding_id")
        if isinstance(raw_id, str) and raw_id not in seen_ids and audit_publication.FINDING_ID_RE.fullmatch(raw_id) and not audit_publication.contains_unsafe_finding_text(raw_id, check_high_entropy=False):
            finding_id = raw_id
        else:
            while f"F{synth}" in seen_ids:
                synth += 1
            finding_id, synth = f"F{synth}", synth + 1
        seen_ids.add(finding_id)
        parsed.append(PriorFinding(finding_id=finding_id, severity=severity, line=line, file=audit_publication.sanitize_finding_file(item.get("file")), title=audit_publication.sanitize_finding_title(item.get("title"))))
    parsed.sort(key=lambda f: (SEVERITY_RANK[f.severity], f.finding_id))
    return tuple(parsed[:max_findings]), upstream_truncated or len(parsed) > max_findings


def _decode_findings_marker_comment(body: str, *, expected_lane: str, current_head_sha: str, max_findings: int) -> tuple[PriorFindingsResult, str | None] | None:
    markers = list(ANY_FINDINGS_MARKER_RE.finditer(body))
    strict = STRICT_FINDINGS_MARKER_RE.fullmatch(markers[0].group(0)) if len(markers) == 1 else None
    if strict is None or not (1 <= len(strict.group(1)) <= MAX_MARKER_TOKEN_BYTES):
        return None
    token = strict.group(1)
    try:
        raw = base64.urlsafe_b64decode((token + "=" * (-len(token) % 4)).encode("ascii"))
        if len(raw) > MAX_DECODED_PAYLOAD_BYTES:
            return None
        payload = audit_publication.decode(raw.decode("utf-8"), MAX_DECODED_PAYLOAD_BYTES)
    except (binascii.Error, ValueError, UnicodeDecodeError, audit_publication.Refused):
        return None
    if not isinstance(payload, dict):
        return None
    schema, payload_lane = payload.get("schema"), payload.get("lane")
    if (
        not isinstance(schema, str) or schema not in VALID_FINDINGS_SCHEMAS
        or not isinstance(payload_lane, str) or payload_lane.strip().lower() != expected_lane
        or type(payload.get("complete", True)) is not bool or not isinstance(payload.get("findings"), list)
    ):
        return None
    payload_sha = payload.get("head_sha")
    if payload_sha is not None and (not isinstance(payload_sha, str) or SHA_RE.fullmatch(payload_sha) is None):
        return None
    header_shas = HEAD_SHA_LINE_RE.findall(body)
    if len(header_shas) > 1 or (payload_sha and header_shas and payload_sha != header_shas[0]):
        return None
    comment_sha = payload_sha or (header_shas[0] if header_shas else None)
    if comment_sha is None or comment_sha == current_head_sha:
        return None
    sanitized = _sanitize_findings_list(payload["findings"], max_findings=max_findings, upstream_truncated=(payload.get("complete", True) is False))
    if sanitized is None:
        return None
    up = expected_lane.upper()
    block_tr = f"<!-- {up}_AUDIT_STATE: {expected_lane}-audit-blocked -->"
    pass_tr = f"<!-- {up}_AUDIT_STATE: {expected_lane}-audit-done -->"
    requeue_tr = f"<!-- {up}_AUDIT_STATE: needs-{expected_lane}-audit -->"
    has_block_tr = body.count(block_tr) == 1 and pass_tr not in body and requeue_tr not in body
    has_pass_tr = body.count(pass_tr) == 1 and block_tr not in body and requeue_tr not in body
    has_always_blocker = any(f.severity in {"P0", "P1"} for f in sanitized[0])
    has_p2 = any(f.severity == "P2" for f in sanitized[0])
    header_matches = list(audit_publication.FINDING_COUNTS_HEADER_RE.finditer(body))
    is_solo_header = (
        len(header_matches) == 1
        and header_matches[0].start() < markers[0].start()
        and SOLO_POLICY_HEADER_RE.fullmatch(header_matches[0].group(0)) is not None
    )
    if has_always_blocker or has_block_tr or (has_p2 and not (has_pass_tr and is_solo_header)):
        verdict: str | None = "BLOCKED"
    elif has_pass_tr:
        verdict = "PASS"
    else:
        verdict = None
    raw_base = payload.get("base_sha")
    prior_base = raw_base if isinstance(raw_base, str) and SHA_RE.fullmatch(raw_base) else None
    raw_policy = payload.get("policy_digest")
    prior_policy = raw_policy if isinstance(raw_policy, str) and DIGEST_RE.fullmatch(raw_policy) else None
    return PriorFindingsResult(comment_sha, sanitized[0], sanitized[1], True, verdict), prior_base, prior_policy


def _is_same_head_findings_marker(body: str, *, expected_lane: str, current_head_sha: str) -> bool:
    markers = [STRICT_FINDINGS_MARKER_RE.match(line.strip()) for line in body.splitlines()]
    matched = [m for m in markers if m is not None]
    if len(matched) != 1:
        return False
    shas = HEAD_SHA_LINE_RE.findall(body)
    if len(shas) != 1 or shas[0] != current_head_sha:
        return False
    try:
        raw = base64.urlsafe_b64decode(matched[0].group(1).encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    return (
        isinstance(payload, dict)
        and payload.get("schema") in VALID_FINDINGS_SCHEMAS
        and isinstance(payload.get("lane"), str)
        and payload["lane"].strip().lower() == expected_lane
    )


def _extract_prior_findings_with_base(
    comments: Iterable[Mapping[str, Any]], *, lane: str, current_head_sha: str,
    max_findings: int = DEFAULT_MAX_FINDINGS, trusted_authors: Collection[str] | None = None,
) -> tuple[PriorFindingsResult, str | None, str | None, bool]:
    expected_lane, current_sha = _validate_lane(lane), _validate_sha(current_head_sha, "current_head_sha")
    if type(max_findings) is not int or not (1 <= max_findings <= MAX_ALLOWED_FINDINGS):
        raise ValueError(f"max_findings must be an int in 1..{MAX_ALLOWED_FINDINGS}")
    trusted_set = None if trusted_authors is None else frozenset(a.strip().casefold() for a in trusted_authors if isinstance(a, str) and a.strip())
    up = expected_lane.upper()
    pass_tr = f"<!-- {up}_AUDIT_STATE: {expected_lane}-audit-done -->"
    block_tr = f"<!-- {up}_AUDIT_STATE: {expected_lane}-audit-blocked -->"
    requeue_tr = f"<!-- {up}_AUDIT_STATE: needs-{expected_lane}-audit -->"
    same_head_seen = False

    for comment in reversed(list(comments)):
        if not isinstance(comment, Mapping):
            continue
        if trusted_set is not None:
            login = comment.get("user", {}).get("login") if isinstance(comment.get("user"), Mapping) else None
            if not isinstance(login, str) or login.strip().casefold() not in trusted_set:
                continue
        body = comment.get("body")
        if not isinstance(body, str) or not body:
            continue
        if audit_publication.MARKER in body:
            try:
                meta = audit_publication.metadata(body)
            except audit_publication.Refused:
                continue
            if meta.get("lane") != expected_lane:
                continue
            if meta["head_sha_start"] == current_sha:
                same_head_seen = True
                continue
            verdict = meta["verdict"]
            raw_base = meta.get("base_sha")
            prior_base = raw_base if isinstance(raw_base, str) and SHA_RE.fullmatch(raw_base) else None
            raw_policy = meta.get("policy_digest")
            prior_policy = raw_policy if isinstance(raw_policy, str) and DIGEST_RE.fullmatch(raw_policy) else None
            raw_pub = meta.get("findings")
            if not isinstance(raw_pub, list):
                return PriorFindingsResult(meta["head_sha_start"], (), False, verdict != "BLOCKED", verdict), prior_base, prior_policy, same_head_seen
            total = meta.get("findings_total")
            sanitized = _sanitize_findings_list(raw_pub, max_findings=max_findings, upstream_truncated=bool(meta.get("findings_truncated")) or (type(total) is int and total > len(raw_pub)))
            if sanitized is not None:
                return PriorFindingsResult(meta["head_sha_start"], sanitized[0], sanitized[1], True, verdict), prior_base, prior_policy, same_head_seen
            return PriorFindingsResult(meta["head_sha_start"], (), False, False, verdict), prior_base, prior_policy, same_head_seen
        has_findings_marker = (
            ANY_FINDINGS_MARKER_RE.search(body) is not None or "CODE_MOWER_AUDIT_FINDINGS" in body
        )
        if has_findings_marker:
            if _is_same_head_findings_marker(body, expected_lane=expected_lane, current_head_sha=current_sha):
                same_head_seen = True
                continue
            if (extracted := _decode_findings_marker_comment(body, expected_lane=expected_lane, current_head_sha=current_sha, max_findings=max_findings)) is not None:
                return extracted[0], extracted[1], extracted[2], same_head_seen
        if body.count(pass_tr) == 1 and block_tr not in body and requeue_tr not in body:
            header_shas = HEAD_SHA_LINE_RE.findall(body)
            if len(header_shas) == 1:
                if header_shas[0] == current_sha:
                    same_head_seen = True
                    continue
                return PriorFindingsResult(header_shas[0], (), False, not has_findings_marker, "PASS"), None, None, same_head_seen
        if body.count(block_tr) == 1 and pass_tr not in body and requeue_tr not in body:
            header_shas = HEAD_SHA_LINE_RE.findall(body)
            if len(header_shas) == 1:
                if header_shas[0] == current_sha:
                    same_head_seen = True
                    continue
                return PriorFindingsResult(header_shas[0], (), False, False, "BLOCKED"), None, None, same_head_seen
    return PriorFindingsResult(None, (), False, True, None), None, None, same_head_seen


def extract_prior_findings_from_comments(
    comments: Iterable[Mapping[str, Any]], *, lane: str, current_head_sha: str,
    max_findings: int = DEFAULT_MAX_FINDINGS, trusted_authors: Collection[str] | None = None,
) -> PriorFindingsResult:
    """Find the most recent prior-head structured audit comment for `lane`."""
    return _extract_prior_findings_with_base(
        comments, lane=lane, current_head_sha=current_head_sha,
        max_findings=max_findings, trusted_authors=trusted_authors,
    )[0]


def _trim_incomplete_utf8_tail(data: bytes) -> bytes:
    for back in range(1, min(4, len(data)) + 1):
        b = data[-back]
        if (b & 0xC0) != 0x80:
            if back < (1 if b < 0x80 else 2 if (b & 0xE0) == 0xC0 else 3 if (b & 0xF0) == 0xE0 else 4):
                return data[: len(data) - back]
            break
    return data


def _decode_utf8_bounded(data: bytes, *, max_bytes: int, truncated: bool) -> tuple[str, int, bool]:
    if truncated and data:
        data = _trim_incomplete_utf8_tail(data)
    text = data.decode("utf-8", errors="replace")
    encoded = text.encode("utf-8")
    if len(encoded) > max_bytes:
        truncated = True
        encoded = _trim_incomplete_utf8_tail(encoded[:max_bytes])
        text = encoded.decode("utf-8")
    return text, len(encoded), truncated


def _run_git_bounded(repo_path: Path, git_args: Sequence[str], *, max_bytes: int, timeout_seconds: float) -> tuple[int, bytes, bool, bool]:
    env = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
    env.update({k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMPDIR", "TMP", "TEMP") if k in os.environ})
    proc = subprocess.Popen(["git", *_SAFE_GIT_ARGS, *git_args], cwd=str(repo_path), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=(os.name == "posix"))
    chunks: list[bytes] = []
    truncated = False

    def _kill() -> None:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL) if os.name == "posix" else proc.kill()
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()

    def _reader() -> None:
        nonlocal truncated
        assert proc.stdout is not None
        remaining = max_bytes + 1
        try:
            while remaining > 0 and (chunk := proc.stdout.read(min(8192, remaining))):
                chunks.append(chunk)
                remaining -= len(chunk)
            if remaining <= 0:
                truncated = True
                _kill()
        except OSError:
            pass
        finally:
            proc.stdout.close()

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    reader.join(timeout=timeout_seconds)
    timed_out = reader.is_alive()
    if timed_out:
        _kill()
        reader.join(timeout=1.0)
    rc = -1
    for _ in range(2):
        try:
            rc = proc.wait(timeout=1.0)
            break
        except subprocess.TimeoutExpired:
            _kill()
    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        truncated, raw = True, raw[:max_bytes]
    return rc, raw, truncated, timed_out


def compute_incremental_delta(
    repo_path: Path, *, prev_sha: str, head_sha: str,
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES, timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> IncrementalDelta:
    """Compute bounded changed files and diff for ``prev_sha..head_sha``."""
    prev, head = _validate_sha(prev_sha, "prev_sha"), _validate_sha(head_sha, "head_sha")
    if type(max_diff_bytes) is not int or max_diff_bytes < 0:
        raise ValueError("max_diff_bytes must be a non-negative integer")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a finite positive number")
    repo = Path(repo_path)
    if not repo.is_dir():
        return IncrementalDelta(prev_sha=prev, head_sha=head, history_rewritten=True)
    deadline = time.monotonic() + timeout_seconds

    def _step(args: Sequence[str], max_b: int) -> tuple[int, bytes, bool, bool]:
        rem = deadline - time.monotonic()
        return (-1, b"", False, True) if rem <= 0 else _run_git_bounded(repo, args, max_bytes=max_b, timeout_seconds=rem)

    try:
        anc_rc, _, _, anc_to = _step(("merge-base", "--is-ancestor", prev, head), 0)
        if anc_to or anc_rc != 0:
            return IncrementalDelta(prev_sha=prev, head_sha=head, history_rewritten=True)
        n_rc, n_raw, n_trunc, n_to = _step((*_DIFF_FLAGS, "--name-only", "-z", f"{prev}..{head}", "--"), MAX_NAME_ONLY_BYTES)
        d_rc, d_raw, d_trunc, d_to = _step((*_DIFF_FLAGS, f"{prev}..{head}", "--"), max_diff_bytes)
    except OSError:
        return IncrementalDelta(prev_sha=prev, head_sha=head, history_rewritten=True)
    if n_to or d_to or (not n_trunc and n_rc != 0) or (not d_trunc and d_rc != 0):
        return IncrementalDelta(prev_sha=prev, head_sha=head, history_rewritten=True)
    raw_paths = [p for p in n_raw.split(b"\x00") if p]
    if n_trunc and raw_paths:
        raw_paths = raw_paths[:-1]
    diff_text, diff_bytes, diff_truncated = _decode_utf8_bounded(d_raw, max_bytes=max_diff_bytes, truncated=d_trunc)
    return IncrementalDelta(
        prev_sha=prev, head_sha=head, history_rewritten=False,
        changed_files=tuple(_sanitize_inline(p.decode("utf-8", errors="replace"), max_chars=240) for p in raw_paths[:MAX_CHANGED_FILES]),
        changed_files_truncated=n_trunc or len(raw_paths) > MAX_CHANGED_FILES,
        diff_text=diff_text, diff_bytes=diff_bytes, truncated=diff_truncated,
    )


def compute_merge_base_sha(
    repo_path: Path, *, base_ref: str, head_sha: str, timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> str | None:
    """Return the 40-char ``git merge-base <base_ref> <head_sha>`` SHA, or None on error."""
    ref = str(base_ref or "").strip()
    if not ref or ref.startswith("-") or SHA_RE.fullmatch(str(head_sha or "")) is None:
        return None
    repo = Path(repo_path)
    if not repo.is_dir():
        return None
    try:
        rc, raw, trunc, timed_out = _run_git_bounded(repo, ("merge-base", ref, head_sha), max_bytes=64, timeout_seconds=timeout_seconds)
    except OSError:
        return None
    if rc != 0 or trunc or timed_out:
        return None
    candidate = raw.decode("ascii", errors="ignore").strip().lower()
    return candidate if SHA_RE.fullmatch(candidate) else None


def build_delta_audit_context(
    comments: Iterable[Mapping[str, Any]], *, repo_path: Path, lane: str, current_head_sha: str,
    current_base_sha: str | None = None, current_policy_digest: str | None = None,
    max_findings: int = DEFAULT_MAX_FINDINGS, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS, trusted_authors: Collection[str] | None = None,
) -> DeltaAuditContext:
    """Build complete delta re-audit context from PR comments and local git repo."""
    normalized_lane, current_sha = _validate_lane(lane), _validate_sha(current_head_sha, "current_head_sha")
    validated_base = _validate_sha(current_base_sha, "current_base_sha") if current_base_sha is not None else None
    validated_policy = _validate_digest(current_policy_digest, "current_policy_digest") if current_policy_digest is not None else None
    extracted, prior_base, prior_policy, same_head_retry = _extract_prior_findings_with_base(
        comments, lane=normalized_lane, current_head_sha=current_sha,
        max_findings=max_findings, trusted_authors=trusted_authors,
    )
    if extracted.prev_head_sha is None:
        return DeltaAuditContext(
            lane=normalized_lane, current_head_sha=current_sha, prev_head_sha=None,
            current_base_sha=validated_base, current_policy_digest=validated_policy,
            same_head_retry=same_head_retry,
        )
    delta = compute_incremental_delta(repo_path, prev_sha=extracted.prev_head_sha, head_sha=current_sha, max_diff_bytes=max_diff_bytes, timeout_seconds=timeout_seconds)
    return DeltaAuditContext(
        lane=normalized_lane, current_head_sha=current_sha, prev_head_sha=extracted.prev_head_sha,
        prior_findings=extracted.findings, findings_truncated=extracted.truncated,
        findings_available=extracted.findings_available, prior_verdict=extracted.prior_verdict, delta=delta,
        prior_base_sha=prior_base, current_base_sha=validated_base,
        prior_policy_digest=prior_policy, current_policy_digest=validated_policy,
        same_head_retry=same_head_retry,
    )


def is_incremental_delta_usable(
    context: DeltaAuditContext,
    *,
    policy_context_unchanged: bool = True,
) -> bool:
    """Return True only after a prior BLOCKED round with complete findings, matching base & policy, and intact delta."""
    if not policy_context_unchanged or context.same_head_retry:
        return False
    if context.prev_head_sha is None:
        return False
    if context.prior_verdict != "BLOCKED":
        return False
    if not context.findings_available or context.findings_truncated or not context.prior_findings:
        return False
    if not context.prior_base_sha or not context.current_base_sha or context.prior_base_sha != context.current_base_sha:
        return False
    if not context.prior_policy_digest or not context.current_policy_digest or context.prior_policy_digest != context.current_policy_digest:
        return False
    delta = context.delta
    if delta is None or delta.history_rewritten or delta.truncated or delta.changed_files_truncated:
        return False
    return True


def reviewer_guidance_for_delta_context(context: DeltaAuditContext) -> str:
    """Select delta-scoped vs full-diff fallback reviewer guidance for a prior-round context."""
    return DELTA_AUDIT_REVIEWER_GUIDANCE if is_incremental_delta_usable(context) else DELTA_AUDIT_FULL_DIFF_FALLBACK_GUIDANCE


def render_delta_audit_section(context: DeltaAuditContext, *, include_guidance: bool = True) -> str:
    """Render a deterministic, prompt-injection-resistant delta re-audit section."""
    if context.prev_head_sha is None:
        return ""
    delta = context.delta
    history_note = (
        "history rewritten or prior commit unavailable locally (fallback to full PR diff)"
        if delta is not None and delta.history_rewritten
        else "linear descendant of prior audited head" if delta is not None else "incremental diff unavailable"
    )
    lines = [
        "## Prior Round Context (Delta Re-Audit)", "",
        f"- Lane: `{context.lane}`",
        f"- Prior audited head: `{context.prev_head_sha[:12]}` (current head: `{context.current_head_sha[:12]}`)",
        f"- History status: {history_note}",
    ]
    if context.prior_verdict:
        lines.insert(4, f"- Prior verdict: `{context.prior_verdict}`")
    if include_guidance:
        lines.extend(["", "### Reviewer Guidance", *reviewer_guidance_for_delta_context(context).splitlines()])
    lines.extend(["", "### Prior Findings"])
    sorted_findings = sorted(context.prior_findings, key=lambda f: (SEVERITY_RANK[f.severity], f.finding_id))
    if not context.findings_available:
        lines.append(
            f"- **Warning:** Prior audit verdict was `{context.prior_verdict or 'BLOCKED'}`, "
            "but structured findings were not available in the PR comment; inspect the full PR diff "
            "carefully rather than assuming prior blockers are resolved."
        )
    for f in sorted_findings:
        safe_file = _sanitize_inline(f.file, max_chars=audit_publication.MAX_FINDING_FILE_CHARS)
        loc = f"{safe_file}:{f.line}" if f.line > 0 else safe_file
        lines.append(f"- [{f.severity}] {_sanitize_inline(f.finding_id, max_chars=48)} — {loc} — {_sanitize_inline(f.title, max_chars=audit_publication.MAX_FINDING_TITLE_CHARS)}")
    if not sorted_findings and context.findings_available:
        lines.append("- *(Prior findings truncated; additional findings were omitted.)*" if context.findings_truncated else "- None recorded for the prior round.")
    elif context.findings_truncated:
        lines.append("- *(Prior findings truncated; additional findings were omitted.)*")
    if delta is not None:
        lines.append("")
        if delta.history_rewritten:
            lines.extend(["### Incremental Delta", "History was rewritten or prior commit is unavailable locally; review the full PR diff while verifying the prior findings checklist above."])
        else:
            span = f"{delta.prev_sha[:12]}..{delta.head_sha[:12]}"
            lines.append(f"### Incremental Changed Files ({span})")
            lines.extend([f"- {_sanitize_inline(p, max_chars=240)}" for p in delta.changed_files] or ["- *(No file changes between prior and current head.)*"])
            if delta.changed_files_truncated:
                lines.append("- *(Changed files list truncated.)*")
            if delta.diff_text:
                fence = _safe_fence(delta.diff_text)
                lines.extend(["", f"### Incremental Diff ({span})", f"{fence}diff", delta.diff_text.rstrip("\n"), fence])
            if delta.truncated:
                lines.append(f"*(Incremental diff truncated at {delta.diff_bytes} bytes; inspect the full PR diff for remaining changes.)*")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class DeltaConvergenceMetrics:
    """Privacy-safe, aggregate-only multi-round audit convergence telemetry."""

    prior_head_sha: str | None
    history_rewritten: bool
    findings_available: bool
    prior_finding_count: int | None
    current_finding_count: int
    recurring_finding_count: int | None
    resolved_finding_count: int | None
    new_finding_count: int | None
    current_verdict: str
    round_number: int | None = None
    schema: str = DELTA_CONVERGENCE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != DELTA_CONVERGENCE_SCHEMA:
            raise ValueError(f"invalid schema: expected {DELTA_CONVERGENCE_SCHEMA!r}")
        if self.prior_head_sha is not None:
            _validate_sha(self.prior_head_sha, "prior_head_sha")
        if type(self.history_rewritten) is not bool:
            raise ValueError("history_rewritten must be a bool")
        if type(self.findings_available) is not bool:
            raise ValueError("findings_available must be a bool")
        if type(self.current_finding_count) is not int or self.current_finding_count < 0:
            raise ValueError("current_finding_count must be a non-negative integer")
        if not isinstance(self.current_verdict, str) or self.current_verdict not in VALID_VERDICTS:
            raise ValueError(f"invalid current_verdict: {self.current_verdict!r}")
        if self.round_number is not None and (type(self.round_number) is not int or self.round_number <= 0):
            raise ValueError("round_number must be a positive integer")
        prior_counts = (
            self.prior_finding_count,
            self.recurring_finding_count,
            self.resolved_finding_count,
            self.new_finding_count,
        )
        if not self.findings_available:
            if any(value is not None for value in prior_counts):
                raise ValueError("prior-dependent counts must be None when findings_available is False")
        else:
            if any(type(value) is not int or value < 0 for value in prior_counts):
                raise ValueError("prior-dependent counts must be non-negative integers when findings_available is True")
            assert self.prior_finding_count is not None
            assert self.recurring_finding_count is not None
            assert self.resolved_finding_count is not None
            assert self.new_finding_count is not None
            if self.recurring_finding_count + self.resolved_finding_count != self.prior_finding_count:
                raise ValueError("recurring_finding_count + resolved_finding_count must equal prior_finding_count")
            if self.recurring_finding_count + self.new_finding_count != self.current_finding_count:
                raise ValueError("recurring_finding_count + new_finding_count must equal current_finding_count")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "prior_head_sha": self.prior_head_sha,
            "history_rewritten": self.history_rewritten,
            "findings_available": self.findings_available,
            "prior_finding_count": self.prior_finding_count,
            "current_finding_count": self.current_finding_count,
            "recurring_finding_count": self.recurring_finding_count,
            "resolved_finding_count": self.resolved_finding_count,
            "new_finding_count": self.new_finding_count,
            "current_verdict": self.current_verdict,
            "round_number": self.round_number,
        }


def compute_convergence_metrics(
    prior: DeltaAuditContext | None,
    current_finding_ids: Sequence[str],
    *,
    current_verdict: str,
    round_number: int | None = None,
) -> DeltaConvergenceMetrics:
    """Compute privacy-safe aggregate convergence counts between audit rounds."""
    if prior is not None and not isinstance(prior, DeltaAuditContext):
        raise ValueError("prior must be a DeltaAuditContext or None")
    if isinstance(current_finding_ids, (str, bytes, bytearray)) or not isinstance(current_finding_ids, Sequence):
        raise ValueError("current_finding_ids must be a sequence of non-empty strings")
    current_ids: set[str] = set()
    for raw_id in current_finding_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("current_finding_ids elements must be non-empty strings")
        current_ids.add(raw_id.strip())
    if not isinstance(current_verdict, str) or current_verdict not in VALID_VERDICTS:
        raise ValueError(f"invalid current_verdict: {current_verdict!r}")
    if round_number is not None and (type(round_number) is not int or round_number <= 0):
        raise ValueError("round_number must be a positive integer")

    if prior is None:
        prior_head_sha = None
        history_rewritten = False
        findings_available = True
        prior_ids: set[str] = set()
    else:
        prior_head_sha = prior.prev_head_sha
        history_rewritten = bool(prior.delta.history_rewritten) if prior.delta is not None else False
        findings_available = prior.findings_available and not prior.findings_truncated
        prior_ids = {f.finding_id.strip() for f in prior.prior_findings}

    if not findings_available:
        return DeltaConvergenceMetrics(
            prior_head_sha=prior_head_sha,
            history_rewritten=history_rewritten,
            findings_available=False,
            prior_finding_count=None,
            current_finding_count=len(current_ids),
            recurring_finding_count=None,
            resolved_finding_count=None,
            new_finding_count=None,
            current_verdict=current_verdict,
            round_number=round_number,
        )

    return DeltaConvergenceMetrics(
        prior_head_sha=prior_head_sha,
        history_rewritten=history_rewritten,
        findings_available=True,
        prior_finding_count=len(prior_ids),
        current_finding_count=len(current_ids),
        recurring_finding_count=len(prior_ids & current_ids),
        resolved_finding_count=len(prior_ids - current_ids),
        new_finding_count=len(current_ids - prior_ids),
        current_verdict=current_verdict,
        round_number=round_number,
    )
