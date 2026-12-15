"""Metadata-only owner notifications, fix-round dispatch and fresh audit verdicts."""
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import KW_ONLY, asdict, dataclass
from typing import Any
from .. import adapters, audit_labeler_lib as lib, config as cm_config, pr_ops, vendor_families
from .auth import normalize_repo_slug

type Data = Mapping[str, Any]
DEFAULT_TRUSTED_COMMENT_AUTHORS: tuple[str, ...] = ("github-actions[bot]",)

@dataclass(frozen=True)
class _CommentPlan:
    status: str
    repo: str
    _: KW_ONLY
    marker: str = ""
    comment_body: str | None = None
    reason: str = ""
    @property
    def has_mutations(self) -> bool:
        return self.comment_body is not None
    def to_dict(self) -> dict[str, Any]:
        return {k: list(v) if isinstance(v, tuple) else v for k, v in asdict(self).items()}

@dataclass(frozen=True)
class OwnerNotifyPlan(_CommentPlan):
    number: int
    kind: str
    label: str
    owner_login: str = ""
    assignees_to_add: tuple[str, ...] = ()
    already_notified: bool = False
    @property
    def has_mutations(self) -> bool:
        return bool(self.assignees_to_add) or super().has_mutations

@dataclass(frozen=True)
class FixRoundDispatchPlan(_CommentPlan):
    pr_number: int
    head_sha: str
    audit_lane: str = ""
    builder_lane: str = ""
    mention: str = ""
    already_dispatched: bool = False

def _scope(number: int, sha: str, *, optional: bool = False) -> str:
    if type(number) is not int or number <= 0:
        raise ValueError("number must be a positive integer")
    if not isinstance(sha, str) or not ((optional and not sha) or pr_ops._FULL_SHA_RE.fullmatch(sha.lower())):
        raise ValueError("invalid head_sha")
    return sha.lower() or f"issue-{number}"

def _author(item: Data) -> str:
    return str(item["user"].get("login") or "").lower() if isinstance(item.get("user"), Mapping) else ""

def _seen(marker: str, comments: Iterable[Data | str], authors: Iterable[str]) -> bool:
    trusted = {a.strip().lower() for a in authors if isinstance(a, str) and a.strip()}
    return any(marker in c["body"] for c in comments if isinstance(c, Mapping) and isinstance(c.get("body"), str) and _author(c) in trusted)

def _mapping(cfg: Data, key: str) -> Data:
    if not isinstance(section := cfg.get(key, {}), Mapping):
        raise ValueError(f"{key} must be a mapping")
    return section

def plan_owner_notification(*, repo: str, number: int, label: str, actor: str = "", kind: str = "pull request",
                            head_sha: str = "", cfg: Data | None = None, owner_login: str = "", current_assignees: Iterable[str] = (),
                            existing_comments: Iterable[Data | str] = (), trusted_comment_authors: Iterable[str] = DEFAULT_TRUSTED_COMMENT_AUTHORS) -> OwnerNotifyPlan:
    repo, scope = normalize_repo_slug(repo), _scope(number, head_sha, optional=True)
    if kind not in ("issue", "pull request"):
        raise ValueError("invalid kind")
    surface = _mapping(cfg or {}, "owner_surface")
    actor = re.sub(r"[^A-Za-z0-9\[\]-]+", " ", actor or "").strip()[:64] or "unknown"
    target = f"on this {kind} (labeled by {actor})."
    needs, override = surface.get("needs_owner_label") or "needs-owner", surface.get("gate_override_label") or "gate:override"
    messages = {
        needs: f"decision requested {target} Keep it in the owner queue only after the ask includes: Options, Recommendation, and Existing decision touched. If an accepted ADR, operating model, or issue decision already answers it, the orchestration lane may resolve it here, record the resolution, and remove {needs}.",
        surface.get("owner_decision_label") or "owner-decision": f"owner decision is ready {target} Confirm the ask includes Options, Recommendation, and Existing decision touched; otherwise send it back to orchestration before deciding.",
        surface.get("owner_sitting_label") or "owner-sitting": f"owner sitting needed {target} Code Mower keeps this out of builder WIP until the physical step is done.",
        override: f"{override} was applied by {actor}. Only the owner should override a gate; log the reason in this thread.",
    }
    if not (matched := next((name for name in messages if name.lower() == label.lower()), "")):
        return OwnerNotifyPlan("skipped", repo, number, kind, label, reason="unrelated label")
    owner = owner_login or surface.get("owner_login") or ""
    if not isinstance(owner, str) or (owner and owner.lower() != "todo_owner_login" and not cm_config.SAFE_GITHUB_LOGIN_RE.fullmatch(owner)):
        raise ValueError("invalid owner_login")
    owner = "" if owner.lower() == "todo_owner_login" else owner
    if not matched.isprintable() or " " in matched or "-->" in matched or "<!--" in matched:
        raise ValueError("unsafe owner label")
    marker = f"<!-- CODE_MOWER_OWNER_NOTIFY:{matched}:{scope} -->"
    seen = _seen(marker, existing_comments, trusted_comment_authors)
    add = (owner,) if owner and owner.lower() not in map(str.lower, current_assignees) else ()
    body = f"{'@' + owner if owner else 'repository owner'} - {messages[matched]}\n\n{marker}"
    return OwnerNotifyPlan("ok", repo, number, kind, matched, owner, add, seen, marker=marker, comment_body=None if seen else body, reason="already_notified" if seen else "")

def plan_fix_round_dispatch(*, repo: str, pr_number: int, event_label: str, head_sha: str, cfg: Data, current_labels: Iterable[str] = (),
                            builder_lane: str = "", existing_comments: Iterable[Data | str] = (), is_fork: bool = False, head_repo: str = "",
                            base_repo: str = "", lane_profile: str = "", trusted_comment_authors: Iterable[str] = DEFAULT_TRUSTED_COMMENT_AUTHORS) -> FixRoundDispatchPlan:
    repo, sha = normalize_repo_slug(repo), _scope(pr_number, head_sha)
    if is_fork or any(slug and slug.strip().lower() != repo for slug in (head_repo, base_repo)):
        return FixRoundDispatchPlan("skipped", repo, pr_number, sha, reason="fork")
    lanes = pr_ops.extract_lane_specs(cfg, lane_profile=lane_profile)
    if (lane := next((ln for ln in lanes if ln.blocked.lower() == event_label.lower()), None)) is None:
        return FixRoundDispatchPlan("skipped", repo, pr_number, sha, reason="unrelated label")
    identity = _mapping(cfg, "builder_identity")
    labels, present = _mapping(identity, "labels"), set(map(str.lower, current_labels))
    candidates = [v for k, v in labels.items() if k.lower() in present]
    candidates.extend(k.removeprefix("builder:") for k in present.difference(map(str.lower, labels)) if k.startswith("builder:"))
    builders = {vendor_families.canonicalize_lane_alias(v) for v in ([builder_lane] if builder_lane else candidates)} - {""}
    if len(builders) != 1:
        return FixRoundDispatchPlan("skipped", repo, pr_number, sha, lane.id, reason="ambiguous builder vendor" if builders else "no active builder vendor")
    builder, mentions = builders.pop(), {}
    for key, value in _mapping(identity, "fix_round_mentions").items():
        if not isinstance(value, str) or not value.isprintable() or "<!--" in value or "-->" in value:
            raise ValueError("unsafe fix-round mention")
        if mentions.setdefault(vendor_families.canonicalize_lane_alias(key), value.strip()) != value.strip():
            raise ValueError("conflicting fix-round mentions")
    if not (mention := mentions.get(builder)):
        return FixRoundDispatchPlan("skipped", repo, pr_number, sha, lane.id, builder, reason="no fix-round mention configured")
    marker = f"<!-- CODE_MOWER_FIX_ROUND:{sha}:{lane.id}:{builder} -->"
    needs, owner = ", ".join(dict.fromkeys(ln.needs for ln in lanes)), _mapping(cfg, "owner_surface").get("needs_owner_label") or "needs-owner"
    body = f"{mention} The **{lane.id}** audit lane BLOCKED this PR (head {sha[:7]}). Read the latest Code Mower audit comments on this PR, address every blocking finding without scope additions, push to this branch, then re-add: `{needs}`. If a finding is wrong, reply with evidence and add `{owner}`."
    if not all(cm_config.SAFE_IDENTIFIER_RE.fullmatch(k) for k in (lane.id, builder)) or not body.isprintable() or "<!--" in body or "-->" in body or len(body) + len(marker) + 2 > 16_384:
        raise ValueError("unsafe or oversized fix-round comment")
    seen = _seen(marker, existing_comments, trusted_comment_authors)
    return FixRoundDispatchPlan("ok", repo, pr_number, sha, lane.id, builder, mention, seen, marker=marker, comment_body=None if seen else f"{body}\n\n{marker}", reason="already_dispatched" if seen else "")

def _check_verdict(run: Data, lane: pr_ops.LaneSpec, adp: adapters.SaaSReviewerAdapter | None, pr: int, sha: str, reviews: Sequence[Data]) -> str | None:
    if ("check_run" not in lane.events or str(run.get("head_sha")).lower() != sha or str(run.get("status")).lower() != "completed" or not isinstance(run.get("app"), Mapping)
            or not any(isinstance(p, Mapping) and type(p.get("number")) is int and p["number"] == pr for p in run.get("pull_requests") or ())):
        return None
    if adp and (adp.check_run_app_slugs or adp.check_run_names):
        check = dict(run)
        if not (adp.is_check_run_author(check) and adp.is_check_run_name(check)):
            return None
        verdict = adp.classify_verdict({"check_run": check}, check_run=check)
        if verdict == "done" and adp.check_run_done_requires_absent_same_head_review and any(
            str(r.get("commit_id")).lower() == sha and adp.is_review_author(_author(r)) for r in reviews):
            return None
        return verdict
    slug, conclusion = str(run["app"].get("slug") or "").lower(), str(run.get("conclusion")).lower()
    if not slug or not {slug, f"{slug}[bot]"} & lane.trusted_authors or str(run.get("name") or "").strip().lower() not in lane.check_run_names:
        return None
    return "done" if conclusion in pr_ops._SUCCESS_CHECKS else "blocked" if conclusion in pr_ops._FAILED_CONCLUSIONS else None

def extract_trailer_and_saas_verdicts(*, cfg: Data, pr_number: int, head_sha: str, comments: Sequence[Data] = (),
                                     reviews: Sequence[Data] = (), check_runs: Sequence[Data] = (), review_comments_by_id: Mapping[int, Sequence[Data]] | None = None,
                                     lane_profile: str = "", env: Mapping[str, str] | None = None, include_non_authority: bool = True,
                                     attested_comment_ids: Iterable[int | str] = ()) -> dict[str, str]:
    """Resolve the newest trusted signal per lane. The caller supplies Actions attestations."""
    sha, attested = _scope(pr_number, head_sha), set(map(str, attested_comment_ids))
    lanes = pr_ops.extract_lane_specs(cfg, lane_profile=lane_profile, env=env, include_non_authority=include_non_authority, all_configured=not bool(lane_profile))
    active = [r for r in reviews if isinstance(r, Mapping) and str(r.get("state")).upper() not in pr_ops._IGNORED_REVIEW_STATES]
    entries, result = [], {}
    for kind, items in (("comment", comments), ("review", active), ("check_run", check_runs)):
        for index, item in enumerate(i for i in items if isinstance(i, Mapping)):
            rid = int(item["id"]) if str(item.get("id")).isdecimal() else 0
            created = item.get("created_at") or item.get("submitted_at") or item.get("started_at") or ""
            timestamp = (item.get("completed_at") or item.get("started_at")) if kind == "check_run" else item.get("updated_at") or item.get("submitted_at")
            entries.append(((str(timestamp or created), str(created), rid, index), kind, item))
    entries.sort(key=lambda entry: entry[0], reverse=True)
    for lane in lanes:
        adp = pr_ops._load_optional_adapter(lane.adapter)
        for (_, _, rid, _), kind, item in entries:
            if kind == "check_run":
                verdict = _check_verdict(item, lane, adp, pr_number, sha, active)
            else:
                author, body = _author(item), str(item.get("body") or "")
                if not author or author not in lane.trusted_authors:
                    continue
                if author == "github-actions[bot]":
                    if kind != "comment" or rid <= 0 or str(rid) not in attested:
                        continue
                    if (marker := lib.parse_audit_run_marker(body)) or "code_mower_audit_run:" in body.lower():
                        if not marker or marker.comment_id != str(rid) or not lib.audit_run_marker_body_digest_matches(body):
                            continue
                commit = str(item.get("commit_id") or "").lower() if kind == "review" else ""
                direct = [state for state, label, value in (("done", lane.done, "PASS"), ("blocked", lane.blocked, "BLOCKED"))
                          if pr_ops._matches_direct_trusted_verdict(body=body, head_sha=sha, pr_number=pr_number, lane=lane, target_label=label, expected_verdict=value, review_commit_id=commit)]
                if direct:
                    verdict = direct[0] if len(direct) == 1 else None
                elif adp and adp.is_review_author(author) and kind == "comment" and adp.event_type == "issue_comment":
                    declared = pr_ops._DECLARED_SHA_RE.findall(pr_ops._strip_and_header(body.lower())[2])
                    verdict = adp.classify_verdict({"comment": dict(item)}, comment_body=body) if declared and all(sha.startswith(s) for s in declared) else None
                elif adp and adp.is_review_author(author) and kind == "review" and adp.event_type == "pull_request_review" and commit == sha:
                    inline = (review_comments_by_id or {}).get(rid)
                    verdict = "needs" if inline is None and adp.requires_review_comments else adp.classify_verdict({"review": dict(item)}, review_comments=inline)
                else:
                    continue
            if verdict in ("done", "blocked", "needs"):
                if verdict != "needs":
                    result[lane.id] = verdict
                break
    return result

def to_pr_ops_fresh_verdicts(verdicts: Mapping[str, str]) -> dict[str, str]:
    if any(not isinstance(k, str) or not k.strip() or v not in ("done", "blocked") for k, v in verdicts.items()):
        raise ValueError("invalid lane verdict")
    return {k: "PASS" if v == "done" else "BLOCKED" for k, v in verdicts.items()}
