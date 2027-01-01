"""Vendor-independent create-only claim refs (`cm-claim/<task-id>`) and CLI helper.

Implements the locked 2026-12-31 Owner Amendment (ADR Section 4 & Section 9):
- Vendor-independent create-only claim ref: ``refs/heads/cm-claim/<task-id>``
- Vendor-attributed implementation branch: ``refs/heads/<vendor>/<task-id>``
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import re
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import quote as url_quote

from . import audit_publication, vendor_families

CLAIM_REF_SCHEMA, CLAIM_PREFIX, DEFAULT_API_TIMEOUT = "code_mower.claimRef.v1", "cm-claim", 30.0

_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}\Z")
_TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}\Z")
_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
_PEM_BLOCK_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.IGNORECASE)
_BASIC_AUTH_RE = re.compile(r"\bBasic\s+[A-Za-z0-9._+/=-]{8,}", re.IGNORECASE)
_EXTRA_SECRET_RE = re.compile(
    r"(?:^|(?<=[^A-Za-z0-9]))(?:(?:gh[pousr]|github_pat|npm)_[A-Za-z0-9_]{12,}|sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}"
    r"|sk_(?:live|test)_[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|akia[0-9A-Za-z]{16}"
    r"|aiza[0-9A-Za-z_-]{20,}|glpat-[A-Za-z0-9_-]{16,}|pypi-(?:ag[A-Za-z0-9_-]{16,}|[A-Za-z0-9]{20,})|eyj[A-Za-z0-9_-]{10,}\.)|-----begin",
    re.IGNORECASE,
)
_REDACT_PATTERNS = (*audit_publication.SECRET_OR_DENYLIST_PATTERNS, _BASIC_AUTH_RE, _EXTRA_SECRET_RE)
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/\d(?:\.\d)?\s+(\d{3})\b[^\n]*\n")
_LINK_NEXT_RE = re.compile(r'(?im)^link\s*:[^\n]*\brel\s*=\s*"?next"?')
_STDERR_HTTP_STATUS_RE = re.compile(r"\(HTTP\s+(\d{3})\)")
_SAFE_BRANCH_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")

_BUILDER_PROVIDERS = frozenset({"antigravity", "claude", "codex", "cursor", "devin", "gemini", "grok-build", "hermes", "human", "muse"})
_BUILDER_VENDOR_MAP: dict[str, tuple[str, str]] = {
    alias: ("grok-bot" if alias == "grok-bot" else spec.preflight_provider, spec.vendor_family)
    for spec in vendor_families.VENDOR_SPECS if spec.preflight_provider in _BUILDER_PROVIDERS for alias in spec.aliases
}
_CANONICAL_VENDORS: tuple[tuple[str, str], ...] = tuple(sorted(set(_BUILDER_VENDOR_MAP.values())))


def _contains_secret(text: str) -> bool:
    return _PEM_BLOCK_RE.search(text) is not None or any(pat.search(text) is not None for pat in _REDACT_PATTERNS)


def _redact_error(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", _PEM_BLOCK_RE.sub("[redacted]", text)).strip()
    for pat in _REDACT_PATTERNS:
        cleaned = pat.sub("[redacted]", cleaned)
    return cleaned[:200]


class ClaimRefError(RuntimeError):
    """Fail-closed validation or GitHub Refs API error for claim operations."""

    def __init__(self, code: str, message: str, *, http_status: int | None = None) -> None:
        safe_msg = _redact_error(message)
        super().__init__(safe_msg)
        self.code, self.message, self.http_status = code, safe_msg, http_status


@dataclass(frozen=True, slots=True)
class GitHubApiResponse:
    status_code: int
    data: Any = None
    error: str | None = None


GitHubApiFn = Callable[[str, str, Mapping[str, Any] | None], GitHubApiResponse]


def validate_repo(raw: object) -> str:
    if not isinstance(raw, str) or not raw.isascii() or not _REPO_RE.fullmatch(raw) or ".." in raw or raw.split("/", 1)[1] in {".", ".."} or _contains_secret(raw):
        raise ClaimRefError("INVALID_REPO", "invalid repository slug (expected owner/repo)")
    return raw


def validate_task_id(raw: object) -> str:
    if not isinstance(raw, str) or not raw.isascii() or not _TASK_ID_RE.fullmatch(raw) or ".." in raw or raw.endswith((".", ".lock")) or _contains_secret(raw):
        raise ClaimRefError("INVALID_TASK_ID", "invalid task_id (must match ^[a-z0-9][a-z0-9._-]{0,79}$ without '..', trailing '.', '.lock', or secret tokens)")
    return raw


def validate_vendor(raw: object) -> tuple[str, str]:
    if not isinstance(raw, str) or not raw.isascii() or any(c.isspace() or ord(c) < 32 or c in "/\\" for c in raw):
        raise ClaimRefError("INVALID_VENDOR", "invalid builder vendor")
    resolved = _BUILDER_VENDOR_MAP.get(vendor_families.normalize_vendor_token(raw))
    if resolved is None or resolved[0] == CLAIM_PREFIX:
        raise ClaimRefError("INVALID_VENDOR", "unrecognized builder vendor")
    return resolved


def validate_sha(raw: object, *, label: str = "base_sha") -> str:
    if not isinstance(raw, str) or not raw.isascii() or not _SHA_RE.fullmatch(raw):
        raise ClaimRefError("INVALID_SHA", f"invalid {label} (expected 40-char lowercase hex SHA)")
    return raw


def _validate_branch_name(raw: object) -> str:
    if not isinstance(raw, str) or not (1 <= len(raw) <= 255) or not raw.isascii() or not _SAFE_BRANCH_SEG_RE.fullmatch(raw) or ".." in raw or any(seg in {".", ".."} or seg.endswith((".", ".lock")) for seg in raw.split("/")):
        raise ClaimRefError("GITHUB_API_ERROR", "repository default_branch is invalid or unsafe")
    return raw


def _split_gh_include_output(stdout: str) -> tuple[int | None, str, str]:
    if not stdout.startswith("HTTP/"):
        return None, "", stdout
    body, status_code, headers_text = stdout.replace("\r\n", "\n"), None, ""
    for _ in range(5):
        if not (match := _HTTP_STATUS_LINE_RE.match(body)):
            break
        code = int(match.group(1))
        status_code = code if 100 <= code <= 599 else None
        header_block, body = body.split("\n\n", 1) if "\n\n" in body else (body, "")
        headers_text = header_block.split("\n", 1)[1] if "\n" in header_block else ""
    return status_code, headers_text, body


def _api_message(data: Any) -> str:
    return _redact_error(msg) if (isinstance(data, Mapping) and isinstance(msg := data.get("message"), str)) else ""


def _is_ref_422(resp: GitHubApiResponse, phrase: str) -> bool:
    return resp.status_code == 422 and phrase in _api_message(resp.data).lower()


def _extract_ref_sha(entry: Mapping[str, Any]) -> str | None:
    obj = entry.get("object")
    sha = obj.get("sha") if isinstance(obj, Mapping) else None
    return sha if isinstance(sha, str) and _SHA_RE.fullmatch(sha) else None


def _matches_created_ref(resp: GitHubApiResponse, expected_ref: str, expected_sha: str) -> bool:
    return resp.status_code == 201 and not resp.error and isinstance(resp.data, Mapping) and resp.data.get("ref") == expected_ref and _extract_ref_sha(resp.data) == expected_sha


def _base_payload(action: str, repo: str, task_id: str, claim_ref: str, **extra: Any) -> dict[str, Any]:
    return {"schema": CLAIM_REF_SCHEMA, "action": action, "repo": repo, "task_id": task_id, "claim_ref": claim_ref, "grants_execution_authority": False, "grants_merge_authority": False, **extra}


def _require_200(resp: GitHubApiResponse, expect_type: type[Any], context: str) -> Any:
    if resp.status_code != 200 or resp.error or not isinstance(resp.data, expect_type):
        raise ClaimRefError("GITHUB_API_ERROR", f"{context}: {_redact_error(resp.error) if resp.error else f'HTTP {resp.status_code}'}", http_status=resp.status_code)
    return resp.data


def _parse_ref_entries(entries: list[Any], expected_prefix: str, context: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(ref := entry.get("ref"), str) or not ref.startswith(expected_prefix) or ref in parsed:
            raise ClaimRefError("GITHUB_API_ERROR", f"{context}: malformed, unexpected, or duplicate ref entry in GitHub API response")
        if (sha := _extract_ref_sha(entry)) is None:
            raise ClaimRefError("GITHUB_API_ERROR", f"{context}: missing or invalid SHA for ref")
        parsed[ref] = sha
    return parsed


def default_github_api(method: str, path: str, body: Mapping[str, Any] | None = None, *, timeout: float = DEFAULT_API_TIMEOUT) -> GitHubApiResponse:
    """Invoke GitHub REST API via ``gh api --include`` without shell interpolation."""
    norm_method = method.strip().upper()
    if norm_method not in {"GET", "POST", "DELETE"}:
        raise ClaimRefError("GITHUB_API_ERROR", "unsupported HTTP method")
    if not isinstance(path, str) or not path.isascii() or any(c.isspace() or ord(c) < 32 or c in "?#" for c in path) or ".." in path:
        raise ClaimRefError("GITHUB_API_ERROR", "invalid GitHub API path")
    endpoint = path.lstrip("/")
    if not endpoint.startswith("repos/"):
        raise ClaimRefError("GITHUB_API_ERROR", "GitHub API path must target repos/...")
    if not (gh_path := shutil.which("gh")):
        raise ClaimRefError("GH_NOT_FOUND", "gh CLI not found on PATH")
    argv = [gh_path, "api", "--hostname", "github.com", "--include", "--method", norm_method, endpoint, *(["--input", "-"] if body is not None else [])]
    try:
        proc = subprocess.run(argv, shell=False, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout, input=json.dumps(body) if body is not None else None)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ClaimRefError("GITHUB_API_ERROR", f"gh api {norm_method} failed: {exc.__class__.__name__}") from exc

    status_code, headers_text, resp_body = _split_gh_include_output(proc.stdout or "")
    parsed: Any = None
    if resp_body.strip():
        try:
            parsed = json.loads(resp_body)
        except json.JSONDecodeError:
            parsed = None
    if status_code is None:
        match = _STDERR_HTTP_STATUS_RE.search(proc.stderr or "") if proc.returncode != 0 else None
        if match and (err_code := int(match.group(1))) >= 400:
            status_code = err_code
        else:
            return GitHubApiResponse(status_code=0, data=None, error="missing HTTP status header in gh api response")
    error = None
    if status_code == 204 and resp_body.strip():
        error = "unexpected response body for HTTP 204"
    elif status_code == 200 and _LINK_NEXT_RE.search(headers_text):
        error = "truncated paginated GitHub API response"
    elif proc.returncode != 0 or status_code >= 400 or status_code == 0:
        msg = _api_message(parsed)
        error = _redact_error(f"HTTP {status_code}: {msg}" if (status_code and msg) else (f"HTTP {status_code}" if status_code else f"gh api exited {proc.returncode}"))
    return GitHubApiResponse(status_code=status_code, data=parsed, error=error)


def _resolve_default_branch_sha(repo: str, api_call: GitHubApiFn) -> str:
    default_branch = _validate_branch_name(_require_200(api_call("GET", f"/repos/{repo}", None), Mapping, f"failed to resolve default branch for {repo}").get("default_branch"))
    ref_data = _require_200(api_call("GET", f"/repos/{repo}/git/ref/heads/{url_quote(default_branch, safe='/')}", None), Mapping, f"failed to resolve HEAD SHA for {repo}@{default_branch}")
    if ref_data.get("ref") != f"refs/heads/{default_branch}":
        raise ClaimRefError("GITHUB_API_ERROR", f"unexpected ref returned for {repo}@{default_branch}")
    return validate_sha(_extract_ref_sha(ref_data), label="resolved base_sha")


def create_claim(
    *, repo: str, task_id: str, vendor: str, base_sha: str | None = None,
    create_branch: bool = True, apply: bool = False, api_call: GitHubApiFn | None = None,
) -> dict[str, Any]:
    """Preview or create atomic ``cm-claim/<task-id>`` and optional ``<vendor>/<task-id>``."""
    valid_repo, valid_task_id = validate_repo(repo), validate_task_id(task_id)
    canonical_vendor, vendor_family = validate_vendor(vendor)
    caller = default_github_api if api_call is None else api_call
    resolved_sha = validate_sha(base_sha) if base_sha is not None else _resolve_default_branch_sha(valid_repo, caller)
    claim_ref = f"refs/heads/{CLAIM_PREFIX}/{valid_task_id}"
    branch_ref = f"refs/heads/{canonical_vendor}/{valid_task_id}" if create_branch else None
    res = _base_payload("create", valid_repo, valid_task_id, claim_ref, vendor=canonical_vendor, vendor_family=vendor_family, base_sha=resolved_sha, branch_ref=branch_ref, create_branch=create_branch)
    if not apply:
        return {**res, "status": "preview", "applied": False, "claimed": False}
    claim_resp = caller("POST", f"/repos/{valid_repo}/git/refs", {"ref": claim_ref, "sha": resolved_sha})
    if _is_ref_422(claim_resp, "reference already exists"):
        return {**res, "status": "already_claimed", "applied": True, "claimed": False, "http_status": 422, "branch_created": False, "branch_already_exists": False}
    if not _matches_created_ref(claim_resp, claim_ref, resolved_sha):
        raise ClaimRefError("GITHUB_API_ERROR", f"failed to create claim ref {claim_ref}: {claim_resp.error or f'unverified HTTP {claim_resp.status_code}'}", http_status=claim_resp.status_code)
    res.update(status="claimed", applied=True, claimed=True, http_status=201, branch_created=False, branch_already_exists=False)
    if not create_branch or branch_ref is None:
        return res
    try:
        branch_resp = caller("POST", f"/repos/{valid_repo}/git/refs", {"ref": branch_ref, "sha": resolved_sha})
    except ClaimRefError as exc:
        res.update(status="claimed_branch_failed", branch_http_status=exc.http_status, branch_error=_redact_error(exc.message))
        return res
    res["branch_http_status"] = branch_resp.status_code
    if _matches_created_ref(branch_resp, branch_ref, resolved_sha):
        res.update(branch_created=True, branch_sha=resolved_sha, branch_matches_base_sha=True)
    elif _is_ref_422(branch_resp, "reference already exists"):
        res["branch_already_exists"] = True
        try:
            existing = _require_200(caller("GET", f"/repos/{valid_repo}/git/ref/heads/{canonical_vendor}/{valid_task_id}", None), Mapping, f"failed to verify existing branch {branch_ref}")
            if existing.get("ref") != branch_ref:
                raise ClaimRefError("GITHUB_API_ERROR", f"unexpected ref returned while verifying {branch_ref}")
            existing_sha = validate_sha(_extract_ref_sha(existing), label="existing branch sha")
        except ClaimRefError as exc:
            res.update(status="claimed_branch_failed", branch_error=_redact_error(exc.message))
            return res
        res.update(branch_sha=existing_sha, branch_matches_base_sha=(existing_sha == resolved_sha))
        if existing_sha != resolved_sha:
            res.update(status="claimed_branch_diverged", branch_error=f"existing branch {branch_ref} is at {existing_sha}, not base_sha {resolved_sha}")
    else:
        res.update(status="claimed_branch_failed", branch_error=_redact_error(branch_resp.error or f"unverified HTTP {branch_resp.status_code}"))
    return res


def inspect_claim(*, repo: str, task_id: str, api_call: GitHubApiFn | None = None) -> dict[str, Any]:
    """Read-only inspection of ``cm-claim/<task-id>`` and paired ``<vendor>/<task-id>`` branches."""
    valid_repo, valid_task_id = validate_repo(repo), validate_task_id(task_id)
    caller = default_github_api if api_call is None else api_call
    claim_ref = f"refs/heads/{CLAIM_PREFIX}/{valid_task_id}"
    claim_path = f"/repos/{valid_repo}/git/matching-refs/heads/{CLAIM_PREFIX}/{valid_task_id}"
    claim_sha = _parse_ref_entries(_require_200(caller("GET", claim_path, None), list, f"failed to inspect claim ref {claim_ref}"), claim_ref, f"inspect {claim_ref}").get(claim_ref)
    vendor_branches: list[dict[str, Any]] = []
    for vendor, family in _CANONICAL_VENDORS:
        branch_name, branch_ref = f"{vendor}/{valid_task_id}", f"refs/heads/{vendor}/{valid_task_id}"
        matched = _parse_ref_entries(_require_200(caller("GET", f"/repos/{valid_repo}/git/matching-refs/heads/{branch_name}", None), list, f"failed to inspect branch ref {branch_ref}"), branch_ref, f"inspect {branch_ref}")
        if (sha := matched.get(branch_ref)) is not None:
            vendor_branches.append({"ref": branch_ref, "branch": branch_name, "vendor": vendor, "vendor_family": family, "sha": sha})
    if _parse_ref_entries(_require_200(caller("GET", claim_path, None), list, f"failed to inspect claim ref {claim_ref}"), claim_ref, f"inspect {claim_ref}").get(claim_ref) != claim_sha:
        raise ClaimRefError("CONCURRENT_REF_CHANGE", f"claim ref {claim_ref} changed during inspection; retry")
    staleness_hint = ("claim_without_branch" if not vendor_branches else ("zero_commits_ahead" if all(b["sha"] == claim_sha for b in vendor_branches) else "branch_sha_differs")) if claim_sha is not None else ("unclaimed_with_branches" if vendor_branches else "unclaimed")
    return _base_payload("status", valid_repo, valid_task_id, claim_ref, status="claimed" if claim_sha is not None else "unclaimed", claimed=claim_sha is not None, claim_sha=claim_sha, vendor_branches=vendor_branches, staleness_hint=staleness_hint)


def release_claim(*, repo: str, task_id: str, expected_sha: str | None = None, apply: bool = False, api_call: GitHubApiFn | None = None) -> dict[str, Any]:
    """Preview or delete ONLY ``refs/heads/cm-claim/<task-id>`` (best-effort precheck; REST DELETE is non-atomic)."""
    valid_repo, valid_task_id = validate_repo(repo), validate_task_id(task_id)
    valid_expected_sha = validate_sha(expected_sha, label="expected_sha") if expected_sha is not None else None
    claim_ref = f"refs/heads/{CLAIM_PREFIX}/{valid_task_id}"
    res = _base_payload("release", valid_repo, valid_task_id, claim_ref, expected_sha=valid_expected_sha, precheck_only_non_atomic=True, deletes_implementation_branches=False)
    if not apply:
        return {**res, "status": "preview", "applied": False, "released": False}
    caller = default_github_api if api_call is None else api_call
    if valid_expected_sha is not None:
        claim_path = f"/repos/{valid_repo}/git/matching-refs/heads/{CLAIM_PREFIX}/{valid_task_id}"
        live_sha = _parse_ref_entries(_require_200(caller("GET", claim_path, None), list, f"failed to verify claim ref {claim_ref}"), claim_ref, f"verify {claim_ref}").get(claim_ref)
        if live_sha is None:
            return {**res, "status": "not_found", "applied": True, "released": False, "live_sha": None}
        if live_sha != valid_expected_sha:
            return {**res, "status": "claim_sha_mismatch", "applied": True, "released": False, "live_sha": live_sha}
    resp = caller("DELETE", f"/repos/{valid_repo}/git/refs/heads/{CLAIM_PREFIX}/{valid_task_id}", None)
    if resp.status_code == 204 and resp.data is None and not resp.error:
        return {**res, "status": "released", "applied": True, "released": True, "http_status": 204}
    if _is_ref_422(resp, "reference does not exist"):
        return {**res, "status": "not_found", "applied": True, "released": False, "http_status": 422}
    raise ClaimRefError("GITHUB_API_ERROR", f"failed to release claim ref {claim_ref}: {resp.error or f'unverified HTTP {resp.status_code}'}", http_status=resp.status_code)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-mower claim", description="Manage vendor-independent cm-claim/<task-id> refs and <vendor>/<task-id> branches.", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, hlp in (("create", "Preview or create an atomic claim ref and optional vendor branch."), ("status", "Inspect claim ref and paired vendor branches (read-only)."), ("release", "Preview or delete ONLY cm-claim/<task-id> (owner-approved).")):
        p = sub.add_parser(name, help=hlp, allow_abbrev=False)
        p.add_argument("--repo", required=True, help="Target repository slug (owner/repo).")
        p.add_argument("--task-id", required=True, help="Safe lowercase task identifier.")
        if name == "create":
            p.add_argument("--vendor", required=True, help="Recognized builder vendor token.")
            p.add_argument("--base-sha", default=None, help="40-char lowercase base commit SHA (default: default branch HEAD).")
            p.add_argument("--no-branch", action="store_true", help="Create only cm-claim/<task-id> without <vendor>/<task-id>.")
        elif name == "release":
            p.add_argument("--expected-sha", default=None, help="Best-effort live-SHA pre-check (GitHub REST DELETE is non-atomic; owner-approved manual cleanup only, do not blind-retry).")
        if name in {"create", "release"}:
            p.add_argument("--apply", action="store_true", help="Execute GitHub Refs API writes (default: preview only).")
        p.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    return parser


def _format_text(payload: Mapping[str, Any]) -> str:
    action = payload["action"]
    lines = [f"Code Mower Claim ({action}: {payload['status']})", f"  Repo: {payload['repo']}", f"  Task ID: {payload['task_id']}", f"  Claim Ref: {payload['claim_ref']}"]
    if action == "create":
        lines.extend([f"  Vendor: {payload['vendor']} ({payload['vendor_family']})", f"  Base SHA: {payload['base_sha']}", f"  Branch Ref: {payload['branch_ref'] or 'skipped (--no-branch)'}"])
        if payload["applied"]:
            lines.append(f"  Branch Created: {payload.get('branch_created', False)} (already_exists={payload.get('branch_already_exists', False)})")
        if err := payload.get("branch_error"):
            lines.append(f"  Branch Error: {err}")
    elif action == "status":
        lines.extend([f"  Claim SHA: {payload['claim_sha'] or 'none'}", f"  Vendor Branches: {', '.join(b['branch'] for b in payload['vendor_branches']) or 'none'}", f"  Staleness Hint: {payload['staleness_hint']}"])
    elif action == "release":
        if payload.get("expected_sha"):
            lines.append(f"  Expected SHA: {payload['expected_sha']} (best-effort pre-check; non-atomic DELETE)")
        lines.append("  Deletes Implementation Branches: no")
    if action in {"create", "release"} and not payload["applied"]:
        lines.append("  Mode: preview (pass --apply to mutate GitHub refs)")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, *, api_call: GitHubApiFn | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "create":
            payload = create_claim(repo=args.repo, task_id=args.task_id, vendor=args.vendor, base_sha=args.base_sha, create_branch=not args.no_branch, apply=args.apply, api_call=api_call)
        elif args.command == "status":
            payload = inspect_claim(repo=args.repo, task_id=args.task_id, api_call=api_call)
        else:
            payload = release_claim(repo=args.repo, task_id=args.task_id, expected_sha=args.expected_sha, apply=args.apply, api_call=api_call)
    except ClaimRefError as exc:
        print(json.dumps({"schema": CLAIM_REF_SCHEMA, "error": {"code": exc.code, "message": exc.message}}, indent=2, sort_keys=True) if args.json else f"error [{exc.code}]: {exc.message}", file=sys.stdout if args.json else sys.stderr)
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True) if args.json else _format_text(payload), end="\n" if args.json else "")
    return 1 if payload["status"] in {"already_claimed", "claimed_branch_failed", "claimed_branch_diverged", "claim_sha_mismatch", "not_found"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
