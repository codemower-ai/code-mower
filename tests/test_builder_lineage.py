"""Regression tests for CODE_MOWER_BUILDER commit trailers (#1229, #1247) and vendor families (#1291)."""
from __future__ import annotations

from pathlib import Path
import unittest

from code_mower import audit_labeler_lib, builder_lineage, preflight, vendor_families
from code_mower.adapters.cursor_bugbot import CursorBugBotAdapter
from code_mower.builder_lineage import (
    Chain, ContractError, Episode, Identity, Target,
    admit, commit_builder_lanes, extract_commit_builder_trailers, resolve,
)
from code_mower.provider_registry import REFERENCE_PROVIDERS

ROOT = Path(__file__).resolve().parents[1]
HEAD = "b" * 40


class BuilderLineageTrailerTests(unittest.TestCase):
    def test_standard_and_devin_separated_trailer_blocks(self) -> None:
        std = "feat: check\n\nBody.\n\nCODE_MOWER_BUILDER:codex\nCo-Authored-By: Alice <a@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(std), ("codex",))
        self.assertEqual(commit_builder_lanes([std]), frozenset({"codex"}))

        for trailing in (
            "Co-Authored-By: Devin AI <devin@example.invalid>",
            "Signed-off-by: Alice <alice@example.invalid>",
            "Reviewed-by: Bob <bob@example.invalid>",
            "Acked-by: Carol <carol@example.invalid>",
            "Tested-by: Dan <dan@example.invalid>",
            "Change-Id: I1234567890abcdef",
            "Helped-by: Eve <eve@example.invalid>",
            "Co-Authored-By: Devin AI <devin@example.invalid>\n\nSigned-off-by: Alice <alice@example.invalid>",
        ):
            with self.subTest(trailing=trailing):
                msg = f"fix: separated\n\nBody.\n\nCODE_MOWER_BUILDER:devin\n\n{trailing}"
                self.assertEqual(extract_commit_builder_trailers(msg), ("devin",))
                self.assertEqual(commit_builder_lanes([msg]), frozenset({"devin"}))

    def test_separated_dual_builder_custom_trailer_folded_and_empty_fail_closed(self) -> None:
        dual = "fix: handoff\n\nCODE_MOWER_BUILDER:codex\n\nCODE_MOWER_BUILDER:claude\n\nCo-Authored-By: Bot <b@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(dual), ("codex", "claude"))
        self.assertEqual(commit_builder_lanes([dual]), frozenset({"codex", "claude"}))

        custom_trailer = "fix: ticket\n\nBody.\n\nTicket: PROJ-123\nCODE_MOWER_BUILDER:codex"
        self.assertEqual(extract_commit_builder_trailers(custom_trailer), ("codex",))
        mixed_footer = "docs: example\n\nCODE_MOWER_BUILDER:claude\n\nNote: prose\nCo-Authored-By: Bot <b@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(mixed_footer), ())

        folded = "fix: folded\n\nCODE_MOWER_BUILDER:\n  devin\n\nCo-Authored-By: Devin AI <d@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(folded), ("devin",))

        empty_sep = "fix: empty\n\nCODE_MOWER_BUILDER:\n\nCo-Authored-By: Devin AI <d@example.invalid>"
        self.assertEqual(extract_commit_builder_trailers(empty_sep), ("",))
        with self.assertRaises(ContractError):
            commit_builder_lanes([empty_sep])

    def test_non_trailer_body_mentions_rejected_and_mirrors_identical(self) -> None:
        for msg in (
            "feat: notes\n\nCODE_MOWER_BUILDER:claude\n\nMore prose.\n\nCo-Authored-By: Bot <b@example.invalid>",
            "feat: example\n\nNote: see below\nCODE_MOWER_BUILDER:claude\n\nCo-Authored-By: Bot <b@example.invalid>",
            "CODE_MOWER_BUILDER:devin\n\nCo-Authored-By: Devin AI <d@example.invalid>",
            "feat: trailing prose\n\nCODE_MOWER_BUILDER:codex\n\nTrailing note without key.",
        ):
            with self.subTest(msg=msg):
                self.assertEqual(extract_commit_builder_trailers(msg), ())
        for rel in ("builder_lineage.py", "audit_labeler_lib.py"):
            self.assertEqual(
                (ROOT / "src/code_mower" / rel).read_bytes(),
                (ROOT / "tools" / rel).read_bytes(),
                msg=f"tools/{rel} mirror must match src/code_mower/{rel}",
            )


class VendorFamiliesTests(unittest.TestCase):
    XAI_TOKENS = (
        "cursor", "cursor_cloud_agent", "cursor_bugbot", "cursor-grok-bot",
        "grok-bot", "grok-build", "grok", "grok_build", "xai",
    )

    def test_cursor_and_grok_build_unify_under_xai_across_registries(self) -> None:
        for token in self.XAI_TOKENS:
            with self.subTest(token=token):
                self.assertEqual(vendor_families.resolve_vendor(token), ("cursor", "xai"))
                self.assertEqual(preflight.normalize_builder_vendor(token)[1], "xai")
                self.assertEqual(commit_builder_lanes([f"feat: x\n\nCODE_MOWER_BUILDER:{token}"]), frozenset({"cursor"}))
                self.assertTrue(vendor_families.same_vendor_family(token, "grok_build"))
                self.assertTrue(vendor_families.same_vendor_family(token, "cursor_bugbot"))
                self.assertFalse(vendor_families.same_vendor_family(token, "codex"))
                self.assertFalse(vendor_families.same_vendor_family(token, "claude"))

        for lane_id in ("cursor_cloud_agent", "cursor_bugbot", "grok_build"):
            lane = REFERENCE_PROVIDERS[lane_id]
            self.assertEqual((lane.lane_id, lane.provider, lane.vendor_family), (lane_id, lane_id, "xai"))
        cfg = REFERENCE_PROVIDERS["cursor_cloud_agent"].provider_config
        self.assertTrue({"cursor[bot]", "grok-build[bot]"} <= set(cfg["bot_authors"]))
        self.assertNotIn("grok-build", cfg["bot_authors"])
        self.assertTrue({"@Build", "@cursor"} <= set(vendor_families.GROK_BUILD_FIX_ROUND_MENTIONS))
        self.assertEqual(builder_lineage._VENDOR_FAMILIES, dict(vendor_families.VENDOR_FAMILIES))
        self.assertEqual(builder_lineage._CANONICAL_LANES, dict(vendor_families.CANONICAL_LANES))
        with self.assertRaises(preflight.PreflightError):
            preflight.normalize_builder_vendor("greptile")

    def test_cross_vendor_exclusion_blocks_cursor_and_grok_build_self_audit(self) -> None:
        for legacy_cfg in (
            {"labels": {"builder:cursor": "cursor"}, "authors": {"cursor[bot]": "cursor"},
             "branch_prefixes": {"cursor/": "cursor"}, "trailers": {"CODE_MOWER_BUILDER:cursor": "cursor"}},
            {"labels": {"builder:grok-bot": "grok-bot"}, "authors": {"grok-bot[bot]": "grok-bot"},
             "branch_prefixes": {"grok-bot/": "grok-bot"}, "trailers": {"CODE_MOWER_BUILDER:grok-bot": "grok-bot"}},
        ):
            identity = audit_labeler_lib.lineage_identity({"merge_authority_excludes_author": True, "builder_identity": legacy_cfg})
            for author, labels, branch, msgs in (
                ("grok-build[bot]", [], "feat/work", ()),
                ("human", ["builder:grok-build"], "feat/work", ()),
                ("human", [], "grok-build/topic", ()),
                ("human", [], "feat/work", ("feat: x\n\nCODE_MOWER_BUILDER:grok-build",)),
            ):
                dec = resolve(Chain.from_arrivals(Target("owner/repo", 7, branch, HEAD), []),
                              identity, author, labels, commit_messages=msgs)
                self.assertEqual((dec.status, dec.contributors), ("ready", ("cursor",)))
                for blocked in ("cursor", "cursor_bugbot", "grok_build", "grok-build", "grok"):
                    self.assertFalse(admit(dec, blocked))
                self.assertTrue(admit(dec, "codex") and admit(dec, "claude"))

        explicit = audit_labeler_lib.lineage_identity({
            "merge_authority_excludes_author": True,
            "builder_identity": {
                "labels": {"builder:grok-build": "grok_build"}, "authors": {"grok-build[bot]": "grok_build"},
                "branch_prefixes": {"grok-build/": "grok_build"}, "trailers": {"CODE_MOWER_BUILDER:grok-build": "grok_build"},
            },
        })
        self.assertEqual(
            (dict(explicit.labels), dict(explicit.authors), dict(explicit.branch_prefixes), dict(explicit.trailers)),
            ({"builder:grok-build": "grok_build"}, {"grok-build[bot]": "grok_build"}, {"grok-build/": "grok_build"}, {"grok-build": "grok_build"}),
        )
        with self.assertRaises(ContractError):
            audit_labeler_lib.lineage_identity({"builder_identity": {"labels": {"builder:bad": "claude code"}}})
        mixed_legacy = audit_labeler_lib.lineage_identity({"builder_identity": {"labels": {"builder:grok-bot": " Grok-Bot "}}})
        self.assertEqual(dict(mixed_legacy.labels), {"builder:grok-bot": "cursor"})
        raw_alias_id = Identity({
            "enabled": True, "require_verified_lineage": True,
            "labels": {"builder:grok-bot": "grok-bot"}, "authors": {"grok-bot[bot]": "grok-bot"},
            "branch_prefixes": {"grok-bot/": "grok-bot"},
        })
        raw_alias_dec = resolve(Chain.from_arrivals(Target("owner/repo", 8, "grok-build/topic", HEAD), []),
                                raw_alias_id, "grok-build[bot]", ["builder:grok-build"])
        self.assertEqual((raw_alias_dec.status, raw_alias_dec.current_writer, raw_alias_dec.contributors), ("ready", "cursor", ("grok-bot",)))
        self.assertFalse(admit(raw_alias_dec, "cursor_bugbot") or admit(raw_alias_dec, "grok_build"))
        self.assertTrue(admit(raw_alias_dec, "codex"))
        floored = explicit.with_reviewer_floor("cursor", ("grok-build[bot]",))
        self.assertEqual(dict(floored.authors)["grok-build[bot]"], "grok_build")
        with self.assertRaises(ContractError):
            explicit.with_reviewer_floor("claude", ("grok-build[bot]",))
        tgt = Target("owner/repo", 9, "grok-build/topic", HEAD)
        chain = Chain.from_arrivals(tgt, [Episode(1, "owner/repo", 9, "grok-build/topic", "grok_build", "grok_build", "a" * 40, HEAD, "completed", "creation")])
        verified = resolve(chain, explicit, "grok-build[bot]", ["builder:grok-build"], commit_messages=("feat: x\n\nCODE_MOWER_BUILDER:grok-build",))
        self.assertEqual((verified.status, verified.reason), ("ready", "verified_lineage"))
        self.assertFalse(admit(verified, "cursor_bugbot") or admit(verified, "grok_build"))
        self.assertTrue(admit(verified, "codex"))
        # Equivalent canonical xAI aliases (cursor, grok_build, grok-bot) match verified lineage consistently (#1159).
        cursor_chain = Chain.from_arrivals(tgt, [Episode(1, "owner/repo", 9, "grok-build/topic", "cursor", "cursor", "a" * 40, HEAD, "completed", "creation")])
        alias_verified = resolve(cursor_chain, explicit, "grok-build[bot]", ["builder:grok-build"], commit_messages=("feat: x\n\nCODE_MOWER_BUILDER:grok-build",))
        self.assertEqual((alias_verified.status, alias_verified.reason), ("ready", "verified_lineage"))
        self.assertFalse(admit(alias_verified, "cursor_bugbot") or admit(alias_verified, "grok_build"))
        self.assertTrue(admit(alias_verified, "codex"))
        # Symmetric alias expansion: grok-build-only identity recognizes cursor/grok-bot signals, and grok-bot chain accepts grok-build trailer.
        cursor_tgt = Target("owner/repo", 9, "cursor/topic", HEAD)
        grok_bot_chain = Chain.from_arrivals(cursor_tgt, [Episode(1, "owner/repo", 9, "cursor/topic", "grok-bot", "grok-bot", "a" * 40, HEAD, "completed", "creation")])
        sym_verified = resolve(grok_bot_chain, explicit, "cursor[bot]", ["builder:grok-bot"], commit_messages=("feat: x\n\nCODE_MOWER_BUILDER:cursor",))
        self.assertEqual((sym_verified.status, sym_verified.reason), ("ready", "verified_lineage"))
        self.assertFalse(admit(sym_verified, "grok_build") or admit(sym_verified, "cursor"))
        self.assertTrue(admit(sym_verified, "claude"))
        # Distinct canonical lanes (including same vendor family antigravity vs gemini) still conflict in verified lineage.
        gem_chain = Chain.from_arrivals(Target("owner/repo", 9, "antigravity/topic", HEAD), [Episode(1, "owner/repo", 9, "antigravity/topic", "antigravity", "antigravity", "a" * 40, HEAD, "completed", "creation")])
        gem_id = Identity({"enabled": True, "require_verified_lineage": True, "labels": {"builder:gemini": "gemini"}})
        self.assertEqual(resolve(gem_chain, gem_id, "human", ["builder:gemini"]).reason, "unrecorded_contributor")
        self.assertEqual(resolve(cursor_chain, Identity({"enabled": True, "labels": {"builder:codex": "codex"}}), "human", ["builder:codex"]).reason, "unrecorded_contributor")
        self.assertEqual(resolve(cursor_chain, Identity({"enabled": True, "labels": {"builder:bugbot": "cursor_bugbot"}}), "human", ["builder:bugbot"]).reason, "unrecorded_contributor")
        codex_chain = Chain.from_arrivals(Target("owner/repo", 9, "codex/topic", HEAD), [Episode(1, "owner/repo", 9, "codex/topic", "codex", "codex", "a" * 40, HEAD, "completed", "creation")])
        self.assertEqual(resolve(codex_chain, Identity({"enabled": True, "labels": {"builder:openai": "openai"}}), "human", ["builder:openai"]).reason, "unrecorded_contributor")
        # Configured trailer fallback for cursor is preserved when grok-bot is also mapped (codex:eb59856b0ad62f3c50d2).
        fb_id = Identity({"enabled": True, "trailers": {"cursor": "custom_xai", "grok-bot": "grok-bot"}})
        self.assertEqual(resolve(Chain.from_arrivals(Target("owner/repo", 9, "feat/t", HEAD), []), fb_id, "human", [], commit_messages=("feat: x\n\nCODE_MOWER_BUILDER:grok-build",)).contributors, ("custom_xai",))
        self.assertEqual(resolve(Chain.from_arrivals(Target("owner/repo", 9, "grok-build/x", HEAD), []), Identity({"enabled": True, "require_verified_lineage": True, "labels": {"builder:cursor": "cursor-agent"}}), "human", ["builder:grok-build"]).contributors, ("cursor-agent",))

        cfg = {"enabled": True, "labels": {"builder:cursor": "cursor"}, "authors": {"cursor[bot]": "cursor"}}
        self.assertIsNotNone(audit_labeler_lib.author_exclusion_reason(lane_name="grok_build", labels=["builder:cursor"], author="human", text="", config=cfg))
        self.assertIsNotNone(audit_labeler_lib.author_exclusion_reason(lane_name="cursor_bugbot", labels=["builder:grok-build"], author="human", text="", config=cfg))
        self.assertIsNotNone(audit_labeler_lib.author_exclusion_reason(lane_name="grok_build", labels=[], author="grok-build[bot]", text="", config=cfg))
        self.assertIsNone(audit_labeler_lib.author_exclusion_reason(lane_name="codex", labels=["builder:grok-build"], author="human", text="", config=cfg))

        reconciler_map = vendor_families.reconciler_lane_aliases(REFERENCE_PROVIDERS)
        self.assertTrue(all(reconciler_map[a] == "cursor" for a in ("grok-build", "grok", "grok-bot", "cursor-bugbot", "cursor-cloud-agent")))
        self.assertEqual(CursorBugBotAdapter().bot_usernames, frozenset(vendor_families.GROK_BUILD_BOT_AUTHORS))
        self.assertTrue(vendor_families.same_vendor_family("antigravity", "gemini"))
        gem_dec = resolve(Chain.from_arrivals(Target("owner/repo", 10, "feat/g", HEAD), []),
                          Identity({"enabled": True, "labels": {"builder:gemini": "gemini"}}), "human", ["builder:gemini"])
        self.assertFalse(admit(gem_dec, "antigravity"))
        self.assertTrue(admit(gem_dec, "codex"))


class ExternalBotProvenanceTests(unittest.TestCase):
    def _identity(self) -> Identity:
        return Identity({
            "enabled": True, "require_verified_lineage": True,
            "labels": {"builder:codex": "codex", "builder:claude": "claude"},
            "authors": {"claude[bot]": "claude", "chatgpt-codex-connector[bot]": "codex"},
            "branch_prefixes": {"codex/": "codex", "claude/": "claude"},
            "trailers": {"codex": "codex", "claude": "claude"},
        })

    def test_recognized_external_non_llm_bots_resolve_without_excluding_ai_reviewers(self) -> None:
        identity = self._identity()
        for pr_author, commit_authors, branch in (
            ("dependabot[bot]", ("dependabot[bot]",), "dependabot/pip/mcp-2.2.0"),
            ("app/dependabot", ("dependabot[bot]", "dependabot"), "dependabot/pip/mcp-2.2.0"),
            ("dependabot", ("app/dependabot",), "dependabot/pip/mcp-2.2.0"),
            ("renovate[bot]", ("renovate[bot]",), "renovate/all-minor-patch"),
            ("app/renovate", ("renovate[bot]", "renovate"), "renovate/all-minor-patch"),
            ("Renovate", ("APP/RENOVATE",), "renovate/all-minor-patch"),
        ):
            with self.subTest(pr_author=pr_author, commit_authors=commit_authors):
                msgs = tuple(f"chore(deps): bump #{i}" for i in range(len(commit_authors)))
                chain = Chain.from_arrivals(Target("owner/repo", 1626, branch, HEAD), [])
                dec = resolve(chain, identity, pr_author, ["dependencies"], commit_messages=msgs, commit_authors=commit_authors)
                self.assertEqual((dec.status, dec.reason, dec.current_writer, dec.contributors),
                                 ("ready", "identity_matched", "external-bot", ("external-bot",)))
                self.assertTrue(admit(dec, "codex"))
                self.assertTrue(admit(dec, "claude"))
                self.assertTrue(admit(dec, "antigravity"))
                self.assertFalse(admit(dec, "external-bot"))

    def test_external_bot_provenance_fails_closed_on_mixed_trailer_empty_or_unallowlisted_inputs(self) -> None:
        identity = self._identity()
        chain = Chain.from_arrivals(Target("owner/repo", 1626, "dependabot/pip/mcp-2.2.0", HEAD), [])

        # Mixed bot + human, cross-bot mismatch, missing/unlinked author, empty commits, non-allowlisted bots, human trailer, and builder:human label.
        for label, author, labels, msgs, authors in (
            ("mixed_human", "dependabot[bot]", (), ("chore: bump", "fix: tweak"), ("dependabot[bot]", "octocat")),
            ("cross_bot", "dependabot[bot]", (), ("chore: bump",), ("renovate[bot]",)),
            ("unlinked_commit", "dependabot[bot]", (), ("chore: bump",), (None,)),
            ("empty_commit_author", "dependabot[bot]", (), ("chore: bump",), ("",)),
            ("empty_commits", "dependabot[bot]", (), (), ()),
            ("missing_commit_authors", "dependabot[bot]", (), ("chore: bump",), None),
            ("length_mismatch", "dependabot[bot]", (), (), ("dependabot[bot]",)),
            ("non_allowlisted_bot", "snyk-bot[bot]", (), ("chore: bump",), ("snyk-bot[bot]",)),
            ("github_actions_bot", "github-actions[bot]", (), ("chore: bump",), ("github-actions[bot]",)),
            ("human_trailer", "dependabot[bot]", (), ("chore: bump\n\nCODE_MOWER_BUILDER:human",), ("dependabot[bot]",)),
            ("existing_builder_human", "dependabot[bot]", ("builder:human",), ("chore: bump",), ("dependabot[bot]",)),
        ):
            with self.subTest(case=label):
                dec = resolve(chain, identity, author, labels, commit_messages=msgs, commit_authors=authors)
                self.assertEqual((dec.status, dec.reason, dec.current_writer, dec.contributors),
                                 ("ready", "no_identity", None, ()))

        # Bot commit carrying CODE_MOWER_BUILDER:codex resolves to codex (NOT external-bot) and excludes codex!
        codex_trailer = resolve(
            chain, identity, "dependabot[bot]", (),
            commit_messages=("chore: bump\n\nCODE_MOWER_BUILDER:codex",),
            commit_authors=("dependabot[bot]",),
        )
        self.assertEqual((codex_trailer.status, codex_trailer.current_writer, codex_trailer.contributors),
                         ("ready", "codex", ("codex",)))
        self.assertFalse(admit(codex_trailer, "codex"))
        self.assertTrue(admit(codex_trailer, "claude"))

        # Spoofed CODE_MOWER_BUILDER:external-bot commit trailer fails closed with ContractError.
        with self.assertRaises(ContractError):
            resolve(
                chain, identity, "dependabot[bot]", (),
                commit_messages=("chore: bump\n\nCODE_MOWER_BUILDER:external-bot",),
                commit_authors=("dependabot[bot]",),
            )

        # Static config labels/authors cannot grant external-bot without verified commits,
        # and existing bare-login author_map entries (e.g. dependabot -> custom_lane) stay intact.
        static_ext_id = Identity({
            "enabled": True, "labels": {"builder:external-bot": "external-bot"},
            "authors": {"dependabot[bot]": "external-bot"},
        })
        self.assertEqual(
            resolve(chain, static_ext_id, "dependabot[bot]", ["builder:external-bot"], commit_messages=("x",), commit_authors=("octocat",)).current_writer,
            None,
        )
        bare_author_id = Identity({"enabled": True, "authors": {"dependabot": "codex"}})
        self.assertEqual(
            resolve(chain, bare_author_id, "dependabot", (), commit_messages=("x",), commit_authors=("dependabot[bot]",)).current_writer,
            "codex",
        )


if __name__ == "__main__":
    unittest.main()
