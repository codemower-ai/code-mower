"""Regression tests for HTTPError resource cleanup in audit_labeler_lib."""
from __future__ import annotations

import gc
import io
import unittest
import urllib.error
import warnings
import weakref
from unittest.mock import patch

from code_mower import audit_labeler_lib


class GitHubRequestHttpErrorCleanupTests(unittest.TestCase):
    def test_github_request_closes_http_error_on_allow_missing_404(self) -> None:
        fp = io.BytesIO(b'{"message": "Not Found"}')
        exc = urllib.error.HTTPError(
            "https://api.github.com/repos/owner/repo/issues/42/labels/foo",
            404,
            "Not Found",
            {},
            fp,
        )
        exc_ref = weakref.ref(exc)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with patch(
                "code_mower.audit_labeler_lib.urllib.request.urlopen",
                side_effect=exc,
            ):
                result = audit_labeler_lib.github_request(
                    "DELETE",
                    "/repos/owner/repo/issues/42/labels/foo",
                    token="fixture",
                    allow_missing=True,
                )
            self.assertIsNone(result)
            self.assertTrue(exc.closed)
            self.assertTrue(fp.closed)
            del exc
            gc.collect()
        self.assertIsNone(exc_ref())
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_github_request_closes_http_error_on_error_response(self) -> None:
        for code, msg, allow_missing in (
            (502, "fixture unavailable", False),
            (502, "fixture unavailable", True),
            (404, "Not Found", False),
        ):
            with self.subTest(code=code, allow_missing=allow_missing):
                fp = io.BytesIO(b'{"message": "upstream failure"}')
                exc = urllib.error.HTTPError(
                    "https://api.github.com/repos/owner/repo/issues/42/comments",
                    code,
                    msg,
                    {},
                    fp,
                )
                exc_ref = weakref.ref(exc)
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always", ResourceWarning)
                    with (
                        patch(
                            "code_mower.audit_labeler_lib.urllib.request.urlopen",
                            side_effect=exc,
                        ),
                        self.assertRaises(audit_labeler_lib.GitHubRequestError) as raised,
                    ):
                        audit_labeler_lib.github_request(
                            "GET",
                            "/repos/owner/repo/issues/42/comments",
                            token="fixture",
                            allow_missing=allow_missing,
                        )
                    self.assertEqual(raised.exception.code, code)
                    self.assertEqual(
                        raised.exception.response_body, '{"message": "upstream failure"}'
                    )
                    self.assertIs(raised.exception.__cause__, exc)
                    self.assertTrue(exc.closed)
                    self.assertTrue(fp.closed)
                    del raised
                    del exc
                    gc.collect()
                self.assertIsNone(exc_ref())
                resource_warnings = [
                    w for w in caught if issubclass(w.category, ResourceWarning)
                ]
                self.assertEqual(resource_warnings, [])


if __name__ == "__main__":  # pragma: no cover - direct execution
    unittest.main()
