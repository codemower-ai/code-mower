"""Green-gate auto-merge robustness across GitHub merge-state transitions (issue #666).

The gate publishes ``code-mower/gate=success`` and then runs one head-pinned
``gh pr merge --auto --squash --match-head-commit`` path that handles both
queue-later (checks still pending) and merge-now (PR already mergeable)
states. Transient merge-state failures get bounded backoff; authorization,
policy, head-mismatch, and permanent validation failures do not retry.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.legacy_config_fixtures import materialize_workflows

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/code_mower/templates/workflows/code-mower-gate.yml.j2"


class _RenderedGateMixin:
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._mat_tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._mat_tmp.cleanup)
        cls.rendered_gate = materialize_workflows(Path(cls._mat_tmp.name)) / ".github/workflows/code-mower-gate.yml"

    def _gate_paths(self) -> tuple[Path, ...]:
        checked_in = ROOT / ".github/workflows/code-mower-gate.yml"
        return (TEMPLATE, self.rendered_gate, checked_in) if checked_in.is_file() else (TEMPLATE, self.rendered_gate)

BEGIN = "# CODE_MOWER_GATE_AUTOMERGE_BEGIN"
END = "# CODE_MOWER_GATE_AUTOMERGE_END"
REVOKE_BEGIN = "# CODE_MOWER_GATE_AUTOMERGE_REVOKE_BEGIN"
REVOKE_END = "# CODE_MOWER_GATE_AUTOMERGE_REVOKE_END"

HEAD_SHA = "abc123def456abc123def456abc123def456abc1"

FAKE_GH = textwrap.dedent("""\
    #!/bin/bash
    if [ "${1:-}" = "api" ]; then
      for arg in "$@"; do
        case "$arg" in
          *statuses/*)
            echo "${GH_TOKEN:-} :: $*" >> "${FAKE_GH_LOG}"
            exit 0
            ;;
          *pulls/*)
            echo "${GH_TOKEN:-} :: $*" >> "${FAKE_GH_LOG}"
            if [ "${FAKE_LIVE_PR_JSON:-}" = "__ERROR__" ]; then
              echo "HTTP 502 Bad gateway" >&2
              exit 1
            fi
            if [ -n "${FAKE_LIVE_PR_JSON:-}" ]; then
              printf '%s\n' "${FAKE_LIVE_PR_JSON}"
            else
              printf '{"number":466,"auto_merge":null}\n'
            fi
            exit 0
            ;;
        esac
      done
      if [ -n "${FAKE_LABELS_DIR:-}" ]; then
        lbl_count="$(cat "${FAKE_LABELS_COUNT}" 2>/dev/null || echo 0)"
        lbl_count="$((lbl_count + 1))"
        echo "${lbl_count}" > "${FAKE_LABELS_COUNT}"
        if [ -f "${FAKE_LABELS_DIR}/${lbl_count}" ]; then
          resp="$(cat "${FAKE_LABELS_DIR}/${lbl_count}")"
          if [ "${resp}" = "__ERROR__" ]; then
            echo "HTTP 500" >&2
            exit 1
          fi
          printf '%s\n' "${resp}"
          exit 0
        fi
      fi
      printf '%s\n' "${FAKE_LABELS_JSON:-[]}"
      exit 0
    fi
    echo "${GH_TOKEN:-} :: $*" >> "${FAKE_GH_LOG}"
    is_disable_auto=0
    for arg in "$@"; do
      if [ "${arg}" = "--disable-auto" ]; then
        is_disable_auto=1
      fi
    done
    count="$(cat "${FAKE_GH_COUNT}" 2>/dev/null || echo 0)"
    count="$((count + 1))"
    echo "${count}" > "${FAKE_GH_COUNT}"
    case "${FAKE_GH_SCENARIO}" in
      success-queue)
        echo "Pull request #466 will be automatically merged when all requirements are met"
        exit 0
        ;;
      success-now)
        echo "Merged pull request #466 (squashed commit ...)"
        exit 0
        ;;
      unstable-then-success)
        if [ "${count}" -lt 3 ]; then
          echo "GraphQL: Pull request is in unstable status (enablePullRequestAutoMerge)" >&2
          exit 1
        fi
        echo "Merged pull request #466 (squashed commit ...)"
        exit 0
        ;;
      unstable-then-revoke-ok)
        if [ "${is_disable_auto}" -eq 1 ]; then
          exit 0
        fi
        if [ "${count}" -lt 2 ]; then
          echo "GraphQL: Pull request is in unstable status (enablePullRequestAutoMerge)" >&2
          exit 1
        fi
        echo "Merged pull request #466 (squashed commit ...)"
        exit 0
        ;;
      unstable-then-revoke-fail)
        if [ "${is_disable_auto}" -eq 1 ]; then
          echo "GraphQL: Resource not accessible by integration (HTTP 403)" >&2
          exit 1
        fi
        if [ "${count}" -lt 2 ]; then
          echo "GraphQL: Pull request is in unstable status (enablePullRequestAutoMerge)" >&2
          exit 1
        fi
        echo "Merged pull request #466 (squashed commit ...)"
        exit 0
        ;;
      always-unstable)
        echo "GraphQL: Pull request is in unstable status (enablePullRequestAutoMerge)" >&2
        exit 1
        ;;
      head-mismatch)
        echo "GraphQL: Head sha deadbee does not match expected head sha ${HEAD_SHA}" >&2
        exit 1
        ;;
      forbidden)
        echo "GraphQL: Resource not accessible by integration (HTTP 403)" >&2
        exit 1
        ;;
    esac
    echo "unknown scenario: ${FAKE_GH_SCENARIO}" >&2
    exit 2
    """)


def _automerge_block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(BEGIN)
    end = text.index(END)
    assert start < end
    return text[start:end]


def _run_block(
    scenario: str,
    *,
    max_attempts: str = "5",
    opt_in: bool = True,
    pr_payload: dict | None = None,
    gate_state: str = "success",
    label_responses: list[str] | None = None,
    live_pr_payload: dict | str | None = None,
) -> tuple[int, str, list[str]]:
    """Run the extracted gate block against a fake ``gh``; return exit/output/calls."""
    block = _automerge_block(TEMPLATE)
    with tempfile.TemporaryDirectory() as tmp:
        pr_path = Path(tmp) / "pr.json"
        if pr_payload is not None:
            import json
            pr_path.write_text(json.dumps(pr_payload), encoding="utf-8")
        pr_file_assignment = f'pr_file="{pr_path}"\n' if pr_payload is not None else ""
        script = (
            "set -euo pipefail\n"
            'PR_NUMBER="466"\n'
            'GITHUB_REPOSITORY="owner/repo"\n'
            f'HEAD_SHA="{HEAD_SHA}"\n'
            f'gate_state="{gate_state}"\n'
            f"{pr_file_assignment}"
            'CODE_MOWER_GATE_AUTOMERGE_TOKEN="merge-token-123"\n'
            'GH_TOKEN="read-token"\n'
            f'CODE_MOWER_GATE_AUTOMERGE_MAX_ATTEMPTS="{max_attempts}"\n'
            'CODE_MOWER_GATE_AUTOMERGE_RETRY_DELAY="0"\n'
            'CODE_MOWER_GATE_AUTO_MERGE_LABEL="code-mower:auto-merge"\n'
            f'FAKE_GH_SCENARIO="{scenario}"\n'
            'export PR_NUMBER GITHUB_REPOSITORY HEAD_SHA CODE_MOWER_GATE_AUTOMERGE_TOKEN '
            "GH_TOKEN CODE_MOWER_GATE_AUTOMERGE_MAX_ATTEMPTS "
            "CODE_MOWER_GATE_AUTOMERGE_RETRY_DELAY FAKE_GH_SCENARIO\n"
            + "\n".join(line[10:] if line.startswith(" " * 10) else line for line in block.splitlines())
            + "\n"
        )
        fake_bin = Path(tmp) / "bin"
        fake_bin.mkdir()
        gh_path = fake_bin / "gh"
        gh_path.write_text(FAKE_GH, encoding="utf-8")
        gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        log_path = Path(tmp) / "calls.log"
        count_path = Path(tmp) / "count"
        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"
        env["FAKE_GH_LOG"] = str(log_path)
        env["FAKE_GH_COUNT"] = str(count_path)
        env["HEAD_SHA"] = HEAD_SHA
        env["FAKE_LABELS_JSON"] = (
            '[{"name":"code-mower:auto-merge"}]' if opt_in else "[]"
        )
        if live_pr_payload is not None:
            import json
            env["FAKE_LIVE_PR_JSON"] = (
                live_pr_payload
                if isinstance(live_pr_payload, str)
                else json.dumps(live_pr_payload)
            )
        elif pr_payload is not None:
            import json
            env["FAKE_LIVE_PR_JSON"] = json.dumps(pr_payload)
        if label_responses is not None:
            labels_dir = Path(tmp) / "labels"
            labels_dir.mkdir()
            for idx, payload in enumerate(label_responses, start=1):
                (labels_dir / str(idx)).write_text(payload, encoding="utf-8")
            env["FAKE_LABELS_DIR"] = str(labels_dir)
            env["FAKE_LABELS_COUNT"] = str(Path(tmp) / "labels_count")
        completed = subprocess.run(
            ["bash", "-c", script],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            timeout=60,
        )
        calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
        return completed.returncode, completed.stdout, calls


class GateAutomergeTemplateTests(_RenderedGateMixin, unittest.TestCase):
    def test_authored_template_and_rendered_gate_blocks_match(self) -> None:
        import yaml

        rendered_text = self.rendered_gate.read_text(encoding="utf-8")
        self.assertNotIn("{% raw %}", rendered_text)
        self.assertIsInstance(yaml.safe_load(rendered_text), dict)
        template_automerge = _automerge_block(TEMPLATE)
        template_revoke = TEMPLATE.read_text(encoding="utf-8").split(REVOKE_BEGIN, 1)[1].split(REVOKE_END, 1)[0]
        for path in self._gate_paths():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(_automerge_block(path), template_automerge, str(path))
            revoke_start = text.index(REVOKE_BEGIN)
            revoke_end = text.index(REVOKE_END)
            status_post = text.index('gh api -X POST "repos/${GITHUB_REPOSITORY}/statuses/${HEAD_SHA}"')
            self.assertLess(revoke_start, revoke_end, str(path))
            self.assertLess(revoke_end, status_post, str(path))
            self.assertEqual(text.split(REVOKE_BEGIN, 1)[1].split(REVOKE_END, 1)[0], template_revoke, str(path))

    def test_single_head_pinned_merge_command(self) -> None:
        block = _automerge_block(TEMPLATE)
        self.assertIn("gh pr merge", block)
        self.assertIn("--auto", block)
        self.assertIn("--squash", block)
        self.assertIn('--match-head-commit "${HEAD_SHA}"', block)
        self.assertIn('"${PR_NUMBER}"', block)
        self.assertIn('--repo "${GITHUB_REPOSITORY}"', block)
        self.assertNotIn("enablePullRequestAutoMerge", block)
        self.assertNotIn("pr_node_id", block)

    def test_no_graphql_automerge_left_in_gate_files(self) -> None:
        for path in self._gate_paths():
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("enablePullRequestAutoMerge", text)
                self.assertNotIn("pr_node_id", text)

    def test_merge_uses_dedicated_token(self) -> None:
        block = _automerge_block(TEMPLATE)
        self.assertIn('GH_TOKEN="${automerge_token}" gh pr merge', block)
        self.assertIn(
            'automerge_token="${CODE_MOWER_GATE_AUTOMERGE_TOKEN:-${GH_TOKEN:-}}"', block
        )

    def test_authorization_label_lookup_reads_every_page(self) -> None:
        block = _automerge_block(TEMPLATE)
        self.assertIn("gh api --paginate --slurp", block)
        self.assertIn("labels?per_page=100", block)


class GateAutomergeBehaviorTests(_RenderedGateMixin, unittest.TestCase):
    def test_green_gate_without_opt_in_label_does_not_request_merge(self) -> None:
        code, output, calls = _run_block("success-now", opt_in=False)
        self.assertEqual(code, 0, output)
        self.assertEqual(calls, [], output)
        self.assertIn("Auto-merge remains off", output)

    def test_absent_opt_in_label_disables_queued_auto_merge_best_effort(self) -> None:
        queued_pr = {"number": 466, "auto_merge": {"enabled_by": {"login": "owner"}, "merge_method": "squash"}}
        code, output, calls = _run_block("success-queue", opt_in=False, pr_payload=queued_pr)
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, output)
        self.assertIn("--disable-auto", calls[0])
        self.assertTrue(calls[0].startswith("merge-token-123 ::"), calls[0])
        self.assertIn("Disabled queued auto-merge", output)

        # Late revocation failure fails closed: republishes gate status as state=failure
        # instead of leaving a previously published green status standing.
        code_err, out_err, calls_err = _run_block("forbidden", opt_in=False, pr_payload=queued_pr)
        self.assertEqual(code_err, 0, out_err)
        self.assertEqual(len(calls_err), 2, out_err)
        self.assertIn("--disable-auto", calls_err[0])
        self.assertIn(f"statuses/{HEAD_SHA}", calls_err[1])
        self.assertIn("state=failure", calls_err[1])
        self.assertNotIn("state=success", calls_err[1])
        self.assertIn("republishing gate failure", out_err)
        self.assertNotIn("Code Mower gate is green", out_err)

        # When auto_merge is null on the PR, --disable-auto is never invoked.
        code_null, out_null, calls_null = _run_block(
            "success-queue", opt_in=False, pr_payload={"number": 466, "auto_merge": None}
        )
        self.assertEqual(code_null, 0, out_null)
        self.assertEqual(calls_null, [], out_null)

    def test_queued_auto_merge_revocation_executes_before_green_status_publish(self) -> None:
        import json

        text = TEMPLATE.read_text(encoding="utf-8")
        pre_to_status = text.split(REVOKE_BEGIN, 1)[1].split('echo "Code Mower gate:', 1)[0]
        dedented = "\n".join(
            line[10:] if line.startswith(" " * 10) else line for line in pre_to_status.splitlines()
        )
        stub_gh = textwrap.dedent("""\
            #!/bin/bash
            echo "$*" >> "${CALL_ORDER_LOG}"
            if [ "${1:-}" = "api" ]; then
              for arg in "$@"; do
                case "$arg" in
                  *labels*)
                    if [ "${FAKE_REVOKE_SCENARIO:-ok}" = "labels-error" ]; then
                      echo "HTTP 500" >&2
                      exit 1
                    fi
                    printf '[]\\n'
                    exit 0
                    ;;
                esac
              done
              exit 0
            fi
            if [ "${1:-}" = "pr" ] && [ "${FAKE_REVOKE_SCENARIO:-ok}" = "disable-error" ]; then
              echo "GraphQL: Resource not accessible by integration (HTTP 403)" >&2
              exit 1
            fi
            exit 0
            """)
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            gh_path = bin_dir / "gh"
            gh_path.write_text(stub_gh, encoding="utf-8")
            gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)
            pr_path = Path(tmp) / "pr.json"
            pr_path.write_text(
                json.dumps({"number": 466, "auto_merge": {"merge_method": "squash"}}),
                encoding="utf-8",
            )
            order_log = Path(tmp) / "order.log"
            script = (
                "set -euo pipefail\n"
                'PR_NUMBER="466"\n'
                'GITHUB_REPOSITORY="owner/repo"\n'
                'GITHUB_RUN_ID="999"\n'
                f'HEAD_SHA="{HEAD_SHA}"\n'
                'CODE_MOWER_GATE_CONTEXT="code-mower/gate"\n'
                'CODE_MOWER_GATE_ENABLE_AUTO_MERGE="true"\n'
                'CODE_MOWER_GATE_AUTO_MERGE_LABEL="code-mower:auto-merge"\n'
                'CODE_MOWER_GATE_AUTOMERGE_TOKEN="merge-token"\n'
                'GH_TOKEN="read-token"\n'
                'gate_state="success"\n'
                'gate_description="Code Mower merge gate passed"\n'
                f'pr_file="{pr_path}"\n'
                + dedented
                + "\n"
            )
            # 1. Successful revocation runs strictly before publishing state=success.
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
            env["CALL_ORDER_LOG"] = str(order_log)
            env["FAKE_REVOKE_SCENARIO"] = "ok"
            proc = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            calls = order_log.read_text(encoding="utf-8").splitlines()
            disable_idx = next(i for i, c in enumerate(calls) if "--disable-auto" in c)
            status_idx = next(i for i, c in enumerate(calls) if f"statuses/{HEAD_SHA}" in c)
            self.assertLess(disable_idx, status_idx, calls)
            self.assertIn("state=success", calls[status_idx], calls)

            # 2. Failed --disable-auto fails closed with actionable status: NEVER publishes state=success.
            order_log.unlink(missing_ok=True)
            env["FAKE_REVOKE_SCENARIO"] = "disable-error"
            proc_fail = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fail.returncode, 0, proc_fail.stdout + proc_fail.stderr)
            fail_calls = order_log.read_text(encoding="utf-8").splitlines()
            fail_status = next(c for c in fail_calls if f"statuses/{HEAD_SHA}" in c)
            self.assertIn("state=failure", fail_status, fail_calls)
            self.assertNotIn("state=success", fail_status, fail_calls)
            self.assertIn("Auto-merge requires label code-mower:auto-merge", fail_status, fail_calls)
            # 2b. Unset CODE_MOWER_GATE_AUTOMERGE_TOKEN holds pending (never red on green PR, never downgrades failure).
            for cur_state, want_state, want_desc in (("success", "state=pending", "Auto-merge requires label code-mower:auto-merge"), ("failure", "state=failure", "blocked audit: Codex")):
                order_log.unlink(missing_ok=True)
                no_tok_script = script.replace('CODE_MOWER_GATE_AUTOMERGE_TOKEN="merge-token"', 'CODE_MOWER_GATE_AUTOMERGE_TOKEN=""').replace('gate_state="success"', f'gate_state="{cur_state}"').replace('gate_description="Code Mower merge gate passed"', f'gate_description="{want_desc}"')
                proc_nt = subprocess.run(["bash", "-c", no_tok_script], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc_nt.returncode, 0, proc_nt.stdout + proc_nt.stderr)
                nt_status = next(c for c in order_log.read_text(encoding="utf-8").splitlines() if f"statuses/{HEAD_SHA}" in c)
                self.assertTrue(want_state in nt_status and want_desc in nt_status, nt_status)

            # 3. Failed label verification while auto_merge is queued also fails closed.
            order_log.unlink(missing_ok=True)
            env["FAKE_REVOKE_SCENARIO"] = "labels-error"
            proc_lbl = subprocess.run(
                ["bash", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_lbl.returncode, 0, proc_lbl.stdout + proc_lbl.stderr)
            lbl_calls = order_log.read_text(encoding="utf-8").splitlines()
            lbl_status = next(c for c in lbl_calls if f"statuses/{HEAD_SHA}" in c)
            self.assertIn("state=failure", lbl_status, lbl_calls)
            self.assertNotIn("state=success", lbl_status, lbl_calls)

    def test_queue_later_single_call(self) -> None:
        code, output, calls = _run_block("success-queue")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, output)
        self.assertIn("--auto", calls[0])
        self.assertIn("--squash", calls[0])
        self.assertIn(f"--match-head-commit {HEAD_SHA}", calls[0])
        self.assertTrue(calls[0].startswith("merge-token-123 ::"), calls[0])
        self.assertIn("merge request accepted", output)

    def test_merge_now_single_call(self) -> None:
        code, output, calls = _run_block("success-now")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, output)
        self.assertIn("merge request accepted", output)

    def test_transient_unstable_retries_then_succeeds(self) -> None:
        code, output, calls = _run_block("unstable-then-success")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 3, output)
        self.assertIn("merge request accepted", output)

    def test_label_removed_before_retry_aborts_without_merging(self) -> None:
        opt_in_json = '[{"name":"code-mower:auto-merge"}]'
        stale_un_queued_pr = {"number": 466, "auto_merge": None}
        queued_pr = {
            "number": 466,
            "auto_merge": {"enabled_by": {"login": "owner"}, "merge_method": "squash"},
        }

        with self.subTest("label removed before retry #2 with live PR confirming auto_merge null"):
            code, output, calls = _run_block(
                "unstable-then-success",
                pr_payload=stale_un_queued_pr,
                live_pr_payload=stale_un_queued_pr,
                label_responses=[opt_in_json, "[]"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 2, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("Auto-merge remains off", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("stale pr_file null but live PR refresh sees auto_merge enabled -> revokes"):
            code, output, calls = _run_block(
                "unstable-then-revoke-ok",
                pr_payload=stale_un_queued_pr,
                live_pr_payload=queued_pr,
                label_responses=[opt_in_json, "[]"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 3, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("--disable-auto", calls[2])
            self.assertIn("Disabled queued auto-merge", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("stale pr_file null, live PR refresh sees auto_merge enabled, revoke fails -> fails closed"):
            code, output, calls = _run_block(
                "unstable-then-revoke-fail",
                pr_payload=stale_un_queued_pr,
                live_pr_payload=queued_pr,
                label_responses=[opt_in_json, "[]"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 4, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("--disable-auto", calls[2])
            self.assertIn(f"statuses/{HEAD_SHA}", calls[3])
            self.assertIn("state=failure", calls[3])
            self.assertIn("republishing gate failure", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("live PR refresh failure before retry #2 attempts revoke and fails closed if unconfirmed"):
            code, output, calls = _run_block(
                "unstable-then-revoke-fail",
                pr_payload=stale_un_queued_pr,
                live_pr_payload="__ERROR__",
                label_responses=[opt_in_json, "[]"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 4, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("--disable-auto", calls[2])
            self.assertIn(f"statuses/{HEAD_SHA}", calls[3])
            self.assertIn("state=failure", calls[3])
            self.assertIn("republishing gate failure", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("live label lookup failure before retry #2 with live PR auto_merge null aborts cleanly"):
            code, output, calls = _run_block(
                "unstable-then-success",
                pr_payload=stale_un_queued_pr,
                live_pr_payload=stale_un_queued_pr,
                label_responses=[opt_in_json, "__ERROR__"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 2, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("authorization could not be read", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("live label lookup failure before retry #2 with stale pr_file null and live PR auto_merge enabled revokes"):
            code, output, calls = _run_block(
                "unstable-then-revoke-ok",
                pr_payload=stale_un_queued_pr,
                live_pr_payload=queued_pr,
                label_responses=[opt_in_json, "__ERROR__"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 3, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("--disable-auto", calls[2])
            self.assertIn("Disabled queued auto-merge", output)
            self.assertNotIn("merge request accepted", output)

        with self.subTest("live label lookup failure and live PR refresh failure before retry #2 fails closed"):
            code, output, calls = _run_block(
                "unstable-then-revoke-fail",
                pr_payload=stale_un_queued_pr,
                live_pr_payload="__ERROR__",
                label_responses=[opt_in_json, "__ERROR__"],
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(len(calls), 4, calls)
            self.assertIn("--auto", calls[0])
            self.assertIn("pulls/466", calls[1])
            self.assertIn("--disable-auto", calls[2])
            self.assertIn(f"statuses/{HEAD_SHA}", calls[3])
            self.assertIn("state=failure", calls[3])
            self.assertIn("republishing gate failure", output)
            self.assertNotIn("merge request accepted", output)

    def test_persistent_transient_stays_bounded_and_green(self) -> None:
        code, output, calls = _run_block("always-unstable", max_attempts="3")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 3, output)
        self.assertIn("transiently unavailable", output)

    def test_head_mismatch_does_not_retry(self) -> None:
        code, output, calls = _run_block("head-mismatch")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, output)
        self.assertIn("was refused", output)

    def test_permission_failure_does_not_retry(self) -> None:
        code, output, calls = _run_block("forbidden")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(calls), 1, output)
        self.assertIn("was refused", output)

    def test_gate_paginates_all_pr_label_reads_and_fails_closed_on_override_api_error(self) -> None:
        import yaml
        from tools.audit_labeler_lib import flatten_paginated_items

        for path in self._gate_paths():
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(
                'gh api "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/labels"',
                text,
                str(path),
            )
            self.assertNotIn("grep -Fxq", text, str(path))
            self.assertIn(
                'gh api --paginate --slurp "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/labels?per_page=100" > "${labels_file}"',
                text,
                str(path),
            )
            self.assertIn(
                'if ! gh api --paginate "repos/${GITHUB_REPOSITORY}/issues/${PR_NUMBER}/labels?per_page=100"',
                text,
                str(path),
            )
            self.assertIn("for item in flatten_paginated_items(labels_payload)", text, str(path))
            self.assertIn(
                'grep -Fx -- "${CODE_MOWER_GATE_OVERRIDE_LABEL}" "${override_labels_file}" > /dev/null',
                text,
                str(path),
            )

        # Execute the real extracted override-clear step against a stub gh that rejects --slurp + --jq.
        workflow = yaml.safe_load(self.rendered_gate.read_text(encoding="utf-8"))
        override_step = next(
            step
            for step in workflow["jobs"]["gate"]["steps"]
            if step.get("name") == "Clear stale Code Mower gate override"
        )
        step_script = override_step["run"]
        stub_gh = textwrap.dedent("""\
            #!/bin/bash
            if [ "${1:-}" = "issue" ]; then
              exit 1
            fi
            if [ "${1:-}" = "api" ]; then
              has_slurp=0
              has_jq=0
              has_paginate=0
              for arg in "$@"; do
                case "$arg" in
                  --slurp) has_slurp=1 ;;
                  --jq) has_jq=1 ;;
                  --paginate) has_paginate=1 ;;
                esac
              done
              if [ "$has_slurp" -eq 1 ] && [ "$has_jq" -eq 1 ]; then
                echo "the --slurp option is not supported with --jq or --template" >&2
                exit 1
              fi
              if [ "$has_paginate" -ne 1 ]; then
                echo "missing --paginate" >&2
                exit 1
              fi
              case "${FAKE_OVERRIDE_SCENARIO}" in
                absent)
                  printf 'label-1\\nlabel-35\\n'
                  exit 0
                  ;;
                present-page-2)
                  printf 'label-1\\nlabel-35\\ngate:override\\n'
                  exit 0
                  ;;
                api-error)
                  echo "HTTP 500" >&2
                  exit 1
                  ;;
              esac
            fi
            exit 2
            """)
        for scenario, expect_failed in (
            ("absent", False),
            ("present-page-2", True),
            ("api-error", True),
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                bin_dir = Path(tmp) / "bin"
                bin_dir.mkdir()
                gh_path = bin_dir / "gh"
                gh_path.write_text(stub_gh, encoding="utf-8")
                gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR)
                env_file = Path(tmp) / "github_env"
                env_file.write_text("", encoding="utf-8")
                env = os.environ.copy()
                env.update({
                    "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                    "GH_TOKEN": "tok",
                    "GITHUB_REPOSITORY": "owner/repo",
                    "GITHUB_ENV": str(env_file),
                    "PR_NUMBER": "42",
                    "CODE_MOWER_GATE_OVERRIDE_LABEL": "gate:override",
                    "FAKE_OVERRIDE_SCENARIO": scenario,
                })
                proc = subprocess.run(
                    ["bash", "-c", step_script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                recorded = env_file.read_text(encoding="utf-8")
                if expect_failed:
                    self.assertIn("CODE_MOWER_GATE_OVERRIDE_CLEAR_FAILED=true", recorded)
                else:
                    self.assertEqual(recorded, "")
                    self.assertIn("was already absent", proc.stdout)

        # Multi-page slurped labels (>30 labels across pages) flatten cleanly without truncation.
        pages = [
            [{"name": f"label-{i}"} for i in range(1, 31)],
            [{"name": f"label-{i}"} for i in range(31, 46)],
        ]
        flattened = {
            str(item.get("name") or "")
            for item in flatten_paginated_items(pages)
            if isinstance(item, dict)
        }
        self.assertEqual(len(flattened), 45)
        self.assertIn("label-45", flattened)


if __name__ == "__main__":
    unittest.main()
