import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from code_mower import audit_labeler_lib as lib
from code_mower.audit_labeler_lib import (
    CommentHistoryError,
    GitHubCommentPage,
    GitHubToken,
    fetch_issue_comments,
    lineage_history,
)
from code_mower.builder_lineage import ContractError


def page_payload(items):
    raw = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode()
    return GitHubCommentPage(items, len(raw))


class CommentHistoryTests(unittest.TestCase):
    def comments(self, count=64, body_bytes=5_000):
        return [
            {"id": index, "body": "x" * body_bytes, "user": {"login": "fixture"}}
            for index in range(1, count + 1)
        ]

    def fetcher(self, comments, calls):
        def fetch(page, size):
            calls.append((page, size))
            start = (page - 1) * size
            return page_payload(comments[start:start + size])
        return fetch

    def test_history_larger_than_private_context_limit_is_complete_and_stable(self):
        comments = self.comments()
        calls = []
        restored = lineage_history(self.fetcher(comments, calls), return_raw=True)
        self.assertGreater(len(json.dumps(comments).encode()), 256 * 1024)
        self.assertEqual(len(restored), 64)
        self.assertEqual(calls, [(1, 100), (1, 100)])

    def test_oversized_pages_halve_and_restart_without_omission_or_duplication(self):
        comments = self.comments()
        calls = []
        restored = lineage_history(
            self.fetcher(comments, calls),
            max_response_bytes=50_000,
            max_total_bytes=2_000_000,
            return_raw=True,
        )
        self.assertEqual([item["id"] for item in restored], list(range(1, 65)))
        self.assertEqual(calls[:5], [(1, 100), (1, 50), (1, 25), (1, 12), (1, 6)])
        self.assertEqual(len({item["id"] for item in restored}), len(restored))

    def test_individual_response_total_item_and_duplicate_budgets_are_distinct(self):
        one = self.comments(1, body_bytes=1_000)
        with self.assertRaisesRegex(CommentHistoryError, "One GitHub comment"):
            lineage_history(
                self.fetcher(one, []), max_response_bytes=500,
                max_total_bytes=20_000, return_raw=True,
            )
        with self.assertRaisesRegex(CommentHistoryError, "total-byte"):
            lineage_history(
                self.fetcher(self.comments(), []), max_response_bytes=100_000,
                max_total_bytes=100_000, return_raw=True,
            )
        with self.assertRaisesRegex(CommentHistoryError, "item budget"):
            lineage_history(
                self.fetcher(self.comments(3, body_bytes=1), []), page_size=2,
                max_pages=1, return_raw=True,
            )
        duplicate = self.comments(2, body_bytes=1)
        duplicate[1]["id"] = duplicate[0]["id"]
        with self.assertRaisesRegex(CommentHistoryError, "duplicate ids"):
            lineage_history(self.fetcher(duplicate, []), return_raw=True)

    def test_mutation_between_complete_reads_fails_closed(self):
        comments = self.comments(2, body_bytes=1)
        calls = 0

        def fetch(page, size):
            nonlocal calls
            calls += 1
            current = json.loads(json.dumps(comments))
            if calls > 1:
                current[0]["body"] = "changed"
            return page_payload(current)

        with self.assertRaisesRegex(CommentHistoryError, "changed"):
            lineage_history(fetch, return_raw=True)

    def test_single_transient_append_or_edit_recovers_with_drift_retry(self):
        base = self.comments(2, body_bytes=1)
        appended = base + [{"id": 3, "body": "bot verdict", "user": {"login": "fixture"}}]
        edited = json.loads(json.dumps(base))
        edited[0]["body"] = "updated"
        for label, mutated in (("append", appended), ("edit", edited)):
            with self.subTest(case=label):
                calls, sleeps = [], []
                snapshots = [base, mutated, mutated, mutated]

                def fetch(page, size, _calls=calls, _snaps=snapshots):
                    idx = min(len(_calls), len(_snaps) - 1)
                    _calls.append((page, size))
                    return page_payload(json.loads(json.dumps(_snaps[idx])))

                restored = lineage_history(
                    fetch, return_raw=True, drift_retries=1,
                    drift_retry_delay_seconds=0.5, sleep=sleeps.append,
                )
                self.assertEqual([c["id"] for c in restored], [c["id"] for c in mutated])
                self.assertEqual(restored[0]["body"], mutated[0]["body"])
                self.assertEqual(sleeps, [0.5])
                self.assertEqual(len(calls), 4)

    def test_adaptive_restart_omission_recovers_with_drift_retry(self):
        c1 = {"id": 1, "body": "a" * 300, "user": {"login": "fixture"}}
        c2 = {"id": 2, "body": "b" * 300, "user": {"login": "fixture"}}
        c3 = {"id": 3, "body": "c" * 300, "user": {"login": "fixture"}}
        sleeps = []
        calls = 0

        def fetch(page, size):
            nonlocal calls
            calls += 1
            # Attempt 0: page 1 (size 2) succeeds with [c1, c2], page 2 oversized triggers halve to size=1;
            # on size=1 restart, c2 was deleted -> omitted-id drift.
            if calls == 1:
                return page_payload([c1, c2])
            if calls == 2:
                return GitHubCommentPage([c3], 900)
            if calls == 3:
                return page_payload([c1])
            if calls == 4:
                return page_payload([])
            # Attempt 1: stable [c1] across both passes.
            return page_payload([c1])

        restored = lineage_history(
            fetch, page_size=2, max_response_bytes=800, max_total_bytes=20_000,
            return_raw=True, drift_retries=1, drift_retry_delay_seconds=0.25, sleep=sleeps.append,
        )
        self.assertEqual([c["id"] for c in restored], [1])
        self.assertEqual(sleeps, [0.25])

    def test_persistent_drift_fails_closed_after_retry_cap(self):
        calls, sleeps = [], []

        def fetch(page, size):
            calls.append((page, size))
            return page_payload([{"id": 1, "body": f"v{len(calls)}", "user": {"login": "fixture"}}])

        with self.assertRaisesRegex(CommentHistoryError, "changed"):
            lineage_history(
                fetch, return_raw=True, drift_retries=1,
                drift_retry_delay_seconds=0.5, sleep=sleeps.append,
            )
        self.assertEqual(sleeps, [0.5])
        self.assertEqual(len(calls), 4)

    def test_non_drift_errors_never_retry_even_with_drift_retries_enabled(self):
        cases = (
            ("unreadable", lambda p, s: page_payload({"not": "a list"}), "unreadable", {}),
            ("oversized_count", lambda p, s: page_payload(self.comments(3, body_bytes=1)),
             "requested item count", {"page_size": 2}),
            ("request_budget", lambda p, s: page_payload(
                [{"id": (p - 1) * s + i + 1, "body": "x", "user": {"login": "f"}} for i in range(s)]
            ), "request-page budget", {"page_size": 2, "max_pages": 1, "max_items": 100}),
            ("duplicate_ids", lambda p, s: page_payload(
                [{"id": 1, "body": "a", "user": {"login": "f"}}, {"id": 1, "body": "a", "user": {"login": "f"}}]
            ), "duplicate ids", {}),
        )
        for name, fn, pattern, kwargs in cases:
            with self.subTest(case=name):
                calls, sleeps = [], []

                def tracked(page, size, _fn=fn, _calls=calls):
                    _calls.append((page, size))
                    return _fn(page, size)

                with self.assertRaisesRegex(CommentHistoryError, pattern):
                    lineage_history(
                        tracked, return_raw=True, drift_retries=1,
                        drift_retry_delay_seconds=0.5, sleep=sleeps.append, **kwargs,
                    )
                self.assertEqual(sleeps, [])
                if name == "request_budget":
                    self.assertEqual(len(calls), 12)
                else:
                    self.assertEqual(len(calls), 1)

        # Oversized page during stable reread must fail closed without retrying.
        reread_calls, reread_sleeps = [], []

        def fetch_oversized_reread(page, size):
            reread_calls.append((page, size))
            if len(reread_calls) == 1:
                return page_payload(self.comments(1, body_bytes=10))
            return GitHubCommentPage(self.comments(1, body_bytes=10), 1_000)

        with self.assertRaisesRegex(CommentHistoryError, "changed during stable reread"):
            lineage_history(
                fetch_oversized_reread, max_response_bytes=500, max_total_bytes=20_000,
                return_raw=True, drift_retries=1, drift_retry_delay_seconds=0.5,
                sleep=reread_sleeps.append,
            )
        self.assertEqual(reread_sleeps, [])
        self.assertEqual(len(reread_calls), 2)

        # Duplicate IDs (same-page or cross-page) appearing after an edited comment
        # on reread must fail closed immediately as duplicate IDs without retrying.
        c1_v1 = {"id": 1, "body": "v1", "user": {"login": "f"}}
        c1_v2 = {"id": 1, "body": "v2", "user": {"login": "f"}}
        c2 = {"id": 2, "body": "ok", "user": {"login": "f"}}
        for dup_case, psize, seq in (
            ("same_page", 10, [[c1_v1, c2], [c1_v2, c1_v2]]),
            ("cross_page", 2, [[c1_v1, c2], [], [c1_v2, c2], [c1_v2]]),
        ):
            with self.subTest(dup_after_edit=dup_case):
                d_calls, d_sleeps = [], []

                def fetch_dup(page, size, _seq=seq, _calls=d_calls):
                    idx = len(_calls)
                    _calls.append((page, size))
                    return page_payload(_seq[min(idx, len(_seq) - 1)])

                with self.assertRaisesRegex(CommentHistoryError, "duplicate ids"):
                    lineage_history(
                        fetch_dup, page_size=psize, return_raw=True,
                        drift_retries=1, drift_retry_delay_seconds=0.5, sleep=d_sleeps.append,
                    )
                self.assertEqual(d_sleeps, [])
                self.assertEqual(len(d_calls), len(seq))

        # Drift observed before an oversized-page adaptive restart must remain detected
        # even if the comment reverts to its initial value on a subsequent restart.
        r_calls = 0

        def fetch_flap(page, size):
            nonlocal r_calls
            r_calls += 1
            if r_calls == 1:
                return page_payload([c1_v1, c2, {"id": 3, "body": "c", "user": {"login": "f"}}, {"id": 4, "body": "d", "user": {"login": "f"}}])
            if r_calls == 2:
                return GitHubCommentPage([{"id": 5, "body": "e", "user": {"login": "f"}}], 900)
            if r_calls == 3:
                return page_payload([c1_v2, c2])
            if r_calls == 4:
                return GitHubCommentPage([{"id": 5, "body": "e", "user": {"login": "f"}}], 900)
            return page_payload([c1_v1] if page == 1 else ([c2] if page == 2 else []))

        with self.assertRaisesRegex(CommentHistoryError, "changed during pagination"):
            lineage_history(
                fetch_flap, page_size=4, max_response_bytes=800, max_total_bytes=20_000,
                return_raw=True, drift_retries=0,
            )

    def test_drift_retry_validation_and_fetch_issue_comments_forwarding(self):
        noop = self.fetcher(self.comments(1, body_bytes=1), [])
        for bad_kwargs in (
            {"drift_retries": -1},
            {"drift_retries": True},
            {"drift_retries": 4},
            {"drift_retry_delay_seconds": -0.1},
            {"drift_retry_delay_seconds": float("nan")},
            {"drift_retry_delay_seconds": True},
            {"sleep": "not-callable"},
        ):
            with self.subTest(bad_kwargs=bad_kwargs), self.assertRaises(ContractError):
                lineage_history(noop, return_raw=True, **bad_kwargs)

        base = self.comments(1, body_bytes=1)
        next_snap = base + [{"id": 2, "body": "later", "user": {"login": "fixture"}}]
        snaps = [page_payload(base), page_payload(next_snap), page_payload(next_snap), page_payload(next_snap)]
        sleeps = []
        with mock.patch.object(lib, "github_request_with_fallback", side_effect=snaps):
            restored = fetch_issue_comments(
                "owner/repo", 7, tokens=(GitHubToken("GITHUB_TOKEN", "tok"),),
                page_cap=5, drift_retries=1, drift_retry_delay_seconds=0.5, sleep=sleeps.append,
            )
        self.assertEqual([c["id"] for c in restored], [1, 2])
        self.assertEqual(sleeps, [0.5])

    def test_long_history_reaches_both_independent_local_audit_boundaries(self):
        from lineage_consumer_fixtures import REPO, complete_pr, policy, wrapper_boundary

        history = self.comments()
        for lane in ("codex", "claude"):
            with self.subTest(lane=lane), tempfile.TemporaryDirectory() as directory:
                pr = complete_pr(branch="human/topic", labels=[])
                pr["head"]["repo"] = {"full_name": REPO}
                self.assertTrue(
                    wrapper_boundary(Path(directory) / "repo", lane, policy({}), pr, history)
                )


if __name__ == "__main__":
    unittest.main()
