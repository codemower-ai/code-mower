"""Fail-closed graduation evaluator for Antigravity merge-authority shadow telemetry (Ref #1160)."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from fractions import Fraction
import functools
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
from typing import Any

TELEMETRY_SCHEMA = "codeMower.antigravityShadowTelemetry.v1"
REPORT_SCHEMA = "codeMower.antigravityShadowGraduation.v1"
STATUSES = ("ok", "incomplete", "head_changed", "timeout", "auth_error", "error", "skipped")
VERDICTS = ("pass", "blocked")
AMBIENT_KEYS = ("ambient_plugin_count", "ambient_mcp_count", "ambient_hook_count")
DIRTY_SKIPS = ("ambient_hooks_or_plugins_present", "dirty_ambient_home", "home_check_failed")
_RANK = {"ok": 6, "auth_error": 5, "incomplete": 4, "error": 3, "timeout": 2, "head_changed": 1, "skipped": 0}  # no ties
_VERDICT_RANK = {"blocked": 2, "pass": 1, None: 0}
_SHA_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
PeerKey = tuple[str, int, str]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_repo(value: object) -> bool:
    return isinstance(value, str) and bool(_REPO_RE.match(value.strip())) and not {".", ".."} & set(value.strip().split("/"))


def _valid_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.match(value.strip()))


def _loads_strict(text: str) -> Any:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:  # a duplicate key would silently overwrite evidence
        if len(keys := [k for k, _ in pairs]) != len(set(keys)):
            raise ValueError(f"duplicate JSON keys {sorted({k for k in keys if keys.count(k) > 1})}")
        return dict(pairs)
    return json.loads(text, object_pairs_hook=hook)


def _peer_map(entries: Iterable[tuple[Any, object, object, str]]) -> dict[PeerKey, str]:
    out: dict[PeerKey, str] = {}  # (key, verdict, peer_verdict alias, where) -> normalized key, failing closed
    for raw, verdict, alias, where in entries:
        if verdict is not None and alias is not None and verdict != alias:
            raise ValueError(f"{where}: verdict {verdict!r} disagrees with peer_verdict {alias!r}")
        if not (isinstance(raw, tuple) and len(raw) == 3 and _valid_repo(raw[0]) and _is_int(raw[1]) and raw[1] > 0 and _valid_sha(raw[2])):
            raise ValueError(f"{where}: need owner/name repo, positive int pr_number, and 40/64-hex head_sha")
        if (verdict := alias if verdict is None else verdict) not in VERDICTS:
            raise ValueError(f"{where}: peer verdict must be one of {VERDICTS}, got {verdict!r}")
        key = (raw[0].strip().lower(), raw[1], raw[2].strip().lower())
        if out.setdefault(key, verdict) != verdict:  # type: ignore[arg-type]
            raise ValueError(f"{where}: conflicting peer verdicts for {key}")
    return out


def load_peer_verdicts(path: Path) -> dict[PeerKey, str]:
    """Load a JSON list of {repo, pr_number, head_sha, verdict|peer_verdict} objects, failing closed."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"peer verdicts file is missing, a symlink, or not a regular file: {path}")
    try:
        data = _loads_strict(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # ValueError covers JSONDecodeError, UnicodeDecodeError, duplicate keys
        raise ValueError(f"unreadable peer verdicts file {path}: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(e, Mapping) for e in data):
        raise ValueError(f"peer verdicts file {path}: must be a JSON list of objects")
    return _peer_map(((e.get("repo"), e.get("pr_number"), e.get("head_sha")), e.get("verdict"), e.get("peer_verdict"),
                      f"peer verdict entry {i}") for i, e in enumerate(data))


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
    status, verdict, peer, exit_code = r.get("status"), r.get("verdict"), r.get("peer_verdict"), r.get("audit_exit")
    full, inc = r.get("full_diff_bytes"), r.get("included_diff_bytes")
    sized = _is_int(full) and _is_int(inc)  # a partially included diff is truncated, never a completed audit
    ok_consistent = (verdict in VERDICTS and (not sized or inc == full) and r.get("skip_reason") is None and r.get("diff_truncated") is not True
                     and r.get("result_category") != "audit_input_insufficient" and exit_code == 0)
    verdict_ok = ok_consistent if status == "ok" else verdict in (None, *VERDICTS) if status == "incomplete" else verdict is None
    checks = (
        (r.get("schema") == TELEMETRY_SCHEMA, f"schema must be {TELEMETRY_SCHEMA!r}"),
        (_valid_repo(r.get("repo")), "repo must be owner/name"),
        (_valid_sha(r.get("head_sha")), "head_sha must be a 40- or 64-hex commit SHA"),
        (_is_int(r.get("pr_number")) and r["pr_number"] > 0, "pr_number must be a positive int"),
        (status in STATUSES, f"invalid status {status!r}"),
        (sa is None or isinstance(sa, bool), "self_authored must be true, false, or null"),
        (isinstance(r.get("incomplete_provenance"), bool), "incomplete_provenance must be a bool"),
        (_is_number(r.get("elapsed_seconds")) and r["elapsed_seconds"] >= 0, "elapsed_seconds must be finite and >= 0"),
        (verdict_ok, f"invalid verdict {verdict!r} or contradictory completion metadata for {status!r}"),
        ("audit_exit" in r and (exit_code is None or (_is_int(exit_code) and exit_code >= 0)),
         "audit_exit must be present as a non-negative int or null"),
        (status != "skipped" or exit_code is None, "skipped runs never execute, so audit_exit must be null"),
        (r.get("diff_truncated") is None or isinstance(r["diff_truncated"], bool), "diff_truncated must be a bool or null"),
        (all(v is None or (_is_int(v) and v >= 0) for v in (full, inc)), "diff byte counts must be non-negative ints or null"),
        (not sized or r.get("diff_truncated") is not False or inc == full,
         "diff_truncated=false requires included_diff_bytes == full_diff_bytes"),
        (r.get("result_category") is None or isinstance(r["result_category"], str), "result_category must be a string or null"),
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


def _key(record: Mapping[str, Any]) -> PeerKey:
    return (record["repo"].strip().lower(), record["pr_number"], record["head_sha"].strip().lower())


def _exclusion(record: Mapping[str, Any]) -> str | None:  # a live authorship label marks the head self-authored
    is_self = record["self_authored"] is True or record.get("skip_reason") == "self_authored_label_added"
    return "self" if is_self else "provenance" if record["self_authored"] is None or record["incomplete_provenance"] else None


def _is_dirty(record: Mapping[str, Any]) -> bool:
    return any(record[k] > 0 for k in AMBIENT_KEYS) or record.get("skip_reason") in DIRTY_SKIPS


def _selection_key(record: Mapping[str, Any], peer: str | None) -> tuple[int, int, int, int, float]:
    """Order-independent, fail-closed rank of duplicate runs on one PR head (telemetry has no timestamp).

    Most complete status, then disagreement with a known peer, then blocked over pass, then executed over
    unexecuted, then the slower run: a duplicate can never mask disagreement, latency, or a worse status.
    Records tying on every component contribute identically to the report, so input order never matters.
    Only "ok" runs feed verdict_counts/agreement_rate, so a non-ok run's verdict is ignored here; otherwise an
    unexecuted or fast "incomplete" run carrying a verdict could outrank an executed one and hide its latency.
    """
    verdict = record["verdict"] if record["status"] == "ok" else None
    return (_RANK[_kind(record)], int(peer is not None and verdict is not None and verdict != peer),
            _VERDICT_RANK[verdict], int(record["audit_exit"] is not None), float(record["elapsed_seconds"]))


def evaluate_shadow_graduation(
    records: Iterable[object], *, thresholds: ShadowGraduationThresholds = DEFAULT_THRESHOLDS,
    peer_verdicts: Mapping[PeerKey, str] | None = None,
) -> dict[str, object]:
    """Validate telemetry, dedupe eligible PR heads, and return a fail-closed graduation report."""
    external = _peer_map((k, v, None, f"peer_verdicts key {k!r}") for k, v in (peer_verdicts or {}).items())
    validated = [_validate(raw, index) for index, raw in enumerate(records)]
    tainted: dict[PeerKey, str] = {}  # any excluded run taints every run on the same PR head
    for record in validated:
        if (reason := _exclusion(record)) and tainted.get(_key(record)) != "self":
            tainted[_key(record)] = reason  # self-authorship outranks incomplete provenance
    own = _peer_map((_key(r), None, r.get("peer_verdict"), f"telemetry record {i}") for i, r in enumerate(validated)
                    if _key(r) not in tainted and r.get("peer_verdict") is not None)  # every duplicate run must agree
    for key, telemetry in own.items():  # supplied and telemetry peer verdicts must agree when both are present
        if external.get(key) not in (None, telemetry):
            raise ValueError(f"conflicting peer verdicts for {key}: telemetry {telemetry!r} vs supplied {external[key]!r}")
    peers = {**own, **external}
    excluded: dict[str, int] = {"self": 0, "provenance": 0}
    groups: dict[PeerKey, list[Mapping[str, Any]]] = {}  # eligible PR head key -> every run on that head
    for record in validated:
        key = _key(record)
        if key in tainted:
            excluded[_exclusion(record) or tainted[key]] += 1  # each record lands in exactly one bucket
        else:
            groups.setdefault(key, []).append(record)
    samples = [max(group, key=functools.partial(_selection_key, peer=peers.get(k))) for k, group in groups.items()]
    eligible = len(samples)
    counts = {s: sum(1 for r in samples if _kind(r) == s) for s in STATUSES}
    ok = [r for r in samples if r["status"] == "ok"]
    raw_error_rate = Fraction(counts["error"] + counts["auth_error"], eligible or 1)  # exact, never pre-rounded
    raw_timeout_rate = Fraction(counts["timeout"], eligible or 1)
    raw_unusable_rate = Fraction(eligible - len(ok), eligible or 1)
    # per head: slowest executed run at the winning status tier, so verdict tie-breaks never mask latency
    latencies = [max(ran) for s, g in zip(samples, groups.values(), strict=True)
                 if (ran := [r["elapsed_seconds"] for r in g if _kind(r) == _kind(s) and r["audit_exit"] is not None])]
    raw_median = statistics.median(latencies) if latencies else None
    peered: list[tuple[Mapping[str, Any], str]] = []
    for r in ok:
        if (peer := peers.get(_key(r))) is not None:
            peered.append((r, peer))
    raw_agreement = Fraction(sum(1 for r, p in peered if r["verdict"] == p), len(peered)) if peered else None
    dirty = sum(1 for group in groups.values() if any(_is_dirty(r) for r in group))  # dedup never erases a dirty run
    t = thresholds  # decimal-exact Fraction(str(...)) thresholds: 0.1 + 0.1 == 0.2 with no IEEE 754 drift
    max_err, max_to, min_agree = (Fraction(str(v)) for v in (t.max_error_rate, t.max_timeout_rate, t.min_agreement_rate))
    reliability = (
        (counts["auth_error"] > 0, f"auth errors detected ({counts['auth_error']})"),
        (raw_error_rate > max_err, f"error rate {raw_error_rate} exceeds {t.max_error_rate}"),
        (raw_timeout_rate > max_to, f"timeout rate {raw_timeout_rate} exceeds {t.max_timeout_rate}"),
        (raw_unusable_rate > max_err + max_to, f"non-ok sample rate {raw_unusable_rate} exceeds combined error+timeout budget"),
        (raw_median is not None and raw_median > t.max_median_elapsed_seconds, f"median elapsed {raw_median}s exceeds {t.max_median_elapsed_seconds}s"),
        (len(peered) < len(ok), f"missing peer verdict on {len(ok) - len(peered)} of {len(ok)} ok sample(s)"),
        (raw_agreement is not None and raw_agreement < min_agree, f"peer agreement rate {raw_agreement} below {t.min_agreement_rate}"),
        (dirty > 0, f"ambient HOME plugins/MCPs/hooks present on {dirty} eligible PR head(s)"),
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
        "excluded_self_authored_count": excluded["self"], "excluded_incomplete_provenance_count": excluded["provenance"],
        "completed_ok_count": len(ok), **{f"{s}_count": counts[s] for s in ("auth_error", "error", "timeout", "incomplete")},
        "other_non_ok_count": counts["head_changed"] + counts["skipped"],  # rates below are display-only roundings
        "error_rate": round(float(raw_error_rate), 4), "timeout_rate": round(float(raw_timeout_rate), 4),
        "median_elapsed_seconds": round(raw_median, 2) if raw_median is not None else None,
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
        for name in (*dirnames, *sorted(filenames)):
            entry = Path(dirpath) / name
            resolved = entry.resolve()
            if (name in dirnames and entry.is_symlink()) or not resolved.is_relative_to(root) or (name.endswith(".json") and not resolved.is_file()):
                raise ValueError(f"telemetry entry is a symlinked dir, escapes {path}, or is not a regular file: {entry}")
            if not entry.name.endswith(".json"):
                continue
            try:
                data = _loads_strict(resolved.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValueError(f"unreadable telemetry file {entry}: {exc}") from exc
            records.extend(data if isinstance(data, list) else [data])
    return records


def main(argv: list[str] | None = None, *, prog: str | None = None) -> int:
    parser = argparse.ArgumentParser(prog=prog, description="Evaluate Antigravity shadow telemetry for merge-authority graduation.")
    parser.add_argument("--dir", type=Path, required=True, help="directory of shadow telemetry JSON files")
    parser.add_argument("--peer-verdicts", type=Path, default=None, help="JSON list of {repo, pr_number, head_sha, verdict}")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    defaults = asdict(DEFAULT_THRESHOLDS)
    for name, default in defaults.items():
        parser.add_argument("--" + name.replace("_", "-"), type=type(default), default=default, help="default: %(default)s")
    args = parser.parse_args(argv)
    try:
        thresholds = ShadowGraduationThresholds(**{name: getattr(args, name) for name in defaults})
        peers = None if args.peer_verdicts is None else load_peer_verdicts(args.peer_verdicts)  # fail closed before eval
        report = evaluate_shadow_graduation(load_shadow_telemetry_dir(args.dir), peer_verdicts=peers, thresholds=thresholds)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = f"decision: {report['decision']} (eligible={report['eligible_pr_count']}, ok={report['completed_ok_count']})"
    lines = [summary, *(f"- {reason}" for reason in report["blocking_reasons"])]
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else "\n".join(lines))
    return 0 if report["decision"] == "promote_ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
