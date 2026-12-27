"""Thin-caller workflow and standalone-pin upgrade helpers for `code-mower fleet upgrade`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import parse as url_parse
import argparse
import json
import math
import os
import re
import sys
import yaml

from . import __version__, config as cm_config, policy_spec, runners, upgrade
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS
from .fleet_web_metadata import _norm_ver, _vers_equal

UPSTREAM_REPO = "codemower-ai/code-mower"
FLEET_UPGRADE_SCHEMA = "code_mower.fleet_upgrade.v1"
FLEET_UPGRADE_WORKFLOWS = (".github/workflows/code-mower.yml", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-pr-ops.yml")
STANDALONE_PIN_PATH = "tools/code_mower_standalone_pin.env"
DEFAULT_TIMEOUT, MAX_TIMEOUT, MAX_WORKFLOW_FILES = 15.0, 60.0, 25
_STANDALONE_OVR_KEYS = ("CODE_MOWER_STANDALONE_COMMAND", "CODE_MOWER_STANDALONE_PATH", "CODE_MOWER_STANDALONE_SOURCE_DIR")
_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}\Z")
_THIN_USES_PATH_RE = re.compile(r"^codemower-ai/code-mower/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml\Z", re.IGNORECASE)
_IMMUTABLE_RUNTIME_REF_RE = re.compile(r"^(?:[0-9a-f]{40}|v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))\Z")
_DIRECT_SECRET_EXPR_RE = re.compile(r"^\$\{\{\s*secrets\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}\Z", re.IGNORECASE)
_REQ_RUNTIME_REUSABLES = frozenset({"codemower-ai/code-mower/.github/workflows/code-mower-gate-reusable.yml", "codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml"})
_UPSTREAM_URLS = frozenset({"https://github.com/codemower-ai/code-mower", "https://github.com/codemower-ai/code-mower.git", "git@github.com:codemower-ai/code-mower.git", "git@github.com:codemower-ai/code-mower"})

GhApiFn = Callable[..., tuple[Any | None, int | None, str | None]]


def _safe_ref(name: str) -> bool:
    return bool(name) and len(name) <= 255 and not name.startswith("/") and not name.endswith("/") and ".." not in name and "//" not in name and "@{" not in name and not any(c in ":~^?*[\\" or c.isspace() or ord(c) < 32 for c in name)


def _mapping_unique_value(node: yaml.Node | None, key: str) -> tuple[yaml.Node | None, bool]:
    if not isinstance(node, yaml.MappingNode): return None, False  # noqa: E701
    hits = [v for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == key]
    return (hits[0], False) if len(hits) == 1 else ((None, True) if len(hits) > 1 else (None, False))


def _scalar_replace_span(text: str, node: yaml.Node, new_value: str, target_ref: str) -> tuple[int, int, str] | None:
    if not isinstance(node, yaml.ScalarNode) or node.start_mark.line != node.end_mark.line or node.style not in (None, "", "'", '"'): return None  # noqa: E701
    q, start, end, repl = (node.style if node.style in ("'", '"') else ""), node.start_mark.index, node.end_mark.index, f"{node.style if node.style in (chr(39), chr(34)) else ''}{new_value}{node.style if node.style in (chr(39), chr(34)) else ''}"
    if text[start:end] != f"{q}{node.value}{q}": return None  # noqa: E701
    line_end = text.find("\n", end)
    tail_end = (len(text) if line_end == -1 else line_end)
    if tail_end > end and text[tail_end - 1] == "\r": tail_end -= 1  # noqa: E701
    if (m := re.match(r"^([ \t]*#[ \t]*)(\S+)(.*)", text[end:tail_end])) and (cmt_ver := _norm_ver(m.group(2))) is not None:
        tgt_ver = _norm_ver(target_ref)
        if tgt_ver is not None and not _vers_equal(cmt_ver, tgt_ver):
            end, repl = tail_end, f"{repl}{m.group(1)}v{tgt_ver}{m.group(3)}"
        elif tgt_ver is None and node.value != new_value:
            end, repl = tail_end, (f"{repl}{m.group(1)}{m.group(3).lstrip()}" if m.group(3).strip() else repl)
    return start, end, repl


def _valid_immutable_target_ref(raw: str) -> bool:
    return bool(_IMMUTABLE_RUNTIME_REF_RE.fullmatch(raw))


def _plan_thin_workflow_upgrade(path: str, text: str, target_ref: str) -> dict[str, Any]:
    try:
        if any(isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None) for ev in yaml.parse(text, Loader=yaml.BaseLoader)):
            return {"path": path, "state": "unsupported", "reason": "YAML anchors/aliases are not supported"}
        root = yaml.compose(text, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError): return {"path": path, "state": "unsupported", "reason": "invalid YAML"}  # noqa: E701
    jobs, dup_jobs = _mapping_unique_value(root, "jobs")
    if dup_jobs: return {"path": path, "state": "unsupported", "reason": "duplicate jobs key"}  # noqa: E701
    if not isinstance(jobs, yaml.MappingNode): return {"path": path, "state": "non_thin"}  # noqa: E701
    matches: list[tuple[str, yaml.Node, yaml.Node | None, yaml.Node | None, yaml.Node | None]] = []
    for jk, jv in jobs.value:
        if not isinstance(jk, yaml.ScalarNode) or not isinstance(jv, yaml.MappingNode): continue  # noqa: E701
        uses_node, dup_uses = _mapping_unique_value(jv, "uses")
        if dup_uses: return {"path": path, "state": "unsupported", "reason": f"duplicate uses key in job {jk.value}"}  # noqa: E701
        if not isinstance(uses_node, yaml.ScalarNode) or not uses_node.value.lower().startswith("codemower-ai/code-mower/.github/workflows/"): continue  # noqa: E701
        with_node, dup_with = _mapping_unique_value(jv, "with")
        if dup_with: return {"path": path, "state": "unsupported", "reason": f"duplicate with key in job {jk.value}"}  # noqa: E701
        rr_node, dup_rr = _mapping_unique_value(with_node, "runtime_ref")
        if dup_rr: return {"path": path, "state": "unsupported", "reason": f"duplicate runtime_ref in job {jk.value}"}  # noqa: E701
        sec_node, dup_sec = _mapping_unique_value(jv, "secrets")
        if dup_sec: return {"path": path, "state": "unsupported", "reason": f"duplicate secrets key in job {jk.value}"}  # noqa: E701
        matches.append((jk.value, uses_node, with_node, rr_node, sec_node))
    if not matches: return {"path": path, "state": "non_thin"}  # noqa: E701
    if len(matches) > 1: return {"path": path, "state": "unsupported", "reason": "multiple thin-caller jobs in workflow"}  # noqa: E701
    job_name, uses_node, with_node, rr_node, sec_node = matches[0]
    if "@" not in uses_node.value: return {"path": path, "state": "unsupported", "reason": "thin-caller uses missing @ref"}  # noqa: E701
    u_path, cur_ref = uses_node.value.rsplit("@", 1)
    if not _THIN_USES_PATH_RE.fullmatch(u_path) or u_path.lower() not in _REQ_RUNTIME_REUSABLES or not cur_ref or not _safe_ref(cur_ref) or any(c in cur_ref for c in ("#", "@", "'", '"')):
        return {"path": path, "state": "unsupported", "reason": "unexpected thin-caller uses format"}
    if rr_node is None: return {"path": path, "state": "unsupported", "reason": "missing required runtime_ref"}  # noqa: E701
    if (_SHA40_RE.fullmatch(cur_ref) or (isinstance(rr_node, yaml.ScalarNode) and _SHA40_RE.fullmatch(rr_node.value))) and not _SHA40_RE.fullmatch(target_ref):
        return {"path": path, "state": "unsupported", "reason": "sha_pin_requires_sha_target"}
    uses_span = _scalar_replace_span(text, uses_node, f"{u_path}@{target_ref}", target_ref)
    if uses_span is None: return {"path": path, "state": "unsupported", "reason": "non-rewriteable thin-caller uses scalar"}  # noqa: E701
    if not isinstance(rr_node, yaml.ScalarNode) or "${{" in rr_node.value or (rr_span := _scalar_replace_span(text, rr_node, target_ref, target_ref)) is None: return {"path": path, "state": "unsupported", "reason": "dynamic or non-rewriteable runtime_ref"}  # noqa: E701
    updated, wf_rel = text, u_path.split("/", 2)[2]
    for start, end, repl in sorted([uses_span, rr_span], key=lambda item: item[0], reverse=True): updated = updated[:start] + repl + updated[end:]  # noqa: E701
    if sec_node is not None and not isinstance(sec_node, yaml.MappingNode) and not (isinstance(sec_node, yaml.ScalarNode) and sec_node.value.strip().lower() == "inherit"):
        return {"path": path, "state": "unsupported", "reason": "unexpected secrets value in thin-caller job"}
    def _typed_scalar(n: yaml.Node) -> Any:
        if not isinstance(n, yaml.ScalarNode): return None  # noqa: E701
        if n.style in ("'", '"', "|", ">"): return n.value  # noqa: E701
        try: val = yaml.safe_load(n.value)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError): return None  # noqa: E701
        return val if isinstance(val, (bool, int, float, str)) else None
    secrets_inherit = isinstance(sec_node, yaml.ScalarNode) and sec_node.value.strip().lower() == "inherit"
    req_secrets = {k.value: (v.value.strip() if isinstance(v, yaml.ScalarNode) else "") for k, v in sec_node.value if isinstance(k, yaml.ScalarNode)} if isinstance(sec_node, yaml.MappingNode) else {}
    cfg_in_node, dup_cfg_in = _mapping_unique_value(with_node, "config_path")
    if dup_cfg_in: return {"path": path, "state": "unsupported", "reason": f"duplicate config_path in job {job_name}"}  # noqa: E701
    cfg_path_val = (cfg_in_node.value.strip() if isinstance(cfg_in_node, yaml.ScalarNode) else ("<non-scalar>" if cfg_in_node is not None else None))
    if updated == text: return {"path": path, "state": "up_to_date", "current_ref": cur_ref, "target_ref": target_ref, "reusable_path": wf_rel, "config_path": cfg_path_val}  # noqa: E701
    try:
        vjob, _ = _mapping_unique_value(_mapping_unique_value(yaml.compose(updated, Loader=yaml.BaseLoader), "jobs")[0], job_name)
        vuses, vwith = _mapping_unique_value(vjob, "uses")[0], _mapping_unique_value(vjob, "with")[0]
        vrr = _mapping_unique_value(vwith, "runtime_ref")[0]
        ok = isinstance(vuses, yaml.ScalarNode) and vuses.value == f"{u_path}@{target_ref}" and isinstance(vrr, yaml.ScalarNode) and vrr.value == target_ref
        req_inputs = {k.value: _typed_scalar(v) for k, v in vwith.value if isinstance(k, yaml.ScalarNode)} if (ok and isinstance(vwith, yaml.MappingNode)) else {}
    except (yaml.YAMLError, ValueError, TypeError, RecursionError): ok, req_inputs = False, {}  # noqa: E701
    return {"path": path, "state": "needs_upgrade", "current_ref": cur_ref, "target_ref": target_ref, "reusable_path": wf_rel, "config_path": cfg_path_val, "req_inputs": req_inputs, "req_secrets": req_secrets, "secrets_inherit": secrets_inherit, "updated_text": updated} if ok else {"path": path, "state": "unsupported", "reason": "post-rewrite YAML verification failed"}


def _rewrite_pin_version_comment(comment: str, cur_ref: str, target_ref: str) -> str:
    if (m := re.match(r"^([ \t]*#[ \t]*)(\S+)(.*)", comment)) and (cmt_ver := _norm_ver(m.group(2))) is not None:
        tgt_ver = _norm_ver(target_ref)
        if tgt_ver is not None and not _vers_equal(cmt_ver, tgt_ver):
            return f"{m.group(1)}v{tgt_ver}{m.group(3)}"
        if tgt_ver is None and cur_ref != target_ref:
            return f"{m.group(1)}{m.group(3).lstrip()}" if m.group(3).strip() else ""
    return comment


def _plan_standalone_pin_upgrade(text: str, target_ref: str) -> dict[str, Any]:
    norm = text.replace("\r\n", "\n")
    try:
        upgrade._validate_standalone_pin_shell_lines(norm, STANDALONE_PIN_PATH)
    except upgrade.UpgradeError as exc:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}
    allowed_keys = frozenset({upgrade.STANDALONE_REF_KEY, upgrade.STANDALONE_REPO_URL_KEY})
    ref_hits: list[tuple[str, str]] = []
    url_hits = 0
    for ln in norm.split("\n"):
        code_ln = upgrade._split_pin_comment(ln)[0].strip()
        if not code_ln:
            continue
        if "=" not in code_ln:
            if not set(code_ln.split()[1:]) <= allowed_keys:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "unsupported export key in standalone pin"}
            continue
        raw_k, _, raw_v = ln.partition("=")
        key = upgrade._parse_pin_assignment_key(raw_k)
        if key not in allowed_keys:
            return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"unsupported override key in standalone pin: {key}"}
        if key == upgrade.STANDALONE_REPO_URL_KEY:
            url_hits += 1
            if url_hits > 1:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"duplicate {upgrade.STANDALONE_REPO_URL_KEY}"}
            try: url_val = upgrade._parse_env_value(raw_v, key)  # noqa: E701
            except upgrade.UpgradeError as exc: return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}  # noqa: E701
            if not url_val or url_val.rstrip("/").lower() not in _UPSTREAM_URLS:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "unexpected standalone repo URL"}
        else:
            try:
                cur_ref = upgrade._parse_env_value(raw_v, key)
                upgrade._validate_pin_ref(cur_ref)
            except (upgrade.UpgradeError, ValueError) as exc:
                return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"invalid {upgrade.STANDALONE_REF_KEY} value: {exc}"}
            _, comment = upgrade._split_pin_comment(raw_v, at_word_start=False)
            ref_hits.append((cur_ref, comment))
    if not ref_hits:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"missing {upgrade.STANDALONE_REF_KEY}"}
    if len(ref_hits) > 1:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": f"duplicate {upgrade.STANDALONE_REF_KEY}"}
    cur_ref, old_comment = ref_hits[0]
    if _SHA40_RE.fullmatch(cur_ref) and not _SHA40_RE.fullmatch(target_ref):
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": "sha_pin_requires_sha_target"}
    new_comment = _rewrite_pin_version_comment(old_comment, cur_ref, target_ref)
    if cur_ref == target_ref and new_comment == old_comment:
        return {"path": STANDALONE_PIN_PATH, "state": "up_to_date", "current_ref": cur_ref, "target_ref": target_ref}
    try:
        pre_norm = norm
        if new_comment != old_comment:
            rebuilt = []
            for ln in norm.splitlines(keepends=True):
                body, eol = (ln[:-1], "\n") if ln.endswith("\n") else (ln, "")
                code_ln = upgrade._split_pin_comment(body)[0].strip()
                if code_ln and "=" in code_ln and upgrade._parse_pin_assignment_key(body.partition("=")[0]) == upgrade.STANDALONE_REF_KEY:
                    lhs, _, rhs = body.partition("=")
                    rhs_val, _ = upgrade._split_pin_comment(rhs, at_word_start=False)
                    body = f"{lhs}={rhs_val.rstrip()}{f' {new_comment.lstrip()}' if new_comment else ''}"
                rebuilt.append(body + eol)
            pre_norm = "".join(rebuilt)
        updated = upgrade._update_standalone_pin_ref_in_place(pre_norm, target_ref)
        upgrade._validate_standalone_pin_shell_lines(updated, STANDALONE_PIN_PATH)
    except upgrade.UpgradeError as exc:
        return {"path": STANDALONE_PIN_PATH, "state": "unsupported", "reason": str(exc)}
    return {"path": STANDALONE_PIN_PATH, "state": "needs_upgrade", "current_ref": cur_ref, "target_ref": target_ref, "updated_text": updated}


def _verify_regular_git_path(gh_api: GhApiFn, repo: str, base_tree: str, rel_path: str, *, tree_cache: dict[str, Mapping[str, Mapping[str, Any]]], timeout: float) -> tuple[str | None, str | None]:
    cur_tree, parts = base_tree, [p for p in rel_path.split("/") if p]
    for idx, seg in enumerate(parts):
        if cur_tree not in tree_cache:
            t_obj, _, t_err = gh_api(f"repos/{repo}/git/trees/{cur_tree}", timeout=timeout)
            if t_err is not None or not isinstance(t_obj, Mapping) or not isinstance(t_obj.get("tree"), list) or bool(t_obj.get("truncated")):
                return None, f"cannot verify git tree for {rel_path}: {t_err or 'invalid or truncated tree'}"
            tree_cache[cur_tree] = {str(e["path"]): e for e in t_obj["tree"] if isinstance(e, Mapping) and isinstance(e.get("path"), str)}
        entry = tree_cache[cur_tree].get(seg)
        if not isinstance(entry, Mapping): return None, f"git tree entry missing for {rel_path}"  # noqa: E701
        mode, etype = str(entry.get("mode") or ""), str(entry.get("type") or "")
        if idx < len(parts) - 1:
            if mode != "040000" or etype != "tree" or not _SHA40_RE.fullmatch(nxt := str(entry.get("sha") or "")):
                return None, f"non-directory parent {seg!r} (mode={mode or 'unknown'})"
            cur_tree = nxt
        else:
            if mode not in {"100644", "100755"} or etype != "blob":
                return None, f"non-regular file mode {mode or 'unknown'} (type={etype or 'unknown'})"
            return mode, None
    return None, "empty path"


def _valid_required_secret_val(raw: str | None) -> bool:
    return isinstance(raw, str) and bool(_DIRECT_SECRET_EXPR_RE.fullmatch(raw.strip()))


def _input_value_compatible(val: Any, expected_type: str) -> bool:
    if val is None or not isinstance(val, (bool, int, float, str)): return False  # noqa: E701
    if expected_type in {"", "string"}: return True  # noqa: E701
    if expected_type == "boolean": return isinstance(val, bool)  # noqa: E701
    if expected_type == "number": return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)  # noqa: E701
    return False


def _apply_repo_thin_upgrade(repo: str, default_branch: str, base_sha: str, target_ref: str, builder: str, updates: Sequence[tuple[str, ...]], *, timeout: float, gh_api: GhApiFn) -> dict[str, Any]:
    if not _safe_ref(default_branch) or not _SHA40_RE.fullmatch(base_sha) or not updates: raise ValueError("missing default branch, base SHA, or file updates for apply")  # noqa: E701
    branch = f"{builder}/fleet-upgrade-{(re.sub(r'[^A-Za-z0-9._-]+', '-', target_ref).strip('.-')[:40] or 'pin').removesuffix('.lock') or 'pin'}"
    if not _safe_ref(branch) or branch == default_branch or branch.endswith(".lock"): raise ValueError("refusing unsafe or default-branch upgrade target")  # noqa: E701
    bc, _, bc_err = gh_api(f"repos/{repo}/git/commits/{base_sha}", timeout=timeout)
    base_tree = str((bc.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc, Mapping) and isinstance(bc.get("tree"), Mapping)) else ""
    if bc_err is not None or not _SHA40_RE.fullmatch(base_tree): raise ValueError(f"cannot resolve base tree for {base_sha[:8]}: {bc_err or 'invalid commit payload'}")  # noqa: E701
    tr, _, tr_err = gh_api(f"repos/{repo}/git/trees", method="POST", timeout=timeout, body={"base_tree": base_tree, "tree": [{"path": u[0], "mode": (u[2] if len(u) > 2 else "100644"), "type": "blob", "content": u[1]} for u in updates]})
    new_tree = str(tr.get("sha") or "") if (tr_err is None and isinstance(tr, Mapping)) else ""
    if tr_err is not None or not _SHA40_RE.fullmatch(new_tree): raise ValueError(f"cannot create upgrade tree: {tr_err or 'invalid tree response'}")  # noqa: E701
    cm, _, cm_err = gh_api(f"repos/{repo}/git/commits", method="POST", timeout=timeout, body={"message": f"chore(code-mower): upgrade Code Mower pins to {target_ref}\n\nCODE_MOWER_BUILDER:{builder}", "tree": new_tree, "parents": [base_sha]})
    new_sha = str(cm.get("sha") or "") if (cm_err is None and isinstance(cm, Mapping)) else ""
    if cm_err is not None or not _SHA40_RE.fullmatch(new_sha): raise ValueError(f"cannot create upgrade commit: {cm_err or 'invalid commit response'}")  # noqa: E701
    if (br_err := gh_api(f"repos/{repo}/git/refs", method="POST", timeout=timeout, body={"ref": f"refs/heads/{branch}", "sha": new_sha})[2]) is not None: raise ValueError(f"cannot create branch {branch}: {br_err}")  # noqa: E701
    pr_payload, _, pr_err = gh_api(f"repos/{repo}/pulls", method="POST", timeout=timeout, body={"title": f"chore(code-mower): upgrade Code Mower pins to {target_ref}", "head": branch, "base": default_branch, "body": f"Updates Code Mower pins/config to `{target_ref}`:\n" + "\n".join(f"- `{u[0]}`" for u in updates)})
    if pr_err is not None or not isinstance(pr_payload, Mapping): raise ValueError(f"branch {branch} pushed ({new_sha[:8]}) but failed to open PR: {pr_err or 'invalid PR response'}")  # noqa: E701
    pr_num, pr_url = pr_payload.get("number"), str(pr_payload.get("html_url") or "")
    if not isinstance(pr_num, int): raise ValueError(f"upgrade PR created ({pr_url or branch}) without integer PR number")  # noqa: E701
    if (lbl_err := gh_api(f"repos/{repo}/issues/{pr_num}/labels", method="POST", timeout=timeout, body={"labels": [f"builder:{builder}"]})[2]) is not None: raise ValueError(f"PR #{pr_num} opened ({pr_url}) but failed to apply builder:{builder} label: {lbl_err}")  # noqa: E701
    return {"applied": True, "branch": branch, "pr_number": pr_num, "pr_url": pr_url}


def render_fleet_upgrade_text(payload: Mapping[str, Any]) -> str:
    s = payload["summary"]
    return "\n".join([f"Code Mower fleet upgrade ({payload['mode']}, target: {payload['target_ref']})", f"Repos: {s['total']} total, {s['up_to_date']} up_to_date, {s['needs_upgrade']} needs_upgrade, {s['non_thin_or_missing']} non_thin_or_missing, {s['applied']} applied, {s['errors']} errors", *(f"- {r['status']} {r['repo']}" + (f" -> PR {r.get('pr_url') or ('#' + str(r.get('pr_number')))}" if r.get("applied") else (f" ({r['error']})" if r.get("error") else (" (zero-workflow Cloud Gate)" if r.get("mode") == "cloud_zero_workflow" else ""))) for r in payload["repos"])]) + "\n"


def _doctor_fleet() -> Any:
    from . import doctor_fleet
    return doctor_fleet

def _hook(df: Any, name: str) -> Any:
    default = _EXPORT_DEFAULTS[name]
    df_val = getattr(df, name, default)
    return df_val if df_val is not default else globals()[name]

def _workflow_pin_conflict(gh_api: GhApiFn, repo: str, base_sha: str, skip_wfs: set[str], target_ref: str, *, timeout: float) -> str | None:
    df = _doctor_fleet()
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None or not isinstance(wf_entries, list):
        return None if wf_st == 404 else f"cannot inspect .github/workflows: {wf_err or 'invalid response'}"
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return "non-regular workflow entry in .github/workflows"
    wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(wfs) > MAX_WORKFLOW_FILES: return f"workflow count ({len(wfs)}) exceeds scan limit"  # noqa: E701
    for wf_p in wfs:
        wf_t, _, _, err = df._fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha, strict_utf8=True)
        if err is not None or wf_t is None: return f"unreadable {wf_p}: {err or 'empty'}"  # noqa: E701
        try: doc = yaml.load(wf_t, Loader=yaml.BaseLoader)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError): return f"invalid YAML in {wf_p}"  # noqa: E701
        if not isinstance(doc, Mapping): continue  # noqa: E701
        jobs = doc.get("jobs") if isinstance(doc.get("jobs"), Mapping) else {}
        if wf_p not in skip_wfs:
            for j in jobs.values():
                if isinstance(j, Mapping) and isinstance(u := j.get("uses"), str) and u.lower().startswith("codemower-ai/code-mower/.github/workflows/"):
                    cur_u = u.rsplit("@", 1)[1].strip() if "@" in u else ""
                    rr = str(j["with"]["runtime_ref"]).strip() if (isinstance(j.get("with"), Mapping) and j["with"].get("runtime_ref") is not None) else ""
                    if cur_u != target_ref or (rr and rr != target_ref): return f"conflicting workflow pin in {wf_p}"  # noqa: E701
        steps = [s for j in jobs.values() if isinstance(j, Mapping) and isinstance(j.get("steps"), list) for s in j["steps"] if isinstance(s, Mapping)]
        env_maps = [e for e in (doc.get("env"), *(j.get("env") for j in jobs.values() if isinstance(j, Mapping)), *(s.get("env") for s in steps)) if isinstance(e, Mapping)]
        for em in env_maps:
            if any(isinstance(em.get(k), str) and em[k].strip() for k in (*_STANDALONE_OVR_KEYS, "CODE_MOWER_STANDALONE_PIN_FILE", "CODE_MOWER_STANDALONE_VENV")): return f"standalone override in {wf_p}"  # noqa: E701
            if isinstance(su := em.get("CODE_MOWER_STANDALONE_REPO_URL"), str) and (su_c := su.strip()) and ("${{" in su_c or su_c.rstrip("/").lower() not in _UPSTREAM_URLS): return f"unexpected standalone repo URL in {wf_p}"  # noqa: E701
            if isinstance(sr := em.get("CODE_MOWER_STANDALONE_REF"), str) and (sr_c := sr.strip()) and sr_c != target_ref: return f"conflicting CODE_MOWER_STANDALONE_REF in {wf_p}"  # noqa: E701
        for st in steps:
            if isinstance(su := st.get("uses"), str) and su.lower().startswith("codemower-ai/code-mower") and (su.rsplit("@", 1)[1].strip() if "@" in su else "") != target_ref: return f"conflicting workflow pin in {wf_p}"  # noqa: E701
            if isinstance(run_s := st.get("run"), str) and ("CODE_MOWER_STANDALONE_" in run_s or "codemower-ai/code-mower@" in run_s.lower() or df.upgrade.WORKFLOW_LITERAL_PIN_RE.search(run_s)): return f"workflow shell pin/override in {wf_p}"  # noqa: E701
    return None


def _repo_has_embedded_identity_files(gh_api: GhApiFn, repo: str, base_sha: str, *, timeout: float) -> bool:
    df = _doctor_fleet()
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None or not isinstance(wf_entries, list):
        return wf_st != 404
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return True
    all_wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(all_wfs) > MAX_WORKFLOW_FILES:
        return True
    for wf_p in all_wfs:
        wf_t, _, _, err = df._fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha)
        if err is not None or wf_t is None or any(tok in wf_t for tok in ("CODE_MOWER_AUTHOR_EXCLUSION_JSON", "CODE_MOWER_AGENT_PR_RULES_JSON")):
            return True
    _, _, mac_st, mac_err = df._fetch_file_with_sha(gh_api, repo, "tools/lanes/run_mac_lane.sh", timeout=timeout, ref=base_sha)
    return mac_err is None or mac_st != 404


def _verify_upstream_reusables(upstream_gh: GhApiFn, target_ref: str, caller_contracts: Sequence[tuple[str, str, str, Mapping[str, Any], Mapping[str, str], bool]], *, timeout: float) -> None:
    df = _doctor_fleet()
    c_obj, _, c_err = upstream_gh(f"repos/{UPSTREAM_REPO}/commits/{target_ref}" if _SHA40_RE.fullmatch(target_ref) else f"repos/{UPSTREAM_REPO}/commits/refs/tags/{url_parse.quote(target_ref, safe='')}", timeout=timeout)
    c_sha = str(c_obj.get("sha") or "") if (c_err is None and isinstance(c_obj, Mapping)) else ""
    if c_err is not None or not _SHA40_RE.fullmatch(c_sha) or (_SHA40_RE.fullmatch(target_ref) and c_sha.lower() != target_ref.lower()): raise ValueError(f"cannot verify target ref {target_ref!r} on {UPSTREAM_REPO}: {c_err or 'invalid commit response'}")  # noqa: E701
    schemas: dict[str, tuple[dict[str, str], set[str], set[str], set[str]]] = {}
    for wf_rel in sorted({c[2] for c in caller_contracts}):
        wf_text, _, _, f_err = df._fetch_file_with_sha(upstream_gh, UPSTREAM_REPO, wf_rel, timeout=timeout, ref=target_ref)
        if f_err is not None or wf_text is None: raise ValueError(f"upstream reusable workflow {wf_rel}@{target_ref} not verified on {UPSTREAM_REPO}: {f_err or 'empty'}")  # noqa: E701
        try: doc = yaml.load(wf_text, Loader=yaml.BaseLoader)  # noqa: E701
        except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc: raise ValueError(f"upstream reusable workflow {wf_rel}@{target_ref} invalid YAML: {exc.__class__.__name__}") from exc  # noqa: E701
        wc = doc.get("on", {}).get("workflow_call") if (isinstance(doc, Mapping) and isinstance(doc.get("on"), Mapping)) else None
        if not isinstance(wc, Mapping): raise ValueError(f"upstream workflow {wf_rel}@{target_ref} missing on.workflow_call")  # noqa: E701
        in_map = wc["inputs"] if isinstance(wc.get("inputs"), Mapping) else {}
        sec_map = wc["secrets"] if isinstance(wc.get("secrets"), Mapping) else {}
        in_types = {k: (str(v.get("type") or "").strip().lower() if isinstance(v, Mapping) else "") for k, v in in_map.items()}
        req_in = {k for k, v in in_map.items() if isinstance(v, Mapping) and str(v.get("required") or "").strip().lower() == "true" and "default" not in v}
        req_sec = {k for k, v in sec_map.items() if isinstance(v, Mapping) and str(v.get("required") or "").strip().lower() == "true"}
        schemas[wf_rel] = (in_types, req_in, set(sec_map), req_sec)
    in_compat_fn, sec_val_fn = _hook(df, "_input_value_compatible"), _hook(df, "_valid_required_secret_val")
    for repo, wf_path, wf_rel, passed_in_map, passed_sec_map, inherit_sec in caller_contracts:
        in_types, req_in, avail_sec, req_sec = schemas[wf_rel]
        passed_in = set(passed_in_map)
        bad_types = sorted(k for k, v in passed_in_map.items() if k in in_types and not in_compat_fn(v, in_types[k]))
        sec_issues = [f"unverifiable_required_secret:{k}" for k in sorted(req_sec)] if inherit_sec else [*(f"secret:{k}" for k in sorted(set(passed_sec_map) - avail_sec)), *(f"missing_secret:{k}" for k in sorted(k for k in req_sec if not sec_val_fn(passed_sec_map.get(k))))]
        issues = [*(f"input:{k}" for k in sorted(passed_in - set(in_types))), *(f"missing_input:{k}" for k in sorted(req_in - passed_in)), *(f"input_type:{k}" for k in bad_types), *sec_issues]
        if issues:
            raise ValueError(f"upstream {wf_rel}@{target_ref} incompatible with {repo}:{wf_path} ({', '.join(issues)})")


def run_fleet_upgrade(*, target_ref: str | None = None, fleet_repos: Sequence[str] | str | None = None, fleet_config: Path | None = None, apply: bool = False, builder: str | None = None, timeout: float = DEFAULT_TIMEOUT, gh_api: GhApiFn | None = None, apply_fn: Callable[..., dict[str, Any]] | None = None, env: Mapping[str, str] | None = None, home: Path | None = None, cwd: Path | None = None) -> dict[str, Any]:
    df = _doctor_fleet()
    if not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_TIMEOUT: raise ValueError(f"--timeout must be a finite number between 0 and {int(MAX_TIMEOUT)} seconds")  # noqa: E701
    resolved_ref, clean_builder = (f"v{__version__}" if target_ref is None else target_ref.strip()), (df.agent_setup.canonicalize_builder(builder) if builder is not None else None)
    if not _hook(df, "_valid_immutable_target_ref")(resolved_ref): raise ValueError(f"invalid --target-ref {target_ref!r}: must be a vX.Y.Z release tag or lowercase 40-hex commit SHA")  # noqa: E701
    if apply and clean_builder is None: raise ValueError("--apply requires explicit --builder <vendor> for commit trailer provenance")  # noqa: E701
    eff_env = os.environ if env is None else env
    gh_host = runners.validate_host(str(eff_env.get("GH_HOST") or "github.com").strip() or "github.com")
    eff_gh = (lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT, body=None: df._default_gh_api(ep, method=method, timeout=timeout, hostname=gh_host, env=eff_env, body=body)) if gh_api is None else gh_api
    upstream_gh = (lambda ep, *, method="GET", timeout=DEFAULT_TIMEOUT, body=None: df._default_gh_api(ep, method=method, timeout=timeout, hostname="github.com", env={**eff_env, "GH_HOST": "github.com"}, body=body)) if gh_api is None else gh_api
    eff_apply, (cfg, cfg_err) = (_hook(df, "_apply_repo_thin_upgrade") if apply_fn is None else apply_fn), df._load_fleet_config(fleet_config=fleet_config, env=eff_env, home=home)
    if cfg_err is not None: raise ValueError(cfg_err.message)  # noqa: E701
    env_set = "CODE_MOWER_FLEET_REPOS" in eff_env
    repos = df._parse_repo_list(fleet_repos) if fleet_repos is not None else (df._parse_repo_list(str(eff_env.get("CODE_MOWER_FLEET_REPOS") or "").strip()) if env_set else df._parse_repo_list(cfg.get("repos")))
    if not repos and not (("repos" in cfg) or (fleet_repos is not None) or env_set) and not apply and (detected := df.detect_repo_slug(cwd or Path.cwd())): repos = [detected]  # noqa: E701
    planned, caller_contracts, need_upstream_commit = [], [], False
    for repo in repos:
        meta, _, meta_err = eff_gh(f"repos/{repo}", timeout=timeout)
        if meta_err is not None or not isinstance(meta, Mapping): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot inspect {repo}: {meta_err or 'invalid response'}"}, "", [])); continue  # noqa: E701, E702
        default_branch = str(meta.get("default_branch") or "main")
        ref_obj, _, ref_err = eff_gh(f"repos/{repo}/git/ref/heads/{url_parse.quote(default_branch, safe='/')}", timeout=timeout)
        base_sha = str((ref_obj.get("object") or {}).get("sha") or "") if (ref_err is None and isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("object"), Mapping)) else ""
        if ref_err is not None or not _SHA40_RE.fullmatch(base_sha): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot resolve {default_branch} head SHA: {ref_err or 'invalid ref'}"}, "", [])); continue  # noqa: E701, E702
        bc_obj, _, bc_err = eff_gh(f"repos/{repo}/git/commits/{base_sha}", timeout=timeout)
        base_tree = str((bc_obj.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc_obj, Mapping) and isinstance(bc_obj.get("tree"), Mapping)) else ""
        if bc_err is not None or not _SHA40_RE.fullmatch(base_tree): planned.append(({"repo": repo, "status": "error", "files": [], "applied": False, "error": f"cannot resolve base tree for {base_sha[:8]}: {bc_err or 'invalid commit payload'}"}, base_sha, [])); continue  # noqa: E701, E702
        file_rows, updates, repo_contracts, repo_err, repo_pin_upgrade, thin_cfg_paths, tree_cache = [], [], [], None, False, [], {}
        for wf_path in FLEET_UPGRADE_WORKFLOWS:
            text, _, st_code, err = df._fetch_file_with_sha(eff_gh, repo, wf_path, timeout=timeout, ref=base_sha, strict_utf8=True)
            if err is not None:
                if st_code == 404: continue  # noqa: E701
                repo_err = f"{wf_path}: {err}"; break  # noqa: E702
            wf_mode, tree_err = _hook(df, "_verify_regular_git_path")(eff_gh, repo, base_tree, wf_path, tree_cache=tree_cache, timeout=timeout)
            if tree_err is not None or wf_mode is None: repo_err = f"{wf_path}: {tree_err}"; break  # noqa: E701, E702
            plan = _hook(df, "_plan_thin_workflow_upgrade")(wf_path, text or "", resolved_ref)
            if plan["state"] == "unsupported": repo_err = f"{wf_path}: {plan.get('reason', 'unsupported thin-caller pattern')}"; break  # noqa: E701, E702
            if plan["state"] == "non_thin": file_rows.append({"path": wf_path, "state": "non_thin"}); continue  # noqa: E701, E702
            if plan.get("config_path") is not None: thin_cfg_paths.append(plan["config_path"])  # noqa: E701
            file_rows.append({"path": wf_path, "state": plan["state"], "current_ref": plan["current_ref"], "target_ref": plan["target_ref"]})
            if plan["state"] == "needs_upgrade":
                repo_contracts.append((repo, wf_path, plan["reusable_path"], plan["req_inputs"], plan["req_secrets"], plan["secrets_inherit"]))
                updates.append((wf_path, plan["updated_text"], wf_mode))
        thin_wf_paths = {f["path"] for f in file_rows if f["state"] in {"up_to_date", "needs_upgrade"}}
        has_non_thin_wf = any(f["state"] == "non_thin" for f in file_rows)
        if repo_err is None:
            pin_text, _, pin_st, pin_err = df._fetch_file_with_sha(eff_gh, repo, STANDALONE_PIN_PATH, timeout=timeout, ref=base_sha, strict_utf8=True)
            if pin_err is not None:
                if pin_st != 404: repo_err = f"{STANDALONE_PIN_PATH}: {pin_err}"  # noqa: E701
            else:
                pin_mode, pin_tree_err = _hook(df, "_verify_regular_git_path")(eff_gh, repo, base_tree, STANDALONE_PIN_PATH, tree_cache=tree_cache, timeout=timeout)
                if pin_tree_err is not None or pin_mode is None: repo_err = f"{STANDALONE_PIN_PATH}: {pin_tree_err}"  # noqa: E701
                else:
                    pin_plan = _hook(df, "_plan_standalone_pin_upgrade")(pin_text or "", resolved_ref)
                    if pin_plan["state"] == "unsupported": repo_err = f"{STANDALONE_PIN_PATH}: {pin_plan.get('reason', 'unsupported standalone pin')}"  # noqa: E701
                    else:
                        file_rows.append({"path": STANDALONE_PIN_PATH, "state": pin_plan["state"], "current_ref": pin_plan["current_ref"], "target_ref": pin_plan["target_ref"]})
                        if pin_plan["state"] == "needs_upgrade":
                            if conflict := _hook(df, "_workflow_pin_conflict")(eff_gh, repo, base_sha, {u[0] for u in updates}, resolved_ref, timeout=timeout):
                                repo_err = f"{STANDALONE_PIN_PATH}: {conflict}"
                            else:
                                updates.append((STANDALONE_PIN_PATH, pin_plan["updated_text"], pin_mode))
                                repo_pin_upgrade = True
        uses_default_cfg = all(p in {"code-mower.yml", "./code-mower.yml"} for p in thin_cfg_paths)
        zero_workflow_mode = False
        if repo_err is None and thin_wf_paths and not has_non_thin_wf and uses_default_cfg:
            _, _, pol_st, pol_err = df._fetch_file_with_sha(eff_gh, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=base_sha)
            if pol_err is not None and pol_st == 404:
                cfg_text, _, cfg_st, cfg_err = df._fetch_file_with_sha(eff_gh, repo, "code-mower.yml", timeout=timeout, ref=base_sha, strict_utf8=True)
                if cfg_err is not None:
                    if cfg_st != 404: repo_err = f"code-mower.yml: {cfg_err}"  # noqa: E701
                else:
                    cfg_mode, cfg_tree_err = _hook(df, "_verify_regular_git_path")(eff_gh, repo, base_tree, "code-mower.yml", tree_cache=tree_cache, timeout=timeout)
                    if cfg_tree_err is not None or cfg_mode is None: repo_err = f"code-mower.yml: {cfg_tree_err}"  # noqa: E701
                    else:
                        synced_cfg, cfg_changed = df.upgrade.sync_antigravity_builder_identity(cfg_text or "")
                        if cfg_changed and not _hook(df, "_repo_has_embedded_identity_files")(eff_gh, repo, base_sha, timeout=timeout):
                            cfg_valid = False
                            with suppress(cm_config.ConfigError, ValueError, TypeError):
                                cfg_valid = not cm_config.validate_config(cm_config.load_config_text(cfg_text or "")) and not cm_config.validate_config(cm_config.load_config_text(synced_cfg))
                            if cfg_valid:
                                file_rows.append({"path": "code-mower.yml", "state": "needs_upgrade", "reason": "sync_builder_antigravity"})
                                updates.append(("code-mower.yml", synced_cfg, cfg_mode))
        elif repo_err is None and not file_rows:
            pol_spec, pol_err, pol_invalid, _ = df._fetch_policy_spec(eff_gh, repo, timeout=timeout, ref=base_sha, base_tree=base_tree, tree_cache=tree_cache)
            if pol_err is not None:
                repo_err = f"{policy_spec.POLICY_SPEC_PATH}: {'invalid policy spec: ' if pol_invalid else ''}{pol_err}"
            elif pol_spec is not None:
                if conflict_err := df._check_legacy_config_conflict(eff_gh, repo, timeout=timeout, ref=base_sha):
                    repo_err = f"{policy_spec.POLICY_SPEC_PATH}: {conflict_err}"
                elif pol_spec.gate_publisher == "cloud_app":
                    has_legacy_wf, wf_scan_err = df._has_legacy_cm_workflows_at_ref(eff_gh, repo, base_sha, timeout=timeout)
                    if wf_scan_err is not None:
                        repo_err = wf_scan_err
                    elif not has_legacy_wf:
                        zero_workflow_mode = True
                        file_rows.append({"path": policy_spec.POLICY_SPEC_PATH, "state": "up_to_date", "mode": "cloud_zero_workflow"})
        if repo_err is not None: planned.append(({"repo": repo, "status": "error", "files": file_rows, "applied": False, "error": repo_err}, base_sha, [])); continue  # noqa: E701, E702
        thin_states = {f["state"] for f in file_rows if f["state"] in {"up_to_date", "needs_upgrade"}}
        status = "needs_upgrade" if "needs_upgrade" in thin_states else ("up_to_date" if "up_to_date" in thin_states else "non_thin_or_missing")
        if status == "needs_upgrade":
            caller_contracts.extend(repo_contracts)
            need_upstream_commit = need_upstream_commit or repo_pin_upgrade
        row_entry: dict[str, Any] = {"repo": repo, "default_branch": default_branch, "status": status, "files": file_rows, "applied": False}
        if zero_workflow_mode:
            row_entry["mode"] = "cloud_zero_workflow"
        planned.append((row_entry, base_sha, updates))
    if apply and (caller_contracts or need_upstream_commit): _hook(df, "_verify_upstream_reusables")(upstream_gh, resolved_ref, caller_contracts, timeout=timeout)  # noqa: E701
    results = []
    for row, base_sha, updates in planned:
        if apply and row["status"] == "needs_upgrade":
            try: row.update(eff_apply(row["repo"], row["default_branch"], base_sha, resolved_ref, clean_builder, updates, timeout=timeout, gh_api=eff_gh))  # noqa: E701
            except (ValueError, runners.RunnerError) as exc: row.update({"status": "error", "applied": False, "error": str(exc)})  # noqa: E701
        results.append(row)
    summary = {"total": len(results), "up_to_date": sum(r["status"] == "up_to_date" for r in results), "needs_upgrade": sum(r["status"] == "needs_upgrade" for r in results), "non_thin_or_missing": sum(r["status"] == "non_thin_or_missing" for r in results), "applied": sum(bool(r.get("applied")) for r in results), "errors": sum(r["status"] == "error" for r in results)}
    return {"schema_version": FLEET_UPGRADE_SCHEMA, "mode": "apply" if apply else "dry_run", "target_ref": resolved_ref, "builder": clean_builder, "repos": results, "summary": summary}


def main_fleet(argv: Sequence[str] | None = None) -> int:
    df = _doctor_fleet()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args[:1] == ["doctor"]: return df.main(raw_args[1:])  # noqa: E701
    if raw_args[:1] == ["heartbeat"]:
        from . import fleet_heartbeat
        return fleet_heartbeat.main(raw_args[1:])
    p = argparse.ArgumentParser(prog="code-mower fleet", description="Manage fleet config, fleet doctor audits, heartbeats, and thin-caller workflow upgrades.")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", add_help=False, help="Run `code-mower doctor --fleet` checks.")
    sub.add_parser("heartbeat", add_help=False, help="Run a daily transition-only fleet health heartbeat.")
    init_p = sub.add_parser("init-config", aliases=["config"], help="Write ~/.config/code-mower/fleet.json (0600) for zero-flag fleet commands.")
    for flags, kw in ((("--repos", "--fleet-repos"), {"dest": "repos", "action": "append", "default": None}), (("--worker-host",), {"default": None}), (("--runners-host",), {"default": None}), (("--cloud-gate-url",), {"default": None}), (("--gate-app-slug",), {"default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--force",), {"action": "store_true"}), (("--json",), {"action": "store_true"})):
        init_p.add_argument(*flags, **kw)
    upg_p = sub.add_parser("upgrade", help="Inspect or apply thin-caller workflow pin upgrades across fleet repos.")
    for flags, kw in ((("--target-ref",), {"default": None}), (("--fleet-repos",), {"action": "append", "default": None}), (("--fleet-config",), {"type": Path, "default": None}), (("--apply",), {"action": "store_true"}), (("--builder",), {"default": None}), (("--timeout", "--http-timeout"), {"dest": "timeout", "type": float, "default": DEFAULT_TIMEOUT}), (("--json",), {"action": "store_true"})):
        upg_p.add_argument(*flags, **kw)
    args = p.parse_args(raw_args)
    if args.command in {"init-config", "config"}:
        try: cfg_path, cfg_data = df.init_fleet_config(repos=args.repos, worker_host=args.worker_host, runners_host=args.runners_host, cloud_gate_url=args.cloud_gate_url, gate_app_slug=args.gate_app_slug, fleet_config=args.fleet_config, force=bool(args.force))  # noqa: E701
        except (ValueError, OSError, runners.RunnerError) as exc:
            print(json.dumps({"status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
        print(json.dumps({"status": STATUS_PASS, "path": str(cfg_path), "config": cfg_data}, indent=2, sort_keys=True) if args.json else f"Wrote fleet config: {cfg_path} ({len(cfg_data['repos'])} repo(s))\n", end="\n" if args.json else "")
        return 0
    if args.command == "upgrade":
        try: payload = _hook(df, "run_fleet_upgrade")(target_ref=args.target_ref, fleet_repos=args.fleet_repos, fleet_config=args.fleet_config, apply=bool(args.apply), builder=args.builder, timeout=float(args.timeout))  # noqa: E701
        except (ValueError, runners.RunnerError) as exc:
            print(json.dumps({"schema_version": FLEET_UPGRADE_SCHEMA, "status": STATUS_FAIL, "error": str(exc)}, indent=2, sort_keys=True) if args.json else f"error: {exc}", file=sys.stdout if args.json else sys.stderr)
            return 1
        print(json.dumps(payload, indent=2, sort_keys=True) if args.json else _hook(df, "render_fleet_upgrade_text")(payload), end="\n" if args.json else "")
        return 1 if payload["summary"]["errors"] else 0
    raise AssertionError(f"unhandled fleet command: {args.command}")


_EXPORT_DEFAULTS: dict[str, Any] = {n: globals()[n] for n in ("_safe_ref", "_mapping_unique_value", "_scalar_replace_span", "_valid_immutable_target_ref", "_plan_thin_workflow_upgrade", "_rewrite_pin_version_comment", "_plan_standalone_pin_upgrade", "_verify_regular_git_path", "_valid_required_secret_val", "_input_value_compatible", "_apply_repo_thin_upgrade", "render_fleet_upgrade_text", "_workflow_pin_conflict", "_repo_has_embedded_identity_files", "_verify_upstream_reusables", "run_fleet_upgrade", "main_fleet")}
