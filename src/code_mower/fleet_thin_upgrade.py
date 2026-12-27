"""Thin-caller workflow and standalone-pin upgrade helpers for `code-mower fleet upgrade`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any
import math
import re
import yaml

from . import upgrade
from .fleet_web_metadata import _norm_ver, _vers_equal

UPSTREAM_REPO = "codemower-ai/code-mower"
FLEET_UPGRADE_SCHEMA = "code_mower.fleet_upgrade.v1"
FLEET_UPGRADE_WORKFLOWS = (".github/workflows/code-mower.yml", ".github/workflows/code-mower-gate.yml", ".github/workflows/code-mower-pr-ops.yml")
STANDALONE_PIN_PATH = "tools/code_mower_standalone_pin.env"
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
