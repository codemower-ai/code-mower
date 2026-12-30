"""Hosted Cloud Gate PR label and clear-stale ops parity (ADR-1096 v2, Ref #1159)."""
from __future__ import annotations
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
import re
from typing import Any, Protocol, runtime_checkable
from .. import audit_labeler_lib as lib, builder_lineage as lineage_core, decisions as cm_decisions, p2_cap, p2_gate_bridge as p2_bridge, pr_ops, vendor_families
from ..p2_graduation import P2_OWNER_CHECKIN_MARKER_PREFIX
from .auth import RepositoryAllowlist, RepositoryNotAllowedError, normalize_repo_slug
from .profiles import PermissionProfile, PermissionProfileError, assert_managed_pr_ops_label, is_managed_pr_ops_label, lookup_repo_mapping
SUPPORTED_PR_OPS_ACTIONS: frozenset[str] = frozenset({"opened", "reopened", "synchronize", "edited", "labeled", "unlabeled", "closed", "poll"})
MAX_P2_CHECKIN_COMMENT_CHARS = 16_384
_FULL_SHA_RE, _SCOPE_BC_RE, _DECISION_LINE_RE = re.compile(r"\A[0-9a-f]{40}\Z"), re.compile(r"\Abc=([0-9]+) scope=[0-9a-f]{16}\Z"), re.compile(r"(?im)^\s*code_mower_decision\b")
_CHECKIN_MARKER_RE = re.compile(rf"{re.escape(P2_OWNER_CHECKIN_MARKER_PREFIX)} head_sha=([0-9a-f]{{40}}) -->")
_CHECKIN_SCOPE_MARKER_RE = re.compile(rf"{re.escape(p2_bridge.P2_OWNER_CHECKIN_SCOPE_MARKER_PREFIX)} head_sha=([0-9a-f]{{40}}) (bc=[0-9]+ scope=[0-9a-f]{{16}}) -->")
_OWNER_HOLD_NAMES, _VALID_VERDICTS = frozenset({"needs-owner", "owner-decision"}), frozenset({"PASS", "BLOCKED"})
@runtime_checkable
class PrOpsClient(Protocol):
    """Injectable bounded GitHub issues/labels client for Cloud Gate PR ops."""
    def get_pr_state(self, repo: str, pr_number: int) -> Mapping[str, Any]: ...
    def add_labels(self, repo: str, pr_number: int, labels: Sequence[str]) -> Any: ...
    def remove_label(self, repo: str, pr_number: int, label: str) -> Any: ...
    def post_comment(self, repo: str, pr_number: int, body: str) -> Any: ...
def _norm_bot_login(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    return f"{cleaned}[bot]" if cleaned and not cleaned.endswith("[bot]") else cleaned
def _assert_bounded_p2_checkin_comment(body: object, *, expected_head_sha: str = "", expected_scope: str = "") -> tuple[str, str]:
    if not (isinstance(body, str) and body.strip() and len(body) <= MAX_P2_CHECKIN_COMMENT_CHARS):
        raise PermissionProfileError(f"P2 check-in comment must be non-empty and <= {MAX_P2_CHECKIN_COMMENT_CHARS} chars")
    marker_shas, scope_matches = [m.group(1).lower() for m in _CHECKIN_MARKER_RE.finditer(body)], list(_CHECKIN_SCOPE_MARKER_RE.finditer(body))
    if len(marker_shas) != 1 or len(scope_matches) != 1 or (expected_head_sha and marker_shas[0] != expected_head_sha.lower()) or scope_matches[0].group(1).lower() != marker_shas[0]:
        raise PermissionProfileError("P2 check-in comment must contain one exact current-head check-in marker and one base-scoped marker")
    extracted_scope = scope_matches[0].group(2).lower()
    if expected_scope and not p2_bridge._comment_matches_checkin(body, head_sha=marker_shas[0], checkin_scope=expected_scope):
        raise PermissionProfileError("P2 check-in comment does not match expected base scope")
    if body.count("<!--") != 2 or body.count("-->") != 2 or _DECISION_LINE_RE.search(body):
        raise PermissionProfileError("P2 check-in comment must not contain extra HTML comments or decision directives")
    return body, extracted_scope
def _has_existing_p2_checkin(comments: Sequence[Mapping[str, Any]], *, head_sha: str, trusted_authors: Sequence[str], checkin_scope: str = "", events: Sequence[Mapping[str, Any]] | None = None) -> bool:
    trusted, target_sha = {str(a).strip().lower() for a in trusted_authors if str(a).strip()}, head_sha.lower()
    bad_bc, bc_ts, _ = p2_bridge._base_change_info(events)
    return (not bad_bc) and any(isinstance(it, Mapping) and str(((it.get("user") if isinstance(it.get("user"), Mapping) else {}).get("login")) or "").strip().lower() in trusted and p2_bridge._comment_matches_checkin(body := str(it.get("body") or ""), head_sha=target_sha, checkin_scope=checkin_scope or None) and (bc_ts is None or ((ts := p2_cap._parse_timestamp(str(it.get("created_at") or it.get("createdAt") or "")))[0] == 1 and p2_bridge._checkin_ts_after_floor(body, ts[1], bc_ts))) for it in comments)

@dataclass(frozen=True)
class PrOpsPlan:
    """Deterministic, auditable plan (and execution outcome) for Cloud Gate PR ops."""
    status: str; repo: str; pr_number: int; head_sha: str; event_action: str; base_ref: str = ""; expected_pr_state: str = "open"  # noqa: E702
    labels_to_add: tuple[str, ...] = (); labels_to_remove: tuple[str, ...] = (); labels_to_rearm: tuple[str, ...] = ()  # noqa: E702
    p2_checkin_labels_to_add: tuple[str, ...] = (); observed_managed_labels: tuple[str, ...] = (); skipped_unmanaged_labels: tuple[str, ...] = ()  # noqa: E702
    p2_checkin_comment: str | None = None; p2_checkin_scope: str = ""; trusted_checkin_authors: tuple[str, ...] = ()  # noqa: E702
    lineage_status: str = ""; lineage_reason: str = ""; current_writer: str = ""; contributors: tuple[str, ...] = ()  # noqa: E702
    stale_cleared: bool = False; applied: bool = False; dry_run: bool = True; profile: str = ""; reason: str = ""; owner_hold_labels: tuple[str, str] = ("needs-owner", "owner-decision")  # noqa: E702
    def __post_init__(self) -> None:
        if type(self.pr_number) is not int or self.pr_number <= 0 or not isinstance(self.owner_hold_labels, tuple) or len(self.owner_hold_labels) != 2 or not all(isinstance(x, str) and x.strip() for x in self.owner_hold_labels):
            raise ValueError("pr_number must be a positive integer and owner_hold_labels a 2-tuple of non-empty strings")
        for lbl in (*self.labels_to_add, *self.labels_to_remove, *self.labels_to_rearm, *self.p2_checkin_labels_to_add):
            assert_managed_pr_ops_label(lbl)
        if any(lbl.lower() not in {x.strip().lower() for x in self.owner_hold_labels} or lbl.lower().startswith("builder:") for lbl in self.p2_checkin_labels_to_add):
            raise PermissionProfileError("p2_checkin_labels_to_add must be non-builder owner_hold_labels")
        if self.p2_checkin_comment is not None:
            _assert_bounded_p2_checkin_comment(self.p2_checkin_comment, expected_head_sha=self.head_sha, expected_scope=self.p2_checkin_scope)
    @property
    def has_mutations(self) -> bool:
        return bool(self.labels_to_add or self.labels_to_remove or self.labels_to_rearm or self.p2_checkin_labels_to_add or self.p2_checkin_comment is not None)
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self); d["has_p2_checkin_comment"] = d.pop("p2_checkin_comment") is not None  # noqa: E702
        return {k: list(v) if isinstance(v, tuple) else v for k, v in d.items()}
def _resolve_lane_verdicts(lanes: Sequence[pr_ops.LaneSpec], raw: Mapping[str, str] | None) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, verdict in (raw or {}).items():
        token, v_norm = str(key or "").strip().lower().replace("_", "-"), str(verdict or "").strip().upper()
        if not token or v_norm not in _VALID_VERDICTS or (token in normalized and normalized[token] != v_norm):
            raise ValueError(f"invalid or conflicting fresh verdict entry: {key!r}={verdict!r}")
        normalized[token] = v_norm
    id_counts, d_counts = {}, {}
    for ln in lanes:
        nid, d = ln.id.strip().lower().replace("_", "-"), ln.dispatch_lane.strip().lower().replace("_", "-")
        id_counts[nid], d_counts[d] = id_counts.get(nid, 0) + 1, d_counts.get(d, 0) + 1
    key_to_lane = {ln.id.strip().lower().replace("_", "-"): ln.id for ln in lanes if id_counts[ln.id.strip().lower().replace("_", "-")] == 1}
    key_to_lane.update({d: ln.id for ln in lanes if d_counts[d := ln.dispatch_lane.strip().lower().replace("_", "-")] == 1 and d not in id_counts})
    ag_cli = [ln.id for ln in lanes if ln.dispatch_lane.strip().lower() == "antigravity_cli"]
    if len(ag_cli) == 1 and "antigravity" not in key_to_lane and "antigravity" not in id_counts and "antigravity" not in d_counts:
        key_to_lane["antigravity"] = ag_cli[0]
    resolved: dict[str, str] = {}
    for token, verdict in normalized.items():
        if (tid := key_to_lane.get(token)) is not None:
            if tid in resolved and resolved[tid] != verdict:
                raise ValueError(f"conflicting fresh verdicts for lane {tid!r}")
            resolved[tid] = verdict
    return resolved

def _label_bot_attributed(label: str, events: Sequence[Mapping[str, Any]], trusted_authors: Sequence[str]) -> bool:
    trusted = {str(a).strip().lower() for a in trusted_authors if str(a).strip()}
    last_actor = next((str(((ev.get("actor") if isinstance(ev.get("actor"), Mapping) else {}).get("login")) or "").strip().lower() for ev in reversed(events) if isinstance(ev, Mapping) and str(ev.get("event") or "") == "labeled" and str(((ev.get("label") if isinstance(ev.get("label"), Mapping) else {}).get("name")) or "").lower() == label.lower()), "")
    return bool(last_actor and last_actor in trusted)
def _scope_bc_mismatch(scope: str, live_events: Sequence[Mapping[str, Any]] | None) -> tuple[bool, float | None]:
    m = _SCOPE_BC_RE.fullmatch(str(scope or "").strip().lower())
    if m is None or live_events is None:
        return True, None
    bad_bc, bc_ts, live_bc = p2_bridge._base_change_info(live_events)
    return (True, None) if bad_bc or int(m.group(1)) != live_bc else (False, bc_ts)
def _owner_removed_in_scope(events: Sequence[Mapping[str, Any]] | None, trusted_authors: Sequence[str]) -> frozenset[str]:
    if not events:
        return frozenset()
    trusted = {str(a).strip().lower() for a in trusted_authors if str(a).strip()}
    start = max((i for i, ev in enumerate(events) if isinstance(ev, Mapping) and str(ev.get("event") or "") in (*p2_bridge._BASE_CHANGE_EVENTS, "head_ref_force_pushed", "committed")), default=-1)
    last_ev: dict[str, tuple[str, str]] = {}
    for ev in events[start + 1 :]:
        if isinstance(ev, Mapping) and (en := str(ev.get("event") or "")) in {"labeled", "unlabeled"} and (lname := str(((ev.get("label") if isinstance(ev.get("label"), Mapping) else {}).get("name")) or "").lower()):
            last_ev[lname] = (en, str(((ev.get("actor") if isinstance(ev.get("actor"), Mapping) else {}).get("login")) or "").strip().lower())
    return frozenset(lbl for lbl, (en, act) in last_ev.items() if en == "unlabeled" and act not in trusted)
def _has_fresh_checkin(comments: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]], *, head_sha: str, trusted_authors: Sequence[str]) -> bool:
    bad_bc, bc_ts, live_bc = p2_bridge._base_change_info(events)
    if bad_bc:
        return True
    trusted, h_low, entries = {str(a).strip().lower() for a in trusted_authors if str(a).strip()}, head_sha.lower(), []
    for idx, it in enumerate(comments):
        if not isinstance(it, Mapping) or str(((it.get("user") if isinstance(it.get("user"), Mapping) else {}).get("login")) or "").strip().lower() not in trusted or (ts := p2_cap._parse_timestamp(str(it.get("created_at") or it.get("createdAt") or "")))[0] != 1:
            continue
        cid, body = (it["id"] if type(it.get("id")) is int else 0), str(it.get("body") or "")
        scoped = {m.group(1).lower(): int(m.group(2).split()[0][3:]) for m in _CHECKIN_SCOPE_MARKER_RE.finditer(body)}
        entries.extend((ts[1], scoped.get(m.group(1).lower()), cid, idx, m.group(1).lower(), body) for m in _CHECKIN_MARKER_RE.finditer(body))
    if not entries:
        return False
    t, bc, _, _, sha, body = max(entries, key=lambda e: (e[0], e[1] if e[1] is not None else -1, e[2], e[3]))
    return sha == h_low and (bc_ts is None or p2_bridge._checkin_ts_after_floor(body, t, bc_ts)) and (bc is None or bc == live_bc)
def _norm_label_events(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [({**ev, "label": {**ev["label"], "name": str(ev["label"].get("name") or "").lower()}} if isinstance(ev, Mapping) and isinstance(ev.get("label"), Mapping) else ev) for ev in events]
def _unapplied_ci(missing: Sequence[str], *, comments: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]], head_sha: str, trusted: Sequence[str], scope: str, min_ts: float | None) -> list[str]:
    by_low = {lbl.lower(): lbl for lbl in missing}
    return [by_low[k] for k in p2_bridge._unapplied_checkin_labels(list(by_low), comments=comments, events=_norm_label_events(events), head_sha=head_sha, trusted_authors=trusted, checkin_scope=scope or None, min_created_at=min_ts) if k in by_low]
def _is_bot_hold_ci(comments: Sequence[Mapping[str, Any]], events: Sequence[Mapping[str, Any]], *, head_sha: str, needs_lbl: str, dec_lbl: str, labels: Sequence[str], trusted: Sequence[str]) -> tuple[bool, bool]:
    n_low, d_low = needs_lbl.strip().lower(), dec_lbl.strip().lower()
    if not n_low or not d_low or n_low == d_low:
        return False, False
    return p2_bridge.is_bot_p2_checkin_hold(comments, _norm_label_events(events), head_sha=head_sha, needs_owner_label=n_low, owner_decision_label=d_low, labels=tuple(str(x).lower() for x in labels), trusted_authors=trusted)
def _owner_surface_labels(cfg: Mapping[str, Any]) -> tuple[str, str, str]:
    oc = cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}
    return (str(oc.get("needs_owner_label") or "").strip() or "needs-owner"), (str(oc.get("owner_decision_label") or "").strip() or "owner-decision"), (str(oc.get("gate_override_label") or "").strip() or "gate:override").lower()
def _extract_live_pr_fields(payload: Mapping[str, Any]) -> tuple[str, str, str, dict[str, str] | None, dict[str, str] | None, Sequence[Mapping[str, Any]] | None, Sequence[Mapping[str, Any]] | None]:
    head, base = (payload.get("head") if isinstance(payload.get("head"), Mapping) else {}), (payload.get("base") if isinstance(payload.get("base"), Mapping) else {})
    live_all = {n.lower(): n for item in payload["labels"] for n in [item["name"] if isinstance(item, Mapping) and isinstance(item.get("name"), str) else item] if isinstance(n, str) and n} if isinstance(payload.get("labels"), (list, tuple, set, frozenset)) else None
    live_managed = {k: v for k, v in live_all.items() if is_managed_pr_ops_label(v)} if live_all is not None else None
    return str(payload.get("state") or "").strip().lower(), str(payload.get("head_sha") or head.get("sha") or "").strip().lower(), str(payload.get("base_ref") or base.get("ref") or "").strip(), live_managed, live_all, (payload["comments"] if isinstance(payload.get("comments"), (list, tuple)) else None), (payload["events"] if isinstance(payload.get("events"), (list, tuple)) else None)

def plan_pr_ops(
    *, repo: str, pr_number: int, event_action: str, head_sha: str, head_ref: str, base_ref: str, pr_author: str, current_labels: Sequence[str], cfg: Mapping[str, Any], pr_state: str = "open", is_fork: bool = False, head_repo: str = "", base_repo: str = "", commit_messages: Sequence[str] = (), commit_authors: Sequence[str | None] | None = None, comments: Sequence[Mapping[str, Any]] = (), events: Sequence[Mapping[str, Any]] | None = None, decision_authorities: Sequence[str] | None = None, previous_head_sha: str = "", previous_base_ref: str = "", base_ref_changed: bool = False, changed_label: str = "", fresh_verdicts: Mapping[str, str] | None = None, lane_profile: str = "", p2_checkin_comment: str | None = None, p2_checkin_scope: str = "", p2_checkin_labels: Sequence[str] = (), trusted_checkin_authors: Sequence[str] = ("github-actions[bot]",), app_bot_login: str = "",
) -> PrOpsPlan:
    """Purely compute an idempotent Cloud Gate PR ops plan with zero remote I/O."""
    repo_slug = normalize_repo_slug(repo)
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")
    action, sha_low, state_low, cur_base = str(event_action or "").strip().lower(), str(head_sha or "").strip().lower(), str(pr_state or "open").strip().lower(), str(base_ref or "").strip()
    needs_owner_lbl, owner_decision_lbl, override_low = _owner_surface_labels(cfg)
    def _is_safe(lbl: str) -> bool: return is_managed_pr_ops_label(lbl) and lbl.lower() != override_low  # noqa: E701
    if action not in SUPPORTED_PR_OPS_ACTIONS:
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason=f"unsupported action: {action}")
    live_by_low = {lbl.lower(): lbl for lbl in current_labels if isinstance(lbl, str) and lbl}
    obs_managed = tuple(sorted(k for k, v in live_by_low.items() if is_managed_pr_ops_label(v)))
    all_lanes = pr_ops.extract_lane_specs(cfg, include_non_authority=True, all_configured=True)
    if state_low == "closed":
        if base_repo and normalize_repo_slug(base_repo) != repo_slug:
            return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, expected_pr_state="closed", reason="closed PR repository mismatch")
        hold_lows = {needs_owner_lbl.lower(), owner_decision_lbl.lower()} | _OWNER_HOLD_NAMES
        to_rm = tuple(dict.fromkeys(live_by_low[lbl.lower()] for ln in all_lanes for lbl in (ln.needs, ln.done, ln.blocked) if lbl.lower() in live_by_low and lbl.lower() not in hold_lows and _is_safe(live_by_low[lbl.lower()])))
        return PrOpsPlan("ok", repo_slug, pr_number, sha_low, action, base_ref=cur_base, expected_pr_state="closed", labels_to_remove=to_rm, observed_managed_labels=obs_managed, owner_hold_labels=(needs_owner_lbl, owner_decision_lbl), reason="cleaned audit labels on close")
    if action == "closed" or state_low != "open" or is_fork or (head_repo and normalize_repo_slug(head_repo) != repo_slug) or (base_repo and normalize_repo_slug(base_repo) != repo_slug):
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="PR not open or fork")
    prev_sha, prev_base = str(previous_head_sha or "").strip().lower(), str(previous_base_ref or "").strip()
    if not _FULL_SHA_RE.fullmatch(sha_low) or (prev_sha and not _FULL_SHA_RE.fullmatch(prev_sha)):
        raise ValueError("PR head SHA or previous_head_sha invalid")
    head_changed, base_changed = (action == "synchronize") or bool(prev_sha and prev_sha != sha_low), bool(base_ref_changed) or bool(prev_base and prev_base != cur_base)
    stale_trigger = head_changed or base_changed
    if action == "edited" and not base_changed:
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="edited without base branch change")
    lanes, identity = pr_ops.extract_lane_specs(cfg, lane_profile=lane_profile), lib.lineage_identity(cfg)
    if action in {"labeled", "unlabeled"} and (cl := changed_label.strip().lower()) and not (cl.startswith("builder:") or any(k == cl for k, _ in identity.labels) or any(cl in {ln.needs.lower(), ln.done.lower(), ln.blocked.lower()} for ln in all_lanes)):
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="unrelated label event")
    hold_cfg_lows = {needs_owner_lbl.lower(), owner_decision_lbl.lower()}
    if ((hold_cfg_lows | _OWNER_HOLD_NAMES) & ({lbl.lower() for ln in all_lanes for lbl in (ln.needs, ln.done, ln.blocked)} | {lbl.lower() for lbl, _ in identity.labels})) or any(h.startswith("builder:") for h in hold_cfg_lows):
        raise ValueError("owner_surface hold labels must not overlap audit lane or builder labels")
    auths = tuple(decision_authorities) if decision_authorities is not None else cm_decisions.decision_authorities_from_config(cfg)
    _, lineage = lib.lineage_decision(lineage_core.Target(repo_slug, pr_number, head_ref, sha_low), identity, lineage_core.Authorities(auths), lineage_core.History(list(comments)), author=pr_author, labels=tuple(live_by_low.values()), commit_messages=tuple(commit_messages) if identity.enabled else (), commit_authors=tuple(commit_authors) if (identity.enabled and commit_authors is not None) else None)
    lineage_ready, verdicts_evaluated = lineage.status == "ready", (fresh_verdicts is not None) and (not base_changed)
    verdicts = _resolve_lane_verdicts(lanes, fresh_verdicts) if verdicts_evaluated else {}
    all_trusted = tuple(dict.fromkeys([*trusted_checkin_authors, *([_norm_bot_login(app_bot_login)] if _norm_bot_login(app_bot_login) else [])]))
    owner_labels = tuple(dict.fromkeys(lbl for lbl in (needs_owner_lbl, owner_decision_lbl) if _is_safe(lbl)))
    adds, removes, rearms, skipped_unmanaged = [], [], [], []
    _q_add = lambda lbl: (adds if _is_safe(lbl) else skipped_unmanaged).append(lbl)  # noqa: E731
    _q_rm = lambda lbl: (removes if _is_safe(lbl) else skipped_unmanaged).append(lbl)  # noqa: E731
    ext_lbl = f"builder:{lineage_core.EXTERNAL_BOT_LANE}"
    mapped_ext = dict(identity.labels).get(ext_lbl)
    if identity.enabled and commit_authors is not None and ext_lbl in live_by_low and (mapped_ext in (None, lineage_core.EXTERNAL_BOT_LANE) or mapped_ext != lineage.current_writer) and (not lineage_ready or lineage.current_writer != lineage_core.EXTERNAL_BOT_LANE):
        _q_rm(live_by_low[ext_lbl])
    if lineage_ready and (writer := lineage.current_writer):
        lbl_map, def_lbl = dict(identity.labels), f"builder:{writer}"
        if not ({lbl for lbl, ln in identity.labels if ln == writer} | ({def_lbl} if lbl_map.get(def_lbl, writer) == writer else set())).intersection(live_by_low):
            if chosen := (def_lbl if lbl_map.get(def_lbl, writer) == writer else next((lbl for lbl, ln in identity.labels if ln == writer and lbl.startswith("builder:")), "")):
                _q_add(chosen)
    if stale_trigger:
        if events is not None and needs_owner_lbl and owner_decision_lbl and not _has_fresh_checkin(comments, events, head_sha=sha_low, trusted_authors=all_trusted):
            is_bot_hold, is_fresh_hold = _is_bot_hold_ci(comments, events, head_sha=sha_low, needs_lbl=needs_owner_lbl, dec_lbl=owner_decision_lbl, labels=tuple(live_by_low.values()), trusted=all_trusted)
            if is_bot_hold and not is_fresh_hold:
                [_q_rm(live_by_low[lbl.lower()]) for lbl in owner_labels if lbl.lower() in live_by_low and _label_bot_attributed(live_by_low[lbl.lower()], events, all_trusted)]
        active_ids = {ln.id for ln in lanes}
        [_q_rm(live_by_low[t.lower()]) for ln in all_lanes if ln.id not in active_ids for t in (ln.done, ln.blocked) if t.lower() in live_by_low]
    for lane in lanes:
        admitted = lineage_ready and lineage_core.admit(lineage, lane.author_lane) and not any(vendor_families.same_vendor_family(c, lane.author_lane) for c in lineage.contributors)
        if lineage_ready and not admitted:
            [_q_rm(live_by_low[lbl.lower()]) for lbl in (lane.needs, lane.done, lane.blocked) if lbl.lower() in live_by_low]
            continue
        present_terms = [live_by_low[lbl.lower()] for lbl in (lane.done, lane.blocked) if lbl.lower() in live_by_low]
        if verdict := verdicts.get(lane.id, ""):
            desired = lane.done if verdict == "PASS" else lane.blocked
            [_q_rm(t) for t in present_terms if t.lower() != desired.lower()]
            lineage_ready and desired.lower() not in live_by_low and _q_add(desired)
            lineage_ready and lane.needs.lower() in live_by_low and _q_rm(live_by_low[lane.needs.lower()])
            continue
        clear_lane_terms = stale_trigger or verdicts_evaluated
        clear_lane_terms and [_q_rm(t) for t in present_terms]
        if lineage_ready and not lane.manual and (clear_lane_terms or not present_terms):
            if lane.needs.lower() not in live_by_low:
                _q_add(lane.needs)
            elif (stale_trigger or (verdicts_evaluated and present_terms)) and lane.driver != "local_cli":
                (rearms if _is_safe(lane.needs) else skipped_unmanaged).append(live_by_low[lane.needs.lower()])
    allowed_checkin_lows, validated_checkin_labels = {lbl.lower() for lbl in owner_labels}, []
    for lbl in p2_checkin_labels:
        if (checked := assert_managed_pr_ops_label(lbl)).lower() not in allowed_checkin_lows:
            raise PermissionProfileError(f"P2 check-in label {lbl!r} must be an allowed owner check-in label ({sorted(allowed_checkin_lows)})")
        validated_checkin_labels.append(checked)
    validated_checkin_body, extracted_scope = (_assert_bounded_p2_checkin_comment(p2_checkin_comment, expected_head_sha=sha_low, expected_scope=p2_checkin_scope) if p2_checkin_comment is not None else (None, ""))
    eff_scope, planned_comment, checkin_adds = (p2_checkin_scope.strip().lower() or extracted_scope), None, []
    if lineage_ready and not stale_trigger and (validated_checkin_body is not None or validated_checkin_labels):
        bc_invalid = (events is not None) and _scope_bc_mismatch(eff_scope, events)[0]
        owner_removed, already_posted = _owner_removed_in_scope(events, all_trusted), _has_existing_p2_checkin(comments, head_sha=sha_low, trusted_authors=all_trusted, checkin_scope=eff_scope, events=events)
        missing_checkin = [lbl for lbl in validated_checkin_labels if lbl.lower() not in live_by_low and lbl.lower() not in owner_removed]
        if not bc_invalid and validated_checkin_body is not None and not already_posted:
            planned_comment, checkin_adds = validated_checkin_body, missing_checkin
        elif not bc_invalid and already_posted and missing_checkin and events is not None and not (bc := p2_bridge._base_change_info(events))[0]:
            checkin_adds = _unapplied_ci(missing_checkin, comments=comments, events=events, head_sha=sha_low, trusted=all_trusted, scope=eff_scope, min_ts=bc[1])
    dedup_rm = tuple(dict.fromkeys(removes))
    dedup_rearm = tuple(dict.fromkeys(lbl for lbl in rearms if lbl.lower() not in {x.lower() for x in dedup_rm}))
    rm_lows = {lbl.lower() for lbl in (*dedup_rm, *dedup_rearm)}
    dedup_add = tuple(dict.fromkeys(lbl for lbl in adds if lbl.lower() not in live_by_low and lbl.lower() not in rm_lows))
    dedup_checkin_add = tuple(dict.fromkeys(lbl for lbl in checkin_adds if lbl.lower() not in live_by_low and lbl.lower() not in rm_lows and lbl.lower() not in {x.lower() for x in dedup_add}))
    return PrOpsPlan(status="ok" if lineage_ready else "skipped_lineage", repo=repo_slug, pr_number=pr_number, head_sha=sha_low, event_action=action, base_ref=cur_base, expected_pr_state="open", labels_to_add=dedup_add, labels_to_remove=dedup_rm, labels_to_rearm=dedup_rearm, p2_checkin_labels_to_add=dedup_checkin_add, observed_managed_labels=obs_managed, skipped_unmanaged_labels=tuple(dict.fromkeys(skipped_unmanaged)), p2_checkin_comment=planned_comment, p2_checkin_scope=eff_scope, trusted_checkin_authors=all_trusted, lineage_status=lineage.status, lineage_reason=lineage.reason, current_writer=lineage.current_writer or "", contributors=lineage.contributors, stale_cleared=bool((stale_trigger or verdicts_evaluated) and (dedup_rm or dedup_rearm)), applied=False, dry_run=True, reason=f"lineage {lineage.status}: {lineage.reason}" if not lineage_ready else ("clear_stale_reconciled" if stale_trigger else "reconciled"), owner_hold_labels=(needs_owner_lbl, owner_decision_lbl))
def execute_pr_ops_plan(plan: PrOpsPlan, *, profile: PermissionProfile, client: PrOpsClient | None = None, allowlist: RepositoryAllowlist | None = None, repo_modes: Mapping[str, str] | None = None, dry_run: bool = False) -> PrOpsPlan:
    """Execute ``plan`` ONLY when ``profile`` opts into PR ops, allowlist + repo_modes authorize repo, and live PR matches."""
    allowlist is not None and allowlist.assert_allowed(plan.repo)
    [assert_managed_pr_ops_label(lbl) for lbl in (*plan.labels_to_add, *plan.labels_to_remove, *plan.labels_to_rearm, *plan.p2_checkin_labels_to_add)]
    plan.p2_checkin_comment is not None and _assert_bounded_p2_checkin_comment(plan.p2_checkin_comment, expected_head_sha=plan.head_sha, expected_scope=plan.p2_checkin_scope)
    if repo_modes is not None:
        norm_modes = {str(k).strip().lower(): str(v or "").strip().lower() for k, v in repo_modes.items()}
        repo_mode = lookup_repo_mapping(norm_modes, plan.repo, default="shadow") or "shadow"
    else:
        repo_mode = "active"
    if dry_run or not profile.allows_pr_ops or repo_mode != "active":
        note = "dry_run" if dry_run else ("per-repo shadow mode" if repo_mode != "active" else f"profile {profile.name!r} does not opt in to pr_ops mutations")
        return replace(plan, applied=False, dry_run=True, profile=profile.name, reason=f"{plan.reason} ({note})" if plan.reason else note)
    if plan.status == "skipped" or not plan.has_mutations:
        return replace(plan, applied=False, dry_run=False, profile=profile.name)
    if allowlist is None:
        raise RepositoryNotAllowedError("explicit RepositoryAllowlist is required before executing PR ops mutations")
    if client is None:
        raise ValueError("PrOpsClient is required when applying mutations in active_pr_ops mode")
    [profile.assert_mutation_allowed(op) for cond, op in ((bool(plan.labels_to_remove or plan.labels_to_rearm), "remove_managed_label"), (bool(plan.labels_to_add or plan.labels_to_rearm or plan.p2_checkin_labels_to_add), "add_managed_label"), (plan.p2_checkin_comment is not None, "post_p2_checkin_comment")) if cond]
    live_state, live_sha, live_base, live_managed_map, live_all_map, live_comments, live_events = _extract_live_pr_fields(client.get_pr_state(plan.repo, plan.pr_number))
    if live_state != plan.expected_pr_state or live_managed_map is None or live_all_map is None or frozenset(live_managed_map) != frozenset(plan.observed_managed_labels) or (plan.expected_pr_state == "open" and (live_sha != plan.head_sha or (plan.base_ref and live_base != plan.base_ref))):
        return replace(plan, status="skipped", applied=False, dry_run=False, profile=profile.name, reason="live PR state, head, base, or managed labels changed or unavailable before mutation")
    bot_login = _norm_bot_login(getattr(client, "app_bot_login", ""))
    trusted = tuple(dict.fromkeys([*(plan.trusted_checkin_authors or ("github-actions[bot]",)), *([bot_login] if bot_login else [])]))
    cfg_pair = (plan.owner_hold_labels[0].strip() or "needs-owner", plan.owner_hold_labels[1].strip() or "owner-decision")
    cfg_lows, extra_def_lows = frozenset(x.lower() for x in cfg_pair), _OWNER_HOLD_NAMES - frozenset(x.lower() for x in cfg_pair)
    all_hold_lows = cfg_lows | _OWNER_HOLD_NAMES
    effective_adds = tuple(dict.fromkeys(lbl for lbl in plan.labels_to_add if lbl.lower() not in all_hold_lows))
    effective_removes = list(dict.fromkeys(live_managed_map[lbl.lower()] for lbl in plan.labels_to_remove if lbl.lower() in live_managed_map and lbl.lower() not in extra_def_lows))
    effective_rearms = list(dict.fromkeys(live_managed_map[lbl.lower()] for lbl in plan.labels_to_rearm if lbl.lower() in live_managed_map and lbl.lower() not in all_hold_lows and lbl.lower() not in {x.lower() for x in effective_removes}))
    def _ensure_history(*, force: bool = False) -> bool:
        nonlocal live_events, live_comments, live_all_map
        has_ev, has_cm, fetched = hasattr(client, "list_events"), hasattr(client, "list_comments"), False
        if (force or live_events is None) and has_ev:
            live_events, live_comments, fetched = client.list_events(plan.repo, plan.pr_number), (client.list_comments(plan.repo, plan.pr_number) if has_cm else live_comments), True
        elif (force or live_comments is None) and has_cm:
            live_comments, fetched = client.list_comments(plan.repo, plan.pr_number), True
        if force or fetched:
            st2, sha2, base2, m2, a2, c2, e2 = _extract_live_pr_fields(client.get_pr_state(plan.repo, plan.pr_number))
            if not force and (m2 is None or a2 is None or frozenset(m2) != frozenset(plan.observed_managed_labels)):
                return False
            live_all_map = a2 if a2 is not None else live_all_map
            live_events, live_comments = (live_events if has_ev else (e2 if force or e2 is not None else live_events)), (live_comments if has_cm else (c2 if force or c2 is not None else live_comments))
            return st2 == plan.expected_pr_state and (plan.expected_pr_state != "open" or (sha2 == plan.head_sha and (not plan.base_ref or base2 == plan.base_ref)))
        return True
    if any(lbl.lower() in cfg_lows for lbl in effective_removes):
        if not _ensure_history():
            return replace(plan, status="skipped", applied=False, dry_run=False, profile=profile.name, reason="live PR state, head, or base changed while fetching history")
        cfg_stale = bool(live_events is not None and live_comments is not None and not _has_fresh_checkin(live_comments, live_events, head_sha=plan.head_sha, trusted_authors=trusted) and (hold := _is_bot_hold_ci(live_comments, live_events, head_sha=plan.head_sha, needs_lbl=cfg_pair[0], dec_lbl=cfg_pair[1], labels=tuple(live_all_map.values()), trusted=trusted))[0] and not hold[1])
        effective_removes = [lbl for lbl in effective_removes if lbl.lower() not in cfg_lows or (cfg_stale and live_events is not None and _label_bot_attributed(lbl, live_events, trusted))]
    for lbl in effective_removes:
        profile.assert_mutation_allowed("remove_managed_label"); client.remove_label(plan.repo, plan.pr_number, assert_managed_pr_ops_label(lbl))  # noqa: E702
    effective_adds and (profile.assert_mutation_allowed("add_managed_label"), client.add_labels(plan.repo, plan.pr_number, tuple(assert_managed_pr_ops_label(lbl) for lbl in effective_adds)))
    if effective_rearms:
        removed_rearm: list[str] = []
        try:
            for lbl in effective_rearms:
                profile.assert_mutation_allowed("remove_managed_label"); client.remove_label(plan.repo, plan.pr_number, assert_managed_pr_ops_label(lbl)); removed_rearm.append(lbl)  # noqa: E702
            profile.assert_mutation_allowed("add_managed_label"); client.add_labels(plan.repo, plan.pr_number, tuple(assert_managed_pr_ops_label(lbl) for lbl in effective_rearms))  # noqa: E702
        except Exception:
            with suppress(Exception):
                removed_rearm and client.add_labels(plan.repo, plan.pr_number, tuple(removed_rearm))
            raise
    comment_to_post, checkin_labels_applied = plan.p2_checkin_comment, tuple(lbl for lbl in plan.p2_checkin_labels_to_add if lbl.lower() in cfg_lows and not lbl.lower().startswith("builder:"))
    if comment_to_post is not None or checkin_labels_applied:
        if not _ensure_history(force=bool(effective_removes or effective_adds or effective_rearms)):
            comment_to_post, checkin_labels_applied = None, ()
        elif live_comments is None:
            raise ValueError("live PR comments are required before applying P2 check-in mutations")
        else:
            bc_invalid, bc_ts = _scope_bc_mismatch(plan.p2_checkin_scope, live_events)
            checkin_labels_applied = tuple(lbl for lbl in checkin_labels_applied if lbl.lower() not in _owner_removed_in_scope(live_events, trusted))
            unapplied = lambda: tuple(_unapplied_ci(checkin_labels_applied, comments=live_comments, events=live_events, head_sha=plan.head_sha, trusted=trusted, scope=plan.p2_checkin_scope, min_ts=bc_ts)) if live_events is not None else ()  # noqa: E731
            if bc_invalid:
                comment_to_post, checkin_labels_applied = None, ()
            elif comment_to_post is not None and _has_existing_p2_checkin(live_comments, head_sha=plan.head_sha, trusted_authors=trusted, checkin_scope=plan.p2_checkin_scope, events=live_events):
                comment_to_post, checkin_labels_applied = None, unapplied()
            elif comment_to_post is not None:
                profile.assert_mutation_allowed("post_p2_checkin_comment"); client.post_comment(plan.repo, plan.pr_number, _assert_bounded_p2_checkin_comment(comment_to_post, expected_head_sha=plan.head_sha, expected_scope=plan.p2_checkin_scope)[0])  # noqa: E702
            elif checkin_labels_applied:
                checkin_labels_applied = unapplied()
    checkin_labels_applied and (profile.assert_mutation_allowed("add_managed_label"), client.add_labels(plan.repo, plan.pr_number, tuple(assert_managed_pr_ops_label(lbl) for lbl in checkin_labels_applied)))
    return replace(plan, labels_to_add=effective_adds, labels_to_remove=tuple(effective_removes), labels_to_rearm=tuple(effective_rearms), p2_checkin_comment=comment_to_post, p2_checkin_labels_to_add=checkin_labels_applied, applied=bool(effective_removes or effective_adds or effective_rearms or checkin_labels_applied or comment_to_post is not None), dry_run=False, profile=profile.name)

def reconcile_cloud_gate_pr_ops(*, profile: PermissionProfile, client: PrOpsClient | None = None, allowlist: RepositoryAllowlist | None = None, repo_modes: Mapping[str, str] | None = None, dry_run: bool = False, **plan_kwargs: Any) -> PrOpsPlan:
    """Plan and (when opted in) apply bounded Cloud Gate PR ops in one call."""
    if not plan_kwargs.get("app_bot_login") and client is not None and (bot := getattr(client, "app_bot_login", "")):
        plan_kwargs["app_bot_login"] = bot
    return execute_pr_ops_plan(plan_pr_ops(**plan_kwargs), profile=profile, client=client, allowlist=allowlist, repo_modes=repo_modes, dry_run=dry_run)
