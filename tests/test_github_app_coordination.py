"""Unit tests for extracted github_app.coordination primitives and re-exports."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from code_mower import github_app
from code_mower.github_app import coordination, reconciler
from code_mower.github_app.coordination import (
    DEFAULT_DELIVERY_TTL_SECONDS,
    DEFAULT_MAX_DELIVERIES,
    DeliveryDeduplicator,
    EvaluationCoordinator,
    EvaluationKey,
    ReconciliationCheckpoint,
    _LatchSlot,
)
from code_mower.package_manifest import PACKAGE_FILES


class CoordinationExtractionTests(unittest.TestCase):
    def test_direct_imports_reexports_and_manifest_registration(self) -> None:
        for name in (
            "DEFAULT_DELIVERY_TTL_SECONDS",
            "DEFAULT_MAX_DELIVERIES",
            "DeliveryDeduplicator",
            "EvaluationCoordinator",
            "EvaluationKey",
            "ReconciliationCheckpoint",
            "_LatchSlot",
        ):
            self.assertIs(getattr(reconciler, name), getattr(coordination, name))
        self.assertIs(github_app.DeliveryDeduplicator, DeliveryDeduplicator)
        self.assertIs(github_app.EvaluationCoordinator, EvaluationCoordinator)
        self.assertIs(github_app.ReconciliationCheckpoint, ReconciliationCheckpoint)
        self.assertEqual((DEFAULT_DELIVERY_TTL_SECONDS, DEFAULT_MAX_DELIVERIES), (86_400, 10_000))
        self.assertIn("src/code_mower/github_app/coordination.py", {t for _, t, _ in PACKAGE_FILES})
        self.assertIsNotNone((EvaluationKey, _LatchSlot))

    def test_deduplicator_coordinator_and_checkpoint_smoke(self) -> None:
        now = [100.0]
        dedupe = DeliveryDeduplicator(max_entries=1, ttl_seconds=10, clock=lambda: now[0])
        self.assertFalse(dedupe.check_and_record("d1"))
        self.assertTrue(dedupe.check_and_record("d1"))
        dedupe.forget("d1")
        self.assertFalse(dedupe.check_and_record("d1"))

        coord = EvaluationCoordinator()
        started, release = threading.Event(), threading.Event()
        calls: list[int] = []

        def evaluate() -> str:
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                started.set()
                release.wait(timeout=2.0)
            return f"pass-{len(calls)}"

        results: dict[str, tuple[object, int, bool]] = {}
        key = ("acme/r", 1, "sha1")
        t1 = threading.Thread(target=lambda: results.__setitem__("t1", coord.run(key, evaluate)))
        t1.start()
        self.assertTrue(started.wait(timeout=2.0))
        t2 = threading.Thread(target=lambda: results.__setitem__("t2", coord.run(key, evaluate)))
        t2.start()
        deadline = time.monotonic() + 2.0
        while (slot := coord._active.get(key)) is not None and not slot.dirty and time.monotonic() < deadline:
            time.sleep(0.001)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual((results["t1"], results["t2"]), (("pass-2", 2, False), ("pass-2", 0, True)))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ckpt.json"
            ReconciliationCheckpoint(path=path, etags={"acme/r": '"e1"'}, open_prs_by_repo={"acme/r": [2, 1]}).save()
            loaded = ReconciliationCheckpoint.load(path)
            self.assertEqual(loaded.etags, {"acme/r": '"e1"'})
            self.assertEqual(loaded.open_prs_by_repo, {"acme/r": [1, 2]})

    def test_coordinator_run_with_trigger_propagates_and_clears_on_bare_coalesce(self) -> None:
        recorded_keys: list[EvaluationKey] = []

        class SubclassCoord(EvaluationCoordinator):
            def run(self, key: EvaluationKey, fn):
                recorded_keys.append(key)
                return super().run(key, fn)

        coord = SubclassCoord()
        key = ("acme/r", 9, "sha9")
        observed: list[object] = []
        started, release = threading.Event(), threading.Event()

        def evaluate() -> str:
            observed.append(coord.current_trigger("fallback"))
            if len(observed) == 1:
                started.set()
                release.wait(timeout=2.0)
            return f"pass-{len(observed)}"

        t1 = threading.Thread(target=lambda: coord.run_with_trigger(key, evaluate, trigger=("webhook", "d1")))
        t1.start()
        self.assertTrue(started.wait(timeout=2.0))
        t2 = threading.Thread(target=lambda: coord.run_with_trigger(key, evaluate, trigger=("webhook", "d2")))
        t2.start()
        deadline = time.monotonic() + 2.0
        while ((slot := coord._active.get(key)) is None or not slot.dirty) and time.monotonic() < deadline:
            time.sleep(0.001)
        release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        self.assertEqual(observed, [("webhook", "d1"), ("webhook", "d2")])
        self.assertEqual(recorded_keys, [key, key])

        # Bare run() coalescing into an active run_with_trigger() pass must NOT leak pass 1's trigger.
        observed.clear()
        started.clear()
        release.clear()
        t3 = threading.Thread(target=lambda: coord.run_with_trigger(key, evaluate, trigger=("webhook", "d3")))
        t3.start()
        self.assertTrue(started.wait(timeout=2.0))
        t4 = threading.Thread(target=lambda: coord.run(key, evaluate))
        t4.start()
        deadline = time.monotonic() + 2.0
        while ((slot := coord._active.get(key)) is None or not slot.dirty) and time.monotonic() < deadline:
            time.sleep(0.001)
        release.set()
        t3.join(timeout=2.0)
        t4.join(timeout=2.0)
        self.assertEqual(observed, [("webhook", "d3"), "fallback"])


if __name__ == "__main__":
    unittest.main()
