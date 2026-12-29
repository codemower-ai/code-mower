"""GitHub file/pagination, policy spec, and pin evaluation helpers for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib import parse as url_parse
import base64
import re
import yaml

from . import config as cm_config, onboarding_v2, policy_spec
from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_WARN, DoctorCheck
from .fleet_health_checks import MAX_API_PAGES, GhApiFn
from .fleet_legacy_scan import _is_legacy_cm_workflow_name, _workflow_has_cm_invocation
from .fleet_thin_upgrade import MAX_WORKFLOW_FILES, _SHA40_RE, _verify_regular_git_path
from .fleet_web_metadata import _norm_ver as _norm_ver, _vers_equal as _vers_equal

MAX_FILE_BYTES = 512 * 1024

_POLICY_YAML_ERR_MAP = (
    ("anchors and aliases", "YAML anchors/aliases are not allowed"),
    ("explicit yaml tag", "explicit YAML tags are not allowed"),
    ("duplicate yaml key", "duplicate YAML mapping key"),
    ("mapping key must be a scalar", "YAML mapping keys must be strings"),
    ("exceeds maximum allowed size", "exceeds maximum allowed size"),
)
_POLICY_SCHEMA_ERR_MAP = (
    ("exceeds maximum allowed size", "exceeds maximum allowed size"), ("top-level document must be a mapping", "top-level document must be a mapping"),
    ("unknown policy spec key", "unknown policy spec key(s)"), ("unknown blocking key", "unknown blocking key(s)"),
    ("unknown budgets key", "unknown budgets key(s)"), ("unknown auto_approve key", "unknown auto_approve key(s)"),
    ("version must be", f"version must be {policy_spec.POLICY_SPEC_VERSION}"), ("blocking.severities", "invalid blocking.severities"),
    ("blocking.p2_round_limit", "invalid blocking.p2_round_limit"), ("blocking must be", "blocking must be a mapping"),
    ("lanes", "invalid lanes configuration"), ("gate_publisher", "invalid gate_publisher (expected cloud_app or github_actions)"),
    ("auto_approve", "invalid auto_approve configuration"), ("protected_paths", "invalid protected_paths"),
    ("budgets.max_diff_bytes", "invalid budgets.max_diff_bytes"), ("budgets.max_pr_lines", "invalid budgets.max_pr_lines"),
    ("budgets.max_budget_usd", "invalid budgets.max_budget_usd"), ("budgets", "invalid budgets configuration"),
    ("preset", "invalid preset (expected solo, team, or regulated)"),
)
_ZERO_WORKFLOW_AUTO_REMOVABLE = frozenset({*onboarding_v2.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS, "code-mower.yml"})


def _gh_paginated(gh_api: GhApiFn, endpoint: str, *, timeout: float, item_key: str | None = None, max_pages: int = MAX_API_PAGES, empty_first_page_statuses: tuple[int, ...] = ()) -> tuple[list[Any] | None, bool, str | None]:
    items, sep = [], ("&" if "?" in endpoint else "?")
    for page in range(1, max_pages + 1):
        payload, status, err = gh_api(f"{endpoint}{sep}per_page=100&page={page}", timeout=timeout)
        if page == 1 and any(status == code or (status is None and err == f"HTTP {code}") for code in empty_first_page_statuses):
            return [], False, None
        batch = payload.get(item_key) if (err is None and item_key and isinstance(payload, Mapping)) else payload
        if err is not None or not isinstance(batch, list):
            return None, False, err or "unexpected API payload shape"
        items.extend(batch)
        if len(batch) < 100:
            return items, False, None
    return items, True, None


def _fetch_file_with_sha(gh_api: GhApiFn, repo: str, path: str, *, timeout: float, ref: str | None = None, strict_utf8: bool = False) -> tuple[str | None, str | None, int | None, str | None]:
    q = f"?ref={url_parse.quote(ref, safe='')}" if ref else ""
    payload, status, err = gh_api(f"repos/{repo}/contents/{url_parse.quote(path, safe='/')}{q}", timeout=timeout)
    if err is not None or isinstance(payload, str):
        return (payload[:MAX_FILE_BYTES], None, 200, None) if err is None else (None, None, status, err)
    if not isinstance(payload, Mapping):
        return None, None, status, "missing or invalid file content"
    if ((ftype := payload.get("type")) is not None and ftype != "file") or payload.get("target") is not None:
        return None, None, status, f"non-regular file type: {ftype or 'symlink'}"
    if not isinstance(raw := payload.get("content"), str):
        return None, None, status, "missing or invalid file content"
    blob_sha = raw_sha.lower() if isinstance(raw_sha := payload.get("sha"), str) and _SHA40_RE.fullmatch(raw_sha) else None
    if payload.get("encoding") != "base64":
        return raw[:MAX_FILE_BYTES], blob_sha, 200, None
    with suppress(ValueError, UnicodeEncodeError):
        decoded = base64.b64decode(raw.encode("ascii"), validate=False)
        if len(decoded) > MAX_FILE_BYTES:
            return None, blob_sha, status, "file exceeds size limit"
        if strict_utf8:
            try:
                return decoded.decode("utf-8"), blob_sha, 200, None
            except UnicodeDecodeError:
                return None, blob_sha, status, "invalid UTF-8 content"
        return decoded.decode("utf-8", errors="replace"), blob_sha, 200, None
    return None, blob_sha, status, "invalid base64 content"


def _fetch_file(gh_api: GhApiFn, repo: str, path: str, *, timeout: float) -> tuple[str | None, int | None, str | None]:
    text, _, status, err = _fetch_file_with_sha(gh_api, repo, path, timeout=timeout)
    return text, status, err


def _sanitize_policy_error(exc: BaseException) -> str:
    msg = " ".join(str(exc).split())
    low = msg.lower()
    if isinstance(exc, yaml.YAMLError) or msg.startswith(f"{policy_spec.POLICY_SPEC_PATH}:"):
        return next((safe for needle, safe in _POLICY_YAML_ERR_MAP if needle in low), "YAML parse error")
    return next((safe for needle, safe in _POLICY_SCHEMA_ERR_MAP if needle in low), "schema validation failed")


def _fetch_policy_spec(gh_api: GhApiFn, repo: str, *, timeout: float, default_branch: str | None = None, ref: str | None = None, base_tree: str | None = None, tree_cache: dict[str, Mapping[str, Mapping[str, Any]]] | None = None) -> tuple[policy_spec.PolicySpec | None, str | None, bool, str | None]:
    pol_text, _, pol_st, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=ref, strict_utf8=True)
    if pol_err is not None:
        return (None, None, False, ref) if pol_st == 404 else (None, pol_err, False, ref)
    verified_ref, eff_tree = ref, base_tree
    if eff_tree is None and default_branch:
        ref_obj, _, ref_err = gh_api(f"repos/{repo}/git/ref/heads/{url_parse.quote(default_branch, safe='/')}", timeout=timeout)
        head_sha = str((ref_obj.get("object") or {}).get("sha") or "") if (ref_err is None and isinstance(ref_obj, Mapping) and isinstance(ref_obj.get("object"), Mapping)) else ""
        if ref_err is not None or not _SHA40_RE.fullmatch(head_sha):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({ref_err or 'invalid head ref'})", False, None
        bc_obj, _, bc_err = gh_api(f"repos/{repo}/git/commits/{head_sha}", timeout=timeout)
        eff_tree = str((bc_obj.get("tree") or {}).get("sha") or "") if (bc_err is None and isinstance(bc_obj, Mapping) and isinstance(bc_obj.get("tree"), Mapping)) else ""
        if bc_err is not None or not _SHA40_RE.fullmatch(eff_tree):
            return None, f"cannot verify {policy_spec.POLICY_SPEC_PATH} git tree ({bc_err or 'invalid commit payload'})", False, head_sha
        verified_ref = head_sha
    if eff_tree is not None:
        pol_mode, pol_tree_err = _verify_regular_git_path(gh_api, repo, eff_tree, policy_spec.POLICY_SPEC_PATH, tree_cache=(tree_cache if tree_cache is not None else {}), timeout=timeout)
        if pol_tree_err is not None or pol_mode is None:
            return None, pol_tree_err or "non-regular file", False, verified_ref
        if verified_ref != ref:
            pol_text, _, _, pol_err = _fetch_file_with_sha(gh_api, repo, policy_spec.POLICY_SPEC_PATH, timeout=timeout, ref=verified_ref, strict_utf8=True)
            if pol_err is not None:
                return None, pol_err, False, verified_ref
    if pol_text is None:
        return None, "missing or invalid file content", False, verified_ref
    try:
        return policy_spec.load_policy_spec_text(pol_text), None, False, verified_ref
    except (policy_spec.PolicySpecError, cm_config.ConfigError, ValueError) as exc:
        return None, _sanitize_policy_error(exc), True, verified_ref


def _check_legacy_config_conflict(gh_api: GhApiFn, repo: str, *, timeout: float, ref: str | None = None) -> str | None:
    _, _, leg_st, leg_err = _fetch_file_with_sha(gh_api, repo, cm_config.LEGACY_CONFIG_REL_PATH, timeout=timeout, ref=ref)
    if leg_err is None or (isinstance(leg_err, str) and leg_err.startswith("non-regular file type:")):
        return f"ambiguous repo configuration: both {policy_spec.POLICY_SPEC_PATH} and {cm_config.LEGACY_CONFIG_REL_PATH} exist"
    if leg_st != 404:
        return f"cannot verify {cm_config.LEGACY_CONFIG_REL_PATH} absence: {leg_err}"
    return None


def _has_legacy_cm_workflows_at_ref(gh_api: GhApiFn, repo: str, base_sha: str, *, timeout: float) -> tuple[bool, str | None]:
    wf_entries, wf_st, wf_err = gh_api(f"repos/{repo}/contents/.github/workflows?ref={url_parse.quote(base_sha, safe='')}", timeout=timeout)
    if wf_err is not None:
        return (False, None) if wf_st == 404 else (False, f"cannot inspect .github/workflows: {wf_err}")
    if not isinstance(wf_entries, list):
        return False, "cannot inspect .github/workflows: invalid response"
    if any(isinstance(e, Mapping) and e.get("type") != "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml")) for e in wf_entries):
        return False, "non-regular workflow entry in .github/workflows"
    wfs = [str(e["path"]) for e in wf_entries if isinstance(e, Mapping) and e.get("type") == "file" and isinstance(e.get("path"), str) and e["path"].lower().endswith((".yml", ".yaml"))]
    if len(wfs) > MAX_WORKFLOW_FILES:
        return False, f"workflow count ({len(wfs)}) exceeds scan limit"
    for wf_p in wfs:
        if _is_legacy_cm_workflow_name(wf_p):
            return True, None
        wf_t, _, _, err = _fetch_file_with_sha(gh_api, repo, wf_p, timeout=timeout, ref=base_sha, strict_utf8=True)
        if err is not None or wf_t is None:
            return False, f"unreadable {wf_p}: {err or 'empty'}"
        try:
            doc = yaml.load(wf_t, Loader=yaml.BaseLoader)
        except (yaml.YAMLError, ValueError, TypeError, RecursionError):
            return False, f"invalid YAML in {wf_p}"
        if _workflow_has_cm_invocation(doc):
            return True, None
    return False, None


def _sanitize_wf_path(path: str) -> str:
    cleaned = "".join(ch for ch in path if ch.isprintable() and ch not in "\r\n\t")
    return cleaned or "<redacted>"


def _is_zero_workflow_auto_removable(path: str) -> bool:
    name = Path(path).name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    canonical = f"{name[:-5] if name.endswith('.yaml') else name[:-4]}.yml"
    return canonical in _ZERO_WORKFLOW_AUTO_REMOVABLE


def _evaluate_pins(repo: str, pins: Sequence[Mapping[str, str | None]], read_errors: Mapping[str, str], target_ver: str, target_sha: str | None, *, zero_workflow_policy: policy_spec.PolicySpec | None = None, policy_invalid_error: str | None = None, policy_spec_obj: policy_spec.PolicySpec | None = None, legacy_workflows: Sequence[str] = ()) -> DoctorCheck:
    cname, safe_ref = f"fleet.repo.{repo}.version_pin", (lambda r: r if (_SHA40_RE.fullmatch(r) or _norm_ver(r) is not None) else "<redacted>")
    safe_pins = [{"source": str(p.get("source") or ""), "ref": safe_ref(str(p.get("ref") or "")), "comment": _norm_ver(p.get("comment")), "kind": str(p.get("kind") or "version")} for p in pins]
    if policy_invalid_error is not None and not read_errors:
        return DoctorCheck(
            cname, STATUS_FAIL, f"invalid {policy_spec.POLICY_SPEC_PATH}: {policy_invalid_error}",
            detail={"repo": repo, "mode": "policy_v2_invalid", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_error": policy_invalid_error, "read_errors": {policy_spec.POLICY_SPEC_PATH: policy_invalid_error}, "pins": safe_pins},
            remediation=f"Fix `{policy_spec.POLICY_SPEC_PATH}` or regenerate it with `code-mower init --zero-workflow`.",
        )
    all_errors = dict(read_errors)
    if policy_invalid_error is not None:
        all_errors.setdefault(policy_spec.POLICY_SPEC_PATH, f"invalid policy spec: {policy_invalid_error}")
    if all_errors:
        return DoctorCheck(cname, STATUS_FAIL, f"unreadable pin file(s): {', '.join(f'{k} ({v})' for k, v in all_errors.items())}", detail={"repo": repo, "read_errors": all_errors, "pins": safe_pins})
    if zero_workflow_policy is not None and not pins:
        return DoctorCheck(
            cname, STATUS_PASS,
            f"managed via {policy_spec.POLICY_SPEC_PATH} (Cloud Gate + worker, preset={zero_workflow_policy.preset}; zero workflow/pin files required)",
            detail={"repo": repo, "mode": "cloud_zero_workflow", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": zero_workflow_policy.preset, "gate_publisher": zero_workflow_policy.gate_publisher, "lanes": list(zero_workflow_policy.lanes), "pins": []},
        )
    if not pins:
        raw_legacy = sorted({w for w in legacy_workflows if isinstance(w, str) and w})
        if policy_spec_obj is not None and policy_spec_obj.gate_publisher == "cloud_app" and raw_legacy:
            clean_legacy = sorted({_sanitize_wf_path(w) for w in raw_legacy})
            preview = ", ".join(Path(w).name or "<redacted>" for w in clean_legacy[:4]) + (f" (+{len(clean_legacy) - 4} more)" if len(clean_legacy) > 4 else "")
            auto_count = sum(_is_zero_workflow_auto_removable(w) for w in raw_legacy)
            if auto_count == len(raw_legacy):
                rem = "Retire managed legacy workflow(s) with `code-mower upgrade --to-zero-workflow --apply` (or remove/pin them if customized or intentionally kept)."
            elif auto_count > 0:
                rem = "Run `code-mower upgrade --to-zero-workflow --apply` for obsolete managed workflows and remove or pin the remaining legacy/custom workflow(s) manually."
            else:
                rem = "Remove the remaining legacy/custom Code Mower workflow(s) manually (or pin them if intentionally kept)."
            return DoctorCheck(
                cname, STATUS_WARN,
                f"managed via {policy_spec.POLICY_SPEC_PATH} (Cloud Gate), but unretired legacy workflow(s) remain: {preview}",
                detail={"repo": repo, "mode": "cloud_hybrid_legacy_workflows", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": policy_spec_obj.preset, "gate_publisher": policy_spec_obj.gate_publisher, "legacy_workflows": clean_legacy, "pins": []},
                remediation=rem,
            )
        if policy_spec_obj is not None and policy_spec_obj.gate_publisher != "cloud_app":
            return DoctorCheck(
                cname, STATUS_WARN,
                f"managed via {policy_spec.POLICY_SPEC_PATH} (gate_publisher={policy_spec_obj.gate_publisher}), but no Code Mower workflow or standalone pin found",
                detail={"repo": repo, "mode": "policy_v2_unpinned", "policy_path": policy_spec.POLICY_SPEC_PATH, "policy_preset": policy_spec_obj.preset, "gate_publisher": policy_spec_obj.gate_publisher, "pins": []},
            )
        return DoctorCheck(cname, STATUS_WARN, "no Code Mower workflow or standalone pin found", detail={"repo": repo, "pins": []})
    mismatches, unverified, shas_seen = [], [], set()
    for pin in pins:
        ref, src, comment, kind = str(pin.get("ref") or ""), str(pin.get("source") or ""), _norm_ver(pin.get("comment")), str(pin.get("kind") or "version")
        if _SHA40_RE.fullmatch(ref):
            shas_seen.add(ref.lower())
            if target_sha and ref.lower() != target_sha.lower():
                mismatches.append(f"{src}@{ref[:8]}" + (f" (# v{comment})" if comment else ""))
            elif comment and not _vers_equal(comment, target_ver):
                mismatches.append(f"{src}@{ref[:8]} (# v{comment} != v{target_ver})")
            elif not target_sha:
                unverified.append(f"{src}@{ref[:8]}")
        elif kind == "git_ref":
            if ref != f"v{target_ver}":
                mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}")
            elif not target_sha:
                unverified.append(f"{src}@{safe_ref(ref)}")
        elif not (ver := _norm_ver(ref)) or not _vers_equal(ver, target_ver):
            mismatches.append(f"{src}@{safe_ref(ref)} != v{target_ver}")
    if len(shas_seen) > 1 and not mismatches:
        mismatches.append("conflicting commit SHA pins across files")
    detail = {"repo": repo, "target_version": target_ver, "target_sha": target_sha, "pins": safe_pins, "mismatches": mismatches}
    if mismatches:
        return DoctorCheck(cname, STATUS_FAIL, f"version/pin drift vs v{target_ver}: {', '.join(mismatches)}", detail=detail, remediation="Run `code-mower upgrade` in this repository to align pins.")
    if unverified:
        return DoctorCheck(cname, STATUS_WARN, f"SHA pin unverified (target commit SHA unknown): {', '.join(unverified)}", detail=detail)
    return DoctorCheck(cname, STATUS_PASS, f"pins match v{target_ver}", detail=detail)


def _yaml_job_comments(text: str) -> dict[tuple[str, str], str]:
    root, lines = yaml.compose(text, Loader=yaml.BaseLoader), text.splitlines()
    mget = lambda n, k: next((v for kn, v in n.value if isinstance(kn, yaml.ScalarNode) and kn.value == k), None) if isinstance(n, yaml.MappingNode) else None  # noqa: E731
    jobs = mget(root, "jobs")
    return {(jk.value, fld): m.group(1) for jk, jv in (jobs.value if isinstance(jobs, yaml.MappingNode) else ()) if isinstance(jk, yaml.ScalarNode) for fld, nd in (("uses", mget(jv, "uses")), ("runtime_ref", mget(mget(jv, "with"), "runtime_ref"))) if isinstance(nd, yaml.ScalarNode) and nd.end_mark.line < len(lines) and (m := re.match(r"^[ \t]*#[ \t]*(\S+)", lines[nd.end_mark.line][nd.end_mark.column:]))}
