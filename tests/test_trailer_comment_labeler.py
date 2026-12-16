from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from code_mower import decisions, trailer_comment_labeler
from code_mower.audit_labeler_lib import GitHubToken, IssueCommentPaginationLimitExceeded
from code_mower.lane_configs import load_lane_config
from code_mower.provider_runners import bind_actions_run_comment_id
from code_mower.trailer_comment_labeler import resolve_label_decision


HEAD_SHA = "abcdef0123456789abcdef0123456789abcdef01"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _event(author: str, body: str, *, action: str = "created", comment_id: int = 9001) -> dict:
    return {
        "action": action,
        "issue": {"number": 42, "pull_request": {}},
        "comment": {"id": comment_id, "user": {"login": author}, "body": body},
    }


def _bound_actions_body(body: str, *, comment_id: int = 9001) -> str:
    return bind_actions_run_comment_id(body, comment_id)


def _decision_marker(*, lane: str, title: str, file_path: str) -> str:
    return decisions.render_decision_marker(
        decisions.DecisionRecord(
            id="ADR-007",
            scope="finding",
            resolves="",
            by="owner",
            finding_id=decisions.stable_finding_id(lane, title, file_path),
            ref="ADR-007",
        )
    )


def _findings_marker(*, lane: str, title: str, file_path: str, line: int = 12) -> str:
    return decisions.render_audit_findings_marker(
        lane=lane,
        findings=[
            {
                "severity": "P2",
                "title": title,
                "file": file_path,
                "line": line,
            }
        ],
        complete=True,
    )


def test_main_skips_when_comment_history_exceeds_page_cap(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    body = (
        "Codex Audit - PASS\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(_event("codex-audit-bot", body)), encoding="utf-8")
    applied = []

    def raise_page_cap(*_args, **_kwargs):
        raise IssueCommentPaginationLimitExceeded("too many comments")

    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(
        trailer_comment_labeler,
        "fetch_pull_request",
        lambda *_args, **_kwargs: {"head": {"sha": HEAD_SHA}},
    )
    monkeypatch.setattr(trailer_comment_labeler, "fetch_issue_comments", raise_page_cap)
    monkeypatch.setattr(
        trailer_comment_labeler,
        "apply_label_decision",
        lambda repo, decision, **_kwargs: applied.append((repo, decision)),
    )

    assert trailer_comment_labeler.main(["--lane", "codex"]) == 0

    captured = capsys.readouterr()
    assert "latest verdict cannot be established" in captured.err
    assert "comment history pagination cap exceeded" in captured.out
    assert applied == []


def test_labeler_ignores_older_current_head_verdict_when_newer_exists(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    older_pass = (
        "Codex Audit - PASS\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )
    newer_block = (
        "Codex Audit - BLOCKED\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
    )

    decision, reason = resolve_label_decision(
        _event("codex-audit-bot", older_pass, comment_id=1001),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[
            {
                "id": 1001,
                "created_at": "2026-08-18T02:52:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": older_pass,
            },
            {
                "id": 1002,
                "created_at": "2026-08-18T03:01:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": newer_block,
            },
        ],
    )

    assert decision is None
    assert reason == "newer current-head audit verdict already exists"


def test_labeler_counts_event_comment_when_history_omits_it(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    older_block = (
        "Codex Audit - BLOCKED\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
    )
    newer_pass = (
        "Codex Audit - PASS\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )
    event = _event("codex-audit-bot", newer_pass, comment_id=1002)
    event["comment"]["created_at"] = "2026-08-18T03:01:00Z"

    decision, reason = resolve_label_decision(
        event,
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[
            {
                "id": 1001,
                "created_at": "2026-08-18T02:52:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": older_block,
            },
        ],
    )

    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"


def test_labeler_later_blocked_demotes_earlier_done(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    older_pass = (
        "Codex Audit - PASS\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )
    newer_block = (
        "Codex Audit - BLOCKED\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
    )

    decision, reason = resolve_label_decision(
        _event("codex-audit-bot", newer_block, comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[
            {
                "id": 1001,
                "created_at": "2026-08-18T02:52:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": older_pass,
            },
            {
                "id": 1002,
                "created_at": "2026-08-18T03:01:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": newer_block,
            },
        ],
    )

    assert decision is not None
    assert reason == "label blocked"
    assert decision.add_label == "codex-audit-blocked"
    assert decision.remove_labels == ("needs-codex-audit", "codex-audit-done")


def test_labeler_counts_decision_covered_p2_as_codex_done(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    transcript = json.loads(
        (FIXTURES / "sample_app_311_decision_transcript.json").read_text(
            encoding="utf-8"
        )
    )
    audit_comment = transcript[-1]

    decision, reason = resolve_label_decision(
        _event(
            "codex-audit-bot",
            audit_comment["body"],
            comment_id=int(audit_comment["id"]),
        ),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=transcript,
        decision_authorities=("owner",),
    )

    assert decision is not None
    assert reason == "label done"
    assert decision.add_label == "codex-audit-done"
    assert decision.remove_labels == ("needs-codex-audit", "codex-audit-blocked")


def test_labeler_does_not_promote_codex_free_text_findings(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    title = "HOST_DISPLAY_NAME class-B finding repeats"
    audit_body = (
        "Codex Audit - BLOCKED\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "Findings:\n\n"
        f"- [P2] {title} -- `src/display.py:12`\n"
        "  ADR-007 already accepted this topic.\n\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
    )
    decision_body = _decision_marker(
        lane="codex",
        title=title,
        file_path="src/display.py",
    )

    decision, reason = resolve_label_decision(
        _event("codex-audit-bot", audit_body),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[
            {"id": 1, "body": decision_body, "user": {"login": "owner"}},
            {"id": 2, "body": audit_body, "user": {"login": "codex-audit-bot"}},
        ],
        decision_authorities=("owner",),
    )

    assert decision is not None
    assert reason == "label blocked"
    assert decision.add_label == "codex-audit-blocked"


def test_labeler_does_not_promote_unopted_lane_structured_findings(monkeypatch) -> None:
    monkeypatch.delenv("DEVIN_BOT_AUTHORS", raising=False)
    config = load_lane_config("devin")
    title = "HOST_DISPLAY_NAME class-B finding repeats"
    audit_body = (
        "Devin Audit - BLOCKED\n"
        f"Head SHA: `{HEAD_SHA}`\n"
        "Findings:\n\n"
        + _findings_marker(
            lane="devin",
            title=title,
            file_path="src/display.py",
        )
        + "\n\n"
        f"- [P2] {title} -- `src/display.py:12`\n"
        "  ADR-007 already accepted this topic.\n\n"
        "<!-- DEVIN_AUDIT_STATE: devin-audit-blocked -->"
    )
    decision_body = _decision_marker(
        lane="devin",
        title=title,
        file_path="src/display.py",
    )

    decision, reason = resolve_label_decision(
        _event("devin-ai-integration", audit_body),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[
            {"id": 1, "body": decision_body, "user": {"login": "owner"}},
            {"id": 2, "body": audit_body, "user": {"login": "devin-ai-integration"}},
        ],
        decision_authorities=("owner",),
    )

    assert decision is not None
    assert reason == "label blocked"
    assert decision.add_label == "devin-audit-blocked"


def test_configured_shared_author_requires_matching_lane_trailer(monkeypatch) -> None:
    monkeypatch.setenv("CODEX_BOT_AUTHORS", "operator")
    config = load_lane_config("codex")
    body = (
        "Codex Audit - PASS\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )

    decision, reason = resolve_label_decision(
        _event("operator", body),
        current_head_sha=HEAD_SHA,
        config=config,
    )

    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"


def test_configured_shared_author_without_lane_trailer_is_ignored(monkeypatch) -> None:
    monkeypatch.setenv("CODEX_BOT_AUTHORS", "operator")
    config = load_lane_config("codex")
    body = f"Codex Audit - PASS\nHead SHA: {HEAD_SHA}\n"

    decision, reason = resolve_label_decision(
        _event("operator", body),
        current_head_sha=HEAD_SHA,
        config=config,
    )

    assert decision is None
    assert "missing matching CODEX_AUDIT_STATE trailer" in reason


def test_default_lane_bot_keeps_legacy_prose_fallback(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = f"Codex Audit - PASS\nHead SHA: {HEAD_SHA}\n"

    decision, reason = resolve_label_decision(
        _event("codex-audit-bot", body),
        current_head_sha=HEAD_SHA,
        config=config,
    )

    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"


def test_github_actions_bot_requires_run_attestation(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = (
        "Codex Audit - PASS\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", body),
        current_head_sha=HEAD_SHA,
        config=config,
    )

    assert decision is None
    assert reason == "github-actions[bot] audit comment is not run-attested"


def test_github_actions_bot_accepts_empty_run_prs_with_commit_fallback(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = _bound_actions_body(
        "Codex Audit - PASS\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", body),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [],
        },
        commit_pull_requests_lookup=lambda _head_sha: [
            {"number": 42, "head": {"sha": HEAD_SHA}},
        ],
    )

    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"


def test_github_actions_bot_rejects_replayed_run_marker(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = _bound_actions_body(
        "Codex Audit - PASS\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
        comment_id=1111,
    )

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", body, action="edited", comment_id=2222),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [],
        },
        commit_pull_requests_lookup=lambda _head_sha: [
            {"number": 42, "head": {"sha": HEAD_SHA}},
        ],
    )

    assert decision is None
    assert reason == "github-actions[bot] audit comment is not run-attested"


def test_github_actions_bot_rejects_edited_body_with_stale_digest(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = _bound_actions_body(
        "Codex Audit - BLOCKED\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
    ).replace("codex-audit-blocked", "codex-audit-done")

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", body, action="edited", comment_id=9001),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [],
        },
        commit_pull_requests_lookup=lambda _head_sha: [
            {"number": 42, "head": {"sha": HEAD_SHA}},
        ],
    )

    assert decision is None
    assert reason == "github-actions[bot] audit comment is not run-attested"


def test_github_actions_bot_rejects_empty_run_prs_without_commit_match(monkeypatch) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    body = _bound_actions_body(
        "Codex Audit - PASS\n"
        f"Head SHA: {HEAD_SHA}\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
    )

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", body),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [],
        },
        commit_pull_requests_lookup=lambda _head_sha: [
            {"number": 99, "head": {"sha": HEAD_SHA}},
        ],
    )

    assert decision is None
    assert reason == "github-actions[bot] audit comment is not run-attested"


def test_decision_comment_create_edit_remove_and_delete_reconcile_labels(monkeypatch) -> None:
    from pathlib import Path
    from code_mower import decisions as code_mower_decisions

    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    finding_id = code_mower_decisions.stable_finding_id("codex", "Sample blocker", "src/app.py")
    marker = code_mower_decisions.render_audit_findings_marker(
        lane="codex",
        findings=[
            {
                "finding_id": finding_id,
                "severity": "P2",
                "title": "Sample blocker",
                "file": "src/app.py",
                "line": 10,
            }
        ],
        complete=True,
    )
    audit_comment = {
        "id": 1001,
        "created_at": "2026-12-06T00:00:00Z",
        "user": {"login": "codex-audit-bot"},
        "body": (
            f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n{marker}\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
        ),
    }
    decision_body = code_mower_decisions.render_decision_comment(
        code_mower_decisions.DecisionRecord(
            id="OWNER-1",
            scope="finding",
            resolves="",
            finding_id=finding_id,
            by="owner",
            ref="#1133",
        ),
        note="accepted",
    )
    decision_comment = {
        "id": 1002,
        "created_at": "2026-12-06T00:01:00Z",
        "user": {"login": "repo-owner"},
        "body": decision_body,
    }

    # 1. Created decision comment present in live fetched comments resolves blocker -> done.
    decision, reason = resolve_label_decision(
        _event("repo-owner", decision_body, action="created", comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment, decision_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert "codex-audit-blocked" in decision.remove_labels
    assert reason == "label done"

    # 1b. Lowercase decision marker is also recognized (matching DECISION_MARKER_RE).
    lower_decision_body = decision_body.replace("CODE_MOWER_DECISION", "code_mower_decision")
    lower_decision_comment = {**decision_comment, "body": lower_decision_body}
    decision, reason = resolve_label_decision(
        _event("repo-owner", lower_decision_body, action="created", comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment, lower_decision_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"

    # 2. Editing a decision comment to strip the marker reverts to blocked (live fetched body).
    stripped_comment = {**decision_comment, "body": "retracted"}
    stripped_event = _event("repo-owner", "retracted", action="edited", comment_id=1002)
    stripped_event["changes"] = {"body": {"from": decision_body}}
    decision, reason = resolve_label_decision(
        stripped_event,
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment, stripped_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-blocked"
    assert "codex-audit-done" in decision.remove_labels
    assert reason == "label blocked"

    # 3. Deleting the decision comment reverts to blocked even if stale snapshot still includes it.
    decision, reason = resolve_label_decision(
        _event("repo-owner", decision_body, action="deleted", comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment, decision_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-blocked"
    assert "codex-audit-done" in decision.remove_labels
    assert reason == "label blocked"

    # 4. Delayed created/edited webhook must not resurrect a deleted decision absent from live comments.
    decision, reason = resolve_label_decision(
        _event("repo-owner", decision_body, action="created", comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-blocked"
    assert reason == "label blocked"

    # 5. Newer current-head (or SHA-less) audit requeue ('needs') is preserved, while
    #    stale non-current-head comments posted after a valid current-head verdict are
    #    ignored just like in the normal label-update path.
    for requeue_body in (
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
        "HEAD_CHANGED_DURING_REVIEW: reviewed stale head\n"
        "<!-- CODEX_AUDIT_STATE: needs-codex-audit -->",
        "## Codex audit\n"
        "HEAD_CHANGED_DURING_REVIEW: reviewed stale head\n"
        "<!-- CODEX_AUDIT_STATE: needs-codex-audit -->",
    ):
        requeue_comment = {
            "id": 1004,
            "created_at": "2026-12-06T00:02:00Z",
            "user": {"login": "codex-audit-bot"},
            "body": requeue_body,
        }
        decision, reason = resolve_label_decision(
            _event("repo-owner", decision_body, action="created", comment_id=1002),
            current_head_sha=HEAD_SHA,
            config=config,
            issue_comments=[audit_comment, decision_comment, requeue_comment],
            decision_authorities=("repo-owner",),
        )
        assert decision is None
        assert "requeue" in reason

    for stale_body in (
        "## Codex audit\nHead SHA: `1111111111111111111111111111111111111111`\n"
        "HEAD_CHANGED_DURING_REVIEW: reviewed stale head\n"
        "<!-- CODEX_AUDIT_STATE: needs-codex-audit -->",
        "## Codex audit\nHead SHA: `1111111111111111111111111111111111111111`\n"
        "Codex Audit: PASS\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
    ):
        stale_comment = {
            "id": 1004,
            "created_at": "2026-12-06T00:02:00Z",
            "user": {"login": "codex-audit-bot"},
            "body": stale_body,
        }
        decision, reason = resolve_label_decision(
            _event("repo-owner", decision_body, action="created", comment_id=1002),
            current_head_sha=HEAD_SHA,
            config=config,
            issue_comments=[audit_comment, decision_comment, stale_comment],
            decision_authorities=("repo-owner",),
        )
        assert decision is not None
        assert decision.add_label == "codex-audit-done"
        assert "codex-audit-blocked" in decision.remove_labels
        assert reason == "label done"

    # 5b. Stale-head workflow-bot audit result posted after a valid current-head verdict
    #     is skipped without attestation so decision reconciliation resolves the blocker,
    #     and without a current-head verdict reconciliation still skips cleanly.
    from code_mower import trailer_comment_labeler as labeler_mod

    monkeypatch.setenv("CODEX_BOT_AUTHORS", "github-actions[bot]")
    bot_config = load_lane_config("codex")
    stale_bot_sha = "2222222222222222222222222222222222222222"
    stale_bot_comment = {
        "id": 1006,
        "created_at": "2026-12-06T00:02:30Z",
        "user": {"login": "github-actions[bot]"},
        "body": (
            f"## Codex audit\nHead SHA: `{stale_bot_sha}`\n"
            "Codex Audit: PASS\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-done -->"
        ),
    }
    attested_heads: list[str] = []

    def _fake_attested(**kwargs):
        attested_heads.append(str(kwargs.get("head_sha") or ""))
        return kwargs.get("head_sha") == stale_bot_sha

    with mock.patch.object(labeler_mod, "github_actions_comment_attested", side_effect=_fake_attested):
        decision, reason = labeler_mod.resolve_label_decision(
            _event("repo-owner", decision_body, action="created", comment_id=1002),
            current_head_sha=HEAD_SHA,
            config=bot_config,
            issue_comments=[audit_comment, decision_comment, stale_bot_comment],
            decision_authorities=("repo-owner",),
        )
    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"
    assert attested_heads == []

    with mock.patch.object(labeler_mod, "github_actions_comment_attested", side_effect=_fake_attested):
        decision, reason = labeler_mod.resolve_label_decision(
            _event("repo-owner", decision_body, action="created", comment_id=1002),
            current_head_sha=HEAD_SHA,
            config=bot_config,
            issue_comments=[decision_comment, stale_bot_comment],
            decision_authorities=("repo-owner",),
        )
    assert decision is None
    assert "no current-head terminal audit comment" in reason
    assert attested_heads == []
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)

    # 5c. Explicitly pending needs-audit label on unchanged head is preserved.
    decision, reason = resolve_label_decision(
        _event("repo-owner", decision_body, action="created", comment_id=1002),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment, decision_comment],
        decision_authorities=("repo-owner",),
        current_labels=("needs-codex-audit",),
    )
    assert decision is None
    assert "pending audit request" in reason

    # 5c. Legacy (trailerless) audit comment by a default audit author that discusses
    #     CODE_MOWER_DECISION keeps normal audit-result classification.
    legacy_audit_body = (
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
        "Verified CODE_MOWER_DECISION handling.\n"
        "Codex Audit: PASS"
    )
    legacy_event = _event("codex-audit-bot", legacy_audit_body, action="created", comment_id=1005)
    legacy_event["comment"]["created_at"] = "2026-12-06T00:03:00Z"
    decision, reason = resolve_label_decision(
        legacy_event,
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"

    # 5d. Bounded snapshot retry catches lagging GitHub comment history on decision events
    #     without resurrecting comments that remain absent across all attempts.
    from code_mower import trailer_comment_labeler as labeler_mod

    created_event = _event("repo-owner", decision_body, action="created", comment_id=1002)
    created_event["comment"]["updated_at"] = "2026-12-06T00:01:00Z"
    snapshots = [
        [audit_comment],
        [audit_comment, {**decision_comment, "updated_at": "2026-12-06T00:01:00Z"}],
    ]
    with mock.patch.object(labeler_mod, "fetch_issue_comments", side_effect=snapshots) as fetch_mock:
        fetched = labeler_mod._fetch_issue_comments_for_event(
            "owner/repo",
            42,
            event=created_event,
            config=config,
            tokens=(),
            page_cap=5,
            attempts=3,
            delay_seconds=0,
        )
    assert fetch_mock.call_count == 2
    assert any(c.get("id") == 1002 for c in fetched)

    # 5d2. On created event, missing comment after retries distinguishes live lagging
    #      comment (raises StaleDecisionSnapshotError) from genuinely deleted comment.
    with mock.patch.object(labeler_mod, "fetch_issue_comments", return_value=[audit_comment]), \
            mock.patch.object(labeler_mod, "_comment_exists", return_value=True):
        try:
            labeler_mod._fetch_issue_comments_for_event(
                "owner/repo",
                42,
                event=created_event,
                config=config,
                tokens=(),
                page_cap=5,
                attempts=2,
                delay_seconds=0,
            )
        except labeler_mod.StaleDecisionSnapshotError as exc:
            assert "missing live decision comment" in str(exc)
        else:  # pragma: no cover - assertion guard
            raise AssertionError("expected StaleDecisionSnapshotError on lagging created snapshot")

    with mock.patch.object(labeler_mod, "fetch_issue_comments", return_value=[audit_comment]), \
            mock.patch.object(labeler_mod, "_comment_exists", return_value=False):
        fetched_deleted = labeler_mod._fetch_issue_comments_for_event(
            "owner/repo",
            42,
            event=created_event,
            config=config,
            tokens=(),
            page_cap=5,
            attempts=2,
            delay_seconds=0,
        )
    assert fetched_deleted == [audit_comment]

    # 5e. Edited decision event fails closed if fetched revision stays older or has
    #     mismatched body at the same second after retries.
    for event_ts in ("2026-12-06T00:05:00Z", "2026-12-06T00:01:00Z"):
        edited_event = _event("repo-owner", "retracted", action="edited", comment_id=1002)
        edited_event["changes"] = {"body": {"from": decision_body}}
        edited_event["comment"]["updated_at"] = event_ts
        stale_snapshot = [audit_comment, {**decision_comment, "updated_at": "2026-12-06T00:01:00Z"}]
        with mock.patch.object(labeler_mod, "fetch_issue_comments", return_value=stale_snapshot):
            try:
                labeler_mod._fetch_issue_comments_for_event(
                    "owner/repo",
                    42,
                    event=edited_event,
                    config=config,
                    tokens=(),
                    page_cap=5,
                    attempts=2,
                    delay_seconds=0,
                )
            except labeler_mod.StaleDecisionSnapshotError as exc:
                assert "older than edited decision event" in str(exc)
            else:  # pragma: no cover - assertion guard
                raise AssertionError("expected StaleDecisionSnapshotError on stale edited snapshot")

    # 6. Non-authority decision comment is ignored.
    decision, reason = resolve_label_decision(
        _event("random-user", decision_body, action="created", comment_id=1003),
        current_head_sha=HEAD_SHA,
        config=config,
        issue_comments=[audit_comment],
        decision_authorities=("repo-owner",),
    )
    assert decision is None
    assert "non-authority" in reason

    # 6. Gate and labeler workflow templates trigger on CODE_MOWER_DECISION create/edit/delete
    #    and honor configured decision authorities in addition to OWNER/MEMBER/COLLABORATOR.
    root = Path(__file__).resolve().parents[1]
    for rel_path in (
        "src/code_mower/templates/workflows/code-mower-gate.yml.j2",
        ".github/workflows/code-mower-gate.yml",
        "src/code_mower/templates/workflows/trailer-comment-labeler.yml.j2",
        ".github/workflows/claude-audit-labeler.yml",
        ".github/workflows/codex-audit-labeler.yml",
    ):
        text = (root / rel_path).read_text(encoding="utf-8")
        assert "types: [created, edited, deleted]" in text, rel_path
        assert "contains(github.event.comment.body, 'CODE_MOWER_DECISION')" in text, rel_path
        assert "contains(github.event.changes.body.from || '', 'CODE_MOWER_DECISION')" in text, rel_path
        assert "vars.CODE_MOWER_DECISION_AUTHORITIES" in text, rel_path


def test_resolve_label_decision_caches_lookups_and_skips_stale_bot_comments(monkeypatch) -> None:
    from code_mower.audit_labeler_lib import GitHubActionsAttestationCache, fetch_actions_run_jobs
    from unittest import mock

    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    stale_sha = "1" * 40
    stale_codex = {
        "id": 9000,
        "created_at": "2026-12-06T00:00:00Z",
        "updated_at": "2026-12-06T00:00:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": _bound_actions_body(
            f"## Codex audit\nHead SHA: `{stale_sha}`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=10001 -->\n"
            "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n",
            comment_id=9000,
        ),
    }
    other_lane = {
        "id": 9001,
        "created_at": "2026-12-06T00:01:00Z",
        "updated_at": "2026-12-06T00:01:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": _bound_actions_body(
            f"## Claude audit\nHead SHA: `{HEAD_SHA}`\n"
            "<!-- CODE_MOWER_AUDIT_RUN: run_id=10002 -->\n"
            "<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n",
            comment_id=9001,
        ),
    }
    current_codex_body = _bound_actions_body(
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=10003 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
        comment_id=9002,
    )
    current_codex = {
        "id": 9002,
        "created_at": "2026-12-06T00:02:00Z",
        "updated_at": "2026-12-06T00:02:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": current_codex_body,
    }
    run_calls: list[str] = []

    def _run_lookup(run_id: str) -> dict[str, object]:
        run_calls.append(run_id)
        return {
            "id": int(run_id),
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [{"number": 42, "head": {"sha": HEAD_SHA}}],
        }

    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", current_codex_body, comment_id=9002),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=_run_lookup,
        issue_comments=[stale_codex, other_lane, current_codex],
    )
    assert decision is not None
    assert decision.add_label == "codex-audit-done"
    assert reason == "label done"
    # Stale codex (10001) and other lane claude (10002) are never queried, and
    # current codex (10003) is cached across both event check and latest-comment check.
    assert run_calls == ["10003"]

    # Verify GitHubActionsAttestationCache caches all lookup types and returns copies.
    counts = {"run": 0, "jobs": 0, "pulls": 0, "repo": 0}
    cache = GitHubActionsAttestationCache(
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        actions_run_lookup=lambda rid: (counts.__setitem__("run", counts["run"] + 1) or {"id": rid}),
        jobs_lookup=lambda rid: (counts.__setitem__("jobs", counts["jobs"] + 1) or [{"run_id": rid}]),
        commit_pull_requests_lookup=lambda sha: (
            counts.__setitem__("pulls", counts["pulls"] + 1) or [{"number": 42, "head": {"sha": sha}}]
        ),
        repository_lookup=lambda: (counts.__setitem__("repo", counts["repo"] + 1) or {"id": 1}),
    )
    r1 = cache.actions_run("555")
    r1["mutated"] = True
    assert "mutated" not in cache.actions_run("555")
    assert cache.jobs("555") == [{"run_id": "555"}]
    assert cache.jobs("555") == [{"run_id": "555"}]
    assert cache.commit_pull_requests(HEAD_SHA) == [{"number": 42, "head": {"sha": HEAD_SHA}}]
    assert cache.commit_pull_requests(HEAD_SHA) == [{"number": 42, "head": {"sha": HEAD_SHA}}]
    assert cache.repository() == {"id": 1}
    assert cache.repository() == {"id": 1}
    assert counts == {"run": 1, "jobs": 1, "pulls": 1, "repo": 1}

    # Verify fetch_actions_run_jobs fails closed when total_count exceeds 100.
    with mock.patch(
        "code_mower.audit_labeler_lib.github_request_with_fallback",
        return_value={"total_count": 101, "jobs": []},
    ):
        try:
            fetch_actions_run_jobs("owner/repo", "555", tokens=(GitHubToken("TEST_TOKEN", "token"),))
        except RuntimeError as exc:
            assert "exceeded limit" in str(exc)
        else:  # pragma: no cover - assertion guard
            raise AssertionError("expected RuntimeError when jobs total_count > 100")


def test_github_actions_bot_stale_event_comment_attests_reviewed_sha_and_requeues(
    monkeypatch,
) -> None:
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)
    config = load_lane_config("codex")
    reviewed_sha = "1" * 40
    stale_body = _bound_actions_body(
        f"## Codex audit\nHead SHA: `{reviewed_sha}`\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12345 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
        comment_id=9001,
    )

    # Legitimately run-attested stale/head-changed event comment reaches the requeue branch
    # (and can never set done/blocked for the moved head).
    decision, reason = resolve_label_decision(
        _event("github-actions[bot]", stale_body, comment_id=9001),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": reviewed_sha,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [{"number": 42, "head": {"sha": reviewed_sha}}],
        },
    )
    assert decision is not None
    assert decision.add_label == "needs-codex-audit"
    assert decision.remove_labels == ("codex-audit-done", "codex-audit-blocked")
    assert decision.reviewed_sha == reviewed_sha
    assert reason == "label needs audit"

    # Unattested stale event comment (run tied to another head/PR) still fails closed.
    rejected, rejected_reason = resolve_label_decision(
        _event("github-actions[bot]", stale_body, comment_id=9001),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda _run_id: {
            "event": "pull_request_target",
            "head_sha": "9" * 40,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [{"number": 42, "head": {"sha": "9" * 40}}],
        },
    )
    assert rejected is None
    assert rejected_reason == "github-actions[bot] audit comment is not run-attested"

    # Delayed stale event comment must NOT clobber an existing current-head verdict.
    current_body = _bound_actions_body(
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=12346 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
        comment_id=9002,
    )
    current_comment = {
        "id": 9002,
        "created_at": "2026-12-06T00:01:00Z",
        "updated_at": "2026-12-06T00:01:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": current_body,
    }
    preserved, preserved_reason = resolve_label_decision(
        _event("github-actions[bot]", stale_body, comment_id=9001),
        current_head_sha=HEAD_SHA,
        config=config,
        repo="owner/repo",
        tokens=(GitHubToken("TEST_TOKEN", "token"),),
        github_actions_workflows=(".github/workflows/local-cli-audit.yml",),
        actions_run_lookup=lambda run_id: {
            "event": "pull_request_target",
            "head_sha": reviewed_sha if run_id == "12345" else HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [
                {"number": 42, "head": {"sha": reviewed_sha if run_id == "12345" else HEAD_SHA}}
            ],
        },
        issue_comments=[current_comment],
    )
    assert preserved is None
    assert preserved_reason == "newer current-head audit verdict already exists"


def test_main_uses_fresh_attestation_cache_during_final_reconciliation(monkeypatch, tmp_path) -> None:
    import json
    from unittest import mock

    from code_mower import decisions as code_mower_decisions
    from code_mower import trailer_comment_labeler as labeler_mod

    finding_id = code_mower_decisions.stable_finding_id("codex", "Sample blocker", "src/app.py")
    marker = code_mower_decisions.render_audit_findings_marker(
        lane="codex",
        findings=[
            {
                "finding_id": finding_id,
                "severity": "P2",
                "summary": "Sample blocker",
                "path": "src/app.py",
                "line": 10,
            }
        ],
        complete=True,
    )
    older_pass_body = _bound_actions_body(
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=20001 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n",
        comment_id=1001,
    )
    decision_body = (
        f"<!-- CODE_MOWER_DECISION: finding={finding_id} status=waived "
        "reason=\"accepted\" -->"
    )
    older_pass_comment = {
        "id": 1001,
        "created_at": "2026-12-06T00:00:00Z",
        "updated_at": "2026-12-06T00:00:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": older_pass_body,
    }
    decision_comment = {
        "id": 1002,
        "created_at": "2026-12-06T00:01:00Z",
        "updated_at": "2026-12-06T00:01:00Z",
        "user": {"login": "repo-owner"},
        "body": decision_body,
    }
    newer_blocked_body = _bound_actions_body(
        f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n{marker}\n"
        "<!-- CODE_MOWER_AUDIT_RUN: run_id=20002 -->\n"
        "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n",
        comment_id=1003,
    )
    newer_blocked_comment = {
        "id": 1003,
        "created_at": "2026-12-06T00:02:00Z",
        "updated_at": "2026-12-06T00:02:00Z",
        "user": {"login": "github-actions[bot]"},
        "body": newer_blocked_body,
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(
        json.dumps(_event("repo-owner", decision_body, action="created", comment_id=1002)),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event_path))
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("CODE_MOWER_DECISION_AUTHORITIES", "repo-owner")
    monkeypatch.setenv(
        "CODE_MOWER_GITHUB_ACTIONS_WORKFLOWS", ".github/workflows/local-cli-audit.yml"
    )
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("CODEX_BOT_AUTHORS", raising=False)

    # Initial pass: run 20002 is not yet trusted (simulating an in-progress publication run),
    # so pass 1 resolves against older_pass_comment (20001) -> codex-audit-done.
    # Final reconciliation pass: run 20002 transitions to a valid run for newer_blocked_comment;
    # a fresh cache MUST re-fetch run 20002 and abort applying the stale codex-audit-done label.
    run_fetches: list[str] = []
    run_20002_attempts = 0

    def _fake_fetch_run(repo: str, run_id: str, *, tokens: object) -> dict[str, object]:
        nonlocal run_20002_attempts
        run_fetches.append(run_id)
        if run_id == "20002":
            run_20002_attempts += 1
            if run_20002_attempts == 1:
                return {"id": 20002, "path": ".github/workflows/other.yml"}
            return {
                "id": 20002,
                "event": "pull_request_target",
                "head_sha": HEAD_SHA,
                "path": ".github/workflows/local-cli-audit.yml",
                "pull_requests": [{"number": 42, "head": {"sha": HEAD_SHA}}],
            }
        return {
            "id": 20001,
            "event": "pull_request_target",
            "head_sha": HEAD_SHA,
            "path": ".github/workflows/local-cli-audit.yml",
            "pull_requests": [{"number": 42, "head": {"sha": HEAD_SHA}}],
        }

    pr_payload = {
        "number": 42,
        "head": {"sha": HEAD_SHA, "ref": "feat/test"},
        "base": {"repo": {"full_name": "owner/repo"}},
        "user": {"login": "human"},
        "labels": [{"name": "codex-audit-blocked"}],
    }
    fake_lineage = mock.MagicMock(reason="ok")
    applied: list[object] = []

    with (
        mock.patch.object(
            labeler_mod,
            "fetch_issue_comments",
            return_value=[older_pass_comment, decision_comment, newer_blocked_comment],
        ),
        mock.patch.object(labeler_mod, "fetch_pull_request", return_value=pr_payload),
        mock.patch.object(labeler_mod, "fetch_pr_commit_messages", return_value=()),
        mock.patch.object(labeler_mod, "lineage_from_environment", return_value=fake_lineage),
        mock.patch.object(labeler_mod.lineage_core, "admit", return_value=True),
        mock.patch.object(
            labeler_mod,
            "apply_label_decision",
            side_effect=lambda *args, **kwargs: applied.append(args),
        ),
        mock.patch(
            "code_mower.audit_labeler_lib.fetch_actions_run",
            side_effect=_fake_fetch_run,
        ),
    ):
        rc = labeler_mod.main(["--lane", "codex"])

    assert rc == 0
    # Pass 1 caches run 20002 across lineage + initial resolve_label_decision (1 fetch),
    # and the final reconciliation pass creates a fresh cache and re-fetches run 20002 (2nd fetch),
    # detecting the newer blocked verdict and aborting the stale label mutation.
    assert run_fetches.count("20002") == 2
    assert applied == []


class TestStaleDecisionReconciliation(unittest.TestCase):
    def test_decision_resolves_current_head_blocker_despite_later_stale_audit_comment(self) -> None:
        stale_sha = "1111111111111111111111111111111111111111"
        finding_id = decisions.stable_finding_id("codex", "Sample blocker", "src/app.py")
        marker = decisions.render_audit_findings_marker(
            lane="codex",
            findings=[
                {
                    "finding_id": finding_id,
                    "severity": "P2",
                    "title": "Sample blocker",
                    "file": "src/app.py",
                    "line": 10,
                }
            ],
            complete=True,
        )
        current_blocked = {
            "id": 2001,
            "created_at": "2026-12-09T00:00:00Z",
            "user": {"login": "codex-audit-bot"},
            "body": (
                f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n{marker}\n"
                "<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->"
            ),
        }
        decision_body = decisions.render_decision_comment(
            decisions.DecisionRecord(
                id="OWNER-2",
                scope="finding",
                resolves="",
                finding_id=finding_id,
                by="owner",
                ref="#1193",
            ),
            note="accepted",
        )
        decision_comment = {
            "id": 2003,
            "created_at": "2026-12-09T00:02:00Z",
            "user": {"login": "repo-owner"},
            "body": decision_body,
        }

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_BOT_AUTHORS", None)
            config = load_lane_config("codex")

            for stale_body in (
                f"## Codex audit\nHead SHA: `{stale_sha}`\n"
                "Codex Audit: PASS\n"
                "<!-- CODEX_AUDIT_STATE: codex-audit-done -->",
                f"## Codex audit\nHead SHA: `{stale_sha}`\n"
                "HEAD_CHANGED_DURING_REVIEW: reviewed stale head\n"
                "<!-- CODEX_AUDIT_STATE: needs-codex-audit -->",
            ):
                stale_comment = {
                    "id": 2002,
                    "created_at": "2026-12-09T00:01:00Z",
                    "user": {"login": "codex-audit-bot"},
                    "body": stale_body,
                }
                # Normal label-update path ignores the stale comment because a valid
                # current-head verdict already exists.
                stale_decision, stale_reason = resolve_label_decision(
                    _event("codex-audit-bot", stale_body, action="created", comment_id=2002),
                    current_head_sha=HEAD_SHA,
                    config=config,
                    issue_comments=[current_blocked, stale_comment],
                    decision_authorities=("repo-owner",),
                )
                self.assertIsNone(stale_decision)
                self.assertEqual(stale_reason, "newer current-head audit verdict already exists")

                # Decision reconciliation applies the exact same stale-verdict precedence
                # and resolves the current-head blocker instead of treating the stale
                # comment as a requeue.
                decision, reason = resolve_label_decision(
                    _event("repo-owner", decision_body, action="created", comment_id=2003),
                    current_head_sha=HEAD_SHA,
                    config=config,
                    issue_comments=[current_blocked, stale_comment, decision_comment],
                    decision_authorities=("repo-owner",),
                    current_labels=("codex-audit-blocked",),
                )
                self.assertIsNotNone(decision)
                assert decision is not None
                self.assertEqual(decision.add_label, "codex-audit-done")
                self.assertEqual(decision.remove_labels, ("needs-codex-audit", "codex-audit-blocked"))
                self.assertEqual(decision.reviewed_sha, HEAD_SHA)
                self.assertEqual(reason, "label done")

            # A genuine current-head requeue posted after the blocker still preserves needs-audit.
            current_requeue = {
                "id": 2002,
                "created_at": "2026-12-09T00:01:00Z",
                "user": {"login": "codex-audit-bot"},
                "body": (
                    f"## Codex audit\nHead SHA: `{HEAD_SHA}`\n"
                    "HEAD_CHANGED_DURING_REVIEW: reviewed stale head\n"
                    "<!-- CODEX_AUDIT_STATE: needs-codex-audit -->"
                ),
            }
            requeue_decision, requeue_reason = resolve_label_decision(
                _event("repo-owner", decision_body, action="created", comment_id=2003),
                current_head_sha=HEAD_SHA,
                config=config,
                issue_comments=[current_blocked, current_requeue, decision_comment],
                decision_authorities=("repo-owner",),
                current_labels=("codex-audit-blocked",),
            )
            self.assertIsNone(requeue_decision)
            self.assertIn("requeue", requeue_reason)

    def test_fallback_decisions_shim_fails_closed_without_vendored_decisions(self) -> None:
        import code_mower
        from types import SimpleNamespace
        from unittest import mock
        from code_mower import audit_labeler_lib

        shim = audit_labeler_lib._FallbackDecisions
        self.assertEqual((shim.decision_authorities_from_env("alice, bob"), shim.decision_authorities_from_config({"owner_surface": {"owner_login": "owner1"}, "decisions": {"authorities": ["auth1"]}}), shim.decision_authorities_from_config({"owner_surface": {"owner_login": "TODO_OWNER_LOGIN"}}), shim.collect_decision_records_from_comments([{"body": "<!-- CODE_MOWER_DECISION: id=D1 -->"}]), shim.audit_blockers_are_decision_covered("blocked", (), lane="codex")), (("alice", "bob"), ("owner1", "auth1"), (), (), False))
        self.assertIs(trailer_comment_labeler.code_mower_decisions, audit_labeler_lib.code_mower_decisions)
        stale = SimpleNamespace(collect_decision_records_from_comments=lambda comments, authorities=(): ())
        with mock.patch.dict("sys.modules", {"code_mower.decisions": stale}), mock.patch.object(code_mower, "decisions", stale, create=True):
            loaded = audit_labeler_lib._load_code_mower_decisions()
            self.assertTrue(loaded is not shim and not isinstance(loaded, SimpleNamespace) and hasattr(loaded, "collect_decision_records_from_comments"))
