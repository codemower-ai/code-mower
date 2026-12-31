"""Fail-closed Observe MCP builder provenance and base-ref reviewer eligibility verification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
from typing import Any

from . import builder_lineage, config as cm_config, mcp_server, policy_spec, vendor_families
from .mcp_observe_workspace import (
    DEFAULT_GIT_TIMEOUT,
    MCP_OBSERVE_SCHEMA_VERSION,
    _find_git_root_pure,
    frame_untrusted_data,
    run_readonly_git,
    sanitize_untrusted_text,
    validate_directory_no_symlink,
)

DEFAULT_REVIEWER_LANES: tuple[tuple[str, tuple[str, ...]], ...] = (("claude", ("claude",)), ("codex", ("codex",)))
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{0,255}\Z")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")


def _resolve_base_commit(repo_root: Path, explicit_base: str | None = None, *, timeout: float = DEFAULT_GIT_TIMEOUT, env: Mapping[str, str] | None = None) -> tuple[str | None, str | None]:
    """Resolve an unambiguous base ref and its immutable 40-hex commit SHA."""
    candidates: list[tuple[str, str]] = []
    if explicit_base is not None:
        cleaned = explicit_base.strip()
        if not cleaned or cleaned.startswith("-") or not _SAFE_REF_RE.fullmatch(cleaned) or ".." in cleaned:
            return None, None
        if _SHA40_RE.fullmatch(cleaned.lower()):
            candidates.append((cleaned.lower(), cleaned.lower()))
        elif cleaned.startswith("refs/"):
            candidates.append((cleaned, cleaned))
        else:
            candidates.extend([(cleaned, f"refs/remotes/{cleaned}"), (cleaned, f"refs/heads/{cleaned}")])
    else:
        head_ref = run_readonly_git(repo_root, ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], timeout=timeout, env=env)
        if head_ref is not None and head_ref.returncode == 0:
            full = (head_ref.stdout or "").strip()
            short = full.removeprefix("refs/remotes/")
            if full.startswith("refs/remotes/") and short and _SAFE_REF_RE.fullmatch(short):
                candidates.append((short, full))
        candidates.extend([
            ("origin/main", "refs/remotes/origin/main"), ("origin/master", "refs/remotes/origin/master"),
            ("main", "refs/heads/main"), ("master", "refs/heads/master"),
        ])
    seen: set[str] = set()
    for label, full_ref in candidates:
        if full_ref in seen:
            continue
        seen.add(full_ref)
        check = run_readonly_git(repo_root, ["--no-replace-objects", "rev-parse", "--verify", "--quiet", f"{full_ref}^{{commit}}"], timeout=timeout, env=env)
        if check is not None and check.returncode == 0:
            sha = (check.stdout or "").strip().lower()
            if _SHA40_RE.fullmatch(sha):
                return label, sha
    return None, None


def resolve_base_ref(repo_root: Path, explicit_base: str | None = None, *, timeout: float = DEFAULT_GIT_TIMEOUT, env: Mapping[str, str] | None = None) -> str | None:
    """Resolve a safe base ref without mutating repository state."""
    return _resolve_base_commit(repo_root, explicit_base, timeout=timeout, env=env)[0]


def _build_custom_lane_vendor_map(raw_lanes: Mapping[str, Any], profile_lanes: set[str] | None) -> dict[str, str]:
    """Map unambiguous custom active merge-lane aliases to their specific backing vendor (never generic transports)."""
    mapping: dict[str, str] = {}
    ambiguous: set[str] = set()
    for name, spec in raw_lanes.items():
        if not (isinstance(name, str) and name.strip() and isinstance(spec, Mapping) and mcp_server._is_active_merge_lane(name, spec, profile_lanes)):
            continue
        provider_rv = vendor_families.resolve_vendor(spec.get("provider"))
        if provider_rv is None or provider_rv[0] is None or provider_rv[1] in {"human", "local", "acp"}:
            continue
        target_vendor = provider_rv[0]
        for raw_alias in (name, spec.get("author_lane"), spec.get("trailer_lane")):
            if not isinstance(raw_alias, str) or not raw_alias.strip():
                continue
            norm = vendor_families.normalize_vendor_token(raw_alias)
            if not norm or vendor_families.resolve_vendor(norm) is not None or norm in ambiguous:
                continue
            if (prev := mapping.get(norm)) is not None and prev != target_vendor:
                mapping.pop(norm, None)
                ambiguous.add(norm)
            else:
                mapping[norm] = target_vendor
    return mapping


def _extract_identity_maps(
    cfg: Mapping[str, Any], lane_vendor_map: Mapping[str, str] | None = None
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    raw_id = cfg.get("builder_identity") if isinstance(cfg.get("builder_identity"), Mapping) else {}
    lv_map = lane_vendor_map or {}
    def _clean(sec: str) -> tuple[dict[str, str], dict[str, str]]:
        m = raw_id.get(sec)
        if not isinstance(m, Mapping):
            return {}, {}
        out: dict[str, str] = {}
        raw_out: dict[str, str] = {}
        for k, v in m.items():
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                if sec == "trailers":
                    match = cm_config._BUILDER_TRAILER_KEY_RE.match(k.strip())
                    if match is None or not match.group(1):
                        continue
                    key = re.sub(r"[\s_]+", "-", match.group(1).strip().lower())
                    if not key:
                        continue
                else:
                    key = k.strip().lower()
                raw_target = v.strip().lower()
                rv = vendor_families.resolve_vendor(v)
                if rv is not None:
                    out[key] = "human" if rv[1] == "human" else (rv[0] or vendor_families.canonicalize_lane_alias(v))
                elif mapped := lv_map.get(vendor_families.normalize_vendor_token(v)):
                    out[key] = mapped
                    raw_out[key] = raw_target
                else:
                    out[key] = vendor_families.canonicalize_lane_alias(v)
                    if out[key] != raw_target:
                        raw_out[key] = raw_target
        return out, raw_out
    lbl, raw_lbl = _clean("labels")
    auth, raw_auth = _clean("authors")
    trl, raw_trl = _clean("trailers")
    return lbl, auth, trl, raw_lbl, raw_auth, raw_trl


def _lane_identity_tokens(name: str, spec: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect every non-empty lane/provider identity token so custom aliases never mask provider exclusion."""
    tokens = [raw.strip() for raw in (name, spec.get("author_lane"), spec.get("trailer_lane"), spec.get("provider"), spec.get("product"), spec.get("adapter"), spec.get("lane_config")) if isinstance(raw, str) and raw.strip()]
    return tuple(dict.fromkeys(tokens))


def _resolve_default_policy(repo_root: Path, policy_sha: str, *, timeout: float, env: Mapping[str, str], raw_maps_out: dict[str, dict[str, str]] | None = None) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], dict[str, str], dict[str, str], dict[str, str], str | None]:
    """Load merge-authority `(lane, identities)` entries and builder_identity maps from default-branch regular blobs."""
    found: list[tuple[str, str]] = []
    for rel in (cm_config.POLICY_SPEC_REL_PATH, cm_config.LEGACY_CONFIG_REL_PATH):
        tree_proc = run_readonly_git(repo_root, ["--no-replace-objects", "ls-tree", "-z", policy_sha, "--", rel], timeout=timeout, env=env)
        if tree_proc is None or tree_proc.returncode != 0:
            return (), {}, {}, {}, "base_policy_unreadable"
        entry = (tree_proc.stdout or "").split("\x00", 1)[0].strip()
        if not entry:
            continue
        meta = entry.split("\t", 1)[0].split()
        if len(meta) < 3 or meta[0] not in {"100644", "100755"} or meta[1] != "blob":
            return (), {}, {}, {}, "invalid_base_policy_entry"
        proc = run_readonly_git(repo_root, ["--no-replace-objects", "cat-file", "blob", meta[2]], timeout=timeout, env=env, max_bytes=cm_config.MAX_TRUSTED_CONFIG_BYTES)
        if proc is None or proc.returncode != 0:
            return (), {}, {}, {}, "base_policy_unreadable"
        found.append((rel, proc.stdout or ""))
    if not found:
        return DEFAULT_REVIEWER_LANES, {}, {}, {}, None
    if len(found) > 1:
        return (), {}, {}, {}, "ambiguous_base_policy"
    rel, text = found[0]
    try:
        raw = policy_spec._parse_strict_yaml(text, label=rel)
        if not isinstance(raw, Mapping):
            return (), {}, {}, {}, "invalid_base_policy"
        is_v2 = rel == cm_config.POLICY_SPEC_REL_PATH or policy_spec._is_v2_version(raw.get("version"))
        cfg = policy_spec.compile_policy_spec_to_config(policy_spec.parse_policy_spec(raw)) if is_v2 else raw
        if not is_v2 and cm_config.validate_config(cfg):
            return (), {}, {}, {}, "invalid_base_policy"
        if cfg.get("merge_authority_excludes_author", True) is False:
            return (), {}, {}, {}, "author_exclusion_disabled_in_policy"
        raw_lanes = cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}
        profile_lanes = mcp_server._active_profile_lanes(cfg)
        lane_vendor_map = _build_custom_lane_vendor_map(raw_lanes, profile_lanes)
        entries: list[tuple[str, tuple[str, ...]]] = []
        for name, spec in raw_lanes.items():
            if not (isinstance(name, str) and name.strip() and isinstance(spec, Mapping) and mcp_server._is_active_merge_lane(name, spec, profile_lanes)):
                continue
            idents = _lane_identity_tokens(name, spec)
            mapped = tuple(lv for tok in idents if (lv := lane_vendor_map.get(vendor_families.normalize_vendor_token(tok))))
            entries.append((name, tuple(dict.fromkeys((*idents, *mapped)))))
        if not entries:
            return (), {}, {}, {}, "no_merge_authority_lanes"
        lbl_map, auth_map, trl_map, raw_lbl, raw_auth, raw_trl = _extract_identity_maps(cfg, lane_vendor_map)
        if raw_maps_out is not None:
            raw_maps_out.update({"labels": raw_lbl, "authors": raw_auth, "trailers": raw_trl})
        return tuple(entries), lbl_map, auth_map, trl_map, None
    except (cm_config.ConfigError, OSError, ValueError, TypeError, KeyError):
        return (), {}, {}, {}, "invalid_base_policy"


def _parse_pr_labels(pr_labels: Any, label_map: Mapping[str, str]) -> tuple[set[str], bool, bool]:
    if pr_labels is None:
        return set(), False, False
    if isinstance(pr_labels, (str, bytes, Mapping)) or not isinstance(pr_labels, Sequence):
        return set(), False, True
    builders, saw_human, invalid = set(), False, False
    for raw in pr_labels:
        if not isinstance(raw, str):
            invalid = True
            continue
        cleaned = raw.strip().lower()
        if cleaned in label_map:
            mapped = label_map[cleaned]
            if vendor_families.resolve_vendor_family(mapped) == "human":
                saw_human = True
            elif mapped:
                builders.add(mapped)
            continue
        if not cleaned.startswith("builder:"):
            continue
        rv = vendor_families.resolve_vendor(cleaned.split(":", 1)[1].strip())
        if rv is None:
            invalid = True
        elif rv[0] is not None:
            builders.add(rv[0])
        else:
            saw_human = True
    return builders, saw_human, invalid


def _parse_pr_assignees(pr_assignees: Any, author_map: Mapping[str, str]) -> tuple[set[str], bool]:
    if pr_assignees is None:
        return set(), False
    if isinstance(pr_assignees, (str, bytes, Mapping)) or not isinstance(pr_assignees, Sequence):
        return set(), True
    builders, invalid = set(), False
    for raw in pr_assignees:
        if not isinstance(raw, str):
            invalid = True
            continue
        login = raw.strip().lower()
        if mapped := (author_map.get(login) or policy_spec._CANONICAL_BUILDER_AUTHORS.get(login)):
            if vendor_families.resolve_vendor_family(mapped) != "human":
                builders.add(mapped)
        elif (rv := vendor_families.resolve_vendor(login)) is not None and rv[0] is not None:
            builders.add(rv[0])
    return builders, invalid


def verify_workspace_provenance(
    workspace_root: str | Path,
    *,
    base_ref: str | None = None,
    declared_builder: str | None = None,
    pr_labels: Sequence[str] | None = None,
    pr_assignees: Sequence[str] | None = None,
    allowed_roots: Sequence[Path | str] | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_GIT_TIMEOUT,
) -> dict[str, Any]:
    """Verify builder provenance fail-closed against default-branch policy; never infers from agent.json."""
    eff_env = os.environ if env is None else env
    boundary: list[Path] | None = None
    if allowed_roots is not None:
        boundary = [rp for item in allowed_roots for rp, err in (validate_directory_no_symlink(item),) if err is None and rp is not None]
    resolved_root, path_err = validate_directory_no_symlink(workspace_root)
    if path_err is not None or resolved_root is None:
        return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": "invalid_workspace", "error": path_err or "invalid_workspace", "eligible_reviewers": []}
    if boundary is not None and not any(resolved_root == r or resolved_root.is_relative_to(r) for r in boundary):
        return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": "invalid_workspace", "error": "workspace_not_allowed", "eligible_reviewers": []}
    git_top, git_err = _find_git_root_pure(resolved_root, boundary=boundary)
    wt_check = run_readonly_git(git_top, ["rev-parse", "--is-inside-work-tree"], timeout=timeout, env=eff_env) if (git_err is None and git_top is not None) else None
    if git_err is not None or git_top is None or wt_check is None or wt_check.returncode != 0 or (wt_check.stdout or "").strip() != "true":
        return {"schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": "invalid_workspace", "error": git_err or "not_a_git_repository", "eligible_reviewers": []}

    raw_declared = declared_builder if declared_builder is not None else (str(eff_env.get("CODE_MOWER_BUILDER") or "").strip() or None)
    declared_source = "arg" if declared_builder is not None else ("env" if raw_declared is not None else None)
    declared_canon, declared_family, warnings = None, None, []
    if raw_declared is not None:
        if (rv := vendor_families.resolve_vendor(raw_declared)) is None:
            return {
                "schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": False, "status": "provenance_conflict",
                "error": "unrecognized_declared_builder", "declared_builder": sanitize_untrusted_text(raw_declared, max_chars=48),
                "declared_builder_source": declared_source, "observed_commit_builders": [], "observed_pr_label_builders": [],
                "observed_pr_assignee_builders": [], "all_observed_builders": [], "mixed_builders": False,
                "eligible_reviewers": [], "warnings": ["unrecognized_declared_builder"],
            }
        declared_canon, declared_family = rv

    resolved_base, base_sha = _resolve_base_commit(git_top, base_ref, timeout=timeout, env=eff_env)
    _, default_policy_sha = _resolve_base_commit(git_top, None, timeout=timeout, env=eff_env)
    raw_maps: dict[str, dict[str, str]] = {}
    if default_policy_sha is not None:
        lane_entries, label_map, author_map, trailer_map, policy_err = _resolve_default_policy(git_top, default_policy_sha, timeout=timeout, env=eff_env, raw_maps_out=raw_maps)
    else:
        lane_entries, label_map, author_map, trailer_map, policy_err = (), {}, {}, {}, "default_branch_unresolved"
    raw_label_map, raw_author_map, raw_trailer_map = raw_maps.get("labels", {}), raw_maps.get("authors", {}), raw_maps.get("trailers", {})

    commit_builders: set[str] = set()
    extra_exclusion_tokens: set[str] = set()
    commit_human, invalid_signal, unverifiable, unattributed_commits, commits_inspected = False, False, False, False, 0
    if policy_err:
        unverifiable = True
        warnings.append(policy_err)
    shallow = run_readonly_git(git_top, ["rev-parse", "--is-shallow-repository"], timeout=timeout, env=eff_env)
    if shallow is None or shallow.returncode != 0 or (shallow.stdout or "").strip().lower() == "true":
        unverifiable = True
        warnings.append("shallow_or_unverifiable_history")
    elif base_sha is None:
        unverifiable = True
        warnings.append("base_ref_unresolved")
    else:
        proc = run_readonly_git(git_top, ["--no-replace-objects", "-c", "log.showSignature=false", "log", f"-n{builder_lineage.MAX_COMMIT_MESSAGES + 1}", "--format=%H%x1f%B%x00", f"{base_sha}..HEAD", "--"], timeout=timeout, env=eff_env, text=False)
        if proc is None or proc.returncode != 0:
            unverifiable = True
            warnings.append("commit_history_unreadable")
        else:
            records = [rec for rec in (proc.stdout or b"").split(b"\x00") if b"\x1f" in rec]
            if len(records) > builder_lineage.MAX_COMMIT_MESSAGES:
                unverifiable, commits_inspected = True, builder_lineage.MAX_COMMIT_MESSAGES
                warnings.append("commit_history_exceeds_budget")
            else:
                commits_inspected = len(records)
                messages = [rec.split(b"\x1f", 1)[1].decode("utf-8", errors="replace") for rec in records]
                try:
                    t_map = trailer_map or None
                    for msg in messages:
                        trailers = builder_lineage.extract_commit_builder_trailers(msg)
                        if not trailers:
                            unattributed_commits = True
                            continue
                        for raw_val in trailers:
                            parts = [p.strip() for p in raw_val.split(",")]
                            if not parts or any(not p for p in parts):
                                raise builder_lineage.ContractError("empty CODE_MOWER_BUILDER commit trailer")
                            for part in parts:
                                norm = builder_lineage.normalize_builder_trailer_token(part, trailer_map=t_map)
                                if norm is None or vendor_families.resolve_vendor_family(norm) == "human":
                                    commit_human = True
                                else:
                                    commit_builders.add(norm)
                                    part_key = re.sub(r"[\s_]+", "-", part.strip().lower())
                                    if part_key in trailer_map:
                                        if raw_t := raw_trailer_map.get(part_key):
                                            extra_exclusion_tokens.add(raw_t)
                                    elif (canon_key := vendor_families.resolve_canonical_lane(part_key)) and (raw_t := raw_trailer_map.get(canon_key)):
                                        extra_exclusion_tokens.add(raw_t)
                except builder_lineage.ContractError:
                    invalid_signal = True
                    warnings.append("invalid_builder_trailer")

    label_builders, label_human, bad_labels = _parse_pr_labels(pr_labels, label_map)
    assignee_builders, bad_assignees = _parse_pr_assignees(pr_assignees, author_map)
    if isinstance(pr_labels, Sequence) and not isinstance(pr_labels, (str, bytes, Mapping)):
        extra_exclusion_tokens.update(raw_label_map[s.strip().lower()] for s in pr_labels if isinstance(s, str) and s.strip().lower() in raw_label_map)
    if isinstance(pr_assignees, Sequence) and not isinstance(pr_assignees, (str, bytes, Mapping)):
        extra_exclusion_tokens.update(raw_author_map[s.strip().lower()] for s in pr_assignees if isinstance(s, str) and s.strip().lower() in raw_author_map)
    if bad_labels:
        invalid_signal = True
        warnings.append("invalid_pr_builder_labels")
    if bad_assignees:
        invalid_signal = True
        warnings.append("invalid_pr_assignees")

    all_observed = sorted(commit_builders | label_builders | assignee_builders)
    observed_human = commit_human or label_human
    observed_families = {vendor_families.resolve_vendor_family(b) or b for b in all_observed}
    mixed_builders = len(observed_families) > 1 or len(all_observed) > 1 or (observed_human and bool(all_observed))
    conflict = invalid_signal or (label_human and bool(all_observed)) or (
        declared_family is not None and (
            (declared_family == "human" and bool(all_observed))
            or (declared_canon is not None and (observed_human or any(declared_canon != obs for obs in all_observed)))
        )
    )

    configured_lanes = [lane for lane, _ in lane_entries]
    author_vendors = set(all_observed) | extra_exclusion_tokens | ({declared_canon} if (declared_canon is not None and declared_family != "human") else set())
    if conflict or unverifiable or unattributed_commits:
        status = "provenance_conflict" if conflict else ("unattributed_commits" if unattributed_commits else "provenance_unverifiable")
        eligible, excluded = [], list(configured_lanes)
        if unattributed_commits:
            warnings.append("unattributed_commits_present")
    elif not all_observed and not observed_human:
        status = "declared_only" if declared_family is not None else "unattributed"
        excluded = [lane for lane, idents in lane_entries if any(vendor_families.same_vendor_family(ident, author) for ident in idents for author in author_vendors)]
        eligible = [lane for lane in configured_lanes if lane not in excluded] if declared_family is not None else []
    else:
        status = "mixed_builders" if mixed_builders else "verified"
        excluded = [lane for lane, idents in lane_entries if any(vendor_families.same_vendor_family(ident, author) for ident in idents for author in author_vendors)]
        eligible = [lane for lane in configured_lanes if lane not in excluded]

    return {
        "schema_version": MCP_OBSERVE_SCHEMA_VERSION, "ok": not (conflict or unverifiable or unattributed_commits), "status": status,
        "base_ref": frame_untrusted_data(resolved_base, source="git_ref", max_chars=120) if resolved_base else None, "base_sha": base_sha,
        "commits_inspected": commits_inspected,
        "declared_builder": "human" if declared_family == "human" else declared_canon, "declared_builder_source": declared_source,
        "observed_commit_builders": sorted(commit_builders), "observed_pr_label_builders": sorted(label_builders),
        "observed_pr_assignee_builders": sorted(assignee_builders), "all_observed_builders": all_observed, "mixed_builders": mixed_builders,
        "configured_lanes": configured_lanes, "excluded_lanes": excluded, "eligible_reviewers": eligible, "warnings": warnings,
    }
