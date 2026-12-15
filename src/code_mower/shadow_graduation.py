"""Fail-closed graduation evaluator for Antigravity merge-authority shadow telemetry (Ref #1160)."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import statistics
import sys
from typing import Any

TELEMETRY_SCHEMA = "codeMower.antigravityShadowTelemetry.v1"
REPORT_SCHEMA = "codeMower.antigravityShadowGraduation.v1"
STATUSES = ("ok", "incomplete", "head_changed", "timeout", "auth_error", "error", "skipped")
VERDICTS = ("pass", "blocked")
AMBIENT_KEYS = ("ambient_plugin_count", "ambient_mcp_count", "ambient_hook_count")
DIRTY_SKIPS = ("ambient_hooks_or_plugins_present", "dirty_ambient_home", "home_check_failed")
_RANK = {"ok": 3, "incomplete": 2, "timeout": 1, "auth_error": 1, "error": 1, "head_changed": 0, "skipped": 0}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


@dataclass(frozen=True)
class ShadowGraduationThresholds:
    min_eligible_prs: int = 10
    max_error_rate: float = 0.10
    max_timeout_rate: float = 0.10
    min_agreement_rate: float = 0.80
    max_median_elapsed_seconds: float = 180.0

    def __post_init__(self) -> None:
        rates = (self.max_error_rate, self.max_timeout_rate, self.min_agreement_rate)
        if not (_is_int(self.min_eligible_prs) and self.min_eligible_prs > 0
                and all(_is_number(v) and 0.0 <= v <= 1.0 for v in rates)
                and _is_number(self.max_median_elapsed_seconds) and self.max_median_elapsed_seconds > 0):
            raise ValueError(f"invalid thresholds (need positive int count, rates in [0, 1], positive median): {self}")


def _validate(record: object, index: int) -> Mapping[str, Any]:
    if not isinstance(record, Mapping):
        raise ValueError(f"telemetry record {index}: must be a JSON object")
    r, sa = record, record.get("self_authored", "<missing>")
    status, verdict, peer = r.get("status"), r.get("verdict"), r.get("peer_verdict")
    checks = (
        (r.get("schema") == TELEMETRY_SCHEMA, f"schema must be {TELEMETRY_SCHEMA!r}"),
        (all(isinstance(r.get(k), str) and r[k].strip() for k in ("repo", "head_sha")), "repo/head_sha must be non-empty"),
        (_is_int(r.get("pr_number")) and r["pr_number"] > 0, "pr_number must be a positive int"),
        (status in STATUSES, f"invalid status {status!r}"),
        (sa is None or isinstance(sa, bool), "self_authored must be true, false, or null"),
        (isinstance(r.get("incomplete_provenance"), bool), "incomplete_provenance must be a bool"),
        (_is_number(r.get("elapsed_seconds")) and r["elapsed_seconds"] >= 0, "elapsed_seconds must be finite and >= 0"),
        (verdict in VERDICTS if status == "ok" else verdict in (None, *VERDICTS), f"invalid verdict {verdict!r} for {status!r}"),
        (peer in (None, *VERDICTS), f"invalid peer_verdict {peer!r}"),
        (r.get("skip_reason") is None or isinstance(r["skip_reason"], str), "skip_reason must be a string or null"),
        (all(k in r and _is_int(r[k]) and r[k] >= 0 for k in AMBIENT_KEYS), "ambient counts must be present non-negative ints"),
    )
    for passed, message in checks:
        if not passed:
            raise ValueError(f"telemetry record {index}: {message}")
    return record


def _kind(record: Mapping[str, Any]) -> str:  # an unauthenticated skip is an auth error, never a benign skip
    return "auth_error" if record["status"] == "skipped" and record.get("skip_reason") == "agy_not_authenticated" else record["status"]


DEFAULT_THRESHOLDS = ShadowGraduationThresholds()


def evaluate_shadow_graduation(
    records: Iterable[object], *, thresholds: ShadowGraduationThresholds = DEFAULT_THRESHOLDS
) -> dict[str, object]:
    """Validate telemetry, dedupe eligible PR heads, and return a fail-closed graduation report."""
    excluded_self = excluded_provenance = 0
    best: dict[tuple[str, int, str], Mapping[str, Any]] = {}
    for index, raw in enumerate(records):
        record = _validate(raw, index)
        if record["self_authored"] is not False or record["incomplete_provenance"]:
            excluded_self += record["self_authored"] is True  # mutually exclusive buckets
            excluded_provenance += record["self_authored"] is not True
            continue
        key = (record["repo"].strip().lower(), record["pr_number"], record["head_sha"].strip().lower())
        if key not in best or _RANK[_kind(record)] >= _RANK[_kind(best[key])]:
            best[key] = record  # most complete wins; ties go to the later record
    samples = list(best.values())
    eligible = len(samples)
    counts = {s: sum(1 for r in samples if _kind(r) == s) for s in STATUSES}
    ok = [r for r in samples if r["status"] == "ok"]
    raw_error_rate = Fraction(counts["error"] + counts["auth_error"], eligible or 1)  # exact, never pre-rounded
    raw_timeout_rate = Fraction(counts["timeout"], eligible or 1)
    raw_unusable_rate = Fraction(eligible - len(ok), eligible or 1)
    raw_median = statistics.median(r["elapsed_seconds"] for r in samples) if samples else None
    peered = [r for r in ok if r.get("peer_verdict") in VERDICTS]
    raw_agreement = Fraction(sum(1 for r in peered if r["verdict"] == r["peer_verdict"]), len(peered)) if peered else None
    dirty = sum(1 for r in samples if any(r[k] > 0 for k in AMBIENT_KEYS) or (r["status"] == "skipped" and r.get("skip_reason") in DIRTY_SKIPS))
    t = thresholds  # decimal-exact Fraction(str(...)) thresholds: 0.1 + 0.1 == 0.2 with no IEEE 754 drift
    max_err, max_to, min_agree = (Fraction(str(v)) for v in (t.max_error_rate, t.max_timeout_rate, t.min_agreement_rate))
    reliability = (
        (counts["auth_error"] > 0, f"auth errors detected ({counts['auth_error']})"),
        (raw_error_rate > max_err, f"error rate {raw_error_rate} exceeds {t.max_error_rate}"),
        (raw_timeout_rate > max_to, f"timeout rate {raw_timeout_rate} exceeds {t.max_timeout_rate}"),
        (raw_unusable_rate > max_err + max_to, f"non-ok sample rate {raw_unusable_rate} exceeds combined error+timeout budget"),
        (raw_median is not None and raw_median > t.max_median_elapsed_seconds, f"median elapsed {raw_median}s exceeds {t.max_median_elapsed_seconds}s"),
        (len(peered) < len(ok), f"missing peer_verdict on {len(ok) - len(peered)} of {len(ok)} ok sample(s)"),
        (raw_agreement is not None and raw_agreement < min_agree, f"peer agreement rate {raw_agreement} below {t.min_agreement_rate}"),
        (dirty > 0, f"ambient HOME plugins/MCPs/hooks present in {dirty} sample(s)"),
    )
    reasons = [message for failed, message in reliability if failed]
    if eligible < thresholds.min_eligible_prs:
        decision = "insufficient_samples"
        reasons.insert(0, f"insufficient samples: {eligible} eligible PR heads < {thresholds.min_eligible_prs}")
    elif reasons:
        decision = "hold_reliability"
    elif len(ok) < thresholds.min_eligible_prs:
        decision = "insufficient_samples"
        reasons.append(f"insufficient completed samples: {len(ok)} ok < {thresholds.min_eligible_prs}")
    else:
        decision = "promote_ready"
    return {
        "schema": REPORT_SCHEMA, "decision": decision, "eligible_pr_count": eligible,
        "excluded_self_authored_count": excluded_self, "excluded_incomplete_provenance_count": excluded_provenance,
        "completed_ok_count": len(ok), **{f"{s}_count": counts[s] for s in ("auth_error", "error", "timeout", "incomplete")},
        "other_non_ok_count": counts["head_changed"] + counts["skipped"],  # rates below are display-only roundings
        "error_rate": round(float(raw_error_rate), 4), "timeout_rate": round(float(raw_timeout_rate), 4),
        "median_elapsed_seconds": round(raw_median, 2) if samples else None,
        "agreement_rate": round(float(raw_agreement), 4) if peered else None,
        "verdict_counts": {v: sum(1 for r in ok if r["verdict"] == v) for v in ("pass", "blocked")},
        "thresholds": asdict(thresholds),
        "blocking_reasons": reasons,
    }


def _raise_walk_error(exc: OSError) -> None:
    raise ValueError(f"unreadable telemetry directory: {exc}") from exc


def load_shadow_telemetry_dir(path: Path) -> list[dict[str, Any]]:
    """Load every *.json telemetry file (object or list of objects) under ``path``, failing closed."""
    if not path.is_dir():
        raise ValueError(f"telemetry dir does not exist or is not a directory: {path}")
    root, records = path.resolve(), []
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_walk_error, followlinks=False):
        dirnames[:] = sorted(dirnames)
        for entry in (Path(dirpath) / name for name in (*dirnames, *sorted(filenames))):
            resolved = entry.resolve()
            if not resolved.is_relative_to(root) or (entry.name.endswith(".json") and not resolved.is_file()):
                raise ValueError(f"telemetry entry escapes {path} via symlink or is not a regular file: {entry}")
            if not entry.name.endswith(".json"):
                continue
            try:
                data = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"unreadable telemetry file {entry}: {exc}") from exc
            records.extend(data if isinstance(data, list) else [data])
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Antigravity shadow telemetry for merge-authority graduation.")
    parser.add_argument("--dir", type=Path, required=True, help="directory of shadow telemetry JSON files")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    args = parser.parse_args(argv)
    try:
        report = evaluate_shadow_graduation(load_shadow_telemetry_dir(args.dir))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = f"decision: {report['decision']} (eligible={report['eligible_pr_count']}, ok={report['completed_ok_count']})"
    lines = [summary, *(f"- {reason}" for reason in report["blocking_reasons"])]
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(lines))
    return 0 if report["decision"] == "promote_ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
