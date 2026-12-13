#!/usr/bin/env python3
"""Clear stale terminal audit labels after a pull request head changes."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote

if __package__ and __package__.startswith("code_mower"):
    from . import audit_labeler_lib as _lib, yaml_subset as _yaml
    from .audit_labeler_lib import (
        CommentHistoryError,
        GitHubToken,
        IssueCommentPaginationLimitExceeded,
        LabelDecision,
        apply_label_decision,
        fetch_issue_comments,
        fetch_issue_labels,
        fetch_pr_commit_messages,
        fetch_pull_request,
        extract_reviewed_sha,
        github_request_with_fallback,
        load_json,
        sha_matches_reviewed_head,
    )
    from .lane_configs import load_lane_config
    from .trailer_comment_labeler import classify_audit_comment
else:
    try:
        from tools import audit_labeler_lib as _lib, yaml_subset as _yaml
        from tools.audit_labeler_lib import (
            CommentHistoryError,
            GitHubToken,
            IssueCommentPaginationLimitExceeded,
            LabelDecision,
            apply_label_decision,
            fetch_issue_comments,
            fetch_issue_labels,
            fetch_pr_commit_messages,
            fetch_pull_request,
            extract_reviewed_sha,
            github_request_with_fallback,
            load_json,
            sha_matches_reviewed_head,
        )
        from tools.lane_configs import load_lane_config
        from tools.trailer_comment_labeler import classify_audit_comment
    except ImportError:  # pragma: no cover - direct `python tools/foo.py` execution
        import audit_labeler_lib as _lib  # type: ignore
        import yaml_subset as _yaml  # type: ignore
        from audit_labeler_lib import (
            CommentHistoryError,
            GitHubToken,
            IssueCommentPaginationLimitExceeded,
            LabelDecision,
            apply_label_decision,
            fetch_issue_comments,
            fetch_issue_labels,
            fetch_pr_commit_messages,
            fetch_pull_request,
            extract_reviewed_sha,
            github_request_with_fallback,
            load_json,
            sha_matches_reviewed_head,
        )
        from lane_configs import load_lane_config
        from trailer_comment_labeler import classify_audit_comment


_MAX_CONFIG_BYTES = 128 * 1024
_ALLOWED_EXCLUSION_KEYS = frozenset({
    "enabled", "labels", "authors", "branch_prefixes", "trailers", "require_verified_lineage",
})
_LANE_ALIASES: dict[str, str] = {
    "grok-bot": "cursor", "grok_build": "cursor", "claude_audit": "claude", "devin_cli": "devin",
    "antigravity_cli": "antigravity", "gemini_cli": "gemini", "hermes_cli": "hermes", "muse_cli": "muse",
}
_SAFE_LOGIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:\[bot\])?$")
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _escape_gha_annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _configured_reviewer_accounts(config: Any) -> frozenset[str]:
    if hasattr(config, "configured_comment_authors"):
        return frozenset(
            str(author).strip().lower()
            for author in config.configured_comment_authors()
            if str(author).strip()
        )
    if hasattr(config, "comment_authors"):
        return frozenset(
            str(author).strip().lower()
            for author in config.comment_authors()
            if str(author).strip()
        )
    return frozenset()


def _is_human_author_in_bot_authors(
    *,
    config: Any,
    pr_author: str,
) -> bool:
    pr_author_norm = pr_author.strip().lower()
    if not pr_author_norm or pr_author_norm.endswith("[bot]"):
        return False
    return pr_author_norm in _configured_reviewer_accounts(config)


def _format_human_author_in_bot_authors_warning(
    *,
    config: Any,
    pr_author: str,
    repo: str,
    lineage_reason: Optional[str] = None,
) -> str:
    clean_author = pr_author.strip()
    pr_author_norm = clean_author.lower()
    env_var = getattr(config, "authors_env_var", None) or f"{config.name.replace('-', '_').upper()}_BOT_AUTHORS"
    raw_entries = [
        entry.strip()
        for entry in (os.environ.get(env_var) or "").split(",")
        if entry.strip()
    ]
    other_entries = [entry for entry in raw_entries if entry.lower() != pr_author_norm]
    unsafe_other = [entry for entry in other_entries if not _SAFE_LOGIN_RE.fullmatch(entry)]
    valid_repo = _SAFE_REPO_RE.fullmatch(repo) is not None
    repo_flag = f" --repo {repo}" if valid_repo else ""
    org_flag = f" --org {repo.split('/', 1)[0]}" if valid_repo else " --org <org>"
    reason_text = (lineage_reason or "author exclusion").strip()
    if unsafe_other:
        remediation = (
            f"If '{clean_author}' is a human maintainer or unintended entry (not a dedicated reviewer account), "
            f"update {env_var} at its source (repository or organization Actions variables — avoid shadowing an "
            f"org variable with a repo override) to remove only '{clean_author}' while preserving the other "
            f'trusted accounts (repo: gh variable set {env_var}{repo_flag} --body "<trusted-bot-authors>"; '
            f'org: gh variable set {env_var}{org_flag} --body "<trusted-bot-authors>").'
        )
    else:
        suggested_body = ",".join(other_entries) if other_entries else "github-actions[bot]"
        remediation = (
            f"If '{clean_author}' is a human maintainer or unintended entry (not a dedicated reviewer account), "
            f"update {env_var} at its source (repository or organization Actions variables — avoid shadowing an "
            f'org variable with a repo override): gh variable set {env_var}{repo_flag} --body "{suggested_body}" '
            f'(or if org-inherited: gh variable set {env_var}{org_flag} --body "{suggested_body}")'
        )
    message = (
        f"PR author '{clean_author}' is listed in {env_var}, triggering "
        f"{reason_text} and deletion of '{config.needs_label}' "
        f"(strict reviewer-floor author exclusion). {remediation}"
    )
    return f"::warning::{_escape_gha_annotation(message)}"


@dataclass(frozen=True)
class TrustedTerminalComment:
    status: str
    reviewed_sha: Optional[str]
    author: str
    created_at: str


def _status_label(config: Any, status: str) -> str:
    return config.done_label if status == "done" else config.blocked_label


def _dispatch_pending_label(config: Any) -> str:
    return f"{config.name}-audit-dispatch-pending"


@dataclass(frozen=True)
class StaleClearResult:
    decision: Optional[LabelDecision]
    reason: str
    requeue_added: bool = False
    dispatch_requested: bool = False
    trusted_terminal_status: Optional[str] = None
    trusted_terminal_sha: Optional[str] = None
    trusted_terminal_author: Optional[str] = None
    author_excluded: bool = False
    author_exclusion_reason: Optional[str] = None
    human_author_in_bot_authors: bool = False
    dispatch_blocked: bool = False
    commit_inspection_error: Optional[str] = None
    policy_error: Optional[str] = None
    lineage_history_incomplete: bool = False
    dispatch_recovery: bool = False
    extra_add_labels: tuple[str, ...] = ()
    post_dispatch_remove_labels: tuple[str, ...] = ()


def _normalize_lane_name(lane_name: str) -> str:
    return _LANE_ALIASES.get(lane_name.strip().lower(), lane_name.strip().lower())


def _normalize_trailer_map(raw_trailers: Any) -> dict[str, str]:
    if raw_trailers is None:
        return {}
    if not isinstance(raw_trailers, Mapping):
        raise _lib.lineage_core.ContractError("trailers must be a mapping")
    result: dict[str, str] = {}
    for raw_key, raw_lane in raw_trailers.items():
        if not isinstance(raw_key, str) or not isinstance(raw_lane, str):
            raise _lib.lineage_core.ContractError("trailers keys and lanes must be strings")
        key, lane = raw_key.strip(), _normalize_lane_name(raw_lane)
        if key.upper().startswith("CODE_MOWER_BUILDER:"):
            key = key.split(":", 1)[1].strip()
        token = re.sub(r"[\s_]+", "-", key.lower())
        if not token or not lane:
            raise _lib.lineage_core.ContractError("empty builder trailer mapping")
        if token in result and result[token] != lane:
            raise _lib.lineage_core.ContractError("conflicting normalized trailers aliases")
        result[token] = lane
    return result


def _config_decision_authorities(parsed_cfg: Optional[Mapping[str, Any]]) -> tuple[str, ...]:
    if parsed_cfg is None:
        return ()
    decisions = parsed_cfg.get("decisions")
    if decisions is not None:
        if not isinstance(decisions, Mapping):
            raise _lib.lineage_core.ContractError("decisions must be a mapping")
        raw_authorities = decisions.get("authorities")
        if raw_authorities is not None:
            if not isinstance(raw_authorities, (list, tuple)):
                raise _lib.lineage_core.ContractError("decisions.authorities must be a list of logins")
            _lib.lineage_core.Authorities(raw_authorities)
    owner_surface = parsed_cfg.get("owner_surface")
    if owner_surface is not None:
        if not isinstance(owner_surface, Mapping):
            raise _lib.lineage_core.ContractError("owner_surface must be a mapping")
        if "owner_login" in owner_surface and not isinstance(owner_surface["owner_login"], str):
            raise _lib.lineage_core.ContractError("owner_surface.owner_login must be a string")
    _lib.lineage_authorities(parsed_cfg)
    return _lib.code_mower_decisions.decision_authorities_from_config(parsed_cfg)


def _env_authorities_configured() -> bool:
    return bool((os.environ.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE") or "").strip()) or (
        "CODE_MOWER_DECISION_AUTHORITIES" in os.environ
    )


def _resolve_lineage_authorities(parsed_cfg: Optional[Mapping[str, Any]]) -> tuple[str, ...]:
    resolved = (
        _lib.code_mower_decisions.decision_authorities_from_env()
        if _env_authorities_configured()
        else _config_decision_authorities(parsed_cfg)
    )
    _lib.lineage_core.Authorities(resolved)
    return resolved


def _env_lineage_authorities() -> tuple[str, ...]:
    resolved = _lib.code_mower_decisions.decision_authorities_from_env()
    _lib.lineage_core.Authorities(resolved)
    return resolved


def _parse_author_exclusion_env(raw: str) -> Mapping[str, Any]:
    parsed = _lib.lineage_core._json(raw)
    if not isinstance(parsed, Mapping):
        raise _lib.lineage_core.ContractError("author exclusion JSON must be an object")
    _identity_from_exclusion_config(parsed, include_branch_prefixes=True)
    return parsed


def _load_clear_stale_policy(
    config_path: Optional[Path] = None,
) -> tuple[Mapping[str, Any], tuple[str, ...], Optional[str]]:
    raw_env = (os.environ.get(_lib.AUTHOR_EXCLUSION_ENV) or "").strip()
    parsed_cfg: Optional[Mapping[str, Any]] = None
    config_error: Optional[str] = None
    candidate = config_path or Path("code-mower.yml")
    if candidate.is_symlink() or candidate.exists():
        if candidate.is_symlink() or not candidate.is_file():
            config_error = f"author-exclusion config {candidate} must be a regular file"
        else:
            try:
                if candidate.stat().st_size > _MAX_CONFIG_BYTES:
                    config_error = f"author-exclusion config {candidate} exceeds size limit"
                else:
                    parsed = _yaml._YamlSubsetParser(candidate.read_text(encoding="utf-8")).parse()
                    if not isinstance(parsed, Mapping):
                        config_error = f"author-exclusion config {candidate} must be a YAML mapping"
                    else:
                        parsed_cfg = parsed
            except (OSError, UnicodeDecodeError, _yaml.ConfigError, ValueError) as exc:
                config_error = f"unable to parse {candidate}: {exc}"

    policy_error: Optional[str] = None
    if raw_env:
        try:
            exclusion_cfg: Mapping[str, Any] = _parse_author_exclusion_env(raw_env)
        except (_lib.lineage_core.ContractError, TypeError, ValueError) as exc:
            exclusion_cfg = {"enabled": False}
            policy_error = f"invalid {_lib.AUTHOR_EXCLUSION_ENV}: {exc}"
    elif config_error is not None:
        exclusion_cfg = {"enabled": False}
        policy_error = config_error
    elif parsed_cfg is not None:
        try:
            exclusion_cfg = _lib.lineage_identity(parsed_cfg).to_mapping()
        except (_lib.lineage_core.ContractError, TypeError, ValueError) as exc:
            exclusion_cfg = {"enabled": False}
            policy_error = f"invalid author-exclusion policy in {candidate}: {exc}"
    else:
        exclusion_cfg = {"enabled": False}

    needs_config_authorities = not _env_authorities_configured()
    if config_error is not None and needs_config_authorities:
        authorities: tuple[str, ...] = ()
        if policy_error is None:
            policy_error = config_error
    else:
        try:
            authorities = _resolve_lineage_authorities(parsed_cfg)
        except (_lib.lineage_core.ContractError, TypeError, ValueError) as exc:
            authorities = ()
            if policy_error is None:
                policy_error = f"invalid decision authorities: {exc}"
    return exclusion_cfg, authorities, policy_error


def _identity_from_exclusion_config(cfg: Mapping[str, Any], *, include_branch_prefixes: bool) -> Any:
    if not isinstance(cfg, Mapping) or (set(cfg) - _ALLOWED_EXCLUSION_KEYS):
        raise _lib.lineage_core.ContractError("unsupported author exclusion policy fields")
    enabled = cfg.get("enabled", False)
    if type(enabled) is not bool:
        raise _lib.lineage_core.ContractError("enabled must be boolean")
    req_verified = cfg.get("require_verified_lineage", False)
    if type(req_verified) is not bool:
        raise _lib.lineage_core.ContractError("require_verified_lineage must be boolean")

    def _norm_map(section: str) -> dict[str, str]:
        raw = cfg.get(section)
        if raw is None:
            return {}
        if not isinstance(raw, Mapping):
            raise _lib.lineage_core.ContractError(f"{section} must be a mapping")
        out: dict[str, str] = {}
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip():
                raise _lib.lineage_core.ContractError(f"{section} entries must be non-empty strings")
            out[k] = _normalize_lane_name(v)
        return out

    branch_prefixes = _norm_map("branch_prefixes") if include_branch_prefixes else {}
    value: dict[str, Any] = {
        "enabled": enabled,
        "labels": _norm_map("labels"),
        "authors": _norm_map("authors"),
        "branch_prefixes": branch_prefixes,
        "require_verified_lineage": req_verified,
    }
    if trailers := _normalize_trailer_map(cfg.get("trailers")):
        value["trailers"] = trailers
    return _lib.lineage_core.Identity(value)


def _evaluate_lineage_exclusion(
    *, lane_name: str, labels: Sequence[str], pr_author: str = "", pr_branch: str = "",
    commit_messages: Sequence[str] = (), author_exclusion_config: Optional[Mapping[str, Any]] = None,
    reviewer_accounts: Sequence[str] = (), repo: str = "", issue_number: int = 0,
    current_head_sha: str = "", comments: Sequence[dict[str, Any]] = (),
    lineage_authorities: Optional[Sequence[str]] = None,
) -> tuple[bool, Optional[str]]:
    lane = _normalize_lane_name(lane_name)
    try:
        if author_exclusion_config is not None:
            cfg = author_exclusion_config
        elif raw_env := (os.environ.get(_lib.AUTHOR_EXCLUSION_ENV) or "").strip():
            cfg = _parse_author_exclusion_env(raw_env)
        else:
            cfg = {"enabled": False}
        identity = _identity_from_exclusion_config(cfg, include_branch_prefixes=bool(pr_branch))
        identity = identity.with_reviewer_floor(lane, tuple(reviewer_accounts))
        clean_labels = [str(item) for item in labels if str(item).strip()]
        if repo and issue_number > 0 and pr_branch and re.fullmatch(r"[0-9a-fA-F]{40}", current_head_sha):
            auth_list = tuple(lineage_authorities) if lineage_authorities is not None else _env_lineage_authorities()
            target = _lib.lineage_core.Target(repo, issue_number, pr_branch, current_head_sha)
            _, decision = _lib.lineage_decision(
                target, identity, _lib.lineage_core.Authorities(auth_list),
                _lib.lineage_core.History(list(comments)),
                author=pr_author, labels=clean_labels, commit_messages=commit_messages,
            )
        else:
            decision = _lib.lineage_core.resolve_identity_only(
                identity, pr_author, clean_labels, pr_branch or "detached", commit_messages=commit_messages,
            )
    except (_lib.lineage_core.ContractError, ValueError) as exc:
        return False, f"lineage contract error ({exc})"
    if _lib.lineage_core.admit(decision, lane):
        return False, None
    if lane in decision.contributors:
        return True, f"{lane} lane excluded for builder-authored PR ({decision.reason})"
    if decision.status == "waiting" and decision.reason == "lineage_head_pending":
        return False, None
    return False, f"lineage unresolved ({decision.reason})"


def _apply_clear_decision(
    repo: str,
    decision: LabelDecision,
    *,
    tokens: Sequence[GitHubToken],
    extra_add_labels: Sequence[str] = (),
) -> None:
    if extra_add_labels:
        github_request_with_fallback(
            "POST", f"/repos/{repo}/issues/{decision.issue_number}/labels",
            tokens=tokens, body={"labels": list(extra_add_labels)},
        )
    if decision.add_label:
        apply_label_decision(repo, decision, tokens=tokens)
    else:
        for label in decision.remove_labels:
            github_request_with_fallback(
                "DELETE", f"/repos/{repo}/issues/{decision.issue_number}/labels/{quote(label, safe='')}",
                tokens=tokens, allow_missing=True,
            )


def _comment_created_at(comment: dict[str, Any]) -> str:
    return str(comment.get("created_at") or "")


def _extract_reviewed_sha(body: str) -> Optional[str]:
    # Keep this local wrapper so no-SHA fallback comments never preserve terminal labels.
    return extract_reviewed_sha(body)


def latest_trusted_terminal_comment(
    comments: Sequence[dict[str, Any]],
    *,
    config: Any,
) -> Optional[TrustedTerminalComment]:
    trusted_authors = config.comment_authors()
    ordered = sorted(comments, key=_comment_created_at, reverse=True)
    for comment in ordered:
        author = str(((comment.get("user") or {}).get("login") or ""))
        if author.lower() not in trusted_authors:
            continue
        body = str(comment.get("body") or "")
        status = classify_audit_comment(body, config)
        if status not in {"done", "blocked"}:
            continue
        reviewed_sha = _extract_reviewed_sha(body)
        return TrustedTerminalComment(
            status=status,
            reviewed_sha=reviewed_sha,
            author=author,
            created_at=_comment_created_at(comment),
        )
    return None


def resolve_stale_clear_decision(
    *,
    issue_number: int,
    current_head_sha: str,
    labels: Sequence[str],
    comments: Sequence[dict[str, Any]],
    config: Any,
    repo: str = "",
    pr_author: str = "",
    pr_branch: str = "",
    pr_body: str = "",
    commit_messages: Sequence[str] = (),
    author_exclusion_config: Optional[Mapping[str, Any]] = None,
    lineage_authorities: Optional[Sequence[str]] = None,
    commit_inspection_error: Optional[str] = None,
    policy_error: Optional[str] = None,
    lineage_history_incomplete: bool = False,
    direct_workflow_dispatch: bool = False,
) -> StaleClearResult:
    del pr_body
    label_set = set(labels)
    terminal_labels = {config.done_label, config.blocked_label}
    present_terminal = terminal_labels.intersection(label_set)
    needs_present = config.needs_label in label_set
    pending_marker = _dispatch_pending_label(config)
    dispatch_pending_present = pending_marker in label_set
    if not present_terminal and not needs_present and not dispatch_pending_present:
        if policy_error:
            return StaleClearResult(
                None, f"invalid author-exclusion policy: {policy_error}",
                dispatch_blocked=True, policy_error=policy_error,
                lineage_history_incomplete=lineage_history_incomplete,
            )
        if lineage_history_incomplete:
            return StaleClearResult(
                None, "comment history incomplete; no terminal audit labels present",
                dispatch_blocked=True, lineage_history_incomplete=True,
            )
        return StaleClearResult(None, "no terminal audit labels present")

    current_comment = latest_trusted_terminal_comment(comments, config=config) if present_terminal else None
    excluded, lineage_reason = (False, None)
    if not policy_error and not commit_inspection_error and not lineage_history_incomplete:
        reviewer_accounts = tuple(sorted(config.comment_authors())) if hasattr(config, "comment_authors") else ()
        excluded, lineage_reason = _evaluate_lineage_exclusion(
            lane_name=config.name, labels=labels, pr_author=pr_author, pr_branch=pr_branch,
            commit_messages=commit_messages, author_exclusion_config=author_exclusion_config,
            reviewer_accounts=reviewer_accounts, repo=repo, issue_number=issue_number,
            current_head_sha=current_head_sha, comments=comments, lineage_authorities=lineage_authorities,
        )
    if excluded:
        human_author_in_bot_authors = _is_human_author_in_bot_authors(
            config=config,
            pr_author=pr_author,
        )
        decision = LabelDecision(
            issue_number=issue_number, add_label="",
            remove_labels=(config.done_label, config.blocked_label, config.needs_label, pending_marker),
            reviewed_sha=current_comment.reviewed_sha if current_comment else None,
            reason=f"cleared audit labels due to author exclusion: {lineage_reason}",
        )
        return StaleClearResult(
            decision, f"author-excluded: {lineage_reason}", requeue_added=False,
            trusted_terminal_status=current_comment.status if current_comment else None,
            trusted_terminal_sha=current_comment.reviewed_sha if current_comment else None,
            trusted_terminal_author=current_comment.author if current_comment else None,
            author_excluded=True, author_exclusion_reason=lineage_reason,
            human_author_in_bot_authors=human_author_in_bot_authors, dispatch_blocked=True,
        )
    if policy_error or commit_inspection_error:
        reason = (
            f"invalid author-exclusion policy: {policy_error}"
            if policy_error
            else f"unable to verify commit trailers for author exclusion: {commit_inspection_error}"
        )
        head_is_current = bool(
            not lineage_history_incomplete
            and current_comment
            and current_comment.reviewed_sha
            and sha_matches_reviewed_head(current_comment.reviewed_sha, current_head_sha)
            and present_terminal == {_status_label(config, current_comment.status)}
        )
        if not present_terminal or head_is_current:
            return StaleClearResult(
                None, reason,
                trusted_terminal_status=current_comment.status if current_comment else None,
                trusted_terminal_sha=current_comment.reviewed_sha if current_comment else None,
                trusted_terminal_author=current_comment.author if current_comment else None,
                dispatch_blocked=True, commit_inspection_error=commit_inspection_error,
                policy_error=policy_error, lineage_history_incomplete=lineage_history_incomplete,
            )
        extra_add = (pending_marker,) if direct_workflow_dispatch and not needs_present and not dispatch_pending_present else ()
        decision = LabelDecision(
            issue_number=issue_number, add_label=config.needs_label,
            remove_labels=(config.done_label, config.blocked_label),
            reviewed_sha=current_comment.reviewed_sha if current_comment else None,
            reason=f"cleared stale terminal labels after head moved to {current_head_sha} ({reason})",
        )
        return StaleClearResult(
            decision, reason, requeue_added=config.needs_label not in label_set,
            trusted_terminal_status=current_comment.status if current_comment else None,
            trusted_terminal_sha=current_comment.reviewed_sha if current_comment else None,
            trusted_terminal_author=current_comment.author if current_comment else None,
            dispatch_blocked=True, commit_inspection_error=commit_inspection_error,
            policy_error=policy_error, lineage_history_incomplete=lineage_history_incomplete,
            extra_add_labels=extra_add,
        )
    if lineage_history_incomplete:
        reason = "comment history incomplete; cannot verify lineage"
        if not present_terminal:
            return StaleClearResult(
                None, reason, dispatch_blocked=True, lineage_history_incomplete=True,
            )
        extra_add = (pending_marker,) if direct_workflow_dispatch and not needs_present and not dispatch_pending_present else ()
        decision = LabelDecision(
            issue_number=issue_number, add_label=config.needs_label,
            remove_labels=(config.done_label, config.blocked_label),
            reviewed_sha=None,
            reason=f"cleared stale terminal labels conservatively ({reason})",
        )
        return StaleClearResult(
            decision, reason, requeue_added=config.needs_label not in label_set,
            dispatch_blocked=True, lineage_history_incomplete=True, extra_add_labels=extra_add,
        )
    if lineage_reason:
        if not present_terminal:
            return StaleClearResult(
                None, f"pending audit label retained ({lineage_reason})", dispatch_blocked=True,
            )
        extra_add = (pending_marker,) if direct_workflow_dispatch and not needs_present and not dispatch_pending_present else ()
        decision = LabelDecision(
            issue_number=issue_number, add_label=config.needs_label,
            remove_labels=(config.done_label, config.blocked_label),
            reviewed_sha=current_comment.reviewed_sha if current_comment else None,
            reason=f"requeued terminal audit labels because {lineage_reason}",
        )
        return StaleClearResult(
            decision, lineage_reason, requeue_added=config.needs_label not in label_set,
            trusted_terminal_status=current_comment.status if current_comment else None,
            trusted_terminal_sha=current_comment.reviewed_sha if current_comment else None,
            trusted_terminal_author=current_comment.author if current_comment else None,
            dispatch_blocked=True, extra_add_labels=extra_add,
        )
    if not present_terminal:
        if dispatch_pending_present:
            recover = direct_workflow_dispatch and needs_present
            return StaleClearResult(
                LabelDecision(
                    issue_number=issue_number, add_label="", remove_labels=(pending_marker,),
                    reason=(
                        "cleared pending dispatch marker after verification succeeded"
                        if recover
                        else "cleared obsolete pending dispatch marker"
                    ),
                ),
                "deferred workflow dispatch ready after verification succeeded"
                if recover
                else "cleared obsolete pending dispatch marker",
                dispatch_recovery=recover,
            )
        return StaleClearResult(None, "no terminal audit labels present")

    if (
        current_comment
        and current_comment.reviewed_sha
        and sha_matches_reviewed_head(
            current_comment.reviewed_sha,
            current_head_sha,
        )
    ):
        expected_label = _status_label(config, current_comment.status)
        wrong_terminal_labels = tuple(sorted(present_terminal - {expected_label}))
        if expected_label in label_set and not wrong_terminal_labels:
            if dispatch_pending_present:
                return StaleClearResult(
                    LabelDecision(
                        issue_number=issue_number, add_label="", remove_labels=(pending_marker,),
                        reviewed_sha=current_comment.reviewed_sha,
                        reason="cleared obsolete pending dispatch marker for current terminal label",
                    ),
                    "cleared obsolete pending dispatch marker for current terminal label",
                    trusted_terminal_status=current_comment.status,
                    trusted_terminal_sha=current_comment.reviewed_sha,
                    trusted_terminal_author=current_comment.author,
                )
            return StaleClearResult(
                None,
                (
                    f"terminal label is current: {current_comment.status} by "
                    f"{current_comment.author} for {current_comment.reviewed_sha}"
                ),
                trusted_terminal_status=current_comment.status,
                trusted_terminal_sha=current_comment.reviewed_sha,
                trusted_terminal_author=current_comment.author,
            )
        remove_mismatch = (
            (config.needs_label, *wrong_terminal_labels, pending_marker)
            if dispatch_pending_present
            else (config.needs_label, *wrong_terminal_labels)
        )
        return StaleClearResult(
            LabelDecision(
                issue_number=issue_number,
                add_label=expected_label,
                remove_labels=remove_mismatch,
                reviewed_sha=current_comment.reviewed_sha,
                reason=(
                    f"repaired terminal label mismatch for current head "
                    f"{current_head_sha}: expected {expected_label}"
                ),
            ),
            (
                "terminal audit label mismatch for current trusted "
                f"{current_comment.status} result"
            ),
            trusted_terminal_status=current_comment.status,
            trusted_terminal_sha=current_comment.reviewed_sha,
            trusted_terminal_author=current_comment.author,
        )

    defer_marker_removal = direct_workflow_dispatch and dispatch_pending_present
    stale_remove = (
        (config.done_label, config.blocked_label, pending_marker)
        if dispatch_pending_present and not defer_marker_removal
        else (config.done_label, config.blocked_label)
    )
    decision = LabelDecision(
        issue_number=issue_number,
        add_label=config.needs_label,
        remove_labels=stale_remove,
        reviewed_sha=current_comment.reviewed_sha if current_comment else None,
        reason=(
            f"cleared stale terminal labels after head moved to {current_head_sha}"
        ),
    )
    return StaleClearResult(
        decision,
        "terminal audit label is stale or lacks a current trusted Head SHA",
        requeue_added=config.needs_label not in label_set,
        trusted_terminal_status=current_comment.status if current_comment else None,
        trusted_terminal_sha=current_comment.reviewed_sha if current_comment else None,
        trusted_terminal_author=current_comment.author if current_comment else None,
        dispatch_recovery=defer_marker_removal,
        post_dispatch_remove_labels=(pending_marker,) if defer_marker_removal else (),
    )


def _event_pr_context(event: dict[str, Any]) -> tuple[int, Optional[str], list[str]]:
    pull_request = event.get("pull_request") or {}
    issue_number = int(pull_request.get("number") or event.get("number") or 0)
    head_sha = ((pull_request.get("head") or {}).get("sha") or None)
    labels = [
        str(label.get("name") or "")
        for label in pull_request.get("labels") or []
        if str(label.get("name") or "")
    ]
    return issue_number, head_sha, labels


def _render_dispatch_input(template: str, *, issue_number: int, head_sha: str, lane: str) -> str:
    return (
        template.replace("{pr}", str(issue_number))
        .replace("{pr_number}", str(issue_number))
        .replace("{head}", head_sha)
        .replace("{head_sha}", head_sha)
        .replace("{lane}", lane)
    )


def _parse_dispatch_inputs(
    entries: Sequence[str],
    *,
    issue_number: int,
    head_sha: str,
    lane: str,
) -> dict[str, str]:
    inputs: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise ValueError(f"dispatch input must be name=value: {entry}")
        name, value = entry.split("=", 1)
        name = name.strip()
        if not name:
            raise ValueError(f"dispatch input has an empty name: {entry}")
        inputs[name] = _render_dispatch_input(
            value,
            issue_number=issue_number,
            head_sha=head_sha,
            lane=lane,
        )
    return inputs


def dispatch_workflow(
    repo: str,
    workflow: str,
    *,
    ref: str,
    inputs: dict[str, str],
    tokens: Sequence[GitHubToken],
) -> None:
    github_request_with_fallback(
        "POST",
        f"/repos/{repo}/actions/workflows/{workflow}/dispatches",
        tokens=tokens,
        body={"ref": ref, "inputs": inputs},
        allow_empty=True,
    )


def dispatch_repository_event(
    repo: str,
    event_type: str,
    *,
    client_payload: dict[str, Any],
    tokens: Sequence[GitHubToken],
) -> None:
    github_request_with_fallback(
        "POST",
        f"/repos/{repo}/dispatches",
        tokens=tokens,
        body={"event_type": event_type, "client_payload": client_payload},
        allow_empty=True,
    )


def _lane_is_pending_needs_audit(
    *,
    labels: Sequence[str],
    decision: Optional[LabelDecision],
    config: Any,
) -> bool:
    effective_labels = set(labels)
    if decision is not None:
        effective_labels.difference_update(decision.remove_labels)
        if decision.add_label:
            effective_labels.add(decision.add_label)
    return (
        config.needs_label in effective_labels
        and not {config.done_label, config.blocked_label}.intersection(effective_labels)
    )


def _local_audit_request_covered_event(event: Mapping[str, Any], *, needs_label: str) -> bool:
    event_name = (os.environ.get("GITHUB_EVENT_NAME") or "").strip().lower()
    run_attempt = (os.environ.get("GITHUB_RUN_ATTEMPT") or "1").strip()
    if event_name not in {"pull_request", "pull_request_target"} or run_attempt != "1":
        return False
    if str(event.get("action") or "").strip().lower() not in {"opened", "reopened", "synchronize"}:
        return False
    _, _, event_labels = _event_pr_context(dict(event))
    return any(lbl.strip().lower() == needs_label.strip().lower() for lbl in event_labels)


def _default_dispatch_ref(event: dict[str, Any]) -> str:
    pull_request = event.get("pull_request") or {}
    base = pull_request.get("base") or {}
    repo = event.get("repository") or {}
    return str(base.get("ref") or repo.get("default_branch") or os.environ.get("GITHUB_REF_NAME") or "main")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", required=True, help="Trailer audit lane from lane_configs/.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--pr", type=int, default=0)
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--event-path", default=os.environ.get("GITHUB_EVENT_PATH", ""))
    parser.add_argument("--page-cap", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--dispatch-workflow",
        default="",
        help="optional workflow filename/id to workflow_dispatch after a new stale requeue",
    )
    parser.add_argument("--dispatch-ref", default="")
    parser.add_argument(
        "--dispatch-input",
        action="append",
        default=[],
        help="workflow_dispatch input as name=value; supports {pr}, {head}, and {lane}",
    )
    parser.add_argument(
        "--repository-dispatch-event",
        default="",
        help=(
            "optional repository_dispatch event_type to send with "
            "{pr_number, head_sha} when the lane is left pending needs-* "
            "on an open same-repo PR targeting the default branch"
        ),
    )
    args = parser.parse_args(argv)

    config = load_lane_config(args.lane)
    tokens = config.github_tokens_from_env()
    if not args.dry_run and not tokens:
        token_names = " or ".join(config.token_env_vars)
        print(f"error: {token_names} is required", file=sys.stderr)
        return 1

    event = load_json(Path(args.event_path)) if args.event_path else {}
    repo = args.repo or str((event.get("repository") or {}).get("full_name") or "")
    if not repo:
        print("error: --repo or GITHUB_REPOSITORY is required", file=sys.stderr)
        return 1

    event_issue_number, event_head_sha, event_labels = _event_pr_context(event)
    issue_number = args.pr or event_issue_number
    current_head_sha = args.head_sha or event_head_sha or ""
    labels = event_labels
    pull_request: dict[str, Any] = {}
    exclusion_config, lineage_authorities, policy_error = _load_clear_stale_policy()
    if policy_error:
        print(f"warning: {policy_error}; failing closed", file=sys.stderr)
    commit_messages: tuple[str, ...] = ()
    commit_inspection_error: Optional[str] = None
    lineage_history_incomplete = False
    if not args.dry_run:
        if not issue_number:
            print("error: --pr or pull_request event is required", file=sys.stderr)
            return 1
        pull_request = fetch_pull_request(repo, issue_number, tokens=tokens)
        current_head_sha = str((pull_request.get("head") or {}).get("sha") or current_head_sha)
        labels = fetch_issue_labels(repo, issue_number, tokens=tokens)
        try:
            comments = fetch_issue_comments(
                repo,
                issue_number,
                tokens=tokens,
                page_cap=args.page_cap,
            )
        except (IssueCommentPaginationLimitExceeded, CommentHistoryError) as exc:
            # Conservative for merge-authority lanes: if we cannot inspect enough
            # comments to prove a terminal label is current or verify lineage,
            # clear stale labels conservatively and suppress reviewer dispatch.
            print(f"warning: {exc}; using conservative stale cleanup without dispatch", file=sys.stderr)
            comments = []
            lineage_history_incomplete = True
        lane_labels = {config.done_label, config.blocked_label, config.needs_label, _dispatch_pending_label(config)}
        if not policy_error and not lineage_history_incomplete and lane_labels.intersection(labels):
            try:
                commit_messages = fetch_pr_commit_messages(repo, issue_number, pr_payload=pull_request, tokens=tokens)
            except (_lib.lineage_core.ContractError, RuntimeError, ValueError, OSError) as exc:
                commit_inspection_error = str(exc)
                print(f"warning: {exc}; commit trailer verification failed", file=sys.stderr)
    else:
        pull_request = dict(event.get("pull_request") or {})
        comments = list((event.get("comments") or []))
        commit_messages = tuple(item for item in (event.get("commit_messages") or ()) if isinstance(item, str))

    if not issue_number or not current_head_sha:
        print("error: PR number and head SHA are required", file=sys.stderr)
        return 1

    pr_author = str(((pull_request.get("user") or {}).get("login")) or "")
    pr_branch = str(((pull_request.get("head") or {}).get("ref")) or "")
    pr_body = str(pull_request.get("body") or "")

    result = resolve_stale_clear_decision(
        issue_number=issue_number, current_head_sha=current_head_sha, labels=labels, comments=comments, config=config,
        repo=repo, pr_author=pr_author, pr_branch=pr_branch, pr_body=pr_body, commit_messages=commit_messages,
        author_exclusion_config=exclusion_config, lineage_authorities=lineage_authorities,
        commit_inspection_error=commit_inspection_error, policy_error=policy_error,
        lineage_history_incomplete=lineage_history_incomplete,
        direct_workflow_dispatch=bool(args.dispatch_workflow),
    )
    if result.human_author_in_bot_authors:
        print(
            _format_human_author_in_bot_authors_warning(
                config=config,
                pr_author=pr_author,
                repo=repo,
                lineage_reason=result.author_exclusion_reason,
            ),
            file=sys.stderr,
        )

    dispatch_requested = False
    should_workflow_dispatch = (
        bool(args.dispatch_workflow)
        and not args.dry_run
        and not result.dispatch_blocked
        and (result.requeue_added or result.dispatch_recovery)
    )
    if (
        should_workflow_dispatch
        and result.dispatch_recovery
        and result.decision is not None
        and not result.decision.add_label
    ):
        dispatch_ref = args.dispatch_ref or _default_dispatch_ref(event)
        dispatch_inputs = _parse_dispatch_inputs(
            args.dispatch_input,
            issue_number=issue_number,
            head_sha=current_head_sha,
            lane=config.name,
        )
        dispatch_workflow(
            repo,
            args.dispatch_workflow,
            ref=dispatch_ref,
            inputs=dispatch_inputs,
            tokens=tokens,
        )
        dispatch_requested = True
        _apply_clear_decision(repo, result.decision, tokens=tokens, extra_add_labels=result.extra_add_labels)
    elif result.decision is not None and not args.dry_run:
        _apply_clear_decision(repo, result.decision, tokens=tokens, extra_add_labels=result.extra_add_labels)
        if should_workflow_dispatch:
            dispatch_ref = args.dispatch_ref or _default_dispatch_ref(event)
            dispatch_inputs = _parse_dispatch_inputs(
                args.dispatch_input,
                issue_number=issue_number,
                head_sha=current_head_sha,
                lane=config.name,
            )
            dispatch_workflow(
                repo,
                args.dispatch_workflow,
                ref=dispatch_ref,
                inputs=dispatch_inputs,
                tokens=tokens,
            )
            dispatch_requested = True
            for label in result.post_dispatch_remove_labels:
                github_request_with_fallback(
                    "DELETE",
                    f"/repos/{repo}/issues/{issue_number}/labels/{quote(label, safe='')}",
                    tokens=tokens,
                    allow_missing=True,
                )

    should_repo_dispatch = (
        bool(args.repository_dispatch_event)
        and not args.dispatch_workflow
        and not args.dry_run
        and not result.dispatch_blocked
        and _lane_is_pending_needs_audit(
            labels=labels,
            decision=result.decision,
            config=config,
        )
        and (
            result.requeue_added
            or args.repository_dispatch_event != "code-mower-local-review"
            or not _local_audit_request_covered_event(event, needs_label=config.needs_label)
        )
    )
    if should_repo_dispatch:
        is_open = str(pull_request.get("state") or "open").lower() == "open"
        head_repo = str(
            (((pull_request.get("head") or {}).get("repo") or {}).get("full_name")) or ""
        )
        base_ref = str(((pull_request.get("base") or {}).get("ref")) or "")
        default_branch = str(
            (((pull_request.get("base") or {}).get("repo") or {}).get("default_branch"))
            or ((event.get("repository") or {}).get("default_branch"))
            or ""
        )
        same_repo = bool(head_repo) and head_repo.lower() == repo.lower()
        targets_default = (
            bool(base_ref) and bool(default_branch) and base_ref == default_branch
        )
        if is_open and same_repo and targets_default:
            dispatch_repository_event(
                repo,
                args.repository_dispatch_event,
                client_payload={
                    "pr_number": issue_number,
                    "head_sha": current_head_sha,
                    "lane": config.name,
                },
                tokens=tokens,
            )
            dispatch_requested = True

    output = {
        "lane": config.name,
        "repo": repo,
        "pr": issue_number,
        "head_sha": current_head_sha,
        "reason": result.reason,
        "decision": result.decision.__dict__ if result.decision else None,
        "requeue_added": result.requeue_added,
        "dispatch_requested": dispatch_requested,
        "author_excluded": result.author_excluded,
        "author_exclusion_reason": result.author_exclusion_reason,
        "human_author_in_bot_authors": result.human_author_in_bot_authors,
        "commit_inspection_error": result.commit_inspection_error,
        "policy_error": result.policy_error,
        "lineage_history_incomplete": result.lineage_history_incomplete,
        "dispatch_recovery": result.dispatch_recovery,
        "trusted_terminal": {
            "status": result.trusted_terminal_status,
            "reviewed_sha": result.trusted_terminal_sha,
            "author": result.trusted_terminal_author,
            "head_bound": bool(result.trusted_terminal_sha),
        },
    }
    if args.json or args.dry_run:
        print(json.dumps(output, indent=2, sort_keys=True))
    elif result.decision:
        action_text = f"add {result.decision.add_label}; " if result.decision.add_label else ""
        print(
            f"applied: {action_text}remove {', '.join(result.decision.remove_labels)} "
            f"on {repo}#{issue_number} ({result.reason})"
        )
    else:
        print(f"skip: {result.reason}")
    return 1 if (result.commit_inspection_error or result.policy_error) else 0


if __name__ == "__main__":
    raise SystemExit(main())
