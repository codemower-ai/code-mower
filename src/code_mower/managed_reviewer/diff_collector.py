"""API-only ephemeral PR diff collector with fail-closed completeness and redaction."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import hashlib
from http.client import HTTPException
import json
from pathlib import PurePosixPath
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_GITHUB_PR_FILES = 3000
MAX_GITHUB_COMPARE_FILES = 300
MAX_HTTP_RESPONSE_BYTES = 10_000_000

_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_NEXT_LINK_RE = re.compile(r'<([^>]+)>[^,]*;\s*rel="?next"?')
_PEM_BEGIN_RE = re.compile(r"-{5}BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-{5}")
_PEM_END_RE = re.compile(r"-{5}END (?:[A-Z0-9 ]+ )?PRIVATE KEY-{5}")
_PEM_BODY_RE = re.compile(r"^(?:[A-Za-z0-9+/]{64,}={0,2}|[A-Za-z0-9+/]{4,}={1,2}|(?:Proc-Type|DEK-Info):[^\r\n]*|)$")
_PEM_TAIL_RE = re.compile(r"^[A-Za-z0-9+/]{4,63}$")
_ESCAPED_EOL_RE = re.compile(r"(?:\\r|\\n)+")
_PEM_END_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_+/=-])([A-Za-z0-9+/]{4,}={0,2})(?![A-Za-z0-9_+/=])")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$", re.ASCII)
_COMPARE_STATUSES = frozenset({"ahead", "behind", "diverged", "identical"})

_IGNORED_LOCKFILES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock",
    "poetry.lock", "cargo.lock", "gemfile.lock", "go.sum",
})
_VENDORED_DIRS = frozenset({"vendor", "node_modules", "third_party"})
_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".tar", ".gz",
    ".tgz", ".whl", ".jar", ".wasm", ".so", ".dylib", ".dll", ".exe", ".bin", ".pyc",
    ".o", ".a", ".ttf", ".otf", ".woff", ".woff2", ".mp3", ".mp4", ".mov", ".sqlite",
    ".db", ".parquet", ".pkl",
})
_INLINE_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|"
            r"sk-ant-[A-Za-z0-9_-]{16,}|sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{16})\b"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"(?i)\b(Bearer[ \t]+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[REDACTED]"),
)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DiffFile:
    filename: str
    status: str
    patch: str
    patch_sha256: str
    previous_filename: str | None = None


@dataclass(frozen=True, slots=True)
class CollectedDiff:
    status: str
    reason: str | None = None
    files: tuple[DiffFile, ...] = ()
    skipped_files: int = 0
    total_diff_bytes: int = 0
    estimated_tokens: int = 0
    redaction_count: int = 0
    diff_identity: str | None = None
    head_sha: str | None = None
    skipped_paths: tuple[str, ...] = ()
    base_sha: str | None = None


HttpTransport = Callable[[str, str, Mapping[str, str], bytes | None, float], HttpResponse]


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_https_url(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme == "https" and bool(p.netloc) and p.username is None and p.password is None


def strict_json_loads(raw: str) -> Any:
    """Parse JSON while rejecting duplicate object keys."""

    def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate_json_key")
            obj[key] = value
        return obj

    return json.loads(raw, object_pairs_hook=_no_duplicates)


def default_http_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> HttpResponse:
    if not is_https_url(url):
        raise ValueError("Only HTTPS endpoints with an explicit host are permitted")
    req = Request(url, data=body, headers=dict(headers), method=method)
    try:
        with build_opener(_NoRedirectHandler()).open(req, timeout=timeout) as resp:
            data = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(data) > MAX_HTTP_RESPONSE_BYTES:
                raise ValueError("response_too_large")
            return HttpResponse(resp.status, data, dict(resp.headers.items()))
    except HTTPError as exc:
        return HttpResponse(
            exc.code,
            exc.read(MAX_HTTP_RESPONSE_BYTES),
            dict(exc.headers.items()) if exc.headers else {},
        )


def _redact_pem_inline(segment: str) -> tuple[str, int, bool]:
    """Redact zero or more inline PEM blocks in O(n) and report if an unclosed BEGIN remains."""
    parts: list[str] = []
    pos = count = 0
    while begin := _PEM_BEGIN_RE.search(segment, pos):
        count += 1
        parts.append(segment[pos : begin.start()])
        parts.append("[REDACTED_PRIVATE_KEY]")
        end = _PEM_END_RE.search(segment, begin.end())
        if end is None:
            return "".join(parts), count, True
        pos = end.end()
    parts.append(segment[pos:])
    return "".join(parts), count, False


def _redact_before_pem_end(before_seg: str, *, had_chunk: bool) -> tuple[str, int, bool, bool]:
    """Redact PEM key material before an END marker in O(n) while preserving code."""
    cleaned, inline_count, opened = _redact_pem_inline(before_seg)
    if opened:
        residual = cleaned.replace("[REDACTED_PRIVATE_KEY]", "").strip()
        return (cleaned, inline_count, True, False) if residual else ("", inline_count, False, True)
    kept: list[str] = []
    quotes = {"'", '"', "`"}
    for seg in _ESCAPED_EOL_RE.split(cleaned):
        stripped = seg.strip()
        if not stripped:
            continue
        if _PEM_BODY_RE.match(stripped) or (had_chunk and len(stripped) % 4 == 0 and _PEM_TAIL_RE.match(stripped)):
            if len(stripped) >= 64:
                had_chunk = True
            continue

        def _repl_token(match: re.Match[str], *, _seg: str = seg, _stripped: str = stripped) -> str:
            nonlocal had_chunk
            tok = match.group(1)
            n = len(tok)
            if n >= 64:
                had_chunk = True
                return "[REDACTED_PRIVATE_KEY]"
            if n % 4 != 0:
                return tok
            prev_ch = _seg[match.start() - 1] if match.start() > 0 else ""
            next_ch = _seg[match.end()] if match.end() < len(_seg) else ""
            if tok.endswith("=="):
                return "[REDACTED_PRIVATE_KEY]"
            if tok.endswith("="):
                if next_ch not in quotes or prev_ch in quotes:
                    return "[REDACTED_PRIVATE_KEY]"
                return tok
            in_quotes_or_bare = (prev_ch == "" or prev_ch in quotes) and (next_ch == "" or next_ch in quotes)
            if not (in_quotes_or_bare or tok == _stripped):
                return tok
            if had_chunk:
                return "[REDACTED_PRIVATE_KEY]"
            has_b64_mix = any(c.isdigit() or c in "+/" for c in tok) or (
                any(c.isupper() for c in tok) and any(c.islower() for c in tok)
            )
            if n >= 8 and has_b64_mix:
                return "[REDACTED_PRIVATE_KEY]"
            return tok

        seg_redacted = _PEM_END_TOKEN_RE.sub(_repl_token, seg)
        if seg_redacted.replace("[REDACTED_PRIVATE_KEY]", "").strip():
            kept.append(seg_redacted)
    if not kept:
        return "", inline_count, False, True
    joined = " ".join(kept)
    return joined, inline_count, joined.rstrip().endswith("[REDACTED_PRIVATE_KEY]"), False


def redact_secrets(text: str) -> tuple[str, int]:
    """Redact high-confidence credentials in O(n) time without hiding surrounding code."""
    out_lines: list[str] = []
    in_pem = saw_pem_chunk = False
    total = 0
    for line in text.splitlines(keepends=True):
        eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: len(line) - len(eol)]
        prefix = body[0] if body and body[0] in "+- " else ""
        inner = body[len(prefix) :].strip()
        if in_pem:
            end = _PEM_END_RE.search(body)
            if end:
                had_chunk = saw_pem_chunk
                in_pem = saw_pem_chunk = False
                before_redacted, before_count, before_opened, before_is_pem = _redact_before_pem_end(
                    body[len(prefix) : end.start()], had_chunk=had_chunk
                )
                rest, count, opened = _redact_pem_inline(body[end.end() :])
                total += before_count + count
                in_pem = opened
                if not before_is_pem:
                    marker = "" if before_opened else "[REDACTED_PRIVATE_KEY]"
                    out_lines.append(f"{prefix}{before_redacted}{marker}{rest}{eol}")
                elif rest_stripped := rest.strip():
                    out_lines.append(f"{prefix}{rest_stripped}{eol}")
                continue
            if _PEM_BODY_RE.match(inner):
                if len(inner) >= 64:
                    saw_pem_chunk = True
                continue
            if saw_pem_chunk and len(inner) % 4 == 0 and _PEM_TAIL_RE.match(inner):
                continue
            in_pem = saw_pem_chunk = False
        redacted_body, count, opened = _redact_pem_inline(body)
        if count:
            total += count
            in_pem, saw_pem_chunk = opened, False
            out_lines.append(f"{redacted_body}{eol}")
            continue
        out_lines.append(line)

    redacted = "".join(out_lines)
    for pattern, replacement in _INLINE_SECRET_PATTERNS:
        redacted, count = pattern.subn(replacement, redacted)
        total += count
    return redacted, total


def _is_env_secret_path(filename: str) -> bool:
    name = PurePosixPath(filename.replace("\\", "/")).name.lower()
    return name == ".env" or name.startswith(".env.")


def _path_is_ignored(filename: str) -> bool:
    path = PurePosixPath(filename.replace("\\", "/"))
    name = path.name.lower()
    if name in _IGNORED_LOCKFILES or _is_env_secret_path(filename) or path.suffix.lower() in _BINARY_SUFFIXES:
        return True
    return any(part.lower() in _VENDORED_DIRS for part in path.parts[:-1])


def is_ignored_diff_path(filename: str, entry: Mapping[str, Any] | None = None) -> bool:
    """Return True for binaries, lockfiles, vendored trees, and .env* secret files."""
    prev = entry.get("previous_filename") if entry else None
    if isinstance(prev, str) and prev and not _path_is_ignored(prev):
        return False
    return (bool(entry) and entry.get("binary") is True) or _path_is_ignored(filename)


def _patch_matches_line_counts(raw_patch: str, entry: Mapping[str, Any]) -> bool:
    add, dele, chg = entry.get("additions"), entry.get("deletions"), entry.get("changes")
    if not (is_strict_int(add) and is_strict_int(dele) and is_strict_int(chg) and add >= 0 and dele >= 0 and chg == add + dele):
        return False
    if add == 0 and dele == 0:
        return raw_patch == ""
    in_hunk = False
    counted_add = counted_del = exp_old = exp_new = hunk_old = hunk_new = prev_old_end = prev_new_end = cum_delta = 0
    lines = (raw_patch[:-1] if raw_patch.endswith("\n") else raw_patch).split("\n")
    for line in lines:
        if m := _HUNK_HEADER_RE.match(line):
            old_start, next_old = int(m.group(1)), int(m.group(2)) if m.group(2) is not None else 1
            new_start, next_new = int(m.group(3)), int(m.group(4)) if m.group(4) is not None else 1
            if (next_old == 0 and next_new == 0) or (next_old > 0 and old_start < 1) or (next_new > 0 and new_start < 1):
                return False
            if in_hunk and (hunk_old != exp_old or hunk_new != exp_new or old_start < prev_old_end or new_start < prev_new_end):
                return False
            zero_adj = 1 if next_old == 0 else (-1 if next_new == 0 else 0)
            if new_start - old_start != cum_delta + zero_adj:
                return False
            in_hunk, exp_old, exp_new, hunk_old, hunk_new = True, next_old, next_new, 0, 0
            prev_old_end, prev_new_end = old_start + next_old, new_start + next_new
            cum_delta += next_new - next_old
        elif not in_hunk:
            return False
        elif line.startswith("+"):
            counted_add += 1
            hunk_new += 1
        elif line.startswith("-"):
            counted_del += 1
            hunk_old += 1
        elif line.startswith(" "):
            hunk_old += 1
            hunk_new += 1
        elif line != "\\ No newline at end of file":
            return False
    return in_hunk and hunk_old == exp_old and hunk_new == exp_new and counted_add == add and counted_del == dele


def _fetch_pr_metadata(
    pr_url: str, headers: Mapping[str, str], transport: HttpTransport, timeout: float
) -> tuple[str, str | None, int, int | None] | None:
    try:
        resp = transport("GET", pr_url, headers, None, timeout)
        data = strict_json_loads(resp.body.decode("utf-8")) if resp.status_code == 200 else None
    except (URLError, HTTPException, OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    head, base = data.get("head"), data.get("base")
    sha = head.get("sha") if isinstance(head, Mapping) else None
    base_sha = base.get("sha") if isinstance(base, Mapping) else None
    repo_obj = base.get("repo") if isinstance(base, Mapping) else None
    repo_id = repo_obj.get("id") if isinstance(repo_obj, Mapping) else None
    changed = data.get("changed_files")
    if not (isinstance(sha, str) and _SHA_RE.match(sha) and is_strict_int(changed) and changed >= 0):
        return None
    if base_sha is not None and not (isinstance(base_sha, str) and _SHA_RE.match(base_sha)):
        return None
    if repo_id is not None and not (is_strict_int(repo_id) and repo_id > 0):
        return None
    return sha, base_sha, changed, repo_id


@dataclass(slots=True)
class _DiffAcc:
    head_sha: str
    base_sha: str | None
    max_diff_bytes: int
    max_files: int
    max_input_tokens: int
    removed_refs: frozenset[str]
    other_refs: frozenset[str]
    seen_files: set[str] = field(default_factory=set)
    included: list[DiffFile] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    total_bytes: int = 0
    estimated_tokens: int = 0
    redactions: int = 0

    def fail(self, reason: str) -> CollectedDiff:
        return CollectedDiff("incomplete", reason, (), len(self.skipped_paths), self.total_bytes, self.estimated_tokens, self.redactions, None, self.head_sha, tuple(sorted(self.skipped_paths)), self.base_sha)

    def ingest(self, entries: list[Any]) -> CollectedDiff | None:
        for entry in entries:
            fn, st = (entry.get("filename"), entry.get("status")) if isinstance(entry, Mapping) else (None, None)
            if not (isinstance(fn, str) and fn and isinstance(st, str) and st) or fn in self.seen_files:
                return self.fail("diff_unavailable")
            if "truncated" in entry and entry["truncated"] is not False:
                return self.fail("omitted_patch" if entry["truncated"] is True else "diff_unavailable")
            prev = entry.get("previous_filename")
            if st == "renamed" and not (isinstance(prev, str) and prev):
                return self.fail("diff_unavailable")
            prev_str = prev if isinstance(prev, str) and prev else None
            if prev_str and (_is_env_secret_path(fn) != _is_env_secret_path(prev_str)):
                return self.fail("diff_unavailable")
            if isinstance(contents_url := entry.get("contents_url"), str):
                try:
                    refs = parse_qs(urlparse(contents_url).query).get("ref")
                except ValueError:
                    return self.fail("diff_unavailable")
                if refs and refs[0].lower() not in (self.removed_refs if st == "removed" else self.other_refs):
                    return self.fail("diff_unavailable")
            self.seen_files.add(fn)
            if is_ignored_diff_path(fn, entry):
                self.skipped_paths.append(fn)
                continue
            raw_patch = entry.get("patch")
            zero_change = st in {"renamed", "modified"} and all(is_strict_int(entry.get(k)) and entry.get(k) == 0 for k in ("changes", "additions", "deletions"))
            if raw_patch is None:
                if not zero_change:
                    return self.fail("omitted_patch")
                raw_patch = ""
            elif not isinstance(raw_patch, str) or (raw_patch == "" and not zero_change):
                return self.fail("omitted_patch")
            if "\x00" in raw_patch:
                return self.fail("diff_unavailable")
            if not _patch_matches_line_counts(raw_patch, entry):
                return self.fail("omitted_patch")
            if len(self.included) >= self.max_files:
                return self.fail("too_many_files")
            redacted, count = redact_secrets(raw_patch)
            self.redactions += count
            self.total_bytes += max(len(raw_patch.encode("utf-8")), len(redacted.encode("utf-8")))
            rename_len = (len(prev_str) + 6) if prev_str else 0
            self.estimated_tokens += (len(fn) + len(st) + rename_len + len(redacted) + 19) // 4
            if self.total_bytes > self.max_diff_bytes or self.estimated_tokens > self.max_input_tokens:
                return self.fail("diff_too_large" if self.total_bytes > self.max_diff_bytes else "token_cap_exceeded")
            self.included.append(DiffFile(fn, st, redacted, hashlib.sha256(raw_patch.encode("utf-8")).hexdigest(), prev_str))
        return None

    def finalize(self) -> CollectedDiff:
        identity_obj = {"head_sha": self.head_sha, "base_sha": self.base_sha or "", "files": sorted((f.filename, f.status, f.patch_sha256, f.previous_filename or "") for f in self.included), "skipped": sorted(self.skipped_paths)}
        diff_id = hashlib.sha256(json.dumps(identity_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
        return CollectedDiff("complete", None, tuple(self.included), len(self.skipped_paths), self.total_bytes, self.estimated_tokens, self.redactions, diff_id, self.head_sha, tuple(sorted(self.skipped_paths)), self.base_sha)


def collect_api_pr_diff(
    *, owner: str, repo: str, pr_number: int, head_sha: str | None = None,
    github_token: str | None = None, max_diff_bytes: int = 1_500_000, max_files: int = 100,
    max_input_tokens: int = 100_000, max_pages: int = 30, api_base: str = "https://api.github.com",
    transport: HttpTransport = default_http_transport, timeout: float = 15.0,
) -> CollectedDiff:
    """Collect a head-bound PR diff strictly in memory via GitHub REST API."""
    if any(not is_strict_int(v) or v <= 0 for v in (max_diff_bytes, max_files, max_input_tokens, max_pages)):
        raise ValueError("diff limits must be positive integers")
    valid_target = (
        _SLUG_RE.match(owner) and _SLUG_RE.match(repo) and owner not in {".", ".."} and repo not in {".", ".."}
        and is_strict_int(pr_number) and pr_number > 0 and is_https_url(api_base)
        and (head_sha is None or (isinstance(head_sha, str) and bool(_SHA_RE.match(head_sha))))
    )
    if not valid_target:
        return CollectedDiff("incomplete", "diff_unavailable")

    base = urlparse(api_base)
    origin, base_path = (base.scheme, base.netloc), base.path.rstrip("/")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-store"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    pr_url = f"{api_base.rstrip('/')}/repos/{owner}/{repo}/pulls/{pr_number}"
    pr_meta = _fetch_pr_metadata(pr_url, headers, transport, timeout)
    if pr_meta is None:
        return CollectedDiff("incomplete", "diff_unavailable")
    resolved_sha, base_sha, expected_changed_files, repo_id = pr_meta
    if head_sha is not None and resolved_sha != head_sha:
        return CollectedDiff("incomplete", "diff_unavailable")
    if expected_changed_files > MAX_GITHUB_PR_FILES:
        return CollectedDiff("incomplete", "too_many_files", head_sha=resolved_sha)

    allowed_paths = {f"{base_path}/repos/{owner}/{repo}/pulls/{pr_number}/files"}
    if repo_id is not None:
        allowed_paths.add(f"{base_path}/repositories/{repo_id}/pulls/{pr_number}/files")

    next_url: str | None = f"{pr_url}/files?per_page=100&page=1"
    seen_urls: set[str] = set()
    pages = 0
    acc = _DiffAcc(resolved_sha, base_sha, max_diff_bytes, max_files, max_input_tokens, frozenset({resolved_sha.lower(), *({base_sha.lower()} if base_sha else set())}), frozenset({resolved_sha.lower()}))
    fail = acc.fail

    while next_url is not None:
        if not next_url or next_url in seen_urls:
            return fail("diff_unavailable")
        if pages >= max_pages:
            return fail("too_many_files")
        seen_urls.add(next_url)
        pages += 1
        try:
            resp = transport("GET", next_url, headers, None, timeout)
            payload = strict_json_loads(resp.body.decode("utf-8")) if resp.status_code == 200 else None
        except (URLError, HTTPException, OSError, ValueError, UnicodeDecodeError):
            return fail("diff_unavailable")
        if resp.status_code != 200 or not isinstance(payload, list):
            return fail("diff_too_large" if resp.status_code == 406 else "diff_unavailable")
        if failed := acc.ingest(payload):
            return failed
        match = _NEXT_LINK_RE.search(next((v for k, v in resp.headers.items() if k.lower() == "link"), ""))
        next_url = match.group(1) if match else None
        if next_url:
            try:
                cand = urlparse(next_url)
            except ValueError:
                return fail("diff_unavailable")
            if (cand.scheme, cand.netloc) != origin or cand.path not in allowed_paths:
                return fail("diff_unavailable")

    after_meta = _fetch_pr_metadata(pr_url, headers, transport, timeout)
    if after_meta is None or after_meta != pr_meta or len(acc.seen_files) != expected_changed_files:
        return fail("diff_unavailable")
    return acc.finalize()


def collect_api_compare_diff(
    *, owner: str, repo: str, pr_number: int, base_sha: str, head_sha: str,
    github_token: str | None = None, max_diff_bytes: int = 1_500_000, max_files: int = 100,
    max_input_tokens: int = 100_000, api_base: str = "https://api.github.com",
    transport: HttpTransport = default_http_transport, timeout: float = 15.0,
) -> CollectedDiff:
    """Collect an immutable (base_sha...head_sha) compare diff strictly in memory via GitHub REST API."""
    if any(not is_strict_int(v) or v <= 0 for v in (max_diff_bytes, max_files, max_input_tokens)):
        raise ValueError("diff limits must be positive integers")
    valid_target = (
        isinstance(owner, str) and isinstance(repo, str) and _SLUG_RE.match(owner) and _SLUG_RE.match(repo)
        and owner not in {".", ".."} and repo not in {".", ".."} and is_strict_int(pr_number) and pr_number > 0
        and is_https_url(api_base) and isinstance(base_sha, str) and bool(_FULL_SHA_RE.fullmatch(base_sha))
        and isinstance(head_sha, str) and bool(_FULL_SHA_RE.fullmatch(head_sha))
    )
    if not valid_target:
        return CollectedDiff("incomplete", "diff_unavailable")

    def fail(reason: str) -> CollectedDiff:
        return CollectedDiff("incomplete", reason, head_sha=head_sha, base_sha=base_sha)

    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "Cache-Control": "no-store"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"
    try:
        resp = transport("GET", f"{api_base.rstrip('/')}/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}", headers, None, timeout)
        payload = strict_json_loads(resp.body.decode("utf-8")) if resp.status_code == 200 else None
    except (URLError, HTTPException, OSError, ValueError, UnicodeDecodeError):
        return fail("diff_unavailable")
    if resp.status_code in {404, 422, 406}:
        return fail("diff_too_large" if resp.status_code == 406 else "sha_unavailable")
    if resp.status_code != 200 or not isinstance(payload, Mapping):
        return fail("diff_unavailable")
    status, bc = payload.get("status"), payload.get("base_commit")
    if not (isinstance(status, str) and status in _COMPARE_STATUSES and isinstance(bc, Mapping) and isinstance(bc.get("sha"), str) and bc["sha"].lower() == base_sha.lower()):
        return fail("diff_unavailable")
    if "truncated" in payload and payload["truncated"] is not False:
        return fail("diff_truncated" if payload["truncated"] is True else "diff_unavailable")
    if "files" not in payload or payload["files"] is None:
        return fail("diff_truncated")
    files = payload["files"]
    if not isinstance(files, list) or len(files) >= MAX_GITHUB_COMPARE_FILES:
        return fail("too_many_files" if isinstance(files, list) else "diff_unavailable")

    base_p, has_url = urlparse(api_base), False
    if "url" in payload:
        raw_u = payload["url"]
        cand = urlparse(raw_u) if isinstance(raw_u, str) and is_https_url(raw_u) else None
        exp_path = f"{base_p.path.rstrip('/')}/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}".lower()
        if cand is None or (cand.scheme, cand.netloc) != (base_p.scheme, base_p.netloc) or cand.path.lower() != exp_path or cand.params or cand.query or cand.fragment:
            return fail("diff_unavailable")
        has_url = True
    commits, total_commits = payload.get("commits"), payload.get("total_commits")
    if not isinstance(commits, list) or not is_strict_int(total_commits) or total_commits < len(commits) or any(not isinstance(c, Mapping) or not isinstance(c.get("sha"), str) or not _FULL_SHA_RE.fullmatch(c["sha"]) for c in commits):
        return fail("diff_unavailable")
    if total_commits > len(commits):
        return fail("diff_truncated")
    ahead_by, behind_by = payload.get("ahead_by"), payload.get("behind_by")
    if ("ahead_by" in payload and (not is_strict_int(ahead_by) or ahead_by != total_commits)) or ("behind_by" in payload and (not is_strict_int(behind_by) or (behind_by != 0 if status in {"ahead", "identical"} else behind_by <= 0))):
        return fail("diff_unavailable")
    if commits:
        if commits[-1]["sha"].lower() != head_sha.lower() or status in {"identical", "behind"} or base_sha.lower() == head_sha.lower():
            return fail("diff_unavailable")
    elif files or status not in {"identical", "behind"} or not has_url or (status == "identical" and base_sha.lower() != head_sha.lower()):
        return fail("diff_unavailable")
    mb_sha: str | None = None
    if "merge_base_commit" in payload:
        mb = payload["merge_base_commit"]
        if not (isinstance(mb, Mapping) and isinstance(mb.get("sha"), str) and _FULL_SHA_RE.fullmatch(mb["sha"])) or (status == "ahead" and mb["sha"].lower() != base_sha.lower()):
            return fail("diff_unavailable")
        mb_sha = mb["sha"]
    acc = _DiffAcc(head_sha, base_sha, max_diff_bytes, max_files, max_input_tokens, frozenset({head_sha.lower(), base_sha.lower(), *({mb_sha.lower()} if mb_sha else set())}), frozenset({head_sha.lower()}))
    return acc.ingest(files) or acc.finalize()
