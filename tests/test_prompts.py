from __future__ import annotations

from pathlib import Path
import unittest

from code_mower import codex_audit_pr, prompts, threat_model
from code_mower.managed_reviewer import adapters as managed_adapters

REPO_ROOT = Path(__file__).resolve().parents[1]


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

    def test_core_trust_invariants_are_p1_non_graduating_in_rubrics_and_security_md(self) -> None:
        base_audit = prompts.load_review_prompt(("base-audit",))
        security_md_path = REPO_ROOT / "docs/SECURITY.md"
        security_md_bytes = security_md_path.read_bytes()
        self.assertLess(len(security_md_bytes), threat_model.MAX_THREAT_MODEL_BYTES)
        security_md = security_md_bytes.decode("utf-8")

        invariants = (
            "author-exclusion bypass",
            "exact-head verification bypass",
            "authn/authz or publisher-trust bypass",
            "workspace/path containment escape",
            "false complete coverage / false all-clear",
            "secret/credential exposure",
            "financial/budget accounting integrity",
        )
        sources = (
            ("base-audit.md", base_audit),
            ("CODEX_P2_VS_P3_RUBRIC", codex_audit_pr.CODEX_P2_VS_P3_RUBRIC),
            ("managed_reviewer._SYSTEM_PROMPT", managed_adapters._SYSTEM_PROMPT),
            ("docs/SECURITY.md", security_md),
        )
        for name, text in sources:
            with self.subTest(source=name):
                normalized = " ".join(text.split()).lower()
                plain = normalized.replace("`", "").replace("*", "")
                self.assertIn("p2_round_limit", normalized)
                self.assertIn("p1 (blocker, non-graduating)", plain)
                self.assertIn("never p2", plain)
                for invariant in invariants:
                    self.assertIn(invariant, normalized)


if __name__ == "__main__":
    unittest.main()
