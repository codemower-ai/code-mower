"""Fail-closed parser and deterministic lifecycle reconstructor for code_mower.agentRequest.v1."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
import json
import re
from typing import Any

from . import audit_publication, fleet_exec
from .mcp_observe_workspace import FleetAgentEntry, _no_dup_json_pairs, frame_untrusted_data, resolve_canonical_vendor_family, sanitize_untrusted_text

AGENT_REQUEST_SCHEMA, MAX_MARKER_PAYLOAD_BYTES = "code_mower.agentRequest.v1", 4096
MARKER_BASE_PREFIX, MARKER_V1_PREFIX, MARKER_SUFFIX = "<!-- CODE_MOWER_AGENT_REQUEST:", "<!-- CODE_MOWER_AGENT_REQUEST:v1", "-->"
VALID_KINDS = frozenset({"request", "ack", "progress", "response", "resolve", "decline", "supersede", "needs_owner", "cancel"})
VALID_VERBS, ADVISORY_VERBS = frozenset({"evaluate", "investigate", "plan", "verify", "implement", "fix"}), frozenset({"evaluate", "investigate", "plan", "verify"})
HEAD_SHA_REQUIRED_VERBS, VALID_TARGET_TYPES = frozenset({"fix", "verify"}), frozenset({"issue", "pr"})
KIND_TO_STATE: Mapping[str, str] = {"request": "requested", "ack": "acknowledged", "progress": "in_progress", "response": "responded", "resolve": "resolved", "decline": "declined", "supersede": "superseded", "needs_owner": "needs_owner", "cancel": "cancelled"}
TERMINAL_STATES = frozenset({"resolved", "declined", "superseded", "cancelled"})
_PROGRESS_RANK: Mapping[str, int] = {"requested": 0, "acknowledged": 1, "in_progress": 2, "responded": 3, "resolved": 4}
_REQUESTER_KINDS, _RESPONDER_KINDS, _CLAIMING_KINDS = frozenset({"request", "supersede", "cancel"}), frozenset({"ack", "progress", "response", "decline"}), frozenset({"request", "ack", "progress", "response", "resolve"})
_ALLOWED_RECORD_KEYS = frozenset({"schema", "kind", "request_id", "revision", "verb", "repo", "target", "from_agent", "to_agent", "to_vendor_family", "decision_ref", "handoff_ref", "created_at", "seq", "resolved_head_sha", "summary"})
_ALLOWED_TARGET_KEYS = frozenset({"type", "number", "head_sha"})
_SAFE_REQUEST_ID_RE, _SAFE_AGENT_ID_RE, _SHA40_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z"), re.compile(r"^[0-9a-fA-F]{40}\Z")
_VERB_WRITE_SCOPE: Mapping[str, str] = {"evaluate": "read_only", "investigate": "read_only", "plan": "read_only", "verify": "read_only", "implement": "single_vendor_branch", "fix": "existing_pr_branch"}


class _AuthorityMixin:
    verb: str
    grants_execution_authority, grants_merge_authority = False, False
    @property
    def repo_write_scope(self) -> str: return _VERB_WRITE_SCOPE[self.verb]
    @property
    def allows_builder_label(self) -> bool: return self.verb not in ADVISORY_VERBS
    def _base_dict(self) -> dict[str, Any]:
        d = {**asdict(self), "repo_write_scope": self.repo_write_scope, "allows_builder_label": self.allows_builder_label, "grants_execution_authority": False, "grants_merge_authority": False}  # type: ignore[call-overload]
        return {k: (_redact_secret_id(v) if k in {"request_id", "from_agent", "to_agent", "github_actor"} and isinstance(v, str) else v) for k, v in d.items()}

@dataclass(frozen=True, slots=True)
class AgentRequestTarget:
    type: str
    number: int
    head_sha: str | None = None

@dataclass(frozen=True, slots=True)
class InvalidMarker:
    reason: str
    comment_id: int | str | None = None
    author: str | None = None
    request_id: str | None = None
    detail: str | None = None
    def to_dict(self) -> dict[str, Any]:
        return {k: (sanitize_untrusted_text(v, max_chars=160) if isinstance(v, str) and k != "reason" else v) for k, v in asdict(self).items()}

@dataclass(frozen=True, slots=True)
class AgentRequestRecord(_AuthorityMixin):
    schema: str
    kind: str
    request_id: str
    revision: int
    verb: str
    repo: str
    target: AgentRequestTarget
    from_agent: str
    to_agent: str
    to_vendor_family: str
    github_actor: str
    identity_assurance: str
    decision_ref: str | None = None
    handoff_ref: str | None = None
    created_at: str | None = None
    seq: int | None = None
    resolved_head_sha: str | None = None
    summary: str | None = None
    comment_id: int | str | None = None
    comment_created_at: str | None = None
    @property
    def dedup_key(self) -> tuple[Any, ...]:
        return (self.repo.lower(), self.target.type, self.target.number, self.request_id, self.kind, self.to_agent, self.revision, self.target.head_sha if self.verb in HEAD_SHA_REQUIRED_VERBS else None, self.seq if self.kind == "progress" else None)
    def to_dict(self) -> dict[str, Any]:
        return {**self._base_dict(), **{k: (frame_untrusted_data(getattr(self, k), source=f"agent_request_{k}", max_chars=lim) if getattr(self, k) else None) for k, lim in (("decision_ref", 200), ("handoff_ref", 200), ("summary", 240))}}

@dataclass(frozen=True, slots=True)
class MarkerParseResult:
    records: tuple[AgentRequestRecord, ...]
    invalid_markers: tuple[InvalidMarker, ...] = ()
    rejected_untrusted_count: int = 0
    comment_prose: dict[str, Any] | None = None

@dataclass(frozen=True, slots=True)
class ReconstructedAgentRequest(_AuthorityMixin):
    request_id: str
    repo: str
    target: AgentRequestTarget
    verb: str
    revision: int
    from_agent: str
    to_agent: str
    to_vendor_family: str
    state: str
    cleanly_resolved: bool
    identity_assurance: str
    resolved_head_sha: str | None = None
    anomalies: tuple[str, ...] = ()
    records: tuple[AgentRequestRecord, ...] = ()
    def to_dict(self) -> dict[str, Any]:
        return {**self._base_dict(), "anomalies": list(self.anomalies), "records": [r.to_dict() for r in self.records]}

@dataclass(frozen=True, slots=True)
class ReconstructedThreadRequests:
    repo: str
    target_type: str
    target_number: int
    current_head_sha: str | None
    requests: tuple[ReconstructedAgentRequest, ...]
    invalid_markers: tuple[InvalidMarker, ...] = ()
    rejected_untrusted_count: int = 0
    deduplicated_count: int = 0
    def by_id(self, request_id: str) -> ReconstructedAgentRequest | None: return next((r for r in self.requests if r.request_id == request_id), None)
    def to_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "target_type": self.target_type, "target_number": self.target_number, "current_head_sha": self.current_head_sha, "requests": [r.to_dict() for r in self.requests], "invalid_markers": [m.to_dict() for m in self.invalid_markers], "rejected_untrusted_count": self.rejected_untrusted_count, "deduplicated_count": self.deduplicated_count}


def _is_pos_int(v: Any) -> bool: return type(v) is int and 1 <= v < 2**53
def _norm_sha40(raw: Any, *, required: bool = False) -> tuple[str | None, bool]:
    return (None, not required) if raw is None else ((raw.strip().lower(), True) if isinstance(raw, str) and _SHA40_RE.fullmatch(raw.strip()) else (None, False))
def _redact_secret_id(text: str) -> str:
    for pat in audit_publication.SECRET_OR_DENYLIST_PATTERNS:
        text = pat.sub(audit_publication.REDACTED_VALUE, text)
    return text
def _clean_ident(raw: Any, rx: re.Pattern[str], *, lower: bool = False) -> str | None:
    return ((s.lower() if lower else s) if _redact_secret_id(s) == s else None) if isinstance(raw, str) and rx.fullmatch(s := raw.strip()) else None
def _has_html_delim(obj: Any) -> bool:
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str) and ("<!--" in cur or "-->" in cur):
            return True
        if isinstance(cur, Mapping):
            stack.extend((*cur.keys(), *cur.values()))
        elif isinstance(cur, list):
            stack.extend(cur)
    return False
def _parse_iso_dt(raw: Any) -> tuple[str | None, datetime | None, bool]:
    if raw is None:
        return None, None, True
    try:
        return (t, dt, True) if isinstance(raw, str) and (t := raw.strip()) and len(t) <= 64 and "T" in t and (dt := datetime.fromisoformat(t.replace("Z", "+00:00"))).tzinfo is not None else (None, None, False)
    except ValueError:
        return None, None, False


def _check_actor_assurance(kind: str, from_agent: str, to_agent: str, to_vf: str, norm_author: str, agents_map: Mapping[str, FleetAgentEntry], actor_to_agents: Mapping[str, set[str]]) -> tuple[str | None, str | None]:
    if to_agent in agents_map and agents_map[to_agent].vendor_family != to_vf:
        return None, "vendor_family_mismatch"
    bound = actor_to_agents.get(norm_author, set())
    expected_ids = {from_agent} if kind in _REQUESTER_KINDS else ({to_agent} if kind in _RESPONDER_KINDS else {from_agent, to_agent})
    expected_entries = [agents_map[aid] for aid in expected_ids if aid in agents_map]
    expected_actors = {e.github_actor for e in expected_entries if e.github_actor}
    tier = "actor_bound_tier_1" if len(bound) == 1 else "advisory_tier_0"
    if len(expected_entries) == len(expected_ids) and all(e.github_actor for e in expected_entries):
        return (tier, None) if norm_author in expected_actors else (None, "actor_mismatch")
    if norm_author in expected_actors:
        return tier, None
    return (None, "actor_mismatch") if (bound and not (bound & expected_ids)) else ("advisory_tier_0", None)


def _validate_payload(obj: Mapping[str, Any], *, norm_author: str, comment_id: int | str | None, comment_created_at: str | None, agents_map: Mapping[str, FleetAgentEntry], actor_to_agents: Mapping[str, set[str]]) -> tuple[AgentRequestRecord | None, InvalidMarker | None]:
    rid = _clean_ident(obj.get("request_id"), _SAFE_REQUEST_ID_RE)
    fail = lambda reason, detail=None: (None, InvalidMarker(reason, comment_id, norm_author or None, rid, detail))  # noqa: E731
    if unknown := sorted(set(obj) - _ALLOWED_RECORD_KEYS):
        return fail("unknown_fields", ",".join(unknown[:6]))
    kind, verb, rev, tgt = obj.get("kind"), obj.get("verb"), obj.get("revision"), obj.get("target")
    try:
        repo = fleet_exec.validate_repo(obj["repo"].strip()) if isinstance(obj.get("repo"), str) else ""
    except fleet_exec.RunnerError:
        repo = ""
    for cond, err in ((obj.get("schema") != AGENT_REQUEST_SCHEMA, "unsupported_schema"), (not isinstance(kind, str) or kind not in VALID_KINDS, "invalid_kind"), (not isinstance(verb, str) or verb not in VALID_VERBS, "invalid_verb"), (not _is_pos_int(rev), "invalid_revision"), (rid is None, "invalid_request_id"), (not repo, "invalid_repo"), (not isinstance(tgt, Mapping) or not set(tgt).issubset(_ALLOWED_TARGET_KEYS), "invalid_target")):
        if cond:
            return fail(err)
    t_type, t_num = tgt.get("type"), tgt.get("number")
    head_sha, sha_ok = _norm_sha40(tgt.get("head_sha"), required=(verb in HEAD_SHA_REQUIRED_VERBS))
    from_agent, to_agent = _clean_ident(obj.get("from_agent"), _SAFE_AGENT_ID_RE, lower=True), _clean_ident(obj.get("to_agent"), _SAFE_AGENT_ID_RE, lower=True)
    to_vf, seq = resolve_canonical_vendor_family(obj.get("to_vendor_family")), obj.get("seq")
    res_sha, res_ok = _norm_sha40(obj.get("resolved_head_sha"), required=False)
    created_at, _, ts_ok = _parse_iso_dt(obj.get("created_at"))
    for cond, err in ((not isinstance(t_type, str) or t_type not in VALID_TARGET_TYPES, "invalid_target_type"), (not _is_pos_int(t_num), "invalid_target_number"), (verb == "fix" and t_type != "pr", "fix_requires_pr_target"), (not sha_ok, "missing_head_sha" if tgt.get("head_sha") is None else "invalid_head_sha"), (from_agent is None, "invalid_from_agent"), (to_agent is None, "invalid_to_agent"), (to_vf is None, "invalid_vendor_family"), (seq is not None and not _is_pos_int(seq), "invalid_seq"), (not res_ok, "invalid_resolved_head_sha"), (not ts_ok, "invalid_created_at")):
        if cond:
            return fail(err)
    opt: dict[str, str | None] = {}
    for name, lim in (("decision_ref", 256), ("handoff_ref", 256), ("summary", 512)):
        val = obj.get(name)
        if val is not None and (not isinstance(val, str) or len(val) > lim):
            return fail(f"invalid_{name}")
        opt[name] = sanitize_untrusted_text(val, max_chars=lim) or None if isinstance(val, str) else None
    assurance, actor_err = _check_actor_assurance(kind, from_agent, to_agent, to_vf, norm_author, agents_map, actor_to_agents)  # type: ignore[arg-type]
    if actor_err or assurance is None:
        return fail(actor_err or "actor_mismatch")
    return AgentRequestRecord(AGENT_REQUEST_SCHEMA, kind, rid, rev, verb, repo, AgentRequestTarget(t_type, t_num, head_sha), from_agent, to_agent, to_vf, norm_author, assurance, opt["decision_ref"], opt["handoff_ref"], created_at, seq, res_sha, opt["summary"], comment_id, comment_created_at), None  # type: ignore[arg-type]


def parse_agent_request_markers(body: str, *, author: str | None = None, trusted_authors: Iterable[str] | None = None, comment_id: int | str | None = None, comment_created_at: str | None = None, agents: Mapping[str, FleetAgentEntry] | None = None) -> MarkerParseResult:
    """Parse and strictly validate CODE_MOWER_AGENT_REQUEST:v1 markers from one GitHub comment."""
    if not isinstance(body, str) or MARKER_BASE_PREFIX not in body:
        return MarkerParseResult((), (), 0, frame_untrusted_data(body, source="github_comment", max_chars=240) if isinstance(body, str) and body.strip() else None)
    trusted_set = frozenset(a.strip().lower() for a in (trusted_authors or ()) if isinstance(a, str) and a.strip())
    norm_author = author.strip().lower() if isinstance(author, str) else ""
    if not norm_author or norm_author not in trusted_set:
        cnt = body.count(MARKER_BASE_PREFIX)
        return MarkerParseResult((), tuple(InvalidMarker("untrusted_author", comment_id, norm_author or None) for _ in range(cnt)), cnt, frame_untrusted_data(body, source="github_comment", max_chars=240))
    agents_map = {k.strip().lower(): v for k, v in (agents or {}).items() if isinstance(k, str) and isinstance(v, FleetAgentEntry)}
    actor_to_agents: dict[str, set[str]] = {}
    for aid, e in agents_map.items():
        if e.github_actor:
            actor_to_agents.setdefault(e.github_actor.lower(), set()).add(aid)
    records, invalids, prose_parts, pos, n = [], [], [], 0, len(body)
    while pos < n:
        if (idx := body.find(MARKER_BASE_PREFIX, pos)) == -1:
            prose_parts.append(body[pos:])
            break
        prose_parts.append(body[pos:idx])
        crlf = body.startswith(MARKER_V1_PREFIX + "\r\n", idx)
        if not (crlf or body.startswith(MARKER_V1_PREFIX + "\n", idx)):
            invalids.append(InvalidMarker("invalid_marker_header", comment_id, norm_author))
            pos = (e + len(MARKER_SUFFIX)) if (e := body.find(MARKER_SUFFIX, idx + len(MARKER_BASE_PREFIX))) != -1 else n
            continue
        if (end := body.find(MARKER_SUFFIX, p_start := idx + len(MARKER_V1_PREFIX) + (2 if crlf else 1))) == -1:
            invalids.append(InvalidMarker("unterminated_marker", comment_id, norm_author))
            break
        raw_payload, pos = body[p_start:end], end + len(MARKER_SUFFIX)
        stripped = raw_payload.strip()
        if "<!--" in raw_payload or "-->" in raw_payload or len(raw_payload.encode("utf-8")) > MAX_MARKER_PAYLOAD_BYTES + 16 or len(stripped.encode("utf-8")) > MAX_MARKER_PAYLOAD_BYTES:
            invalids.append(InvalidMarker("embedded_html_comment_delimiter" if ("<!--" in raw_payload or "-->" in raw_payload) else "payload_too_large", comment_id, norm_author))
            continue
        try:
            parsed = json.loads(stripped, object_pairs_hook=_no_dup_json_pairs, parse_constant=lambda t: (_ for _ in ()).throw(ValueError(t)))
        except (ValueError, RecursionError) as exc:
            invalids.append(InvalidMarker("duplicate_json_key" if str(exc).startswith("duplicate_json_key:") else "invalid_json", comment_id, norm_author))
            continue
        if not isinstance(parsed, dict) or _has_html_delim(parsed):
            invalids.append(InvalidMarker("payload_not_object" if not isinstance(parsed, dict) else "embedded_html_comment_delimiter", comment_id, norm_author))
            continue
        rec, inv = _validate_payload(parsed, norm_author=norm_author, comment_id=comment_id, comment_created_at=comment_created_at, agents_map=agents_map, actor_to_agents=actor_to_agents)
        (invalids.append(inv) if inv is not None else (records.append(rec) if rec is not None else None))
    prose = frame_untrusted_data(pr, source="github_comment", max_chars=240) if (pr := " ".join(p.strip() for p in prose_parts if p.strip())) else None
    return MarkerParseResult(tuple(records), tuple(invalids), 0, prose)


def _comment_id_key(raw: Any) -> tuple[int, int, str]:
    if type(raw) is int and raw >= 0:
        return (0, raw, "")
    if isinstance(raw, str) and (s := raw.strip()):
        return (0, int(s), "") if s.isascii() and s.isdigit() else (1, 0, s)
    return (2, 0, "")


def reconstruct_agent_requests(comments: Sequence[Mapping[str, Any]], *, repo: str, target_type: str, target_number: int, trusted_authors: Iterable[str], current_head_sha: str | None = None, agents: Mapping[str, FleetAgentEntry] | None = None) -> ReconstructedThreadRequests:
    """Deterministically reconstruct agent request lifecycles and fail-closed anomalies for one Issue/PR."""
    norm_repo = fleet_exec.validate_repo(repo.strip()) if isinstance(repo, str) else ""
    norm_head, head_ok = _norm_sha40(current_head_sha, required=False)
    if target_type not in VALID_TARGET_TYPES or not _is_pos_int(target_number) or not head_ok:
        raise ValueError("invalid target_type, target_number, or current_head_sha")
    trusted_set = frozenset(a.strip().lower() for a in trusted_authors if isinstance(a, str) and a.strip())
    invalids, valid_comments, rejected_untrusted, deduplicated, by_rid = [], [], 0, 0, {}
    for idx, item in enumerate(comments):
        if not isinstance(item, Mapping) or not isinstance(item.get("body"), str):
            invalids.append(InvalidMarker("invalid_comment_entry", item.get("id") if isinstance(item, Mapping) else None))
        else:
            valid_comments.append((idx, item, _parse_iso_dt(item.get("created_at"))[1] if item.get("created_at") is not None else None))
    if valid_comments and all(dt is not None for _, _, dt in valid_comments):
        valid_comments.sort(key=lambda t: (t[2], _comment_id_key(t[1].get("id")), t[0]))  # type: ignore[arg-type,return-value]
    sig = lambda r: (r.verb, r.from_agent, r.to_vendor_family, r.resolved_head_sha, r.decision_ref, r.handoff_ref, r.summary)  # noqa: E731
    for _, item, _ in valid_comments:
        user = item.get("user")
        author = user["login"] if isinstance(user, Mapping) and isinstance(user.get("login"), str) else (item["author"] if isinstance(item.get("author"), str) else "")
        res = parse_agent_request_markers(item["body"], author=author, trusted_authors=trusted_set, comment_id=item.get("id"), comment_created_at=item.get("created_at") if isinstance(item.get("created_at"), str) else None, agents=agents)
        rejected_untrusted += res.rejected_untrusted_count
        invalids.extend(res.invalid_markers)
        for rec in res.records:
            if rec.repo.lower() != norm_repo.lower() or rec.target.type != target_type or rec.target.number != target_number:
                invalids.append(InvalidMarker("target_mismatch", rec.comment_id, rec.github_actor, rec.request_id))
            else:
                by_rid.setdefault(rec.request_id, []).append(rec)
    reconstructed: list[ReconstructedAgentRequest] = []
    for rid, recs in by_rid.items():
        req_recs = [r for r in recs if r.kind == "request"]
        active_rev = max(r.revision for r in req_recs) if req_recs else recs[0].revision
        active_recs, origin = ([r for r in recs if r.revision == active_rev], next(r for r in req_recs if r.revision == active_rev)) if req_recs else (recs, recs[0])
        anomalies, authorized, seen_dedup = (set() if req_recs else {"orphan_companion_record"}), [], {}
        for r in active_recs:
            if req_recs and r.to_agent != origin.to_agent:
                (anomalies.add("ambiguous_claim") if r.kind in _CLAIMING_KINDS else invalids.append(InvalidMarker("actor_mismatch", r.comment_id, r.github_actor, rid, "to_agent_mismatch")))
            elif req_recs and r.from_agent != origin.from_agent:
                invalids.append(InvalidMarker("actor_mismatch", r.comment_id, r.github_actor, rid, "from_agent_mismatch"))
            elif req_recs and (r.to_vendor_family != origin.to_vendor_family or r.verb != origin.verb):
                anomalies.add("vendor_family_mismatch" if r.to_vendor_family != origin.to_vendor_family else "verb_mismatch")
            elif req_recs and origin.verb in HEAD_SHA_REQUIRED_VERBS and r.target.head_sha != origin.target.head_sha:
                anomalies.add("stale_head_sha")
            elif (prev := seen_dedup.get(r.dedup_key)) is not None:
                if sig(prev) == sig(r):
                    deduplicated += 1
                else:
                    anomalies.add("conflicting_duplicate")
            else:
                seen_dedup[r.dedup_key] = r
                authorized.append(r)
        resolved_sha: str | None = None
        if req_recs and origin.verb in HEAD_SHA_REQUIRED_VERBS:
            if norm_head is None or (origin.verb == "verify" and origin.target.head_sha != norm_head):
                anomalies.add("unknown_head_sha" if norm_head is None else "stale_head_sha")
            for r in (authorized if origin.verb == "fix" else ()):
                if r.kind in {"response", "resolve"}:
                    eff = r.resolved_head_sha if r.kind == "response" else (r.resolved_head_sha or resolved_sha)
                    resolved_sha = eff or resolved_sha
                    if not eff or eff == origin.target.head_sha or (norm_head and eff != norm_head):
                        anomalies.add("stale_head_sha")
        state, seen_request, has_response = ("requested" if req_recs else "invalid"), False, False
        for r in (authorized if req_recs else ()):
            if r.kind == "request":
                seen_request = True
                continue
            if not seen_request or state in TERMINAL_STATES or (state == "needs_owner" and r.kind in {"ack", "progress"}):
                continue
            nxt = KIND_TO_STATE[r.kind]
            has_response = has_response or r.kind == "response"
            if r.kind == "resolve" and not has_response:
                anomalies.add("missing_response")
            elif not (nxt in _PROGRESS_RANK and state in _PROGRESS_RANK and _PROGRESS_RANK[nxt] < _PROGRESS_RANK[state]):
                state = nxt
        if req_recs and state not in {"cancelled", "declined"} and any(r.kind == "supersede" and r.revision > active_rev and r.from_agent == origin.from_agent and r.to_agent == origin.to_agent for r in recs):
            state = "superseded"
        if req_recs and anomalies and state == "resolved":
            state = "ambiguous_claim" if "ambiguous_claim" in anomalies else ("stale_head_sha" if "stale_head_sha" in anomalies else "invalid")
        assure = "actor_bound_tier_1" if authorized and all(r.identity_assurance == "actor_bound_tier_1" for r in authorized) else "advisory_tier_0"
        reconstructed.append(ReconstructedAgentRequest(rid, origin.repo, origin.target, origin.verb, active_rev, origin.from_agent, origin.to_agent, origin.to_vendor_family, state, state == "resolved" and not anomalies, assure, resolved_sha, tuple(sorted(anomalies)), tuple(authorized)))
    return ReconstructedThreadRequests(norm_repo, target_type, target_number, norm_head, tuple(reconstructed), tuple(invalids), rejected_untrusted, deduplicated)
