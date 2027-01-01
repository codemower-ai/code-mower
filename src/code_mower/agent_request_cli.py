"""Preview-by-default / --apply CLI helpers for code_mower.agentRequest.v1 comments."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from typing import Any

from . import agent_requests as ar, decisions, fleet_exec, mcp_observe_workspace as ws

ACTION_TO_KIND: Mapping[str, str] = {
    "create": "request", "ack": "ack", "progress": "progress", "respond": "response",
    "resolve": "resolve", "decline": "decline", "supersede": "supersede",
    "needs-owner": "needs_owner", "cancel": "cancel",
}
MAX_COMMENT_PAGES, _ROUNDTRIP_AUTHOR, _GH_TIMEOUT = 10, "code-mower-selfcheck", 30.0
_SPEC_STR_FIELDS = (
    "repo", "target_type", "verb", "from_agent", "to_agent", "to_vendor_family",
    "request_id", "head_sha", "resolved_head_sha", "decision_ref", "handoff_ref",
    "summary", "message", "created_at",
)
CommentFetcher = Callable[[str, int], Sequence[Mapping[str, Any]]]
CommentPoster = Callable[[str, int, str], Mapping[str, Any]]
ActorFetcher = Callable[[], str]


class AgentRequestCliError(ValueError):
    """Fail-closed validation or authorization error for agent-request CLI operations."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class AgentRequestSpec:
    action: str
    repo: str
    number: int
    verb: str
    from_agent: str
    to_agent: str
    target_type: str = "issue"
    to_vendor_family: str | None = None
    request_id: str | None = None
    revision: int = 1
    head_sha: str | None = None
    resolved_head_sha: str | None = None
    seq: int | None = None
    decision_ref: str | None = None
    handoff_ref: str | None = None
    summary: str | None = None
    message: str | None = None
    created_at: str | None = None


def _fail_if(cond: bool, reason: str, message: str) -> None:
    if cond:
        raise AgentRequestCliError(reason, message)


def _record_signature(rec: ar.AgentRequestRecord) -> tuple[Any, ...]:
    return (
        rec.verb, rec.from_agent, rec.to_vendor_family, rec.target.head_sha,
        rec.resolved_head_sha, rec.decision_ref, rec.handoff_ref, rec.summary,
    )


def _extract_comment_author(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    if isinstance(user, Mapping) and isinstance(user.get("login"), str):
        return user["login"].strip()
    return comment["author"].strip() if isinstance(comment.get("author"), str) else ""


def _gh_run(args: Sequence[str], *, stdin_text: str | None = None) -> str:
    if not (gh := shutil.which("gh")):
        raise RuntimeError("gh CLI is not installed")
    proc = subprocess.run(
        [gh, "api", "--hostname", "github.com", *args],
        shell=False, input=stdin_text, capture_output=True, text=True, check=False, timeout=_GH_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api failed: {ws.sanitize_untrusted_text(proc.stderr or f'exit {proc.returncode}', max_chars=160)}")
    return proc.stdout


def _gh_current_actor() -> str:
    if not (login := _gh_run(["user", "--jq", ".login"]).strip()):
        raise RuntimeError("failed to resolve authenticated GitHub actor")
    return login


def _gh_fetch_issue_comments(repo: str, number: int) -> list[dict[str, Any]]:
    comments, seen_ids = [], set()
    for page in range(1, MAX_COMMENT_PAGES + 1):
        try:
            raw = json.loads(_gh_run(["--method", "GET", f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}"]) or "null")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc
        if not isinstance(raw, list):
            raise RuntimeError("unexpected comments payload from GitHub API")
        for item in raw:
            if not isinstance(item, Mapping) or not isinstance(item.get("body"), str):
                raise RuntimeError("malformed comment entry from GitHub API")
            cid = item.get("id")
            if cid is None or cid not in seen_ids:
                if cid is not None:
                    seen_ids.add(cid)
                comments.append(dict(item))
        if len(raw) < 100:
            return comments
    raise RuntimeError(f"comment history exceeded {MAX_COMMENT_PAGES * 100} comments; refusing non-idempotent post")


def _gh_post_issue_comment(repo: str, number: int, body: str) -> dict[str, Any]:
    out = _gh_run(["--method", "POST", f"repos/{repo}/issues/{number}/comments", "--input", "-"], stdin_text=json.dumps({"body": body}))
    try:
        posted = json.loads(out)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc
    return {"id": posted.get("id"), "html_url": decisions._validate_comment_url(posted)}


def _resolve_agents_map(*, fleet_config: Path | None, agents: Mapping[str, ws.FleetAgentEntry] | None) -> dict[str, ws.FleetAgentEntry]:
    if agents is not None:
        return {k.strip().lower(): v for k, v in agents.items() if isinstance(k, str) and isinstance(v, ws.FleetAgentEntry)}
    reg = ws.load_fleet_clone_registry(fleet_config=fleet_config)
    _fail_if(fleet_config is not None and bool(reg.error), "fleet_config_error", f"failed to load fleet config: {reg.error}")
    return {k.strip().lower(): v for k, v in reg.agents.items()}


def _default_prose(payload: Mapping[str, Any]) -> str:
    tgt = payload["target"]
    sha = tgt.get("head_sha")
    head_note = f" @ `{sha[:12]}`" if isinstance(sha, str) and sha else ""
    line = (
        f"Code Mower agent request (`{payload['kind']}`, verb `{payload['verb']}`, "
        f"`{payload['request_id']}` rev {payload['revision']}): `{payload['from_agent']}` -> "
        f"`{payload['to_agent']}` ({payload['to_vendor_family']}) on `{payload['repo']}#{tgt['number']}`{head_note}."
    )
    return f"{line}\n\n{s}" if isinstance(s := payload.get("summary"), str) and s.strip() else line


def build_agent_request_envelope(
    spec: AgentRequestSpec, *, fleet_config: Path | None = None, agents: Mapping[str, ws.FleetAgentEntry] | None = None
) -> tuple[ar.AgentRequestRecord, str, dict[str, ws.FleetAgentEntry]]:
    """Construct and round-trip validate a code_mower.agentRequest.v1 comment."""
    _fail_if(spec.action not in ACTION_TO_KIND, "invalid_action", f"unsupported action: {spec.action!r}")
    kind = ACTION_TO_KIND[spec.action]
    for fname in _SPEC_STR_FIELDS:
        val = getattr(spec, fname)
        _fail_if(isinstance(val, str) and ("<!--" in val or "-->" in val), "embedded_html_comment_delimiter", f"{fname} contains HTML delimiters")
    _fail_if(not isinstance(spec.repo, str) or spec.repo != spec.repo.strip(), "invalid_repo", "repo must be a valid owner/repo slug")
    try:
        norm_repo = fleet_exec.validate_repo(spec.repo)
    except fleet_exec.RunnerError as exc:
        raise AgentRequestCliError("invalid_repo", str(exc)) from None

    if spec.request_id is None:
        _fail_if(spec.action != "create", "missing_request_id", f"--request-id is required for action {spec.action!r}")
        clean_rid: str | None = f"req_{secrets.token_hex(6)}"
    else:
        clean_rid = ar._clean_ident(spec.request_id, ar._SAFE_REQUEST_ID_RE)
    _fail_if(clean_rid is None, "invalid_request_id", "request_id failed strict identifier validation")
    clean_from = ar._clean_ident(spec.from_agent, ar._SAFE_AGENT_ID_RE, lower=True)
    clean_to = ar._clean_ident(spec.to_agent, ar._SAFE_AGENT_ID_RE, lower=True)
    _fail_if(clean_from is None, "invalid_from_agent", "from_agent failed strict identifier validation")
    _fail_if(clean_to is None, "invalid_to_agent", "to_agent failed strict identifier validation")
    assert clean_to is not None

    agents_map = _resolve_agents_map(fleet_config=fleet_config, agents=agents)
    agent_entry = agents_map.get(clean_to)
    if spec.to_vendor_family is not None:
        resolved_vf = ws.resolve_canonical_vendor_family(spec.to_vendor_family)
        _fail_if(resolved_vf is None, "invalid_vendor_family", f"unrecognized vendor family: {spec.to_vendor_family!r}")
        _fail_if(agent_entry is not None and agent_entry.vendor_family != resolved_vf, "vendor_family_mismatch", f"--to-vendor-family conflicts with fleet.json for {clean_to!r}")
    elif agent_entry is not None:
        resolved_vf = agent_entry.vendor_family
    else:
        raise AgentRequestCliError("missing_vendor_family", f"--to-vendor-family is required when {clean_to!r} is not in fleet.json")

    norm_head, _ = ar._norm_sha40(spec.head_sha, required=False)
    norm_res, res_ok = ar._norm_sha40(spec.resolved_head_sha, required=(kind == "response" and spec.verb == "fix"))
    _fail_if(not res_ok, "missing_resolved_head_sha" if spec.resolved_head_sha is None else "invalid_resolved_head_sha", "40-hex --resolved-head-sha required")
    _fail_if(norm_res is not None and kind not in {"response", "resolve"}, "unexpected_resolved_head_sha", "--resolved-head-sha is only valid for respond/resolve")
    _fail_if(norm_res is not None and norm_head is not None and norm_res == norm_head, "resolved_head_sha_must_differ", "--resolved-head-sha must differ from --head-sha")
    _fail_if(spec.seq is not None and kind != "progress", "unexpected_seq", "--seq is only valid for progress")

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if spec.created_at is None else ar._parse_iso_dt(spec.created_at)[0]
    _fail_if(spec.created_at is not None and ts is None, "invalid_created_at", "created_at must be an ISO-8601 timestamp with timezone")

    payload: dict[str, Any] = {
        "schema": ar.AGENT_REQUEST_SCHEMA, "kind": kind, "request_id": clean_rid, "revision": spec.revision,
        "verb": spec.verb, "repo": norm_repo,
        "target": {"type": spec.target_type, "number": spec.number, "head_sha": norm_head if spec.head_sha is None or norm_head else spec.head_sha},
        "from_agent": clean_from, "to_agent": clean_to, "to_vendor_family": resolved_vf,
        "decision_ref": spec.decision_ref.strip() or None if isinstance(spec.decision_ref, str) else None,
        "handoff_ref": spec.handoff_ref.strip() or None if isinstance(spec.handoff_ref, str) else None,
        "created_at": ts,
    }
    if spec.seq is not None:
        payload["seq"] = spec.seq
    if norm_res is not None:
        payload["resolved_head_sha"] = norm_res
    if isinstance(spec.summary, str) and spec.summary.strip():
        payload["summary"] = spec.summary.strip()

    _fail_if(ar._has_html_delim(payload), "embedded_html_comment_delimiter", "payload contains forbidden HTML comment delimiters")
    payload_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    _fail_if(len(payload_json.encode("utf-8")) > ar.MAX_MARKER_PAYLOAD_BYTES, "payload_too_large", f"envelope exceeds {ar.MAX_MARKER_PAYLOAD_BYTES} bytes")

    prose = spec.message.strip() if isinstance(spec.message, str) and spec.message.strip() else _default_prose(payload)
    comment_body = f"{prose}\n\n{ar.MARKER_V1_PREFIX}\n{payload_json}\n{ar.MARKER_SUFFIX}"
    parsed = ar.parse_agent_request_markers(comment_body, author=_ROUNDTRIP_AUTHOR, trusted_authors=(_ROUNDTRIP_AUTHOR,))
    if parsed.invalid_markers or len(parsed.records) != 1:
        reason = parsed.invalid_markers[0].reason if parsed.invalid_markers else "roundtrip_validation_failed"
        raise AgentRequestCliError(reason, f"rendered comment failed round-trip validation: {reason}")
    return parsed.records[0], comment_body, agents_map


def _base_result(record: ar.AgentRequestRecord, comment_body: str, *, status: str, applied: bool, **extra: Any) -> dict[str, Any]:
    return {
        "status": status, "applied": applied, "repo": record.repo, "number": record.target.number,
        "target_type": record.target.type, "request_id": record.request_id, "revision": record.revision,
        "kind": record.kind, "verb": record.verb, "from_agent": record.from_agent, "to_agent": record.to_agent,
        "to_vendor_family": record.to_vendor_family, "dedup_key": list(record.dedup_key), "comment_body": comment_body,
        "repo_write_scope": record.repo_write_scope, "allows_builder_label": record.allows_builder_label,
        "labels_applied": [], "grants_execution_authority": False, "grants_merge_authority": False, **extra,
    }


def run_agent_request(
    spec: AgentRequestSpec, *, human_authorized: bool = False, fleet_config: Path | None = None,
    agents: Mapping[str, ws.FleetAgentEntry] | None = None, apply: bool = False,
    trusted_authors: Iterable[str] | None = None, current_actor: str | None = None,
    fetch_comments: CommentFetcher | None = None, post_comment: CommentPoster | None = None,
    actor_fetcher: ActorFetcher | None = None,
) -> dict[str, Any]:
    """Preview (default) or idempotently apply a code_mower.agentRequest.v1 comment."""
    record, comment_body, agents_map = build_agent_request_envelope(spec, fleet_config=fleet_config, agents=agents)
    if not apply:
        return _base_result(record, comment_body, status="preview", applied=False)
    _fail_if(record.kind == "request" and record.verb == "implement" and not human_authorized, "human_authorization_required", "create --verb implement refuses --apply without --human-authorized")

    eff_actor = current_actor.strip().lower() if isinstance(current_actor, str) and current_actor.strip() else None
    if eff_actor is None and (actor_fetcher is not None or (fetch_comments is None and post_comment is None)):
        eff_actor = (actor_fetcher or _gh_current_actor)().strip().lower()

    trusted_set = {a.strip().lower() for a in (trusted_authors or ()) if isinstance(a, str) and a.strip()}
    if eff_actor:
        trusted_set.add(eff_actor)
    trusted_set.update(e.github_actor.lower() for e in agents_map.values() if e.github_actor)
    _fail_if(not trusted_set, "missing_trusted_authors", "idempotent pre-check requires trusted_authors or authenticated actor")

    if eff_actor and agents_map:
        actor_to_agents: dict[str, set[str]] = {}
        for aid, entry in agents_map.items():
            if entry.github_actor:
                actor_to_agents.setdefault(entry.github_actor.lower(), set()).add(aid)
        _, actor_err = ar._check_actor_assurance(
            record.kind, record.from_agent, record.to_agent, record.to_vendor_family, eff_actor, agents_map, actor_to_agents
        )
        _fail_if(bool(actor_err), actor_err or "actor_mismatch", f"actor {eff_actor!r} failed agent binding check: {actor_err}")

    candidate_sig, matching_comment = _record_signature(record), None
    for item in (fetch_comments or _gh_fetch_issue_comments)(record.repo, record.target.number):
        if not isinstance(item, Mapping) or not isinstance(item.get("body"), str):
            continue
        parsed = ar.parse_agent_request_markers(
            item["body"], author=_extract_comment_author(item), trusted_authors=trusted_set,
            comment_id=item.get("id"), comment_created_at=item.get("created_at") if isinstance(item.get("created_at"), str) else None,
            agents=agents_map or None,
        )
        for existing in parsed.records:
            if existing.dedup_key != record.dedup_key:
                continue
            if _record_signature(existing) != candidate_sig:
                return _base_result(record, comment_body, status="conflicting_duplicate", applied=False, idempotent_noop=False, existing_comment_id=item.get("id"), existing_comment_url=item.get("html_url"))
            matching_comment = matching_comment or item

    if matching_comment is not None:
        return _base_result(record, comment_body, status="already_posted", applied=False, idempotent_noop=True, comment_id=matching_comment.get("id"), comment_url=matching_comment.get("html_url"))

    posted = (post_comment or _gh_post_issue_comment)(record.repo, record.target.number, comment_body)
    return _base_result(record, comment_body, status="posted", applied=True, idempotent_noop=False, comment_id=posted.get("id"), comment_url=decisions._validate_comment_url(posted))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-mower agent-request", description="Preview or emit code_mower.agentRequest.v1 comments.")
    sub = parser.add_subparsers(dest="action", required=True)
    for act, kind in ACTION_TO_KIND.items():
        p = sub.add_parser(act, help=f"Emit a '{kind}' agent request marker.")
        for flag, kw in (
            ("--repo", {"required": True}), ("--number", {"required": True, "type": int}),
            ("--target-type", {"choices": sorted(ar.VALID_TARGET_TYPES), "default": "issue"}),
            ("--verb", {"required": True, "choices": sorted(ar.VALID_VERBS)}),
            ("--from-agent", {"required": True}), ("--to-agent", {"required": True}),
            ("--to-vendor-family", {"default": None}), ("--request-id", {"default": None, "required": act != "create"}),
            ("--revision", {"type": int, "default": 1}), ("--head-sha", {"default": None}),
            ("--resolved-head-sha", {"default": None}), ("--decision-ref", {"default": None}),
            ("--handoff-ref", {"default": None}), ("--summary", {"default": None}), ("--message", {"default": None}),
            ("--human-authorized", {"action": "store_true"}), ("--fleet-config", {"default": None}),
            ("--trusted-author", {"action": "append", "default": None, "dest": "trusted_authors"}),
            ("--apply", {"action": "store_true"}), ("--json", {"action": "store_true"}),
        ):
            p.add_argument(flag, **kw)  # type: ignore[arg-type]
        if act == "progress":
            p.add_argument("--seq", type=int, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    spec = AgentRequestSpec(**{f.name: getattr(args, f.name, None) for f in fields(AgentRequestSpec)})
    try:
        result = run_agent_request(
            spec, human_authorized=args.human_authorized,
            fleet_config=Path(args.fleet_config) if args.fleet_config else None,
            apply=args.apply, trusted_authors=args.trusted_authors,
        )
    except (AgentRequestCliError, Exception) as exc:  # noqa: BLE001
        reason = exc.reason if isinstance(exc, AgentRequestCliError) else "github_api_error"
        msg = str(exc) if isinstance(exc, AgentRequestCliError) else ws.sanitize_untrusted_text(str(exc) or exc.__class__.__name__, max_chars=240)
        if args.json:
            print(json.dumps({"status": "error", "reason": reason, "error": msg, "applied": False, "grants_execution_authority": False, "grants_merge_authority": False}, indent=2, sort_keys=True))
        else:
            print(f"error ({reason}): {msg}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"status: {result['status']} (applied={result['applied']}, request_id={result['request_id']})")
        if result.get("comment_url"):
            print(f"comment_url: {result['comment_url']}")
        if result["status"] == "preview":
            print(f"\n{result['comment_body']}")
    return 1 if result["status"] == "conflicting_duplicate" else 0
