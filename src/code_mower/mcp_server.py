#!/usr/bin/env python3
"""Strictly read-only MCP server exposing local audit verdicts (`audit_verdict_get`).

Designed for private and public repositories where builder agents need bounded,
minimized verdict metadata and findings without leaking code context to GitHub
or exposing raw transcripts, local filesystem paths, environment variables, or
tokens. Full review prose stays in the local artifact; titles apply best-effort
automated redaction and minimization. All mutation tools are intentionally out
of scope.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from . import __version__
from . import audit_publication
from .provider_runners.verdict_artifacts import (
    _safe_artifact_slug,
    _verdict_artifact_root,
    is_fixture_verdict_artifact,
    validate_audit_verdict_artifact_payload,
)

MCP_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18"})
MCP_VERDICT_SCHEMA = "code_mower.mcpAuditVerdict.v1"
TOOL_NAME = "audit_verdict_get"
MAX_REQUEST_LINE_BYTES = 64 * 1024
MAX_ARTIFACT_BYTES = 1024 * 1024
MAX_SCAN_FILES = 200

REPO_SLUG_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})$"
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


def _jsonrpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class ReadOnlyMcpServer:
    """Strictly read-only JSON-RPC 2.0 MCP server exposing only `audit_verdict_get`."""

    def __init__(self, *, cache_root: Path | str | None = None) -> None:
        self.cache_root = cache_root

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid Request")
        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message
        if not isinstance(method, str) or not method:
            return None if is_notification else _jsonrpc_error(request_id, -32600, "Invalid Request")

        if is_notification:
            return None

        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(request_id, -32602, "Invalid params")

        if method == "initialize":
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
            return _jsonrpc_result(request_id, {"tools": [AUDIT_VERDICT_GET_TOOL]})

        if method == "tools/call":
            if set(params) - {"name", "arguments", "_meta"}:
                return _jsonrpc_error(request_id, -32602, "Unexpected parameters in tools/call")
            tool_name = params.get("name")
            if tool_name != TOOL_NAME:
                return _jsonrpc_error(request_id, -32601, "Unknown or unsupported tool")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict) or set(arguments) != {"repo", "pr", "head_sha", "lane"}:
                return _jsonrpc_error(
                    request_id,
                    -32602,
                    "audit_verdict_get requires exact arguments: repo, pr, head_sha, lane",
                )
            try:
                result = audit_verdict_get(
                    repo=arguments["repo"],
                    pr=arguments["pr"],
                    head_sha=arguments["head_sha"],
                    lane=arguments["lane"],
                    cache_root=self.cache_root,
                )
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
                    "message": "internal verdict lookup failure",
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
            return _jsonrpc_result(
                request_id,
                {
                    "content": [{"type": "text", "text": json.dumps(result, sort_keys=True)}],
                    "structuredContent": result,
                    "isError": False,
                },
            )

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="code-mower mcp",
        description="Read-only MCP server and local verdict lookup for Code Mower.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_cmd = subparsers.add_parser(
        "serve",
        help="Run the strictly read-only MCP server over stdio (exposes audit_verdict_get only).",
    )
    serve_cmd.add_argument(
        "--verdict-dir",
        default=None,
        help="Optional verdict cache root directory (defaults to CODE_MOWER_VERDICT_ARTIFACT_DIR or ~/.cache/code-mower-audits/verdicts).",
    )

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
        server = ReadOnlyMcpServer(cache_root=args.verdict_dir)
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
