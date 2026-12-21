#!/usr/bin/env python3
"""Consolidated PR label and audit-lifecycle reconciliation for Code Mower."""
from __future__ import annotations
import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote
from . import adapters, audit_labeler_lib as lib, audit_publication as pub, builder_lineage as lineage_core
from . import config as cm_config, decisions as cm_decisions, lane_configs, provider_capabilities, vendor_families
SUPPORTED_ACTIONS = frozenset({"opened", "reopened", "synchronize", "labeled", "unlabeled", "closed"})
DEFAULT_DISPATCH_EVENT, DEFAULT_MIN_TRUNCATED_CHARS, DEFAULT_DEFER_RETRY_DELAYS = "code-mower-local-review", 50_000, (5.0, 10.0, 15.0, 30.0, 30.0)
_FULL_SHA_RE, _SHORT_SHA_RE = re.compile(r"[0-9a-f]{40}"), re.compile(r"[0-9a-f]{7,40}")
_REUSABLE_REF_RE = re.compile(r"(?:[0-9a-f]{40}|v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\Z")
_SAFE_CFG_PATH_RE = re.compile(r"[A-Za-z0-9._/-]+\Z")
_DECLARED_SHA_RE = re.compile(r"(?im)^\s*(?:head\s+sha|reviewed(?:\s+(?:sha|commit))?|revision|commit(?:\s+sha)?)\s*(?:[:=]\s*|\s+)`?([0-9a-f]{7,40})`?(?![0-9a-f])")
_TRUNC_FOOTER_RE = re.compile(r"^\[([a-z0-9][a-z0-9 _-]{0,40})\s+audit\s+comment\s+truncated\s+to\s+stay\s+under\s+github's\s+comment-size\s+limit\.\]$")
_FAILED_CONCLUSIONS, _SUCCESS_CHECKS, _IGNORED_REVIEW_STATES = frozenset({"failure", "cancelled", "timed_out", "action_required"}), frozenset({"success"}), frozenset({"DISMISSED", "PENDING"})
_norm_lane = lambda v: vendor_families.canonicalize_lane_alias(str(v or "").strip().lower().replace("_", "-"))  # noqa: E731
@dataclass(frozen=True)
class LaneSpec:
    id: str; author_lane: str; dispatch_lane: str; driver: str; needs: str; done: str; blocked: str; trusted_authors: frozenset[str]; lane_tokens: frozenset[str]; github_actions_workflows: tuple[str, ...] = (); events: frozenset[str] = frozenset(); adapter: str = ""; manual: bool = False; check_run_names: frozenset[str] = frozenset()  # noqa: E702
@dataclass(frozen=True)
class PrOpsResult:
    status: str; repo: str; pr_number: int; head_sha: str; event_action: str; lineage_status: str = ""; lineage_reason: str = ""; current_writer: str = ""; contributors: tuple[str, ...] = (); added_labels: tuple[str, ...] = (); removed_labels: tuple[str, ...] = (); deferred_labels: tuple[str, ...] = (); dispatched_events: tuple[dict[str, Any], ...] = (); reason: str = ""  # noqa: E702

def render_pr_ops_caller_workflow(*, reusable_ref: str, config_path: str = "code-mower.yml", runner_enabled_var: str = "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED") -> str:
    ref, cfg, rvar = str(reusable_ref or "").strip(), str(config_path or "code-mower.yml").strip(), str(runner_enabled_var or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED").strip()
    if not _REUSABLE_REF_RE.fullmatch(ref) or not _SAFE_CFG_PATH_RE.fullmatch(cfg) or Path(cfg).is_absolute() or ".." in Path(cfg).parts or not cm_config.SAFE_ENV_NAME_RE.fullmatch(rvar):
        raise ValueError("invalid reusable_ref, config_path, or runner_enabled_var")
    repl = {"__REUSABLE_REF__": ref, "__CONFIG_PATH__": cfg, "__RUNNER_ENABLED_VAR__": rvar}
    return re.sub(r"__(?:REUSABLE_REF|CONFIG_PATH|RUNNER_ENABLED_VAR)__", lambda m: repl[m.group(0)], (Path(__file__).resolve().parent / "templates/workflows/code-mower-pr-ops-caller.yml.j2").read_text(encoding="utf-8"))
def resolve_safe_config_path(raw_path: str, *, caller_root: Path | None = None) -> Path:
    text = str(raw_path or "code-mower.yml").strip()
    if not text or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError("invalid config_path")
    rel = Path(text)
    if caller_root is not None:
        if rel.is_absolute() or ".." in rel.parts or any((caller_root / Path(*rel.parts[:i + 1])).is_symlink() for i in range(len(rel.parts))) or not (caller_root / rel).resolve().is_relative_to(caller_root.resolve()):
            raise ValueError("config_path must be a non-symlink relative path inside caller repository")
        rel = caller_root / rel
    if rel.is_symlink() or not rel.is_file() or rel.stat().st_size > cm_config.MAX_TRUSTED_CONFIG_BYTES:
        raise ValueError(f"config file missing, invalid, or oversized: {rel}")
    return rel
def _load_optional_adapter(name: str) -> Any | None:
    try:
        return adapters.load_adapter(name) if name else None
    except ValueError:
        return None
def extract_lane_specs(cfg: Mapping[str, Any], *, lane_profile: str = "", env: Mapping[str, str] | None = None, include_non_authority: bool = False, all_configured: bool = False) -> tuple[LaneSpec, ...]:
    env_map, lanes_cfg, profiles_cfg, pname = (os.environ if env is None else env), (cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}), (cfg.get("profiles") if isinstance(cfg.get("profiles"), Mapping) else {}), lane_profile.strip()
    if pname and (not isinstance(profiles_cfg.get(pname), Mapping) or not isinstance(profiles_cfg[pname].get("lanes"), list)):
        raise ValueError(f"unknown lane_profile {pname!r} in code-mower.yml")
    dp = None if (all_configured or pname) else next((profiles_cfg[k] for k in ("recommended", "thin") if isinstance(profiles_cfg.get(k), Mapping) and isinstance(profiles_cfg[k].get("lanes"), list)), None)
    chosen, specs = ([str(k) for k in lanes_cfg] if all_configured else ([str(x) for x in profiles_cfg[pname]["lanes"]] if pname else ([str(x) for x in dp["lanes"]] if dp else [str(k) for k, v in lanes_cfg.items() if isinstance(v, Mapping) and v.get("enabled_by_default", True) is not False]))), []
    for lid in chosen:
        lane = lanes_cfg.get(lid)
        labels = lane.get("labels") if isinstance(lane, Mapping) and isinstance(lane.get("labels"), Mapping) else {}
        needs, done, blocked = (str(labels.get(k) or "").strip() for k in ("needs", "done", "blocked"))
        if not isinstance(lane, Mapping) or lane.get("type") != "audit" or (not include_non_authority and not lane.get("merge_authority")) or not (needs and done and blocked):
            continue
        driver, raw_dlane = str(lane.get("driver") or ""), str(lane.get("trailer_lane") or lane.get("lane_config") or lane.get("provider") or lid).strip().lower()
        raw_dlane = "antigravity_cli" if (driver == "local_cli" and raw_dlane == "antigravity") else raw_dlane
        dlane, adapter_name = (raw_dlane if raw_dlane in pub.SUPPORTED_LANES else raw_dlane.replace("_", "-")), str(lane.get("adapter") or "").strip().lower()
        alane, adp = _norm_lane(lane.get("author_lane") or lane.get("provider") or dlane), _load_optional_adapter(adapter_name)
        trusted: set[str] = ({"github-actions[bot]"} if driver in {"local_cli", "api_model"} else set()) | (set(adp.review_authors()) if adp else set())
        for lookup in (dlane, lid):
            try:
                lc = lane_configs.load_lane_config(lookup); trusted.update(a.strip().lower() for a in (*lc.default_authors, *str(env_map.get(lc.authors_env_var or "") or "").split(",")) if a.strip()); break  # noqa: E702
            except ValueError:
                continue
        pc = lane.get("provider_config") if isinstance(lane.get("provider_config"), Mapping) else {}
        trusted.update(str(a).strip().lower() for a in (pc.get("bot_authors") if isinstance(pc.get("bot_authors"), list) else ()) if str(a).strip()); cr_names = frozenset(str(n).strip().lower() for n in (pc.get("check_run_names") if isinstance(pc.get("check_run_names"), list) else ()) if str(n).strip())  # noqa: E702
        wfs, events, toks = ((pub.WORKFLOW, pub.SOURCE_WORKFLOW, f".github/workflows/{dlane.replace('_', '-')}-audit.yml") if driver in {"local_cli", "api_model"} else ()), ({str(e).strip().lower() for e in (lane.get("events") if isinstance(lane.get("events"), list) else ()) if str(e).strip()} | (set(adp.supported_event_types) if adp else set())), {str(r).strip().lower().replace("_", "-") for r in (lid, alane, dlane, adapter_name) if str(r).strip()}
        specs.append(LaneSpec(lid, alane, dlane, driver, needs, done, blocked, frozenset(trusted), frozenset(toks | {t[:-6] for t in toks if t.endswith("-audit")}), wfs, frozenset(events), adapter_name, str(lane.get("trigger_policy") or "").strip().lower() == "manual" or bool(adp and adp.opt_in_required), cr_names))
    return tuple(specs)
def _strip_and_header(text_low: str) -> tuple[str, bool, str]:
    unquoted, header, fence, in_hdr, seen_h = [], [], None, True, False
    for ln in text_low.splitlines():
        s, st = ln.lstrip(), ln.strip()
        if in_hdr and (st.startswith(("```", "~~~", ">")) or re.match(r"^(?:#+\s*)?(?:summary|details|notes)(?:\s*:|\s*$)", st) or (re.match(r"^(?:#+\s*)?findings(?:\s*:|\s*$)", st) and not re.match(r"^findings:\s+p0=\d+", st)) or (st.startswith("#") and seen_h) or len(header) >= 12):
            in_hdr = False
        elif in_hdr:
            seen_h, _ = seen_h or st.startswith("#"), header.append(ln)
        if fence:
            fence = None if s.startswith(fence) else fence
        elif s.startswith(("```", "~~~")):
            fence = s[:3]
        elif not s.startswith(">") and len(ln.expandtabs(4)) - len(ln.expandtabs(4).lstrip(" ")) < 4:
            unquoted.append(ln)
    return "\n".join(unquoted), fence is not None, "\n".join(header)
def _matches_lane_text(text_low: str, lane: LaneSpec) -> bool:
    return any(lbl.lower() in text_low for lbl in (lane.done, lane.blocked)) or any(f"<!-- {t.replace('-', '_')}_audit_state:" in text_low or f"<!-- {t}_audit_state:" in text_low or bool(re.search(rf"(?m)^#+\s*(?:{re.escape(t)}|{re.escape(t.replace('-', ' '))})\b.*\baudit\b", text_low)) for t in lane.lane_tokens)
def _verified_truncation_trailers(body: str, body_low: str, lane: LaneSpec, *, min_truncated_chars: int) -> str:
    if len(body) < min_truncated_chars:
        return ""
    lines, trailers = body_low.rstrip().splitlines(), []
    while lines and lines[-1].startswith("<!--") and lines[-1].rstrip().endswith("-->"):
        trailers.append(lines.pop())
    lines = "\n".join(lines).rstrip().splitlines()
    m = _TRUNC_FOOTER_RE.fullmatch(lines[-1].strip()) if (trailers and lines and lines[-1] == lines[-1].lstrip() and (len(lines) == 1 or not lines[-2].strip())) else None
    raw_p = m.group(1).strip() if m else ""
    return "\n".join(reversed(trailers)) if raw_p and (_norm_lane(re.sub(r"\s+", "-", raw_p)) in lane.lane_tokens or raw_p.replace(" ", "-") in lane.lane_tokens) else ""
def _parse_pub_meta(body: str, *, pr_number: int, lane: LaneSpec) -> Mapping[str, Any] | None:
    try:
        meta = pub.metadata(body) if body.count(pub.MARKER) == 1 else None
    except Exception:
        return None
    return meta if meta and meta.get("pr_number") == pr_number and str(meta.get("verdict") or "") in {"PASS", "BLOCKED"} and _norm_lane(meta.get("lane")) in lane.lane_tokens else None
def _matches_direct_trusted_verdict(*, body: str, head_sha: str, pr_number: int, lane: LaneSpec, target_label: str, expected_verdict: str, review_commit_id: str = "", min_truncated_chars: int = DEFAULT_MIN_TRUNCATED_CHARS) -> bool:
    sha_ok = lambda c: bool(_SHORT_SHA_RE.fullmatch(s := str(c or "").strip().lower())) and head_sha.startswith(s)  # noqa: E731
    if review_commit_id and not sha_ok(review_commit_id):
        return False
    body_low = body.lower()
    unquoted, unclosed, header_low = _strip_and_header(body_low)
    declared = [m.group(1).lower() for m in _DECLARED_SHA_RE.finditer(header_low)]
    if pub.MARKER in body:
        if (meta := _parse_pub_meta(body, pr_number=pr_number, lane=lane)) is None or str(meta["verdict"]) != expected_verdict:
            return False
        declared.extend((str(meta["head_sha_start"]).lower(), str(meta["head_sha_end"]).lower()))
    if not (all(sha_ok(s) for s in declared) if declared else (review_commit_id and sha_ok(review_commit_id))):
        return False
    extra = _verified_truncation_trailers(body, body_low, lane, min_truncated_chars=min_truncated_chars) if (unclosed and _matches_lane_text(header_low, lane)) else ""
    scope = f"{unquoted}\n{extra}" if extra else unquoted
    verdicts = {m.group(1).upper() for m in re.finditer(r"(?im)^\s*head\s+sha\s*[:=]\s*`?[0-9a-f]{7,40}`?\s*\r?\n\s*verdict\s*[:=]\s*`?(pass|blocked)`?\b", header_low)} | {m.group(1).upper() for t in lane.lane_tokens for m in re.finditer(rf"(?im)^(?:#+\s*)?(?:{re.escape(t)}|{re.escape(t.replace('-', ' '))})\s+audit\b[^\n]*[:\-]\s*`?(pass|blocked)`?\b", header_low)}
    if verdicts and verdicts != {expected_verdict}:
        return False
    trailers = [m.group(1).strip() for t in lane.lane_tokens for p in (t.replace("-", "_"), t) for m in re.finditer(rf"<!--\s*{re.escape(p)}_audit_state:\s*([^\s>]+)\s*-->", scope)]
    return (set(trailers) == {target_label.lower()}) if trailers else (_matches_lane_text(header_low, lane) and bool(verdicts))
def _check_attested_actions_freshness(*, repo: str, pr_number: int, head_sha: str, lane: LaneSpec, comment_id: str, body: str, cache: lib.GitHubActionsAttestationCache, min_truncated_chars: int) -> tuple[str, str]:
    marker = lib.parse_audit_run_marker(body)
    if not comment_id.isdigit() or marker is None or marker.comment_id != comment_id or not lib.audit_run_marker_body_digest_matches(body):
        return "", ""
    if pub.MARKER in body:
        meta = _parse_pub_meta(body, pr_number=pr_number, lane=lane)
        if meta is None or str(meta.get("head_sha_start") or "").lower() != head_sha or str(meta.get("head_sha_end") or "").lower() != head_sha:
            return "", ""
        verdict, repo_info, run = str(meta["verdict"]), cache.repository(), cache.actions_run(marker.run_id)
        if str(run.get("status") or "") == "completed" and run.get("conclusion") == "success":
            return ("fresh", verdict) if pub.attested(body=body, comment_id=comment_id, repo=repo, issue_number=pr_number, head_sha=head_sha, run={**run, "publication_jobs": cache.jobs(marker.run_id)}, repository=repo_info) else ("", "")
        if str(run.get("status") or "") in lib.AUDIT_RUN_NON_TERMINAL_STATUSES and run.get("conclusion") is None:
            try:
                pub.verify_run(run, repo_info, run_id=marker.run_id, terminal=False)
                if repo_info.get("full_name") == repo and meta.get("repository_id") == repo_info.get("id") and pub.matches_rendered_body(body, meta, run, int(comment_id)) and not any(isinstance(j, Mapping) and str(j.get("conclusion") or "") in _FAILED_CONCLUSIONS for j in cache.jobs(marker.run_id)):
                    return "deferred", verdict
            except Exception:
                return "", ""
        return "", ""
    wfs = lane.github_actions_workflows or (pub.SOURCE_WORKFLOW, f".github/workflows/{lane.dispatch_lane}-audit.yml")
    if lib.github_actions_comment_attested(repo=repo, body=body, comment_id=comment_id, issue_number=pr_number, head_sha=head_sha, workflow_paths=wfs, tokens=cache._tokens, **cache.lookup_kwargs()):
        for v, lbl in (("PASS", lane.done), ("BLOCKED", lane.blocked)):
            if _matches_direct_trusted_verdict(body=body, head_sha=head_sha, pr_number=pr_number, lane=lane, target_label=lbl, expected_verdict=v, min_truncated_chars=min_truncated_chars):
                return "fresh", v
    return "", ""
def evaluate_lane_freshness(*, repo: str, pr_number: int, head_sha: str, lane: LaneSpec, comments: Sequence[Mapping[str, Any]], reviews: Sequence[Mapping[str, Any]], check_runs: Sequence[Mapping[str, Any]] = (), attestation_cache: lib.GitHubActionsAttestationCache, min_truncated_chars: int = DEFAULT_MIN_TRUNCATED_CHARS, fetch_review_comments: Callable[[str, int, int], list[dict[str, Any]]] | None = None) -> tuple[str, str]:
    hsha, adp = head_sha.lower(), _load_optional_adapter(lane.adapter)
    has_adp_cr, key_id = bool(adp and (adp.check_run_app_slugs or adp.check_run_names)), lambda it: int(it["id"]) if isinstance(it.get("id"), int) or str(it.get("id") or "").isdigit() else 0  # noqa: E731
    active_reviews = [r for r in reviews if isinstance(r, Mapping) and str(r.get("state") or "").upper() not in _IGNORED_REVIEW_STATES]
    entries: list[tuple[tuple[str, str, int, int], str, Mapping[str, Any]]] = [((str(it.get("updated_at") or it.get("submitted_at") or it.get("created_at") or ""), str(it.get("created_at") or it.get("submitted_at") or ""), key_id(it), i), kind, it) for kind, seq in (("comment", comments), ("review", active_reviews)) for i, it in enumerate(seq) if isinstance(it, Mapping) and (kind == "review" or isinstance(it.get("body"), str))]
    if "check_run" in lane.events:
        entries.extend(((str(c.get("completed_at") or c.get("started_at") or ("9999" if str(c.get("status") or "").lower() != "completed" else "")), str(c.get("started_at") or ""), key_id(c), i), "check_run", c) for i, c in enumerate(check_runs) if isinstance(c, Mapping))
    for _, kind, item in sorted(entries, key=lambda r: r[0], reverse=True):
        if kind == "check_run":
            if str(item.get("head_sha") or "").strip().lower() != hsha or not any(isinstance(p, Mapping) and p.get("number") == pr_number for p in (item.get("pull_requests") if isinstance(item.get("pull_requests"), list) else ())):
                continue
            cr_d, slug, cname = dict(item), str(((item.get("app") or {}).get("slug")) or "").strip().lower(), str(item.get("name") or "").strip().lower()
            if (not (adp.is_check_run_author(cr_d) and adp.is_check_run_name(cr_d))) if has_adp_cr else (not slug or not lane.check_run_names or cname not in lane.check_run_names or (slug not in lane.trusted_authors and f"{slug}[bot]" not in lane.trusted_authors)):
                continue
            if str(item.get("status") or "").lower() != "completed":
                continue
            verdict = adp.classify_verdict({"check_run": cr_d}, check_run=cr_d) if has_adp_cr else ("done" if str(item.get("conclusion") or "").lower() in _SUCCESS_CHECKS else ("blocked" if str(item.get("conclusion") or "").lower() in _FAILED_CONCLUSIONS else None))
            if has_adp_cr and verdict == "done" and adp.check_run_done_requires_absent_same_head_review and any(str(r.get("commit_id") or "").strip().lower() == hsha and adp.is_review_author(str(((r.get("user") or {}).get("login")) or "")) for r in active_reviews):
                continue
            if verdict in {"done", "blocked", "needs"}:
                return ("fresh", lane.done) if verdict == "done" else (("fresh", lane.blocked) if verdict == "blocked" else ("stale", ""))
            continue
        author, body = str(((item.get("user") or {}).get("login")) or "").strip().lower(), str(item.get("body") or "")
        if not author or author not in lane.trusted_authors:
            continue
        if author == "github-actions[bot]":
            st, v = _check_attested_actions_freshness(repo=repo, pr_number=pr_number, head_sha=hsha, lane=lane, comment_id=str(item.get("id") or "").strip(), body=body, cache=attestation_cache, min_truncated_chars=min_truncated_chars) if kind == "comment" else ("", "")
            if st in {"fresh", "deferred"} and (lbl := (lane.done if v == "PASS" else (lane.blocked if v == "BLOCKED" else ""))):
                return st, lbl
            continue
        cid = "" if kind == "comment" else str(item.get("commit_id") or "").strip().lower()
        for v, lbl in (("PASS", lane.done), ("BLOCKED", lane.blocked)):
            if _matches_direct_trusted_verdict(body=body, head_sha=hsha, pr_number=pr_number, lane=lane, target_label=lbl, expected_verdict=v, review_commit_id=cid, min_truncated_chars=min_truncated_chars):
                return "fresh", lbl
        if adp is not None and adp.is_review_author(author):
            v_adp = (adp.classify_verdict({"comment": dict(item)}, comment_body=body) if (adp.event_type == "issue_comment" and kind == "comment" and (adp_shas := [m.group(1) for m in _DECLARED_SHA_RE.finditer(_strip_and_header(body.lower())[2])]) and all(hsha.startswith(s) for s in adp_shas)) else (adp.classify_verdict({"review": dict(item)}, review_comments=fetch_review_comments(repo, pr_number, rid)) if (adp.event_type == "pull_request_review" and kind == "review" and cid and hsha.startswith(cid) and fetch_review_comments is not None and (rid := key_id(item))) else None))
            if v_adp in {"done", "blocked", "needs"}:
                return ("fresh", lane.done) if v_adp == "done" else (("fresh", lane.blocked) if v_adp == "blocked" else ("stale", ""))
    return "stale", ""
def _fetch_paginated(path: str, *, tokens: Sequence[lib.GitHubToken], key: str = "", page_cap: int = 5) -> list[dict[str, Any]]:
    items, sep = [], ("&" if "?" in path else "?")
    for page in range(1, page_cap + 2):
        payload = lib.github_request_with_fallback("GET", f"{path}{sep}per_page=100&page={page}", tokens=tokens)
        raw = payload.get(key) if (key and isinstance(payload, Mapping)) else (payload if not key else None)
        if not isinstance(raw, list):
            raise RuntimeError(f"malformed GitHub response for {path}")
        batch = [it for it in raw if isinstance(it, dict)]
        if page > page_cap:
            if batch:
                raise RuntimeError(f"pagination limit exceeded for {path}")
            return items
        items.extend(batch); total = payload.get("total_count") if isinstance(payload, Mapping) else None  # noqa: E702
        if len(batch) < 100 or (isinstance(total, int) and len(items) >= total):
            return items
    return items
def _clear_cache(cache: lib.GitHubActionsAttestationCache) -> None:
    [getattr(cache, a).clear() for a in ("_runs", "_jobs") if isinstance(getattr(cache, a, None), dict)]
def reconcile_pr_ops(
    *, repo: str, pr_number: int, event_action: str, cfg: Mapping[str, Any], removed_label: str = "", added_label: str = "", expected_head_sha: str = "", lane_profile: str = "", local_audit_runner_enabled: bool = False, dispatch_event: str = DEFAULT_DISPATCH_EVENT, decision_authorities: Sequence[str] | None = None, env: Mapping[str, str] | None = None, dry_run: bool = False, min_truncated_chars: int = DEFAULT_MIN_TRUNCATED_CHARS, quiet_adds_trigger_events: bool = False, has_trigger_token: bool = True, defer_retry_delays: Sequence[float] = (), sleep_fn: Callable[[float], None] = time.sleep,
    fetch_pr: Callable[[str, int], Mapping[str, Any]], fetch_labels: Callable[[str, int], Sequence[str]], fetch_comments: Callable[[str, int], list[dict[str, Any]]], fetch_reviews: Callable[[str, int], list[dict[str, Any]]], fetch_commits: Callable[[str, int, Mapping[str, Any]], tuple[str, ...]], attestation_cache: lib.GitHubActionsAttestationCache, add_labels_fn: Callable[[str, int, Sequence[str], bool], None], remove_label_fn: Callable[[str, int, str], None], dispatch_fn: Callable[[str, str, dict[str, Any]], None], fetch_check_runs: Callable[[str, str], list[dict[str, Any]]] | None = None, fetch_review_comments: Callable[[str, int, int], list[dict[str, Any]]] | None = None,
) -> PrOpsResult:
    action = event_action.strip().lower()
    if action not in SUPPORTED_ACTIONS:
        return PrOpsResult("skipped", repo, pr_number, "", action, reason=f"unsupported action: {action}")
    pr = fetch_pr(repo, pr_number)
    head, base = (pr.get("head") if isinstance(pr.get("head"), Mapping) else {}), (pr.get("base") if isinstance(pr.get("base"), Mapping) else {})
    head_sha, head_repo, base_repo, pr_state = str(head.get("sha") or "").strip().lower(), str(((head.get("repo") or {}).get("full_name")) or "").strip(), str(((base.get("repo") or {}).get("full_name")) or "").strip(), str(pr.get("state") or "open").lower()
    if pr_state == "closed":
        if base_repo and base_repo.lower() != repo.lower():
            return PrOpsResult("skipped", repo, pr_number, head_sha, action, reason="closed PR repository mismatch")
        live_by_low = {lbl.lower(): lbl for lbl in fetch_labels(repo, pr_number)}
        to_rm = tuple(dict.fromkeys(live_by_low[lbl.lower()] for ln in extract_lane_specs(cfg, env=env, include_non_authority=True, all_configured=True) for lbl in (ln.needs, ln.done, ln.blocked, f"{ln.dispatch_lane}-audit-dispatch-pending") if lbl.lower() in live_by_low))
        if to_rm and not dry_run and str(fetch_pr(repo, pr_number).get("state") or "").lower() != "closed":
            return PrOpsResult("skipped", repo, pr_number, head_sha, action, reason="PR reopened before close cleanup")
        [remove_label_fn(repo, pr_number, lbl) for lbl in (() if dry_run else to_rm)]
        return PrOpsResult("ok", repo, pr_number, head_sha, action, removed_labels=to_rm, reason="cleaned audit labels on close")
    if action == "closed" or pr_state != "open" or not head_repo or head_repo.lower() != repo.lower():
        return PrOpsResult("skipped", repo, pr_number, head_sha, action, reason="PR not open or fork")
    if not _FULL_SHA_RE.fullmatch(head_sha):
        raise ValueError("PR head SHA unavailable or invalid")
    stale_ev, lanes, identity = bool(expected_head_sha and action in {"opened", "reopened", "synchronize"} and expected_head_sha.strip().lower() != head_sha), extract_lane_specs(cfg, lane_profile=lane_profile, env=env), lib.lineage_identity(cfg)
    needs_by_lbl, is_builder = {ln.needs.lower(): ln for ln in lanes}, lambda lbl: bool(n := lbl.strip().lower()) and (n.startswith("builder:") or any(k == n for k, _ in identity.labels))  # noqa: E731
    if (action == "unlabeled" and not is_builder(removed_label)) or (action == "labeled" and not is_builder(added_label) and added_label.strip().lower() not in needs_by_lbl):
        return PrOpsResult("skipped", repo, pr_number, head_sha, action, reason="unrelated label event")
    live_labels, (target, obs_author, obs_labels) = tuple(fetch_labels(repo, pr_number)), lib.lineage_snapshot(repo, pr_number, pr)
    if set(obs_labels) != set(live_labels):
        raise lineage_core.ContractError("fetched PR label snapshots differ")
    comments, commits, auths = fetch_comments(repo, pr_number), (fetch_commits(repo, pr_number, pr) if identity.enabled else ()), (tuple(decision_authorities) if decision_authorities is not None else cm_decisions.decision_authorities_from_config(cfg))
    _, lineage = lib.lineage_decision(target, identity, lineage_core.Authorities(auths), lineage_core.History(comments), author=obs_author, labels=obs_labels, commit_messages=commits)
    lineage_ready, live_by_low, reviews_cache, checks_cache, defer_idx = lineage.status == "ready", {lbl.lower(): lbl for lbl in live_labels}, None, None, 0
    add_q, add_ext, rm_stale_entries, rm_excl, rm_rearm, deferred, armed, pending = [], [], [], [], [], [], [], []
    explicit_needs = needs_by_lbl.get(added_label.strip().lower()) if action == "labeled" else None
    if explicit_needs is None and lineage_ready and (w := lineage.current_writer):
        lbl_map, def_lbl = dict(identity.labels), f"builder:{w}"
        if not ({lbl for lbl, ln in identity.labels if ln == w} | ({def_lbl} if lbl_map.get(def_lbl, w) == w else set())).intersection(live_by_low):
            (chosen_w := def_lbl if lbl_map.get(def_lbl, w) == w else next((lbl for lbl, ln in identity.labels if ln == w and lbl.startswith("builder:")), "")) and add_q.append(chosen_w)
    eval_fn = lambda ln, cs, rs, crs: evaluate_lane_freshness(repo=repo, pr_number=pr_number, head_sha=head_sha, lane=ln, comments=cs, reviews=rs, check_runs=crs, attestation_cache=attestation_cache, min_truncated_chars=min_truncated_chars, fetch_review_comments=fetch_review_comments)  # noqa: E731
    for lane in lanes:
        if explicit_needs is not None and explicit_needs.id != lane.id:
            continue
        if lineage_ready and not lineage_core.admit(lineage, lane.author_lane):
            rm_excl.extend(live_by_low[lbl.lower()] for lbl in (lane.needs, lane.done, lane.blocked, f"{lane.dispatch_lane}-audit-dispatch-pending") if lbl.lower() in live_by_low); continue  # noqa: E702
        present_terms = [live_by_low[lbl.lower()] for lbl in (lane.done, lane.blocked) if lbl.lower() in live_by_low]
        keep = cleared = False
        if present_terms or (explicit_needs is None and lineage_ready):
            reviews_cache = fetch_reviews(repo, pr_number) if reviews_cache is None else reviews_cache
            checks_cache = fetch_check_runs(repo, head_sha) if ("check_run" in lane.events and checks_cache is None and fetch_check_runs is not None) else checks_cache
            st, desired = eval_fn(lane, comments, reviews_cache, checks_cache or ())
            while st == "deferred" and not dry_run and defer_idx < len(defer_retry_delays):
                sleep_fn(defer_retry_delays[defer_idx]); defer_idx += 1; _clear_cache(attestation_cache)  # noqa: E702
                comments, reviews_cache = fetch_comments(repo, pr_number), fetch_reviews(repo, pr_number)
                checks_cache = fetch_check_runs(repo, head_sha) if ("check_run" in lane.events and fetch_check_runs is not None) else checks_cache
                st, desired = eval_fn(lane, comments, reviews_cache, checks_cache or ())
            if st == "deferred":
                keep = True; deferred.extend(present_terms or [desired])  # noqa: E702
            elif st == "fresh" and explicit_needs is None:
                keep = True
                rm_stale_entries.extend((lane, t) for t in present_terms if t.lower() != desired.lower())
                add_q.append(desired) if (lineage_ready and desired.lower() not in live_by_low) else None
                rm_stale_entries.extend((lane, live_by_low[r.lower()]) for r in (lane.needs, f"{lane.dispatch_lane}-audit-dispatch-pending") if lineage_ready and r.lower() in live_by_low)
            elif st == "stale" and present_terms:
                rm_stale_entries.extend((lane, term) for term in present_terms); cleared = True  # noqa: E702
        if not lineage_ready or keep:
            continue
        if explicit_needs is not None:
            pending.append(lane.dispatch_lane) if (lane.driver == "local_cli" and lane.needs.lower() in live_by_low) else None
        elif lane.needs.lower() not in live_by_low and not lane.manual and not stale_ev:
            (add_q if lane.driver == "local_cli" else (add_ext if has_trigger_token else deferred)).append(lane.needs); armed.append(lane.dispatch_lane) if lane.driver == "local_cli" else None  # noqa: E702
        elif lane.needs.lower() in live_by_low and lane.driver == "local_cli" and not stale_ev:
            pending.append(lane.dispatch_lane)
        elif lane.needs.lower() in live_by_low and lane.driver != "local_cli" and not stale_ev and (cleared or action in {"reopened", "synchronize", "labeled", "unlabeled"}):
            (rm_rearm.append(live_by_low[lane.needs.lower()]), add_ext.append(lane.needs)) if has_trigger_token else deferred.append(live_by_low[lane.needs.lower()])
    rm_stale = [term for _, term in rm_stale_entries]
    if (rm_excl or rm_stale_entries or rm_rearm or add_q or add_ext or armed or pending) and not dry_run:
        rc_entries = list(rm_stale_entries) + ([] if explicit_needs is not None else [(ln, "") for ln in lanes if (ln.dispatch_lane in armed or ln.dispatch_lane in pending or ln.needs in add_ext or ln.done in add_q or ln.blocked in add_q) and not any(x is ln for x, _ in rm_stale_entries)])
        fresh_c, fresh_r, _ = (fetch_comments(repo, pr_number), fetch_reviews(repo, pr_number), _clear_cache(attestation_cache)) if rc_entries else ((), (), None)
        fresh_cr = fetch_check_runs(repo, head_sha) if (rc_entries and fetch_check_runs is not None and any("check_run" in ln.events for ln, _ in rc_entries)) else ()
        recheck = fetch_pr(repo, pr_number)
        rc_by_low = {str(i.get("name") or "").lower(): str(i.get("name") or "") for i in (recheck.get("labels") or ()) if isinstance(i, Mapping) and i.get("name")}
        if str(recheck.get("state") or "").lower() != "open" or str(((recheck.get("head") or {}).get("sha")) or "").strip().lower() != head_sha or {x for x in rc_by_low if is_builder(x)} != {x for x in live_by_low if is_builder(x)} or (explicit_needs is not None and explicit_needs.needs.lower() not in rc_by_low):
            return PrOpsResult("skipped", repo, pr_number, head_sha, action, lineage.status, lineage.reason, lineage.current_writer or "", lineage.contributors, reason="PR state, head, or builder/request labels changed before mutation")
        if rc_entries:
            rm_stale, drop_l, drop_d, recheck_adds = [], set(), set(), []
            for lane, term in rc_entries:
                st, desired = eval_fn(lane, fresh_c, fresh_r, fresh_cr)
                req_lows = {lane.needs.lower(), f"{lane.dispatch_lane}-audit-dispatch-pending".lower()}
                if st in {"fresh", "deferred"}:
                    drop_l.update(x.lower() for x in (lane.needs, lane.done, lane.blocked)); (explicit_needs is None or st == "deferred") and drop_d.add(lane.dispatch_lane)  # noqa: E702
                    if st == "deferred":
                        deferred.append((term if term and term.lower() not in req_lows else "") or desired)
                    elif explicit_needs is None:
                        rm_stale.extend([*(rc_by_low[x.lower()] for x in (lane.done, lane.blocked) if x.lower() != desired.lower() and x.lower() in rc_by_low), *(rc_by_low[r] for r in req_lows if lineage_ready and r in live_by_low and r in rc_by_low)])
                        recheck_adds.append(desired) if (lineage_ready and desired.lower() not in rc_by_low) else None
                else:
                    drop_l.update(x.lower() for x in (lane.done, lane.blocked)); rm_stale.extend(rc_by_low[x.lower()] for x in (lane.done, lane.blocked) if x.lower() in rc_by_low)  # noqa: E702
                    if lineage_ready and explicit_needs is None and not lane.manual and not stale_ev and lane.needs.lower() not in rc_by_low:
                        (recheck_adds if lane.driver == "local_cli" else (add_ext if has_trigger_token else deferred)).append(lane.needs); armed.append(lane.dispatch_lane) if lane.driver == "local_cli" else None  # noqa: E702
                    elif lineage_ready and explicit_needs is None and lane.needs.lower() in rc_by_low and lane.driver == "local_cli" and not stale_ev:
                        pending.append(lane.dispatch_lane)
            if drop_l or drop_d or recheck_adds:
                add_q, add_ext, rm_rearm, armed, pending = [x for x in add_q if x.lower() not in drop_l] + recheck_adds, [x for x in add_ext if x.lower() not in drop_l], [x for x in rm_rearm if x.lower() not in drop_l], [d for d in armed if d not in drop_d], [d for d in pending if d not in drop_d]
    base_rm, rearm_rm, q_adds, e_adds, removed_rearm = tuple(dict.fromkeys([*rm_excl, *rm_stale])), tuple(dict.fromkeys(rm_rearm)), tuple(dict.fromkeys(add_q)), tuple(dict.fromkeys(add_ext)), []
    if not dry_run:
        [remove_label_fn(repo, pr_number, lbl) for lbl in base_rm]
        q_adds and add_labels_fn(repo, pr_number, q_adds, False)
        if e_adds:
            try:
                [(remove_label_fn(repo, pr_number, lbl), removed_rearm.append(lbl)) for lbl in rearm_rm]; add_labels_fn(repo, pr_number, e_adds, True)  # noqa: E702
            except Exception:
                removed_rearm and add_labels_fn(repo, pr_number, tuple(removed_rearm), False); raise  # noqa: E702
    all_rm, def_t, dispatched, targets, base_ref, def_branch = tuple(dict.fromkeys([*base_rm, *rearm_rm])), tuple(dict.fromkeys(deferred)), [], tuple(dict.fromkeys(pending if quiet_adds_trigger_events else [*armed, *pending])), str(base.get("ref") or ""), str(((base.get("repo") or {}).get("default_branch")) or "")
    if not lineage_ready:
        return PrOpsResult("skipped_lineage", repo, pr_number, head_sha, action, lineage.status, lineage.reason, contributors=lineage.contributors, removed_labels=all_rm, deferred_labels=def_t, reason=f"lineage {lineage.status}: {lineage.reason}")
    if local_audit_runner_enabled and targets and base_ref and base_ref == def_branch:
        all_local = tuple(dict.fromkeys(ln.dispatch_lane for ln in lanes if ln.driver == "local_cli" and not ln.manual))
        payloads = [{"pr_number": pr_number, "head_sha": head_sha}] if (dispatch_event != DEFAULT_DISPATCH_EVENT or (set(targets) == set(all_local) and len(all_local) > 1)) else [{"pr_number": pr_number, "head_sha": head_sha, "lane": ln} for ln in targets]
        for pl in payloads:
            not dry_run and dispatch_fn(repo, dispatch_event, pl); dispatched.append({"event_type": dispatch_event, "client_payload": pl})  # noqa: E702
    return PrOpsResult("deferred" if def_t else "ok", repo, pr_number, head_sha, action, lineage.status, lineage.reason, lineage.current_writer or "", lineage.contributors, tuple(dict.fromkeys([*q_adds, *e_adds])), all_rm, def_t, tuple(dispatched), "deferred pending publication or external trigger token" if def_t else "reconciled")
def _tokens_from_env(names: Sequence[str], env: Mapping[str, str]) -> tuple[lib.GitHubToken, ...]:
    seen: set[str] = set()
    return tuple(lib.GitHubToken(n, v) for n in names if (v := str(env.get(n) or "").strip()) and not (v in seen or seen.add(v)))
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Code Mower consolidated PR ops reconciler")
    [parser.add_argument(f, default=os.environ.get(k, d) if k else d) for f, k, d in (("--repo", "GITHUB_REPOSITORY", ""), ("--pr", "CODE_MOWER_PR_NUMBER", ""), ("--head-sha", "CODE_MOWER_HEAD_SHA", ""), ("--event-action", "CODE_MOWER_EVENT_ACTION", ""), ("--removed-label", "CODE_MOWER_REMOVED_LABEL", ""), ("--added-label", "CODE_MOWER_ADDED_LABEL", ""), ("--config", "CODE_MOWER_CONFIG_PATH", "code-mower.yml"), ("--caller-root", "CODE_MOWER_CALLER_ROOT", ""), ("--lane-profile", "CODE_MOWER_LANE_PROFILE", ""), ("--dispatch-event", "", DEFAULT_DISPATCH_EVENT))]
    [parser.add_argument(f, action="store_true") for f in ("--dry-run", "--json")]
    args = parser.parse_args(argv); repo, raw_pr = args.repo.strip(), str(args.pr).strip()  # noqa: E702
    if not repo or not re.fullmatch(r"[1-9][0-9]*", raw_pr):
        print("::error::Valid --repo and positive integer --pr are required.", file=sys.stderr); return 1  # noqa: E702
    try:
        cfg, env = cm_config.load_config(resolve_safe_config_path(args.config, caller_root=Path(args.caller_root) if args.caller_root.strip() else None)), os.environ
        if cm_config.validate_config(cfg):
            raise ValueError("code-mower.yml failed validation")
        cfg, read_t, gh_only, trig_t = provider_capabilities.normalize_config(cfg), _tokens_from_env(("CODE_MOWER_APP_TOKEN", "GITHUB_TOKEN", "DISPATCH_TOKEN"), env), _tokens_from_env(("GITHUB_TOKEN",), env), _tokens_from_env(("CODE_MOWER_APP_TOKEN", "DISPATCH_TOKEN"), env)
        if not read_t:
            raise ValueError("No GitHub token available for pr-ops")
        quiet_t, disp_t, rvar = (gh_only or read_t), (trig_t or read_t), str((cfg.get("owner_surface") if isinstance(cfg.get("owner_surface"), Mapping) else {}).get("local_audit_runner_enabled_var") or "CODE_MOWER_LOCAL_AUDIT_RUNNER_ENABLED")
        raw_toggle, ov_auth = (str(env.get("CODE_MOWER_RUNNER_ENABLED_INPUT") or "").strip() or str(env.get(rvar) or "").strip()), [a.strip() for a in str(env.get("CODE_MOWER_DECISION_AUTHORITIES_OVERRIDE") or "").split(",") if a.strip()]
        res = reconcile_pr_ops(
            repo=repo, pr_number=int(raw_pr), event_action=args.event_action, cfg=cfg, removed_label=args.removed_label, added_label=args.added_label, expected_head_sha=args.head_sha, lane_profile=args.lane_profile, local_audit_runner_enabled=raw_toggle.lower() == "true", dispatch_event=args.dispatch_event, decision_authorities=tuple(ov_auth) if ov_auth else cm_decisions.decision_authorities_from_config(cfg), env=env, dry_run=args.dry_run, quiet_adds_trigger_events=not bool(gh_only), has_trigger_token=bool(trig_t), defer_retry_delays=DEFAULT_DEFER_RETRY_DELAYS,
            fetch_pr=lambda r, n: lib.fetch_pull_request(r, n, tokens=read_t), fetch_labels=lambda r, n: lib.fetch_issue_labels(r, n, tokens=read_t),
            fetch_comments=lambda r, n: lib.lineage_history(lambda p, s: lib.github_request_with_fallback("GET", f"/repos/{r}/issues/{n}/comments?per_page={s}&page={p}", tokens=read_t, maximum_bytes=lib.GITHUB_COMMENT_RESPONSE_BYTES, include_response_bytes=True), return_raw=True, drift_retries=1, drift_retry_delay_seconds=0.5),
            fetch_reviews=lambda r, n: _fetch_paginated(f"/repos/{r}/pulls/{n}/reviews", tokens=read_t), fetch_commits=lambda r, n, p: lib.fetch_pr_commit_messages(r, n, pr_payload=p, tokens=read_t),
            fetch_check_runs=lambda r, s: _fetch_paginated(f"/repos/{r}/commits/{s}/check-runs?filter=all", tokens=read_t, key="check_runs"), fetch_review_comments=lambda r, n, rid: _fetch_paginated(f"/repos/{r}/pulls/{n}/reviews/{rid}/comments", tokens=read_t), attestation_cache=lib.GitHubActionsAttestationCache(repo=repo, tokens=read_t),
            add_labels_fn=lambda r, n, lbls, ext: lib.github_request_with_fallback("POST", f"/repos/{r}/issues/{n}/labels", tokens=trig_t if ext else quiet_t, body={"labels": list(lbls)}),
            remove_label_fn=lambda r, n, lbl: lib.github_request_with_fallback("DELETE", f"/repos/{r}/issues/{n}/labels/{quote(lbl, safe='')}", tokens=quiet_t, allow_missing=True),
            dispatch_fn=lambda r, ev, pl: lib.github_request_with_fallback("POST", f"/repos/{r}/dispatches", tokens=disp_t, body={"event_type": ev, "client_payload": pl}, allow_empty=True),
        )
    except (ValueError, RuntimeError, OSError, cm_config.ConfigError, lineage_core.ContractError) as exc:
        print(f"::error::pr-ops failed: {exc}", file=sys.stderr); return 1  # noqa: E702
    print(json.dumps(asdict(res), indent=2, sort_keys=True) if args.json else f"pr-ops {repo}#{raw_pr} ({res.event_action}): {res.status} ({res.reason})"); return 2 if (res.status == "deferred" and not args.dry_run) else 0  # noqa: E702
if __name__ == "__main__":
    raise SystemExit(main())
