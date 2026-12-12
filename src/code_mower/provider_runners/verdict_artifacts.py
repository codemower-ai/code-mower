"""Verdict artifact helpers shared by provider audit runners."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from ..audit_publication import strip_temp_worktree_prefix
    from ..decisions import stable_finding_id
except ImportError:
    try:
        from code_mower.audit_publication import strip_temp_worktree_prefix
        from code_mower.decisions import stable_finding_id
    except ImportError:  # pragma: no cover - direct script execution fallback
        from audit_publication import strip_temp_worktree_prefix  # type: ignore
        from decisions import stable_finding_id  # type: ignore
from .comments import AUDIT_RUN_TRAILER_RE, bind_actions_run_comment_id
from .github_pr import edit_pr_comment, post_pr_comment
from .text_schema import one_line

VERDICT_ARTIFACT_SCHEMA = "code_mower.auditVerdictArtifact.v1"
VERDICT_ARTIFACT_DIR_ENV = "CODE_MOWER_VERDICT_ARTIFACT_DIR"
VERDICT_QUARANTINE_DIR_ENV = "CODE_MOWER_VERDICT_QUARANTINE_DIR"
MAX_LOCAL_ARTIFACT_BYTES = 1024 * 1024
ARTIFACT_STAGE_HEADROOM_BYTES = 4096
MAX_ARTIFACT_FINDINGS = 50
MAX_ARTIFACT_FINDING_FILE_CHARS = 500
MAX_ARTIFACT_FINDING_TITLE_CHARS = 300
FINDING_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
AUDIT_PASS_VERDICT_VALUES = frozenset(
    {"completed", "done", "pass", "passed", "success", "succeeded"}
)
AUDIT_BLOCKED_VERDICT_VALUES = frozenset(
    {"block", "blocked", "fail", "failed", "failure"}
)
AUDIT_VERDICT_VALUES = frozenset(
    {*AUDIT_PASS_VERDICT_VALUES, *AUDIT_BLOCKED_VERDICT_VALUES, "stale", "unknown"}
)
FIXTURE_VERDICT_TEXT = frozenset({"test", "example", "placeholder", "t", "d"})
FIXTURE_VERDICT_PATHS = frozenset(
    {
        "a.py",
        "a.txt",
        "a.yml",
        "f",
        "file",
        "file.py",
        "test.py",
        "example.py",
        "placeholder.py",
    }
)
FINDING_LINE_RE = re.compile(
    r"^\s*-\s*\[P[0-3]\]\s*(?P<title>.*?)\s*(?:--|—)\s*`?"
    r"(?P<file>[^`:\s]+):(?P<line>\d+)`?",
    flags=re.MULTILINE,
)
SUMMARY_RE = re.compile(
    r"^\s*Summary:\s*(?P<body>.*?)(?:^\s*Findings:\s*|\Z)",
    flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
)


def _safe_artifact_slug(value: str) -> str:
    safe = "".join(char if char.isalnum() or char in "._-" else "-" for char in value)
    safe = safe.strip("._-")
    while "--" in safe:
        safe = safe.replace("--", "-")
    return safe or "item"


def _cache_home() -> Path:
    configured = os.environ.get("XDG_CACHE_HOME", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".cache"


def _verdict_artifact_root(*, quarantine: bool = False) -> Path:
    if quarantine:
        configured = os.environ.get(VERDICT_QUARANTINE_DIR_ENV, "").strip()
        if configured:
            return Path(configured).expanduser()
        configured_artifacts = os.environ.get(VERDICT_ARTIFACT_DIR_ENV, "").strip()
        if configured_artifacts:
            artifact_root = Path(configured_artifacts).expanduser()
            return artifact_root.parent / "quarantine" / artifact_root.name
        return _cache_home() / "code-mower-audits" / "quarantine" / "verdicts"
    configured = os.environ.get(VERDICT_ARTIFACT_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return _cache_home() / "code-mower-audits" / "verdicts"


def _normalized_fixture_token(value: Any) -> str:
    text = str(value or "").strip().strip("`'\"").lower()
    text = re.sub(r"\s+", " ", text)
    return text.rstrip(".:;")


def _is_fixture_text(value: Any) -> bool:
    return _normalized_fixture_token(value) in FIXTURE_VERDICT_TEXT


def _is_fixture_path(value: Any) -> bool:
    path = str(value or "").strip().strip("`'\"").replace("\\", "/").lower()
    while path.startswith("./"):
        path = path[2:]
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path in FIXTURE_VERDICT_PATHS


def _summary_first_line(comment_body: str) -> str:
    match = SUMMARY_RE.search(comment_body)
    if not match:
        return ""
    for line in match.group("body").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def fixture_verdict_comment_reason(comment_body: str) -> str | None:
    """Return a reason when a rendered audit comment is clearly test output."""

    summary = _summary_first_line(comment_body)
    if not _is_fixture_text(summary):
        return None
    findings = list(FINDING_LINE_RE.finditer(comment_body))
    if not findings:
        return None
    fixture_findings = [
        match
        for match in findings
        if _is_fixture_text(match.group("title")) and _is_fixture_path(match.group("file"))
    ]
    if len(fixture_findings) != len(findings):
        return None
    return "fixture-shaped audit verdict comment"


def is_fixture_verdict_comment(comment_body: str) -> bool:
    return fixture_verdict_comment_reason(comment_body) is not None


def is_fixture_verdict_artifact(payload: dict[str, Any]) -> bool:
    if payload.get("schema") != VERDICT_ARTIFACT_SCHEMA:
        return False
    if payload.get("quarantined") is True:
        return True
    comment_body = str(payload.get("comment_body") or "")
    return is_fixture_verdict_comment(comment_body)


def is_fixture_structured_verdict(
    summary: Any,
    findings: Any,
) -> bool:
    if not _is_fixture_text(summary) or not isinstance(findings, list) or not findings:
        return False
    for finding in findings:
        if not isinstance(finding, dict):
            return False
        if not _is_fixture_text(finding.get("title")):
            return False
        if not _is_fixture_path(finding.get("file")):
            return False
    return True


def audit_runtime_quarantine_reason(
    *,
    comment_body: str,
    fixture_reason: str | None = None,
) -> str | None:
    reasons: list[str] = []
    if os.environ.get("PYTEST_CURRENT_TEST"):
        reasons.append("PYTEST_CURRENT_TEST is set")
    if fixture_reason:
        reasons.append(fixture_reason)
    return "; ".join(reasons) if reasons else None


def _artifact_text(payload: dict[str, Any], key: str, *, required: bool = False) -> str:
    if key not in payload:
        if required:
            raise ValueError(f"verdict artifact missing {key}")
        return ""
    value = payload.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"verdict artifact field {key} must be a string")
    if required and not value.strip():
        raise ValueError(f"verdict artifact field {key} must not be empty")
    return value


def _artifact_pr_number(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("verdict artifact field pr_number must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("verdict artifact field pr_number must be an integer") from exc
    if parsed <= 0:
        raise ValueError("verdict artifact field pr_number must be positive")
    return parsed


def validate_audit_verdict_artifact_payload(payload: Any) -> dict[str, Any]:
    """Validate the local provider verdict artifact contract.

    Unknown additive fields are allowed so older and newer beta artifacts remain
    readable. Required fields still get type checks before repost/export code
    turns them into GitHub comments or cloud metadata.
    """

    if not isinstance(payload, dict):
        raise ValueError("verdict artifact must contain a JSON object")
    if payload.get("schema") != VERDICT_ARTIFACT_SCHEMA:
        raise ValueError(
            f"unsupported verdict artifact schema: {payload.get('schema')!r}"
        )
    _artifact_text(payload, "repo", required=True)
    _artifact_pr_number(payload.get("pr_number"))
    verdict = _artifact_text(payload, "verdict", required=True).strip().lower()
    if verdict not in AUDIT_VERDICT_VALUES:
        allowed = ", ".join(sorted(AUDIT_VERDICT_VALUES))
        raise ValueError(f"verdict artifact field verdict must be one of {allowed}")
    _artifact_text(payload, "comment_body", required=True)
    for key in (
        "lane_id",
        "head_sha_start",
        "head_sha_end",
        "trailer",
        "created_at",
        "posted_comment_url",
        "quarantine_reason",
    ):
        _artifact_text(payload, key)
    if "quarantined" in payload and not isinstance(payload.get("quarantined"), bool):
        raise ValueError("verdict artifact field quarantined must be a boolean")
    if "duration_seconds" in payload:
        duration = payload.get("duration_seconds")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("verdict artifact field duration_seconds must be numeric")
        if not math.isfinite(float(duration)) or float(duration) < 0:
            raise ValueError(
                "verdict artifact field duration_seconds must be finite and non-negative"
            )
    if "findings" in payload and payload.get("findings") is not None:
        raw_findings = payload.get("findings")
        if not isinstance(raw_findings, list) or any(
            not isinstance(item, dict) for item in raw_findings
        ):
            raise ValueError("verdict artifact field findings must be a list of objects")
    if "findings_total" in payload and payload.get("findings_total") is not None:
        findings_total = payload.get("findings_total")
        if isinstance(findings_total, bool) or not isinstance(findings_total, int) or findings_total < 0:
            raise ValueError("verdict artifact field findings_total must be a non-negative integer")
    if "findings_truncated" in payload and payload.get("findings_truncated") is not None:
        if not isinstance(payload.get("findings_truncated"), bool):
            raise ValueError("verdict artifact field findings_truncated must be a boolean")
    return payload


def collect_path_roots(*paths: Path | None) -> tuple[str, ...]:
    """Collect deduplicated POSIX root strings (unresolved and resolved), longest first."""
    roots: set[str] = set()
    for candidate in paths:
        if candidate is None:
            continue
        variants = [str(candidate)]
        try:
            variants.append(str(candidate.resolve()))
        except OSError:
            pass
        for raw in variants:
            normalized = raw.replace("\\", "/").rstrip("/")
            if normalized:
                roots.add(normalized)
    return tuple(sorted(roots, key=len, reverse=True))


def normalize_finding_file_path(raw_file: Any, *, roots: Sequence[str] = ()) -> str:
    """Strip active worktree/repo root or Code Mower temp-worktree prefixes to repo-relative."""
    if not isinstance(raw_file, str):
        return ""
    text = raw_file.strip()
    if not text or any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text):
        return text
    if ".." in text.replace("\\", "/").split("/"):
        return text
    candidates = [text[len(p) :] for r in roots for p in (str(r).replace("\\", "/").rstrip("/") + "/",) if text.startswith(p)]
    stripped = strip_temp_worktree_prefix(text)
    if stripped != text:
        candidates.append(stripped)
    for rel in candidates:
        while rel.startswith("./"):
            rel = rel[2:]
        if rel and not rel.startswith("/") and ".." not in rel.split("/"):
            return rel
    return text


def normalize_structured_finding(
    item: Mapping[str, Any], *, lane: str, roots: Sequence[str] = (),
    title_max: int = MAX_ARTIFACT_FINDING_TITLE_CHARS, file_max: int = MAX_ARTIFACT_FINDING_FILE_CHARS,
) -> dict[str, Any]:
    raw_file = item.get("file")
    normalized_file = normalize_finding_file_path(raw_file, roots=roots)
    title_text = one_line(str(item.get("title") or ""), title_max)
    file_text = one_line(normalized_file, file_max)
    finding_id = item.get("finding_id")
    if not finding_id or normalized_file != str(raw_file or ""):
        finding_id = stable_finding_id(lane, title_text, file_text) or finding_id
    return {**item, "file": normalized_file, "finding_id": finding_id}


def write_audit_verdict_artifact(
    *,
    lane_id: str,
    repo: str,
    pr_number: int,
    head_sha_start: str,
    head_sha_end: str,
    verdict: str,
    trailer: str,
    comment_body: str,
    quarantine_reason: str | None = None,
    duration_seconds: float | None = None,
    findings: Sequence[Mapping[str, Any]] | None = None,
    base_sha: str | None = None,
    policy_digest: str | None = None,
) -> Path | None:
    """Persist the rendered audit comment before posting to GitHub."""

    root = _verdict_artifact_root(quarantine=bool(quarantine_reason))
    repo_slug = _safe_artifact_slug(repo.replace("/", "__"))
    head_slug = _safe_artifact_slug(head_sha_start[:16] or "unknown-head")
    lane_slug = _safe_artifact_slug(lane_id)
    now = datetime.now(timezone.utc)
    timestamp = now.strftime("%Y%m%dT%H%M%SZ")
    filename = f"{timestamp}-{lane_slug}-{_safe_artifact_slug(verdict.lower())}.json"
    path = root / repo_slug / f"pr-{pr_number}" / head_slug / filename
    payload = {
        "schema": VERDICT_ARTIFACT_SCHEMA,
        "lane_id": lane_id,
        "repo": repo,
        "pr_number": pr_number,
        "head_sha_start": head_sha_start,
        "head_sha_end": head_sha_end,
        "verdict": verdict,
        "trailer": trailer,
        "comment_body": comment_body,
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "posted_comment_url": None,
    }
    if isinstance(base_sha, str) and re.fullmatch(r"[0-9a-f]{40}", base_sha):
        payload["base_sha"] = base_sha
    if isinstance(policy_digest, str) and re.fullmatch(r"[0-9a-f]{64}", policy_digest):
        payload["policy_digest"] = policy_digest
    if duration_seconds is not None:
        duration_value = float(duration_seconds)
        if math.isfinite(duration_value) and duration_value >= 0:
            payload["duration_seconds"] = round(duration_value, 3)
    if quarantine_reason:
        payload["quarantined"] = True
        payload["quarantine_reason"] = quarantine_reason
    if findings is not None:
        lane_for_id = lane_id[:-len("-audit")] if lane_id.endswith("-audit") else lane_id
        raw_count = 0
        mapping_items: list[tuple[int, Mapping[str, Any]]] = []
        for idx, item in enumerate(findings, start=1):
            raw_count += 1
            if isinstance(item, Mapping):
                mapping_items.append((idx, item))
        valid_mapping_count = len(mapping_items)
        # Stably sort P0 < P1 < P2 < P3 < unknown before capping so higher-severity
        # findings are preserved when artifacts are truncated by count or byte budget.
        mapping_items.sort(
            key=lambda pair: FINDING_SEVERITY_RANK.get(
                str(pair[1].get("severity") or "").strip().upper(), 4
            )
        )
        truncated = valid_mapping_count > MAX_ARTIFACT_FINDINGS
        normalized_findings: list[dict[str, Any]] = []
        for idx, item in mapping_items[:MAX_ARTIFACT_FINDINGS]:
            title_text = str(item.get("title") or "")
            raw_file_text = str(item.get("file") or "")
            file_text = normalize_finding_file_path(raw_file_text)
            raw_id = item.get("finding_id")
            if isinstance(raw_id, str) and raw_id.strip() and file_text == raw_file_text:
                finding_id = raw_id.strip()
            else:
                finding_id = (
                    stable_finding_id(
                        lane_for_id,
                        one_line(title_text, MAX_ARTIFACT_FINDING_TITLE_CHARS),
                        one_line(file_text, MAX_ARTIFACT_FINDING_FILE_CHARS),
                    )
                    or (raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else "")
                    or f"F{idx}"
                )
            bounded_file = " ".join(file_text.split())[:MAX_ARTIFACT_FINDING_FILE_CHARS]
            bounded_title = " ".join(title_text.split())[:MAX_ARTIFACT_FINDING_TITLE_CHARS]
            entry: dict[str, Any] = {
                "finding_id": finding_id,
                "severity": str(item.get("severity") or ""),
                "file": bounded_file,
                "line": int(item.get("line")) if isinstance(item.get("line"), int) and not isinstance(item.get("line"), bool) else 0,
                "title": bounded_title,
            }
            normalized_findings.append(entry)
        if normalized_findings or raw_count == 0:
            payload["findings"] = normalized_findings
            payload["findings_total"] = valid_mapping_count
            payload["findings_truncated"] = truncated

    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    size_budget = MAX_LOCAL_ARTIFACT_BYTES - ARTIFACT_STAGE_HEADROOM_BYTES
    if "findings" in payload and len(serialized.encode("utf-8")) > size_budget:
        kept = list(payload["findings"])
        while kept and len(serialized.encode("utf-8")) > size_budget:
            kept.pop()
            if kept:
                payload["findings"] = kept
                payload["findings_truncated"] = True
            else:
                payload.pop("findings", None)
                payload["findings_truncated"] = True
            serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if len(serialized.encode("utf-8")) > MAX_LOCAL_ARTIFACT_BYTES:
            payload.pop("findings", None)
            payload.pop("findings_truncated", None)
            payload.pop("findings_total", None)
            serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(serialized, encoding="utf-8")
        return path
    except OSError as exc:
        print(
            f"warning: failed to write audit verdict artifact {path}: {exc}",
            file=sys.stderr,
        )
        return None


def load_audit_verdict_artifact(path: Path) -> dict[str, Any]:
    payload = json.loads(path.expanduser().read_text(encoding="utf-8"))
    return validate_audit_verdict_artifact_payload(payload)


def repost_audit_verdict_artifact(path: Path, *, token: str) -> dict[str, Any]:
    artifact = load_audit_verdict_artifact(path)
    if is_fixture_verdict_artifact(artifact):
        raise ValueError("refusing to repost quarantined or fixture-shaped verdict artifact")
    repo = str(artifact["repo"])
    body = str(artifact["comment_body"])
    if "CODE_MOWER_CONTEXT_REVIEW:" in body:
        raise ValueError("context-bound verdicts require a fresh authorized audit; offline repost is not supported")
    posted = post_pr_comment(
        repo,
        int(artifact["pr_number"]),
        body,
        token=token,
    )
    if not AUDIT_RUN_TRAILER_RE.search(body):
        return posted
    bound_body = bind_actions_run_comment_id(body, posted.get("id"))
    edited = edit_pr_comment(repo, posted["id"], bound_body, token=token)
    return edited if isinstance(edited, dict) else posted
