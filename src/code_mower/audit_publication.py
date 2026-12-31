"""Local audit publication through a default-branch workflow.

Metadata-only by default; optionally includes a bounded, minimized finding
summary table when explicitly enabled via
`publication.include_structured_findings: true`. Full review details remain
local on the audit host; opt-in titles apply best-effort automated redaction
and minimization rather than a cryptographic guarantee.

This module is also shipped as a standalone tools helper. Keep it stdlib-only:
no PR checkout, installed package, or submitted Python participates in trust.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SCHEMA = "code_mower.auditPublication.v1"
WORKFLOW = ".github/workflows/local-audit-publication.yml"
WORKFLOW_NAME = "Code Mower Local Audit Publication"
EVENT = "code-mower-local-audit"
LABEL_EVENT = "code-mower-local-audit-published"
SOURCE_WORKFLOW = ".github/workflows/local-cli-audit.yml"
CLOUD_AUDIT_WORKFLOW = ".github/workflows/cloud-audit-ubuntu.yml"
SOURCE_WORKFLOWS = frozenset({SOURCE_WORKFLOW, CLOUD_AUDIT_WORKFLOW})
CLOUD_REVIEW_EVENT = "code-mower-cloud-review"
MAX_BYTES = 6144
MAX_METADATA_BYTES = 2048
MAX_COMMENT_BYTES = 16384
MAX_METADATA_COMMENT_BYTES = 4096
MAX_CONFIG_BYTES = 128 * 1024
MAX_EVENT_BYTES = 128 * 1024
MAX_FINDINGS = 10
MAX_FINDING_ID_CHARS = 48
MAX_FINDING_FILE_CHARS = 160
MAX_FINDING_TITLE_CHARS = 120
MAX_FINDING_LINE = 1_000_000
REDACTED_PATH = "[redacted-path]"
REDACTED_VALUE = "[redacted]"
REDACTED_TITLE = "[redacted finding title]"
LABEL_RUN_ATTEMPTS = 60
LABEL_RUN_DELAY = 2
SEAL_PREFIX = "Code Mower reviewer seal "
SEAL_PROPAGATION_RETRY_DELAYS = (1.0, 2.0, 4.0)
MAX_AGE = 24 * 60 * 60
MAX_PAGES = 10
FIELDS = frozenset(
    {
        "schema",
        "repository_id",
        "pr_number",
        "head_sha_start",
        "head_sha_end",
        "lane",
        "verdict",
        "created_at",
        "source_run_id",
        "source_run_attempt",
        "source_job_id",
    }
)
OPTIONAL_FIELDS = frozenset({"findings", "findings_total", "findings_truncated", "delta_envelope", "blocker_details_sha256", "base_ref"})
MAX_DELTA_ENVELOPE_CHARS = 1536
MAX_BLOCKER_DETAIL_CHARS = 4_000
DELTA_ENVELOPE_FIELDS = frozenset({"schema_version", "base_sha", "head_sha", "policy_digest", "lane", "blocker_severities", "finding_ids", "findings_complete", "verdict", "created_at"})
DELTA_ENVELOPE_MARKER_RE = re.compile(r"<!--\s*CODE_MOWER_DELTA_ENVELOPE:\s*([A-Za-z0-9_\-=]+\.[0-9a-f]{64})\s*-->")
DELTA_ENVELOPE_VALUE_RE = re.compile(r"^[A-Za-z0-9_\-=]+\.[0-9a-f]{64}$")
DELTA_ENVELOPE_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")
COMMENT_TRUNCATED_RE = re.compile(
    r"(?:^\[[^\n\]]*comment truncated[^\n\]]*\]$"
    r"|^\.\.\.\s+\d+\s+additional finding\(s\) omitted from the comment to stay within GitHub's comment limits\.$)",
    flags=re.IGNORECASE | re.MULTILINE,
)
FINDING_FIELDS = frozenset({"finding_id", "severity", "file", "line", "title"})
FINDING_SEVERITIES = ("P0", "P1", "P2", "P3")
FINDING_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
MARKER = "<!-- CODE_MOWER_AUDIT_PUBLICATION: "
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
RECEIPT = re.compile(r"Local audit pr=([1-9][0-9]*) comment=([1-9][0-9]*) digest=([0-9a-f]{64})")
FINDING_ID_RE = re.compile(r"^(?:F[1-9][0-9]{0,3}|[a-z][a-z0-9-]{0,19}:[0-9a-f]{6,24})$")
SAFE_RELATIVE_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
TEMP_WORKTREE_PREFIX_RE = re.compile(
    r"^(?:"
    r"/(?:private/)?var/folders/[A-Za-z0-9._+-]+/[A-Za-z0-9._+-]+/T(?:/[A-Za-z0-9._-]+)*?"
    r"|/(?:private/)?tmp(?:/[A-Za-z0-9._-]+)*?"
    r"|/var/tmp(?:/[A-Za-z0-9._-]+)*?"
    r"|(?:/[A-Za-z0-9._-]+)+?/_temp(?:/[A-Za-z0-9._-]+)*?"
    r")/(?:codex|claude|antigravity(?:-cli)?|code-mower)-audit-[A-Za-z0-9_-]+/wt/"
)
SUPPORTED_LANES = ("claude", "codex", "antigravity_cli")
_LANE_DISPLAY_TITLES = {
    "claude": "Claude",
    "codex": "Codex",
    "antigravity_cli": "Antigravity CLI",
}


def _lane_title(lane):
    return _LANE_DISPLAY_TITLES.get(lane, lane.title())


def _lane_slug(lane):
    return lane.replace("_", "-")
FINDING_LINE_RE = re.compile(
    r"^\s*-\s*\[(?P<severity>P[0-3])\]\s*(?P<title>.*?)\s*(?:--|—)\s*"
    r"(?:`(?P<quoted_loc>[^`\r\n]+)`|(?P<bare_loc>[^\s`\r\n]+))\s*$"
)
FINDING_ID_LINE_RE = re.compile(r"^\s*Finding ID:\s*`?(?P<finding_id>[^`\s]+)`?\s*$")
FINDING_LOCATION_LINE_RE = re.compile(r"^(?P<file>.+?):(?P<line>\d+)$")
AUDIT_FINDINGS_MARKER_RE = re.compile(
    r"<!--\s*CODE_MOWER_AUDIT_FINDINGS:\s*([A-Za-z0-9_\-=]+)\s*-->"
)
FINDING_COUNTS_HEADER_RE = re.compile(
    r"^\s*Findings:\s*P0=(\d+),\s*P1=(\d+),\s*P2=(\d+),\s*P3=(\d+)(?:\s*\([^)\r\n]*\))?\s*$",
    flags=re.MULTILINE,
)
OMITTED_FINDINGS_RE = re.compile(
    r"^\s*\.\.\.\s*(\d+)\s+additional finding\(s\) omitted\b",
    flags=re.MULTILINE,
)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LOCAL_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_.:/-])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+"
    r"|(?<![A-Za-z0-9_.:/-])~/[^\s'\"`<>|)]*"
    r"|file://[^\s'\"`<>|)]*"
    r"|(?<![A-Za-z0-9_.:/-])[A-Za-z]:[\\/][^\s'\"`<>|)]*"
    r"|(?<![A-Za-z0-9_.:/-])\\\\[A-Za-z0-9._-]+\\[^\s'\"`<>|)]*)"
)
SECRET_OR_DENYLIST_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"\b(?:"
        r"GITHUB_TOKEN|GH_TOKEN|GEMINI_API_KEY|GOOGLE_API_KEY|"
        r"ANTHROPIC_API_KEY|OPENAI_API_KEY|DISPATCH_TOKEN|CODE_MOWER_CLOUD_TOKEN"
        r")\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{8,}"
    ),
    re.compile(
        r"\b[A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)\b"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{8,}"
    ),
    re.compile(
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
        r"sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
        r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b"
    ),
    re.compile(r"\bBearer\s+[A-Za-z0-9._+/=-]{12,}", flags=re.IGNORECASE),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"[?&](?:token|access_token|api_key|key|secret|password|sig|signature)=[^\s&#]+", flags=re.IGNORECASE),
)
HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:\s[^>]*)?/?>")
ANGLE_AUTOLINK_RE = re.compile(r"<(?:https?|mailto):[^>]+>", flags=re.IGNORECASE)
MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
GITHUB_MENTION_RE = re.compile(
    r"(?:^|(?<=[^A-Za-z0-9_]))@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9._-]+)?)"
)
BACKTICK_SNIPPET_RE = re.compile(r"`[^`\r\n]*`")
QUOTED_LITERAL_RE = re.compile(
    r'(?:"[^"\r\n]+"|(?:^|(?<=[\s(\[=:,;]))\'[^\'\r\n]+\'(?=$|[\s)\],;:.]))'
)
CODE_EXCERPT_CHARS_RE = re.compile(r"[={};]")
HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{20,}$")
NON_PATH_SYMBOL_CHARS = frozenset("+=!@#$%^&*~?")
UNSAFE_EXCERPT_PATTERNS = (
    re.compile(r"```"),
    re.compile(r"\bdiff --git\b"),
    re.compile(r"@@\s*-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s*@@"),
    re.compile(r"(?:^|\s)(?:\+\+\+\s+b/|---\s+a/)"),
    re.compile(r"\b(?:stdout|stderr|transcript|system prompt|user prompt)\s*:", flags=re.IGNORECASE),
    re.compile(r"<!--|-->"),
    re.compile(r"::[a-zA-Z0-9_-]+::"),
    re.compile(r"!?\[[^\]]*\]\([^)]*\)"),
    HTML_TAG_RE,
    ANGLE_AUTOLINK_RE,
    GITHUB_MENTION_RE,
    BACKTICK_SNIPPET_RE,
    QUOTED_LITERAL_RE,
    CODE_EXCERPT_CHARS_RE,
)


class Refused(ValueError):
    """An expected refusal; its arguments are never safe to print directly."""


# Public diagnostic vocabulary. Keys must cover only literal refusal reasons;
# values are stable codes, never derived from an exception or submitted data.
# Unknown reasons and all other exception types fail closed as INTERNAL_ERROR.
REFUSAL_CODES = {
    "GitHub response size limit": "GITHUB_RESPONSE_SIZE_LIMIT",
    "PR target/head changed": "PR_TARGET_HEAD_CHANGED",
    "artifact already dispatched": "ARTIFACT_ALREADY_DISPATCHED",
    "artifact is not merge authority": "ARTIFACT_IS_NOT_MERGE_AUTHORITY",
    "artifact stale or future dated": "ARTIFACT_STALE_OR_FUTURE_DATED",
    "audit head changed": "AUDIT_HEAD_CHANGED",
    "comment publication mismatch": "COMMENT_PUBLICATION_MISMATCH",
    "complete GitHub history exceeds page limit": "COMPLETE_GITHUB_HISTORY_EXCEEDS_PAGE_LIMIT",
    "context-bound artifacts need their context-aware direct path": "CONTEXT_BOUND_ARTIFACT",
    "duplicate JSON key": "DUPLICATE_JSON_KEY",
    "duplicate publication reservations": "DUPLICATE_PUBLICATION_RESERVATIONS",
    "input size limit": "INPUT_SIZE_LIMIT",
    "invalid GitHub page": "INVALID_GITHUB_PAGE",
    "invalid JSON": "INVALID_JSON",
    "invalid artifact timestamp": "INVALID_ARTIFACT_TIMESTAMP",
    "invalid comment size": "INVALID_COMMENT_SIZE",
    "invalid delta envelope": "INVALID_DELTA_ENVELOPE",
    "invalid dispatch schema": "INVALID_DISPATCH_SCHEMA",
    "invalid local artifact": "INVALID_LOCAL_ARTIFACT",
    "invalid local artifact timestamp": "INVALID_LOCAL_ARTIFACT_TIMESTAMP",
    "invalid local audit lanes config": "INVALID_LOCAL_AUDIT_LANES_CONFIG",
    "invalid publication config": "INVALID_PUBLICATION_CONFIG",
    "invalid publication findings": "INVALID_PUBLICATION_FINDINGS",
    "invalid publication schema": "INVALID_PUBLICATION_SCHEMA",
    "invalid publishing run": "INVALID_PUBLISHING_RUN",
    "invalid repository": "INVALID_REPOSITORY",
    "invalid review request": "INVALID_REVIEW_REQUEST",
    "invalid run/comment id": "INVALID_RUN_COMMENT_ID",
    "invalid source run/attempt": "INVALID_SOURCE_RUN_ATTEMPT",
    "invalid target": "INVALID_TARGET",
    "invalid workflow SHA": "INVALID_WORKFLOW_SHA",
    "local repository/lane mismatch": "LOCAL_REPOSITORY_LANE_MISMATCH",
    "local timestamp lacks timezone": "LOCAL_TIMESTAMP_LACKS_TIMEZONE",
    "local verdict/trailer mismatch": "LOCAL_VERDICT_TRAILER_MISMATCH",
    "missing or repeated publication metadata": "MISSING_OR_REPEATED_PUBLICATION_METADATA",
    "missing publication receipt": "MISSING_PUBLICATION_RECEIPT",
    "missing publication run": "MISSING_PUBLICATION_RUN",
    "missing workflow identity": "MISSING_WORKFLOW_IDENTITY",
    "noncanonical publication bytes": "NONCANONICAL_PUBLICATION_BYTES",
    "publication already reserved": "PUBLICATION_ALREADY_RESERVED",
    "publication comment not found at current head": "PUBLICATION_COMMENT_NOT_FOUND_AT_CURRENT_HEAD",
    "publication digest mismatch": "PUBLICATION_DIGEST_MISMATCH",
    "publication receipt missing or ambiguous": "PUBLICATION_RECEIPT_MISSING_OR_AMBIGUOUS",
    "publication run not successful": "PUBLICATION_RUN_NOT_SUCCESSFUL",
    "publication timed out; inspect the workflow run before retrying": "PUBLICATION_TIMED_OUT",
    "published comment binding failed": "PUBLISHED_COMMENT_BINDING_FAILED",
    "quarantined local artifact": "QUARANTINED_LOCAL_ARTIFACT",
    "replayed publication": "REPLAYED_PUBLICATION",
    "reservation lacks publishing run": "RESERVATION_LACKS_PUBLISHING_RUN",
    "run lookup mismatch": "RUN_LOOKUP_MISMATCH",
    "source reviewer seal missing or ambiguous": "SOURCE_REVIEWER_SEAL_MISSING_OR_AMBIGUOUS",
    "source reviewer job missing or ambiguous": "SOURCE_REVIEWER_JOB_MISSING_OR_AMBIGUOUS",
    "structured findings not enabled": "STRUCTURED_FINDINGS_NOT_ENABLED",
    "unconfigured reviewer lane": "UNCONFIGURED_REVIEWER_LANE",
    "unexpected publishing identity": "UNEXPECTED_PUBLISHING_IDENTITY",
    "unsafe finding payload": "UNSAFE_FINDING_PAYLOAD",
    "unsupported publication command": "UNSUPPORTED_PUBLICATION_COMMAND",
    "unsupported publication schema": "UNSUPPORTED_PUBLICATION_SCHEMA",
    "unsupported reviewer lane": "UNSUPPORTED_REVIEWER_LANE",
    "unsupported verdict": "UNSUPPORTED_VERDICT",
    "untrusted review request": "UNTRUSTED_REVIEW_REQUEST",
    "untrusted review target": "UNTRUSTED_REVIEW_TARGET",
    "untrusted source audit run": "UNTRUSTED_SOURCE_AUDIT_RUN",
    "untrusted staging environment": "UNTRUSTED_STAGING_ENVIRONMENT",
    "untrusted workflow name": "UNTRUSTED_WORKFLOW_NAME",
    "untrusted workflow ref": "UNTRUSTED_WORKFLOW_REF",
    "untrusted workflow/event": "UNTRUSTED_WORKFLOW_EVENT",
    "workflow rerun refused": "WORKFLOW_RERUN_REFUSED",
    "wrong PR/head": "WRONG_PR_HEAD",
    "wrong comment binding": "WRONG_COMMENT_BINDING",
    "wrong dispatch PR": "WRONG_DISPATCH_PR",
    "wrong dispatch event": "WRONG_DISPATCH_EVENT",
    "wrong dispatch repository": "WRONG_DISPATCH_REPOSITORY",
    "wrong publication receipt": "WRONG_PUBLICATION_RECEIPT",
    "wrong publishing run binding": "WRONG_PUBLISHING_RUN_BINDING",
    "wrong reconciliation event": "WRONG_RECONCILIATION_EVENT",
    "wrong repository": "WRONG_REPOSITORY",
    "wrong run": "WRONG_RUN",
    "wrong run repository": "WRONG_RUN_REPOSITORY",
    "wrong staging binding": "WRONG_STAGING_BINDING",
    "wrong workflow/ref/attempt": "WRONG_WORKFLOW_REF_ATTEMPT",
}


def refusal_code(error):
    """Select a literal code without formatting untrusted exception arguments."""
    if type(error) is Refused and len(error.args) == 1 and type(error.args[0]) is str:
        return REFUSAL_CODES.get(error.args[0], "INTERNAL_ERROR")
    return "INTERNAL_ERROR"


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(text):
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def decode(text, limit=MAX_BYTES):
    require(isinstance(text, str) and len(text.encode("utf-8")) <= limit, "input size limit")
    try:
        return json.loads(text, object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise Refused("invalid JSON") from None


def positive(value):
    return type(value) is int and 0 < value < 2**53


def _is_high_entropy_token(token):
    core = token.strip(".,:()[]<>\"'`")
    if len(core) < 20:
        return False
    if HEX_TOKEN_RE.fullmatch(core) or any(
        HEX_TOKEN_RE.fullmatch(part) for part in re.split(r"[_.:/-]", core)
    ):
        return True
    has_upper = any("A" <= ch <= "Z" for ch in core)
    has_lower = any("a" <= ch <= "z" for ch in core)
    has_digit = any("0" <= ch <= "9" for ch in core)
    has_nonpath_symbol = any(ch in NON_PATH_SYMBOL_CHARS for ch in core)
    if has_nonpath_symbol and (has_upper or has_lower or has_digit):
        return True
    prev_cls = ""
    digit_letter_transitions = 0
    lower_to_upper = 0
    non_camel_transitions = 0
    digit_count = 0
    for ch in core:
        if "A" <= ch <= "Z":
            cls = "U"
        elif "a" <= ch <= "z":
            cls = "L"
        elif "0" <= ch <= "9":
            cls = "D"
            digit_count += 1
        else:
            prev_cls = ""
            continue
        if prev_cls and prev_cls != cls:
            if prev_cls == "D" or cls == "D":
                digit_letter_transitions += 1
                non_camel_transitions += 1
            elif prev_cls == "L" and cls == "U":
                lower_to_upper += 1
                non_camel_transitions += 1
        prev_cls = cls
    if has_upper and has_lower and has_digit:
        if "/" not in core and "." not in core:
            return True
        if non_camel_transitions >= 4:
            return True
    if has_digit and (has_upper or has_lower):
        if digit_letter_transitions >= 3:
            return True
        if digit_count >= 6 and len(set(core)) >= 12 and "/" not in core:
            return True
    if has_upper and has_lower and lower_to_upper >= 6:
        return True
    return False


def _contains_high_entropy_token(text):
    return any(_is_high_entropy_token(part) for part in text.split())


def contains_unsafe_finding_text(text, *, check_high_entropy=True):
    if not isinstance(text, str):
        return True
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in text):
        return True
    if ANSI_ESCAPE_RE.search(text) or LOCAL_PATH_RE.search(text):
        return True
    for pattern in SECRET_OR_DENYLIST_PATTERNS:
        if pattern.search(text):
            return True
    for pattern in UNSAFE_EXCERPT_PATTERNS:
        if pattern.search(text):
            return True
    if check_high_entropy and _contains_high_entropy_token(text):
        return True
    return False


def strip_temp_worktree_prefix(raw_path):
    """Strip a known Code Mower temp-worktree prefix down to its trailing path."""
    if not isinstance(raw_path, str) or len(raw_path) > 4096:
        return raw_path
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in raw_path):
        return raw_path
    parts = raw_path.replace("\\", "/").split("/")
    if ".." in parts:
        return raw_path
    match = TEMP_WORKTREE_PREFIX_RE.match(raw_path)
    if match is None:
        return raw_path
    prefix_parts = raw_path[: match.end()].split("/")
    if "." in prefix_parts:
        return raw_path
    return raw_path[match.end() :]


def sanitize_finding_file(raw_file, *, strip_diff_prefix=False, strip_worktree_prefix=True):
    if not isinstance(raw_file, str):
        return REDACTED_PATH
    cleaned = raw_file.strip().strip("`'\"")
    if not cleaned:
        return REDACTED_PATH
    if strip_worktree_prefix:
        cleaned = strip_temp_worktree_prefix(cleaned)
        if not cleaned:
            return REDACTED_PATH
    if (
        cleaned.startswith(("/", "~", "\\", "file://"))
        or re.match(r"^[A-Za-z]:", cleaned)
        or LOCAL_PATH_RE.search(cleaned)
        or contains_unsafe_finding_text(cleaned)
    ):
        return REDACTED_PATH
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if strip_diff_prefix and cleaned.startswith(("a/", "b/")):
        cleaned = cleaned[2:]
    if (
        not cleaned
        or len(cleaned) > MAX_FINDING_FILE_CHARS
        or ".." in cleaned.split("/")
        or not SAFE_RELATIVE_PATH_RE.fullmatch(cleaned)
    ):
        return REDACTED_PATH
    return cleaned


def sanitize_finding_title(raw_title):
    """Best-effort automated minimization and redaction for finding titles."""
    if not isinstance(raw_title, str):
        return REDACTED_TITLE
    text = ANSI_ESCAPE_RE.sub(" ", raw_title)
    text = text.replace("\u2014", "-").replace("\u2013", "-")
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"```[\s\S]*?```", REDACTED_VALUE, text)
    text = text.replace("```", REDACTED_VALUE)
    text = MARKDOWN_IMAGE_RE.sub(REDACTED_VALUE, text)
    text = MARKDOWN_LINK_RE.sub(r"\1", text)
    text = ANGLE_AUTOLINK_RE.sub(REDACTED_VALUE, text)
    text = HTML_TAG_RE.sub(" ", text)
    text = GITHUB_MENTION_RE.sub(r"\1", text)
    text = LOCAL_PATH_RE.sub(REDACTED_PATH, text)
    for pattern in SECRET_OR_DENYLIST_PATTERNS:
        text = pattern.sub(REDACTED_VALUE, text)
    # Free-form code excerpts or raw diffs/transcripts fail closed to a fixed placeholder.
    if (
        CODE_EXCERPT_CHARS_RE.search(text)
        or re.search(r"\bdiff --git\b|@@\s*-\d+", text)
    ):
        return REDACTED_TITLE
    text = BACKTICK_SNIPPET_RE.sub(REDACTED_VALUE, text)
    text = QUOTED_LITERAL_RE.sub(REDACTED_VALUE, text)
    for pattern in UNSAFE_EXCERPT_PATTERNS:
        text = pattern.sub(REDACTED_VALUE, text)
    text = " ".join(
        REDACTED_VALUE if _is_high_entropy_token(part) else part
        for part in text.split()
    )
    text = text.replace("|", "/").replace("`", "").replace('"', "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > MAX_FINDING_TITLE_CHARS:
        text = text[: MAX_FINDING_TITLE_CHARS - 3].rstrip() + "..."
    if not text or contains_unsafe_finding_text(text):
        return REDACTED_TITLE
    return text


def _extract_marker_findings(body):
    match = AUDIT_FINDINGS_MARKER_RE.search(body)
    if match is None:
        return [], False
    token = match.group(1)
    if not token or len(token) > 64 * 1024:
        return [], False
    padded = token + "=" * (-len(token) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if len(raw) > 64 * 1024:
            return [], False
        payload = decode(raw.decode("utf-8"), 64 * 1024)
    except (ValueError, UnicodeDecodeError, Refused):
        return [], False
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        return [], False
    items = [item for item in payload["findings"] if isinstance(item, dict)]
    incomplete = payload.get("complete") is False
    return items, incomplete


def _extract_bullet_findings(body):
    items = []
    current = None
    for line in body.splitlines():
        match = FINDING_LINE_RE.match(line)
        if match is not None:
            loc = (match.group("quoted_loc") or match.group("bare_loc") or "").strip()
            loc_match = FINDING_LOCATION_LINE_RE.match(loc)
            if loc_match is not None:
                file_part = loc_match.group("file").strip()
                line_num = int(loc_match.group("line"))
            else:
                file_part = loc
                line_num = 0
            current = {
                "severity": match.group("severity"),
                "title": match.group("title"),
                "file": file_part,
                "line": line_num,
            }
            items.append(current)
            continue
        if current is not None and "finding_id" not in current:
            id_match = FINDING_ID_LINE_RE.match(line)
            if id_match is not None:
                current["finding_id"] = id_match.group("finding_id")
            elif line.lstrip().startswith("- "):
                current = None
    return items


def _extract_legacy_comment_totals(body, extracted_count):
    total = extracted_count
    truncated = False
    header_match = FINDING_COUNTS_HEADER_RE.search(body)
    if header_match is not None:
        header_sum = sum(int(group) for group in header_match.groups())
        if 0 <= header_sum <= MAX_FINDING_LINE:
            total = max(total, header_sum)
            if header_sum > extracted_count:
                truncated = True
    omitted_match = OMITTED_FINDINGS_RE.search(body)
    if omitted_match is not None:
        omitted = int(omitted_match.group(1))
        if 0 < omitted <= MAX_FINDING_LINE:
            total = max(total, min(extracted_count + omitted, MAX_FINDING_LINE))
            truncated = True
    return total, truncated


def extract_sanitized_findings_with_metadata(artifact, *, strip_worktree_prefix=True):
    """Extract sanitized findings plus accurate total count and truncation flag."""
    raw_items = []
    legacy_total = 0
    legacy_truncated = False
    has_findings_list = isinstance(artifact.get("findings"), list)
    if has_findings_list:
        for item in artifact["findings"]:
            if isinstance(item, dict):
                raw_items.append(item)
    if not raw_items and (
        not has_findings_list or str(artifact.get("verdict") or "").upper() == "BLOCKED"
    ):
        body = artifact.get("comment_body")
        if isinstance(body, str):
            marker_items, marker_incomplete = _extract_marker_findings(body)
            raw_items = marker_items or _extract_bullet_findings(body)
            legacy_total, body_truncated = _extract_legacy_comment_totals(body, len(raw_items))
            legacy_truncated = marker_incomplete or body_truncated
    valid_items = []
    for item in raw_items:
        severity = str(item.get("severity") or "").strip().upper()
        if severity not in FINDING_SEVERITIES:
            continue
        valid_items.append((severity, item))
    # Stably sort P0 < P1 < P2 < P3 before capping so blocking findings are never
    # crowded out by lower-severity entries.
    valid_items.sort(key=lambda pair: FINDING_SEVERITY_RANK.get(pair[0], 4))
    sanitized = []
    seen_ids = set()
    total_valid = max(len(valid_items), legacy_total)
    for idx, (severity, item) in enumerate(valid_items[:MAX_FINDINGS], start=1):
        raw_id = item.get("finding_id")
        if (
            isinstance(raw_id, str)
            and not contains_unsafe_finding_text(raw_id, check_high_entropy=False)
            and FINDING_ID_RE.fullmatch(raw_id)
            and raw_id not in seen_ids
        ):
            finding_id = raw_id
        else:
            finding_id = f"F{len(sanitized) + 1}"
            while finding_id in seen_ids:
                idx += 1
                finding_id = f"F{idx}"
        seen_ids.add(finding_id)
        raw_line = item.get("line", 0)
        if type(raw_line) is int and 0 <= raw_line <= MAX_FINDING_LINE:
            line = raw_line
        else:
            line = 0
        sanitized.append(
            {
                "finding_id": finding_id,
                "severity": severity,
                "file": sanitize_finding_file(
                    item.get("file"), strip_worktree_prefix=strip_worktree_prefix
                ),
                "line": line,
                "title": sanitize_finding_title(item.get("title")),
            }
        )
    raw_total = artifact.get("findings_total")
    if type(raw_total) is int and 0 <= raw_total <= MAX_FINDING_LINE:
        total_valid = max(total_valid, raw_total)
    total_valid = max(total_valid, len(sanitized))
    upstream_truncated = artifact.get("findings_truncated") is True
    truncated = upstream_truncated or legacy_truncated or (len(sanitized) < total_valid)
    return sanitized, total_valid, truncated


def extract_sanitized_findings(artifact):
    """Extract and sanitize bounded finding summaries from a local artifact."""
    sanitized, total_valid, _ = extract_sanitized_findings_with_metadata(artifact)
    return sanitized, total_valid


def validate_findings(findings):
    require(
        isinstance(findings, list) and len(findings) <= MAX_FINDINGS,
        "invalid publication findings",
    )
    seen_ids = set()
    for item in findings:
        require(
            isinstance(item, dict) and set(item) == FINDING_FIELDS,
            "invalid publication findings",
        )
        finding_id = item["finding_id"]
        severity = item["severity"]
        file_path = item["file"]
        line = item["line"]
        title = item["title"]
        require(
            isinstance(finding_id, str)
            and not contains_unsafe_finding_text(finding_id, check_high_entropy=False),
            "unsafe finding payload",
        )
        require(
            FINDING_ID_RE.fullmatch(finding_id) is not None
            and finding_id not in seen_ids,
            "invalid publication findings",
        )
        seen_ids.add(finding_id)
        require(severity in FINDING_SEVERITIES, "invalid publication findings")
        require(
            type(line) is int and 0 <= line <= MAX_FINDING_LINE,
            "invalid publication findings",
        )
        require(
            isinstance(file_path, str)
            and 1 <= len(file_path) <= MAX_FINDING_FILE_CHARS
            and (
                file_path == REDACTED_PATH
                or (
                    SAFE_RELATIVE_PATH_RE.fullmatch(file_path) is not None
                    and ".." not in file_path.split("/")
                    and not contains_unsafe_finding_text(file_path)
                )
            ),
            "unsafe finding payload",
        )
        require(
            isinstance(title, str)
            and 1 <= len(title) <= MAX_FINDING_TITLE_CHARS
            and title == title.strip()
            and all(32 <= ord(ch) <= 126 for ch in title)
            and "|" not in title
            and "`" not in title
            and not contains_unsafe_finding_text(title),
            "unsafe finding payload",
        )


def _strip_yaml_comment(line):
    in_single = False
    in_double = False
    for index, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if index == 0 or line[index - 1].isspace():
                return line[:index]
    return line


def _mapping_separator_index(text):
    in_single = False
    in_double = False
    for index, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if index == len(text) - 1 or text[index + 1].isspace():
                return index
    return None


def parse_publication_include_structured_findings(text):
    """Parse publication.include_structured_findings from code-mower.yml text."""
    root_indent = None
    in_publication = False
    publication_indent = None
    publication_blocks = 0
    seen_flag = False
    flag_value = False
    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        require(not line[:indent].replace(" ", ""), "invalid publication config")
        stripped = line[indent:]
        require(not stripped.startswith("\t"), "invalid publication config")
        if root_indent is None:
            root_indent = indent
        require(indent >= root_indent, "invalid publication config")
        sep = _mapping_separator_index(stripped)
        if indent == root_indent:
            if sep is not None and stripped[:sep].strip() == "publication":
                publication_blocks += 1
                require(publication_blocks == 1, "invalid publication config")
                rest = stripped[sep + 1 :].strip()
                if not rest:
                    in_publication = True
                    publication_indent = None
                else:
                    require(rest in {"{}", "null", "None", "~"}, "invalid publication config")
                    in_publication = False
                    publication_indent = None
            else:
                in_publication = False
                publication_indent = None
            continue
        if in_publication:
            if publication_indent is None:
                publication_indent = indent
            require(
                indent == publication_indent and sep is not None,
                "invalid publication config",
            )
            key = stripped[:sep].strip()
            val_text = stripped[sep + 1 :].strip()
            require(key == "include_structured_findings", "invalid publication config")
            require(not seen_flag, "invalid publication config")
            if val_text in {"true", "True"}:
                flag_value = True
            elif val_text in {"false", "False"}:
                flag_value = False
            else:
                raise Refused("invalid publication config")
            seen_flag = True
    return flag_value


def read_publication_include_structured_findings(config_path):
    """Read publication.include_structured_findings from a trusted code-mower.yml."""
    path = Path(config_path)
    if not path.exists():
        return False
    require(path.is_file() and not path.is_symlink(), "invalid publication config")
    with path.open("rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    require(len(raw) <= MAX_CONFIG_BYTES, "invalid publication config")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("invalid publication config") from None
    return parse_publication_include_structured_findings(text)


def _default_branch_include_structured_findings(io, repository):
    """Verify publication.include_structured_findings from the repo's default branch."""
    default_branch = repository.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        return False
    ref = urllib.parse.quote(default_branch, safe="")
    try:
        entry = io.request(f"/contents/code-mower.yml?ref={ref}")
    except (urllib.error.URLError, Refused, OSError, KeyError, TypeError, ValueError):
        return False
    if (
        not isinstance(entry, dict)
        or entry.get("type") != "file"
        or entry.get("encoding") != "base64"
        or not isinstance(entry.get("content"), str)
    ):
        return False
    size = entry.get("size")
    if type(size) is int and size > MAX_CONFIG_BYTES:
        return False
    try:
        raw = base64.b64decode(entry["content"].encode("ascii"), validate=False)
        if len(raw) > MAX_CONFIG_BYTES:
            return False
        text = raw.decode("utf-8")
        return parse_publication_include_structured_findings(text)
    except (ValueError, UnicodeDecodeError, Refused):
        return False


def resolve_include_structured_findings(env, *, include_structured_findings=None):
    if include_structured_findings is not None:
        require(type(include_structured_findings) is bool, "invalid publication config")
        return include_structured_findings
    config_env = (env or {}).get("CODE_MOWER_PUBLICATION_CONFIG", "").strip()
    if config_env:
        return read_publication_include_structured_findings(config_env)
    support_path = (env or {}).get("SUPPORT_PATH", "").strip()
    if support_path:
        return read_publication_include_structured_findings(Path(support_path) / "code-mower.yml")
    return read_publication_include_structured_findings(Path("code-mower.yml"))


def extract_comment_finding_raw_details(body):
    """Extract raw indented explanation paragraphs following Finding ID lines (fail-closed on truncation or duplicates)."""
    if not isinstance(body, str) or not body or COMMENT_TRUNCATED_RE.search(body) is not None:
        return {}
    lines = body.splitlines()
    details = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if i > 0 and lines[i - 1].startswith("- [") and line.startswith("  "):
            match = FINDING_ID_LINE_RE.match(line)
            if match is not None:
                fid = match.group("finding_id")
                j = i + 1
                chunk = []
                while j < len(lines):
                    if lines[j].startswith("  "):
                        chunk.append(lines[j][2:])
                        j += 1
                    elif lines[j] == "" and j + 1 < len(lines) and lines[j + 1].startswith("  "):
                        j += 1
                    else:
                        break
                raw_text = "\n".join(chunk).strip()
                details[fid] = None if fid in details else raw_text
                i = j
                continue
        i += 1
    return {fid: text for fid, text in details.items() if isinstance(text, str) and text}


def compute_blocker_details_sha256(body, finding_ids):
    """Compute canonical SHA-256 over sorted [[finding_id, raw_detail], ...] for all blocking findings."""
    if not finding_ids:
        return None
    raw_details = extract_comment_finding_raw_details(body)
    pairs = []
    for fid in sorted(set(finding_ids)):
        detail = raw_details.get(fid, "")
        if not detail or "[truncated]" in detail.casefold() or len(detail) > MAX_BLOCKER_DETAIL_CHARS:
            return None
        pairs.append([fid, detail])
    encoded = json.dumps(pairs, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _validate_delta_envelope_value(raw_token, value):
    require(isinstance(raw_token, str) and 1 <= len(raw_token) <= MAX_DELTA_ENVELOPE_CHARS and DELTA_ENVELOPE_VALUE_RE.fullmatch(raw_token) is not None, "invalid delta envelope")
    token, expected_digest = raw_token.rsplit(".", 1)
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        require(len(raw) <= MAX_DELTA_ENVELOPE_CHARS and base64.urlsafe_b64encode(raw).decode("ascii") == token and hashlib.sha256(raw).hexdigest() == expected_digest, "invalid delta envelope")
        p = decode(raw.decode("utf-8"), MAX_DELTA_ENVELOPE_CHARS)
    except (ValueError, UnicodeDecodeError, Refused):
        raise Refused("invalid delta envelope") from None
    require(
        isinstance(p, dict) and set(p) == DELTA_ENVELOPE_FIELDS and p["schema_version"] == "code_mower.deltaEnvelope.v1"
        and p["lane"] == value["lane"] and p["head_sha"] == value["head_sha_start"] and p["verdict"] == value["verdict"]
        and isinstance(p["base_sha"], str) and SHA.fullmatch(p["base_sha"]) is not None and isinstance(p["policy_digest"], str) and DIGEST.fullmatch(p["policy_digest"]) is not None
        and isinstance(p["blocker_severities"], list) and bool(p["blocker_severities"]) and all(type(s) is str and s in FINDING_SEVERITIES for s in p["blocker_severities"]) and len(set(p["blocker_severities"])) == len(p["blocker_severities"])
        and isinstance(p["finding_ids"], list) and len(p["finding_ids"]) <= 100 and all(type(f) is str and FINDING_ID_RE.fullmatch(f) is not None and not contains_unsafe_finding_text(f, check_high_entropy=False) for f in p["finding_ids"]) and len(set(p["finding_ids"])) == len(p["finding_ids"])
        and type(p["findings_complete"]) is bool and isinstance(p["created_at"], str) and DELTA_ENVELOPE_TS_RE.fullmatch(p["created_at"]) is not None,
        "invalid delta envelope",
    )
    return p


def validate(text, expected_digest, *, now=None):
    value = decode(text)
    require(
        isinstance(value, dict) and FIELDS <= set(value) <= (FIELDS | OPTIONAL_FIELDS),
        "invalid publication schema",
    )
    if "findings" not in value:
        require(
            "findings_total" not in value and "findings_truncated" not in value,
            "invalid publication findings",
        )
        require(len(text.encode("utf-8")) <= MAX_METADATA_BYTES, "input size limit")
    require(value["schema"] == SCHEMA, "unsupported publication schema")
    require(canonical(value) == text, "noncanonical publication bytes")
    require(
        isinstance(expected_digest, str)
        and DIGEST.fullmatch(expected_digest)
        and digest(text) == expected_digest,
        "publication digest mismatch",
    )
    require(positive(value["repository_id"]) and positive(value["pr_number"]), "invalid target")
    if "base_ref" in value:
        require(isinstance(value["base_ref"], str) and 0 < len(value["base_ref"]) <= 255 and not any(c in value["base_ref"] for c in "\r\n\x00 "), "invalid target")
    require(
        positive(value["source_run_id"])
        and positive(value["source_job_id"])
        and value["source_run_attempt"] == 1
        and type(value["source_run_attempt"]) is int,
        "invalid source run/attempt",
    )
    require(value["lane"] in SUPPORTED_LANES, "unsupported reviewer lane")
    require(value["verdict"] in ("PASS", "BLOCKED"), "unsupported verdict")
    require(
        isinstance(value["head_sha_start"], str)
        and SHA.fullmatch(value["head_sha_start"])
        and value["head_sha_start"] == value["head_sha_end"],
        "audit head changed",
    )
    require(positive(value["created_at"]), "invalid artifact timestamp")
    if now is not None:
        require(0 <= now - value["created_at"] <= MAX_AGE, "artifact stale or future dated")
    if "findings" in value:
        validate_findings(value["findings"])
        if "findings_total" in value:
            require(
                type(value["findings_total"]) is int
                and len(value["findings"]) <= value["findings_total"] <= MAX_FINDING_LINE,
                "invalid publication findings",
            )
        if "findings_truncated" in value:
            require(type(value["findings_truncated"]) is bool, "invalid publication findings")
            if value["findings_truncated"] is False and "findings_total" in value:
                require(
                    value["findings_total"] == len(value["findings"]),
                    "invalid publication findings",
                )
        if "findings_total" in value and value["findings_total"] > len(value["findings"]):
            require(
                value.get("findings_truncated") is not False,
                "invalid publication findings",
            )
    if "delta_envelope" in value:
        require("findings" in value, "invalid delta envelope")
        _validate_delta_envelope_value(value["delta_envelope"], value)
    if "blocker_details_sha256" in value:
        require(
            "delta_envelope" in value
            and isinstance(value["blocker_details_sha256"], str)
            and DIGEST.fullmatch(value["blocker_details_sha256"]) is not None,
            "invalid delta envelope",
        )
    return value


def receipt_name(value, comment_id):
    return f"Local audit pr={value['pr_number']} comment={comment_id} digest={digest(canonical(value))}"


def seal_name(value):
    return SEAL_PREFIX + digest(canonical(value))


def _load_verified_source_job(io, value, repository):
    """Fetch and validate the default-branch source audit run and bound lane jobs."""
    source = io.request(f"/actions/runs/{value['source_run_id']}")
    require(
        source.get("id") == value["source_run_id"]
        and source.get("run_attempt") == value["source_run_attempt"]
        and source.get("path") in SOURCE_WORKFLOWS
        and source.get("event") == "repository_dispatch"
        and source.get("head_branch") == repository["default_branch"]
        and isinstance(source.get("head_sha"), str)
        and SHA.fullmatch(source["head_sha"])
        and source.get("repository", {}).get("id") == repository["id"]
        and source.get("head_repository", {}).get("id") == repository["id"],
        "untrusted source audit run",
    )
    jobs = io.pages(
        f"/actions/runs/{source['id']}/attempts/{value['source_run_attempt']}/jobs", "jobs"
    )
    lane_jobs = [
        job
        for job in jobs
        if job.get("run_id") == source["id"]
        and job.get("run_attempt") == value["source_run_attempt"]
        and job.get("name") == f"audit ({value['lane']})"
    ]
    return source, lane_jobs, jobs


def _source_job_matches_seal(lane_jobs, value):
    bound = [job for job in lane_jobs if job.get("id") == value["source_job_id"]]
    sealed = [
        job
        for job in lane_jobs
        if any(
            step.get("name") == seal_name(value)
            and step.get("status") == "completed"
            and step.get("conclusion") == "success"
            for step in job.get("steps", [])
        )
    ]
    return len(bound) == 1 and len(sealed) == 1 and sealed[0].get("id") == value["source_job_id"]


def _seal_step_propagation_pending(lane_jobs, all_jobs, candidates):
    """Return True only when an in-progress bound job may still be propagating its seal step."""
    source_job_id = candidates[0]["source_job_id"]
    bound = [job for job in lane_jobs if job.get("id") == source_job_id]
    if len(bound) != 1:
        return False
    expected_names = {seal_name(c) for c in candidates}
    if any(
        job.get("id") != source_job_id
        and isinstance(job.get("steps"), list)
        and any(isinstance(s, dict) and s.get("name") in expected_names for s in job["steps"])
        for job in all_jobs
    ):
        return False
    steps = bound[0].get("steps", [])
    if not isinstance(steps, list):
        return False
    expected_steps = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        name = step.get("name")
        if isinstance(name, str) and name.startswith(SEAL_PREFIX) and name not in expected_names:
            return False
        if name in expected_names:
            expected_steps.append(step)
    if any(s.get("status") == "completed" and s.get("conclusion") != "success" for s in expected_steps):
        return False
    if any(s.get("status") != "completed" for s in expected_steps):
        return True
    return not expected_steps and bound[0].get("status") != "completed"


def _load_verified_source_with_seal_retry(
    io, candidates, repository, *, retry_delays=SEAL_PROPAGATION_RETRY_DELAYS, sleep=time.sleep
):
    for attempt in range(len(retry_delays) + 1):
        source, lane_jobs, all_jobs = _load_verified_source_job(io, candidates[0], repository)
        for candidate in candidates:
            if _source_job_matches_seal(lane_jobs, candidate):
                return source, lane_jobs, candidate
        if attempt < len(retry_delays) and _seal_step_propagation_pending(lane_jobs, all_jobs, candidates):
            sleep(retry_delays[attempt])
            continue
        return source, lane_jobs, None
    raise AssertionError("unreachable")


def verify_source(
    io, value, repository, *, retry_delays=SEAL_PROPAGATION_RETRY_DELAYS, sleep=time.sleep
):
    """Require a completed seal step in a default-branch reviewer job.

    Dispatch credentials cannot write Actions job/step records. The enclosing
    job may still be waiting for publication, so only the seal must be terminal.
    repository_dispatch always runs default-branch code, including the source
    wrapper. Unlike pull_request_target there is no alternate base-ref workflow
    that a builder can replace. The sealed digest binds the actual reviewed head.
    """
    source, _lane_jobs, matched = _load_verified_source_with_seal_retry(
        io, (value,), repository, retry_delays=retry_delays, sleep=sleep
    )
    require(matched is not None, "source reviewer seal missing or ambiguous")
    return source


def current_source_job(io, *, run_id, run_attempt, lane, runner_name):
    """Resolve this running matrix job before its artifact is sealed."""
    jobs = io.pages(f"/actions/runs/{run_id}/attempts/{run_attempt}/jobs", "jobs")
    matching = [
        job
        for job in jobs
        if positive(job.get("id"))
        and job.get("run_id") == run_id
        and job.get("run_attempt") == run_attempt
        and job.get("name") == f"audit ({lane})"
        and job.get("runner_name") == runner_name
        and job.get("status") == "in_progress"
    ]
    require(len(matching) == 1, "source reviewer job missing or ambiguous")
    return matching[0]


def receipts(run):
    jobs = run.get("publication_jobs")
    require(isinstance(jobs, list), "missing publication receipt")
    found = []
    for job in jobs:
        if not isinstance(job, dict) or job.get("run_id") != run["id"]:
            continue
        if "run_attempt" in job and (type(job["run_attempt"]) is not int or job["run_attempt"] != 1):
            continue
        job_status = job.get("status")
        job_conclusion = job.get("conclusion")
        job_completed_ok = job_status == "completed" and job_conclusion == "success"
        job_in_progress = job_status == "in_progress" and job_conclusion is None
        if (
            job_completed_ok
            and isinstance(job.get("name"), str)
            and RECEIPT.fullmatch(job["name"])
        ):
            found.append(job)
        if (job_completed_ok or job_in_progress) and isinstance(job.get("steps"), list):
            for step in job["steps"]:
                if (
                    isinstance(step, dict)
                    and step.get("status") == "completed"
                    and step.get("conclusion") == "success"
                    and isinstance(step.get("name"), str)
                    and RECEIPT.fullmatch(step["name"])
                ):
                    found.append(step)
    return found


def load_run(io, run_id):
    run = io.request(f"/actions/runs/{run_id}")
    require(str(run.get("id")) == str(run_id), "run lookup mismatch")
    run["publication_jobs"] = io.pages(f"/actions/runs/{run_id}/jobs", "jobs")
    return run


def trailer(value):
    lane = value["lane"]
    state = "done" if value["verdict"] == "PASS" else "blocked"
    return f"<!-- {lane.upper()}_AUDIT_STATE: {_lane_slug(lane)}-audit-{state} -->"


def reservation(value):
    return f"<!-- CODE_MOWER_AUDIT_RESERVATION: sha256={digest(canonical(value))} -->"


FINDINGS_OPT_IN_LABEL = "opt-in"
LEGACY_FINDINGS_OPT_IN_LABEL = "public repository opt-in"


def _render_findings_section(
    findings,
    *,
    findings_total=None,
    findings_truncated=False,
    opt_in_label=FINDINGS_OPT_IN_LABEL,
):
    is_truncated = bool(findings_truncated) or (
        findings_total is not None and findings_total > len(findings)
    )
    if not findings:
        if is_truncated:
            if findings_total is not None and findings_total > 0:
                return (
                    f"Sanitized findings summary ({opt_in_label}): "
                    f"Showing 0 of {findings_total} findings (truncated; full review details remain in the local audit artifact).\n"
                )
            return (
                f"Sanitized findings summary ({opt_in_label}): "
                "Additional findings were truncated (full review details remain in the local audit artifact).\n"
            )
        return f"Sanitized findings summary ({opt_in_label}): none.\n"
    rows = [
        f"Sanitized findings summary ({opt_in_label}; full review details remain in the local audit artifact):",
        "",
        "| ID | Severity | File | Line | Title |",
        "| --- | --- | --- | --- | --- |",
    ]
    ordered = sorted(
        findings,
        key=lambda item: FINDING_SEVERITY_RANK.get(
            str(item.get("severity") or "").strip().upper(), 4
        ),
    )
    for item in ordered:
        rows.append(
            f"| {item['finding_id']} | {item['severity']} | `{item['file']}` | "
            f"{item['line']} | {item['title']} |"
        )
    if is_truncated:
        if findings_total is not None and findings_total > len(findings):
            rows.append("")
            rows.append(f"Showing {len(findings)} of {findings_total} findings (truncated).")
        else:
            rows.append("")
            rows.append(f"Showing {len(findings)} of {len(findings)}+ findings (truncated).")
    return "\n".join(rows) + "\n\n"


def render(value, run, comment_id, *, opt_in_label=FINDINGS_OPT_IN_LABEL):
    require(positive(run.get("id")) and positive(comment_id), "invalid run/comment id")
    require(
        isinstance(run.get("head_sha"), str) and SHA.fullmatch(run["head_sha"]),
        "invalid workflow SHA",
    )
    if "findings" in value:
        validate_findings(value["findings"])
        details_block = _render_findings_section(
            value["findings"],
            findings_total=value.get("findings_total"),
            findings_truncated=bool(value.get("findings_truncated", False)),
            opt_in_label=opt_in_label,
        )
    else:
        details_block = "Review details remain in the local audit artifact.\n"
    envelope_line = ""
    if "delta_envelope" in value:
        _validate_delta_envelope_value(value["delta_envelope"], value)
        envelope_line = f"<!-- CODE_MOWER_DELTA_ENVELOPE: {value['delta_envelope']} -->\n"
    body = (
        f"## {_lane_title(value['lane'])} audit (merge-authority lane)\n\n"
        f"Head SHA: `{value['head_sha_start']}`\nVerdict: {value['verdict']}\n"
        f"{details_block}"
        f"Publication workflow: `{WORKFLOW}` at `{run['head_sha']}`\n"
        f"{MARKER}{canonical(value)} -->\n{reservation(value)}\n"
        f"<!-- CODE_MOWER_AUDIT_RUN: run_id={run['id']} comment_id={comment_id} -->\n"
        f"{envelope_line}{trailer(value)}\n"
    )
    body_digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return body.replace(
        f"comment_id={comment_id} -->", f"comment_id={comment_id} body_sha256={body_digest} -->"
    )


def matches_rendered_body(body, value, run, comment_id):
    """Check exact canonical body binding, allowing the legacy findings heading."""
    if body == render(value, run, comment_id):
        return True
    if "findings" in value:
        return body == render(value, run, comment_id, opt_in_label=LEGACY_FINDINGS_OPT_IN_LABEL)
    return False


def metadata(body):
    require(
        isinstance(body, str) and len(body.encode("utf-8")) <= MAX_COMMENT_BYTES,
        "invalid comment size",
    )
    require(body.count(MARKER) == 1, "missing or repeated publication metadata")
    text = body.split(MARKER, 1)[1].split(" -->", 1)[0]
    value = validate(text, digest(text))
    if "findings" not in value:
        require(
            len(body.encode("utf-8")) <= MAX_METADATA_COMMENT_BYTES,
            "invalid comment size",
        )
    return value


def verify_run(run, repository, *, run_id=None, terminal=False):
    require(isinstance(run, dict) and isinstance(repository, dict), "missing workflow identity")
    require(
        positive(run.get("id")) and (run_id is None or str(run["id"]) == str(run_id)), "wrong run"
    )
    require(
        run.get("path") == WORKFLOW and run.get("event") == "repository_dispatch",
        "untrusted workflow/event",
    )
    require(run.get("run_attempt") == 1, "workflow rerun refused")
    require(
        run.get("repository", {}).get("id") == repository.get("id")
        and run.get("repository", {}).get("full_name") == repository.get("full_name")
        and run.get("head_repository", {}).get("id") == repository.get("id"),
        "wrong run repository",
    )
    require(
        run.get("head_branch") == repository.get("default_branch")
        and bool(repository.get("default_branch")),
        "untrusted workflow ref",
    )
    require(
        isinstance(run.get("head_sha"), str) and SHA.fullmatch(run["head_sha"]),
        "invalid workflow SHA",
    )
    # repository_dispatch uses the event type as display_title; name identifies
    # the workflow, alongside the trusted path checked above.
    require(run.get("name") == WORKFLOW_NAME, "untrusted workflow name")
    if terminal:
        require(
            run.get("status") == "completed" and run.get("conclusion") == "success",
            "publication run not successful",
        )


def attested(*, body, comment_id, repo, issue_number, head_sha, run, repository, base_ref=None):
    """Strict extension of CODE_MOWER_AUDIT_RUN for repository_dispatch runs."""
    try:
        verify_run(run, repository, terminal=True)
        value = metadata(body)
        require(
            repository.get("full_name") == repo and value["repository_id"] == repository.get("id"),
            "wrong repository",
        )
        require(
            value["pr_number"] == issue_number
            and value["head_sha_start"] == head_sha
            and ("base_ref" not in value or value["base_ref"] == (repository.get("default_branch") if base_ref is None else base_ref)),
            "wrong PR/head",
        )
        proof = receipts(run)
        require(
            len(proof) == 1 and proof[0]["name"] == receipt_name(value, comment_id),
            "wrong publication receipt",
        )
        require(
            str(comment_id).isdigit() and matches_rendered_body(body, value, run, int(comment_id)),
            "wrong comment binding",
        )
        return True
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return False


class GitHub:
    def __init__(self, repo, token):
        require(
            isinstance(repo, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo),
            "invalid repository",
        )
        self.repo, self.token = repo, token

    def request(self, path, *, method="GET", body=None):
        # Fixed host and relative paths only. Neither artifacts nor URLs select a destination.
        req = urllib.request.Request(
            "https://api.github.com/repos/" + self.repo + path,
            data=None if body is None else canonical(body).encode("ascii"),
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        require(len(raw) <= 8 * 1024 * 1024, "GitHub response size limit")
        return decode(raw.decode("utf-8"), 8 * 1024 * 1024) if raw else None

    def pages(self, path, key=None):
        items = []
        sep = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            value = self.request(f"{path}{sep}per_page=100&page={page}")
            batch = value.get(key) if key else value
            require(
                isinstance(batch, list) and all(isinstance(item, dict) for item in batch),
                "invalid GitHub page",
            )
            items.extend(batch)
            if len(batch) < 100:
                return items
        raise Refused("complete GitHub history exceeds page limit")


def current_pr(io, value):
    pr = io.request(f"/pulls/{value['pr_number']}")
    require(
        pr.get("number") == value["pr_number"]
        and pr.get("state") == "open"
        and pr.get("base", {}).get("repo", {}).get("id") == value["repository_id"]
        and pr.get("head", {}).get("sha") == value["head_sha_start"]
        and ("base_ref" not in value or (pr.get("base", {}).get("ref") == value["base_ref"] and pr.get("head", {}).get("repo", {}).get("id") == value["repository_id"])),
        "PR target/head changed",
    )
    return pr


def recent_runs(io, value):
    since = datetime.fromtimestamp(value["created_at"] - 60, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    query = urllib.parse.urlencode({"event": "repository_dispatch", "created": ">=" + since})
    return io.pages(
        f"/actions/workflows/{WORKFLOW.rsplit('/', 1)[1]}/runs?{query}", "workflow_runs"
    )


def _load_earlier_run_receipts(
    io, run_id, *, expect_success=False, retry_delays=SEAL_PROPAGATION_RETRY_DELAYS, sleep=time.sleep
):
    saw_success = expect_success
    earlier_run = None
    proof = []
    for attempt in range(len(retry_delays) + 1):
        earlier_run = load_run(io, run_id)
        saw_success = saw_success or earlier_run.get("conclusion") == "success"
        proof = receipts(earlier_run)
        if not saw_success or proof:
            return earlier_run, proof, saw_success
        earlier_jobs = earlier_run.get("publication_jobs") or []
        if earlier_jobs and all(
            isinstance(job, dict) and job.get("conclusion") == "skipped"
            for job in earlier_jobs
        ):
            return earlier_run, proof, saw_success
        if attempt < len(retry_delays):
            sleep(retry_delays[attempt])
    assert earlier_run is not None
    return earlier_run, proof, saw_success


def publish(event, env, io, *, now=None, include_structured_findings=None, sleep=time.sleep):
    require(
        env.get("GITHUB_EVENT_NAME") == "repository_dispatch" and event.get("action") == EVENT,
        "wrong dispatch event",
    )
    payload = event.get("client_payload")
    require(
        isinstance(payload, dict) and set(payload) == {"artifact", "digest", "pr_number"},
        "invalid dispatch schema",
    )
    value = validate(
        payload["artifact"], payload["digest"], now=int(time.time()) if now is None else now
    )
    require(
        type(payload["pr_number"]) is int and payload["pr_number"] == value["pr_number"],
        "wrong dispatch PR",
    )
    repository = io.request("")
    require(
        repository.get("full_name") == io.repo
        and repository.get("id") == value["repository_id"]
        and event.get("repository", {}).get("id") == value["repository_id"],
        "wrong dispatch repository",
    )
    include_findings = resolve_include_structured_findings(
        env, include_structured_findings=include_structured_findings
    )
    if "findings" in value:
        require(include_findings, "structured findings not enabled")
    default_ref = "refs/heads/" + repository["default_branch"]
    require(
        env.get("GITHUB_REF") == default_ref
        and env.get("GITHUB_WORKFLOW_REF") == f"{io.repo}/{WORKFLOW}@{default_ref}"
        and env.get("GITHUB_RUN_ATTEMPT") == "1",
        "wrong workflow/ref/attempt",
    )
    run_id = env.get("GITHUB_RUN_ID", "")
    require(run_id.isdigit(), "invalid publishing run")
    run = io.request(f"/actions/runs/{run_id}")
    verify_run(run, repository, run_id=run_id)
    require(run["head_sha"] == env.get("GITHUB_SHA"), "wrong publishing run binding")
    source = verify_source(io, value, repository, sleep=sleep)
    if source.get("path") == CLOUD_AUDIT_WORKFLOW:
        require(value.get("base_ref") == repository["default_branch"], "PR target/head changed")
    # The per-digest workflow concurrency group serializes reservations for the
    # same artifact. Successful receipt jobs/steps are a second durable replay
    # ledger even if a comment is deleted; retry briefly for Actions step
    # propagation before failing closed on a succeeded run without receipts.
    for earlier in recent_runs(io, value):
        if earlier.get("id", 0) < run["id"] and (
            earlier.get("conclusion") == "success" or earlier.get("status") == "in_progress"
        ):
            earlier_run, proof, saw_success = _load_earlier_run_receipts(
                io,
                earlier["id"],
                expect_success=earlier.get("conclusion") == "success",
                sleep=sleep,
            )
            if saw_success and not proof:
                earlier_jobs = earlier_run.get("publication_jobs") or []
                all_skipped = bool(earlier_jobs) and all(
                    isinstance(job, dict) and job.get("conclusion") == "skipped"
                    for job in earlier_jobs
                )
                require(all_skipped, "missing publication receipt")
            require(
                not any(RECEIPT.fullmatch(job["name"])[3] == payload["digest"] for job in proof),
                "replayed publication",
            )
    current_pr(io, value)
    comments = io.pages(f"/issues/{value['pr_number']}/comments")
    require(
        not any(
            reservation(value) in str(item.get("body", ""))
            and item.get("user", {}).get("login") == "github-actions[bot]"
            for item in comments
        ),
        "publication already reserved",
    )
    pending = (
        "Local audit publication reserved; no audit verdict yet.\n"
        + reservation(value)
        + f"\n<!-- CODE_MOWER_AUDIT_PENDING: run_id={run['id']} -->"
    )
    comment = io.request(
        f"/issues/{value['pr_number']}/comments", method="POST", body={"body": pending}
    )
    require(
        positive(comment.get("id"))
        and comment.get("user", {}).get("login") == "github-actions[bot]",
        "unexpected publishing identity",
    )
    path = f"/issues/comments/{comment['id']}"
    try:
        current_pr(io, value)
        verify_source(io, value, repository, sleep=sleep)
        body = render(value, run, comment["id"])
        posted = io.request(path, method="PATCH", body={"body": body})
        require(
            posted.get("id") == comment["id"]
            and posted.get("body") == body
            and posted.get("user", {}).get("login") == "github-actions[bot]",
            "comment publication mismatch",
        )
        current_pr(io, value)
        verify_source(io, value, repository, sleep=sleep)
        return posted
    except Exception:
        # Consumers require successful completion: even a failed cleanup cannot
        # give a transient comment merge authority.
        io.request(path, method="PATCH", body={"body": pending + "\nPublication failed closed."})
        raise


def project_local(
    artifact,
    repository,
    *,
    lane,
    now,
    include_structured_findings=False,
    strip_worktree_prefix=True,
    base_ref=None,
):
    """Project fields explicitly; never upload the local artifact or its prose."""
    require(type(include_structured_findings) is bool, "invalid publication config")
    require(
        isinstance(artifact, dict)
        and artifact.get("schema") == "code_mower.auditVerdictArtifact.v1",
        "invalid local artifact",
    )
    require(
        artifact.get("repo") == repository.get("full_name")
        and artifact.get("lane_id") == _lane_slug(lane) + "-audit",
        "local repository/lane mismatch",
    )
    require(
        artifact.get("quarantined") is not True and not artifact.get("quarantine_reason"),
        "quarantined local artifact",
    )
    body = artifact.get("comment_body")
    require(
        isinstance(body, str)
        and body.startswith(f"## {_lane_title(lane)} audit (merge-authority lane)\n\n"),
        "artifact is not merge authority",
    )
    require(
        "CODE_MOWER_CONTEXT_REVIEW:" not in body,
        "context-bound artifacts need their context-aware direct path",
    )
    try:
        created = datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00"))
        require(created.tzinfo is not None, "local timestamp lacks timezone")
        created_at = int(created.timestamp())
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise Refused("invalid local artifact timestamp") from None
    value = {
        "schema": SCHEMA,
        "repository_id": repository["id"],
        "pr_number": artifact.get("pr_number"),
        "head_sha_start": artifact.get("head_sha_start"),
        "head_sha_end": artifact.get("head_sha_end"),
        "lane": lane,
        "verdict": artifact.get("verdict"),
        "created_at": created_at,
        "source_run_id": artifact.get("source_run_id"),
        "source_run_attempt": artifact.get("source_run_attempt"),
        "source_job_id": artifact.get("source_job_id"),
    }
    if base_ref is not None:
        value["base_ref"] = base_ref
    if include_structured_findings:
        sanitized, total_valid, truncated = extract_sanitized_findings_with_metadata(
            artifact, strip_worktree_prefix=strip_worktree_prefix
        )
        value["findings"] = sanitized
        value["findings_total"] = total_valid
        value["findings_truncated"] = truncated
        if not truncated and isinstance(body, str) and body.upper().count("CODE_MOWER_DELTA_ENVELOPE") == 1:
            matches = DELTA_ENVELOPE_MARKER_RE.findall(body)
            if len(matches) == 1:
                try:
                    env_payload = _validate_delta_envelope_value(matches[0], value)
                    candidate = dict(value, delta_envelope=matches[0])
                    if value.get("verdict") == "BLOCKED" and env_payload["finding_ids"]:
                        details_sha = compute_blocker_details_sha256(body, env_payload["finding_ids"])
                        if details_sha is not None:
                            candidate["blocker_details_sha256"] = details_sha
                    if len(canonical(candidate).encode("utf-8")) <= MAX_BYTES:
                        value["delta_envelope"] = matches[0]
                        if "blocker_details_sha256" in candidate:
                            value["blocker_details_sha256"] = candidate["blocker_details_sha256"]
                    elif len(canonical(dict(value, delta_envelope=matches[0])).encode("utf-8")) <= MAX_BYTES:
                        value["delta_envelope"] = matches[0]
                except Refused:
                    pass
    text = canonical(value)
    validate(text, digest(text), now=now)
    require(
        artifact.get("trailer") == trailer(value) and trailer(value) in body,
        "local verdict/trailer mismatch",
    )
    return value


def read_local(path):
    with Path(path).expanduser().open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    artifact = decode(raw.decode("utf-8"), 1024 * 1024)
    require(isinstance(artifact, dict), "invalid local artifact")
    return artifact


def unavailable_notice(path, lane):
    """Visible, metadata-only failure status, with no authority or audit trailer."""
    artifact = read_local(path)
    if not (
        artifact.get("quarantine_reason")
        or artifact.get("quarantined") is True
        or artifact.get("verdict") in ("UNKNOWN", "STALE")
    ):
        return None
    head = artifact.get("head_sha_start")
    head_line = f"Head SHA: `{head}`\n" if isinstance(head, str) and SHA.fullmatch(head) else ""
    return (
        f"## {_lane_title(lane)} audit unavailable\n\n{head_line}Verdict: UNKNOWN\n"
        "No merge-authority verdict was published. The local artifact was quarantined, "
        "stale, or inconclusive. Check the local runner and requeue this audit.\n"
    )


def stage(path, *, token, lane, env=None, io=None, include_structured_findings=None):
    """Save metadata locally; a later trusted step seals it before dispatch."""
    env = os.environ if env is None else env
    artifact = read_local(path)
    io = io or GitHub(artifact.get("repo"), token)
    repository = io.request("")
    trusted_refs = {f"{io.repo}/{wf}@refs/heads/{repository['default_branch']}" for wf in SOURCE_WORKFLOWS}
    require(
        env.get("GITHUB_EVENT_NAME") == "repository_dispatch"
        and env.get("GITHUB_WORKFLOW_REF") in trusted_refs
        and env.get("GITHUB_RUN_ATTEMPT") == "1"
        and env.get("CODE_MOWER_LOCAL_AUDIT_LANE") == lane
        and env.get("PR_HEAD_SHA") == artifact.get("head_sha_start"),
        "untrusted staging environment",
    )
    run_id = int(env["GITHUB_RUN_ID"])
    run_attempt = int(env["GITHUB_RUN_ATTEMPT"])
    source_job = current_source_job(
        io,
        run_id=run_id,
        run_attempt=run_attempt,
        lane=lane,
        runner_name=env.get("RUNNER_NAME"),
    )
    artifact.update(
        source_run_id=run_id,
        source_run_attempt=run_attempt,
        source_job_id=source_job["id"],
    )
    include_findings = resolve_include_structured_findings(
        env, include_structured_findings=include_structured_findings
    )
    value = project_local(
        artifact,
        repository,
        lane=lane,
        now=int(time.time()),
        include_structured_findings=include_findings,
        base_ref=repository["default_branch"] if env.get("GITHUB_WORKFLOW_REF") == f"{io.repo}/{CLOUD_AUDIT_WORKFLOW}@refs/heads/{repository['default_branch']}" else None,
    )
    current_pr(io, value)
    Path(path).write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n")
    Path(env["CODE_MOWER_AUDIT_STAGE_PATH"]).write_text(canonical(value), encoding="ascii")
    return {"body": "Local audit staged; awaiting trusted workflow publication.", "html_url": ""}


def _rich_projection_candidates(artifact, repository, *, lane, now):
    primary = project_local(
        artifact, repository, lane=lane, now=now, include_structured_findings=True
    )
    legacy = project_local(
        artifact,
        repository,
        lane=lane,
        now=now,
        include_structured_findings=True,
        strip_worktree_prefix=False,
    )
    return (primary,) if legacy == primary else (primary, legacy)


def submit(
    path,
    *,
    token,
    lane,
    timeout=900,
    io=None,
    clock=time.monotonic,
    sleep=time.sleep,
    env=None,
    include_structured_findings=None,
):
    artifact = read_local(path)
    io = io or GitHub(artifact.get("repo"), token)
    repository = io.request("")
    now_ts = int(time.time())
    if include_structured_findings is False:
        value = project_local(
            artifact,
            repository,
            lane=lane,
            now=now_ts,
            include_structured_findings=False,
        )
    elif include_structured_findings is True:
        require(
            _default_branch_include_structured_findings(io, repository),
            "structured findings not enabled",
        )
        rich_candidates = _rich_projection_candidates(artifact, repository, lane=lane, now=now_ts)
        if len(rich_candidates) == 1:
            value = rich_candidates[0]
        else:
            _, _, matched = _load_verified_source_with_seal_retry(
                io, rich_candidates, repository, sleep=sleep
            )
            require(matched is not None, "source reviewer seal missing or ambiguous")
            value = matched
    elif include_structured_findings is None:
        default_enabled = _default_branch_include_structured_findings(io, repository)
        meta_value = project_local(
            artifact,
            repository,
            lane=lane,
            now=now_ts,
            include_structured_findings=False,
        )
        if default_enabled:
            rich_candidates = _rich_projection_candidates(
                artifact, repository, lane=lane, now=now_ts
            )
            _, _, matched = _load_verified_source_with_seal_retry(
                io, (*rich_candidates, meta_value), repository, sleep=sleep
            )
            require(matched is not None, "source reviewer seal missing or ambiguous")
            value = matched
        else:
            _, lane_jobs, matched = _load_verified_source_with_seal_retry(
                io, (meta_value,), repository, sleep=sleep
            )
            if matched is not None:
                value = matched
            else:
                rich_candidates = _rich_projection_candidates(
                    artifact, repository, lane=lane, now=now_ts
                )
                require(
                    not any(
                        _source_job_matches_seal(lane_jobs, candidate)
                        for candidate in rich_candidates
                    ),
                    "structured findings not enabled",
                )
                raise Refused("source reviewer seal missing or ambiguous")
    else:
        raise Refused("invalid publication config")
    return submit_value(value, io=io, timeout=timeout, clock=clock, sleep=sleep)


def submit_value(value, *, io, timeout=900, clock=time.monotonic, sleep=time.sleep):
    repository = io.request("")
    validate(canonical(value), digest(canonical(value)), now=int(time.time()))
    if "findings" in value:
        require(
            _default_branch_include_structured_findings(io, repository),
            "structured findings not enabled",
        )
    verify_source(io, value, repository, sleep=sleep)
    current_pr(io, value)
    require(
        not any(
            reservation(value) in str(item.get("body", ""))
            and item.get("user", {}).get("login") == "github-actions[bot]"
            for item in io.pages(f"/issues/{value['pr_number']}/comments")
        ),
        "artifact already dispatched",
    )
    io.request(
        "/dispatches",
        method="POST",
        body={
            "event_type": EVENT,
            "client_payload": {
                "artifact": canonical(value),
                "digest": digest(canonical(value)),
                "pr_number": value["pr_number"],
            },
        },
    )
    deadline = clock() + timeout
    while clock() < deadline:
        pr = current_pr(io, value)
        comments = io.pages(f"/issues/{value['pr_number']}/comments")
        matching = [
            item
            for item in comments
            if reservation(value) in str(item.get("body", ""))
            and item.get("user", {}).get("login") == "github-actions[bot]"
        ]
        require(len(matching) <= 1, "duplicate publication reservations")
        if matching:
            marker = re.search(
                r"CODE_MOWER_AUDIT_(?:RUN|PENDING): run_id=([0-9]+)", matching[0]["body"]
            )
            require(marker is not None, "reservation lacks publishing run")
            run = load_run(io, marker[1])
            if run.get("status") == "completed":
                verify_run(run, repository, terminal=True)
                if not receipts(run):
                    run, _, _ = _load_earlier_run_receipts(
                        io, marker[1], expect_success=True, sleep=sleep
                    )
                    verify_run(run, repository, terminal=True)
                comment = matching[0]
                require(
                    attested(
                        body=comment.get("body"),
                        comment_id=comment.get("id"),
                        repo=io.repo,
                        issue_number=value["pr_number"],
                        head_sha=value["head_sha_start"],
                        run=run,
                        repository=repository,
                        base_ref=str((pr.get("base") or {}).get("ref") or ""),
                    ),
                    "published comment binding failed",
                )
                current_pr(io, value)
                return comment
        sleep(5)
    raise Refused("publication timed out; inspect the workflow run before retrying")


def prepare_label_event(event, env, io, *, sleep=time.sleep):
    """Adapt a verified publication notification to the comment labeler.

    The publication workflow uses ``repository_dispatch`` for this notification
    because GitHub suppresses ``workflow_run`` chains after three levels.  The
    notification carries only a run id; the fetched terminal workflow, receipt,
    comment and current PR/head remain the authority.
    """
    repository = io.request("")
    payload = event.get("client_payload")
    require(
        event.get("action") == LABEL_EVENT
        and isinstance(payload, dict)
        and set(payload) <= {"publication_run_id", "lane"}
        and "publication_run_id" in payload
        and ("lane" not in payload or payload.get("lane") in SUPPORTED_LANES)
        and positive(payload.get("publication_run_id")),
        "missing publication run",
    )
    run_id = payload["publication_run_id"]
    run = None
    for attempt in range(LABEL_RUN_ATTEMPTS):
        run = load_run(io, run_id)
        verify_run(run, repository, run_id=run_id)
        if run.get("status") == "completed" and (
            run.get("conclusion") != "success"
            or (
                bool(run.get("publication_jobs"))
                and all(
                    isinstance(job, dict) and job.get("status") == "completed"
                    for job in run["publication_jobs"]
                )
                and bool(receipts(run))
            )
        ):
            break
        if attempt < LABEL_RUN_ATTEMPTS - 1:
            sleep(LABEL_RUN_DELAY)
    assert run is not None
    verify_run(run, repository, run_id=run_id, terminal=True)
    proof = receipts(run)
    require(len(proof) == 1, "publication receipt missing or ambiguous")
    receipt_match = RECEIPT.fullmatch(proof[0]["name"])
    number = int(receipt_match[1])
    receipt_comment_id = int(receipt_match[2])
    comments = io.pages(f"/issues/{number}/comments")
    pr = io.request(f"/pulls/{number}")
    accepted = [
        item
        for item in comments
        if item.get("id") == receipt_comment_id
        and item.get("user", {}).get("login") == "github-actions[bot]"
        and attested(
            body=item.get("body"),
            comment_id=item.get("id"),
            repo=io.repo,
            issue_number=number,
            head_sha=pr.get("head", {}).get("sha"),
            run=run,
            repository=repository,
            base_ref=str((pr.get("base") or {}).get("ref") or ""),
        )
    ]
    require(len(accepted) == 1, "publication comment not found at current head")
    value = metadata(accepted[0]["body"])
    pr = current_pr(io, value)
    if env.get("TRAILER_LANE") and value["lane"] != env["TRAILER_LANE"]:
        return None
    return {"action": "edited", "issue": {**pr, "pull_request": {}}, "comment": accepted[0]}


def _parse_configured_local_audit_lanes(raw):
    """Strictly parse configured local-CLI lane entries from LOCAL_AUDIT_LANES_JSON."""
    try:
        parsed = decode(raw, MAX_CONFIG_BYTES)
    except Refused:
        raise Refused("invalid local audit lanes config") from None
    require(isinstance(parsed, list), "invalid local audit lanes config")
    lanes = set()
    for item in parsed:
        require(isinstance(item, dict), "invalid local audit lanes config")
        lane = item.get("lane")
        require(
            isinstance(lane, str) and bool(lane) and lane == lane.strip(),
            "invalid local audit lanes config",
        )
        lanes.add(lane)
    return frozenset(lanes)


def prepare_review(event, env, io):
    repository = io.request("")
    default_ref = "refs/heads/" + repository["default_branch"]
    legacy = env.get("GITHUB_EVENT_NAME") == "pull_request_target"
    wf_ref = env.get("GITHUB_WORKFLOW_REF")
    require(
        (
            (
                env.get("GITHUB_EVENT_NAME") == "repository_dispatch"
                and (
                    (event.get("action") == "code-mower-local-review" and wf_ref == f"{io.repo}/{SOURCE_WORKFLOW}@{default_ref}")
                    or (event.get("action") == CLOUD_REVIEW_EVENT and wf_ref == f"{io.repo}/{CLOUD_AUDIT_WORKFLOW}@{default_ref}")
                )
            )
            or (legacy and event.get("action") in ("opened", "synchronize", "labeled") and wf_ref == f"{io.repo}/{SOURCE_WORKFLOW}@{default_ref}")
        )
        and env.get("GITHUB_REF") == default_ref
        and env.get("GITHUB_RUN_ATTEMPT") == "1"
        and event.get("repository", {}).get("id") == repository["id"],
        "untrusted review request",
    )
    payload = event.get("client_payload")
    if legacy:
        pr = event.get("pull_request", {})
        payload = {"pr_number": pr.get("number"), "head_sha": pr.get("head", {}).get("sha")}
    allowed_keys = {"pr_number", "head_sha", "lane", "rerun"} if event.get("action") == CLOUD_REVIEW_EVENT else {"pr_number", "head_sha", "lane"}
    allowed_lanes = ("", "claude", "codex") if event.get("action") == CLOUD_REVIEW_EVENT else ("", *SUPPORTED_LANES)
    require(
        isinstance(payload, dict)
        and set(payload) <= allowed_keys
        and {"pr_number", "head_sha"} <= set(payload)
        and ("lane" not in payload or payload.get("lane") in allowed_lanes)
        and ("rerun" not in payload or type(payload.get("rerun")) is bool)
        and positive(payload["pr_number"])
        and isinstance(payload["head_sha"], str)
        and SHA.fullmatch(payload["head_sha"]),
        "invalid review request",
    )
    if event.get("action") != CLOUD_REVIEW_EVENT and "LOCAL_AUDIT_LANES_JSON" in env:
        configured_lanes = _parse_configured_local_audit_lanes(env["LOCAL_AUDIT_LANES_JSON"])
        requested_lane = payload.get("lane") or ""
        if requested_lane:
            require(requested_lane in configured_lanes, "unconfigured reviewer lane")
    pr = current_pr(
        io,
        dict(
            pr_number=payload["pr_number"],
            repository_id=repository["id"],
            head_sha_start=payload["head_sha"],
        ),
    )
    require(
        pr.get("head", {}).get("repo", {}).get("id") == repository["id"]
        and pr.get("base", {}).get("ref") == repository["default_branch"],
        "untrusted review target",
    )
    return payload


def main():
    try:
        env = os.environ
        io = GitHub(env["GITHUB_REPOSITORY"], env["GH_TOKEN"])
        event = None
        if sys.argv[1:] in (["publish"], ["prepare-label-event"], ["prepare-review"]):
            with Path(env["GITHUB_EVENT_PATH"]).open("rb") as stream:
                event = decode(stream.read(MAX_EVENT_BYTES + 1).decode("utf-8"), MAX_EVENT_BYTES)
        if sys.argv[1:] == ["prepare-review"]:
            requested = prepare_review(event, env, io)
            requested_lane = requested.get("lane") or ""
            with Path(env["GITHUB_OUTPUT"]).open("a") as output:
                output.write(
                    f"ready=true\npr_number={requested['pr_number']}\nhead_sha={requested['head_sha']}\nrequested_lane={requested_lane}\nrerun={'true' if requested.get('rerun') is True else 'false'}\n"
                )
        elif sys.argv[1:] == ["publish"]:
            posted = publish(event, env, io)
            value = metadata(posted["body"])
            with Path(env["GITHUB_OUTPUT"]).open("a") as output:
                output.write(
                    f"pr_number={value['pr_number']}\ncomment_id={posted['id']}\ndigest={digest(canonical(value))}\nlane={value['lane']}\n"
                )
        elif sys.argv[1:] == ["prepare-label-event"]:
            require(
                env.get("GITHUB_EVENT_NAME") == "repository_dispatch",
                "wrong reconciliation event",
            )
            prepared = prepare_label_event(event, env, io)
            if prepared is not None:
                path = Path(env["RUNNER_TEMP"]) / "local-audit-publication-event.json"
                path.write_text(canonical(prepared), encoding="utf-8")
                with Path(env["GITHUB_OUTPUT"]).open("a") as output:
                    output.write(
                        f"event_path={path}\npr_number={prepared['issue']['number']}\nhead_sha={prepared['issue']['head']['sha']}\nready=true\n"
                    )
        elif sys.argv[1:] in (["prepare-seal"], ["submit-staged"]):
            with Path(env["CODE_MOWER_AUDIT_STAGE_PATH"]).open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1).decode("ascii")
            value = validate(raw, digest(raw), now=int(time.time()))
            require(
                str(value["source_run_id"]) == env["GITHUB_RUN_ID"]
                and str(value["source_run_attempt"]) == env["GITHUB_RUN_ATTEMPT"]
                and value["lane"] == env["CODE_MOWER_LOCAL_AUDIT_LANE"]
                and value["head_sha_start"] == env["PR_HEAD_SHA"]
                and str(value["pr_number"]) == env["PR_NUMBER"],
                "wrong staging binding",
            )
            if env.get("GITHUB_WORKFLOW_REF", "").startswith(f"{io.repo}/{CLOUD_AUDIT_WORKFLOW}@"):
                require(value.get("base_ref") == io.request("")["default_branch"], "PR target/head changed")
            current_pr(io, value)
            if "findings" in value:
                require(
                    resolve_include_structured_findings(env),
                    "structured findings not enabled",
                )
            if sys.argv[1:] == ["prepare-seal"]:
                with Path(env["GITHUB_OUTPUT"]).open("a") as output:
                    output.write(f"digest={digest(raw)}\n")
            else:
                submit_value(value, io=io)
        else:
            raise Refused("unsupported publication command")
        return 0
    except Exception as error:
        # Only a catalog code reaches stderr, never exception text or submitted data.
        print(f"Local audit publication refused [{refusal_code(error)}].", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
