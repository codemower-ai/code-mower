"""Hosted Cloud Gate PR label and clear-stale ops parity (ADR-1096 v2, Ref #1159).

Standalone planning & bounded execution module (file-disjoint from reconciler.py
for Wave 1 Slice A2; follow-on slice wires Reconciler/client HTTP calls).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
import re
from typing import Any, Protocol, runtime_checkable

from .. import audit_labeler_lib as lib, builder_lineage as lineage_core, decisions as cm_decisions, pr_ops, vendor_families
from ..p2_graduation import P2_OWNER_CHECKIN_MARKER_PREFIX
from .auth import RepositoryAllowlist, RepositoryNotAllowedError, normalize_repo_slug
from .profiles import PermissionProfile, PermissionProfileError, assert_managed_pr_ops_label, is_managed_pr_ops_label

SUPPORTED_PR_OPS_ACTIONS: frozenset[str] = frozenset(
    {"opened", "reopened", "synchronize", "edited", "labeled", "unlabeled", "closed", "poll"}
)
MAX_P2_CHECKIN_COMMENT_CHARS = 16_384
_FULL_SHA_RE = re.compile(r"\A[0-9a-f]{40}\Z")
_CHECKIN_MARKER_RE = re.compile(rf"{re.escape(P2_OWNER_CHECKIN_MARKER_PREFIX)}\s*head_sha=([0-9a-f]{{40}})\s*-->", re.IGNORECASE)
_DECISION_LINE_RE = re.compile(r"(?im)^\s*code_mower_decision\b")
_VALID_VERDICTS = frozenset({"PASS", "BLOCKED"})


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

def _assert_bounded_p2_checkin_comment(body: object, *, expected_head_sha: str = "") -> str:
    if not isinstance(body, str) or not body.strip() or len(body) > MAX_P2_CHECKIN_COMMENT_CHARS:
        raise PermissionProfileError(f"P2 check-in comment must be non-empty and <= {MAX_P2_CHECKIN_COMMENT_CHARS} chars")
    marker_shas = [m.group(1).lower() for m in _CHECKIN_MARKER_RE.finditer(body)]
    if len(marker_shas) != 1 or (expected_head_sha and marker_shas[0] != expected_head_sha.lower()):
        raise PermissionProfileError("P2 check-in comment must contain one exact current-head check-in marker")
    if body.count("<!--") != 1 or body.count("-->") != 1 or _DECISION_LINE_RE.search(body):
        raise PermissionProfileError("P2 check-in comment must not contain extra HTML comments or decision directives")
    return body

def _has_existing_p2_checkin(comments: Sequence[Mapping[str, Any]], *, head_sha: str, trusted_authors: Sequence[str]) -> bool:
    trusted, target_sha = {str(a).strip().lower() for a in trusted_authors if str(a).strip()}, head_sha.lower()
    return any(isinstance(it, Mapping) and str(((it.get("user") if isinstance(it.get("user"), Mapping) else {}).get("login")) or "").strip().lower() in trusted and any(m.group(1).lower() == target_sha for m in _CHECKIN_MARKER_RE.finditer(str(it.get("body") or ""))) for it in comments)

@dataclass(frozen=True)
class PrOpsPlan:
    """Deterministic, auditable plan (and execution outcome) for Cloud Gate PR ops."""
    status: str; repo: str; pr_number: int; head_sha: str; event_action: str; base_ref: str = ""; expected_pr_state: str = "open"  # noqa: E702
    labels_to_add: tuple[str, ...] = (); labels_to_remove: tuple[str, ...] = (); labels_to_rearm: tuple[str, ...] = ()  # noqa: E702
    observed_managed_labels: tuple[str, ...] = (); skipped_unmanaged_labels: tuple[str, ...] = ()  # noqa: E702
    p2_checkin_comment: str | None = None; trusted_checkin_authors: tuple[str, ...] = ()  # noqa: E702
    lineage_status: str = ""; lineage_reason: str = ""; current_writer: str = ""; contributors: tuple[str, ...] = ()  # noqa: E702
    stale_cleared: bool = False; applied: bool = False; dry_run: bool = True; profile: str = ""; reason: str = ""  # noqa: E702
    def __post_init__(self) -> None:
        if type(self.pr_number) is not int or self.pr_number <= 0:
            raise ValueError("pr_number must be a positive integer")
        for lbl in (*self.labels_to_add, *self.labels_to_remove, *self.labels_to_rearm):
            assert_managed_pr_ops_label(lbl)
        if self.p2_checkin_comment is not None:
            _assert_bounded_p2_checkin_comment(self.p2_checkin_comment, expected_head_sha=self.head_sha)
    @property
    def has_mutations(self) -> bool:
        return bool(self.labels_to_add or self.labels_to_remove or self.labels_to_rearm or self.p2_checkin_comment is not None)
    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["has_p2_checkin_comment"] = data.pop("p2_checkin_comment") is not None
        for k in ("labels_to_add", "labels_to_remove", "labels_to_rearm", "observed_managed_labels", "skipped_unmanaged_labels", "trusted_checkin_authors", "contributors"):
            data[k] = list(data[k])
        return data


def _resolve_lane_verdicts(lanes: Sequence[pr_ops.LaneSpec], raw: Mapping[str, str] | None) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for key, verdict in (raw or {}).items():
        token, v_norm = str(key or "").strip().lower().replace("_", "-"), str(verdict or "").strip().upper()
        if not token or v_norm not in _VALID_VERDICTS:
            raise ValueError(f"invalid fresh verdict entry: {key!r}={verdict!r}")
        if token in normalized and normalized[token] != v_norm:
            raise ValueError(f"conflicting fresh verdicts for lane {token!r}")
        normalized[token] = v_norm
    id_counts: dict[str, int] = {}
    d_counts: dict[str, int] = {}
    for ln in lanes:
        nid, d = ln.id.strip().lower().replace("_", "-"), ln.dispatch_lane.strip().lower().replace("_", "-")
        id_counts[nid], d_counts[d] = id_counts.get(nid, 0) + 1, d_counts.get(d, 0) + 1
    key_to_lane = {ln.id.strip().lower().replace("_", "-"): ln.id for ln in lanes if id_counts[ln.id.strip().lower().replace("_", "-")] == 1}
    for ln in lanes:
        d = ln.dispatch_lane.strip().lower().replace("_", "-")
        if d_counts[d] == 1 and d not in id_counts:
            key_to_lane[d] = ln.id
    resolved: dict[str, str] = {}
    for token, verdict in normalized.items():
        if (target_id := key_to_lane.get(token)) is not None:
            if target_id in resolved and resolved[target_id] != verdict:
                raise ValueError(f"conflicting fresh verdicts for lane {target_id!r}")
            resolved[target_id] = verdict
    return resolved


def _owner_stale_labels(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    owner_cfg = cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}
    override_low = str(owner_cfg.get("gate_override_label") or "gate:override").strip().lower()
    raw = (str(owner_cfg.get("needs_owner_label") or "needs-owner").strip(), str(owner_cfg.get("owner_decision_label") or "owner-decision").strip())
    return tuple(dict.fromkeys(lbl for lbl in raw if is_managed_pr_ops_label(lbl) and lbl.lower() != override_low))


def _extract_live_pr_fields(payload: Mapping[str, Any]) -> tuple[str, str, str, frozenset[str] | None, Sequence[Mapping[str, Any]] | None]:
    state = str(payload.get("state") or "").strip().lower()
    head, base = (payload.get("head") if isinstance(payload.get("head"), Mapping) else {}), (payload.get("base") if isinstance(payload.get("base"), Mapping) else {})
    head_sha = str(payload.get("head_sha") or head.get("sha") or "").strip().lower()
    base_ref = str(payload.get("base_ref") or base.get("ref") or "").strip()
    live_managed: frozenset[str] | None = None
    if "labels" in payload and isinstance(payload["labels"], (list, tuple, set, frozenset)):
        names = [item["name"] if isinstance(item, Mapping) and isinstance(item.get("name"), str) else item for item in payload["labels"]]
        live_managed = frozenset(n.lower() for n in names if isinstance(n, str) and is_managed_pr_ops_label(n))
    live_comments = payload["comments"] if ("comments" in payload and isinstance(payload["comments"], (list, tuple))) else None
    return state, head_sha, base_ref, live_managed, live_comments


def plan_pr_ops(
    *, repo: str, pr_number: int, event_action: str, head_sha: str, head_ref: str, base_ref: str,
    pr_author: str, current_labels: Sequence[str], cfg: Mapping[str, Any], pr_state: str = "open",
    is_fork: bool = False, head_repo: str = "", base_repo: str = "", commit_messages: Sequence[str] = (),
    comments: Sequence[Mapping[str, Any]] = (), decision_authorities: Sequence[str] | None = None,
    previous_head_sha: str = "", previous_base_ref: str = "", base_ref_changed: bool = False,
    changed_label: str = "", fresh_verdicts: Mapping[str, str] | None = None, lane_profile: str = "",
    p2_checkin_comment: str | None = None, p2_checkin_labels: Sequence[str] = (),
    trusted_checkin_authors: Sequence[str] = ("github-actions[bot]",), app_bot_login: str = "",
) -> PrOpsPlan:
    """Purely compute an idempotent Cloud Gate PR ops plan with zero remote I/O."""
    repo_slug = normalize_repo_slug(repo)
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")
    action, sha_low, state_low, cur_base = str(event_action or "").strip().lower(), str(head_sha or "").strip().lower(), str(pr_state or "open").strip().lower(), str(base_ref or "").strip()
    if action not in SUPPORTED_PR_OPS_ACTIONS:
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason=f"unsupported action: {action}")
    live_by_low = {lbl.lower(): lbl for lbl in current_labels if isinstance(lbl, str) and lbl}
    obs_managed = tuple(sorted(k for k, v in live_by_low.items() if is_managed_pr_ops_label(v)))
    if state_low == "closed":
        if base_repo and normalize_repo_slug(base_repo) != repo_slug:
            return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, expected_pr_state="closed", reason="closed PR repository mismatch")
        all_lanes = pr_ops.extract_lane_specs(cfg, include_non_authority=True, all_configured=True)
        to_rm = tuple(dict.fromkeys(live_by_low[lbl.lower()] for ln in all_lanes for lbl in (ln.needs, ln.done, ln.blocked) if lbl.lower() in live_by_low and is_managed_pr_ops_label(live_by_low[lbl.lower()])))
        return PrOpsPlan("ok", repo_slug, pr_number, sha_low, action, base_ref=cur_base, expected_pr_state="closed", labels_to_remove=to_rm, observed_managed_labels=obs_managed, reason="cleaned audit labels on close")
    if action == "closed" or state_low != "open" or is_fork or (head_repo and normalize_repo_slug(head_repo) != repo_slug) or (base_repo and normalize_repo_slug(base_repo) != repo_slug):
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="PR not open or fork")
    if not _FULL_SHA_RE.fullmatch(sha_low):
        raise ValueError("PR head SHA unavailable or invalid")
    prev_sha, prev_base = str(previous_head_sha or "").strip().lower(), str(previous_base_ref or "").strip()
    if prev_sha and not _FULL_SHA_RE.fullmatch(prev_sha):
        raise ValueError("previous_head_sha must be a 40-character hex SHA")
    head_changed, base_changed = (action == "synchronize") or bool(prev_sha and prev_sha != sha_low), bool(base_ref_changed) or bool(prev_base and prev_base != cur_base)
    stale_trigger = head_changed or base_changed
    if action == "edited" and not base_changed:
        return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="edited without base branch change")
    lanes, all_lanes, identity = pr_ops.extract_lane_specs(cfg, lane_profile=lane_profile), pr_ops.extract_lane_specs(cfg, include_non_authority=True, all_configured=True), lib.lineage_identity(cfg)
    if action in {"labeled", "unlabeled"} and changed_label.strip():
        cl = changed_label.strip().lower()
        if not (cl.startswith("builder:") or any(k == cl for k, _ in identity.labels) or any(cl in {ln.needs.lower(), ln.done.lower(), ln.blocked.lower()} for ln in all_lanes)):
            return PrOpsPlan("skipped", repo_slug, pr_number, sha_low, action, base_ref=cur_base, reason="unrelated label event")
    auths = tuple(decision_authorities) if decision_authorities is not None else cm_decisions.decision_authorities_from_config(cfg)
    _, lineage = lib.lineage_decision(
        lineage_core.Target(repo_slug, pr_number, head_ref, sha_low), identity,
        lineage_core.Authorities(auths), lineage_core.History(list(comments)),
        author=pr_author, labels=tuple(live_by_low.values()), commit_messages=tuple(commit_messages) if identity.enabled else (),
    )
    lineage_ready, verdicts_evaluated = lineage.status == "ready", (fresh_verdicts is not None) and (not base_changed)
    verdicts = _resolve_lane_verdicts(lanes, fresh_verdicts) if verdicts_evaluated else {}
    override_low = str(((cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}).get("gate_override_label")) or "gate:override").strip().lower()
    adds, removes, rearms, skipped_unmanaged = [], [], [], []
    def _is_safe(lbl: str) -> bool: return is_managed_pr_ops_label(lbl) and lbl.lower() != override_low  # noqa: E701
    def _q_add(lbl: str) -> None: (adds if _is_safe(lbl) else skipped_unmanaged).append(lbl)  # noqa: E701
    def _q_rm(lbl: str) -> None: (removes if _is_safe(lbl) else skipped_unmanaged).append(lbl)  # noqa: E701

    if lineage_ready and (writer := lineage.current_writer):
        lbl_map, def_lbl = dict(identity.labels), f"builder:{writer}"
        writer_labels = {lbl for lbl, ln in identity.labels if ln == writer} | ({def_lbl} if lbl_map.get(def_lbl, writer) == writer else set())
        if not writer_labels.intersection(live_by_low):
            chosen = def_lbl if lbl_map.get(def_lbl, writer) == writer else next((lbl for lbl, ln in identity.labels if ln == writer and lbl.startswith("builder:")), "")
            if chosen:
                _q_add(chosen)
    owner_labels = _owner_stale_labels(cfg)
    if stale_trigger:
        [_q_rm(live_by_low[lbl.lower()]) for lbl in owner_labels if lbl.lower() in live_by_low]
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
            if lineage_ready and desired.lower() not in live_by_low:
                _q_add(desired)
            if lineage_ready and lane.needs.lower() in live_by_low:
                _q_rm(live_by_low[lane.needs.lower()])
            continue
        clear_lane_terms = stale_trigger or verdicts_evaluated
        if clear_lane_terms:
            [_q_rm(t) for t in present_terms]
        if lineage_ready and not lane.manual and (clear_lane_terms or not present_terms):
            if lane.needs.lower() not in live_by_low:
                _q_add(lane.needs)
            elif (stale_trigger or (verdicts_evaluated and present_terms)) and lane.driver != "local_cli":
                (rearms if _is_safe(lane.needs) else skipped_unmanaged).append(live_by_low[lane.needs.lower()])

    allowed_checkin_lows = {lbl.lower() for lbl in owner_labels}
    validated_checkin_labels = []
    for lbl in p2_checkin_labels:
        checked = assert_managed_pr_ops_label(lbl)
        if checked.lower() not in allowed_checkin_lows:
            raise PermissionProfileError(f"P2 check-in label {lbl!r} must be an allowed owner check-in label ({sorted(allowed_checkin_lows)})")
        validated_checkin_labels.append(checked)
    validated_checkin_body = _assert_bounded_p2_checkin_comment(p2_checkin_comment, expected_head_sha=sha_low) if p2_checkin_comment is not None else None
    all_trusted = tuple(dict.fromkeys([*trusted_checkin_authors, *([_norm_bot_login(app_bot_login)] if _norm_bot_login(app_bot_login) else [])]))
    planned_comment: str | None = None
    if lineage_ready and not stale_trigger:
        adds.extend(lbl for lbl in validated_checkin_labels if lbl.lower() not in live_by_low)
        if validated_checkin_body is not None and not _has_existing_p2_checkin(comments, head_sha=sha_low, trusted_authors=all_trusted):
            planned_comment = validated_checkin_body

    dedup_rm, dedup_rearm = tuple(dict.fromkeys(removes)), tuple(dict.fromkeys(rearms))
    rm_lows = {lbl.lower() for lbl in (*dedup_rm, *dedup_rearm)}
    dedup_add = tuple(dict.fromkeys(lbl for lbl in adds if lbl.lower() not in live_by_low and lbl.lower() not in rm_lows))
    return PrOpsPlan(
        status="ok" if lineage_ready else "skipped_lineage", repo=repo_slug, pr_number=pr_number, head_sha=sha_low,
        event_action=action, base_ref=cur_base, expected_pr_state="open", labels_to_add=dedup_add,
        labels_to_remove=dedup_rm, labels_to_rearm=dedup_rearm, observed_managed_labels=obs_managed,
        skipped_unmanaged_labels=tuple(dict.fromkeys(skipped_unmanaged)), p2_checkin_comment=planned_comment,
        trusted_checkin_authors=all_trusted, lineage_status=lineage.status, lineage_reason=lineage.reason,
        current_writer=lineage.current_writer or "", contributors=lineage.contributors,
        stale_cleared=bool((stale_trigger or verdicts_evaluated) and (dedup_rm or dedup_rearm)), applied=False, dry_run=True,
        reason=f"lineage {lineage.status}: {lineage.reason}" if not lineage_ready else ("clear_stale_reconciled" if stale_trigger else "reconciled"),
    )


def execute_pr_ops_plan(
    plan: PrOpsPlan, *, profile: PermissionProfile, client: PrOpsClient | None = None,
    allowlist: RepositoryAllowlist | None = None, repo_modes: Mapping[str, str] | None = None, dry_run: bool = False,
) -> PrOpsPlan:
    """Execute ``plan`` ONLY when ``profile`` opts into PR ops, allowlist + repo_modes authorize repo, and live PR matches."""
    if allowlist is not None:
        allowlist.assert_allowed(plan.repo)
    for lbl in (*plan.labels_to_add, *plan.labels_to_remove, *plan.labels_to_rearm):
        assert_managed_pr_ops_label(lbl)
    if plan.p2_checkin_comment is not None:
        _assert_bounded_p2_checkin_comment(plan.p2_checkin_comment, expected_head_sha=plan.head_sha)
    repo_mode = str(repo_modes.get(plan.repo) or "shadow").strip().lower() if repo_modes is not None else "active"
    if dry_run or not profile.allows_pr_ops or repo_mode != "active":
        note = "dry_run" if dry_run else ("per-repo shadow mode" if repo_mode != "active" else f"profile {profile.name!r} does not opt in to pr_ops mutations")
        return replace(plan, applied=False, dry_run=True, profile=profile.name, reason=f"{plan.reason} ({note})" if plan.reason else note)
    if not plan.has_mutations:
        return replace(plan, applied=False, dry_run=False, profile=profile.name)
    if allowlist is None:
        raise RepositoryNotAllowedError("explicit RepositoryAllowlist is required before executing PR ops mutations")
    if client is None:
        raise ValueError("PrOpsClient is required when applying mutations in active_pr_ops mode")

    need_rm, need_add = bool(plan.labels_to_remove or plan.labels_to_rearm), bool(plan.labels_to_add or plan.labels_to_rearm)
    for cond, op in ((need_rm, "remove_managed_label"), (need_add, "add_managed_label"), (plan.p2_checkin_comment is not None, "post_p2_checkin_comment")):
        if cond:
            profile.assert_mutation_allowed(op)

    live_state, live_sha, live_base, live_managed, live_comments = _extract_live_pr_fields(client.get_pr_state(plan.repo, plan.pr_number))
    if live_state != plan.expected_pr_state or live_managed is None or live_managed != frozenset(plan.observed_managed_labels) or (plan.expected_pr_state == "open" and (live_sha != plan.head_sha or (plan.base_ref and live_base != plan.base_ref))):
        return replace(plan, status="skipped", applied=False, dry_run=False, profile=profile.name, reason="live PR state, head, base, or managed labels changed or unavailable before mutation")
    for lbl in plan.labels_to_remove:
        profile.assert_mutation_allowed("remove_managed_label")
        client.remove_label(plan.repo, plan.pr_number, assert_managed_pr_ops_label(lbl))
    if plan.labels_to_add:
        profile.assert_mutation_allowed("add_managed_label")
        client.add_labels(plan.repo, plan.pr_number, tuple(assert_managed_pr_ops_label(lbl) for lbl in plan.labels_to_add))
    if plan.labels_to_rearm:
        removed_rearm: list[str] = []
        try:
            for lbl in plan.labels_to_rearm:
                profile.assert_mutation_allowed("remove_managed_label")
                client.remove_label(plan.repo, plan.pr_number, assert_managed_pr_ops_label(lbl))
                removed_rearm.append(lbl)
            profile.assert_mutation_allowed("add_managed_label")
            client.add_labels(plan.repo, plan.pr_number, tuple(assert_managed_pr_ops_label(lbl) for lbl in plan.labels_to_rearm))
        except Exception:
            if removed_rearm:
                client.add_labels(plan.repo, plan.pr_number, tuple(removed_rearm))
            raise
    comment_to_post = plan.p2_checkin_comment
    if comment_to_post is not None:
        if live_comments is None and hasattr(client, "list_comments"):
            live_comments = client.list_comments(plan.repo, plan.pr_number)
        if live_comments is None:
            raise ValueError("live PR comments are required before posting an idempotent P2 check-in comment")
        trusted = plan.trusted_checkin_authors or tuple(dict.fromkeys(["github-actions[bot]", *([_norm_bot_login(getattr(client, "app_bot_login", ""))] if _norm_bot_login(getattr(client, "app_bot_login", "")) else [])]))
        if _has_existing_p2_checkin(live_comments, head_sha=plan.head_sha, trusted_authors=trusted):
            comment_to_post = None
        else:
            profile.assert_mutation_allowed("post_p2_checkin_comment")
            client.post_comment(plan.repo, plan.pr_number, _assert_bounded_p2_checkin_comment(comment_to_post, expected_head_sha=plan.head_sha))
    return replace(plan, p2_checkin_comment=comment_to_post, applied=bool(plan.labels_to_remove or plan.labels_to_add or plan.labels_to_rearm or comment_to_post is not None), dry_run=False, profile=profile.name)


def reconcile_cloud_gate_pr_ops(
    *, profile: PermissionProfile, client: PrOpsClient | None = None,
    allowlist: RepositoryAllowlist | None = None, repo_modes: Mapping[str, str] | None = None,
    dry_run: bool = False, **plan_kwargs: Any,
) -> PrOpsPlan:
    """Plan and (when opted in) apply bounded Cloud Gate PR ops in one call."""
    if not plan_kwargs.get("app_bot_login") and client is not None and (bot := getattr(client, "app_bot_login", "")):
        plan_kwargs["app_bot_login"] = bot
    return execute_pr_ops_plan(plan_pr_ops(**plan_kwargs), profile=profile, client=client, allowlist=allowlist, repo_modes=repo_modes, dry_run=dry_run)
