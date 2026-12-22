#!/usr/bin/env python3
"""Built-in repository ROI telemetry (`code-mower stats --repo`)."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import re
import statistics
import subprocess
import sys
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple, NoReturn

from . import audit_findings, audit_publication, delta_audit

SCHEMA, ERROR_SCHEMA = "code_mower.repoStats.v1", "code_mower.repoStatsError.v1"
DEFAULT_SINCE_DAYS, MAX_SINCE_DAYS, DEFAULT_LIMIT, MAX_LIMIT = 30, 365, 50, 200
DEFAULT_REVERT_WINDOW_DAYS, MAX_REVERT_WINDOW_DAYS = 14, 90
GQL_PR_PAGE_SIZE, MAX_PR_PAGES, MAX_COMMIT_PAGES, MAX_MARKER_BYTES = 20, 15, 5, 64 * 1024
PUBLICATION_AUTHORS = audit_findings.PUBLICATION_AUTHORS
APP_AUDIT_AUTHORS = PUBLICATION_AUTHORS | frozenset({"code-mower[bot]", "code-mower-gate[bot]", "code-mower-cloud-gate[bot]", "code-mower-app[bot]"})
LANE_TRUSTED_AUTHORS: dict[str, frozenset[str]] = {lane: APP_AUDIT_AUTHORS | frozenset({f"{bot}-audit-bot", f"{bot}-audit-bot[bot]"}) for lane, bot in (("claude", "claude"), ("codex", "codex"), ("antigravity_cli", "antigravity"), ("devin_cli", "devin"))}
_AUDIT_STATE_RE = re.compile(r"<!--\s*(?P<prefix>[A-Z0-9_]+)_AUDIT_STATE:\s*(?P<state>[a-z0-9-]+)\s*-->")
_PUB_RUN_DIGEST_RE = re.compile(r"<!--\s*CODE_MOWER_AUDIT_RUN:\s*run_id=\d+\s+comment_id=(\d+)\s+body_sha256=([0-9a-f]{64})\s*-->")
_REVERT_COMMIT_RE = re.compile(r"^this reverts commit\s+([0-9a-f]{7,40})(?:\.?|,.*)$", re.IGNORECASE)
_HOTFIX_OR_REVERT_TITLE_RE = re.compile(r"^\s*(?:revert|hotfix)(?=$|[\s:(\[/-])", re.IGNORECASE)
_PR_REF_RE = re.compile(r"(?<![A-Za-z0-9_])#([1-9][0-9]*)\b")
_HEX_SHA_REF_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{10,40}(?![0-9a-f])", re.IGNORECASE)
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SYNTHETIC_FID_RE = re.compile(r"^F[1-9][0-9]*$")
_POS_U64_RE = re.compile(r"^[1-9][0-9]{0,19}$")
_PR_HISTORY_QUERY = (
    "query($owner:String!,$name:String!,$first:Int!,$after:String){repository(owner:$owner,name:$name){databaseId "
    "pullRequests(first:$first,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){pageInfo{hasNextPage endCursor}"
    "nodes{number title body state createdAt mergedAt updatedAt additions deletions mergeCommit{oid} "
    "comments(first:50){pageInfo{hasNextPage}nodes{fullDatabaseId author{__typename login} body createdAt updatedAt}}}}}}"
)


class StatsError(ValueError):
    """Expected CLI or GitHub API refusal with a safe public message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


_AuditRecord = NamedTuple("_AuditRecord", [("lane", str), ("head_sha", str), ("verdict", str), ("timestamp", datetime), ("comment_id", int), ("order", int), ("findings", tuple[dict[str, Any], ...]), ("findings_observable", bool)])


def _parse_utc(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else None
    parsed = audit_findings._parse_utc_timestamp(raw) if isinstance(raw, str) and raw.strip() else None
    return datetime.fromtimestamp(parsed[0], tz=timezone.utc) if parsed is not None else None


def _valid_sha(value: Any) -> str:
    return low if isinstance(value, str) and _SHA40_RE.fullmatch(low := value.strip().lower()) else ""


def _parse_u64_id(value: Any) -> int | None:
    n = value if type(value) is int else (int(value) if isinstance(value, str) and _POS_U64_RE.fullmatch(value) else 0)
    return n if 1 <= n < 2**64 else None


def _parse_audit_state(body: str, *, expected_lane: str | None = None) -> tuple[str, str] | None:
    if len(matches := list(_AUDIT_STATE_RE.finditer(body))) != 1:
        return None
    prefix, state = matches[0].group("prefix"), matches[0].group("state")
    for suffix, verdict in (("-audit-done", "PASS"), ("-audit-blocked", "BLOCKED")):
        if state.endswith(suffix) and (lane := state[: -len(suffix)].replace("-", "_")) and prefix == lane.upper() and (expected_lane is None or lane == expected_lane.replace("-", "_")):
            return lane, verdict
    return None


def _normalize_p0_p1(items: Sequence[Any]) -> tuple[dict[str, Any], ...]:
    return tuple(
        {"finding_id": fid.strip() if isinstance(fid := item.get("finding_id"), str) and fid.strip() else "", "severity": sev, "file": str(item.get("file") or "").strip(), "line": ln if type(ln := item.get("line", 0)) is int and ln >= 0 else 0, "title": str(item.get("title") or "").strip()}
        for item in items if isinstance(item, Mapping) and (sev := str(item.get("severity") or "").strip().upper()) in {"P0", "P1"}
    )


def _finding_dedup_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
    if isinstance(fid := item.get("finding_id"), str) and (sfid := fid.strip()) and _SYNTHETIC_FID_RE.fullmatch(sfid) is None:
        return ("id", sfid)
    return ("fallback", str(item.get("severity") or "").strip().upper(), str(item.get("file") or "").strip().lower(), item.get("line") if type(item.get("line")) is int else 0, re.sub(r"\s+", " ", str(item.get("title") or "").strip().lower()))


def _decode_findings_marker(body: str) -> tuple[str, str, str, tuple[dict[str, Any], ...], bool] | None:
    markers = list(delta_audit.ANY_FINDINGS_MARKER_RE.finditer(body))
    strict = delta_audit.STRICT_FINDINGS_MARKER_RE.fullmatch(markers[0].group(0)) if len(markers) == 1 else None
    if strict is None or not (1 <= len(tok := strict.group(1)) <= MAX_MARKER_BYTES):
        return None
    try:
        raw = base64.urlsafe_b64decode((tok + "=" * (-len(tok) % 4)).encode("ascii"))
        payload = audit_publication.decode(raw.decode("utf-8"), MAX_MARKER_BYTES) if len(raw) <= MAX_MARKER_BYTES else None
    except (binascii.Error, ValueError, UnicodeDecodeError, audit_publication.Refused):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("schema"), str) or payload["schema"] not in delta_audit.VALID_FINDINGS_SCHEMAS or not isinstance(payload.get("lane"), str) or not payload["lane"].strip() or not isinstance(payload.get("findings"), list):
        return None
    lane, p_sha, h_shas = payload["lane"].strip().lower().replace("-", "_"), payload.get("head_sha"), delta_audit.HEAD_SHA_LINE_RE.findall(body)
    if (p_sha is not None and not _valid_sha(p_sha)) or len(h_shas) > 1 or (p_sha and h_shas and p_sha != h_shas[0]) or not (head_sha := _valid_sha(p_sha or (h_shas[0] if h_shas else ""))) or (parsed_state := _parse_audit_state(body, expected_lane=lane)) is None:
        return None
    p0_p1 = _normalize_p0_p1(payload["findings"])
    verdict = "BLOCKED" if p0_p1 else parsed_state[1]
    return lane, head_sha, verdict, p0_p1, (payload.get("complete") is not False or verdict == "PASS")


def _extract_audit_records(comments: Sequence[Mapping[str, Any]], *, pr_number: int, repository_id: int | None, custom_trusted: frozenset[str] | None) -> list[_AuditRecord]:
    pub_authors = custom_trusted if custom_trusted is not None else PUBLICATION_AUTHORS
    records: list[_AuditRecord] = []
    for idx, comment in enumerate(comments):
        if not isinstance(comment, Mapping) or not isinstance(body := comment.get("body"), str) or not body or not (author := audit_findings._comment_author_login(comment)):
            continue
        cid, comment_ts = _parse_u64_id(comment.get("id")) or 0, _parse_utc(comment.get("created_at"))
        if audit_publication.MARKER in body:
            if author not in pub_authors:
                continue
            try:
                meta = audit_publication.metadata(body)
            except audit_publication.Refused:
                continue
            if meta["pr_number"] != pr_number or (repository_id is not None and meta["repository_id"] != repository_id) or audit_publication.trailer(meta) not in body:
                continue
            if d_matches := list(_PUB_RUN_DIGEST_RE.finditer(body)):
                if len(d_matches) != 1 or (cid > 0 and int(d_matches[0].group(1)) != cid):
                    continue
                rcid, exp = int(d_matches[0].group(1)), d_matches[0].group(2)
                if hashlib.sha256(body.replace(f"comment_id={rcid} body_sha256={exp} -->", f"comment_id={rcid} -->", 1).encode("utf-8")).hexdigest() != exp:
                    continue
            ts, has_f = comment_ts or datetime.fromtimestamp(meta["created_at"], tz=timezone.utc), isinstance(meta.get("findings"), list)
            imp_trunc = has_f and type(ft := meta.get("findings_total")) is int and ft > len(meta["findings"])
            obs = meta["verdict"] == "PASS" or (has_f and meta.get("findings_truncated") is not True and not imp_trunc)
            records.append(_AuditRecord(meta["lane"], meta["head_sha_start"], meta["verdict"], ts, cid, idx, _normalize_p0_p1(meta["findings"] if has_f else ()), obs))
        elif comment_ts is not None:
            if delta_audit.ANY_FINDINGS_MARKER_RE.search(body) is not None or "CODE_MOWER_AUDIT_FINDINGS" in body:
                if (dec := _decode_findings_marker(body)) is not None and author in (custom_trusted if custom_trusted is not None else LANE_TRUSTED_AUTHORS.get(dec[0], APP_AUDIT_AUTHORS)):
                    records.append(_AuditRecord(dec[0], dec[1], dec[2], comment_ts, cid, idx, dec[3], dec[4]))
            elif len(h_shas := delta_audit.HEAD_SHA_LINE_RE.findall(body)) == 1 and (st := _parse_audit_state(body)) is not None and author in (custom_trusted if custom_trusted is not None else LANE_TRUSTED_AUTHORS.get(st[0], APP_AUDIT_AUTHORS)):
                raw_bullets = audit_publication._extract_bullet_findings(body)
                p0_p1, hdr = _normalize_p0_p1(raw_bullets), audit_publication.FINDING_COUNTS_HEADER_RE.search(body)
                trunc = audit_publication.OMITTED_FINDINGS_RE.search(body) is not None or audit_publication.COMMENT_TRUNCATED_RE.search(body) is not None
                obs = st[1] == "PASS" or (not trunc and ((len(p0_p1) >= int(hdr.group(1)) + int(hdr.group(2))) if hdr is not None else bool(raw_bullets)))
                records.append(_AuditRecord(st[0], h_shas[0], st[1], comment_ts, cid, idx, p0_p1, obs))
    return sorted(records, key=lambda r: (r.timestamp, r.comment_id, r.order))


def _is_reverted_or_hotfixed(pr: Mapping[str, Any], *, pr_number: int, merged_at: datetime, window_end: datetime, merged_prs: Sequence[tuple[int, datetime, str, str, str]], commits: Sequence[tuple[str, datetime, str]]) -> bool:
    pr_title_lower, merge_sha = str(pr.get("title") or "").strip().lower(), _valid_sha(pr.get("merge_commit_sha"))

    def _matches(head_line: str, text: str) -> bool:
        plain_lines, shas, fence = [], [], ""
        for line in text.splitlines():
            s = line.strip()
            if fence:
                if s.startswith(fence) and not s.strip(fence[0]):
                    fence = ""
            elif len(s) >= 3 and s[0] in {"`", "~"} and s[:3] == s[0] * 3 and (s[0] != "`" or "`" not in s.lstrip("`")):
                fence = s[0] * (len(s) - len(s.lstrip(s[0])))
            elif s and not line.startswith(("    ", "\t")) and not s.startswith(">"):
                if m := _REVERT_COMMIT_RE.fullmatch(s):
                    shas.append(m.group(1).lower())
                else:
                    plain_lines.append(s)
        if shas:
            return bool(merge_sha and any(merge_sha.startswith(tok) for tok in shas))
        if not _HOTFIX_OR_REVERT_TITLE_RE.match(head_line):
            return False
        if pr_title_lower and head_line.strip().lower().startswith(f'revert "{pr_title_lower}"'):
            return True
        plain = "\n".join(plain_lines)
        return any(int(m) == pr_number for m in _PR_REF_RE.findall(plain)) or bool(merge_sha and any(merge_sha.startswith(tok.lower()) for tok in _HEX_SHA_REF_RE.findall(plain)))

    return any(other_num != pr_number and merged_at <= other_merged <= window_end and _matches(other_title, f"{other_title}\n{other_body}" if other_body else other_title) for other_num, other_merged, other_title, other_body, _ in merged_prs) or any(not (merge_sha and c_sha == merge_sha) and merged_at <= c_ts <= window_end and _matches(c_msg.splitlines()[0] if c_msg else "", c_msg) for c_sha, c_ts, c_msg in commits)


def compute_repo_stats(
    prs: Sequence[Mapping[str, Any]], *, comments_by_pr: Mapping[Any, Sequence[Mapping[str, Any]]],
    default_branch_commits: Sequence[Mapping[str, Any]] | None = None, now: datetime | None = None,
    revert_window_days: int = DEFAULT_REVERT_WINDOW_DAYS, trusted_authors: Sequence[str] | None = None,
    repository_id: int | None = None, commits_truncated: bool = False,
) -> dict[str, Any]:
    """Compute privacy-safe ROI telemetry metrics from PR history and attested audit comments."""
    if type(revert_window_days) is not int or not (1 <= revert_window_days <= MAX_REVERT_WINDOW_DAYS):
        raise ValueError(f"revert_window_days must be an integer in 1..{MAX_REVERT_WINDOW_DAYS}")
    if (ref_now := datetime.now(timezone.utc) if now is None else _parse_utc(now)) is None:
        raise ValueError("now must be a timezone-aware datetime")
    custom_trusted = frozenset(a.strip().casefold() for a in trusted_authors if isinstance(a, str) and a.strip()) if trusted_authors is not None else None

    latencies, merged_records, parsed_prs, seen_prs = [], [], [], set()
    for pr in prs:
        if not isinstance(pr, Mapping) or (num := audit_findings._parse_positive_id(pr.get("number"))) is None or num in seen_prs:
            continue
        seen_prs.add(num)
        created_at, merged_at = _parse_utc(pr.get("created_at")), _parse_utc(pr.get("merged_at"))
        parsed_prs.append((pr, num, merged_at))
        if merged_at is not None:
            merged_records.append((num, merged_at, str(pr.get("title") or ""), str(pr.get("body") or ""), _valid_sha(pr.get("merge_commit_sha"))))
            if created_at is not None and merged_at >= created_at:
                latencies.append((merged_at - created_at).total_seconds())
    parsed_commits = []
    for commit in default_branch_commits or ():
        if isinstance(commit, Mapping):
            inner = commit.get("commit") if isinstance(commit.get("commit"), Mapping) else {}
            if (c_ts := next((ts for raw in (*(p.get("date") for p in (inner.get("committer"), inner.get("author")) if isinstance(p, Mapping)), commit.get("committed_at"), commit.get("created_at"), commit.get("date")) if (ts := _parse_utc(raw)) is not None), None)) is not None:
                msg = inner.get("message") if isinstance(inner.get("message"), str) else commit.get("message")
                parsed_commits.append((_valid_sha(commit.get("sha")), c_ts, msg if isinstance(msg, str) else ""))

    total_prs, mature_cutoff = len(parsed_prs), ref_now - timedelta(days=revert_window_days)
    audited_prs = round_1_passed_prs = audited_changed_loc = total_p0_p1_reported = confirmed_p0_p1_count = mature_merged_prs = reverted_or_hotfixed_prs = unobservable_blocked_prs = 0
    for pr, num, merged_at in parsed_prs:
        raw_c = comments_by_pr.get(num) if num in comments_by_pr else comments_by_pr.get(str(num))
        if records := _extract_audit_records(raw_c if isinstance(raw_c, Sequence) and not isinstance(raw_c, (str, bytes)) else (), pr_number=num, repository_id=repository_id, custom_trusted=custom_trusted):
            audited_prs += 1
            if merged_at is not None:
                audited_changed_loc += (a if type(a := pr.get("additions")) is int and a >= 0 else 0) + (d if type(d := pr.get("deletions")) is int and d >= 0 else 0)
            by_sha: dict[str, list[_AuditRecord]] = {}
            for rec in records:
                by_sha.setdefault(rec.head_sha, []).append(rec)
            ordered_rounds = sorted(by_sha.values(), key=lambda g: (g[0].timestamp, g[0].comment_id, g[0].order))
            round_idx = {grp[0].head_sha: i for i, grp in enumerate(ordered_rounds)}
            if (fv := {r.lane: r.verdict for r in ordered_rounds[0]}) and all(v == "PASS" for v in fv.values()):
                round_1_passed_prs += 1
            last_pre_merge, reported_keys, blocked_p0_p1, unobs_pre_merge = {}, set(), {}, []
            for rec in records:
                r_idx = round_idx[rec.head_sha]
                if merged_at is not None and rec.timestamp <= merged_at:
                    last_pre_merge[rec.lane] = (r_idx, rec.verdict, rec.timestamp)
                    if rec.verdict == "BLOCKED" and not rec.findings_observable:
                        unobs_pre_merge.append((r_idx, rec.lane, rec.timestamp))
                for item in rec.findings:
                    key = _finding_dedup_key(item)
                    reported_keys.add(key)
                    if rec.verdict == "BLOCKED":
                        blocked_p0_p1.setdefault(key, []).append((r_idx, rec.lane, rec.timestamp))
            total_p0_p1_reported += len(reported_keys)
            if merged_at is not None and last_pre_merge and all(v == "PASS" for _, v, _ in last_pre_merge.values()):
                if any(ln in last_pre_merge and last_pre_merge[ln][0] > r_idx and last_pre_merge[ln][2] > ts for r_idx, ln, ts in unobs_pre_merge):
                    unobservable_blocked_prs += 1
                confirmed_p0_p1_count += sum(1 for occs in blocked_p0_p1.values() if any(ln in last_pre_merge and last_pre_merge[ln][1] == "PASS" and last_pre_merge[ln][0] > r_idx and last_pre_merge[ln][2] > ts for r_idx, ln, ts in occs))
        if merged_at is not None and merged_at <= mature_cutoff:
            mature_merged_prs += 1
            if not commits_truncated and _is_reverted_or_hotfixed(pr, pr_number=num, merged_at=merged_at, window_end=merged_at + timedelta(days=revert_window_days), merged_prs=merged_records, commits=parsed_commits):
                reverted_or_hotfixed_prs += 1

    median_sec, findings_complete = (round(float(statistics.median(latencies)), 2) if latencies else None), (unobservable_blocked_prs == 0)
    return {
        "schema": SCHEMA, "generated_at": ref_now.replace(microsecond=0).isoformat().replace("+00:00", "Z"), "revert_window_days": revert_window_days,
        "total_prs": total_prs, "merged_prs": len(merged_records), "audited_prs": audited_prs,
        "audited_pr_coverage": round(audited_prs / total_prs, 4) if total_prs else None,
        "median_open_to_merge_seconds": median_sec, "median_open_to_merge_hours": round(median_sec / 3600.0, 2) if median_sec is not None else None,
        "round_1_pass_rate": round(round_1_passed_prs / audited_prs, 4) if audited_prs else None, "round_1_passed_prs": round_1_passed_prs,
        "confirmed_p0_p1_per_kloc": round(confirmed_p0_p1_count / (audited_changed_loc / 1000.0), 4) if audited_changed_loc > 0 and findings_complete else None,
        "confirmed_p0_p1_count": confirmed_p0_p1_count, "total_p0_p1_reported": total_p0_p1_reported,
        "audited_changed_loc": audited_changed_loc, "findings_coverage_complete": findings_complete,
        "post_merge_revert_hotfix_rate": round(reverted_or_hotfixed_prs / mature_merged_prs, 4) if mature_merged_prs and not commits_truncated else None,
        "reverted_or_hotfixed_prs": reverted_or_hotfixed_prs, "mature_merged_prs": mature_merged_prs, "commits_truncated": bool(commits_truncated),
    }


def fetch_repo_pr_history(repo: str, *, since_days: int = DEFAULT_SINCE_DAYS, limit: int = DEFAULT_LIMIT, gh_api: Callable[[Sequence[str]], Any] | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Fetch bounded PR metadata, issue comments, and default-branch commits via `gh api`."""
    try:
        repo_slug = audit_findings.validate_repo(repo)
    except audit_findings.AuditFindingsError as exc:
        raise StatsError(exc.code, exc.message) from exc
    if type(since_days) is not int or not (1 <= since_days <= MAX_SINCE_DAYS) or type(limit) is not int or not (1 <= limit <= MAX_LIMIT):
        raise StatsError("INVALID_INPUT", f"--since must be in 1..{MAX_SINCE_DAYS} and --last in 1..{MAX_LIMIT}")
    if (ref_now := datetime.now(timezone.utc) if now is None else _parse_utc(now)) is None:
        raise StatsError("INVALID_INPUT", "now must be a timezone-aware datetime")

    runner, (owner, name), cutoff = (audit_findings._run_gh_api if gh_api is None else gh_api), repo_slug.split("/", 1), ref_now - timedelta(days=since_days)

    def _call(args: Sequence[str]) -> Any:
        try:
            return runner(args)
        except audit_findings.AuditFindingsError as exc:
            raise StatsError(exc.code, exc.message) from exc

    prs, comments_by_pr, seen_nums, after, earliest_merged, repo_id = [], {}, set(), None, None, None
    for _ in range(MAX_PR_PAGES):
        payload = _call(["graphql", "-f", f"query={_PR_HISTORY_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"first={min(GQL_PR_PAGE_SIZE, max(1, limit - len(prs)))}", *(["-f", f"after={after}"] if after is not None else [])])
        if not isinstance(payload, Mapping) or payload.get("errors"):
            raise StatsError("GH_API_ERROR", "gh api graphql returned an error response")
        data = payload.get("data")
        repo_node = data.get("repository") if isinstance(data, Mapping) and isinstance(data.get("repository"), Mapping) else None
        if repo_id is None and isinstance(repo_node, Mapping):
            repo_id = audit_findings._parse_positive_id(repo_node.get("databaseId"))
        pr_conn = repo_node.get("pullRequests") if isinstance(repo_node, Mapping) and isinstance(repo_node.get("pullRequests"), Mapping) else None
        if not isinstance(nodes := pr_conn.get("nodes") if isinstance(pr_conn, Mapping) else None, list):
            raise StatsError("INVALID_GITHUB_RESPONSE", "unexpected GraphQL pullRequests response")
        stop = False
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            if (updated_at := _parse_utc(node.get("updatedAt"))) is not None and updated_at < cutoff:
                stop = True
                break
            num, created_at, merged_at = audit_findings._parse_positive_id(node.get("number")), _parse_utc(node.get("createdAt")), _parse_utc(node.get("mergedAt"))
            if num is None or num in seen_nums or not ((merged_at and merged_at >= cutoff) or (created_at and created_at >= cutoff)):
                continue
            seen_nums.add(num)
            mc = node.get("mergeCommit") if isinstance(node.get("mergeCommit"), Mapping) else {}
            prs.append({"number": num, "title": str(node.get("title") or ""), "body": str(node.get("body") or ""), "state": str(node.get("state") or "").lower(), "created_at": node.get("createdAt"), "merged_at": node.get("mergedAt"), "additions": a if type(a := node.get("additions")) is int and a >= 0 else 0, "deletions": d if type(d := node.get("deletions")) is int and d >= 0 else 0, "merge_commit_sha": mc.get("oid")})
            if merged_at is not None and (earliest_merged is None or merged_at < earliest_merged):
                earliest_merged = merged_at
            c_conn = node.get("comments") if isinstance(node.get("comments"), Mapping) else {}
            if isinstance(c_conn.get("pageInfo"), Mapping) and c_conn["pageInfo"].get("hasNextPage"):
                try:
                    comments_by_pr[num] = audit_findings._flatten_comments(_call(["--paginate", "--slurp", f"repos/{repo_slug}/issues/{num}/comments?per_page=100"]))
                except audit_findings.AuditFindingsError as exc:
                    raise StatsError(exc.code, exc.message) from exc
            else:
                comments_by_pr[num] = [{"id": _parse_u64_id(c.get("fullDatabaseId") if c.get("fullDatabaseId") is not None else c.get("databaseId")), "user": {"login": (f"{lg}[bot]" if lg and isinstance(au, Mapping) and au.get("__typename") == "Bot" and not lg.endswith("[bot]") else lg)}, "body": c.get("body") or "", "created_at": c.get("createdAt"), "updated_at": c.get("updatedAt")} for c in (c_conn.get("nodes") or ()) if isinstance(c, Mapping) for au in (c.get("author"),) for lg in (str(au.get("login") or "").strip() if isinstance(au, Mapping) else "",)]
            if len(prs) >= limit:
                stop = True
                break
        page_info = pi if isinstance(pi := pr_conn.get("pageInfo") if isinstance(pr_conn, Mapping) else None, Mapping) else {}
        if stop or not page_info.get("hasNextPage") or not isinstance(page_info.get("endCursor"), str):
            break
        after = page_info["endCursor"]

    commits, commits_truncated = [], False
    if earliest_merged is not None:
        since_param = urllib.parse.quote(earliest_merged.replace(microsecond=0).isoformat().replace("+00:00", "Z"), safe="")
        for page in range(1, MAX_COMMIT_PAGES + 1):
            batch = _call([f"repos/{repo_slug}/commits?since={since_param}&per_page=100&page={page}"])
            if not isinstance(batch, list):
                raise StatsError("INVALID_GITHUB_RESPONSE", "unexpected commits response")
            commits.extend(item for item in batch if isinstance(item, Mapping))
            if len(batch) < 100:
                break
            commits_truncated = page == MAX_COMMIT_PAGES
    return {"repo": repo_slug, "repository_id": repo_id, "prs": prs, "comments_by_pr": comments_by_pr, "default_branch_commits": commits, "commits_truncated": commits_truncated}


def _metric_rows(report: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    pct = lambda v: "n/a" if v is None else f"{v * 100:.1f}%"  # noqa: E731
    hrs = lambda v: "n/a" if v is None else f"{v:.2f}h"  # noqa: E731
    kloc = lambda v: "n/a" if v is None else f"{v:.2f} / kLOC"  # noqa: E731
    f_note = "" if report.get("findings_coverage_complete", True) else "; metadata-only blocked rounds"
    c_note = "; commit history truncated" if report.get("commits_truncated") else ""
    return [
        ("Median open -> merge", hrs(report["median_open_to_merge_hours"]), f"{report['merged_prs']} merged PRs"),
        ("Round-1 pass rate", pct(report["round_1_pass_rate"]), f"{report['round_1_passed_prs']}/{report['audited_prs']} audited ({pct(report['audited_pr_coverage'])} coverage)"),
        ("Confirmed P0/P1 caught", kloc(report["confirmed_p0_p1_per_kloc"]), f"{report['confirmed_p0_p1_count']} confirmed / {report['total_p0_p1_reported']} reported across {report['audited_changed_loc']} LOC{f_note}"),
        (f"{report['revert_window_days']}d revert/hotfix rate", pct(report["post_merge_revert_hotfix_rate"]), f"{report['reverted_or_hotfixed_prs']}/{report['mature_merged_prs']} mature merged PRs{c_note}"),
    ]


def render_stats_text(report: Mapping[str, Any]) -> str:
    hdr, rows = f"Code Mower ROI stats — {report.get('repo', 'repository')} (last {report.get('since_days', '?')}d, {report['total_prs']} PRs)", _metric_rows(report)
    w1, w2 = max(len(r[0]) for r in rows), max(len(r[1]) for r in rows)
    return "\n".join([hdr, "-" * len(hdr), *(f"  {label:<{w1}}  {val:>{w2}}  ({detail})" for label, val, detail in rows)]) + "\n"


def render_stats_markdown(report: Mapping[str, Any]) -> str:
    return "\n".join([f"### Code Mower ROI Stats — `{report.get('repo', 'repository')}` (last {report.get('since_days', '?')}d, {report['total_prs']} PRs)", "", "| Metric | Value | Detail |", "| --- | ---: | --- |", *(f"| {label} | {val} | {detail} |" for label, val, detail in _metric_rows(report))]) + "\n"


def _slug_from_github_remote(raw_url: str) -> str | None:
    text = raw_url.strip()
    if not text or any(ch.isspace() for ch in text) or "\\" in text:
        return None
    if text.lower().startswith("git@github.com:"):
        raw_path = text.split(":", 1)[1]
        raw_path = raw_path[1:] if raw_path.startswith("/") else raw_path
    else:
        try:
            parsed = urllib.parse.urlparse(text)
            port = parsed.port
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        if scheme not in {"https", "http", "ssh"} or (parsed.hostname or "").lower() != "github.com" or parsed.netloc.count("@") > 1:
            return None
        if parsed.query or parsed.fragment or parsed.params or port is not None or (scheme == "ssh" and (parsed.username or "").lower() != "git"):
            return None
        raw_path = parsed.path[1:] if parsed.path.startswith("/") else parsed.path
    path = raw_path[:-1] if raw_path.endswith("/") else raw_path
    if "//" in path:
        return None
    path = path[:-4] if path.endswith(".git") else path
    parts = path.split("/")
    return "/".join(parts) if len(parts) == 2 and all(parts) else None


def _infer_repo_slug(repo_root: Path | None = None, *, git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> str:
    try:
        proc = (subprocess.run if git_runner is None else git_runner)(["git", "remote", "get-url", "origin"], cwd=str(repo_root) if repo_root is not None else None, check=False, shell=False, text=True, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StatsError("INVALID_INPUT", f"unable to infer --repo from git origin: {type(exc).__name__}") from None
    if proc.returncode != 0 or (slug := _slug_from_github_remote(proc.stdout)) is None:
        raise StatsError("INVALID_INPUT", "unable to infer --repo from GitHub git remote 'origin'; pass --repo OWNER/REPO")
    try:
        return audit_findings.validate_repo(slug).lower()
    except audit_findings.AuditFindingsError as exc:
        raise StatsError(exc.code, exc.message) from None


class _StatsArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise StatsError("INVALID_ARGS", "invalid stats arguments; run 'code-mower stats --help' for usage")


def main(argv: list[str] | None = None, *, gh_api: Callable[[Sequence[str]], Any] | None = None, now: datetime | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    parser = _StatsArgumentParser(prog="code-mower stats", description="Report privacy-safe ROI telemetry for a GitHub repository.")
    for flag, kw in (("--repo", {"default": None, "help": "GitHub OWNER/REPO slug (defaults to git origin remote)."}), ("--since", {"type": int, "default": DEFAULT_SINCE_DAYS, "help": f"Lookback window in days (default: {DEFAULT_SINCE_DAYS})."}), ("--last", {"type": int, "default": DEFAULT_LIMIT, "help": f"Maximum PRs to analyze (default: {DEFAULT_LIMIT})."})):
        parser.add_argument(flag, **kw)
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    fmt.add_argument("--markdown", action="store_true", help="Emit a Markdown summary table.")
    try:
        args = parser.parse_args(raw_argv)
        want_json, repo_slug = bool(args.json), args.repo
        if repo_slug is None:
            repo_slug = _infer_repo_slug()
        history = fetch_repo_pr_history(repo_slug, since_days=args.since, limit=args.last, gh_api=gh_api, now=now)
        report = {**compute_repo_stats(history["prs"], comments_by_pr=history["comments_by_pr"], default_branch_commits=history["default_branch_commits"], now=now, repository_id=history.get("repository_id"), commits_truncated=history.get("commits_truncated", False)), "repo": history["repo"], "since_days": args.since, "limit": args.last}
    except StatsError as exc:
        print(json.dumps({"schema": ERROR_SCHEMA, "ok": False, "error": exc.code, "message": exc.message}, indent=2, sort_keys=True) if want_json else f"stats error [{exc.code}]: {exc.message}", file=sys.stdout if want_json else sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else (render_stats_markdown(report) if args.markdown else render_stats_text(report)), end="\n" if args.json else "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
