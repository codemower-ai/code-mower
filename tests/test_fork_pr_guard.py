"""Fork posture for write-capable pull_request_target jobs (issue #664).

Generated review clear-stale and Code Mower gate jobs must skip fork
``pull_request_target`` events while keeping manual dispatches (and gate
``workflow_run`` events) enabled.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from code_mower import config as code_mower_config
from code_mower import init as code_mower_init
from code_mower import package_content as code_mower_package_content


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "src/code_mower/templates/code-mower.example.yml"

EXPECTED_GUARD = (
    "github.event_name != 'pull_request_target' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)
EXPECTED_GATE_GUARD = (
    f"({EXPECTED_GUARD}) && "
    "(github.event_name != 'issue_comment' || (github.event.issue.pull_request && "
    "((startsWith(github.event.comment.body, 'Code Mower context input') && "
    "contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association)) || "
    "((contains(github.event.comment.body, 'CODE_MOWER_DECISION') || "
    "contains(github.event.changes.body.from || '', 'CODE_MOWER_DECISION')) && "
    "(contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\"]'), github.event.comment.author_association) || "
    "contains(vars.CODE_MOWER_DECISION_AUTHORITIES || '', github.event.comment.user.login) || "
    "contains(',,', format(',{0},', github.event.comment.user.login)))))))"
)


def _workflow_on(workflow: dict) -> dict:
    return workflow.get("on") or workflow[True]


def _guard_allows(condition: str, *, event_name: str, repository: str,
                  head_repo: str | None, is_pr_comment=False, comment_body='', previous_body='',
                  association='OWNER', login='owner', decision_authorities_var='') -> bool:
    """Evaluate a two-branch ``A || B`` job guard against a synthetic event."""

    if condition == EXPECTED_GATE_GUARD:
        in_trusted_assoc = association in ('OWNER', 'MEMBER', 'COLLABORATOR')
        is_context_input = comment_body.startswith('Code Mower context input') and in_trusted_assoc
        is_decision = (
            ('CODE_MOWER_DECISION' in comment_body.upper() or 'CODE_MOWER_DECISION' in previous_body.upper())
            and (in_trusted_assoc or (bool(login) and login.lower() in decision_authorities_var.lower()))
        )
        return (_guard_allows(EXPECTED_GUARD, event_name=event_name, repository=repository, head_repo=head_repo)
                and (event_name != 'issue_comment' or (is_pr_comment and (is_context_input or is_decision))))

    def resolve(term: str) -> str | None:
        term = term.strip()
        if term.startswith(("'", '"')):
            return term.strip("'\"")
        context: object = {"event_name": event_name, "repository": repository,
                           "event": {"pull_request": {"head": {"repo": {"full_name": head_repo}}}}}
        node = {"github": context}
        for part in term.split("."):
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node if isinstance(node, str) else None

    branches = [branch.strip() for branch in condition.split("||")]
    results = []
    for branch in branches:
        if "!=" in branch:
            left, right = (side.strip() for side in branch.split("!=", 1))
            results.append(resolve(left) != resolve(right))
        elif "==" in branch:
            left, right = (side.strip() for side in branch.split("==", 1))
            results.append(resolve(left) == resolve(right))
        else:  # pragma: no cover - guard shape changed
            raise AssertionError(f"unsupported guard branch: {branch!r}")
    return any(results)


def _generated_workflows() -> dict[str, str]:
    cfg = code_mower_config.load_config(CONFIG_PATH)
    plan = code_mower_init.render_init_plan(
        cfg,
        package_mode=True,
        package_command="code-mower",
        builders=code_mower_init._parse_builder_lanes("codex,claude,cursor"),
    )
    texts: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        output_dir = Path(tmp) / "generated"
        code_mower_init.apply_init_plan(plan, output_dir)
        for name in (
            "codex-clear-stale.yml",
            "claude-clear-stale.yml",
            "code-mower-gate.yml",
        ):
            texts[name] = output_dir.joinpath(
                f".github/workflows/{name}").read_text(encoding="utf-8")
    return texts


class ForkPrGuardTests(unittest.TestCase):
    def test_checked_in_workflows_carry_guard(self) -> None:
        for name, job_name in (
            ("codex-clear-stale.yml", "clear-stale"),
            ("claude-clear-stale.yml", "clear-stale"),
            ("code-mower-gate.yml", "gate"),
        ):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load(
                    ROOT.joinpath(".github/workflows", name).read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    workflow["jobs"][job_name]["if"], EXPECTED_GATE_GUARD if job_name == 'gate' else EXPECTED_GUARD
                )

    def test_authored_clear_stale_template_carries_guard(self) -> None:
        template = ROOT.joinpath(
            "src/code_mower/templates/workflows/review-clear-stale.yml.j2").read_text(
                encoding="utf-8")
        self.assertIn(f"if: {EXPECTED_GUARD}", template)

    def test_authored_gate_template_carries_guard(self) -> None:
        template = ROOT.joinpath(
            "src/code_mower/templates/workflows/code-mower-gate.yml.j2").read_text(
                encoding="utf-8")
        self.assertIn(f"({EXPECTED_GUARD}) &&", template)

    def test_missing_authored_workflow_fails_closed(self) -> None:
        with mock.patch.object(
            code_mower_package_content,
            "_workflow_template_file_text",
            return_value=None,
        ):
            with self.assertRaisesRegex(FileNotFoundError, "workflow template not found"):
                code_mower_package_content._workflow_template_text(
                    "templates/workflows/review-clear-stale.yml.j2"
                )

    def test_generated_clear_stale_workflows_guard_fork_prs(self) -> None:
        texts = _generated_workflows()
        for name in ("codex-clear-stale.yml", "claude-clear-stale.yml"):
            with self.subTest(workflow=name):
                workflow = yaml.safe_load(texts[name])
                on_config = _workflow_on(workflow)
                self.assertIn("pull_request_target", on_config)
                self.assertIn("workflow_dispatch", on_config)
                job = workflow["jobs"]["clear-stale"]
                self.assertEqual(job["if"], EXPECTED_GUARD)
                self.assertIn("secrets.GITHUB_TOKEN", texts[name])
                self.assertTrue(
                    _guard_allows(job["if"], event_name="pull_request_target",
                                  repository="owner/repo", head_repo="owner/repo"))
                self.assertFalse(
                    _guard_allows(job["if"], event_name="pull_request_target",
                                  repository="owner/repo", head_repo="owner/other-repo"))
                self.assertTrue(
                    _guard_allows(job["if"], event_name="workflow_dispatch",
                                  repository="owner/repo", head_repo=None))

    def test_generated_gate_workflow_guards_fork_prs(self) -> None:
        text = _generated_workflows()["code-mower-gate.yml"]
        workflow = yaml.safe_load(text)
        on_config = _workflow_on(workflow)
        self.assertIn("pull_request_target", on_config)
        self.assertIn("workflow_dispatch", on_config)
        self.assertIn("workflow_run", on_config)
        job = workflow["jobs"]["gate"]
        self.assertEqual(job["name"], "publish Code Mower gate status")
        self.assertEqual(job["if"], EXPECTED_GATE_GUARD)
        self.assertIn("CODE_MOWER_GATE_AUTOMERGE_TOKEN", text)
        self.assertTrue(
            _guard_allows(job["if"], event_name="pull_request_target",
                          repository="owner/repo", head_repo="owner/repo"))
        self.assertFalse(
            _guard_allows(job["if"], event_name="pull_request_target",
                          repository="owner/repo", head_repo="owner/other-repo"))
        self.assertTrue(
            _guard_allows(job["if"], event_name="workflow_dispatch",
                          repository="owner/repo", head_repo=None))
        self.assertTrue(
            _guard_allows(job["if"], event_name="workflow_run",
                          repository="owner/repo", head_repo=None))
        for is_pr, body, allowed in ((True, 'Code Mower context input\n', True),
                                    (False, 'Code Mower context input\n', False),
                                    (True, '<!-- CODE_MOWER_DECISION: {} -->', True),
                                    (False, '<!-- CODE_MOWER_DECISION: {} -->', False),
                                    (True, 'ordinary discussion', False)):
            self.assertEqual(_guard_allows(job['if'], event_name='issue_comment', repository='owner/repo',
                head_repo=None, is_pr_comment=is_pr, comment_body=body), allowed)
        self.assertFalse(_guard_allows(job['if'], event_name='issue_comment', repository='owner/repo',
            head_repo=None, is_pr_comment=True, comment_body='Code Mower context input\n', association='NONE'))
        self.assertFalse(_guard_allows(job['if'], event_name='issue_comment', repository='owner/repo',
            head_repo=None, is_pr_comment=True, comment_body='<!-- CODE_MOWER_DECISION: {} -->', association='NONE'))
        self.assertTrue(_guard_allows(job['if'], event_name='issue_comment', repository='owner/repo',
            head_repo=None, is_pr_comment=True, comment_body='<!-- CODE_MOWER_DECISION: {} -->',
            association='NONE', login='ext-authority', decision_authorities_var='ext-authority'))
        # Gate must not broadly suppress [bot] label events (independent third-party Apps
        # rely on pull_request_target labeled/unlabeled for gate reconciliation).
        self.assertNotIn("endsWith(github.actor, '[bot]')", job['if'])


if __name__ == "__main__":
    unittest.main()
