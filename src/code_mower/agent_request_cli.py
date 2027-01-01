"""Preview-by-default / --apply CLI helpers for code_mower.agentRequest.v1 comments."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

from . import agent_requests as ar, audit_publication, config as cm_config, decisions, fleet_exec, mcp_observe_agent_requests as obs_ar, mcp_observe_workspace as ws, policy_spec

ACTION_TO_KIND: Mapping[str, str] = {"create": "request", "ack": "ack", "progress": "progress", "respond": "response", "resolve": "resolve", "decline": "decline", "supersede": "supersede", "needs-owner": "needs_owner", "cancel": "cancel"}
MAX_COMMENT_PAGES, _ROUNDTRIP_AUTHOR, _GH_TIMEOUT = 10, "code-mower-selfcheck", 30.0
_SPEC_STR_FIELDS = ("repo", "target_type", "verb", "from_agent", "to_agent", "to_vendor_family", "request_id", "head_sha", "resolved_head_sha", "decision_ref", "handoff_ref", "summary", "message", "created_at")
_TEXT_SECRET_FIELDS = frozenset({"decision_ref", "handoff_ref", "summary", "message"})
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z", re.IGNORECASE)
_EXTRA_CRED_RE = re.compile(r"(?:\bBasic\s+[A-Za-z0-9._+/=-]{8,}|\b[A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|passwd|credential|authorization)['\"]?\s*[:=]\s*(?:\"[^\"\r\n]{6,}\"|'[^'\r\n]{6,}'|(?:(?:Bearer|Token|Basic|ApiKey)\s+)?[^\s'\",}]{6,})|\bsk_(?:live|test)_[A-Za-z0-9_-]{12,}|\bglpat-[A-Za-z0-9_-]{12,}|\bnpm_[A-Za-z0-9_]{12,}|\bpypi-[A-Za-z0-9_-]{16,}|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})", re.IGNORECASE)
CommentFetcher, ThreadFetcher = Callable[[str, int], Sequence[Mapping[str, Any]]], Callable[[str, int], Mapping[str, Any]]
CommentPoster, ActorFetcher = Callable[[str, int, str], Mapping[str, Any]], Callable[[], str]


class AgentRequestCliError(ValueError):
    def __init__(self, reason: str, message: str, *, request_id: str | None = None) -> None:
        super().__init__(message)
        self.reason, self.request_id = reason, request_id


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


def _fail_if(cond: bool, reason: str, message: str, *, request_id: str | None = None) -> None:
    if cond:
        raise AgentRequestCliError(reason, message, request_id=request_id)


def _has_secret_or_path(text: str) -> bool:
    if ar._redact_secret_id(text) != text or _EXTRA_CRED_RE.search(text):
        return True
    for tok in text.split():
        bare = tok.strip("`.,;:(){}<>\"'")
        if not bare or ar._SHA40_RE.fullmatch(bare) or _UUID_RE.fullmatch(bare):
            continue
        if "://" in bare:
            try:
                u = urlsplit(bare)
                _ = u.port
            except ValueError:
                u = None
            if u is not None and u.scheme in {"http", "https", "council-it"} and not (u.username or u.password or u.query or "=" in u.fragment):
                if not any(s and not ar._SHA40_RE.fullmatch(s) and audit_publication._is_high_entropy_token(s) for s in u.path.split("/")):
                    continue
        if audit_publication.REDACTED_PATH in ws.redact_workstation_paths(tok) or audit_publication._is_high_entropy_token(bare):
            return True
    return False


def _extract_marker_blocks_and_prose(body: str) -> tuple[list[tuple[str, dict[str, Any]]], tuple[str, ...]]:
    blocks, parts, pos, n = [], [], 0, len(body)
    while pos < n:
        if (idx := body.find(ar.MARKER_BASE_PREFIX, pos)) == -1:
            parts.append(body[pos:])
            break
        parts.append(body[pos:idx])
        if (end := body.find(ar.MARKER_SUFFIX, idx + len(ar.MARKER_BASE_PREFIX))) == -1:
            break
        crlf = body.startswith(ar.MARKER_V1_PREFIX + "\r\n", idx)
        if crlf or body.startswith(ar.MARKER_V1_PREFIX + "\n", idx):
            raw_payload = body[idx + len(ar.MARKER_V1_PREFIX) + (2 if crlf else 1) : end]
            if "<!--" not in raw_payload and "-->" not in raw_payload and len(raw_payload.encode("utf-8")) <= ar.MAX_MARKER_PAYLOAD_BYTES + 16:
                try:
                    if isinstance(obj := json.loads(raw_payload.strip()), dict):
                        blocks.append((body[idx : end + len(ar.MARKER_SUFFIX)], obj))
                except ValueError:
                    pass
        pos = end + len(ar.MARKER_SUFFIX)
    norm_parts = [p.replace("\r\n", "\n").replace("\r", "\n").strip("\n") for p in parts]
    while norm_parts and not norm_parts[-1]:
        norm_parts.pop()
    return blocks, tuple(norm_parts)


def _canonical_raw_sig(raw_obj: Mapping[str, Any], prose: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    return json.dumps({k: v for k, v in raw_obj.items() if k != "created_at" and v is not None}, sort_keys=True, separators=(",", ":")), prose


def _extract_comment_author(comment: Mapping[str, Any]) -> str:
    user = comment.get("user")
    return user["login"].strip() if isinstance(user, Mapping) and isinstance(user.get("login"), str) else (comment["author"].strip() if isinstance(comment.get("author"), str) else "")


def _gh_run(args: Sequence[str], *, stdin_text: str | None = None, allow_not_found: bool = False) -> str | None:
    if not (gh := shutil.which("gh")):
        raise RuntimeError("gh CLI is not installed")
    proc = subprocess.run([gh, "api", "--hostname", "github.com", *args], shell=False, input=stdin_text, capture_output=True, text=True, check=False, timeout=_GH_TIMEOUT)
    if proc.returncode != 0:
        if allow_not_found and ("404" in (proc.stderr or "") or "Not Found" in (proc.stderr or "")):
            return None
        raise RuntimeError(f"gh api failed: {ws.sanitize_untrusted_text(proc.stderr or f'exit {proc.returncode}', max_chars=160)}")
    return proc.stdout


def _gh_json(args: Sequence[str], *, stdin_text: str | None = None, allow_not_found: bool = False) -> Any:
    if (out := _gh_run(args, stdin_text=stdin_text, allow_not_found=allow_not_found)) is None:
        return None
    try:
        return json.loads(out or "null")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh api returned invalid JSON: {exc}") from exc


def _gh_current_actor() -> str:
    if not (login := (_gh_run(["user", "--jq", ".login"]) or "").strip()):
        raise RuntimeError("failed to resolve authenticated GitHub actor")
    return login


def _gh_fetch_remote_policy(repo: str) -> Mapping[str, Any] | None:
    found: list[tuple[str, str]] = []
    for rel in (cm_config.POLICY_SPEC_REL_PATH, cm_config.LEGACY_CONFIG_REL_PATH):
        if (obj := _gh_json(["--method", "GET", f"repos/{repo}/contents/{rel}"], allow_not_found=True)) is None:
            continue
        if not isinstance(obj, Mapping) or not isinstance(obj.get("content"), str) or len(raw := base64.b64decode(obj["content"])) > cm_config.MAX_TRUSTED_CONFIG_BYTES:
            raise RuntimeError(f"invalid or oversized remote {rel}")
        found.append((rel, raw.decode("utf-8")))
    if len(found) > 1:
        raise RuntimeError("ambiguous default-branch policy: both .code-mower/policy.yml and code-mower.yml exist")
    if not found:
        return None
    if not isinstance(parsed := policy_spec._parse_strict_yaml(found[0][1], label=found[0][0]), Mapping):
        raise RuntimeError("invalid remote policy structure")
    return parsed


def _gh_fetch_thread(repo: str, number: int) -> dict[str, Any]:
    issue = _gh_json(["--method", "GET", f"repos/{repo}/issues/{number}"])
    if not isinstance(issue, Mapping) or issue.get("number") != number or type(exp_cnt := issue.get("comments")) is not int or exp_cnt < 0:
        raise RuntimeError("unexpected issue payload from GitHub API")
    target_type, comments, seen_ids = ("pr" if isinstance(issue.get("pull_request"), Mapping) else "issue"), [], set()
    for page in range(1, (MAX_COMMENT_PAGES + 1) if exp_cnt > 0 else 1):
        if not isinstance(raw := _gh_json(["--method", "GET", f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}"]), list):
            raise RuntimeError("unexpected comments payload from GitHub API")
        for item in raw:
            if not isinstance(item, Mapping) or not isinstance(item.get("body"), str):
                raise RuntimeError("malformed comment entry from GitHub API")
            if (cid := item.get("id")) is None or cid not in seen_ids:
                seen_ids.add(cid) if cid is not None else None
                comments.append(dict(item))
        if len(raw) < 100:
            if len(comments) < exp_cnt:
                raise RuntimeError(f"incomplete comment history ({len(comments)} < {exp_cnt})")
            break
    else:
        if exp_cnt > 0:
            raise RuntimeError(f"comment history exceeded {MAX_COMMENT_PAGES * 100} comments")
    if (body := issue.get("body")) is not None and not isinstance(body, str):
        raise RuntimeError("malformed issue body from GitHub API")
    if isinstance(body, str) and ar.MARKER_BASE_PREFIX in body:
        comments.insert(0, {"id": 0, "user": issue.get("user"), "body": body, "html_url": issue.get("html_url"), "created_at": issue.get("created_at")})
    cur_head: str | None = None
    if target_type == "pr":
        pr_obj = _gh_json(["--method", "GET", f"repos/{repo}/pulls/{number}"])
        cur_head, head_ok = ar._norm_sha40(pr_obj["head"].get("sha") if isinstance(pr_obj, Mapping) and isinstance(pr_obj.get("head"), Mapping) else None, required=True)
        if not head_ok:
            raise RuntimeError("unexpected pull request head SHA from GitHub API")
    return {"target_type": target_type, "comments": comments, "current_head_sha": cur_head}


def _gh_post_issue_comment(repo: str, number: int, body: str) -> dict[str, Any]:
    posted = _gh_json(["--method", "POST", f"repos/{repo}/issues/{number}/comments", "--input", "-"], stdin_text=json.dumps({"body": body}))
    return {"id": posted.get("id") if isinstance(posted, Mapping) else None, "html_url": decisions._validate_comment_url(posted)}


def _load_agents_and_registry(*, fleet_config: Path | None, agents: Mapping[str, ws.FleetAgentEntry] | None) -> tuple[dict[str, ws.FleetAgentEntry], ws.FleetCloneRegistry | None]:
    if agents is not None:
        return {k.strip().lower(): v for k, v in agents.items() if isinstance(k, str) and isinstance(v, ws.FleetAgentEntry)}, None
    reg = ws.load_fleet_clone_registry(fleet_config=fleet_config)
    _fail_if(bool(reg.error) or obs_ar._has_agent_cfg_degradation(reg.warnings), "fleet_config_error", f"degraded fleet config: {reg.error or ','.join(reg.warnings)}")
    return {k.strip().lower(): v for k, v in reg.agents.items()}, reg


def _default_prose(payload: Mapping[str, Any]) -> str:
    tgt = payload["target"]
    head_note = f" @ `{sha[:12]}`" if isinstance(sha := tgt.get("head_sha"), str) and sha else ""
    line = f"Code Mower agent request (`{payload['kind']}`, verb `{payload['verb']}`, `{payload['request_id']}` rev {payload['revision']}): `{payload['from_agent']}` -> `{payload['to_agent']}` ({payload['to_vendor_family']}) on `{payload['repo']}#{tgt['number']}`{head_note}."
    return f"{line}\n\n{s}" if isinstance(s := payload.get("summary"), str) and s.strip() else line


def build_agent_request_envelope(spec: AgentRequestSpec, *, fleet_config: Path | None = None, agents: Mapping[str, ws.FleetAgentEntry] | None = None) -> tuple[ar.AgentRequestRecord, str, dict[str, ws.FleetAgentEntry], ws.FleetCloneRegistry | None]:
    """Construct and round-trip validate a code_mower.agentRequest.v1 comment."""
    _fail_if(spec.action not in ACTION_TO_KIND, "invalid_action", f"unsupported action: {spec.action!r}")
    kind = ACTION_TO_KIND[spec.action]
    for fname in _SPEC_STR_FIELDS:
        if isinstance(val := getattr(spec, fname), str):
            _fail_if("<!--" in val or "-->" in val, "embedded_html_comment_delimiter", f"{fname} contains HTML delimiters")
            _fail_if(fname in _TEXT_SECRET_FIELDS and _has_secret_or_path(val), "redacted_secret_or_path", f"{fname} contains credentials or workstation paths")
    _fail_if(not isinstance(spec.repo, str) or spec.repo != spec.repo.strip(), "invalid_repo", "repo must be a valid owner/repo slug")
    try:
        norm_repo = fleet_exec.validate_repo(spec.repo)
    except fleet_exec.RunnerError:
        raise AgentRequestCliError("invalid_repo", "repo must be a valid owner/repo slug") from None

    _fail_if(spec.request_id is None and spec.action != "create", "missing_request_id", f"--request-id is required for action {spec.action!r}")
    clean_rid = f"req_{secrets.token_hex(6)}" if spec.request_id is None else ar._clean_ident(spec.request_id, ar._SAFE_REQUEST_ID_RE)
    clean_from, clean_to = ar._clean_ident(spec.from_agent, ar._SAFE_AGENT_ID_RE, lower=True), ar._clean_ident(spec.to_agent, ar._SAFE_AGENT_ID_RE, lower=True)
    _fail_if(clean_rid is None or _has_secret_or_path(clean_rid), "invalid_request_id", "request_id failed strict identifier validation")
    _fail_if(clean_from is None or _has_secret_or_path(clean_from), "invalid_from_agent", "from_agent failed strict identifier validation")
    if clean_to is None or _has_secret_or_path(clean_to):
        raise AgentRequestCliError("invalid_to_agent", "to_agent failed strict identifier validation")

    agents_map, registry = _load_agents_and_registry(fleet_config=fleet_config, agents=agents)
    agent_entry = agents_map.get(clean_to)
    if spec.to_vendor_family is not None:
        resolved_vf = ws.resolve_canonical_vendor_family(spec.to_vendor_family)
        _fail_if(resolved_vf is None, "invalid_vendor_family", "unrecognized vendor family")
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
    _fail_if(spec.created_at is not None and ts is None, "invalid_created_at", "created_at must be ISO-8601 with timezone")

    payload: dict[str, Any] = {
        "schema": ar.AGENT_REQUEST_SCHEMA, "kind": kind, "request_id": clean_rid, "revision": spec.revision, "verb": spec.verb, "repo": norm_repo,
        "target": {"type": spec.target_type, "number": spec.number, "head_sha": norm_head if spec.head_sha is None or norm_head else spec.head_sha},
        "from_agent": clean_from, "to_agent": clean_to, "to_vendor_family": resolved_vf, "created_at": ts,
        "decision_ref": spec.decision_ref.strip() or None if isinstance(spec.decision_ref, str) else None,
        "handoff_ref": spec.handoff_ref.strip() or None if isinstance(spec.handoff_ref, str) else None,
        **({"seq": spec.seq} if spec.seq is not None else {}), **({"resolved_head_sha": norm_res} if norm_res is not None else {}),
        **({"summary": spec.summary.strip()} if isinstance(spec.summary, str) and spec.summary.strip() else {}),
    }
    _fail_if(ar._has_html_delim(payload), "embedded_html_comment_delimiter", "payload contains forbidden HTML delimiters")
    payload_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    _fail_if(len(payload_json.encode("utf-8")) > ar.MAX_MARKER_PAYLOAD_BYTES, "payload_too_large", f"envelope exceeds {ar.MAX_MARKER_PAYLOAD_BYTES} bytes")
    prose = spec.message.replace("\r\n", "\n").replace("\r", "\n").strip("\n") if isinstance(spec.message, str) and spec.message.strip() else _default_prose(payload)
    comment_body = f"{prose}\n\n{ar.MARKER_V1_PREFIX}\n{payload_json}\n{ar.MARKER_SUFFIX}"
    parsed = ar.parse_agent_request_markers(comment_body, author=_ROUNDTRIP_AUTHOR, trusted_authors=(_ROUNDTRIP_AUTHOR,))
    if parsed.invalid_markers or len(parsed.records) != 1:
        reason = parsed.invalid_markers[0].reason if parsed.invalid_markers else "roundtrip_validation_failed"
        raise AgentRequestCliError(reason, f"rendered comment failed round-trip validation: {reason}")
    return parsed.records[0], comment_body, agents_map, registry


def _base_result(record: ar.AgentRequestRecord, comment_body: str, *, status: str, applied: bool, **extra: Any) -> dict[str, Any]:
    return {"status": status, "applied": applied, "repo": record.repo, "number": record.target.number, "target_type": record.target.type, "request_id": record.request_id, "revision": record.revision, "kind": record.kind, "verb": record.verb, "from_agent": record.from_agent, "to_agent": record.to_agent, "to_vendor_family": record.to_vendor_family, "dedup_key": list(record.dedup_key), "comment_body": comment_body, "repo_write_scope": record.repo_write_scope, "allows_builder_label": record.allows_builder_label, "labels_applied": [], "grants_execution_authority": False, "grants_merge_authority": False, **extra}


def run_agent_request(
    spec: AgentRequestSpec, *, human_authorized: bool = False, fleet_config: Path | None = None, agents: Mapping[str, ws.FleetAgentEntry] | None = None,
    apply: bool = False, trusted_authors: Iterable[str] | None = None, current_actor: str | None = None, policy_config: Mapping[str, Any] | None = None,
    workspace_root: Path | None = None, current_head_sha: str | None = None, fetch_comments: CommentFetcher | None = None,
    fetch_thread: ThreadFetcher | None = None, post_comment: CommentPoster | None = None, actor_fetcher: ActorFetcher | None = None,
) -> dict[str, Any]:
    """Preview (default) or idempotently apply a code_mower.agentRequest.v1 comment."""
    record, comment_body, agents_map, registry = build_agent_request_envelope(spec, fleet_config=fleet_config, agents=agents)
    if not apply:
        return _base_result(record, comment_body, status="preview", applied=False)
    rid = record.request_id
    _fail_if(record.kind in {"request", "supersede"} and record.verb == "implement" and not human_authorized, "human_authorization_required", f"{spec.action} --verb implement refuses --apply without --human-authorized", request_id=rid)
    try:
        eff_actor = current_actor.strip().lower() if isinstance(current_actor, str) and current_actor.strip() else None
        if eff_actor is None and (actor_fetcher is not None or post_comment is None):
            eff_actor = (actor_fetcher or _gh_current_actor)().strip().lower()
        _fail_if(any(e.github_actor for e in agents_map.values()) and eff_actor is None, "missing_current_actor", "Tier-1 agent bindings require authenticated actor", request_id=rid)
        if eff_actor and agents_map:
            actor_to_agents: dict[str, set[str]] = {}
            for aid, entry in agents_map.items():
                if entry.github_actor:
                    actor_to_agents.setdefault(entry.github_actor.lower(), set()).add(aid)
            _, actor_err = ar._check_actor_assurance(record.kind, record.from_agent, record.to_agent, record.to_vendor_family, eff_actor, agents_map, actor_to_agents)
            _fail_if(bool(actor_err), actor_err or "actor_mismatch", f"actor {eff_actor!r} failed binding check: {actor_err}", request_id=rid)

        eff_reg = registry or ws.FleetCloneRegistry(Path("."), False, (), {}, (), None, agents_map)
        pol = policy_config
        if pol is None:
            pol, pol_status = obs_ar._load_repo_default_branch_policy(record.repo, registry=eff_reg, workspace_root=workspace_root)
            _fail_if(pol_status == "error", "policy_config_error", "failed to load default-branch policy for trusted authors", request_id=rid)
            if pol_status == "unavailable" and fetch_comments is None and fetch_thread is None:
                pol = _gh_fetch_remote_policy(record.repo)
        trusted_set = set(obs_ar.resolve_trusted_authors(record.repo, registry=eff_reg, policy_config=pol, extra_trusted=trusted_authors))
        _fail_if(not trusted_set, "missing_trusted_authors", "idempotent pre-check requires trusted authors", request_id=rid)
        _fail_if(eff_actor is not None and eff_actor not in trusted_set, "untrusted_actor", f"authenticated actor {eff_actor!r} is not in repo trusted authors", request_id=rid)

        live_head_sha = current_head_sha
        if fetch_comments is not None:
            existing_items = fetch_comments(record.repo, record.target.number)
        else:
            thread = (fetch_thread or _gh_fetch_thread)(record.repo, record.target.number)
            actual_type = thread.get("target_type") if isinstance(thread, Mapping) else None
            _fail_if(actual_type != record.target.type, "target_type_mismatch", f"target #{record.target.number} is {actual_type!r}; pass --target-type {actual_type or 'issue|pr'}", request_id=rid)
            existing_items = thread.get("comments") if isinstance(thread, Mapping) else None
            thread_head = thread.get("current_head_sha") if isinstance(thread, Mapping) and isinstance(thread.get("current_head_sha"), str) else None
            if thread_head is not None:
                norm_thread, th_ok = ar._norm_sha40(thread_head, required=True)
                _fail_if(not th_ok or norm_thread is None, "github_api_error", "thread returned invalid current_head_sha", request_id=rid)
                norm_caller, caller_ok = ar._norm_sha40(live_head_sha, required=False)
                _fail_if(live_head_sha is not None and (not caller_ok or norm_caller != norm_thread), "stale_head_sha", "caller current_head_sha conflicts with live PR head SHA", request_id=rid)
                live_head_sha = norm_thread
        if not isinstance(existing_items, Sequence) or isinstance(existing_items, (str, bytes)):
            raise RuntimeError("unexpected comments collection during idempotent pre-check")

        cand_blocks, cand_prose = _extract_marker_blocks_and_prose(comment_body)
        cand_sig, matching_comment, existing_supersedes = _canonical_raw_sig(cand_blocks[0][1], cand_prose), None, []
        for item in existing_items:
            if not isinstance(item, Mapping) or not isinstance(item.get("body"), str):
                raise RuntimeError("malformed comment entry during idempotent pre-check")
            author, created_at = _extract_comment_author(item), item.get("created_at") if isinstance(item.get("created_at"), str) else None
            blocks, item_prose = _extract_marker_blocks_and_prose(item["body"])
            for block, raw_obj in blocks:
                parsed = ar.parse_agent_request_markers(block, author=author, trusted_authors=trusted_set, comment_id=item.get("id"), comment_created_at=created_at, agents=agents_map or None)
                if not parsed.records:
                    continue
                ex = parsed.records[0]
                if ex.kind == "supersede" and ex.request_id == record.request_id and (ex.repo.lower(), ex.target.type, ex.target.number) == (record.repo.lower(), record.target.type, record.target.number):
                    existing_supersedes.append(ex)
                if ex.dedup_key != record.dedup_key:
                    continue
                if record.kind != "request" and (ex.from_agent, ex.verb, ex.to_vendor_family) != (record.from_agent, record.verb, record.to_vendor_family):
                    continue
                if _canonical_raw_sig(raw_obj, item_prose) != cand_sig:
                    return _base_result(record, comment_body, status="conflicting_duplicate", applied=False, idempotent_noop=False, existing_comment_id=item.get("id"), existing_comment_url=item.get("html_url"))
                matching_comment = matching_comment or item

        if matching_comment is not None:
            return _base_result(record, comment_body, status="already_posted", applied=False, idempotent_noop=True, comment_id=matching_comment.get("id"), comment_url=matching_comment.get("html_url"))
        cur = ar.reconstruct_agent_requests(existing_items, repo=record.repo, target_type=record.target.type, target_number=record.target.number, current_head_sha=live_head_sha, trusted_authors=trusted_set, agents=agents_map or None).by_id(record.request_id)
        if record.kind == "request":
            if cur is not None and any(r.kind == "request" for r in cur.records) and cur.revision >= record.revision:
                return _base_result(record, comment_body, status="conflicting_duplicate", applied=False, idempotent_noop=False)
            if record.verb in ar.HEAD_SHA_REQUIRED_VERBS and record.target.type == "pr":
                _fail_if(live_head_sha is None or record.target.head_sha != live_head_sha, "stale_head_sha", f"{record.verb} on a PR requires --head-sha matching live PR head", request_id=rid)
            sup_pairs = {(record.from_agent, record.to_agent)} | ({(cur.from_agent, cur.to_agent)} if cur is not None else set())
            for sup in existing_supersedes:
                _fail_if(sup.revision > record.revision and (sup.from_agent, sup.to_agent) in sup_pairs, "conflicting_supersede", f"revision {record.revision} is already superseded by revision {sup.revision}", request_id=rid)
                if sup.revision == record.revision:
                    _fail_if((sup.from_agent, sup.to_agent, sup.to_vendor_family, sup.verb) != (record.from_agent, record.to_agent, record.to_vendor_family, record.verb), "conflicting_supersede", "cannot post new revision 'request' that conflicts with existing supersede marker", request_id=rid)
                    _fail_if(record.verb in ar.HEAD_SHA_REQUIRED_VERBS and sup.target.head_sha != record.target.head_sha, "stale_head_sha", "cannot post new revision 'request' with head_sha differing from existing supersede marker", request_id=rid)
        elif record.kind == "supersede":
            ok_sup = cur is not None and any(r.kind == "request" for r in cur.records) and cur.state not in ar.TERMINAL_STATES and record.revision > cur.revision and (cur.from_agent, cur.to_agent) == (record.from_agent, record.to_agent)
            _fail_if(not ok_sup, "invalid_supersede", "supersede requires an active originating request with lower revision and matching agents", request_id=rid)
            if record.verb in ar.HEAD_SHA_REQUIRED_VERBS and record.target.type == "pr":
                _fail_if(live_head_sha is None or record.target.head_sha != live_head_sha, "stale_head_sha", f"{record.verb} on a PR requires --head-sha matching live PR head", request_id=rid)
        elif record.kind in {"ack", "progress", "response", "decline", "needs_owner", "cancel"}:
            sha_ok = cur is not None and (record.verb not in ar.HEAD_SHA_REQUIRED_VERBS or (cur.target.head_sha == record.target.head_sha and (record.kind != "response" or record.target.type != "pr" or (live_head_sha is not None and (record.resolved_head_sha == live_head_sha if record.verb == "fix" else record.target.head_sha == live_head_sha)))))
            ok_comp = cur is not None and any(r.kind == "request" for r in cur.records) and cur.state not in ar.TERMINAL_STATES and not (record.kind in {"ack", "progress"} and cur.state == "needs_owner") and sha_ok and (cur.revision, cur.verb, cur.from_agent, cur.to_agent, cur.to_vendor_family) == (record.revision, record.verb, record.from_agent, record.to_agent, record.to_vendor_family)
            _fail_if(not ok_comp, "missing_request", f"cannot post {record.kind!r} without an active matching 'request' on this thread", request_id=rid)
            if record.kind == "progress" and record.seq is not None and cur is not None:
                _fail_if(record.seq <= (max_seq := max((r.seq for r in cur.records if r.kind == "progress" and r.seq is not None), default=0)), "stale_progress_seq", f"progress --seq {record.seq} must exceed {max_seq}", request_id=rid)
        elif record.kind == "resolve":
            sim_item = {"id": 2**52, "user": {"login": eff_actor or sorted(trusted_set)[0]}, "body": comment_body, "created_at": "9999-12-31T23:59:59Z"}
            after = ar.reconstruct_agent_requests([*existing_items, sim_item], repo=record.repo, target_type=record.target.type, target_number=record.target.number, current_head_sha=live_head_sha, trusted_authors=trusted_set, agents=agents_map or None).by_id(record.request_id)
            ok_resolve = after is not None and after.cleanly_resolved and (after.revision, after.verb, after.from_agent, after.to_agent, after.to_vendor_family) == (record.revision, record.verb, record.from_agent, record.to_agent, record.to_vendor_family)
            if not ok_resolve:
                reason = "unknown_head_sha" if after is not None and "unknown_head_sha" in after.anomalies else "missing_response"
                msg = "cannot post 'resolve' without a live current_head_sha matching the verification target" if reason == "unknown_head_sha" else "cannot post 'resolve' unless lifecycle reader cleanly resolves against live thread state"
                raise AgentRequestCliError(reason, msg, request_id=rid)
        posted = (post_comment or _gh_post_issue_comment)(record.repo, record.target.number, comment_body)
        return _base_result(record, comment_body, status="posted", applied=True, idempotent_noop=False, comment_id=posted.get("id"), comment_url=decisions._validate_comment_url(posted))
    except AgentRequestCliError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AgentRequestCliError("github_api_error", ws.sanitize_untrusted_text(str(exc) or exc.__class__.__name__, max_chars=240), request_id=rid) from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-mower agent-request", description="Preview or emit code_mower.agentRequest.v1 comments.", allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for act, kind in ACTION_TO_KIND.items():
        p = sub.add_parser(act, help=f"Emit a '{kind}' agent request marker.", allow_abbrev=False)
        for flag, kw in (
            ("--repo", {"required": True}), ("--number", {"required": True, "type": int}), ("--target-type", {"choices": sorted(ar.VALID_TARGET_TYPES), "default": "issue"}),
            ("--verb", {"required": True, "choices": sorted(ar.VALID_VERBS)}), ("--from-agent", {"required": True}), ("--to-agent", {"required": True}),
            ("--to-vendor-family", {"default": None}), ("--request-id", {"default": None, "required": act != "create"}), ("--revision", {"type": int, "default": 1}),
            ("--head-sha", {"default": None}), ("--resolved-head-sha", {"default": None}), ("--decision-ref", {"default": None}), ("--handoff-ref", {"default": None}),
            ("--summary", {"default": None}), ("--message", {"default": None}), ("--human-authorized", {"action": "store_true"}), ("--fleet-config", {"default": None}),
            ("--trusted-author", {"action": "append", "default": None, "dest": "trusted_authors"}), ("--apply", {"action": "store_true"}), ("--json", {"action": "store_true"}),
        ):
            p.add_argument(flag, **kw)  # type: ignore[arg-type]
        if act == "progress":
            p.add_argument("--seq", type=int, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    spec = AgentRequestSpec(**{f.name: getattr(args, f.name, None) for f in fields(AgentRequestSpec)})
    try:
        result = run_agent_request(spec, human_authorized=args.human_authorized, fleet_config=Path(args.fleet_config) if args.fleet_config else None, apply=args.apply, trusted_authors=args.trusted_authors)
    except AgentRequestCliError as exc:
        err: dict[str, Any] = {"status": "error", "reason": exc.reason, "error": str(exc), "applied": False, "grants_execution_authority": False, "grants_merge_authority": False, **({"request_id": exc.request_id} if exc.request_id else {})}
        print(json.dumps(err, indent=2, sort_keys=True)) if args.json else print(f"error ({exc.reason}): {exc}" + (f" (retry with --request-id {exc.request_id})" if exc.request_id else ""), file=sys.stderr)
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
