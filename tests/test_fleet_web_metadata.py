"""Unit tests for extracted fleet_web_metadata scanners and doctor_fleet re-exports."""

from __future__ import annotations

import json
import unittest

from code_mower import doctor_fleet, fleet_web_metadata
from code_mower.doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_WARN
from code_mower.fleet_web_metadata import (
    RELEASE_FACTS_CANDIDATES,
    _extract_release_fact_items,
    _parse_js_export_line,
    _parse_js_release_facts,
    check_web_metadata,
)
from code_mower.package_manifest import PACKAGE_FILES


class FleetWebMetadataExtractionTests(unittest.TestCase):
    def test_direct_imports_reexports_and_manifest_registration(self) -> None:
        for name in (
            "RELEASE_FACTS_CANDIDATES", "_JS_IDENT_RE", "_JS_PKG_SPEC_RE",
            "_JS_SINGLE_STR_RE", "_JS_TRACKED_KEYS", "_extract_release_fact_items",
            "_parse_js_export_line", "_parse_js_release_facts", "check_web_metadata",
        ):
            self.assertIs(getattr(doctor_fleet, name), getattr(fleet_web_metadata, name))
        self.assertIn("src/lib/release-facts.generated.js", RELEASE_FACTS_CANDIDATES)
        self.assertIn("src/code_mower/fleet_web_metadata.py", {t for _, t, _ in PACKAGE_FILES})

    def test_js_and_json_release_facts_parsing(self) -> None:
        self.assertEqual(
            _parse_js_export_line('export const CODE_MOWER_CLIENT_VERSION = "3.3.0" as const;'),
            ("CODE_MOWER_CLIENT_VERSION", '"3.3.0"'),
        )
        self.assertIsNone(_parse_js_export_line("let CODE_MOWER_CLIENT_VERSION = '3.3.0';"))
        js_src = (
            "// generated\n"
            'export const CODE_MOWER_CLIENT_VERSION = "3.3.0";\n'
            "export const CODE_MOWER_CLIENT_RELEASE_TAG = 'v3.3.0';\n"
            'export const CODE_MOWER_CLIENT_PACKAGE_SPEC = "code-mower[github-app]==3.3.0";\n'
        )
        items, err = _parse_js_release_facts("src/lib/release-facts.generated.js", js_src)
        self.assertIsNone(err)
        self.assertEqual(
            items,
            [
                ("src/lib/release-facts.generated.js:CODE_MOWER_CLIENT_VERSION", "3.3.0"),
                ("src/lib/release-facts.generated.js:CODE_MOWER_CLIENT_RELEASE_TAG", "v3.3.0"),
                ("src/lib/release-facts.generated.js:CODE_MOWER_CLIENT_PACKAGE_SPEC", "3.3.0"),
            ],
        )
        json_items, json_err = _extract_release_fact_items(
            "src/data/release-facts.json",
            json.dumps({"latestVersion": "3.3.0", "publicClient": {"version": "3.3.0"}}),
        )
        self.assertIsNone(json_err)
        self.assertEqual(
            json_items,
            [
                ("src/data/release-facts.json:latestVersion", "3.3.0"),
                ("src/data/release-facts.json:publicClient.version", "3.3.0"),
            ],
        )
        self.assertEqual(_extract_release_fact_items("release-facts.json", "{bad")[1], "invalid JSON")

    def test_check_web_metadata_pass_warn_and_fail_states(self) -> None:
        files = {
            "package.json": json.dumps({"codemower": {"publicClient": {"version": "3.3.0"}}}),
            "src/data/release-facts.json": json.dumps({"latestVersion": "3.3.0"}),
        }

        def fetch(path: str) -> tuple[str | None, int | None, str | None]:
            if path in files:
                return files[path], 200, None
            return None, 404, "HTTP 404"

        ok = check_web_metadata("acme/site", "3.3.0", fetch_file=fetch)
        assert ok is not None
        self.assertEqual(ok.status, STATUS_PASS)
        self.assertEqual(ok.detail["release_facts_path"], "src/data/release-facts.json")

        files.pop("src/data/release-facts.json")
        warn = check_web_metadata("acme/site", "3.3.0", fetch_file=fetch)
        assert warn is not None
        self.assertEqual(warn.status, STATUS_WARN)
        self.assertFalse(warn.detail["release_facts_found"])

        files["package.json"] = json.dumps(
            {"codemower": {"publicClient": {"version": "3.2.0"}, "releaseFactsPath": "../escape.json"}}
        )
        fail = check_web_metadata("acme/site", "3.3.0", fetch_file=fetch)
        assert fail is not None
        self.assertEqual(fail.status, STATUS_FAIL)
        self.assertIn("invalid codemower.releaseFactsPath", fail.detail["drifted"])


if __name__ == "__main__":
    unittest.main()
