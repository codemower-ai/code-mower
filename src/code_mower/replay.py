#!/usr/bin/env python3
"""Zero-setup read-only local retroactive PR replay (`code-mower replay`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, NoReturn

from . import audit_publication, preflight, prompts as review_prompts

REPLAY_SCHEMA, REPLAY_ERROR_SCHEMA = "code_mower.replayReport.v1", "code_mower.replayError.v1"
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
EMPTY_TREE_SHA256 = "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_LAST, MAX_LAST, DEFAULT_REF, DEFAULT_MAX_DIFF_BYTES = 5, 25, "HEAD", 120_000
DEFAULT_LANES: tuple[str, ...] = ("claude", "codex")
LINE_TOLERANCE, MAX_SUBJECT_CHARS = 5, 200
EXIT_OK, EXIT_FAILED, EXIT_ERROR = 0, 1, 2
_DIFF_FLAGS = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none")
_GIT_SAFETY_OPTIONS = ("--no-optional-locks", "-c", "protocol.allow=never", "-c", "core.fsmonitor=false", "-c", "fetch.recurseSubmodules=no", "-c", "uploadpack.allowFilter=false")
_PARTIAL_CLONE_KEYS = r"^(extensions\.partialclone|remote\..*\.(promisor|partialclonefilter))$"


class ReplayError(ValueError):
    """Expected local replay configuration, git, or invocation error."""
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class ReplayCommit:
    sha: str
    parents: tuple[str, ...]
    subject: str
    files: tuple[str, ...]
    diff_text: str
    diff_bytes: int
    truncated: bool = False
    error: str | None = None
    empty_tree_sha: str = EMPTY_TREE_SHA
    @property
    def base_sha(self) -> str: return self.parents[0] if self.parents else self.empty_tree_sha


@dataclass(frozen=True)
class ReplayReport:
    schema: str
    ref: str
    lanes: tuple[str, ...]
    dry_run: bool
    read_only: bool
    egress: str
    commits_requested: int
    commits_total: int
    commits_ok: int
    commits_errored: int
    commits_skipped_oversized: int
    severity_counts: dict[str, int]
    findings_total: int
    cross_vendor: dict[str, Any]
    commits: tuple[dict[str, Any], ...]
    def to_dict(self) -> dict[str, Any]: return {**(d := asdict(self)), "lanes": list(d["lanes"]), "commits": list(d["commits"])}
    def to_json(self) -> str: return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _check_int(val: Any, name: str, lo: int, hi: int, code: str) -> int:
    if isinstance(val, bool) or type(val) is not int or not (lo <= val <= hi):
        raise ReplayError(code, f"{name} must be an integer between {lo} and {hi}")
    return val

def _check_ref(ref: Any) -> str:
    if not isinstance(ref, str) or any(ord(c) < 0x20 or ord(c) == 0x7F for c in ref):
        raise ReplayError("INVALID_REF", "git ref must be a clean non-empty string")
    try:
        return preflight.validate_base_ref(ref)
    except preflight.PreflightError as exc:
        raise ReplayError("INVALID_REF", exc.message) from exc

def _normalize_lanes(lanes: Sequence[str]) -> tuple[str, ...]:
    if isinstance(lanes, (str, bytes, bytearray)) or not isinstance(lanes, Sequence) or not lanes:
        raise ReplayError("INVALID_LANES", "lanes must be a non-empty sequence of reviewer lanes")
    resolved: list[str] = []
    for raw in lanes:
        canon = preflight.LANE_ALIASES.get(preflight._canonical_token(raw)) if isinstance(raw, str) and raw.strip() else None
        if canon not in preflight.SUPPORTED_LANES:
            raise ReplayError("INVALID_LANES", f"unsupported replay lane: {raw!r}; choose from {', '.join(preflight.SUPPORTED_LANES)}")
        if canon not in resolved:
            resolved.append(canon)
    return tuple(resolved)


def _git(root: Path, args: Sequence[str], *, max_bytes: int = preflight.MAX_RUNNER_OUTPUT_BYTES, allow_exceeded: bool = False, fail_msg: str = "", fail_code: str = "GIT_ERROR", ok_rcs: tuple[int, ...] = (0,)) -> tuple[bytes, bool]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_PROTOCOL_FROM_USER="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_SSH_COMMAND="/usr/bin/false",
    )
    try:
        res = preflight._run_bounded_subprocess(["git", *_GIT_SAFETY_OPTIONS, *args], cwd=root, timeout=30, max_stdout_bytes=max_bytes, max_stderr_bytes=64 * 1024, env=env)
    except OSError as exc:
        raise ReplayError("GIT_ERROR", "failed to execute git command") from exc
    if res.timed_out or res.stderr_exceeded or (res.stdout_exceeded and not allow_exceeded):
        raise ReplayError("GIT_ERROR", "git command timed out or exceeded output limit")
    if fail_msg and not res.stdout_exceeded and res.returncode not in ok_rcs:
        raise ReplayError(fail_code, fail_msg)
    return res.stdout, res.stdout_exceeded

def _collect_commits_with_root(
    repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
) -> tuple[Path, str, list[ReplayCommit]]:
    count, safe_ref = _check_int(last, "last", 1, MAX_LAST, "INVALID_LAST"), _check_ref(ref)
    cap = _check_int(max_diff_bytes, "max_diff_bytes", 1, preflight.MAX_PROMPT_DIFF_BYTES, "INVALID_MAX_DIFF_BYTES")
    path = Path(repo_root).expanduser().resolve()
    if not path.is_dir():
        raise ReplayError("GIT_ERROR", "repository path does not exist or is not a directory")
    top_text = _git(path, ("rev-parse", "--show-toplevel"), fail_msg="current directory is not a git repository")[0].decode("utf-8", errors="replace").rstrip("\r\n")
    if not top_text:
        raise ReplayError("GIT_ERROR", "current directory is not a git repository")
    top = Path(top_text).resolve()
    if _git(top, ("rev-parse", "--is-shallow-repository"), fail_msg="unable to inspect git repository state")[0].decode("utf-8", errors="replace").strip().lower() == "true":
        raise ReplayError("SHALLOW_REPO", "shallow git repositories are not supported for replay; fetch full history first")
    partial_cfg, _ = _git(top, ("config", "--name-only", "--get-regexp", _PARTIAL_CLONE_KEYS), fail_msg="unable to inspect git repository config", ok_rcs=(0, 1))
    if partial_cfg.decode("utf-8", errors="replace").strip():
        raise ReplayError("PARTIAL_CLONE", "partial clone git repositories are not supported for replay; use a full clone")
    obj_fmt = _git(top, ("rev-parse", "--show-object-format"), fail_msg="unable to detect git object format")[0].decode("utf-8", errors="replace").strip().lower()
    if obj_fmt == "sha1":
        sha_re, empty_tree = preflight.HEX_SHA_RE, EMPTY_TREE_SHA
    elif obj_fmt == "sha256":
        sha_re, empty_tree = _HEX_SHA256_RE, EMPTY_TREE_SHA256
    else:
        raise ReplayError("GIT_ERROR", f"unsupported git object format: {obj_fmt!r}")
    tip = _git(top, ("rev-parse", "--verify", "--end-of-options", f"{safe_ref}^{{commit}}"), fail_msg=f"git ref {safe_ref!r} did not resolve to a commit", fail_code="INVALID_REF")[0].decode("utf-8", errors="replace").strip().lower()
    if sha_re.fullmatch(tip) is None:
        raise ReplayError("INVALID_REF", f"git ref {safe_ref!r} did not resolve to a commit")
    log_raw, _ = _git(top, ("log", "--first-parent", "--no-show-signature", "--no-color", "--format=%H%x1f%P%x1f%s%x00", "-n", str(count), "--end-of-options", tip, "--"), fail_msg="failed to read recent git commit log")

    commits: list[ReplayCommit] = []
    for rec in (r.lstrip("\r\n") for r in log_raw.decode("utf-8", errors="replace").split("\x00")):
        if not rec:
            continue
        parts = rec.split("\x1f", 2)
        if len(parts) != 3:
            raise ReplayError("GIT_ERROR", "unexpected git log record format")
        sha, parents = parts[0].strip().lower(), tuple(p for p in parts[1].strip().lower().split() if p)
        subj = "".join(" " if (ord(c) < 0x20 or ord(c) == 0x7F) else c for c in parts[2]).strip()[:MAX_SUBJECT_CHARS]
        if sha_re.fullmatch(sha) is None or any(sha_re.fullmatch(p) is None for p in parents):
            raise ReplayError("GIT_ERROR", "invalid commit SHA in git log output")
        base_sha = parents[0] if parents else empty_tree
        try:
            f_raw, _ = _git(top, (*_DIFF_FLAGS, "--name-only", "-z", base_sha, sha), fail_msg=f"failed to list files for {sha[:12]}")
            files = tuple(item.decode("utf-8", errors="replace") for item in f_raw.split(b"\x00") if item)
            d_raw, exceeded = _git(top, (*_DIFF_FLAGS, base_sha, sha), max_bytes=cap, allow_exceeded=True, fail_msg=f"failed to extract diff for {sha[:12]}")
        except ReplayError as exc:
            commits.append(ReplayCommit(sha, parents, subj, (), "", 0, False, error=exc.message, empty_tree_sha=empty_tree))
            continue
        commits.append(ReplayCommit(sha, parents, subj, files, "", max(len(d_raw), cap + 1), True, empty_tree_sha=empty_tree) if exceeded else ReplayCommit(sha, parents, subj, files, d_raw.decode("utf-8", errors="replace"), len(d_raw), False, empty_tree_sha=empty_tree))
    if not commits:
        raise ReplayError("GIT_ERROR", f"no commits found for ref {safe_ref!r}")
    return top, safe_ref, commits
def collect_recent_commits(repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES) -> list[ReplayCommit]:
    """Read-only extraction of the last `last` commits and bounded diffs from `ref`."""
    return _collect_commits_with_root(repo_root, last=last, ref=ref, max_diff_bytes=max_diff_bytes)[2]


def default_replay_lane_runner(request: preflight.PreflightLaneRequest) -> Mapping[str, Any]:
    """Run local read-only reviewer CLI in an isolated empty temp dir (never touches source .git)."""
    if not preflight.VERDICT_SCHEMA_PATH.is_file():
        raise preflight.PreflightError("RUNNER_FAILED", "replay verdict schema file is unavailable")
    with tempfile.TemporaryDirectory(prefix=f"cm-replay-{request.lane}-") as tmp:
        tmp_path, workspace = Path(tmp), Path(tmp) / "workspace"
        workspace.mkdir(mode=0o700)
        os.chmod(workspace, 0o700)
        if request.lane == "codex":
            cli = preflight._resolve_cli("CODEX_CLI_PATH", "codex")
            env = {k: v for k, v in os.environ.items() if k not in preflight.SCRUBBED_ENV_KEYS}
            preflight._wire_scratch_tmpdir(env, tmp_path)
            out_path = tmp_path / "verdict.json"
            cmd = [cli, "exec", "--ignore-user-config", "--sandbox", "read-only", "--skip-git-repo-check", "--output-schema", str(preflight.VERDICT_SCHEMA_PATH), "--output-last-message", str(out_path), "-"]
            preflight._exec_lane_subprocess("codex", cmd, cwd=workspace, prompt=request.prompt, timeout=request.timeout_seconds, env=env)
            if out_path.is_symlink() or not out_path.is_file():
                raise preflight.PreflightError("RUNNER_FAILED", "codex replay lane produced no regular output file")
            if out_path.stat().st_size > preflight.MAX_RUNNER_OUTPUT_BYTES:
                raise preflight.PreflightError("INVALID_RUNNER_OUTPUT", "replay lane codex output exceeded size limit")
            try:
                return preflight._parse_json_object(out_path.read_bytes().decode("utf-8"), lane="codex")
            except (OSError, UnicodeDecodeError) as exc:
                raise preflight.PreflightError("INVALID_RUNNER_OUTPUT", "replay lane codex emitted unreadable or non-UTF-8 output") from exc
        if request.lane == "claude":
            cli = preflight._resolve_cli("CLAUDE_CLI_PATH", "claude")
            env, _ = preflight.clean_claude_cli_env(os.environ, unset_github_tokens=True, scrub_auth_overrides=True)
            for key in preflight.SCRUBBED_ENV_KEYS:
                env.pop(key, None)
            preflight._wire_scratch_tmpdir(env, tmp_path)
            try:
                compact = json.dumps(json.loads(preflight.VERDICT_SCHEMA_PATH.read_text(encoding="utf-8")), separators=(",", ":"))
            except (OSError, ValueError) as exc:
                raise preflight.PreflightError("RUNNER_FAILED", "replay verdict schema could not be loaded") from exc
            cmd = [cli, "--print", "--output-format", "json", "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands", "--permission-mode", "plan", "--tools", "", "--json-schema", compact]
            env_obj = preflight._parse_json_object(preflight._exec_lane_subprocess("claude", cmd, cwd=workspace, prompt=request.prompt, timeout=request.timeout_seconds, env=env).stdout, lane="claude")
            if env_obj.get("is_error"):
                raise preflight.PreflightError("RUNNER_FAILED", "claude replay lane reported an error envelope")
            res = env_obj.get("structured_output") if isinstance(env_obj.get("structured_output"), dict) else env_obj.get("result")
            return res if isinstance(res, dict) else (preflight._parse_json_object(res, lane="claude") if isinstance(res, str) else env_obj)
        if request.lane == "antigravity":
            return preflight.run_antigravity_lane_subprocess(
                request,
                cwd=workspace,
                tmp_path=tmp_path,
                prompt_in_cwd=True,
                context_label="replay",
            )
    raise preflight.PreflightError("INVALID_LANE", "unsupported replay lane")


def _build_prompt(commit: ReplayCommit, lane: str) -> str:
    try:
        doctrine = review_prompts.load_review_prompt(("base-audit",), prompt_dir=review_prompts.packaged_prompt_dir(), missing_ok=True).strip()
    except (OSError, ValueError):
        doctrine = ""
    hdr = f"You are running a read-only local {lane} retroactive diff-only replay audit for {commit.base_sha[:12]}..{commit.sha[:12]}.\nDo not edit files or run mutating commands. Return ONLY valid JSON with schema='codeMower.codexAudit.v1', verdict='pass'|'blocked', concise summary, and findings[] (severity P0|P1|P2|P3, concise title, repo-relative file, integer line, detail).\n"
    return f"{hdr}\n{doctrine}\n\n```diff\n{commit.diff_text}\n```\n" if doctrine else f"{hdr}\n```diff\n{commit.diff_text}\n```\n"

def _dedup_findings(items: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    seen: set[tuple[str, int, str, str]] = set()
    return [
        f
        for f in items
        if (k := (str(f["file"]), int(f["line"]), str(f["severity"]), str(f["title"]))) not in seen and not seen.add(k)
    ]


def _match_sorted_pair(
    left_s: Sequence[tuple[int, int]], right_s: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    matches: list[tuple[int, int]] = []
    i = j = 0
    while i < len(left_s) and j < len(right_s):
        if abs(left_s[i][0] - right_s[j][0]) <= LINE_TOLERANCE:
            matches.append((left_s[i][1], right_s[j][1]))
            i, j = i + 1, j + 1
        else:
            i, j = (i + 1, j) if left_s[i][0] < right_s[j][0] else (i, j + 1)
    return matches


def _match_pair_indices(
    left_items: Sequence[Mapping[str, Any]], right_items: Sequence[Mapping[str, Any]]
) -> list[tuple[int, int]]:
    by_file: tuple[dict[str, list[tuple[int, int]]], dict[str, list[tuple[int, int]]]] = ({}, {})
    for bucket, items in zip(by_file, (left_items, right_items), strict=True):
        for idx, f in enumerate(items):
            if f["file"] != audit_publication.REDACTED_PATH and int(f["line"]) > 0:
                bucket.setdefault(str(f["file"]), []).append((int(f["line"]), idx))
    matches: list[tuple[int, int]] = []
    for path, left_entries in by_file[0].items():
        matches.extend(_match_sorted_pair(sorted(left_entries), sorted(by_file[1].get(path, ()))))
    return matches


def _match_cross_vendor(claude_items: Sequence[Mapping[str, Any]], codex_items: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
    c_list, x_list = _dedup_findings(claude_items), _dedup_findings(codex_items)
    both = len(_match_pair_indices(c_list, x_list))
    return both, len(c_list) - both, len(x_list) - both


def _lines_are_connected(lines: Sequence[int]) -> bool:
    ordered = sorted(lines)
    return all(ordered[i + 1] - ordered[i] <= LINE_TOLERANCE for i in range(len(ordered) - 1))


def _match_cluster_multi_lane(
    cluster: Sequence[tuple[int, str, int]],
    cluster_lanes: Sequence[str],
    matched_by_lane: dict[str, set[int]],
) -> int:
    nodes = list(cluster)
    n = len(nodes)
    groups: list[list[int]] = []
    owner = [-1] * n
    # Phase 0: exact same-line (distance 0) groups first so identical-line consensus stays grouped.
    by_line_lane: dict[int, dict[str, list[int]]] = {}
    for u, (line_u, lane_u, _) in enumerate(nodes):
        by_line_lane.setdefault(line_u, {}).setdefault(lane_u, []).append(u)
    for line_u in sorted(by_line_lane):
        lmap = by_line_lane[line_u]
        while True:
            avail = [ln for ln in cluster_lanes if lmap.get(ln)]
            if len(avail) < 2:
                break
            g = [lmap[ln].pop() for ln in avail]
            gid = len(groups)
            groups.append(g)
            for m in g:
                owner[m] = gid

    # Phase 1: O(N) earliest-deadline cross-lane pairing on remaining unmatched nodes.
    open_s: dict[str, deque[int]] = {ln: deque() for ln in cluster_lanes}
    for u, (line_u, lane_u, _) in enumerate(nodes):
        if owner[u] != -1:
            continue
        cutoff = line_u - LINE_TOLERANCE
        for q in open_s.values():
            while q and nodes[q[0]][0] < cutoff:
                q.popleft()
        best: tuple[int, str] | None = None
        for other_ln in cluster_lanes:
            if other_ln != lane_u and open_s[other_ln]:
                cand = (nodes[open_s[other_ln][0]][0], other_ln)
                if best is None or cand < best:
                    best = cand
        if best is not None:
            _, other_ln = best
            v = open_s[other_ln].popleft()
            gid = len(groups)
            groups.append([v, u])
            owner[v] = owner[u] = gid
        else:
            open_s[lane_u].append(u)

    # Phase 2 & 3: maximize pure-pair cardinality (splitting same-line triples if needed) BEFORE
    # attaching cross-line triples, then attach remaining singletons and run a final augmenting pass.
    by_lane_line: dict[str, dict[int, list[int]]] = {ln: {} for ln in cluster_lanes}
    for u, (line_u, lane_u, _) in enumerate(nodes):
        by_lane_line[lane_u].setdefault(line_u, []).append(u)
    cursors: dict[tuple[str, int], int] = {}
    total_scans = 0
    scan_budget = max(4096, 64 * n)

    def _chain_groups(node: int, parent: Mapping[int, tuple[int, int] | None]) -> set[int]:
        used: set[int] = set()
        curr = node
        while (step := parent[curr]) is not None:
            prev_x, gid = step
            used.add(gid)
            curr = prev_x
        return used

    def _apply(end_x: int, sink_op: tuple[str, int, int], parent: Mapping[int, tuple[int, int] | None]) -> None:
        chain: list[tuple[int, int, int]] = []
        curr = end_x
        while (step := parent[curr]) is not None:
            prev_x, gid = step
            chain.append((prev_x, curr, gid))
            curr = prev_x
        chain.reverse()
        for prev_x, freed_w, gid in chain:
            g = groups[gid]
            g.remove(freed_w)
            g.append(prev_x)
            owner[prev_x] = gid
            owner[freed_w] = -1
        op, v, gid = sink_op
        if op == "pair":
            ngid = len(groups)
            groups.append([end_x, v])
            owner[end_x] = owner[v] = ngid
        elif op == "attach":
            groups[gid].append(end_x)
            owner[end_x] = gid
        elif op == "split":
            groups[gid].remove(v)
            ngid = len(groups)
            groups.append([v, end_x])
            owner[v] = owner[end_x] = ngid

    def _augment(start_u: int, *, allow_attach: bool) -> bool:
        nonlocal total_scans
        parent: dict[int, tuple[int, int] | None] = {start_u: None}
        seen_state = {(nodes[start_u][1], nodes[start_u][0])}
        q: deque[int] = deque([start_u])
        steps = 0
        while q and steps < 256 and total_scans < scan_budget:
            x = q.popleft()
            lx, lnx, _ = nodes[x]
            used_g = _chain_groups(x, parent)
            for other_ln in cluster_lanes:
                if other_ln == lnx:
                    continue
                ll_map = by_lane_line[other_ln]
                for dist in range(LINE_TOLERANCE + 1):
                    for lv in ((lx,) if dist == 0 else (lx - dist, lx + dist)):
                        cand_list = ll_map.get(lv)
                        if not cand_list:
                            continue
                        clen = len(cand_list)
                        ckey = (other_ln, lv)
                        start_pos = cursors.get(ckey, 0) % clen
                        seen_sigs: set[tuple[tuple[str, int], ...]] = set()
                        for off in range(clen):
                            if total_scans >= scan_budget:
                                return False
                            total_scans += 1
                            pos = (start_pos + off) % clen
                            v = cand_list[pos]
                            gid = owner[v]
                            if gid == -1:
                                if v == start_u:
                                    continue
                                cursors[ckey] = (pos + 1) % clen
                                _apply(x, ("pair", v, -1), parent)
                                return True
                            if gid in used_g:
                                continue
                            g = groups[gid]
                            sig = tuple(sorted((nodes[m][1], nodes[m][0]) for m in g))
                            if sig in seen_sigs:
                                continue
                            seen_sigs.add(sig)
                            steps += 1
                            if steps > 256:
                                return False
                            g_lanes = {nodes[m][1] for m in g}
                            if allow_attach and len(g) < len(cluster_lanes) and lnx not in g_lanes:
                                cursors[ckey] = (pos + 1) % clen
                                _apply(x, ("attach", v, gid), parent)
                                return True
                            if len(g) >= 3 and _lines_are_connected([nodes[m][0] for m in g if m != v]):
                                cursors[ckey] = (pos + 1) % clen
                                _apply(x, ("split", v, gid), parent)
                                return True
                            if len(g) == 2:
                                w = g[0] if g[1] == v else g[1]
                                w_state = (nodes[w][1], nodes[w][0])
                                if w not in parent and w_state not in seen_state:
                                    seen_state.add(w_state)
                                    parent[w] = (x, gid)
                                    q.append(w)
                            elif len(g) >= 3 and lnx in g_lanes:
                                w = next(m for m in g if nodes[m][1] == lnx)
                                w_state = (nodes[w][1], nodes[w][0])
                                new_lines = [nodes[m][0] for m in g if m != w] + [lx]
                                if w not in parent and w_state not in seen_state and _lines_are_connected(new_lines):
                                    seen_state.add(w_state)
                                    parent[w] = (x, gid)
                                    q.append(w)
        return False

    def _run_augment(*, allow_attach: bool) -> None:
        failed_starts: set[tuple[str, int]] = set()
        changed = True
        while changed and total_scans < scan_budget:
            changed = False
            for u in range(n):
                if owner[u] != -1:
                    continue
                key = (nodes[u][1], nodes[u][0])
                if key in failed_starts:
                    continue
                if _augment(u, allow_attach=allow_attach):
                    changed = True
                    failed_starts.clear()
                else:
                    failed_starts.add(key)

    _run_augment(allow_attach=False)

    attach_by_missing: dict[str, dict[int, list[int]]] = {ln: {} for ln in cluster_lanes}
    for gid, g in enumerate(groups):
        g_lanes = {nodes[m][1] for m in g}
        for ml in cluster_lanes:
            if ml not in g_lanes:
                for m in g:
                    attach_by_missing[ml].setdefault(nodes[m][0], []).append(gid)
    for u, (line_u, lane_u, _) in enumerate(nodes):
        if owner[u] != -1:
            continue
        m_map = attach_by_missing[lane_u]
        for dist in range(LINE_TOLERANCE + 1):
            attached = False
            for lv in ((line_u,) if dist == 0 else (line_u - dist, line_u + dist)):
                bucket = m_map.get(lv)
                while bucket:
                    gid = bucket[-1]
                    if len(groups[gid]) >= len(cluster_lanes) or any(nodes[m][1] == lane_u for m in groups[gid]):
                        bucket.pop()
                    else:
                        break
                if bucket:
                    gid = bucket.pop()
                    groups[gid].append(u)
                    owner[u] = gid
                    attached = True
                    break
            if attached:
                break

    _run_augment(allow_attach=True)

    shared = 0
    for g in groups:
        if len(g) >= 2:
            shared += 1
            for m in g:
                _, ln, idx = nodes[m]
                matched_by_lane[ln].add(idx)
    return shared


def _match_multi_vendor(
    succeeded: Mapping[str, Sequence[Mapping[str, Any]]], lanes: Sequence[str]
) -> tuple[int, dict[str, int]]:
    deduped = {ln: _dedup_findings(succeeded[ln]) for ln in lanes}
    matched_by_lane: dict[str, set[int]] = {ln: set() for ln in lanes}
    by_file: dict[str, list[tuple[int, str, int]]] = {}
    for ln in lanes:
        for idx, f in enumerate(deduped[ln]):
            if f["file"] != audit_publication.REDACTED_PATH and int(f["line"]) > 0:
                by_file.setdefault(str(f["file"]), []).append((int(f["line"]), ln, idx))
    shared_total = 0
    for entries in by_file.values():
        entries.sort()
        clusters: list[list[tuple[int, str, int]]] = []
        for item in entries:
            if not clusters or item[0] - clusters[-1][-1][0] > LINE_TOLERANCE:
                clusters.append([item])
            else:
                clusters[-1].append(item)
        for cluster in clusters:
            cluster_lanes = sorted({ln for _, ln, _ in cluster})
            if len(cluster_lanes) < 2:
                continue
            if len(cluster_lanes) == 2:
                la, lb = cluster_lanes
                left_s = [(line, idx) for line, ln, idx in cluster if ln == la]
                right_s = [(line, idx) for line, ln, idx in cluster if ln == lb]
                pairs = _match_sorted_pair(left_s, right_s)
                shared_total += len(pairs)
                for ia, ib in pairs:
                    matched_by_lane[la].add(ia)
                    matched_by_lane[lb].add(ib)
                continue
            shared_total += _match_cluster_multi_lane(cluster, cluster_lanes, matched_by_lane)

    unique_only = {ln: len(deduped[ln]) - len(matched_by_lane[ln]) for ln in lanes}
    return shared_total, unique_only


def run_replay(
    repo_root: Path | str, *, last: int = DEFAULT_LAST, ref: str = DEFAULT_REF, lanes: Sequence[str] = DEFAULT_LANES,
    dry_run: bool = False, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES, timeout_seconds: int = preflight.DEFAULT_TIMEOUT_SECONDS,
    runner: preflight.RunnerCallable | None = None,
) -> ReplayReport:
    """Run read-only retroactive replay across recent local commits."""
    selected = _normalize_lanes(lanes)
    if type(dry_run) is not bool:
        raise ReplayError("INVALID_ARGS", "dry_run must be a boolean")
    _check_int(timeout_seconds, "timeout", 1, preflight.MAX_TIMEOUT_SECONDS, "INVALID_TIMEOUT")
    top, safe_ref, commits = _collect_commits_with_root(repo_root, last=last, ref=ref, max_diff_bytes=max_diff_bytes)
    invoke, sev_counts = (default_replay_lane_runner if runner is None else runner), {s: 0 for s in audit_publication.FINDING_SEVERITIES}
    ok_n = err_n = skip_n = both_n = claude_n = codex_n = comp_n = 0
    include_generalized = "antigravity" in selected
    ordered_selected = tuple(sorted(selected))
    pair_stats: dict[str, dict[str, int]] = {
        f"{a}_vs_{b}": {"comparable_commits": 0, "both": 0, f"{a}_only": 0, f"{b}_only": 0}
        for i, a in enumerate(ordered_selected)
        for b in ordered_selected[i + 1 :]
    }
    multi_unique: dict[str, int] = {ln: 0 for ln in selected}
    rows: list[dict[str, Any]] = []
    for c in commits:
        base = {"sha": c.sha, "parents": list(c.parents), "subject": c.subject, "files": list(c.files), "diff_bytes": c.diff_bytes, "truncated": c.truncated}
        if c.error is not None:
            err_n += 1
            rows.append({**base, "status": "error", "error_code": "GIT_ERROR", "message": c.error, "lanes": [], "findings_total": 0})
            continue
        if c.truncated:
            skip_n += 1
            rows.append({**base, "status": "skipped_oversized", "lanes": [], "findings_total": 0})
            continue
        if not c.diff_text.strip():
            rows.append({**base, "status": "skipped_empty", "lanes": [], "findings_total": 0})
            continue
        if dry_run:
            rows.append({**base, "status": "planned", "planned_lanes": list(selected), "lanes": [], "findings_total": 0})
            continue
        lane_rows, succeeded, had_err, c_total = [], {}, False, 0
        for ln in selected:
            req = preflight.PreflightLaneRequest(ln, c.base_sha, c.base_sha, c.sha, c.diff_text, {"files": len(c.files), "diff_bytes": c.diff_bytes}, _build_prompt(c, ln), top, timeout_seconds)
            try:
                payload, full_findings = preflight.normalize_lane_result(ln, invoke(req), fail_on="P2")
            except Exception as exc:
                had_err = True
                code, msg = (exc.code, exc.message) if isinstance(exc, preflight.PreflightError) else ("RUNNER_FAILED", f"replay lane {ln} raised an unexpected error")
                lane_rows.append({"lane": ln, "vendor_family": preflight.LANE_VENDOR_FAMILY[ln], "status": "error", "error_code": code, "message": msg, "findings_total": 0, "findings": []})
                continue
            succeeded[ln], c_total = full_findings, c_total + len(full_findings)
            for f in full_findings:
                sev_counts[f["severity"]] += 1
            lane_rows.append({"status": "ok", **payload})
        err_n, ok_n, status = (err_n + 1, ok_n, "error") if had_err else (err_n, ok_n + 1, "ok")
        if include_generalized:
            succeeded_lanes = [ln for ln in selected if ln in succeeded]
            pair_results: dict[tuple[str, str], tuple[int, int, int]] = {}
            for i, a in enumerate(ordered_selected):
                for b in ordered_selected[i + 1 :]:
                    if a in succeeded and b in succeeded:
                        pb, pa, pb_only = _match_cross_vendor(succeeded[a], succeeded[b])
                        pair_results[(a, b)] = (pb, pa, pb_only)
                        entry = pair_stats[f"{a}_vs_{b}"]
                        entry["comparable_commits"] += 1
                        entry["both"] += pb
                        entry[f"{a}_only"] += pa
                        entry[f"{b}_only"] += pb_only
            if len(selected) == 2 and len(succeeded_lanes) == 2:
                a, b = ordered_selected
                pb, pa, pb_only = pair_results[(a, b)]
                comp_n, both_n = comp_n + 1, both_n + pb
                multi_unique[a] += pa
                multi_unique[b] += pb_only
            elif len(selected) >= 3 and len(succeeded_lanes) == len(selected):
                shared_c, uniq_c = _match_multi_vendor(succeeded, succeeded_lanes)
                comp_n, both_n = comp_n + 1, both_n + shared_c
                for ln, cnt in uniq_c.items():
                    multi_unique[ln] += cnt
        elif "claude" in succeeded and "codex" in succeeded:
            b, co, xo = _match_cross_vendor(succeeded["claude"], succeeded["codex"])
            comp_n, both_n, claude_n, codex_n = comp_n + 1, both_n + b, claude_n + co, codex_n + xo
        rows.append({**base, "status": status, "lanes": lane_rows, "findings_total": c_total})
    cross_vendor: dict[str, Any] = (
        {
            "comparable_commits": comp_n,
            "both": both_n,
            **{f"{ln}_only": multi_unique[ln] for ln in selected},
            "pairs": pair_stats,
        }
        if include_generalized
        else {"comparable_commits": comp_n, "both": both_n, "claude_only": claude_n, "codex_only": codex_n}
    )
    return ReplayReport(REPLAY_SCHEMA, safe_ref, selected, dry_run, True, "none" if dry_run else "selected_vendor_clis", last, len(commits), ok_n, err_n, skip_n, sev_counts, sum(sev_counts.values()), cross_vendor, tuple(rows))


def render_replay_text(report: ReplayReport) -> str:
    """Render a concise human-readable local replay summary."""
    mode = "DRY-RUN PLAN" if report.dry_run else "LIVE REPLAY"
    egress = "offline, zero code egress" if report.dry_run else f"diffs sent to vendor CLIs: {', '.join(report.lanes)}"
    lines = [f"Code Mower Local Replay [{mode}] (read-only; {egress})", f"Ref: {report.ref} | Lanes: {', '.join(report.lanes)} | Commits: {report.commits_total} (ok={report.commits_ok}, error={report.commits_errored}, skipped_oversized={report.commits_skipped_oversized})", ""]
    for c in report.commits:
        lines.append(f"- {c['sha'][:10]} [{c['status']}] {len(c['files'])} file(s), {c['diff_bytes']}B — {c['subject']}")
        if c["status"] == "error" and c.get("message"):
            lines.append(f"    [git] ERROR [{c.get('error_code', 'GIT_ERROR')}]: {c['message']}")
        for ln in c["lanes"]:
            if ln["status"] == "error":
                lines.append(f"    [{ln['lane']}] ERROR [{ln['error_code']}]: {ln['message']}")
            else:
                verdict = str(ln.get("verdict", "pass")).upper()
                total = int(ln.get("findings_total", len(ln["findings"])))
                note = " — blocked with no structured findings" if verdict == "BLOCKED" and total == 0 else ""
                lines.append(f"    [{ln['lane']}] {verdict} (blocking={ln.get('blocking_count', 0)}, findings_total={total}){note}")
            lines.extend(f"      - [{f['severity']}] {f['title']} -- {f['file']}:{f['line']}" if f["line"] else f"      - [{f['severity']}] {f['title']} -- {f['file']}" for f in ln["findings"])
            if ln.get("findings_truncated"):
                lines.append(f"      ... ({int(ln.get('findings_total', 0)) - len(ln['findings'])} additional finding(s) omitted from display)")
    sc, cv = report.severity_counts, report.cross_vendor
    only_parts = [f"{k}={cv[k]}" for k in cv if k.endswith("_only")]
    cv_summary = ", ".join([f"both={cv['both']}", *only_parts])
    lines.extend(["", f"Findings: P0={sc['P0']}, P1={sc['P1']}, P2={sc['P2']}, P3={sc['P3']} (total={report.findings_total})", f"Cross-vendor unique catches ({cv['comparable_commits']} comparable commit(s)): {cv_summary}"])
    return "\n".join(lines) + "\n"


class _ReplayArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ReplayError("INVALID_ARGS", "invalid replay CLI arguments; run 'code-mower replay --help' for usage")

def main(argv: list[str] | None = None, *, runner: preflight.RunnerCallable | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    p = _ReplayArgumentParser(prog="code-mower replay", description="Run read-only local retroactive PR replay (--dry-run is offline; live mode sends diffs to selected vendor CLIs).")
    for flag, kw in (("--repo", {"default": "."}), ("--last", {"type": int, "default": DEFAULT_LAST}), ("--ref", {"default": DEFAULT_REF}), ("--lanes", {"default": ",".join(DEFAULT_LANES)}), ("--max-diff-bytes", {"type": int, "default": DEFAULT_MAX_DIFF_BYTES}), ("--timeout", {"type": int, "default": preflight.DEFAULT_TIMEOUT_SECONDS}), ("--dry-run", {"action": "store_true"}), ("--json", {"action": "store_true"})):
        p.add_argument(flag, **kw)
    try:
        args = p.parse_args(raw_argv)
        want_json = bool(args.json)
        report = run_replay(args.repo, last=args.last, ref=args.ref, lanes=[x.strip() for x in args.lanes.split(",")], dry_run=args.dry_run, max_diff_bytes=args.max_diff_bytes, timeout_seconds=args.timeout, runner=runner)
    except Exception as exc:
        code, msg = (exc.code, exc.message) if isinstance(exc, ReplayError) else ("INTERNAL_ERROR", "unexpected internal error during replay execution")
        print(json.dumps({"schema": REPLAY_ERROR_SCHEMA, "read_only": True, "error_code": code, "message": msg, "exit_code": EXIT_ERROR}, indent=2, sort_keys=True)) if want_json else print(f"replay error [{code}]: {msg}", file=sys.stderr)
        return EXIT_ERROR
    print(report.to_json() if want_json else render_replay_text(report), end="\n" if want_json else "")
    if report.dry_run:
        return EXIT_FAILED if (report.commits_errored > 0 and not any(c["status"] == "planned" for c in report.commits)) else EXIT_OK
    attempted = report.commits_ok + report.commits_errored
    succeeded_reviews = sum(1 for c in report.commits for ln in c["lanes"] if ln.get("status") == "ok")
    return EXIT_FAILED if (attempted > 0 and succeeded_reviews == 0) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
