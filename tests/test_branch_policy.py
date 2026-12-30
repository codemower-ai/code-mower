"""Repository branch-name policy: resolution, validation, and its seams.

A target repository's accepted branch names and a builder's provenance are
distinct contracts. These tests pin the resolver, its configuration surface,
and the hosted Devin work-order seam, plus the provider-prefix convention
that applies when no policy is configured.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from code_mower import branch_policy  # noqa: E402
from code_mower import config as code_mower_config  # noqa: E402
from code_mower.audit_labeler_lib import builder_identity_matches  # noqa: E402
from code_mower.devin_work_orders import DevinWorkOrders, WorkOrder  # noqa: E402
from code_mower.remote_session import RemoteError  # noqa: E402
from code_mower.work_orders import WORK_ORDER_SCHEMA  # noqa: E402

CONFIG_PATH = ROOT / "src/code_mower/templates/code-mower.example.yml"
JIRA_TEMPLATE = "fix/{issue_key}-{slug}"
MANIFEST = {"schema": WORK_ORDER_SCHEMA, "repo": "owner/repo",
            "source": {"repo": "owner/repo", "issue_number": "907"},
            "output_path": "x", "context_manifest": "x"}
ORDER_ARGS = dict(repository="owner/repo", issue=907, base="main",
                  author_id=123, author_login="builder[bot]", acu_limit=5)


_BASE_CONFIG = code_mower_config.load_config(CONFIG_PATH)


def _config_with_policy(template: str | None = JIRA_TEMPLATE, *, slug: str = "owner/repo") -> dict:
    cfg = copy.deepcopy(_BASE_CONFIG)
    repo = cfg["repositories"][0]
    repo["slug"] = slug
    if template is not None:
        repo["delivery_policy"] = {"branch_template": template}
    return cfg


class ResolverTests(unittest.TestCase):
    def test_jira_bug_resolves_to_a_conforming_branch_on_the_first_attempt(self) -> None:
        policy = branch_policy.compile_template(JIRA_TEMPLATE)
        branch = branch_policy.resolve_branch(
            policy, lane="muse", issue_key="MB-9506", slug="NV: accessible label!")
        self.assertEqual(branch, "fix/MB-9506-nv-accessible-label")
        self.assertEqual(policy.example, "fix/ABC-123-short-description")
        self.assertIsNotNone(re.fullmatch(policy.pattern, branch))
        self.assertIsNotNone(re.fullmatch(policy.pattern, policy.example))

    def test_default_policy_is_the_provider_prefix_convention(self) -> None:
        policy = branch_policy.policy_for_repository(_config_with_policy(None), "owner/repo")
        self.assertFalse(policy.configured)
        self.assertEqual(
            branch_policy.resolve_branch(policy, lane="codex", issue_number=907, slug="Fix It"),
            "codex/907-fix-it")
        branch_policy.validate_branch(policy, "devin/907")
        self.assertEqual(branch_policy.configured_policies(_config_with_policy(None)), {})

    def test_configured_policy_is_found_case_insensitively(self) -> None:
        policy = branch_policy.policy_for_repository(_config_with_policy(), "Owner/Repo")
        self.assertTrue(policy.configured)
        self.assertEqual(policy.template, JIRA_TEMPLATE)
        self.assertEqual(
            branch_policy.configured_policies(_config_with_policy()),
            {"owner/repo": policy.describe()})

    def test_issue_key_falls_back_to_the_issue_number_deterministically(self) -> None:
        policy = branch_policy.compile_template(JIRA_TEMPLATE)
        self.assertEqual(
            branch_policy.resolve_branch(policy, lane="codex", issue_number=907, slug=""),
            "fix/907")
        self.assertEqual(
            branch_policy.resolve_branch(policy, lane="codex", issue_number=907, slug="!!!"),
            "fix/907")
        with self.assertRaisesRegex(branch_policy.BranchPolicyError, "neither"):
            branch_policy.resolve_branch(policy, lane="codex")
        numbered = branch_policy.compile_template("{work_type}/{issue_number}-{slug}")
        with self.assertRaises(branch_policy.BranchPolicyError):
            branch_policy.resolve_branch(numbered, lane="codex", issue_key="MB-9506")
        self.assertEqual(
            branch_policy.resolve_branch(numbered, lane="codex", issue_number=12, slug="a b"),
            "fix/12-a-b")

    def test_only_documented_variables_are_accepted(self) -> None:
        for bad in ("fix/{branch}", "fix/{issue_key", "fix/{slug}", "", "  fix/{issue_key}",
                    "fix/{issue_key}.lock", 7, "{issue_key}/..x"):
            with self.subTest(template=bad), self.assertRaises(branch_policy.BranchPolicyError):
                branch_policy.compile_template(bad)
        template = "{lane}/{work_type}/{repo_name}/{issue_key}-{slug}"
        policy = branch_policy.compile_template(template)
        self.assertEqual(
            branch_policy.resolve_branch(policy, lane="Muse", issue_key="MB-1", slug="x",
                                         repository="owner/Repo.js"),
            "muse/fix/Repo.js/MB-1-x")

    def test_nonconforming_branch_is_rejected_with_an_actionable_message(self) -> None:
        policy = branch_policy.compile_template(JIRA_TEMPLATE)
        with self.assertRaises(branch_policy.BranchPolicyError) as raised:
            branch_policy.validate_branch(policy, "muse/MB-9506-nv-accessible-label")
        message = str(raised.exception)
        self.assertIn("delivery_policy.branch_template", message)
        self.assertIn(policy.pattern, message)
        self.assertIn("fix/ABC-123-short-description", message)
        for bad in ("fix/MB-9506/", "fix/MB..9506", "fix/", "fix/MB-9506-Upper_Case/x", "", None):
            with self.subTest(branch=bad), self.assertRaises(branch_policy.BranchPolicyError):
                branch_policy.validate_branch(policy, bad)

    def test_pattern_is_portable_to_the_runner_jq_engine(self) -> None:
        # The generated runner evaluates the same pattern with jq's regex engine.
        policy = branch_policy.compile_template(JIRA_TEMPLATE)
        self.assertNotIn("\\d", policy.pattern)
        self.assertNotIn("(?P", policy.pattern)


class ProvenanceTests(unittest.TestCase):
    def test_policy_branch_keeps_provenance_with_label_and_author(self) -> None:
        # The VinoVoss/Muse fixture: the branch starts with fix/ and cannot encode
        # the provider; builder:muse and the authenticated author still can.
        cfg = _config_with_policy()
        cfg["builder_identity"]["labels"]["builder:muse"] = "muse"
        cfg["builder_identity"]["authors"]["muse-bot[bot]"] = "muse"
        cfg["builder_identity"]["branch_prefixes"]["muse/"] = "muse"
        self.assertEqual(code_mower_config.validate_config(cfg), [])
        identity = cfg["builder_identity"]
        identity["enabled"] = True
        policy = branch_policy.policy_for_repository(cfg, "owner/repo")
        branch = branch_policy.resolve_branch(
            policy, lane="muse", issue_key="MB-9506", slug="nv accessible label")
        self.assertTrue(branch.startswith("fix/"))
        # The branch prefix no longer names a lane; label and author still do.
        self.assertIsNone(next(
            (lane for prefix, lane in identity["branch_prefixes"].items()
             if branch.startswith(prefix)), None))
        self.assertEqual(
            builder_identity_matches(labels=["builder:muse"], author="muse-bot[bot]", text="",
                                     config=identity),
            ("muse",))
        self.assertEqual(
            builder_identity_matches(labels=[], author="muse-bot[bot]", text="", config=identity),
            ("muse",))
        # The provider-prefixed convention still infers the lane from the branch.
        self.assertEqual(identity["branch_prefixes"].get("muse/"), "muse")


class ConfigValidationTests(unittest.TestCase):
    def test_delivery_policy_is_validated_separately_from_builder_identity(self) -> None:
        self.assertEqual(code_mower_config.validate_config(_config_with_policy()), [])
        cfg = _config_with_policy("fix/{unknown}")
        issues = code_mower_config.validate_config(cfg)
        self.assertEqual([i.path for i in issues], ["repositories[0].delivery_policy.branch_template"])
        self.assertIn("{unknown}", issues[0].message)
        cfg = _config_with_policy()
        cfg["repositories"][0]["delivery_policy"] = {"branch_prefix": "fix/"}
        paths = sorted(i.path for i in code_mower_config.validate_config(cfg))
        self.assertEqual(paths, ["repositories[0].delivery_policy.branch_prefix",
                                 "repositories[0].delivery_policy.branch_template"])

    def test_repository_slugs_are_deduplicated_case_insensitively(self) -> None:
        # Policy lookup is case-insensitive, so `Owner/Repo` would silently
        # shadow (or be shadowed by) `owner/repo`; that is a configuration error.
        cfg = _config_with_policy()
        shadow = copy.deepcopy(cfg["repositories"][0])
        shadow["slug"] = "Owner/Repo"
        shadow["delivery_policy"] = {"branch_template": "{lane}/{issue_number}"}
        cfg["repositories"].append(shadow)
        issues = code_mower_config.validate_config(cfg)
        self.assertEqual([(i.path, i.message) for i in issues],
                         [("repositories[1].slug", "duplicate repository Owner/Repo")])
        with self.assertRaises(branch_policy.BranchPolicyError):
            branch_policy.configured_policies(cfg)
        with self.assertRaises(RemoteError) as raised:
            WorkOrder.repository_policy(cfg, "owner/repo")
        self.assertIn("branch_policy_config", str(raised.exception))
        self.assertEqual(WorkOrder.repository_policy(_config_with_policy(), "OWNER/Repo").template,
                         JIRA_TEMPLATE)


class HostedWorkOrderTests(unittest.TestCase):
    def _order(self, branch: str, policy=None) -> WorkOrder:
        return WorkOrder.from_manifest(MANIFEST, "body", branch=branch, branch_policy=policy,
                                       **ORDER_ARGS)

    def test_conforming_branch_carries_pattern_and_example_into_the_prompt(self) -> None:
        policy = branch_policy.policy_for_repository(_config_with_policy(), "owner/repo")
        order = self._order("fix/907-accessible-label", policy)
        self.assertEqual((order.branch_pattern, order.branch_example),
                         (policy.pattern, policy.example))
        prompt = DevinWorkOrders._prompt(order)
        self.assertIn("branch-name policy", prompt)
        self.assertIn(policy.example, prompt)
        fields = json.loads(prompt.split("\n")[1])["policy"]
        self.assertEqual(fields["branch"], "fix/907-accessible-label")
        self.assertEqual(fields["branch_pattern"], policy.pattern)
        self.assertEqual(fields["branch_example"], policy.example)
        # The branch says nothing about the builder; the authenticated author does.
        self.assertEqual((fields["author_id"], fields["author_login"]), (123, "builder[bot]"))

    def test_nonconforming_branch_is_rejected_before_any_provider_action(self) -> None:
        policy = branch_policy.policy_for_repository(_config_with_policy(), "owner/repo")
        with self.assertRaises(RemoteError) as raised:
            self._order("devin/907", policy)
        self.assertIn("branch_policy_mismatch", str(raised.exception))
        self.assertIn(policy.example, str(raised.exception))
        with self.assertRaises(RemoteError):
            WorkOrder("owner/repo", 907, "devin/907", "main", 123, "builder[bot]", 5, "body",
                      branch_pattern=policy.pattern, branch_example=policy.example)

    def test_unconfigured_repositories_keep_provider_prefixed_orders_unchanged(self) -> None:
        order = self._order("devin/907", branch_policy.default_policy())
        self.assertEqual((order.branch_pattern, order.branch_example), ("", ""))
        fields = DevinWorkOrders._fields(order)
        self.assertNotIn("branch_pattern", fields)
        self.assertNotIn("branch_example", fields)
        self.assertNotIn("branch-name policy", DevinWorkOrders._prompt(order))
        default = branch_policy.policy_for_repository(_config_with_policy(None), "owner/repo")
        self.assertEqual(self._order("devin/907", default).branch_pattern, "")
        by_config = WorkOrder.from_manifest(MANIFEST, "body", branch="devin/907",
                                            config=_config_with_policy(None), **ORDER_ARGS)
        self.assertEqual(by_config.branch_pattern, "")

    def test_dispatcher_cannot_omit_a_configured_repository_policy(self) -> None:
        # Neither omission nor an ambiguous double supply is an accepted way to
        # construct an order: the configured policy is applied from config itself.
        with self.assertRaises(RemoteError) as raised:
            WorkOrder.from_manifest(MANIFEST, "body", branch="devin/907", **ORDER_ARGS)
        self.assertIn("branch_policy_required", str(raised.exception))
        with self.assertRaises(RemoteError):
            WorkOrder.from_manifest(MANIFEST, "body", branch="devin/907", config=_config_with_policy(),
                                    branch_policy=branch_policy.default_policy(), **ORDER_ARGS)
        cfg = _config_with_policy()
        with self.assertRaises(RemoteError) as raised:
            WorkOrder.from_manifest(MANIFEST, "body", branch="devin/907", config=cfg, **ORDER_ARGS)
        self.assertIn("branch_policy_mismatch", str(raised.exception))
        order = WorkOrder.from_manifest(MANIFEST, "body", branch="fix/907-accessible-label",
                                        config=cfg, **ORDER_ARGS)
        self.assertEqual(order.branch_pattern, branch_policy.compile_template(JIRA_TEMPLATE).pattern)
        cfg["repositories"][0]["slug"] = "Owner/Repo"
        with self.assertRaises(RemoteError):
            WorkOrder.from_manifest(MANIFEST, "body", branch="devin/907", config=cfg, **ORDER_ARGS)

    def test_jira_keyed_order_resolves_a_conforming_branch_on_the_first_attempt(self) -> None:
        """The maintained dispatcher path: tracker key -> {issue_key} -> validated order."""
        cfg = _config_with_policy()
        policy = WorkOrder.repository_policy(cfg, "owner/repo")
        branch = WorkOrder.resolve_branch(policy, lane="devin", issue=907, work_item="MB-9506",
                                          slug="NV: accessible label!")
        self.assertEqual(branch, "fix/MB-9506-nv-accessible-label")
        manifest = {**MANIFEST, "source": {"repo": "owner/repo"}}
        order = WorkOrder.from_manifest(manifest, "body", branch=branch, config=cfg,
                                        context_policy="required", context_work_item="MB-9506",
                                        **ORDER_ARGS)
        self.assertEqual((order.branch, order.work_item, order.issue), (branch, "MB-9506", 907))
        fields = json.loads(DevinWorkOrders._prompt(order).split("\n")[1])["policy"]
        self.assertEqual(fields["branch"], branch)
        # Without a tracker key the GitHub issue number is the key; a template
        # that cannot be satisfied fails before any provider action.
        self.assertEqual(WorkOrder.resolve_branch(policy, lane="devin", issue=907, slug="x"),
                         "fix/907-x")
        with self.assertRaises(RemoteError) as raised:
            WorkOrder.resolve_branch(policy, lane="devin", issue=907, work_item="bad key")
        self.assertIn("branch_policy_mismatch", str(raised.exception))


def _map_parallel(fn, items, *, max_workers: int = 2):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(max_workers, 2, len(items), os.cpu_count() or 1)) as pool:
        return list(pool.map(fn, items))


class _BufferedTestResult(unittest.TestResult):
    """Thread-local TestResult that records events for main-thread replay."""

    def __init__(self, *, failfast: bool = False) -> None:
        super().__init__()
        self.failfast = failfast
        self.events: list[tuple[str, tuple]] = []

    def replay(self, target: unittest.TestResult) -> None:
        for name, args in self.events:
            if (method := getattr(target, name, None)) is not None:
                method(*args)


for _ev in (
    "startTest", "stopTest", "addSuccess", "addFailure", "addError",
    "addSkip", "addExpectedFailure", "addUnexpectedSuccess", "addSubTest", "addDuration",
):
    if hasattr(unittest.TestResult, _ev):
        def _mk(n: str, b):
            def _rec(self: _BufferedTestResult, *a) -> None:
                b(self, *a)
                self.events.append((n, a))
            return _rec
        setattr(_BufferedTestResult, _ev, _mk(_ev, getattr(unittest.TestResult, _ev)))


class _ParallelClassSuite(unittest.TestSuite):
    """Run isolated TestCase methods of one class concurrently, replaying results in order."""

    def __init__(self, test_cls: type[unittest.TestCase], parallel: list[unittest.TestCase],
                 serial: list[unittest.TestCase] = ()) -> None:
        self._test_cls, self._parallel, self._serial = test_cls, list(parallel), list(serial)
        self._max_workers = min(2, os.cpu_count() or 1)
        super().__init__([*self._parallel, *self._serial])

    def run(self, result: unittest.TestResult, debug: bool = False) -> unittest.TestResult:
        if (
            debug
            or getattr(result, "failfast", False)
            or getattr(result, "shouldStop", False)
            or len(self._parallel) <= 1
            or self._max_workers <= 1
            or getattr(self._test_cls, "__unittest_skip__", False)
        ):
            return super().run(result, debug=debug)
        try:
            self._test_cls.setUpClass()
        except Exception as exc:
            err = sys.exc_info()
            self._test_cls.doClassCleanups()
            for test in self:
                result.startTest(test)
                if isinstance(exc, unittest.SkipTest):
                    result.addSkip(test, str(exc))
                else:
                    result.addError(test, err)
                result.stopTest(test)
            return result
        try:
            def _run_one(test: unittest.TestCase) -> _BufferedTestResult:
                buf = _BufferedTestResult(failfast=result.failfast)
                test.run(buf)
                return buf

            with ThreadPoolExecutor(max_workers=self._max_workers) as pool:
                futures = [pool.submit(_run_one, t) for t in self._parallel]
                for future in futures:
                    if result.shouldStop:
                        for pending in futures:
                            pending.cancel()
                        break
                    future.result().replay(result)
            for test in self._serial:
                if result.shouldStop:
                    break
                test.run(result)
        finally:
            try:
                self._test_cls.tearDownClass()
            except Exception:
                result.addError(self._parallel[0], sys.exc_info())
            finally:
                self._test_cls.doClassCleanups()
        return result


_SERIAL_RUNNER_TESTS = frozenset({
    "test_handoff_runner_without_ambient_tmpdir_keeps_guard_exit_and_replay_contracts",
})


class ParallelSuiteTests(unittest.TestCase):
    def test_failfast_runs_serially_and_does_not_execute_tests_after_first_failure(self) -> None:
        executed: list[str] = []

        class _Sample(unittest.TestCase):
            def test_first(self) -> None:
                executed.append("first")
                self.fail("boom")

            def test_second(self) -> None:
                executed.append("second")

        suite = _ParallelClassSuite(_Sample, [_Sample("test_first"), _Sample("test_second")])
        result = unittest.TestResult()
        result.failfast = True
        suite.run(result)
        self.assertEqual(executed, ["first"])
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(len(result.failures), 1)


if __name__ == "__main__":
    unittest.main()
