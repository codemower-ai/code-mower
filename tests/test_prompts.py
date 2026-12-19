from __future__ import annotations

import unittest

from code_mower import prompts


class PromptDoctrineTests(unittest.TestCase):
    def test_base_audit_lens_requires_base_tree_check_before_missing_file_claim(self) -> None:
        prompt = prompts.load_review_prompt(("base-audit",))
        normalized_prompt = " ".join(prompt.split())

        self.assertIn("already exists in the base tree", normalized_prompt)
        self.assertIn("surrounding checkout context", normalized_prompt)
        self.assertIn("acknowledged by decision <id>", normalized_prompt)
        self.assertIn("never block on it", normalized_prompt)
        self.assertIn("contradict a prior verdict", normalized_prompt)

    def test_commerce_scaffold_lenses_guard_shared_sandbox_namespaces(self) -> None:
        prompt = prompts.load_review_prompt(("security-threat-model", "operability"))
        normalized_prompt = " ".join(prompt.split())

        self.assertIn("sandbox/test credentials can share object-id namespaces", normalized_prompt)
        self.assertIn("live parent-account namespaces", normalized_prompt)
        self.assertIn("read existing resources before create", normalized_prompt)
        self.assertIn("idempotency keys", normalized_prompt)

    def test_base_audit_lens_defines_p2_vs_advisory_p3_and_recall_floor(self) -> None:
        prompt = prompts.load_review_prompt(("base-audit",))
        normalized_prompt = " ".join(prompt.split())

        self.assertIn("P0/P1 (BLOCKER): security or auth bypass", normalized_prompt)
        self.assertIn("data loss or corruption", normalized_prompt)
        self.assertIn("crash or broken core invariant", normalized_prompt)
        self.assertIn("CI/build break", normalized_prompt)
        self.assertIn("P2 (BLOCKER by default): concrete, reproducible defect or behavioral regression", normalized_prompt)
        self.assertIn("missing fail-closed check on untrusted input", normalized_prompt)
        self.assertIn("test that fails to verify the claimed fix", normalized_prompt)
        self.assertIn("concrete failure scenario grounded in the diff", normalized_prompt)
        self.assertIn("P3 (CONCERN, advisory/non-blocking): speculative or theoretical edge cases", normalized_prompt)
        self.assertIn("style/naming/readability nits", normalized_prompt)
        self.assertIn("minor doc wording", normalized_prompt)
        self.assertIn("defensive hardening beyond the PR's stated contract", normalized_prompt)
        self.assertIn("Recall floor: do not wave through concrete P0-P2 defects", normalized_prompt)
        self.assertIn("silent fail-open paths", normalized_prompt)
        self.assertIn("off-by-one or wrong-condition bugs", normalized_prompt)
        self.assertIn("shell/SQL/command injection", normalized_prompt)
        self.assertIn("exact file and line, unless covered by an exact match in the trusted decision registry", normalized_prompt)
        self.assertIn("downgrades that finding to P3 with `acknowledged by decision <id>`", normalized_prompt)
        self.assertIn("Exotic defensive hardening outside normal caller contracts", normalized_prompt)
        self.assertIn("unpaired Unicode surrogates (`\\ud800`)", normalized_prompt)
        self.assertIn("deep-nesting `RecursionError` or YAML anchor/alias/merge expansion", normalized_prompt)
        self.assertIn("lazy-expiration eviction order in bounded TTL caches", normalized_prompt)
        self.assertIn("obscure CLI disambiguation flags (`^{object}`)", normalized_prompt)
        self.assertIn("MUST be classified as P3 (advisory, non-blocking), NEVER blocking P0-P2", normalized_prompt)
        self.assertIn("Delta / fix-round anti-ratchet:", normalized_prompt)
        self.assertIn("do NOT invent new speculative hardening P2s", normalized_prompt)


if __name__ == "__main__":
    unittest.main()
