#!/usr/bin/env python3
"""Generic labeler for trailer-comment audit lanes.

Codex, Devin, and Local LLM audit comments all use the same state machine:
trusted comment author -> final verdict trailer/prose -> reviewed head check ->
terminal or needs label. Lane-specific values live in tools/lane_configs/.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

if __package__ and __package__.startswith("code_mower"):
    from . import decisions as code_mower_decisions
    from .audit_labeler_lib import (
        GitHubActionsAttestationCache,
        LaneConfig,
        GitHubToken,
        LabelDecision,
        apply_label_decision,
        author_exclusion_reason,
        lineage_from_environment,
        lineage_core,
        extract_reviewed_sha,
        fetch_pr_commit_messages,
        fetch_pull_request,
        fetch_issue_comments,
        github_actions_comment_attested,
        github_request_with_fallback,
        load_json,
        parse_csv_set,
        sha_matches_reviewed_head,
    )
    from .lane_configs import load_lane_config
else:
    try:
        from tools import decisions as code_mower_decisions
        from tools.audit_labeler_lib import (
            GitHubActionsAttestationCache,
            LaneConfig,
            GitHubToken,
            LabelDecision,
            apply_label_decision,
            author_exclusion_reason,
        lineage_from_environment,
        lineage_core,
            extract_reviewed_sha,
            fetch_pr_commit_messages,
            fetch_pull_request,
            fetch_issue_comments,
            github_actions_comment_attested,
            github_request_with_fallback,
            load_json,
            parse_csv_set,
            sha_matches_reviewed_head,
        )
        from tools.lane_configs import load_lane_config
    except ImportError:  # pragma: no cover - direct `python tools/foo.py` execution
        import decisions as code_mower_decisions  # type: ignore
        from audit_labeler_lib import (
            GitHubActionsAttestationCache,
            LaneConfig,
            GitHubToken,
            LabelDecision,
            apply_label_decision,
            author_exclusion_reason,
        lineage_from_environment,
        lineage_core,
            extract_reviewed_sha,
            fetch_pr_commit_messages,
            fetch_pull_request,
            fetch_issue_comments,
            github_actions_comment_attested,
            github_request_with_fallback,
            load_json,
            parse_csv_set,
            sha_matches_reviewed_head,
        )
        from lane_configs import load_lane_config


HEAD_CHANGED_PATTERN = re.compile(
    r"HEAD_CHANGED_DURING_REVIEW\s*:\s*reviewed\b",
    flags=re.IGNORECASE,
)


def classify_audit_comment(
    body: str,
    config: LaneConfig,
    *,
    decision_records: Sequence[code_mower_decisions.DecisionRecord] = (),
) -> Optional[str]:
    """Return "done", "blocked", "needs", or None for a lane comment body."""
    trailers = list(config.trailer_pattern().finditer(body))
    if trailers:
        label = trailers[-1].group(1).lower()
        if label == config.done_label:
            return "done"
        if label == config.blocked_label:
            if (
                config.decision_coverage
                and code_mower_decisions.audit_blockers_are_decision_covered(
                    body,
                    decision_records,
                    lane=config.name,
                )
            ):
                return "done"
            return "blocked"
        return "needs"

    if HEAD_CHANGED_PATTERN.search(body):
        return "needs"

    if any(pattern.search(body) for pattern in config.pass_patterns):
        return "done"
    if config.label_state_fallbacks and _has_label_fallback(body, config.done_label):
        return "done"

    if any(pattern.search(body) for pattern in config.blocked_patterns):
        return "blocked"
    if config.label_state_fallbacks and _has_label_fallback(body, config.blocked_label):
        return "blocked"

    return None


def has_authoritative_trailer(body: str, config: LaneConfig) -> bool:
    """Return whether the body carries this lane's explicit audit-state trailer."""
    return bool(config.trailer_pattern().search(body))


def _has_label_fallback(body: str, label: str) -> bool:
    escaped = re.escape(label)
    return bool(
        re.search(
            rf"\**(?:Intended\s+|Expected\s+)?Label state:\**\s*`?\b{escaped}\b",
            body,
            flags=re.IGNORECASE,
        )
        or re.search(
            rf"(?:Intended|Expected)\s+labels?:\s*(?:add\s+)?`?\b{escaped}\b",
            body,
            flags=re.IGNORECASE,
        )
    )


def _comment_sort_key(comment: Mapping[str, Any]) -> tuple[str, int]:
    raw_id = comment.get("id") or 0
    try:
        comment_id = int(raw_id)
    except (TypeError, ValueError):
        comment_id = 0
    return (
        str(comment.get("updated_at") or comment.get("created_at") or ""),
        comment_id,
    )


def _comments_for_decision_reconciliation(
    issue_comments: Sequence[Mapping[str, Any]],
    event_comment: Mapping[str, Any],
    *,
    action: str,
) -> tuple[Mapping[str, Any], ...]:
    """Use live fetched comments for decision reconciliation without resurrecting deletions.

    On ``deleted`` events, defensively exclude the deleted comment ID in case the
    fetched snapshot lagged. On ``created``/``edited`` events, trust the live
    fetched comment history so delayed webhooks cannot restore a deleted decision
    or overwrite a newer revision.
    """
    if action != "deleted":
        return tuple(issue_comments)
    event_id = str(event_comment.get("id") or "")
    if not event_id:
        return tuple(issue_comments)
    return tuple(
        comment for comment in issue_comments if str(comment.get("id") or "") != event_id
    )


def _comments_with_event_comment(
    issue_comments: Sequence[Mapping[str, Any]],
    event_comment: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    event_id = str(event_comment.get("id") or "")
    if not event_id:
        return tuple(issue_comments)
    if any(str(comment.get("id") or "") == event_id for comment in issue_comments):
        return tuple(issue_comments)
    return (*issue_comments, event_comment)


def _is_decision_comment_event(event: Mapping[str, Any]) -> bool:
    comment_body = str(((event.get("comment") or {}).get("body")) or "").upper()
    previous_body = str((((event.get("changes") or {}).get("body") or {}).get("from")) or "").upper()
    return "CODE_MOWER_DECISION" in comment_body or "CODE_MOWER_DECISION" in previous_body


def _is_audit_comment_for_lane(author: str, body: str, config: LaneConfig) -> bool:
    if author.lower() not in config.comment_authors():
        return False
    if (
        config.is_configured_comment_author(author)
        and not config.is_default_comment_author(author)
        and not has_authoritative_trailer(body, config)
    ):
        return False
    return classify_audit_comment(body, config) is not None


def _should_reconcile_decision_event(event: Mapping[str, Any], config: LaneConfig) -> bool:
    if not _is_decision_comment_event(event):
        return False
    if str(event.get("action") or "") == "deleted":
        return True
    comment = event.get("comment") or {}
    author = str(((comment.get("user") or {}).get("login")) or "")
    body = str(comment.get("body") or "")
    return not _is_audit_comment_for_lane(author, body, config)


DECISION_SNAPSHOT_ATTEMPTS = 3
DECISION_SNAPSHOT_DELAY_SECONDS = 2.0


class StaleDecisionSnapshotError(RuntimeError):
    """Raised when GitHub's comments API remains behind an edited decision event."""


def _snapshot_revision_is_stale(
    fetched_comment: Mapping[str, Any],
    event_comment: Mapping[str, Any],
) -> bool:
    event_updated = str(event_comment.get("updated_at") or event_comment.get("created_at") or "")
    fetched_updated = str(fetched_comment.get("updated_at") or fetched_comment.get("created_at") or "")
    if event_updated and fetched_updated < event_updated:
        return True
    if event_updated and fetched_updated > event_updated:
        return False
    event_body = event_comment.get("body")
    fetched_body = fetched_comment.get("body")
    return isinstance(event_body, str) and isinstance(fetched_body, str) and fetched_body != event_body


def _decision_snapshot_matches_event(
    issue_comments: Sequence[Mapping[str, Any]],
    event_comment: Mapping[str, Any],
    *,
    action: str,
) -> bool:
    event_id = str(event_comment.get("id") or "")
    if not event_id:
        return True
    matched = next(
        (comment for comment in issue_comments if str(comment.get("id") or "") == event_id),
        None,
    )
    if action == "deleted":
        return matched is None
    if matched is None:
        return False
    return not _snapshot_revision_is_stale(matched, event_comment)


def _comment_exists(
    repo: str,
    comment_id: str,
    *,
    tokens: Sequence[GitHubToken],
) -> bool:
    if not comment_id or not comment_id.isdigit():
        return False
    return (
        github_request_with_fallback(
            "GET",
            f"/repos/{repo}/issues/comments/{comment_id}",
            tokens=tokens,
            allow_missing=True,
        )
        is not None
    )


def _fetch_issue_comments_for_event(
    repo: str,
    issue_number: int,
    *,
    event: Mapping[str, Any],
    config: LaneConfig,
    tokens: Sequence[GitHubToken],
    page_cap: int,
    attempts: int = DECISION_SNAPSHOT_ATTEMPTS,
    delay_seconds: float = DECISION_SNAPSHOT_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    reconcile_decision = _should_reconcile_decision_event(event, config)
    max_attempts = max(1, attempts) if reconcile_decision else 1
    event_comment = event.get("comment") or {}
    action = str(event.get("action") or "")
    comments: list[dict[str, Any]] = []
    for attempt in range(max_attempts):
        comments = fetch_issue_comments(
            repo,
            issue_number,
            tokens=tokens,
            page_cap=page_cap,
        )
        if not reconcile_decision or _decision_snapshot_matches_event(
            comments, event_comment, action=action
        ):
            return comments
        if attempt < max_attempts - 1 and delay_seconds > 0:
            sleep(delay_seconds)
    if reconcile_decision and action in {"created", "edited"}:
        event_id = str(event_comment.get("id") or "")
        matched = next(
            (comment for comment in comments if str(comment.get("id") or "") == event_id),
            None,
        )
        if matched is None:
            if _comment_exists(repo, event_id, tokens=tokens):
                raise StaleDecisionSnapshotError(
                    "fetched comment snapshot is missing live decision comment"
                )
        elif _snapshot_revision_is_stale(matched, event_comment):
            raise StaleDecisionSnapshotError(
                "fetched comment snapshot is older than edited decision event"
            )
    return comments


def _latest_current_audit_comment(
    *,
    issue_comments: Sequence[Mapping[str, Any]],
    issue_number: int,
    current_head_sha: str,
    config: LaneConfig,
    repo: str,
    tokens: Sequence[GitHubToken],
    github_actions_workflows: Sequence[str],
    actions_run_lookup: Optional[Callable[[str], Mapping[str, Any]]],
    commit_pull_requests_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]],
    decision_records: Sequence[code_mower_decisions.DecisionRecord],
    include_requeues: bool = False,
    repository_lookup: Optional[Callable[[], Mapping[str, Any]]] = None,
    jobs_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    allowed_statuses = {"done", "blocked", "needs"} if include_requeues else {"done", "blocked"}
    ordered_comments = sorted(
        enumerate(issue_comments),
        key=lambda pair: (_comment_sort_key(pair[1]), -pair[0]),
        reverse=True,
    )
    for _index, comment in ordered_comments:
        author = str(((comment.get("user") or {}).get("login")) or "")
        if author.lower() not in config.comment_authors():
            continue
        body = str(comment.get("body") or "")
        if (
            config.is_configured_comment_author(author)
            and not config.is_default_comment_author(author)
            and not has_authoritative_trailer(body, config)
        ):
            continue
        status = classify_audit_comment(
            body,
            config,
            decision_records=decision_records,
        )
        if status not in allowed_statuses:
            continue
        reviewed_sha = extract_reviewed_sha(body)
        if status != "needs" and not reviewed_sha:
            continue
        if reviewed_sha and not sha_matches_reviewed_head(reviewed_sha, current_head_sha):
            continue
        if author.lower() == "github-actions[bot]" and not github_actions_comment_attested(
            repo=repo,
            body=body,
            comment_id=comment.get("id"),
            issue_number=int((comment.get("issue_number") or 0) or 0)
            if comment.get("issue_number")
            else issue_number,
            head_sha=current_head_sha,
            workflow_paths=github_actions_workflows,
            tokens=tokens,
            actions_run_lookup=actions_run_lookup,
            commit_pull_requests_lookup=commit_pull_requests_lookup,
            repository_lookup=repository_lookup,
            jobs_lookup=jobs_lookup,
        ):
            continue
        return comment, status
    return None, None


def _is_latest_current_terminal_comment(
    *,
    event_comment: Mapping[str, Any],
    issue_comments: Sequence[Mapping[str, Any]] | None,
    current_head_sha: str | None,
    config: LaneConfig,
    repo: str,
    tokens: Sequence[GitHubToken],
    github_actions_workflows: Sequence[str],
    actions_run_lookup: Optional[Callable[[str], Mapping[str, Any]]],
    commit_pull_requests_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]],
    decision_authorities: Sequence[str],
    repository_lookup: Optional[Callable[[], Mapping[str, Any]]] = None,
    jobs_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
) -> bool:
    if not issue_comments or not current_head_sha:
        return True
    effective_comments = _comments_with_event_comment(issue_comments, event_comment)
    decision_records = code_mower_decisions.collect_decision_records_from_comments(
        effective_comments,
        authorities=decision_authorities,
    )
    latest, _status = _latest_current_audit_comment(
        issue_comments=effective_comments,
        issue_number=int((event_comment.get("issue_number") or 0) or 0),
        current_head_sha=current_head_sha,
        config=config,
        repo=repo,
        tokens=tokens,
        github_actions_workflows=github_actions_workflows,
        actions_run_lookup=actions_run_lookup,
        commit_pull_requests_lookup=commit_pull_requests_lookup,
        decision_records=decision_records,
        repository_lookup=repository_lookup,
        jobs_lookup=jobs_lookup,
    )
    if latest is None:
        return True
    return str(latest.get("id") or "") == str(event_comment.get("id") or "")


def resolve_label_decision(
    event: Dict[str, Any],
    *,
    current_head_sha: Optional[str],
    config: LaneConfig,
    repo: str = "",
    tokens: Sequence[GitHubToken] = (),
    github_actions_workflows: Sequence[str] = (),
    actions_run_lookup: Optional[Callable[[str], Mapping[str, Any]]] = None,
    commit_pull_requests_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
    repository_lookup: Optional[Callable[[], Mapping[str, Any]]] = None,
    jobs_lookup: Optional[Callable[[str], Sequence[Mapping[str, Any]]]] = None,
    issue_comments: Sequence[Mapping[str, Any]] | None = None,
    decision_authorities: Sequence[str] = (),
    current_labels: Sequence[str] | None = None,
) -> tuple[Optional[LabelDecision], str]:
    if repo and tokens:
        cache = GitHubActionsAttestationCache(
            repo=repo,
            tokens=tokens,
            actions_run_lookup=actions_run_lookup,
            commit_pull_requests_lookup=commit_pull_requests_lookup,
            repository_lookup=repository_lookup,
            jobs_lookup=jobs_lookup,
        )
        actions_run_lookup = cache.actions_run
        commit_pull_requests_lookup = cache.commit_pull_requests
        repository_lookup = cache.repository
        jobs_lookup = cache.jobs
    action = str(event.get("action") or "")
    is_decision_event = _is_decision_comment_event(event)
    if action not in {"created", "edited"} and not (action == "deleted" and is_decision_event):
        return None, f"unsupported action: {event.get('action')}"

    issue = event.get("issue") or {}
    if "pull_request" not in issue:
        return None, "comment is not on a pull request"

    comment = event.get("comment") or {}
    author = (comment.get("user") or {}).get("login", "")
    body = comment.get("body") or ""
    issue_number = int(issue["number"])

    if _should_reconcile_decision_event(event, config):
        if not config.decision_coverage:
            return None, "lane does not use decision coverage"
        normalized_authorities = {
            entry.strip().lower() for entry in decision_authorities if entry.strip()
        }
        if author.lower() not in normalized_authorities:
            return None, f"ignored decision comment from non-authority: {author}"
        if issue_comments is None or not current_head_sha:
            return None, "cannot reconcile decision without current head and comment history"
        effective_comments = _comments_for_decision_reconciliation(
            issue_comments,
            comment,
            action=action,
        )
        decision_records = code_mower_decisions.collect_decision_records_from_comments(
            effective_comments,
            authorities=decision_authorities,
        )
        latest, status = _latest_current_audit_comment(
            issue_comments=effective_comments,
            issue_number=issue_number,
            current_head_sha=current_head_sha,
            config=config,
            repo=repo,
            tokens=tokens,
            github_actions_workflows=github_actions_workflows,
            actions_run_lookup=actions_run_lookup,
            commit_pull_requests_lookup=commit_pull_requests_lookup,
            decision_records=decision_records,
            include_requeues=True,
            repository_lookup=repository_lookup,
            jobs_lookup=jobs_lookup,
        )
        if latest is None:
            return None, "no current-head terminal audit comment to reconcile"
        if status == "needs":
            return None, "latest audit result is a requeue; preserving needs-audit label"
        issue_labels = (
            [str(label) for label in current_labels if str(label)]
            if current_labels is not None
            else [
                str(label.get("name") or "")
                for label in issue.get("labels") or []
                if isinstance(label, dict) and str(label.get("name") or "")
            ]
        )
        label_set = set(issue_labels)
        if config.needs_label in label_set and not {
            config.done_label,
            config.blocked_label,
        }.intersection(label_set):
            return None, "pending audit request is active; preserving needs-audit label"
        issue_author = str(((issue.get("user") or {}).get("login") or ""))
        exclusion = author_exclusion_reason(
            lane_name=config.name,
            labels=issue_labels,
            author=issue_author,
            text=str(issue.get("body") or ""),
        )
        if exclusion:
            return None, exclusion
        latest_body = str(latest.get("body") or "")
        reviewed_sha = extract_reviewed_sha(latest_body)
        if status == "done":
            return LabelDecision(
                issue_number=issue_number,
                add_label=config.done_label,
                remove_labels=(config.needs_label, config.blocked_label),
                reviewed_sha=reviewed_sha,
                reason="audit blockers resolved by decision comment",
            ), "label done"
        return LabelDecision(
            issue_number=issue_number,
            add_label=config.blocked_label,
            remove_labels=(config.needs_label, config.done_label),
            reviewed_sha=reviewed_sha,
            reason="audit blocked after decision comment update",
        ), "label blocked"

    if author.lower() not in config.comment_authors():
        return None, f"ignored comment author: {author}"
    if (
        config.is_configured_comment_author(author)
        and not config.is_default_comment_author(author)
        and not has_authoritative_trailer(body, config)
    ):
        return (
            None,
            f"configured author {author} comment is missing matching "
            f"{config.trailer_prefix} trailer",
        )

    decision_records = code_mower_decisions.collect_decision_records_from_comments(
        issue_comments or (),
        authorities=decision_authorities,
    )
    status = classify_audit_comment(
        body,
        config,
        decision_records=decision_records,
    )
    if status is None:
        return None, f"comment is not a final {config.display_name} audit result"

    reviewed_sha = extract_reviewed_sha(body)
    if status != "needs" and not reviewed_sha:
        return None, "audit result is missing Head SHA"

    event_attested_head_sha = (
        reviewed_sha
        if reviewed_sha
        and current_head_sha
        and not sha_matches_reviewed_head(reviewed_sha, current_head_sha)
        else (current_head_sha or "")
    )
    if author.lower() == "github-actions[bot]" and not github_actions_comment_attested(
        repo=repo,
        body=body,
        comment_id=comment.get("id"),
        issue_number=issue_number,
        head_sha=event_attested_head_sha,
        workflow_paths=github_actions_workflows,
        tokens=tokens,
        actions_run_lookup=actions_run_lookup,
        commit_pull_requests_lookup=commit_pull_requests_lookup,
        repository_lookup=repository_lookup,
        jobs_lookup=jobs_lookup,
    ):
        return None, "github-actions[bot] audit comment is not run-attested"

    issue_labels = [
        str(label.get("name") or "")
        for label in issue.get("labels") or []
        if isinstance(label, dict) and str(label.get("name") or "")
    ]
    issue_author = str(((issue.get("user") or {}).get("login") or ""))
    exclusion = author_exclusion_reason(
        lane_name=config.name,
        labels=issue_labels,
        author=issue_author,
        text=str(issue.get("body") or ""),
    )
    if exclusion:
        return None, exclusion
    if reviewed_sha and current_head_sha and not sha_matches_reviewed_head(reviewed_sha, current_head_sha):
        if not _is_latest_current_terminal_comment(
            event_comment={**comment, "issue_number": issue_number},
            issue_comments=issue_comments,
            current_head_sha=current_head_sha,
            config=config,
            repo=repo,
            tokens=tokens,
            github_actions_workflows=github_actions_workflows,
            actions_run_lookup=actions_run_lookup,
            commit_pull_requests_lookup=commit_pull_requests_lookup,
            decision_authorities=decision_authorities,
            repository_lookup=repository_lookup,
            jobs_lookup=jobs_lookup,
        ):
            return None, "newer current-head audit verdict already exists"
        return LabelDecision(
            issue_number=issue_number,
            add_label=config.needs_label,
            remove_labels=(config.done_label, config.blocked_label),
            reviewed_sha=reviewed_sha,
            reason=f"reviewed SHA {reviewed_sha} does not match current head {current_head_sha}",
        ), "label needs audit"

    if status == "needs":
        return LabelDecision(
            issue_number=issue_number,
            add_label=config.needs_label,
            remove_labels=(config.done_label, config.blocked_label),
            reviewed_sha=reviewed_sha,
            reason="audit reported head changed during review",
        ), "label needs audit"

    if status in {"done", "blocked"} and not _is_latest_current_terminal_comment(
        event_comment={**comment, "issue_number": issue_number},
        issue_comments=issue_comments,
        current_head_sha=current_head_sha,
        config=config,
        repo=repo,
        tokens=tokens,
        github_actions_workflows=github_actions_workflows,
        actions_run_lookup=actions_run_lookup,
        commit_pull_requests_lookup=commit_pull_requests_lookup,
        decision_authorities=decision_authorities,
        repository_lookup=repository_lookup,
        jobs_lookup=jobs_lookup,
    ):
        return None, "newer current-head audit verdict already exists"

    if status == "done":
        return LabelDecision(
            issue_number=issue_number,
            add_label=config.done_label,
            remove_labels=(config.needs_label, config.blocked_label),
            reviewed_sha=reviewed_sha,
            reason="audit passed",
        ), "label done"

    return LabelDecision(
        issue_number=issue_number,
        add_label=config.blocked_label,
        remove_labels=(config.needs_label, config.done_label),
        reviewed_sha=reviewed_sha,
        reason="audit blocked or incomplete",
    ), "label blocked"


def _label_write_tokens(read_tokens: Sequence[GitHubToken]) -> tuple[GitHubToken, ...]:
    """Prefer CODE_MOWER_LABEL_WRITE_TOKEN (e.g. github.token) for quiet label writes.

    Using github.token for label removals and ``done`` additions avoids recursive
    pull_request_target labeled/unlabeled storms when workflows run with a GitHub
    App token, while falling back to read_tokens if absent or unauthorized.
    """
    write_value = (os.environ.get("CODE_MOWER_LABEL_WRITE_TOKEN") or "").strip()
    if not write_value:
        return tuple(read_tokens)
    ordered = [GitHubToken("CODE_MOWER_LABEL_WRITE_TOKEN", write_value)]
    for token in read_tokens:
        if token.value != write_value:
            ordered.append(token)
    return tuple(ordered)


def _label_mutation_tokens(
    decision: LabelDecision,
    config: LaneConfig,
    read_tokens: Sequence[GitHubToken],
) -> tuple[tuple[GitHubToken, ...], tuple[GitHubToken, ...]]:
    """Select ``(add_tokens, remove_tokens)`` for a label decision.

    Removals and adding the lane's ``done`` label prefer quiet ``github.token``
    writes (the labeler's explicit ``workflow_dispatch`` recomputes the gate
    once). Adding ``blocked`` or ``needs`` (or any non-``done`` label) uses the
    event-generating ``read_tokens`` so downstream fix-round dispatch and
    local-audit-request workflows continue to trigger.
    """
    quiet_tokens = _label_write_tokens(read_tokens)
    add_tokens = quiet_tokens if decision.add_label == config.done_label else tuple(read_tokens)
    return add_tokens, quiet_tokens


def _record_labels_mutated() -> None:
    """Emit labels_mutated=true to GITHUB_OUTPUT so the workflow still recomputes the gate."""
    output_path = (os.environ.get("GITHUB_OUTPUT") or "").strip()
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        handle.write("labels_mutated=true\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lane", required=True, help="Trailer audit lane from tools/lane_configs/.")
    parser.add_argument("--event-path", type=Path, help="Verified local event adapter output")
    args = parser.parse_args(argv)
    config = load_lane_config(args.lane)

    event_path = args.event_path or Path(os.environ["GITHUB_EVENT_PATH"])
    repo = os.environ["GITHUB_REPOSITORY"]
    event = load_json(event_path)

    current_head_sha = os.environ.get("DRY_RUN_HEAD_SHA")
    current_labels: Sequence[str] | None = None
    issue_comments: Sequence[Mapping[str, Any]] | None = None
    comment_history_complete = True
    lineage = None
    page_cap = int(os.environ.get("CODE_MOWER_LABELER_COMMENT_PAGE_CAP", "10"))
    tokens = config.github_tokens_from_env()
    attestation_cache = GitHubActionsAttestationCache(repo=repo, tokens=tokens)
    if not os.environ.get("DRY_RUN"):
        if not tokens:
            token_names = " or ".join(config.token_env_vars)
            print(f"error: {token_names} is required", file=sys.stderr)
            return 1
        issue = event.get("issue") or {}
        issue_number = int(issue.get("number", 0))
        if issue_number and "pull_request" in issue:
            try:
                issue_comments = _fetch_issue_comments_for_event(
                    repo,
                    issue_number,
                    event=event,
                    config=config,
                    tokens=tokens,
                    page_cap=page_cap,
                )
            except StaleDecisionSnapshotError as exc:
                print(
                    f"error: {exc}; rerun after GitHub comment history catches up",
                    file=sys.stderr,
                )
                return 1
            except (ValueError, KeyError, RuntimeError) as exc:
                comment_history_complete = False
                print(
                    f"warning: {exc}; skipping label update because latest verdict cannot be established",
                    file=sys.stderr,
                )
            if comment_history_complete:
                pr_current = fetch_pull_request(repo, issue_number, tokens=tokens)
                current_head_sha = pr_current["head"]["sha"]
                current_labels = [
                    str(label.get("name") or "")
                    for label in pr_current.get("labels") or []
                    if isinstance(label, dict) and str(label.get("name") or "")
                ]
                try:
                    # A verified workflow verdict identifies the reviewer lane without
                    # treating the local dispatcher's human login as that reviewer.
                    # Explicit builder identity and verified contribution history remain.
                    github_actions_workflows_for_lineage = tuple(
                        parse_csv_set(os.environ.get("CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS") or "")
                    )
                    comment = event.get("comment") or {}
                    verdict_comment = comment
                    if _should_reconcile_decision_event(event, config):
                        effective_comments = _comments_for_decision_reconciliation(
                            issue_comments or (),
                            comment,
                            action=str(event.get("action") or "created"),
                        )
                        lineage_decisions = code_mower_decisions.collect_decision_records_from_comments(
                            effective_comments,
                            authorities=code_mower_decisions.decision_authorities_from_env(),
                        )
                        latest_verdict, latest_verdict_status = _latest_current_audit_comment(
                            issue_comments=effective_comments,
                            issue_number=issue_number,
                            current_head_sha=current_head_sha,
                            config=config,
                            repo=repo,
                            tokens=tokens,
                            github_actions_workflows=github_actions_workflows_for_lineage,
                            decision_records=lineage_decisions,
                            include_requeues=True,
                            **attestation_cache.lookup_kwargs(),
                        )
                        if latest_verdict is not None and latest_verdict_status in {"done", "blocked"}:
                            verdict_comment = latest_verdict
                    publication_attested = (
                        (verdict_comment.get("user") or {}).get("login") == "github-actions[bot]"
                        and "<!-- CODE_MOWER_AUDIT_PUBLICATION: " in str(verdict_comment.get("body") or "")
                        and github_actions_comment_attested(repo=repo, body=verdict_comment.get("body") or "",
                            comment_id=verdict_comment.get("id"), issue_number=issue_number,
                            head_sha=current_head_sha,
                            workflow_paths=github_actions_workflows_for_lineage,
                            tokens=tokens,
                            **attestation_cache.lookup_kwargs())
                    )
                    commit_messages = fetch_pr_commit_messages(
                        repo, issue_number, pr_payload=pr_current, tokens=tokens
                    )
                    lineage = lineage_from_environment(repo, issue_number, pr_current,
                        lineage_core.History(issue_comments), reviewer=args.lane,
                        accounts=tuple(config.default_authors if publication_attested else config.comment_authors()),
                        commit_messages=commit_messages)
                except (ValueError, KeyError, RuntimeError) as exc:
                    comment_history_complete = False
                    print(
                        f"warning: {exc}; skipping label update because latest verdict cannot be established",
                        file=sys.stderr,
                    )

    if not comment_history_complete:
        print("skip: comment history pagination cap exceeded; label state unchanged")
        return 0

    github_actions_workflows = tuple(
        parse_csv_set(os.environ.get("CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS") or "")
    )
    decision, reason = resolve_label_decision(
        event,
        current_head_sha=current_head_sha,
        config=config,
        repo=repo,
        tokens=tokens,
        github_actions_workflows=github_actions_workflows,
        issue_comments=issue_comments,
        decision_authorities=code_mower_decisions.decision_authorities_from_env(),
        current_labels=current_labels,
        **attestation_cache.lookup_kwargs(),
    )
    if decision is None:
        print(f"skip: {reason}")
        return 0
    if not comment_history_complete:
        print("skip: comment history pagination cap exceeded; label state unchanged")
        return 0

    if os.environ.get("DRY_RUN"):
        print(json.dumps({"decision": decision.__dict__, "reason": reason}, sort_keys=True))
        return 0

    if lineage is None or not lineage_core.admit(lineage, args.lane):
        print("skip: lineage " + (lineage.reason if lineage is not None else "unreadable"))
        return 0
    if _should_reconcile_decision_event(event, config):
        # Revalidate live PR head, labels, and decision history immediately before
        # mutating labels so a slower concurrent run cannot overwrite a newer state.
        fresh_comments = fetch_issue_comments(
            repo,
            decision.issue_number,
            tokens=tokens,
            page_cap=page_cap,
        )
        fresh_pr = fetch_pull_request(repo, decision.issue_number, tokens=tokens)
        fresh_head_sha = fresh_pr["head"]["sha"]
        fresh_labels = [
            str(label.get("name") or "")
            for label in fresh_pr.get("labels") or []
            if isinstance(label, dict) and str(label.get("name") or "")
        ]
        if fresh_head_sha != current_head_sha:
            print("skip: PR head changed before applying reconciled audit label")
            return 0
        fresh_attestation_cache = GitHubActionsAttestationCache(repo=repo, tokens=tokens)
        fresh_decision, fresh_reason = resolve_label_decision(
            event,
            current_head_sha=fresh_head_sha,
            config=config,
            repo=repo,
            tokens=tokens,
            github_actions_workflows=github_actions_workflows,
            issue_comments=fresh_comments,
            decision_authorities=code_mower_decisions.decision_authorities_from_env(),
            current_labels=fresh_labels,
            **fresh_attestation_cache.lookup_kwargs(),
        )
        if fresh_decision is None:
            print(f"skip: {fresh_reason}")
            return 0
        if (
            fresh_decision.add_label != decision.add_label
            or fresh_decision.remove_labels != decision.remove_labels
        ):
            print("skip: decision history changed before applying reconciled audit label")
            return 0
    add_tokens, remove_tokens = _label_mutation_tokens(decision, config, tokens)
    apply_kwargs: dict[str, Any] = {"tokens": add_tokens}
    if remove_tokens != add_tokens:
        apply_kwargs["remove_tokens"] = remove_tokens
    if (os.environ.get("GITHUB_OUTPUT") or "").strip():
        apply_kwargs["on_mutated"] = _record_labels_mutated
    apply_label_decision(repo, decision, **apply_kwargs)
    print(
        f"applied: add {decision.add_label}; remove {', '.join(decision.remove_labels)} "
        f"on {repo}#{decision.issue_number} ({decision.reason})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
