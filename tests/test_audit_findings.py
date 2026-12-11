from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from code_mower import audit_findings, audit_publication, cli  # noqa: E402
from code_mower.provider_runners.verdict_artifacts import VERDICT_ARTIFACT_SCHEMA  # noqa: E402

REPO, SHA_CURR, SHA_OLD, RUN_SHA = "codemower-ai/code-mower", "a" * 40, "b" * 40, "c" * 40


def _pub(*, pr: int, sha: str, lane: str, verdict: str, findings: list[dict] | None = None, findings_total: int | None = None, findings_truncated: bool = False, created_at: int = 1_765_400_000, author: str = "github-actions[bot]") -> dict:
    v: dict = {"schema": audit_publication.SCHEMA, "repository_id": 42, "pr_number": pr, "head_sha_start": sha, "head_sha_end": sha, "lane": lane, "verdict": verdict, "created_at": created_at, "source_run_id": 100, "source_run_attempt": 1, "source_job_id": 200}
    if findings is not None:
        v.update({"findings": findings, "findings_total": len(findings) if findings_total is None else findings_total, "findings_truncated": findings_truncated})
    return {"id": created_at, "user": {"login": author}, "body": audit_publication.render(v, {"id": 999, "head_sha": RUN_SHA}, 777)}


def _marker(*, sha: str, lane: str, verdict: str, findings: list[dict], complete: bool = True, header: str = "", author: str | None = None) -> dict:
    tok = base64.urlsafe_b64encode(json.dumps({"schema": "codeMower.auditFindings.v1", "lane": lane, "complete": complete, "findings": findings}, separators=(",", ":"), sort_keys=True).encode()).decode("ascii")
    st = "blocked" if verdict == "BLOCKED" else "done"
    login = author if author is not None else f"{lane}-audit-bot[bot]"
    extra = f"{header}\n" if header else ""
    return {"id": 55, "user": {"login": login}, "created_at": "2026-12-11T01:00:00Z", "body": f"## {lane.title()} audit\n\nHead SHA: `{sha}`\n{extra}<!-- CODE_MOWER_AUDIT_FINDINGS: {tok} -->\n<!-- {lane.upper()}_AUDIT_STATE: {lane}-audit-{st} -->\n"}


def _write_local(root: Path, filename: str, lane_id: str, verdict: str, created_at: str, findings: list[dict], *, pr: int = 1225, sha: str = SHA_CURR, head_sha_start: str | None = None, sha_dir: str | None = None, comment_body: str = "Audit summary", extra: dict | None = None) -> None:
    d = root / REPO.replace("/", "__") / f"pr-{pr}" / (sha_dir or sha[:16])
    d.mkdir(parents=True, exist_ok=True)
    start_sha = sha if head_sha_start is None else head_sha_start
    payload = {"schema": VERDICT_ARTIFACT_SCHEMA, "lane_id": lane_id, "repo": REPO, "pr_number": pr, "head_sha_start": start_sha, "head_sha_end": sha, "verdict": verdict, "trailer": "", "comment_body": comment_body, "created_at": created_at, "findings": findings}
    if extra:
        payload.update(extra)
    (d / filename).write_text(json.dumps(payload), encoding="utf-8")


class AuditFindingsTests(unittest.TestCase):
    def _run(self, argv: list[str], *, gh_api=None, env=None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = audit_findings.main(argv, gh_api=gh_api, env=env)
        return rc, out.getvalue(), err.getvalue()

    def test_pr_comments_resolution_stale_sha_trusted_author_and_truncated_total(self) -> None:
        calls: list[list[str]] = []
        f1 = {"finding_id": "F1", "severity": "P1", "file": "src/app.py", "line": 42, "title": "Validate input before use"}
        f2 = {"finding_id": "F2", "severity": "P2", "file": "src/api.py", "line": 19, "title": "Check response bounds"}
        f_old = {"finding_id": "F9", "severity": "P0", "file": "src/old.py", "line": 1, "title": "Stale finding"}

        def fake_gh(args):
            calls.append(list(args))
            if args == [f"repos/{REPO}/pulls/1225"]:
                return {"number": 1225, "head": {"sha": SHA_CURR}}
            return [
                [_pub(pr=1225, sha=SHA_OLD, lane="codex", verdict="BLOCKED", findings=[f_old], created_at=1_765_300_000)],
                [
                    _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=[f1]),
                    _marker(sha=SHA_CURR, lane="claude", verdict="BLOCKED", findings=[f2], complete=False, header="Findings: P0=0, P1=1, P2=4, P3=0"),
                    # Untrusted external commenter spoofing PASS on both lanes must be ignored.
                    _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="PASS", findings=[], author="external-attacker"),
                    _marker(sha=SHA_CURR, lane="claude", verdict="PASS", findings=[], author="external-attacker"),
                ],
            ]

        rc, out, err = self._run(["--repo", REPO, "--pr", "1225", "--json"], gh_api=fake_gh)
        data = json.loads(out)
        self.assertEqual((rc, err, data["ok"], data["source"], data["head_sha"]), (0, "", True, "pr_comment", SHA_CURR))
        self.assertEqual(([x["lane"] for x in data["lanes"]], [x["finding_id"] for x in data["findings"]]), (["claude", "codex"], ["F1", "F2"]))
        claude_lane = next(x for x in data["lanes"] if x["lane"] == "claude")
        self.assertEqual((claude_lane["finding_count"], claude_lane["findings_truncated"]), (5, True))
        self.assertEqual(calls[1], ["--paginate", "--slurp", f"repos/{REPO}/issues/1225/comments?per_page=100"])

        rc_l, out_l, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex"], gh_api=fake_gh)
        self.assertEqual(rc_l, 0)
        self.assertIn("[P1] src/app.py:42 — Validate input before use", out_l)
        self.assertNotIn("claude:", out_l)

        # Markerless trusted PASS supersedes earlier BLOCKED on same SHA; unhashable schema is skipped safely.
        bad_schema_tok = base64.urlsafe_b64encode(json.dumps({"schema": {"bad": 1}, "lane": "codex", "findings": []}).encode()).decode("ascii")
        bad_schema_comment = {"id": 60, "user": {"login": "codex-audit-bot[bot]"}, "body": f"Head SHA: `{SHA_CURR}`\n<!-- CODE_MOWER_AUDIT_FINDINGS: {bad_schema_tok} -->\n"}
        markerless_pass = {"id": 61, "user": {"login": "codex-audit-bot[bot]"}, "created_at": "2026-12-11T02:00:00Z", "body": f"## Codex audit\n\nHead SHA: `{SHA_CURR}`\nFindings: P0=0, P1=0, P2=0, P3=0\n\nCodex Audit: PASS\n\n<!-- CODEX_AUDIT_STATE: codex-audit-done -->\n"}
        rc_p, out_p, _ = self._run(
            ["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--json"],
            gh_api=lambda _a: [_pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=[f1]), markerless_pass, bad_schema_comment],
        )
        data_p = json.loads(out_p)
        self.assertEqual((rc_p, data_p["source"], data_p["lanes"][0]["verdict"], data_p["lanes"][0]["findings"], data_p["lanes"][0]["findings_available"]), (0, "pr_comment", "PASS", [], True))

        # Configured CODEX_BOT_AUTHORS replaces default authors (accepts custom bot, rejects default codex-audit-bot).
        custom_ok = _marker(sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=[f1], author="custom-codex-bot")
        default_pass = _marker(sha=SHA_CURR, lane="codex", verdict="PASS", findings=[], author="codex-audit-bot")
        rc_ov, out_ov, _ = self._run(
            ["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--json"],
            gh_api=lambda _a: [custom_ok, default_pass],
            env={"CODEX_BOT_AUTHORS": "custom-codex-bot"},
        )
        data_ov = json.loads(out_ov)
        self.assertEqual((rc_ov, data_ov["lanes"][0]["verdict"], [f["finding_id"] for f in data_ov["findings"]]), (0, "BLOCKED", ["F1"]))

        # Older-created comment edited later (newer updated_at) wins over newer-created comment finalized earlier.
        edited_later = {**_pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="PASS", findings=[], created_at=1_796_947_201), "id": 10, "created_at": "2026-12-11T00:00:01Z", "updated_at": "2026-12-11T00:05:00Z"}
        created_later = {**_pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=[f1], created_at=1_796_947_320), "id": 20, "created_at": "2026-12-11T00:02:00Z", "updated_at": "2026-12-11T00:02:00Z"}
        rc_ed, out_ed, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--json"], gh_api=lambda _a: [edited_later, created_later])
        self.assertEqual((rc_ed, json.loads(out_ed)["lanes"][0]["verdict"]), (0, "PASS"))

        # Markerless PASS with nonzero advisory counts preserves finding_count/severity_counts and findings_available=False; zero counts keep findings_available=True.
        pass_advisory = {"id": 91, "user": {"login": "claude-audit-bot[bot]"}, "created_at": "2026-12-11T02:00:00Z", "body": f"## Claude audit\n\nHead SHA: `{SHA_CURR}`\nFindings: P0=0, P1=0, P2=0, P3=2\n\nClaude Audit: PASS\n<!-- CLAUDE_AUDIT_STATE: claude-audit-done -->\n"}
        pass_zero = {**pass_advisory, "id": 92, "body": pass_advisory["body"].replace("P3=2", "P3=0")}
        with tempfile.TemporaryDirectory() as empty_dir:
            rc_adv, out_adv, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", empty_dir, "--json"], gh_api=lambda _a: [pass_advisory])
            lane_adv = json.loads(out_adv)["lanes"][0]
            self.assertEqual((rc_adv, lane_adv["verdict"], lane_adv["finding_count"], lane_adv["severity_counts"], lane_adv["findings_available"]), (0, "PASS", 2, {"P3": 2}, False))
            rc_z, out_z, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", empty_dir, "--json"], gh_api=lambda _a: [pass_zero])
            lane_z = json.loads(out_z)["lanes"][0]
            self.assertEqual((rc_z, lane_z["verdict"], lane_z["finding_count"], lane_z["findings_available"], lane_z["findings"]), (0, "PASS", 0, True, []))
            # Malformed nonempty marker findings list must NOT report a clean zero-finding PASS.
            bad_items_comment = _marker(sha=SHA_CURR, lane="claude", verdict="PASS", findings=[{"severity": "INVALID", "title": "bad"}])
            rc_bi, out_bi, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", empty_dir, "--json"], gh_api=lambda _a: [bad_items_comment])
            lane_bi = json.loads(out_bi)["lanes"][0]
            self.assertEqual((rc_bi, lane_bi["findings_available"], lane_bi["findings_truncated"]), (0, False, True))
            # Newer inconclusive needs-codex-audit comment on the same SHA supersedes an earlier PASS comment.
            older_pass = {**_marker(sha=SHA_CURR, lane="codex", verdict="PASS", findings=[]), "id": 93, "created_at": "2026-12-11T02:00:00Z"}
            newer_unknown = {"id": 94, "user": {"login": "codex-audit-bot"}, "created_at": "2026-12-11T02:05:00Z", "body": f"## Codex audit\n\nHead SHA: `{SHA_CURR}`\n\nCodex Audit: UNKNOWN\n<!-- CODEX_AUDIT_STATE: needs-codex-audit -->\n"}
            rc_unk, out_unk, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", empty_dir, "--json"], gh_api=lambda _a: [older_pass, newer_unknown])
            lane_unk = json.loads(out_unk)["lanes"][0]
            self.assertEqual((rc_unk, lane_unk["verdict"], lane_unk["findings_available"], lane_unk["findings"]), (0, "UNKNOWN", False, []))
            # Newer workflow-published audit_publication.unavailable_notice() on the same SHA also supersedes an earlier PASS comment.
            unavail_art = Path(empty_dir) / "codex-unavailable.json"
            unavail_art.write_text(json.dumps({"repo": REPO, "pr_number": 1225, "head_sha_start": SHA_CURR, "head_sha_end": SHA_CURR, "verdict": "UNKNOWN", "quarantine_reason": "inconclusive"}), encoding="utf-8")
            unavail_body = audit_publication.unavailable_notice(unavail_art, "codex")
            self.assertIsNotNone(unavail_body)
            newer_unavail = {"id": 95, "user": {"login": "github-actions[bot]"}, "created_at": "2026-12-11T02:06:00Z", "body": unavail_body}
            rc_un, out_un, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", empty_dir, "--json"], gh_api=lambda _a: [older_pass, newer_unavail])
            lane_un = json.loads(out_un)["lanes"][0]
            self.assertEqual((rc_un, lane_un["verdict"], lane_un["findings_available"], lane_un["findings"]), (0, "UNKNOWN", False, []))

    def test_local_verdicts_fallback_missing_lane_and_preserve_newer_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_local(root, "20261211T000001Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:01Z", [{"finding_id": "F1", "severity": "P2", "file": "src/old.py", "line": 3, "title": "Older run"}])
            _write_local(root, "20261211T000005Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:05Z", [{"finding_id": "F2", "severity": "P1", "file": "/home/runner/private/secret.py", "line": 88, "title": "Leak in /home/runner/private/secret.py"}], extra={"source_run_id": 100, "source_run_attempt": 1})
            _write_local(root, "20261211T000009Z-codex-audit-blocked.claude-raw-output.json", "codex-audit", "PASS", "2026-12-11T00:00:09Z", [])
            _write_local(root, "20261211T000010Z-codex-audit-pass.json", "codex-audit", "PASS", "2026-12-11T00:00:10Z", [], sha=SHA_OLD, sha_dir=SHA_CURR[:16])
            _write_local(root, "20261211T000010Z-codex-audit-missing-start.json", "codex-audit", "PASS", "2026-12-11T00:00:10Z", [], head_sha_start="", sha_dir=SHA_CURR[:16])
            _write_local(root, "20261211T000010Z-codex-audit-drift.json", "codex-audit", "PASS", "2026-12-11T00:00:10Z", [], head_sha_start=SHA_OLD, sha_dir=SHA_CURR[:16])
            _write_local(root, "20261211T000012Z-codex-audit-overflow-ts.json", "codex-audit", "PASS", "9999-12-31T23:59:59-23:00", [], sha_dir=SHA_CURR[:16])
            _write_local(root, "20261211T000011Z-codex-audit-pass.json", "codex-audit", "PASS", "2026-12-11T00:00:11Z", [], pr=999, sha_dir=SHA_CURR[:16])
            _write_local(root, "20261211T000006Z-claude-audit-pass.json", "claude-audit", "PASS", "2026-12-11T00:00:06Z", [])

            rc, out, err = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--verdicts-dir", str(root), "--local-only", "--json"])
            data = json.loads(out)
            self.assertEqual((rc, err, data["ok"], data["source"]), (0, "", True, "local_verdicts"))
            self.assertEqual({e["lane"]: e["verdict"] for e in data["lanes"]}, {"claude": "PASS", "codex": "BLOCKED"})
            self.assertEqual(data["findings"][0]["file"], audit_publication.REDACTED_PATH)
            self.assertNotIn("/home/runner", out)
            self.assertNotIn(str(root), out)

            # Missing lane fallback: PR has codex only; --lane all pulls missing claude from local verdicts.
            f_pub = {"finding_id": "F5", "severity": "P1", "file": "src/x.py", "line": 7, "title": "Check null"}
            rc_m, out_m, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--verdicts-dir", str(root), "--json"], gh_api=lambda _a: [_pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=[f_pub])])
            data_m = json.loads(out_m)
            self.assertEqual((rc_m, data_m["source"], {e["lane"]: e["verdict"] for e in data_m["lanes"]}), (0, "local_verdicts", {"claude": "PASS", "codex": "BLOCKED"}))

            # Matching newer/same-time local artifact supplements metadata-only BLOCKED PR comment.
            meta_same = _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=None, created_at=1_796_947_205)
            rc_fb, out_fb, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root), "--json"], gh_api=lambda _a: [meta_same])
            self.assertEqual((rc_fb, json.loads(out_fb)["source"]), (0, "local_verdicts"))

            # Newer published BLOCKED metadata-only verdict must NOT be replaced by older local artifact or mismatched run_id/verdict.
            meta_newer = _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=None, created_at=1_796_950_000)
            meta_newer["body"] = audit_publication.render({**audit_publication.metadata(meta_newer["body"]), "source_run_id": 101}, {"id": 999, "head_sha": RUN_SHA}, 777)
            rc_p, out_p, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root), "--json"], gh_api=lambda _a: [meta_newer])
            data_p = json.loads(out_p)
            self.assertEqual((rc_p, data_p["source"], data_p["lanes"][0]["verdict"], data_p["lanes"][0]["findings_available"]), (0, "pr_comment", "BLOCKED", False))

            meta_claude_blk = _pub(pr=1225, sha=SHA_CURR, lane="claude", verdict="BLOCKED", findings=None, created_at=1_796_947_206)
            rc_mm, out_mm, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root), "--json"], gh_api=lambda _a: [meta_claude_blk])
            data_mm = json.loads(out_mm)
            self.assertEqual((rc_mm, data_mm["source"], data_mm["lanes"][0]["verdict"], data_mm["lanes"][0]["findings_available"]), (0, "pr_comment", "BLOCKED", False))

            # Metadata-only local BLOCKED artifact preserves findings_available=False and must not clobber published metadata-only verdict.
            with tempfile.TemporaryDirectory() as tmp2:
                root2 = Path(tmp2)
                _write_local(root2, "20261211T000012Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:12Z", [])
                rc_loc, out_loc, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root2), "--local-only", "--json"])
                data_loc = json.loads(out_loc)
                self.assertEqual((rc_loc, data_loc["lanes"][0]["verdict"], data_loc["lanes"][0]["findings_available"]), (0, "BLOCKED", False))
                rc_nc, out_nc, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root2), "--json"], gh_api=lambda _a: [meta_same])
                data_nc = json.loads(out_nc)
                self.assertEqual((rc_nc, data_nc["source"], data_nc["lanes"][0]["findings_available"]), (0, "pr_comment", False))

            # Out-of-range publication timestamp (2**50) must not crash or allow older/mismatched local override.
            meta_huge = _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=None, created_at=2**50)
            meta_huge["body"] = audit_publication.render({**audit_publication.metadata(meta_huge["body"]), "source_run_id": 102}, {"id": 999, "head_sha": RUN_SHA}, 777)
            rc_hg, out_hg, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root), "--json"], gh_api=lambda _a: [meta_huge])
            data_hg = json.loads(out_hg)
            self.assertEqual((rc_hg, data_hg["source"], data_hg["lanes"][0]["created_at"], data_hg["lanes"][0]["findings_available"]), (0, "pr_comment", None, False))

            # Undated local artifact must NOT replace a timestamped published verdict; context-bound local artifacts fail closed.
            with tempfile.TemporaryDirectory() as tmp3:
                root3 = Path(tmp3)
                _write_local(root3, "20261211T000012Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "", [{"finding_id": "F7", "severity": "P1", "file": "src/a.py", "line": 2, "title": "Undated"}])
                rc_ud, out_ud, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root3), "--json"], gh_api=lambda _a: [meta_same])
                data_ud = json.loads(out_ud)
                self.assertEqual((rc_ud, data_ud["source"], data_ud["lanes"][0]["findings_available"]), (0, "pr_comment", False))

                _write_local(root3, "20261211T000013Z-claude-audit-pass.json", "claude-audit", "PASS", "2026-12-11T00:00:13Z", [], comment_body="<!-- CODE_MOWER_CONTEXT_REVIEW: ctx -->")
                rc_cb, out_cb, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root3), "--local-only", "--json"])
                self.assertEqual((rc_cb, json.loads(out_cb)["error"]), (1, "CONTEXT_BOUND_ARTIFACT"))

            # Per-lane scan cap: >200 newer codex artifacts must not crowd out an older claude artifact.
            with tempfile.TemporaryDirectory() as tmp4:
                root4 = Path(tmp4)
                _write_local(root4, "20261211T000001Z-claude-audit-pass.json", "claude-audit", "PASS", "2026-12-11T00:00:01Z", [])
                for i in range(audit_findings.MAX_SCAN_FILES + 5):
                    _write_local(root4, f"20261211T01{i:04d}Z-codex-audit-pass.json", "codex-audit", "PASS", "2026-12-11T01:00:00Z", [])
                rc_cap, out_cap, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--verdicts-dir", str(root4), "--local-only", "--json"])
                self.assertEqual((rc_cap, sorted(e["lane"] for e in json.loads(out_cap)["lanes"])), (0, ["claude", "codex"]))

            # Same-run local artifact written 10s before direct PR comment supplements when bound body matches; earlier rerun attempt or edited comment without body match is rejected.
            with tempfile.TemporaryDirectory() as tmp5:
                root5 = Path(tmp5)
                base_direct_body = f"## Codex audit\n\nHead SHA: `{SHA_CURR}`\n<!-- CODE_MOWER_AUDIT_RUN: run_id=55555 -->\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"
                bound_direct_body = audit_findings.pr_comments.bind_actions_run_comment_id(base_direct_body, 88)
                _write_local(root5, "20261211T000010Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:10Z", [{"finding_id": "F8", "severity": "P1", "file": "src/run.py", "line": 9, "title": "Fix bug"}], comment_body=base_direct_body)
                _write_local(root5, "20261211T000030Z-codex-audit-pass.json", "codex-audit", "PASS", "2026-12-11T00:00:30Z", [], comment_body="<!-- CODE_MOWER_AUDIT_RUN: run_id=66666 -->")
                _write_local(root5, "20261211T000035Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:35Z", [{"finding_id": "F9", "severity": "P2", "file": "src/other.py", "line": 4, "title": "Other run"}], comment_body="<!-- CODE_MOWER_AUDIT_RUN: run_id=77777 -->")
                direct_same = {"id": 88, "user": {"login": "codex-audit-bot[bot]"}, "created_at": "2026-12-11T00:00:20Z", "body": bound_direct_body}
                direct_rerun_diff_body = {"id": 89, "user": {"login": "codex-audit-bot[bot]"}, "created_at": "2026-12-11T00:00:20Z", "body": f"## Codex audit rerun\n\nHead SHA: `{SHA_CURR}`\n<!-- CODE_MOWER_AUDIT_RUN: run_id=55555 comment_id=89 -->\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"}
                direct_edited = {"id": 90, "user": {"login": "codex-audit-bot[bot]"}, "created_at": "2026-12-11T00:00:05Z", "updated_at": "2026-12-11T00:00:50Z", "body": f"## Codex audit edited\n\nHead SHA: `{SHA_CURR}`\n<!-- CODEX_AUDIT_STATE: codex-audit-blocked -->\n"}
                rc_sr, out_sr, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root5), "--json"], gh_api=lambda _a: [direct_same])
                data_sr = json.loads(out_sr)
                self.assertEqual((rc_sr, data_sr["source"], [f["finding_id"] for f in data_sr["findings"]], data_sr["lanes"][0]["created_at"]), (0, "local_verdicts", ["F8"], "2026-12-11T00:00:20Z"))
                for stale_comment in (direct_rerun_diff_body, direct_edited):
                    rc_dr, out_dr, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root5), "--json"], gh_api=lambda _a, c=stale_comment: [c])
                    data_dr = json.loads(out_dr)
                    self.assertEqual((rc_dr, data_dr["source"], data_dr["lanes"][0]["findings_available"]), (0, "pr_comment", False))

                # Workflow rerun attempts: mismatched or missing local run_attempt (even with newer timestamp) must NOT supplement a published source_run_attempt.
                pub_r1 = {"verdict": "BLOCKED", "created_at": "2026-12-11T00:00:20Z", "findings_available": False}
                loc_old = {"verdict": "BLOCKED", "created_at": "2026-12-11T00:00:10Z", "findings_available": True}
                loc_new = {"verdict": "BLOCKED", "created_at": "2026-12-11T00:00:30Z", "findings_available": True}
                self.assertFalse(audit_findings._can_supplement_published(pub_r1, loc_old, pub_epoch=1_796_947_220, pub_run_id=55555, local_run_id=55555, pub_run_attempt=2, local_run_attempt=1))
                self.assertFalse(audit_findings._can_supplement_published(pub_r1, loc_new, pub_epoch=1_796_947_220, pub_run_id=55555, local_run_id=55555, pub_run_attempt=2, local_run_attempt=None))
                self.assertFalse(audit_findings._can_supplement_published(pub_r1, loc_new, pub_epoch=1_796_947_220, pub_run_id=55555, local_run_id=None, pub_run_attempt=1, local_run_attempt=None))
                self.assertFalse(audit_findings._can_supplement_published(pub_r1, loc_new, pub_run_id=55555, local_run_id=55555, pub_run_attempt=None, exact_comment_match=False))
                self.assertTrue(audit_findings._can_supplement_published(pub_r1, loc_old, pub_epoch=1_796_947_220, pub_run_id=55555, local_run_id=55555, pub_run_attempt=2, local_run_attempt=2))
                _write_local(root5, "20261211T000040Z-codex-audit-blocked.json", "codex-audit", "BLOCKED", "2026-12-11T00:00:40Z", [{"finding_id": "F10", "severity": "P1", "file": "src/r2.py", "line": 1, "title": "Rerun"}], extra={"source_run_id": 100, "source_run_attempt": 2})
                meta_att1 = _pub(pr=1225, sha=SHA_CURR, lane="codex", verdict="BLOCKED", findings=None, created_at=1_796_947_220)
                rc_att, out_att, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root5), "--json"], gh_api=lambda _a: [meta_att1])
                self.assertEqual((rc_att, json.loads(out_att)["source"], json.loads(out_att)["lanes"][0]["findings_available"]), (0, "pr_comment", False))

            # Truncated empty published PASS (finding_count=2, findings=[]) falls back to local verdicts and preserves published total=2 + truncated=True; metadata-only published PASS also consults local advisory findings.
            with tempfile.TemporaryDirectory() as tmp6:
                root6 = Path(tmp6)
                _write_local(root6, "20261211T000020Z-claude-audit-pass.json", "claude-audit", "PASS", "2026-12-11T00:00:20Z", [{"finding_id": "F11", "severity": "P3", "file": "src/note.py", "line": 3, "title": "Advisory note"}], extra={"source_run_id": 100, "source_run_attempt": 1})
                pub_trunc_pass = _pub(pr=1225, sha=SHA_CURR, lane="claude", verdict="PASS", findings=[], findings_total=2, findings_truncated=True, created_at=1_796_947_220)
                rc_tp, out_tp, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root6), "--json"], gh_api=lambda _a: [pub_trunc_pass])
                data_tp = json.loads(out_tp)
                self.assertEqual((rc_tp, data_tp["source"], [f["finding_id"] for f in data_tp["findings"]], data_tp["lanes"][0]["finding_count"], data_tp["lanes"][0]["findings_truncated"]), (0, "local_verdicts", ["F11"], 2, True))

                pub_meta_pass = _pub(pr=1225, sha=SHA_CURR, lane="claude", verdict="PASS", findings=None, created_at=1_796_947_220)
                rc_mp, out_mp, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root6), "--json"], gh_api=lambda _a: [pub_meta_pass])
                data_mp = json.loads(out_mp)
                self.assertEqual((rc_mp, data_mp["source"], [f["finding_id"] for f in data_mp["findings"]]), (0, "local_verdicts", ["F11"]))

                # Newer local UNKNOWN verdict must NOT silently fall back to an older PASS artifact.
                _write_local(root6, "20261211T000030Z-claude-audit-unknown.json", "claude-audit", "unknown", "2026-12-11T00:00:30Z", [])
                rc_uk, out_uk, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root6), "--local-only", "--json"])
                lane_uk = json.loads(out_uk)["lanes"][0]
                self.assertEqual((rc_uk, lane_uk["verdict"], lane_uk["findings_available"]), (0, "UNKNOWN", False))

            # Malformed local findings must not report false zero-finding PASS, and supplementing a published count>0 PASS with an empty local PASS must keep findings_available=False.
            with tempfile.TemporaryDirectory() as tmp7:
                root7 = Path(tmp7)
                _write_local(root7, "20261211T000020Z-codex-audit-pass.json", "codex-audit", "PASS", "2026-12-11T00:00:20Z", [{"severity": "INVALID", "title": "bad"}])
                rc_bad_loc, out_bad_loc, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "codex", "--verdicts-dir", str(root7), "--local-only", "--json"])
                lane_bad_loc = json.loads(out_bad_loc)["lanes"][0]
                self.assertEqual((rc_bad_loc, lane_bad_loc["verdict"], lane_bad_loc["findings"], lane_bad_loc["findings_truncated"], lane_bad_loc["findings_available"]), (0, "PASS", [], True, False))

                _write_local(root7, "20261211T000020Z-claude-audit-pass.json", "claude-audit", "PASS", "2026-12-11T00:00:20Z", [], extra={"source_run_id": 100, "source_run_attempt": 1})
                pub_count_pass = _pub(pr=1225, sha=SHA_CURR, lane="claude", verdict="PASS", findings=[], findings_total=2, findings_truncated=True, created_at=1_796_947_220)
                rc_ep, out_ep, _ = self._run(["--repo", REPO, "--pr", "1225", "--sha", SHA_CURR, "--lane", "claude", "--verdicts-dir", str(root7), "--json"], gh_api=lambda _a: [pub_count_pass])
                lane_ep = json.loads(out_ep)["lanes"][0]
                self.assertEqual((rc_ep, lane_ep["verdict"], lane_ep["finding_count"], lane_ep["findings_truncated"], lane_ep["findings_available"]), (0, "PASS", 2, True, False))

    def test_validation_gh_failures_and_cli_dispatch(self) -> None:
        for argv in (["--repo", "../evil", "--pr", "1", "--sha", SHA_CURR, "--local-only", "--json"], ["--repo", REPO, "--pr", "0", "--sha", SHA_CURR, "--local-only", "--json"], ["--repo", REPO, "--pr", "9" * 5000, "--sha", SHA_CURR, "--local-only", "--json"], ["--repo", REPO, "--pr", "abc", "--sha", SHA_CURR, "--local-only", "--json"], ["--repo", REPO, "--pr", "1", "--sha", "deadbeef", "--local-only", "--json"], ["--repo", REPO, "--pr", "1", "--local-only", "--json"], ["--repo", REPO, "--pr", "1", "--sha", SHA_CURR, "--lane", "bogus", "--local-only", "--json"]):
            rc, out, err = self._run(argv)
            self.assertEqual((rc, err, json.loads(out)["error"]), (1, "", "INVALID_INPUT"), msg=argv)

        with mock.patch.object(subprocess, "Popen", side_effect=FileNotFoundError("gh")):
            rc_nf, out_nf, _ = self._run(["--repo", REPO, "--pr", "1", "--sha", SHA_CURR, "--json"])
        self.assertEqual((rc_nf, json.loads(out_nf)["error"]), (1, "GH_NOT_FOUND"))

        with mock.patch.object(subprocess, "Popen", return_value=mock.Mock(stdout=io.BytesIO(b""), wait=mock.Mock(return_value=1), kill=mock.Mock())):
            rc_api, out_api, _ = self._run(["--repo", REPO, "--pr", "1", "--sha", SHA_CURR, "--json"])
        self.assertEqual((rc_api, json.loads(out_api)["error"]), (1, "GH_API_ERROR"))

        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with redirect_stdout(out):
                rc_cli = cli.main(["audit-findings", "--repo", REPO, "--pr", "1", "--sha", SHA_CURR, "--verdicts-dir", tmp, "--local-only", "--json"])
        self.assertEqual((rc_cli, json.loads(out.getvalue())["error"]), (1, "NO_VERDICTS_FOUND"))


if __name__ == "__main__":
    unittest.main()
