"""Unit tests for the API-only ephemeral PR diff collector."""

from __future__ import annotations

from http.client import IncompleteRead
import json
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any

from code_mower.managed_reviewer import HttpResponse, collect_api_pr_diff, redact_secrets

HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def _json_resp(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(status, json.dumps(payload).encode("utf-8"), headers or {})


def _make_pr_transport(
    pages: list[tuple[list[dict[str, Any]], dict[str, str] | None]],
    *,
    head_sha: str = HEAD_SHA,
    base_sha: str = BASE_SHA,
    repo_id: int = 998877,
    changed_files: int | None = None,
    second_head_sha: str | None = None,
    second_base_sha: str | None = None,
    files_status: int = 200,
) -> Any:
    total = sum(len(p[0]) for p in pages) if changed_files is None else changed_files
    meta_calls = 0

    def transport(method: str, url: str, headers: Any, body: Any, timeout: float) -> HttpResponse:
        nonlocal meta_calls
        if "/files" not in url:
            meta_calls += 1
            sha = second_head_sha if (meta_calls > 1 and second_head_sha) else head_sha
            bsha = second_base_sha if (meta_calls > 1 and second_base_sha) else base_sha
            return _json_resp({"head": {"sha": sha}, "base": {"sha": bsha, "repo": {"id": repo_id}}, "changed_files": total})
        if files_status != 200:
            return _json_resp({"message": "error"}, status=files_status)
        for idx, (items, hdrs) in enumerate(pages, start=1):
            if url.endswith(f"&page={idx}"):
                return _json_resp(items, headers=hdrs)
        return _json_resp([], status=404)

    return transport


class DiffCollectorTests(unittest.TestCase):
    def test_pagination_repo_id_skip_deleted_pure_rename_and_zero_disk_writes(self) -> None:
        page1 = [
            {"filename": "package-lock.json", "status": "modified", "patch": None},
            {"filename": "assets/logo.png", "status": "added"},
            {"filename": "vendor/lib/util.py", "status": "modified", "patch": None},
            {"filename": ".env.local", "status": "added", "patch": None},
            {"filename": "src/b.py", "status": "modified", "patch": "@@ -1 +1 @@\n-old\n+new", "additions": 1, "deletions": 1, "changes": 2},
            {"filename": "src/old.py", "status": "removed", "patch": "@@ -1 +0,0 @@\n-bye", "additions": 0, "deletions": 1, "changes": 1, "contents_url": f"https://api.github.com/repos/owner/repo/contents/src/old.py?ref={BASE_SHA}"},
        ]
        page2 = [
            {"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1,2 @@\n+x = 1\n+++ header_like", "additions": 2, "deletions": 0, "changes": 2},
            {"filename": "src/doc.md", "status": "modified", "patch": "@@ -1 +1 @@\n--- old_rule\n+++ new_rule", "additions": 1, "deletions": 1, "changes": 2},
            {"filename": "src/moved.py", "previous_filename": "src/orig.py", "status": "renamed", "patch": None, "additions": 0, "deletions": 0, "changes": 0},
            {"filename": "scripts/run.sh", "status": "modified", "patch": None, "additions": 0, "deletions": 0, "changes": 0},
        ]
        nxt = "https://api.github.com/repositories/998877/pulls/7/files?per_page=100&page=2"
        t1 = _make_pr_transport([(page1, {"Link": f'<{nxt}>; rel="next"'}), (page2, None)])
        t2 = _make_pr_transport([(page2 + page1, None)])

        with tempfile.TemporaryDirectory() as tmpdir:
            cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                first = collect_api_pr_diff(owner="owner", repo="repo", pr_number=7, head_sha=HEAD_SHA, transport=t1)
                second = collect_api_pr_diff(owner="owner", repo="repo", pr_number=7, head_sha=HEAD_SHA, transport=t2)
                self.assertEqual(list(Path(tmpdir).iterdir()), [])
            finally:
                os.chdir(cwd)
        self.assertEqual((first.status, first.reason, first.skipped_files, len(first.files)), ("complete", None, 4, 6))
        self.assertEqual(first.head_sha, HEAD_SHA)
        self.assertTrue(first.diff_identity and first.diff_identity == second.diff_identity)

    def test_completeness_drift_truncation_rename_nul_and_bad_pagination(self) -> None:
        other_repo = "https://api.github.com/repositories/111111/pulls/1/files?per_page=100&page=2"
        one_add = {"additions": 1, "deletions": 0, "changes": 1}
        cases: list[tuple[str, dict[str, Any], Any]] = [
            ("omitted_patch", {}, _make_pr_transport([([{"filename": "src/app.py", "status": "modified", "patch": None, **one_add}], None)])),
            ("omitted_patch", {}, _make_pr_transport([([{"filename": "src/app.py", "status": "modified", "patch": "@@ -1 +1 @@\n+x"}], None)])),
            ("omitted_patch", {}, _make_pr_transport([([{"filename": "src/app.py", "status": "modified", "patch": "@@ -1 +1 @@\n+only_one", "additions": 5, "deletions": 0, "changes": 5}], None)])),
            ("diff_too_large", {}, _make_pr_transport([([], None)], changed_files=1, files_status=406)),
            ("diff_too_large", {"max_diff_bytes": 20}, _make_pr_transport([([{"filename": "src/a.py", "status": "modified", "patch": "@@ -0,0 +1 @@\n+" + "x" * 40, **one_add}], None)])),
            ("too_many_files", {"max_files": 1}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}, {"filename": "src/b.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+b", **one_add}], None)])),
            ("token_cap_exceeded", {"max_input_tokens": 5}, _make_pr_transport([([{"filename": "src/a.py", "status": "modified", "patch": "@@ -0,0 +1 @@\n+" + "z" * 100, **one_add}], None)])),
            ("too_many_files", {}, _make_pr_transport([([], None)], changed_files=3001)),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}], None)], changed_files=2)),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}], None)], second_head_sha="c" * 40)),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}], None)], second_base_sha="d" * 40)),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a\x00b", **one_add}], None)])),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": ".env.prod", "previous_filename": "src/cfg.py", "status": "renamed", "patch": "@@ -1 +1 @@\n+x", **one_add}], None)])),
            ("omitted_patch", {}, _make_pr_transport([([{"filename": "vendor/a.py", "previous_filename": "src/a.py", "status": "renamed", "patch": None, **one_add}], None)])),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}], {"Link": f'<{other_repo}>; rel="next"'})], changed_files=2)),
            ("diff_unavailable", {}, _make_pr_transport([([{"filename": "src/a.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+a", **one_add}], {"Link": '<https://[bad/url>; rel="next"'})], changed_files=2)),
        ]
        for expected, kw, transport in cases:
            with self.subTest(expected=expected, kw=kw):
                res = collect_api_pr_diff(owner="owner", repo="repo", pr_number=1, head_sha=HEAD_SHA, transport=transport, **kw)
                self.assertEqual((res.status, res.reason, res.files, res.diff_identity), ("incomplete", expected, (), None))

        err = collect_api_pr_diff(owner="owner", repo="repo", pr_number=1, head_sha=HEAD_SHA, transport=lambda *_: (_ for _ in ()).throw(IncompleteRead(b"x")))
        self.assertEqual((err.status, err.reason), ("incomplete", "diff_unavailable"))

    def test_secret_redaction_pem_indented_truncated_and_no_code_hiding(self) -> None:
        secrets = ("ghp_" + "A" * 36, "github_pat_" + "B" * 30, "sk-ant-" + "C" * 24, "sk-proj-" + "D" * 24, "AKIA" + "9" * 16, "Bearer " + "E" * 24)
        indented_pem = (
            "+    " + "-" * 5 + "BEGIN RSA PRIVATE KEY" + "-" * 5 + "\n"
            "+    " + "M" * 200 + "\n"
            "+    YWJjZGVmZ2hp\n"
            "+    " + "-" * 5 + "END RSA PRIVATE KEY" + "-" * 5 + "\n"
            "+    " + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+    MIIEowIBAAKCAQEA012345==\n"
        )
        patch = "\n".join(f"+v = '{s}'" for s in secrets) + "\n" + indented_pem
        redacted, count = redact_secrets(patch)
        self.assertGreaterEqual(count, 8)
        for raw in (*secrets[:5], "E" * 24, "M" * 200, "YWJjZGVmZ2hp", "MIIEowIBAAKCAQEA012345=="):
            self.assertNotIn(raw, redacted)

        spoofed = "+evil_before(); # " + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n+someLongIdentifierName\n+backdoor_exec(user_input)\n+" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "; evil_after()"
        spoofed_redacted = redact_secrets(spoofed)[0]
        for kept in ("evil_before()", "someLongIdentifierName", "backdoor_exec(user_input)", "evil_after()"):
            self.assertIn(kept, spoofed_redacted)
        self.assertIn("added_code_line_12345678", redact_secrets("+Bearer\n+added_code_line_12345678")[0])

        # Code before a PEM END marker must be preserved while PEM key bodies/tails remain redacted.
        end_code = (
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+hidden_before_end(); # " + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "\n"
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+before_and_after(); # " + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "; after_end()\n"
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+MIIEowIBAAKCAQEA012345==" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "; keep_tail()\n"
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+" + "M" * 64 + "\n"
            "+YWJjZGVmZ2hp" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "\n"
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+nested_before(); key2 = '" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "SECRET_INNER_KEY" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "'\n"
            "+" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "; next_key = '" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "\n"
            "+MIIEowIBAAKCAQEA999999==\n"
            "+" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "'\n"
        )
        end_redacted, end_count = redact_secrets(end_code)
        self.assertGreaterEqual(end_count, 8)
        for kept in ("hidden_before_end()", "before_and_after()", "after_end()", "keep_tail()", "nested_before()", "next_key ="):
            self.assertIn(kept, end_redacted)
        for stripped in ("MIIEowIBAAKCAQEA012345==", "M" * 64, "YWJjZGVmZ2hp", "SECRET_INNER_KEY", "MIIEowIBAAKCAQEA999999==", "END PRIVATE KEY"):
            self.assertNotIn(stripped, end_redacted)

        multi_inline = (
            "+a = '" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "S1" + "-" * 5 + "END PRIVATE KEY" + "-" * 5
            + "'; mid_call(); b = '" + "-" * 5 + "BEGIN PRIVATE KEY" + "-" * 5 + "S2" + "-" * 5 + "END PRIVATE KEY" + "-" * 5 + "'"
        )
        multi_redacted, multi_count = redact_secrets(multi_inline)
        self.assertEqual(multi_count, 2)
        self.assertIn("mid_call()", multi_redacted)
        for stripped in ("S1", "S2"):
            self.assertNotIn(stripped, multi_redacted)

        # Quoted / concatenated / escaped private-key body on END line is redacted while surrounding code stays visible.
        quoted_pem = (
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+code_keep(); secret_val = "MIIEowIBAAKCAQEA012345==\\n' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '"; tail_keep()\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+MIIEowIBAAKCAQEA01234567' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+varName="' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '"; after_var()\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+esc_keep(); k = "' + "R" * 64 + '\\nYWJjZGVmZ2hp\\n' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '"\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+concat_keep(); c = "MIIEowIBAAKCAQEA" + "0123456789abcdef" + "' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '"\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+\\nMIIEowIBAAKCAQEA012345==\\n' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+"Proc-Type: " + keep_quoted_body_expr() + ""\n'
            '+' + "-" * 5 + 'BEGIN PRIVATE KEY' + "-" * 5 + '\n'
            '+' + "\\n" * 4000 + 'linear_keep(); ' + "-" * 5 + 'END PRIVATE KEY' + "-" * 5 + '\n'
        )
        quoted_redacted, _ = redact_secrets(quoted_pem)
        for kept in ("code_keep()", "tail_keep()", "varName=", "after_var()", "esc_keep()", "concat_keep()", "keep_quoted_body_expr()", "linear_keep()"):
            self.assertIn(kept, quoted_redacted)
        for stripped in ("R" * 64, "YWJjZGVmZ2hp", "MIIEowIBAAKCAQEA012345==", "MIIEowIBAAKCAQEA01234567", "MIIEowIBAAKCAQEA", "0123456789abcdef"):
            self.assertNotIn(stripped, quoted_redacted)


if __name__ == "__main__":
    unittest.main()
