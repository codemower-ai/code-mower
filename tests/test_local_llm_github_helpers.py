import unittest
from unittest import mock

from code_mower import local_llm_audit_pr


class LocalLlmGitHubHelperTests(unittest.TestCase):
    def test_fetch_pull_request_delegates_to_shared_helper(self) -> None:
        with mock.patch.object(
            local_llm_audit_pr,
            "_fetch_pull_request",
            return_value={"number": 12},
        ) as fetch:
            payload = local_llm_audit_pr.fetch_pull_request("owner/repo", 12, token="ghs_token")

        self.assertEqual(payload, {"number": 12})
        fetch.assert_called_once_with("owner/repo", 12, token="ghs_token")

    def test_fetch_pull_request_rejects_non_object_payload(self) -> None:
        with mock.patch.object(local_llm_audit_pr, "_fetch_pull_request", return_value=[]):
            with self.assertRaisesRegex(ValueError, "pull request response was not an object"):
                local_llm_audit_pr.fetch_pull_request("owner/repo", 12, token="ghs_token")

    def test_fetch_pr_files_preserves_legacy_cap(self) -> None:
        with mock.patch.object(
            local_llm_audit_pr,
            "_fetch_pull_request_files",
            return_value=[{"filename": "x.py"}],
        ) as fetch_files:
            files = local_llm_audit_pr.fetch_pr_files("owner/repo", 12, token="ghs_token")

        self.assertEqual(files, [{"filename": "x.py"}])
        fetch_files.assert_called_once_with(
            "owner/repo",
            12,
            token="ghs_token",
            max_pages=5,
            per_page=100,
        )

    def test_fetch_file_content_encodes_path_and_ref(self) -> None:
        path = "a.py?ref=main&x="
        meta = {"type": "file", "path": path, "encoding": "base64", "content": "aGk="}
        with mock.patch.object(local_llm_audit_pr, "_gh_request", return_value=meta) as req:
            content = local_llm_audit_pr.fetch_file_content(
                "owner/repo", path, "abc123", token="ghs_token"
            )

        self.assertEqual(content, b"hi")
        url = req.call_args.args[1]
        self.assertEqual(url, "/repos/owner/repo/contents/a.py%3Fref%3Dmain%26x%3D?ref=abc123")

    def test_fetch_file_content_encodes_hash_and_keeps_directories(self) -> None:
        path = "src/a b#frag.py"
        meta = {"type": "file", "path": path, "encoding": "base64", "content": ""}
        with mock.patch.object(local_llm_audit_pr, "_gh_request", return_value=meta) as req:
            local_llm_audit_pr.fetch_file_content("owner/repo", path, "x&y=z", token="t")

        self.assertEqual(
            req.call_args.args[1],
            "/repos/owner/repo/contents/src/a%20b%23frag.py?ref=x%26y%3Dz",
        )

    def test_fetch_file_content_rejects_mismatched_response_path(self) -> None:
        meta = {"type": "file", "path": "app.py", "encoding": "base64", "content": "aGk="}
        with mock.patch.object(local_llm_audit_pr, "_gh_request", return_value=meta):
            content = local_llm_audit_pr.fetch_file_content(
                "owner/repo", "evil/../app.py", "abc123", token="t"
            )

        self.assertIsNone(content)


if __name__ == "__main__":
    unittest.main()
