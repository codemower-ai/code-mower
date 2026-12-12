"""Unit tests for immutable delta audit envelope and fail-closed eligibility gate (#1250)."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import unittest
from unittest import mock

from code_mower import audit_publication, delta_envelope as de

BASE_1, BASE_2, HEAD_1, HEAD_2 = "1" * 40, "2" * 40, "a" * 40, "b" * 40
TS = "2026-04-01T12:00:00Z"


def _policy(**overrides: object) -> str:
    kw: dict[str, object] = dict(blocker_severities=("P0", "P1", "P2"), policy_version="v1", prompt_version="p1", audit_config={"lane": "claude", "strict": True})
    kw.update(overrides)
    return de.compute_policy_digest(**kw)  # type: ignore[arg-type]


def _envelope(**overrides: object) -> de.AuditEnvelope:
    kw: dict[str, object] = dict(
        base_sha=BASE_1, head_sha=HEAD_1, policy_digest=_policy(), lane="claude",
        blocker_severities=("P0", "P1", "P2"), finding_ids=("F1", "codex:89de0e492c4cd3d1c344"),
        findings_complete=True, verdict="BLOCKED", created_at=TS,
    )
    kw.update(overrides)
    return de.AuditEnvelope(**kw)  # type: ignore[arg-type]


def _signed_marker(raw: bytes) -> str:
    token = base64.urlsafe_b64encode(raw).decode("ascii")
    return f"<!-- {de.ENVELOPE_MARKER_NAME}: {token}.{hashlib.sha256(raw).hexdigest()} -->"


class PolicyDigestTests(unittest.TestCase):
    def test_determinism_and_sensitivity(self) -> None:
        cfg_a = {"b": 2, "a": {"y": [1, 2], "x": True}}
        cfg_b = {"a": {"x": True, "y": (1, 2)}, "b": 2}
        d1 = de.compute_policy_digest(blocker_severities=["P2", "p0", "P1", "P0"], policy_version="v1", prompt_version="p1", audit_config=cfg_a)
        d2 = de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version=" v1 ", prompt_version="p1 ", audit_config=cfg_b)
        self.assertEqual(d1, d2)
        self.assertRegex(d1, de.SHA256_RE)
        self.assertNotEqual(d1, de.compute_policy_digest(blocker_severities=("P0", "P1"), policy_version="v1", prompt_version="p1", audit_config=cfg_b))
        self.assertNotEqual(d1, de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v2", prompt_version="p1", audit_config=cfg_b))
        self.assertNotEqual(d1, de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1", prompt_version="p2", audit_config=cfg_b))
        self.assertNotEqual(d1, de.compute_policy_digest(blocker_severities=("P0", "P1", "P2"), policy_version="v1", prompt_version="p1", audit_config={"a": {"x": False, "y": [1, 2]}, "b": 2}))

    def test_rejects_invalid_policy_inputs(self) -> None:
        bad_calls = [
            dict(blocker_severities=(), policy_version="v1"),
            dict(blocker_severities="P0", policy_version="v1"),
            dict(blocker_severities=("P9",), policy_version="v1"),
            dict(blocker_severities=("P0",), policy_version="   "),
            dict(blocker_severities=("P0",), policy_version="v1", prompt_version=123),
            dict(blocker_severities=("P0",), policy_version="v1", audit_config=["not-a-dict"]),
            dict(blocker_severities=("P0",), policy_version="v1", audit_config={1: "bad-key"}),
            dict(blocker_severities=("P0",), policy_version="v1", audit_config={"n": float("nan")}),
            dict(blocker_severities=("P0",), policy_version="v1", audit_config={"obj": object()}),
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                de.compute_policy_digest(**kwargs)  # type: ignore[arg-type]


class AuditEnvelopeAndMarkerTests(unittest.TestCase):
    def test_immutable_canonical_and_roundtrip(self) -> None:
        env = _envelope(blocker_severities=("P2", "P0", "P1"))
        self.assertEqual((env.schema_version, env.blocker_severities), (de.SCHEMA_VERSION, ("P0", "P1", "P2")))
        self.assertEqual(de.AuditEnvelope.from_dict(env.to_dict()), env)
        self.assertIsInstance(hash(env), int)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            env.verdict = "PASS"  # type: ignore[misc]
        pass_env = _envelope(verdict="PASS", finding_ids=())
        self.assertEqual(de.AuditEnvelope.from_dict(pass_env.to_dict()), pass_env)

    def test_from_dict_rejects_malformed_missing_and_extra_fields(self) -> None:
        base = _envelope().to_dict()
        with self.assertRaises(ValueError):
            de.AuditEnvelope.from_dict(["not-a-dict"])
        for field in de.ENVELOPE_FIELDS:
            missing = {k: v for k, v in base.items() if k != field}
            with self.subTest(missing=field), self.assertRaises(ValueError):
                de.AuditEnvelope.from_dict(missing)
        with self.assertRaises(ValueError):
            de.AuditEnvelope.from_dict({**base, "unexpected": 1})
        mutations = [
            {"schema_version": "code_mower.deltaEnvelope.v2"}, {"base_sha": "A" * 40}, {"head_sha": "short"},
            {"policy_digest": "f" * 63}, {"lane": "Claude!"}, {"blocker_severities": []},
            {"blocker_severities": ["P0", "P0"]}, {"blocker_severities": "P0"},
            {"finding_ids": ["bad id"]}, {"finding_ids": ["F0"]}, {"finding_ids": ["secret_token_abc"]},
            {"finding_ids": ["claude:nothex!"]}, {"finding_ids": ["F1", "F1"]},
            {"finding_ids": [f"F{i}" for i in range(1, de.MAX_FINDING_IDS + 2)]},
            {"findings_complete": 1}, {"findings_complete": "true"}, {"findings_complete": None},
            {"verdict": "UNKNOWN"}, {"created_at": "2026-04-01T12:00:00"},
            {"created_at": "2026-04-01 12:00:00Z"}, {"created_at": "not-a-timestamp"},
        ]
        for patch in mutations:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                de.AuditEnvelope.from_dict({**base, **patch})
        env_ok = _envelope()
        with mock.patch.object(audit_publication, "contains_unsafe_finding_text", return_value=True):
            with self.assertRaises(ValueError):
                de.AuditEnvelope.from_dict(base)
            with self.assertRaises(ValueError):
                de.format_envelope_marker(env_ok)
        sentinel = "PRIVATE_SENTINEL_VALUE_999"
        for bad_payload in (
            {**base, "finding_ids": [sentinel]}, {**base, "blocker_severities": [sentinel]},
            {**base, "verdict": sentinel}, {**base, "schema_version": sentinel},
            {**base, "created_at": f"2026-04-01T{sentinel}Z"}, {**base, sentinel: 1},
        ):
            with self.subTest(bad_payload_keys=sorted(bad_payload)), self.assertRaises(ValueError) as ctx:
                de.AuditEnvelope.from_dict(bad_payload)
            self.assertNotIn(sentinel, str(ctx.exception))

    def test_marker_roundtrip_and_tamper_rejection(self) -> None:
        env = _envelope()
        marker = de.format_envelope_marker(env)
        self.assertEqual(de.parse_envelope_marker(f"### Verdict: BLOCKED\n\n{marker}\n"), env)
        token, digest = marker.split(": ", 1)[1].removesuffix(" -->").split(".")
        flipped_token = ("A" if token[0] != "A" else "B") + token[1:]
        flipped_digest = ("0" if digest[0] != "0" else "1") + digest[1:]
        dup_key_raw = json.dumps(env.to_dict()).replace('"lane":', '"lane":"claude","lane":', 1).encode("utf-8")
        missing_field = {k: v for k, v in env.to_dict().items() if k != "findings_complete"}
        non_bool_complete = {**env.to_dict(), "findings_complete": 1}
        bad_markers = [
            "", "no marker here", f"{marker}\n{marker}", f"CODE_MOWER_DELTA_ENVELOPE\n{marker}",
            f"<!-- {de.ENVELOPE_MARKER_NAME}: {flipped_token}.{digest} -->",
            f"<!-- {de.ENVELOPE_MARKER_NAME}: {token}.{flipped_digest} -->",
            f"<!-- {de.ENVELOPE_MARKER_NAME}: {token} -->",
            f"<!-- {de.ENVELOPE_MARKER_NAME}: !!!.{digest} -->",
            f"<!-- {de.ENVELOPE_MARKER_NAME}: {'A' * (de.MAX_MARKER_TOKEN_BYTES + 4)}.{digest} -->",
            _signed_marker(dup_key_raw), _signed_marker(json.dumps(missing_field).encode("utf-8")),
            _signed_marker(json.dumps(non_bool_complete).encode("utf-8")), _signed_marker(b"\xff\xfe"),
        ]
        for body in bad_markers:
            with self.subTest(body=body[:60]):
                self.assertIsNone(de.parse_envelope_marker(body))
        self.assertIsNone(de.parse_envelope_marker(None))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            de.format_envelope_marker("not-an-envelope")  # type: ignore[arg-type]


class DeltaEligibilityTests(unittest.TestCase):
    def _eval(self, **overrides: object) -> de.DeltaEligibility:
        kw: dict[str, object] = dict(
            prior_envelope=_envelope(), current_base_sha=BASE_1, current_head_sha=HEAD_2,
            current_policy_digest=_policy(), current_blocker_severities=("P0", "P1", "P2"),
            expected_lane="claude", delta_bytes=4_096, delta_files=3, is_ancestor=True,
        )
        kw.update(overrides)
        return de.evaluate_delta_eligibility(**kw)  # type: ignore[arg-type]

    def test_happy_path_and_exact_thresholds(self) -> None:
        res = self._eval(current_blocker_severities=["P2", "P0", "P1"])
        self.assertEqual((res.mode, res.is_delta, res.reason_code), ("delta", True, "ELIGIBLE_DELTA"))
        self.assertEqual((res.prior_head_sha, res.prior_finding_ids), (HEAD_1, ("F1", "codex:89de0e492c4cd3d1c344")))
        self.assertIn(HEAD_1[:12], res.reason)
        self.assertEqual(self._eval(delta_bytes=de.DEFAULT_MAX_DELTA_BYTES, delta_files=de.DEFAULT_MAX_DELTA_FILES).mode, "delta")
        self.assertEqual(self._eval(delta_bytes=0, delta_files=0).mode, "delta")

    def test_requires_lane_and_blocker_severities_arguments(self) -> None:
        base_kw: dict[str, object] = dict(
            prior_envelope=_envelope(), current_base_sha=BASE_1, current_head_sha=HEAD_2,
            current_policy_digest=_policy(), current_blocker_severities=("P0", "P1", "P2"),
            expected_lane="claude", delta_bytes=100, delta_files=1, is_ancestor=True,
        )
        for missing in ("expected_lane", "current_blocker_severities"):
            kw = {k: v for k, v in base_kw.items() if k != missing}
            with self.subTest(missing=missing), self.assertRaises(TypeError):
                de.evaluate_delta_eligibility(**kw)  # type: ignore[arg-type]

    def test_every_fail_closed_fallback_condition(self) -> None:
        corrupt = object.__new__(de.AuditEnvelope)
        object.__setattr__(corrupt, "schema_version", "tampered")
        cases: list[tuple[str, dict[str, object]]] = [
            ("MISSING_PRIOR_ENVELOPE", {"prior_envelope": None}),
            ("MALFORMED_PRIOR_ENVELOPE", {"prior_envelope": {"not": "an-envelope"}}),
            ("MALFORMED_PRIOR_ENVELOPE", {"prior_envelope": corrupt}),
            ("INVALID_CURRENT_INPUT", {"current_base_sha": "bad"}),
            ("INVALID_CURRENT_INPUT", {"current_head_sha": "bad"}),
            ("INVALID_CURRENT_INPUT", {"current_policy_digest": "bad"}),
            ("INVALID_THRESHOLDS", {"max_delta_bytes": -1}),
            ("INVALID_THRESHOLDS", {"max_delta_files": True}),
            ("INVALID_LANE", {"expected_lane": None}),
            ("INVALID_LANE", {"expected_lane": "Claude!"}),
            ("LANE_MISMATCH", {"expected_lane": "codex"}),
            ("INVALID_BLOCKER_SEVERITIES", {"current_blocker_severities": None}),
            ("INVALID_BLOCKER_SEVERITIES", {"current_blocker_severities": ()}),
            ("INVALID_BLOCKER_SEVERITIES", {"current_blocker_severities": "P0"}),
            ("INVALID_BLOCKER_SEVERITIES", {"current_blocker_severities": ("P0", "P0")}),
            ("INVALID_BLOCKER_SEVERITIES", {"current_blocker_severities": ("P9",)}),
            ("PRIOR_VERDICT_NOT_BLOCKED", {"prior_envelope": _envelope(verdict="PASS")}),
            ("BASE_SHA_CHANGED", {"current_base_sha": BASE_2}),
            ("POLICY_DIGEST_CHANGED", {"current_policy_digest": _policy(policy_version="v2")}),
            ("BLOCKER_SEVERITIES_CHANGED", {"current_blocker_severities": ("P0", "P1")}),
            ("SAME_HEAD_SHA", {"current_head_sha": HEAD_1}),
            ("HISTORY_NOT_ANCESTOR", {"is_ancestor": False}),
            ("HISTORY_NOT_ANCESTOR", {"is_ancestor": 1}),
            ("INVALID_DELTA_METRICS", {"delta_bytes": -1}),
            ("INVALID_DELTA_METRICS", {"delta_files": -1}),
            ("INVALID_DELTA_METRICS", {"delta_bytes": True}),
            ("INVALID_DELTA_METRICS", {"delta_files": False}),
            ("DELTA_BYTES_EXCEEDED", {"delta_bytes": de.DEFAULT_MAX_DELTA_BYTES + 1}),
            ("DELTA_FILES_EXCEEDED", {"delta_files": de.DEFAULT_MAX_DELTA_FILES + 1}),
            ("INCOMPLETE_PRIOR_FINDINGS", {"prior_envelope": _envelope(findings_complete=False)}),
            ("EMPTY_PRIOR_FINDINGS", {"prior_envelope": _envelope(finding_ids=())}),
        ]
        for expected_code, overrides in cases:
            with self.subTest(expected_code=expected_code, overrides=overrides):
                res = self._eval(**overrides)
                self.assertEqual((res.mode, res.is_delta, res.reason_code), ("full", False, expected_code))
                self.assertEqual((res.prior_head_sha, res.prior_finding_ids), (None, ()))
                self.assertTrue(res.reason)


if __name__ == "__main__":
    unittest.main()
