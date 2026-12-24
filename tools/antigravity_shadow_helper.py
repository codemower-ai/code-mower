"""Pure-stdlib provenance and telemetry helper for Antigravity shadow audits."""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import importlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import builder_lineage  # noqa: E402
import yaml_subset  # noqa: E402

GOOGLE_LANES = frozenset({"antigravity", "gemini"})
_CANONICAL_BUILDER_TOKENS: tuple[tuple[str, str], ...] = (
    ("codex", "codex"), ("claude", "claude"), ("cursor", "cursor"), ("devin", "devin"),
    ("antigravity", "antigravity"), ("gitar", "gitar"), ("grok-bot", "cursor"), ("grok-build", "cursor"), ("muse", "muse"),
)
_CANONICAL_BUILDER_AUTHORS: dict[str, str] = {
    "chatgpt-codex-connector[bot]": "codex", "claude[bot]": "claude", "cursor[bot]": "cursor",
    "devin-ai-integration": "devin", "devin-ai-integration[bot]": "devin",
    "grok-bot[bot]": "cursor", "grok-build[bot]": "cursor",
}


_MAX_CONFIG_BYTES = 131072
_SAFE_POLICY_PATH_RE = re.compile(r"^[A-Za-z0-9._/+-]+$")
_V2_TOP_LEVEL_KEYS = frozenset({
    "version", "preset", "blocking", "lanes", "gate_publisher",
    "protected_paths", "budgets", "auto_approve", "auto_merge", "publication", "effort", "steward",
})


def _is_pos_int(val: Any) -> bool:
    return (type(val) is int and val > 0) or (isinstance(val, str) and val.isascii() and val.isdigit() and not val.startswith("0"))


def _is_valid_usd(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float, str)) or not (txt := str(val).strip()):
        return False
    try:
        dec = Decimal(txt)
        return dec.is_finite() and dec > 0 and dec == dec.quantize(Decimal("0.01"))
    except InvalidOperation:
        return False


def _is_valid_protected_path(p: Any) -> bool:
    if not isinstance(p, str) or not p or p.startswith("/") or "//" in p or not _SAFE_POLICY_PATH_RE.fullmatch(p):
        return False
    body = p[:-1] if p.endswith("/") else p
    return bool(body) and all(seg not in {"", ".", ".."} for seg in body.split("/"))


def _validate_stdlib_v2(cfg: dict[str, Any], target: Path) -> None:
    if unknown := sorted(set(cfg) - _V2_TOP_LEVEL_KEYS):
        raise yaml_subset.ConfigError(f"unknown policy spec key(s): {', '.join(unknown)}")
    preset = cfg.get("preset", "team")
    if not isinstance(preset, str) or (preset := preset.strip().lower()) not in {"solo", "team", "regulated"}:
        raise yaml_subset.ConfigError(f"invalid policy preset {cfg.get('preset')!r}: {target}")
    if "gate_publisher" in cfg and (not isinstance(cfg["gate_publisher"], str) or cfg["gate_publisher"] not in {"cloud_app", "github_actions"}):
        raise yaml_subset.ConfigError(f"invalid gate_publisher {cfg['gate_publisher']!r}: {target}")
    if "lanes" in cfg:
        lanes = cfg["lanes"]
        norm = [x.strip().lower() for x in lanes] if isinstance(lanes, list) and all(isinstance(x, str) for x in lanes) else []
        if not norm or any(x not in {"codex", "claude", "antigravity"} for x in norm) or len(set(norm)) != len(norm) or (preset != "solo" and len(norm) < 2):
            raise yaml_subset.ConfigError(f"invalid policy lanes: {target}")
    if "protected_paths" in cfg:
        paths = cfg["protected_paths"]
        if not isinstance(paths, list) or any(not _is_valid_protected_path(p) for p in paths):
            raise yaml_subset.ConfigError(f"invalid protected_paths: {target}")
    if "blocking" in cfg:
        blk = cfg["blocking"]
        if not isinstance(blk, dict) or not (set(blk) <= {"severities", "docs_only_severities", "p2_round_limit"}):
            raise yaml_subset.ConfigError(f"invalid blocking section: {target}")
        eff_sevs = {"P0", "P1"} if preset == "solo" else {"P0", "P1", "P2"}
        if "severities" in blk:
            sevs, req = blk["severities"], eff_sevs
            norm_sevs = [s.strip().upper() for s in sevs] if isinstance(sevs, list) and all(isinstance(s, str) for s in sevs) else []
            if not norm_sevs or any(s not in {"P0", "P1", "P2"} for s in norm_sevs) or not req.issubset(norm_sevs):
                raise yaml_subset.ConfigError(f"invalid blocking.severities: {target}")
            eff_sevs = set(norm_sevs)
        if "docs_only_severities" in blk and blk["docs_only_severities"] is not None:
            docs_sevs = blk["docs_only_severities"]
            norm_docs = [s.strip().upper() for s in docs_sevs] if isinstance(docs_sevs, list) and all(isinstance(s, str) for s in docs_sevs) else []
            if not norm_docs or any(s not in {"P0", "P1", "P2"} for s in norm_docs) or not {"P0", "P1"}.issubset(norm_docs) or not set(norm_docs).issubset(eff_sevs):
                raise yaml_subset.ConfigError(f"invalid blocking.docs_only_severities: {target}")
        if "p2_round_limit" in blk and blk["p2_round_limit"] is not None and not _is_pos_int(blk["p2_round_limit"]):
            raise yaml_subset.ConfigError(f"invalid blocking.p2_round_limit: {target}")
    if "budgets" in cfg:
        bdg = cfg["budgets"]
        if not isinstance(bdg, dict) or not (set(bdg) <= {"max_diff_bytes", "max_pr_lines", "max_budget_usd"}):
            raise yaml_subset.ConfigError(f"invalid budgets section: {target}")
        if any(k in bdg and not _is_pos_int(bdg[k]) for k in ("max_diff_bytes", "max_pr_lines")) or ("max_budget_usd" in bdg and not _is_valid_usd(bdg["max_budget_usd"])):
            raise yaml_subset.ConfigError(f"invalid budgets value: {target}")
    for sec in ("auto_merge", "auto_approve"):
        if sec in cfg and (not isinstance(cfg[sec], dict) or set(cfg[sec]) != {"enabled"} or cfg[sec]["enabled"] is not False):
            raise yaml_subset.ConfigError(f"PyYAML / code_mower.policy_spec required for {sec}: {target}")
    if "publication" in cfg:
        pub = cfg["publication"]
        if not isinstance(pub, dict) or not (set(pub) <= {"include_structured_findings"}) or ("include_structured_findings" in pub and type(pub["include_structured_findings"]) is not bool):
            raise yaml_subset.ConfigError(f"invalid publication section: {target}")
    if "effort" in cfg and cfg["effort"] is not None:
        if not isinstance(cfg["effort"], str) or cfg["effort"].strip().lower() not in {"auto", "low", "medium", "high"}:
            raise yaml_subset.ConfigError(f"invalid effort {cfg['effort']!r}: {target}")
    if "steward" in cfg:
        st = cfg["steward"]
        if not isinstance(st, dict) or not (set(st) <= {"auto_update_branch", "surface_ci_failures"}) or any(type(v) is not bool for v in st.values()):
            raise yaml_subset.ConfigError(f"invalid steward section: {target}")


def _default_builder_identity() -> dict[str, dict[str, str]]:
    return {
        "labels": {f"builder:{tok}": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
        "authors": dict(_CANONICAL_BUILDER_AUTHORS),
        "branch_prefixes": {f"{tok}/": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
        "trailers": {f"CODE_MOWER_BUILDER:{tok}": lane for tok, lane in _CANONICAL_BUILDER_TOKENS},
    }


def _import_cm_config() -> Any | None:
    """Import checkout-preferred `code_mower.config` when PyYAML and Policy Spec v2 are available."""
    src_dir = TOOLS_DIR.parent / "src"
    checkout_pkg = src_dir / "code_mower"
    if (
        not src_dir.is_symlink()
        and checkout_pkg.is_dir()
        and not checkout_pkg.is_symlink()
        and (checkout_pkg / "config.py").is_file()
        and (checkout_pkg / "policy_spec.py").is_file()
    ):
        src_str = str(src_dir)
        if sys.path[:1] != [src_str]:
            if src_str in sys.path:
                sys.path.remove(src_str)
            sys.path.insert(0, src_str)
    try:
        cm_config = importlib.import_module("code_mower.config")
        importlib.import_module("code_mower.policy_spec")
    except ModuleNotFoundError as exc:
        if exc.name in {"yaml", "code_mower", "code_mower.config", "code_mower.policy_spec"}:
            return None
        raise
    return cm_config if hasattr(cm_config, "load_repo_config") else None


def _load_config_mapping(config_path: Path) -> dict[str, Any]:
    missing = not config_path.exists() and not config_path.is_symlink()
    is_default_v1 = config_path.name == "code-mower.yml" and config_path.parent.name != ".code-mower"
    if missing:
        if not is_default_v1:
            raise FileNotFoundError(f"config file not found: {config_path}")
        repo_root = config_path.parent
        if not repo_root.is_dir():
            raise FileNotFoundError(f"repository root not found: {repo_root}")
        policy_dir = repo_root / ".code-mower"
        policy_path = policy_dir / "policy.yml"
        if not policy_dir.is_symlink() and not policy_path.exists() and not policy_path.is_symlink():
            return {"builder_identity": _default_builder_identity()}
    elif config_path.parts[-2:] == (".code-mower", "policy.yml") and config_path.parent.is_symlink():
        raise yaml_subset.ConfigError(f"policy directory must not be a symlink: {config_path.parent}")

    cm_config = _import_cm_config()
    if cm_config is not None:
        if missing:
            return dict(cm_config.load_repo_config(config_path.parent))
        return dict(cm_config.load_repo_config(config_path.parent, config_path=config_path))

    target = (config_path.parent / ".code-mower" / "policy.yml") if missing else config_path
    is_policy_v2_path = target.parts[-2:] == (".code-mower", "policy.yml")
    if target.is_symlink() or (is_policy_v2_path and target.parent.is_symlink()) or not target.is_file():
        raise yaml_subset.ConfigError(f"config must be a regular non-symlink file: {target}")
    if is_policy_v2_path:
        try:
            target.resolve(strict=True).relative_to(target.parents[1].resolve(strict=True))
        except (OSError, ValueError) as exc:
            raise yaml_subset.ConfigError(f"{target} escapes repository root") from exc
    with target.open("rb") as fh:
        raw_bytes = fh.read(_MAX_CONFIG_BYTES + 1)
    if len(raw_bytes) > _MAX_CONFIG_BYTES:
        raise yaml_subset.ConfigError(f"config exceeds {_MAX_CONFIG_BYTES}B limit: {target}")
    text = raw_bytes.decode("utf-8")
    key_stack: list[tuple[int, set[str]]] = []
    for indent, stripped, _line_no in yaml_subset._strip_comments_and_blank_lines(text):
        is_list_item = stripped == "-" or stripped.startswith("- ")
        sep = yaml_subset._mapping_separator_index(stripped)
        rhs = stripped[1:].strip() if is_list_item else (stripped[sep + 1 :].strip() if sep is not None else "")
        if stripped.startswith(("{", "[")) or (rhs.startswith("{") and rhs != "{}"):
            raise yaml_subset.ConfigError(f"flow-style YAML requires code_mower.policy_spec / PyYAML: {target}")
        while key_stack and key_stack[-1][0] > indent:
            key_stack.pop()
        if is_list_item:
            if key_stack and key_stack[-1][0] == indent:
                key_stack.pop()
            continue
        if sep is not None:
            key_tok = str(yaml_subset._parse_scalar(stripped[:sep].strip()))
            if not key_stack or key_stack[-1][0] < indent:
                key_stack.append((indent, set()))
            if key_tok in key_stack[-1][1]:
                raise yaml_subset.ConfigError(f"duplicate YAML key {key_tok!r}: {target}")
            key_stack[-1][1].add(key_tok)
    cfg = yaml_subset._YamlSubsetParser(text).parse()
    if not isinstance(cfg, dict):
        raise yaml_subset.ConfigError(f"config top-level document must be a mapping: {target}")
    for key in cfg:
        if key != "version" and str(key).strip().strip("\"'") == "version":
            raise yaml_subset.ConfigError(f"quoted version key requires code_mower.policy_spec / PyYAML: {target}")
    ver = cfg.get("version")
    is_v2 = "version" in cfg and type(ver) in {int, str} and ver in {2, "2"}
    if is_policy_v2_path or is_v2:
        if not is_v2:
            raise yaml_subset.ConfigError(f"policy file must declare version 2: {target}")
        _validate_stdlib_v2(cfg, target)
        return {"builder_identity": _default_builder_identity()}
    if "version" in cfg and (type(ver) not in {int, str} or ver not in {1, "1"}):
        raise yaml_subset.ConfigError(f"unsupported config version {ver!r}: {target}")
    return cfg


def _load_builder_identity(config_path: Path) -> tuple[builder_lineage.Identity, dict[str, Any]]:
    cfg = _load_config_mapping(config_path)
    if "builder_identity" in cfg and not isinstance(cfg["builder_identity"], dict):
        raise yaml_subset.ConfigError("builder_identity must be a mapping")
    bi = cfg.get("builder_identity") or {}
    for section in ("labels", "authors", "branch_prefixes", "trailers"):
        if section in bi and not isinstance(bi[section], dict):
            raise yaml_subset.ConfigError(f"builder_identity.{section} must be a mapping")
    raw_tr = bi.get("trailers") or {}
    trailers: dict[str, Any] = {}
    for key, val in raw_tr.items():
        tok = str(key).strip()
        if tok.upper().startswith("CODE_MOWER_BUILDER:"):
            tok = tok.split(":", 1)[1].strip()
        if tok:
            trailers[tok] = val
    identity = builder_lineage.Identity(
        {
            "enabled": True,
            "labels": bi.get("labels") or {},
            "authors": bi.get("authors") or {},
            "branch_prefixes": bi.get("branch_prefixes") or {},
            "trailers": trailers,
            "require_verified_lineage": False,
        }
    )
    return identity, trailers


def _is_google_token(token: object, trailer_map: dict[str, Any]) -> bool:
    raw = str(token or "").strip().lower()
    if not raw:
        return False
    if raw in GOOGLE_LANES:
        return True
    try:
        normalized = builder_lineage.normalize_builder_trailer_token(raw, trailer_map=trailer_map)
    except builder_lineage.ContractError:
        return False
    return normalized in GOOGLE_LANES


def classify_google_provenance(
    pr_obj: dict[str, Any],
    *,
    config_path: Path,
    commit_messages: list[str] | None = None,
    range_truncated: bool = False,
) -> dict[str, Any]:
    """Classify Google-family builder provenance without crashing on ordinary tokens."""
    identity, trailers = _load_builder_identity(config_path)
    labels = [
        str(item.get("name") or "")
        for item in (pr_obj.get("labels") or [])
        if isinstance(item, dict)
    ]
    author = str((pr_obj.get("user") or {}).get("login") or "")
    head_ref = str((pr_obj.get("head") or {}).get("ref") or "")
    msgs = commit_messages or []

    candidates: set[str] = set()
    incomplete = bool(range_truncated)
    try:
        lineage = builder_lineage.resolve_identity_only(
            identity, author, labels, head_ref, commit_messages=msgs
        )
        candidates.update(lineage.contributors)
    except builder_lineage.ContractError:
        incomplete = True
    try:
        candidates.update(builder_lineage.commit_builder_lanes(msgs, trailer_map=trailers))
    except builder_lineage.ContractError:
        incomplete = True
    for lbl in labels:
        low = lbl.strip().lower()
        if low.startswith("builder:"):
            candidates.add(low.split(":", 1)[1].strip())
    if "/" in head_ref:
        candidates.add(head_ref.split("/", 1)[0].strip().lower())
    for msg in msgs:
        candidates.update(builder_lineage.extract_commit_builder_trailers(msg))

    self_authored = any(_is_google_token(tok, trailers) for tok in candidates)
    return {
        "self_authored": self_authored,
        "incomplete_provenance": incomplete,
        "exclude_auto": self_authored or incomplete,
    }


def _count_dir_entries(path: Path) -> int:
    """Count non-dotfile entries in a directory; return -1 on unreadable paths."""
    try:
        if not path.is_dir():
            return 0
        return sum(1 for entry in path.iterdir() if entry.name != ".DS_Store")
    except OSError:
        return -1


def _count_json_entries(path: Path, *, key: str | None = None) -> int:
    """Count entries in a JSON manifest or dict key; return -1 on unreadable/invalid JSON."""
    try:
        if not path.exists():
            return 0
        if not path.is_file():
            return -1
        if path.stat().st_size == 0:
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return -1
    if key is not None:
        if not isinstance(data, dict):
            return -1
        val = data.get(key)
        if not val:
            return 0
        return len(val) if isinstance(val, (dict, list)) else 1
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        nested = sum(len(v) if isinstance(v, (dict, list)) else (1 if v else 0) for v in data.values())
        return nested if nested > 0 else len(data)
    return 1 if data else 0


def audit_ambient_home(home: Path) -> dict[str, int | bool]:
    """Verify runner HOME has zero ambient plugins, MCP servers, hooks, skills, or rules."""
    roots = (".gemini/config", ".gemini/antigravity-cli", ".gemini/antigravity", ".gemini", ".agents")
    unreadable = False

    def _add(count: int) -> int:
        nonlocal unreadable
        if count < 0:
            unreadable = True
            return 1
        return count

    plugin_count = 0
    for root in roots:
        plugin_count += _add(_count_dir_entries(home / root / "plugins"))
        plugin_count += _add(_count_json_entries(home / root / "plugins.json"))

    mcp_count = 0
    for root in roots[:4]:
        mcp_count += _add(_count_json_entries(home / root / "mcp_config.json", key="mcpServers"))

    hook_count = 0
    for root in roots:
        hook_count += _add(_count_json_entries(home / root / "hooks.json"))
        hook_count += _add(_count_dir_entries(home / root / "hooks"))
    for rel in (
        ".gemini/config/config.json",
        ".gemini/settings.json",
        ".gemini/antigravity/settings.json",
        ".gemini/antigravity-cli/settings.json",
    ):
        hook_count += _add(_count_json_entries(home / rel, key="hooks"))

    custom_count = 0
    for root in roots:
        custom_count += _add(_count_dir_entries(home / root / "skills"))
        custom_count += _add(_count_dir_entries(home / root / "rules"))
        custom_count += _add(_count_json_entries(home / root / "skills.json"))
        custom_count += _add(_count_json_entries(home / root / "rules.json"))
    for rel in (".gemini/GEMINI.md", ".gemini/AGENTS.md", "GEMINI.md", "AGENTS.md"):
        try:
            fp = home / rel
            if fp.exists() and (not fp.is_file() or fp.stat().st_size > 0):
                custom_count += 1
        except OSError:
            unreadable = True
            custom_count += 1

    clean = not unreadable and plugin_count == 0 and mcp_count == 0 and hook_count == 0 and custom_count == 0
    return {
        "plugin_count": plugin_count,
        "mcp_count": mcp_count,
        "hook_count": hook_count,
        "custom_count": custom_count,
        "unreadable": unreadable,
        "clean": clean,
    }


def _safe_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _has_auth_error(
    payload: dict[str, Any], raw_out: dict[str, Any], raw_stderr_path: Path | None
) -> bool:
    stderr = ""
    try:
        if raw_stderr_path and raw_stderr_path.is_file():
            stderr = raw_stderr_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass

    for source in (
        stderr, payload.get("stderr"), payload.get("error"),
        raw_out.get("error"), raw_out.get("message"),
    ):
        text = str(source or "").lower()
        if "authentication required" in text or "authentication failed" in text:
            return True
    return False


def build_telemetry_record(
    *,
    repo: str,
    pr_number: int,
    base_sha: str,
    base_ref: str,
    head_sha: str,
    self_authored: bool,
    incomplete_provenance: bool = False,
    status_override: str,
    skip_reason: str,
    audit_exit: int,
    elapsed_seconds: float,
    timeout_seconds: int,
    agy_version: str,
    model: str,
    ambient_plugin_count: int,
    ambient_mcp_count: int,
    ambient_hook_count: int = 0,
    raw_result_path: Path | None,
    raw_stderr_path: Path | None,
) -> dict[str, Any]:
    status_override = status_override.strip()
    payload: dict[str, Any] = {}
    if not status_override and raw_result_path and raw_result_path.is_file() and raw_result_path.stat().st_size > 0:
        try:
            loaded = json.loads(raw_result_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except Exception:
            payload = {}
    v_obj = payload.get("verdict") if isinstance(payload.get("verdict"), dict) else {}
    diag = payload.get("diagnostics") if isinstance(payload.get("diagnostics"), dict) else {}
    raw_out = payload.get("raw_output") if isinstance(payload.get("raw_output"), dict) else {}
    usage = raw_out.get("usage")
    if not raw_out and isinstance(payload.get("response_text"), str) and payload["response_text"].strip().startswith("{"):
        try:
            parsed_raw = json.loads(payload["response_text"])
        except Exception:
            parsed_raw = None
        if isinstance(parsed_raw, dict):
            usage = parsed_raw.get("usage")
            # Only treat response_text as a diagnostic when it carries a CLI error.
            if (
                parsed_raw.get("error") or parsed_raw.get("is_error") is True
                or str(parsed_raw.get("status")).lower() in ("error", "failed", "failure")
            ):
                raw_out = parsed_raw
    usage = usage if isinstance(usage, dict) else {}
    cat = str(v_obj.get("result_category") or "")
    parse_failed = bool(v_obj.get("parse_failed"))
    diff_trunc = diag.get("diff_truncated") if isinstance(diag.get("diff_truncated"), bool) else None
    verdict_val = v_obj.get("verdict") if v_obj.get("verdict") in ("pass", "blocked") else None

    if status_override:
        status = status_override
    elif audit_exit == 2:
        status = "head_changed"
    elif audit_exit == 0 and verdict_val is not None and not parse_failed:
        status = "incomplete" if (cat == "audit_input_insufficient" or diff_trunc is True) else "ok"
    elif audit_exit == 124:
        status = "timeout"
    elif audit_exit > 0 and _has_auth_error(payload, raw_out, raw_stderr_path):
        status = "auth_error"
    elif timeout_seconds > 0 and math.isfinite(elapsed_seconds) and elapsed_seconds >= timeout_seconds:
        status = "timeout"
    else:
        status = "error"

    findings = (
        v_obj.get("findings")
        if status in {"ok", "incomplete"} and isinstance(v_obj.get("findings"), list)
        else []
    )
    if status not in {"ok", "incomplete"}:
        verdict_val, cat = None, ""
    sev = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    for item in findings:
        if isinstance(item, dict):
            s = str(item.get("severity") or "").upper()
            if s in sev:
                sev[s] += 1

    resolved_self_authored: bool | None = (
        True if self_authored else (None if incomplete_provenance else False)
    )

    return {
        "schema": "codeMower.antigravityShadowTelemetry.v1",
        "repo": repo,
        "pr_number": pr_number,
        "base_sha": base_sha,
        "base_ref": base_ref,
        "head_sha": head_sha,
        "self_authored": resolved_self_authored,
        "incomplete_provenance": incomplete_provenance,
        "status": status,
        "skip_reason": skip_reason or None,
        "audit_exit": audit_exit if audit_exit >= 0 else None,
        "elapsed_seconds": round(elapsed_seconds, 2),
        "timeout_seconds": timeout_seconds,
        "agy_version": agy_version,
        "model": model,
        "ambient_plugin_count": ambient_plugin_count,
        "ambient_mcp_count": ambient_mcp_count,
        "ambient_hook_count": ambient_hook_count,
        "full_diff_bytes": _safe_int(diag.get("full_diff_bytes")),
        "included_diff_bytes": _safe_int(diag.get("included_diff_bytes")),
        "diff_truncated": diff_trunc,
        "input_tokens": _safe_int(usage.get("input_tokens")),
        "thinking_tokens": _safe_int(usage.get("thinking_tokens")),
        "output_tokens": _safe_int(usage.get("output_tokens")),
        "result_category": cat or None,
        "verdict": verdict_val,
        "findings_count": len(findings),
        "severity_counts": sev,
    }


def render_step_summary(rec: dict[str, Any]) -> str:
    sev = rec["severity_counts"]
    return "\n".join(
        [
            "### Antigravity Shadow Audit (Advisory / Non-Blocking)",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| PR | #{rec['pr_number']} (`{rec['base_sha'][:12]}..{rec['head_sha'][:12]}`) |",
            f"| Model / CLI | `{rec['model']}` (`agy {rec['agy_version'] or 'n/a'}`) |",
            f"| Status / Verdict | `{rec['status']}` / `{rec['verdict']}` |",
            f"| Skip Reason | `{rec['skip_reason']}` |",
            f"| Diff Bytes (full / included / truncated) | `{rec['full_diff_bytes']}` / `{rec['included_diff_bytes']}` / `{rec['diff_truncated']}` |",
            f"| Tokens (in / think / out) | `{rec['input_tokens']}` / `{rec['thinking_tokens']}` / `{rec['output_tokens']}` |",
            f"| Elapsed / Timeout | `{rec['elapsed_seconds']}s` / `{rec['timeout_seconds']}s` |",
            f"| Ambient HOME Plugins / MCPs / Hooks | `{rec['ambient_plugin_count']}` / `{rec['ambient_mcp_count']}` / `{rec['ambient_hook_count']}` |",
            f"| Findings (P0/P1/P2/P3) | `{sev['P0']}/{sev['P1']}/{sev['P2']}/{sev['P3']}` (total {rec['findings_count']}) |",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prov = sub.add_parser("provenance")
    p_prov.add_argument("--pr-json-file", type=Path, required=True)
    p_prov.add_argument("--config", type=Path, required=True)
    p_prov.add_argument("--repo", default="")
    p_prov.add_argument("--base-sha", default="")
    p_prov.add_argument("--head-sha", default="")

    p_home = sub.add_parser("check-home")
    p_home.add_argument("--home", type=Path, default=Path.home())

    p_tel = sub.add_parser("telemetry")
    p_tel.add_argument("--out", type=Path, required=True)
    p_tel.add_argument("--raw-result", type=Path, default=None)
    p_tel.add_argument("--raw-stderr", type=Path, default=None)
    p_tel.add_argument("--status-override", default="")
    p_tel.add_argument("--skip-reason", default="")
    p_tel.add_argument("--audit-exit", type=int, default=-1)
    p_tel.add_argument("--elapsed", type=float, default=0.0)
    p_tel.add_argument("--timeout", type=int, default=360)
    p_tel.add_argument("--agy-version", default="")
    p_tel.add_argument("--plugins", type=int, default=0)
    p_tel.add_argument("--mcps", type=int, default=0)
    p_tel.add_argument("--hooks", type=int, default=0)

    args = parser.parse_args(argv)
    if args.cmd == "check-home":
        print(json.dumps(audit_ambient_home(args.home), sort_keys=True))
        return 0
    if args.cmd == "provenance":
        pr_obj = json.loads(args.pr_json_file.read_text(encoding="utf-8"))
        msgs: list[str] = []
        truncated = False
        if args.repo and args.base_sha and args.head_sha:
            page1 = json.loads(
                subprocess.check_output(
                    ["gh", "api", f"repos/{args.repo}/compare/{args.base_sha}...{args.head_sha}?per_page=100&page=1"],
                    text=True,
                )
            )
            total = int(page1.get("total_commits") or 0) if isinstance(page1, dict) else 0
            if total > builder_lineage.MAX_COMMIT_MESSAGES:
                truncated = True
            else:
                commits = [c for c in (page1.get("commits") or []) if isinstance(c, dict)] if isinstance(page1, dict) else []
                page = 2
                while len(commits) < total and page <= 3:
                    nxt = json.loads(
                        subprocess.check_output(
                            ["gh", "api", f"repos/{args.repo}/compare/{args.base_sha}...{args.head_sha}?per_page=100&page={page}"],
                            text=True,
                        )
                    )
                    batch = [c for c in (nxt.get("commits") or []) if isinstance(c, dict)] if isinstance(nxt, dict) else []
                    if not batch:
                        break
                    commits.extend(batch)
                    page += 1
                truncated = total > len(commits)
                if not truncated:
                    msgs = [str((c.get("commit") or {}).get("message") or "") for c in commits]
        result = classify_google_provenance(
            pr_obj, config_path=args.config, commit_messages=msgs, range_truncated=truncated
        )
        print(json.dumps(result, sort_keys=True))
        return 0

    rec = build_telemetry_record(
        repo=os.environ["GITHUB_REPOSITORY"],
        pr_number=int(os.environ["PR_NUMBER"]),
        base_sha=os.environ["PR_BASE_SHA"],
        base_ref=os.environ["PR_BASE_REF"],
        head_sha=os.environ["PR_HEAD_SHA"],
        self_authored=os.environ.get("PR_SELF_AUTHORED") == "true"
        or args.skip_reason == "self_authored_label_added",
        incomplete_provenance=os.environ.get("PR_INCOMPLETE_PROVENANCE") == "true",
        status_override=args.status_override,
        skip_reason=args.skip_reason,
        audit_exit=args.audit_exit,
        elapsed_seconds=args.elapsed,
        timeout_seconds=args.timeout,
        agy_version=args.agy_version,
        model=os.environ.get("CODE_MOWER_ANTIGRAVITY_MODEL", ""),
        ambient_plugin_count=args.plugins,
        ambient_mcp_count=args.mcps,
        ambient_hook_count=args.hooks,
        raw_result_path=args.raw_result,
        raw_stderr_path=args.raw_stderr,
    )
    args.out.write_text(json.dumps(rec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(render_step_summary(rec) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
