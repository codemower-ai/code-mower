#!/usr/bin/env python3
"""Repository upgrade helper for Code Mower v3 zero-workflow migration and fleet sync."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import config as cm_config
from . import migration as cm_migration

UPGRADE_REPORT_SCHEMA = "code_mower.upgradeReport.v1"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR = 0, 1, 2
PIN_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/+-]{0,127}")
PIN_ONLY_SCOPE_NOTE = (
    "`--pin-only` updates only `tools/code_mower_standalone_pin.env` (when present) "
    "and `.code-mower/AGENT_RULES.md`. Custom workflows are never modified."
)
WORKFLOW_LITERAL_PIN_RE = re.compile(
    r"(?<![A-Za-z0-9._/:@=-])(?i:code[-_.]+mower)"
    r"(?:[ \t]*\[[A-Za-z0-9._, \t-]*\])?[ \t]*(?<!=)==(?!=)[ \t]*(?P<raw>[A-Za-z0-9._+*!-]+)"
)
STANDALONE_REPO_URL_KEY = "CODE_MOWER_STANDALONE_REPO_URL"
STANDALONE_REF_KEY = cm_migration.STANDALONE_PIN_REF_KEY
PIN_ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
EXPORT_KEY_PREFIX_RE = re.compile(r"^export[ \t]+([A-Za-z_][A-Za-z0-9_]*)$")
UNQUOTED_PIN_METACHARS = frozenset({";", "&", "|", "<", ">", "`", "$", "(", ")", "'", '"', "\\"})
KNOWN_TOKEN_PREFIX_RE = re.compile(r"\b(?:github_pat|gh[pousr])_[A-Za-z0-9_]+\b")
THIN_REUSABLE_PR_OPS_WORKFLOW = "codemower-ai/code-mower/.github/workflows/code-mower-pr-ops-reusable.yml"
_GH_WORKFLOW_RUN_RE = re.compile(
    r"""(?m)(?:^|[;&|]\s*|\s)gh\s+workflow\s+run\s+(?:"([^"\n]+)"|'([^'\n]+)'|([^\s;&|#]+))"""
)
CODE_MOWER_WORKFLOW_MARKERS = (
    "code-mower",
    "code_mower",
    "CODE_MOWER_",
    "codemower-ai/code-mower",
    "audit_labeler_lib",
    "audit_publication",
    "trailer_comment_labeler",
    "saas_reviewer_labeler",
    "clear_stale",
    "local_cli_audit",
    "code-mower-local-review",
    "status_report.py",
    "Code Mower",
)
_ANTIGRAVITY_IDENTITY_ENTRIES: tuple[tuple[str, str, str], ...] = (
    ("labels", "builder:antigravity", "antigravity"),
    ("branch_prefixes", "antigravity/", "antigravity"),
    ("trailers", "CODE_MOWER_BUILDER:antigravity", "antigravity"),
)

_NO_DATE_YAML_LOADERS: dict[type[Any], type[Any]] = {}
_UNSET = object()


class UpgradeError(RuntimeError):
    """Fail-closed error for invalid config, paths, pin refs, or upgrade state."""

    def __init__(self, msg: str, *, config_valid: bool = False, actionlint: str = "skipped") -> None:
        super().__init__(msg)
        self.config_valid = config_valid
        self.actionlint = actionlint


def _no_date_loader_cls(base_loader: type[Any]) -> type[Any]:
    loader_cls = _NO_DATE_YAML_LOADERS.get(base_loader)
    if loader_cls is None:
        class _NoDateSafeLoader(base_loader):
            pass

        _NoDateSafeLoader.yaml_implicit_resolvers = {
            ch: [(tag, rx) for tag, rx in entries if tag != "tag:yaml.org,2002:timestamp"]
            for ch, entries in base_loader.yaml_implicit_resolvers.items()
        }
        _NO_DATE_YAML_LOADERS[base_loader] = _NoDateSafeLoader
        loader_cls = _NoDateSafeLoader
    return loader_cls


def _load_yaml_module() -> Any | None:
    try:
        import yaml as yaml_mod
    except ImportError:
        return None
    return yaml_mod


def _safe_load_yaml(yaml_mod: Any, text: str) -> Any:
    fast_base = getattr(yaml_mod, "CSafeLoader", yaml_mod.SafeLoader)
    try:
        return yaml_mod.load(text, Loader=_no_date_loader_cls(fast_base))
    except yaml_mod.YAMLError:
        if fast_base is yaml_mod.SafeLoader:
            raise
        return yaml_mod.load(text, Loader=_no_date_loader_cls(yaml_mod.SafeLoader))


def _base_load_yaml(yaml_mod: Any, text: str) -> Any:
    return yaml_mod.load(text, Loader=yaml_mod.BaseLoader)


def _sanitize_error_message(msg: str) -> str:
    return KNOWN_TOKEN_PREFIX_RE.sub("[REDACTED_LITERAL]", msg)


def _validate_pin_ref(raw_ref: str) -> str:
    segments = raw_ref.split("/") if raw_ref else []
    if (
        not raw_ref
        or raw_ref != raw_ref.strip()
        or any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "~^:?*[\\" for c in raw_ref)
        or not PIN_REF_RE.fullmatch(raw_ref)
        or raw_ref.startswith("/")
        or raw_ref.endswith("/")
        or raw_ref.endswith(".")
        or ".." in raw_ref
        or "//" in raw_ref
        or "@{" in raw_ref
        or any(not seg or seg.startswith(".") or seg.endswith(".lock") for seg in segments)
        or cm_migration._is_standalone_pin_placeholder(raw_ref)
    ):
        raise UpgradeError(f"invalid --pin ref: {raw_ref!r}")
    return raw_ref


def _validate_managed_path(repo_root: Path, rel_path: str) -> Path:
    path_obj = Path(rel_path)
    if (
        not rel_path
        or "\\" in rel_path
        or any(ord(c) < 32 or ord(c) == 127 for c in rel_path)
        or path_obj.is_absolute()
        or not path_obj.parts
        or any(p in {"", ".", ".."} for p in path_obj.parts)
    ):
        raise UpgradeError(f"unsafe managed path: {rel_path!r}")
    cur = repo_root
    for idx_part, part in enumerate(path_obj.parts):
        cur = cur / part
        if cur.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}")
        if idx_part < len(path_obj.parts) - 1 and cur.exists() and not cur.is_dir():
            raise UpgradeError(f"managed path parent is not a directory: {rel_path}")
    if cur.exists() and cur.is_dir():
        raise UpgradeError(f"managed path is a directory, expected file: {rel_path}")
    try:
        cur.resolve().relative_to(repo_root)
    except ValueError as exc:
        raise UpgradeError(f"managed path escapes repo root: {rel_path}") from exc
    return cur


def _read_utf8(path: Path, rel_path: str) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UpgradeError(f"cannot read UTF-8 file {rel_path}: {exc}", config_valid=True) from exc


def _atomic_write(path: Path, content: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_pin_assignment_key(raw_key: str) -> str:
    k = raw_key.strip()
    if m := EXPORT_KEY_PREFIX_RE.fullmatch(k):
        return m.group(1)
    return k


def _parse_env_value(raw_val: str, key: str) -> str:
    stripped = raw_val.strip()
    if not stripped:
        return ""
    if stripped.startswith('"'):
        m = re.fullmatch(r'"([^"]*)"(?:\s+#.*)?', stripped)
        if not m:
            raise UpgradeError(
                f"malformed or compound {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}",
                config_valid=True,
            )
        if any(ch in "`$" for ch in m.group(1)):
            raise UpgradeError(
                f"unsupported compound or shell-special {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
                config_valid=True,
            )
        return m.group(1)
    if stripped.startswith("'"):
        m = re.fullmatch(r"'([^']*)'(?:\s+#.*)?", stripped)
        if not m:
            raise UpgradeError(
                f"malformed or compound {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}",
                config_valid=True,
            )
        return m.group(1)
    unquoted = re.sub(r"(?:^|\s+)#.*$", "", stripped).strip()
    if any(ch.isspace() or ch in UNQUOTED_PIN_METACHARS for ch in unquoted):
        raise UpgradeError(
            f"unsupported compound or shell-special {key} assignment in {cm_migration.STANDALONE_PIN_RELATIVE_PATH}; review manually",
            config_valid=True,
        )
    return unquoted


def _split_pin_comment(raw: str, *, at_word_start: bool = True) -> tuple[str, str]:
    in_s, in_d, esc, at_word = False, False, False, at_word_start
    for idx, ch in enumerate(raw):
        if in_s or esc or in_d:
            in_s = in_s and ch != "'"
            in_d = in_d and (esc or ch != '"')
            esc = not in_s and not esc and ch == "\\"
            at_word = False
        elif ch == "\\":
            esc, at_word = True, False
        elif ch in ("'", '"'):
            in_s, in_d, at_word = (ch == "'"), (ch == '"'), False
        elif ch == "#" and at_word:
            return raw[:idx], raw[idx:]
        else:
            at_word = ch.isspace()
    return raw, ""


def _validate_standalone_pin_shell_lines(norm_pin: str, rel_path: str) -> None:
    err = f"unsupported shell syntax in {rel_path}; only simple single-line KEY=VALUE, export, and comment lines are supported"
    key_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    if any(ch in norm_pin for ch in "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"):
        raise UpgradeError(f"unsupported non-LF line separator in {rel_path}")
    for ln in norm_pin.split("\n"):
        if not (code_ln := _split_pin_comment(ln)[0].strip()):
            continue
        if "=" not in code_ln:
            if code_ln.startswith(("export ", "export\t")) and (toks := code_ln.split()[1:]) and all(key_re.fullmatch(t) for t in toks):
                continue
            raise UpgradeError(err)
        key, _, raw_val = ln.partition("=")
        parsed_key = _parse_pin_assignment_key(key)
        if key != key.rstrip() or not parsed_key or not key_re.fullmatch(parsed_key):
            raise UpgradeError(err)
        code_raw = _split_pin_comment(raw_val, at_word_start=False)[0]
        if not code_raw.strip():
            continue
        if code_raw[:1].isspace():
            raise UpgradeError(err)
        in_s = in_d = esc = saw_ws = False
        for ch in code_raw:
            if in_s:
                in_s = ch != "'"
            elif esc:
                esc = False
            elif ch == "\\" and not saw_ws:
                esc = True
            elif in_d:
                if ch == '"':
                    in_d = False
                elif ch in "`$":
                    raise UpgradeError(err)
            elif ch.isspace():
                saw_ws = True
            elif saw_ws or ch in ";|&<>()`$":
                raise UpgradeError(err)
            elif ch in ("'", '"'):
                in_s, in_d = (ch == "'"), (ch == '"')
        if in_s or in_d or esc:
            raise UpgradeError(err)


def _update_standalone_pin_ref_in_place(pin_text: str, pin_ref: str) -> str:
    norm = pin_text.replace("\r\n", "\n")
    _validate_standalone_pin_shell_lines(norm, cm_migration.STANDALONE_PIN_RELATIVE_PATH)
    parts = norm.split("\n")
    lines = [] if not norm else ([f"{p}\n" for p in parts[:-1]] + ([] if norm.endswith("\n") else [parts[-1]]))
    out: list[str] = []
    ref_indices = [
        idx
        for idx, ln in enumerate(lines)
        if (c := _split_pin_comment(ln[:-1] if ln.endswith("\n") else ln)[0].strip())
        and "=" in c
        and _parse_pin_assignment_key(c.partition("=")[0]) == STANDALONE_REF_KEY
    ]
    last_ref_idx = ref_indices[-1] if ref_indices else -1
    has_export_assign = any(
        EXPORT_KEY_PREFIX_RE.fullmatch(lines[idx].partition("=")[0].strip()) for idx in ref_indices
    )
    has_standalone_export = any(
        (s := _split_pin_comment(ln[:-1] if ln.endswith("\n") else ln)[0].strip()).startswith(("export ", "export\t"))
        and "=" not in s
        and STANDALONE_REF_KEY in s.split()[1:]
        for ln in lines
    )
    need_export_line = has_export_assign and not has_standalone_export
    for idx, ln in enumerate(lines):
        eol, line_body = ("\n", ln[:-1]) if ln.endswith("\n") else ("", ln)
        code_ln = _split_pin_comment(line_body)[0].strip()
        key, sep, raw_val = line_body.partition("=")
        if not code_ln or "=" not in code_ln or not sep or _parse_pin_assignment_key(key) != STANDALONE_REF_KEY:
            out.append(ln)
        elif idx == last_ref_idx:
            _, comment = _split_pin_comment(raw_val, at_word_start=False)
            out.append(
                f'{STANDALONE_REF_KEY}="{pin_ref}"'
                f'{f" {comment.lstrip()}" if comment else ""}'
                f'{eol or ("\n" if need_export_line else "")}'
            )
            if need_export_line:
                out.append(f"export {STANDALONE_REF_KEY}\n")
        elif dropped := _split_pin_comment(raw_val, at_word_start=False)[1]:
            out.append(f"{dropped.lstrip()}{eol or '\n'}")
    if not ref_indices:
        out.append(f'{"\n" if out and not out[-1].endswith("\n") else ""}{STANDALONE_REF_KEY}="{pin_ref}"\n')
    return "".join(out)


def sync_antigravity_builder_identity(text: str) -> tuple[str, bool]:
    """Safely add missing `antigravity` entries to standard block-YAML `builder_identity` mappings."""
    if (
        not isinstance(text, str)
        or not text
        or "\r" in text.replace("\r\n", "")
        or any(ch in text for ch in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
        or (yaml_mod := _load_yaml_module()) is None
    ):
        return text, False
    try:
        if any(
            isinstance(ev, yaml_mod.AliasEvent) or getattr(ev, "anchor", None)
            for ev in yaml_mod.parse(text, Loader=yaml_mod.BaseLoader)
        ):
            return text, False
        root, before = yaml_mod.compose(text, Loader=yaml_mod.BaseLoader), yaml_mod.safe_load(text)
    except (yaml_mod.YAMLError, ValueError, TypeError, RecursionError):
        return text, False

    def _has_dup(node: Any) -> bool:
        keys = [k.value for k, _ in node.value if isinstance(k, yaml_mod.ScalarNode)]
        return len(keys) != len(node.value) or len(set(keys)) != len(keys)

    def _find_pair(node: Any, key: str) -> tuple[Any, Any] | None:
        hits = [(k, v) for k, v in node.value if isinstance(k, yaml_mod.ScalarNode) and k.value == key]
        return hits[0] if len(hits) == 1 else None

    if (
        not isinstance(root, yaml_mod.MappingNode)
        or root.flow_style
        or not isinstance(before, dict)
        or before.get("version") in (2, "2")
        or _has_dup(root)
        or (bi_pair := _find_pair(root, "builder_identity")) is None
    ):
        return text, False
    bi_node = bi_pair[1]
    if (
        not isinstance(bi_node, yaml_mod.MappingNode)
        or bi_node.flow_style
        or _has_dup(bi_node)
        or not isinstance(before.get("builder_identity"), dict)
    ):
        return text, False
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    insertions: list[tuple[int, str]] = []
    expected_adds: list[tuple[str, str, str]] = []
    for sec_name, entry_key, entry_val in _ANTIGRAVITY_IDENTITY_ENTRIES:
        if (sec_pair := _find_pair(bi_node, sec_name)) is None:
            continue
        sec_key, sec_node = sec_pair
        sec_dict = before["builder_identity"].get(sec_name)
        if (
            not isinstance(sec_node, yaml_mod.MappingNode)
            or sec_node.flow_style
            or not sec_node.value
            or _has_dup(sec_node)
            or not isinstance(sec_dict, dict)
        ):
            return text, False
        if sec_name == "trailers":
            matched_vals = [
                v
                for k, v in sec_dict.items()
                if isinstance(k, str)
                and (m := cm_config._BUILDER_TRAILER_KEY_RE.match(k.strip())) is not None
                and re.sub(r"[\s_]+", "-", m.group(1).strip().lower()) == "antigravity"
            ]
        else:
            matched_vals = [
                v for k, v in sec_dict.items() if isinstance(k, str) and k.strip().lower() == entry_key.lower()
            ]
        if matched_vals:
            if any(not isinstance(v, str) or v.strip().lower() != entry_val for v in matched_vals):
                return text, False
            continue
        if any(not isinstance(k, yaml_mod.ScalarNode) or not isinstance(v, yaml_mod.ScalarNode) for k, v in sec_node.value):
            return text, False
        last_k, last_v = sec_node.value[-1]
        indent, line_idx = last_k.start_mark.column, last_k.start_mark.line
        if (
            indent <= sec_key.start_mark.column
            or sec_key.start_mark.line >= line_idx
            or last_k.end_mark.line != line_idx
            or last_v.start_mark.line != line_idx
            or last_v.end_mark.line != line_idx
            or last_k.style not in (None, "", "'", '"')
            or last_v.style not in (None, "", "'", '"')
            or any(k.start_mark.column != indent for k, _ in sec_node.value)
            or line_idx >= len(lines)
            or not lines[line_idx].startswith(" " * indent)
            or len(lines[line_idx]) <= indent
            or lines[line_idx][indent] in (" ", "\t", "?")
        ):
            return text, False
        insertions.append((line_idx, f"{' ' * indent}{entry_key}: {entry_val}{eol}"))
        expected_adds.append((sec_name, entry_key, entry_val))
    if not insertions:
        return text, False
    for line_idx, new_line in sorted(insertions, key=lambda item: item[0], reverse=True):
        if not lines[line_idx].endswith(("\n", "\r\n")):
            lines[line_idx] += eol
        lines.insert(line_idx + 1, new_line)
    updated = "".join(lines)
    try:
        after_root = yaml_mod.compose(updated, Loader=yaml_mod.BaseLoader)
        after = yaml_mod.safe_load(updated)
    except (yaml_mod.YAMLError, ValueError, TypeError, RecursionError):
        return text, False
    expected = copy.deepcopy(before)
    for sec_name, entry_key, entry_val in expected_adds:
        expected["builder_identity"][sec_name][entry_key] = entry_val
    if not isinstance(after, dict) or after != expected or not isinstance(after_root, yaml_mod.MappingNode) or _has_dup(after_root):
        return text, False
    if (after_bi := _find_pair(after_root, "builder_identity")) is None or not isinstance(after_bi[1], yaml_mod.MappingNode) or _has_dup(after_bi[1]):
        return text, False
    if any(
        (as_p := _find_pair(after_bi[1], sn)) is None or not isinstance(as_p[1], yaml_mod.MappingNode) or _has_dup(as_p[1])
        for sn, _, _ in expected_adds
    ):
        return text, False
    return updated, True


def _extract_workflow_env_json(text: str, env_key: str) -> tuple[bool, Any]:
    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return False, None
    try:
        wf = _safe_load_yaml(yaml_mod, text)
    except yaml_mod.YAMLError:
        return False, None
    if isinstance(wf, Mapping):
        env_maps: list[Mapping[str, Any]] = []
        if isinstance(wf.get("env"), Mapping):
            env_maps.append(wf["env"])
        if isinstance(wf.get("jobs"), Mapping):
            env_maps.extend(
                j["env"] for j in wf["jobs"].values() if isinstance(j, Mapping) and isinstance(j.get("env"), Mapping)
            )
        for env_map in env_maps:
            if env_key not in env_map:
                continue
            raw = env_map.get(env_key)
            if isinstance(raw, str):
                try:
                    return True, json.loads(raw)
                except (json.JSONDecodeError, ValueError, RecursionError):
                    return True, None
            return True, raw
    return False, None


def _extract_workflow_env_scalars(
    text: str,
    env_key: str,
    *,
    include_expressions: bool = False,
) -> list[str]:
    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return []
    try:
        wf = _base_load_yaml(yaml_mod, text)
    except yaml_mod.YAMLError:
        return []
    found: list[str] = []
    if isinstance(wf, Mapping):
        env_maps: list[Mapping[str, Any]] = []
        if isinstance(wf.get("env"), Mapping):
            env_maps.append(wf["env"])
        if isinstance(wf.get("jobs"), Mapping):
            for job in wf["jobs"].values():
                if isinstance(job, Mapping):
                    if isinstance(job.get("env"), Mapping):
                        env_maps.append(job["env"])
                    if isinstance(job.get("steps"), list):
                        env_maps.extend(
                            st["env"]
                            for st in job["steps"]
                            if isinstance(st, Mapping) and isinstance(st.get("env"), Mapping)
                        )
        for env_map in env_maps:
            raw = env_map.get(env_key)
            if not isinstance(raw, str):
                continue
            val = raw.strip()
            if val and (include_expressions or "${{" not in val):
                found.append(val)
    return found


def _resolve_config_path(
    repo_root: Path,
    config_arg: str | None,
    *,
    allow_custom: bool = False,
) -> tuple[Path, str | None]:
    if config_arg is None:
        root_cfg = _validate_managed_path(repo_root, "code-mower.yml")
        if not root_cfg.is_file():
            raise UpgradeError(
                "missing code-mower.yml; run `code-mower init --apply` for zero-workflow .code-mower/policy.yml, "
                "or pass `--to-zero-workflow` to remove obsolete workflows"
            )
        return root_cfg, "code-mower.yml"
    cand = Path(config_arg).expanduser()
    if not cand.is_absolute() and ".." not in cand.parts and ((repo_root / cand).exists() or (repo_root / cand).is_symlink()):
        resolved_path = _validate_managed_path(repo_root, cand.as_posix())
    elif (allow_custom and not cand.is_absolute()) or cand.is_symlink() or not cand.is_file():
        raise UpgradeError(f"invalid or missing config path: {config_arg}")
    else:
        resolved_path = cand.resolve()
    if allow_custom:
        if not resolved_path.is_file():
            raise UpgradeError(f"invalid or missing config path: {config_arg}")
        rel = (
            resolved_path.resolve().relative_to(repo_root.resolve()).as_posix()
            if resolved_path.resolve().is_relative_to(repo_root.resolve())
            else resolved_path.name
        )
        return resolved_path, rel
    root_cfg = _validate_managed_path(repo_root, "code-mower.yml")
    if resolved_path.resolve() != root_cfg.resolve():
        raise UpgradeError("upgrade requires the repository root code-mower.yml")
    if not root_cfg.is_file():
        raise UpgradeError(f"invalid or missing config path: {config_arg}")
    return root_cfg, "code-mower.yml"


def _resolve_profile(repo_root: Path, cfg: Mapping[str, Any], profile_arg: str | None) -> str:
    profiles = cfg.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        raise UpgradeError("config defines no profiles")
    if profile_arg is not None:
        if profile_arg not in profiles:
            raise UpgradeError(f"unknown profile {profile_arg!r}", config_valid=True)
        return profile_arg
    if len(profiles) == 1:
        return str(next(iter(profiles)))
    from . import agent_rules as cm_agent_rules

    wf_ok = not (repo_root / ".github").is_symlink() and not (repo_root / ".github" / "workflows").is_symlink()
    std_hits = [
        (r, _validate_managed_path(repo_root, r))
        for r in cm_agent_rules.GATE_WORKFLOW_RELPATHS
        if wf_ok and not (repo_root / r).is_symlink() and (repo_root / r).is_file()
    ]
    thin_hits = [
        (r, _validate_managed_path(repo_root, r))
        for r in cm_agent_rules.THIN_WORKFLOW_RELPATHS
        if wf_ok and not (repo_root / r).is_symlink() and (repo_root / r).is_file()
    ]
    try:
        std_gate_hits = [
            (r, p)
            for r, p in std_hits
            if (t := _read_utf8(p, r))
            and (
                cm_agent_rules.detect_thin_gate_caller(t) is not None
                or "code-mower/gate" in t
                or "CODE_MOWER_GATE_LANES_JSON" in t
            )
        ]
        thin_gate_hits = [
            (r, p) for r, p in thin_hits if cm_agent_rules.detect_thin_gate_caller(_read_utf8(p, r)) is not None
        ]
    except ValueError as exc:
        raise UpgradeError(str(exc), config_valid=True) from exc
    if (std_gate_hits and thin_gate_hits) or len(std_gate_hits) > 1 or len(thin_gate_hits) > 1:
        raise UpgradeError(
            "conflicting Code Mower gate workflows exist (.yml/.yaml); remove duplicates so only one workflow publishes code-mower/gate",
            config_valid=True,
        )
    gate_rel, gate_path = (
        std_gate_hits[0]
        if std_gate_hits
        else (thin_gate_hits[0] if thin_gate_hits else (std_hits[0] if std_hits else (None, None)))
    )
    if gate_path is not None and gate_path.is_file():
        gate_text = _read_utf8(gate_path, str(gate_rel))
        try:
            detected_thin = cm_agent_rules.detect_thin_gate_caller(gate_text)
        except ValueError as exc:
            raise UpgradeError(str(exc), config_valid=True) from exc
        if isinstance(detected_thin, Mapping):
            if detected_thin.get("invalid_lane_profile"):
                raise UpgradeError(
                    "existing reusable gate workflow has an invalid with.lane_profile; reconcile manually or pass --profile <name>",
                    config_valid=True,
                )
            thin_profile = str(detected_thin.get("lane_profile") or "").strip()
            if thin_profile:
                if thin_profile not in profiles:
                    raise UpgradeError(
                        f"existing reusable gate workflow references unknown profile {thin_profile!r} "
                        f"(configured: {', '.join(sorted(map(str, profiles)))}); reconcile manually or pass --profile <name>",
                        config_valid=True,
                    )
                return thin_profile
        if (m := re.search(r"(?m)^\s*CODE_MOWER_PROFILE:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?\s*$", gate_text)) and m.group(1) in profiles:
            return m.group(1)
        _, parsed = _extract_workflow_env_json(gate_text, "CODE_MOWER_GATE_LANES_JSON")
        if isinstance(parsed, list):
            gate_ids = {str(item["id"]) for item in parsed if isinstance(item, Mapping) and item.get("id")}
            lanes_cfg = cfg.get("lanes") if isinstance(cfg.get("lanes"), Mapping) else {}
            matches = [
                str(name)
                for name, p in profiles.items()
                if isinstance(p, Mapping)
                and {
                    str(lid)
                    for lid in (p.get("lanes") or ())
                    if isinstance(lanes_cfg.get(lid), Mapping) and lanes_cfg[lid].get("merge_authority")
                }
                == gate_ids
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise UpgradeError(
                    f"ambiguous active profile ({', '.join(sorted(matches))}); pass --profile <name>",
                    config_valid=True,
                )
    raise UpgradeError(
        f"cannot infer active profile ({', '.join(sorted(map(str, profiles)))}); pass --profile <name>",
        config_valid=True,
    )


def _zero_workflow_config(
    repo_root: Path,
    config: str | None,
    profile: str | None,
    *,
    keep_local_cli_audits: bool = False,
) -> tuple[str, Mapping[str, Any] | None, str | None, bool, tuple[str, ...]]:
    from . import agent_rules as cm_agent_rules
    from . import policy_spec

    policy = _validate_managed_path(repo_root, policy_spec.POLICY_SPEC_PATH)
    has_policy = policy.exists()
    if has_policy:
        try:
            spec = policy_spec.load_policy_spec(policy)
        except policy_spec.PolicySpecError as exc:
            raise UpgradeError(str(exc)) from exc
        if spec.gate_publisher != "cloud_app":
            raise UpgradeError(
                f"{policy_spec.POLICY_SPEC_PATH} has gate_publisher: {spec.gate_publisher}, expected cloud_app"
            )
    if config is not None:
        legacy, source = _resolve_config_path(repo_root, config, allow_custom=True)
    else:
        legacy = _validate_managed_path(repo_root, "code-mower.yml")
        source = policy_spec.POLICY_SPEC_PATH if has_policy else "code-mower.yml"
        if not legacy.exists():
            if has_policy:
                return source, None, None, False, ()
            raise UpgradeError(
                f"missing {policy_spec.POLICY_SPEC_PATH} or code-mower.yml with gate.publisher: cloud_app"
            )
    if not legacy.is_file():
        raise UpgradeError(f"expected a regular config file: {legacy}")
    try:
        cfg = cm_config.load_config(legacy)
        if issues := cm_config.validate_config(cfg):
            raise UpgradeError(f"invalid config:\n{cm_config._format_issues(issues)}")
        if config is not None or not has_policy or "publisher" in (cfg.get("gate") or {}):
            if cm_config.gate_publisher_from_config(cfg) != "cloud_app":
                raise UpgradeError(f"{legacy.name} requires gate.publisher: cloud_app for --to-zero-workflow")
    except (cm_config.ConfigError, ValueError, TypeError) as exc:
        raise UpgradeError(f"invalid config: {_sanitize_error_message(str(exc))}") from exc
    lanes = cfg["lanes"]
    try:
        profile_id = _resolve_profile(repo_root, cfg, profile)
    except UpgradeError as exc:
        if profile is not None or not str(exc).startswith(("cannot infer active profile", "ambiguous active profile")):
            raise
        profile_id = None
        active = [name for name, lane in lanes.items() if lane.get("enabled_by_default") is not False]
    else:
        active = list(cfg["profiles"][profile_id]["lanes"])
    if profile is None:
        for rel in cm_agent_rules.GATE_WORKFLOW_RELPATHS:
            gate = repo_root / rel
            if gate.is_symlink() or not gate.is_file():
                continue
            text = _read_utf8(_validate_managed_path(repo_root, rel), rel)
            for name in _extract_workflow_env_scalars(text, "CODE_MOWER_PROFILE", include_expressions=True):
                if name not in cfg["profiles"]:
                    raise UpgradeError(
                        f"existing gate workflow references unknown profile {name!r}", config_valid=True
                    )
            if profile_id is None:
                _, parsed = _extract_workflow_env_json(text, "CODE_MOWER_GATE_LANES_JSON")
                if isinstance(parsed, list):
                    active.extend(str(item["id"]) for item in parsed if isinstance(item, Mapping) and item.get("id"))
    active_local_cli = [name for name in active if lanes.get(name, {}).get("driver") == "local_cli"]
    if not keep_local_cli_audits and active_local_cli:
        raise UpgradeError(
            f"--to-zero-workflow cannot remove workflows needed by active local_cli lane {active_local_cli[0]}"
        )
    return source or str(legacy), cfg, profile_id, bool(active_local_cli), tuple(dict.fromkeys(active))


def _zero_workflow_thin_caller(canonical: str, wf_text: str) -> bool:
    from . import agent_rules as cm_agent_rules

    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return False
    try:
        doc = _safe_load_yaml(yaml_mod, wf_text)
        jobs = doc.get("jobs") if isinstance(doc, Mapping) else None
        if not isinstance(jobs, Mapping) or len(jobs) != 1:
            return False
        job = next(iter(jobs.values()))
        if not isinstance(job, Mapping) or "steps" in job or not isinstance(job.get("uses"), str):
            return False
        if canonical == "code-mower-pr-ops.yml" and job["uses"].startswith(f"{THIN_REUSABLE_PR_OPS_WORKFLOW}@"):
            return True
        return cm_agent_rules.detect_thin_gate_caller(wf_text) is not None
    except (yaml_mod.YAMLError, ValueError):
        return False


def _is_legacy_code_mower_workflow(canonical: str, wf_text: str) -> bool:
    """Return True only when an obsolete-named workflow is a recognizable legacy Code Mower workflow."""
    from . import agent_rules as cm_agent_rules

    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return False
    try:
        doc = _safe_load_yaml(yaml_mod, wf_text)
    except yaml_mod.YAMLError:
        return False
    if not isinstance(doc, Mapping):
        return False
    jobs = doc.get("jobs")
    if not isinstance(jobs, Mapping) or not jobs:
        return False
    # If the file delegates to a reusable Code Mower caller, require exact single-job caller structure.
    uses_vals = [
        str(j.get("uses") or "").strip()
        for j in jobs.values()
        if isinstance(j, Mapping) and isinstance(j.get("uses"), str)
    ]
    if any(
        u.startswith(f"{THIN_REUSABLE_PR_OPS_WORKFLOW}@")
        or u.startswith(f"{cm_agent_rules.REUSABLE_GATE_WORKFLOW}@")
        for u in uses_vals
    ):
        return _zero_workflow_thin_caller(canonical, wf_text)
    if canonical in {"code-mower.yml", "code-mower-pr-ops.yml"}:
        return False
    return any(marker in wf_text for marker in CODE_MOWER_WORKFLOW_MARKERS)


def _wf_runs_text(wf_text: str) -> list[str]:
    yaml_mod = _load_yaml_module()
    if yaml_mod is None:
        return []
    try:
        doc = _safe_load_yaml(yaml_mod, wf_text)
    except yaml_mod.YAMLError:
        return []
    runs: list[str] = []
    jobs = doc.get("jobs") if isinstance(doc, Mapping) else None
    if isinstance(jobs, Mapping):
        for job in jobs.values():
            if not isinstance(job, Mapping) or not isinstance(job.get("steps"), list):
                continue
            for step in job["steps"]:
                if isinstance(step, Mapping) and isinstance(step.get("run"), str):
                    runs.append(step["run"])
    return runs


def _workflow_dispatched_gate_filenames(wf_text: str) -> list[str]:
    found: list[str] = []
    for run_text in _wf_runs_text(wf_text):
        for match in _GH_WORKFLOW_RUN_RE.finditer(run_text):
            raw = (match.group(1) or match.group(2) or match.group(3) or "").strip()
            lower = raw.lower()
            if lower.startswith("./"):
                raw, lower = raw[2:], lower[2:]
            if lower.startswith(".github/workflows/"):
                raw, lower = raw[len(".github/workflows/"):], lower[len(".github/workflows/"):]
            if lower in {"code-mower-gate.yml", "code-mower-gate.yaml"} and raw not in found:
                found.append(raw)
    return found


def _local_audit_request_covers_active_lanes(
    req_text: str,
    loaded_cfg: Mapping[str, Any] | None,
    active_lanes: Sequence[str],
) -> bool:
    yaml_mod = _load_yaml_module()
    if yaml_mod is None or not isinstance(loaded_cfg, Mapping):
        return False
    try:
        doc = _safe_load_yaml(yaml_mod, req_text)
    except yaml_mod.YAMLError:
        return False
    if not isinstance(doc, Mapping):
        return False
    on_val = doc.get("on") if "on" in doc else doc.get(True)
    prt = on_val.get("pull_request_target") if isinstance(on_val, Mapping) else None
    types = prt.get("types") if isinstance(prt, Mapping) else None
    if not isinstance(types, list) or "labeled" not in {str(t).strip().lower() for t in types}:
        return False
    lanes_cfg = loaded_cfg.get("lanes") if isinstance(loaded_cfg.get("lanes"), Mapping) else {}
    expected_pairs: dict[str, str] = {}
    for lid in active_lanes:
        lane = lanes_cfg.get(lid)
        if not isinstance(lane, Mapping) or lane.get("driver") != "local_cli":
            continue
        labels = lane.get("labels") if isinstance(lane.get("labels"), Mapping) else {}
        needs_label = str(labels.get("needs") or "").strip()
        target_lane = str(lane.get("trailer_lane") or lane.get("provider") or lid).strip().lower()
        if needs_label and target_lane:
            expected_pairs[needs_label] = target_lane
    if not expected_pairs:
        return True
    for needs_label, target_lane in expected_pairs.items():
        if f'"{needs_label}"' not in req_text and f'\\"{needs_label}\\"' not in req_text:
            return False
        escaped_pair = f'\\"{needs_label}\\":\\"{target_lane}\\"'
        plain_pair = f'"{needs_label}":"{target_lane}"'
        spaced_pair = f'"{needs_label}": "{target_lane}"'
        if escaped_pair not in req_text and plain_pair not in req_text and spaced_pair not in req_text:
            return False
    return True


def _run_zero_workflow_upgrade(
    repo_root: Path,
    mode: str,
    config: str | None,
    profile: str | None,
    *,
    keep_local_cli_audits: bool = False,
) -> tuple[dict[str, Any], int]:
    from .onboarding_v2 import ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS, ZERO_WORKFLOW_OBSOLETE_WORKFLOWS

    directory = repo_root / ".github/workflows"
    if directory.parent.is_symlink() or directory.is_symlink():
        raise UpgradeError("refusing symlink at .github or .github/workflows")
    source, loaded_cfg, _profile_id, has_active_local_cli, active_lanes = _zero_workflow_config(
        repo_root, config, profile, keep_local_cli_audits=keep_local_cli_audits
    )

    def retention_reason(canonical: str, raw: bytes) -> str | None:
        try:
            wf_text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "non-UTF-8 workflow; retained for manual review"
        if _zero_workflow_thin_caller(canonical, wf_text):
            return None
        if _is_legacy_code_mower_workflow(canonical, wf_text):
            return None
        return "customized or non-Code-Mower workflow; retained for manual review"

    removals: dict[str, bytes] = {}
    retained: list[str] = []
    warnings: list[str] = []
    files: list[dict[str, Any]] = []
    obsolete_names = set(ZERO_WORKFLOW_OBSOLETE_WORKFLOWS) | {"code-mower.yml"}
    if keep_local_cli_audits:
        obsolete_names -= set(ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS)
    workflow_entries = [
        entry
        for entry in (sorted(directory.iterdir()) if directory.is_dir() else ())
        if entry.suffix.lower() in {".yml", ".yaml"}
    ]
    regular_canonicals = {
        f"{entry.stem.lower()}.yml"
        for entry in workflow_entries
        if not entry.is_symlink() and entry.is_file()
    }
    needs_local_dispatcher = keep_local_cli_audits and (
        has_active_local_cli or "local-cli-audit.yml" in regular_canonicals
    )
    local_audit_request_covers_all = False
    if needs_local_dispatcher:
        for entry in workflow_entries:
            if entry.is_symlink() or not entry.is_file() or f"{entry.stem.lower()}.yml" != "local-audit-request.yml":
                continue
            rel = entry.relative_to(repo_root).as_posix()
            try:
                req_text = _validate_managed_path(repo_root, rel).read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue
            if _local_audit_request_covers_active_lanes(req_text, loaded_cfg, active_lanes):
                local_audit_request_covers_all = True
                break
    kept_local_audit_texts: list[tuple[str, str]] = []
    remaining_regular_names: set[str] = set()
    for entry in workflow_entries:
        path = entry.relative_to(repo_root).as_posix()
        canonical = f"{entry.stem.lower()}.yml"
        warn = False
        if keep_local_cli_audits and canonical in ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS:
            if entry.is_symlink() or not entry.is_file():
                reason = "symlink or non-regular workflow"
                warn = True
            else:
                remaining_regular_names.add(entry.name)
                reason = "retained self-hosted local_cli audit workflow (--keep-local-cli-audits)"
                if canonical == "local-cli-audit.yml":
                    try:
                        kept_local_audit_texts.append(
                            (path, _validate_managed_path(repo_root, path).read_bytes().decode("utf-8"))
                        )
                    except UnicodeDecodeError:
                        reason = "non-UTF-8 workflow; retained for manual review"
                        warn = True
        elif needs_local_dispatcher and not local_audit_request_covers_all and canonical == "code-mower-pr-ops.yml":
            if entry.is_symlink() or not entry.is_file():
                reason = "symlink or non-regular workflow"
            else:
                remaining_regular_names.add(entry.name)
                reason = (
                    "retained local_cli audit dispatcher because local-audit-request.yml is absent or "
                    "does not cover all active local_cli lanes; update or restore local-audit-request.yml before removing"
                )
            warn = True
        elif canonical not in obsolete_names:
            if not entry.is_symlink() and entry.is_file():
                remaining_regular_names.add(entry.name)
            reason = "unrelated workflow"
        elif entry.is_symlink() or not entry.is_file():
            reason = "symlink or non-regular workflow"
            warn = True
        else:
            raw = _validate_managed_path(repo_root, path).read_bytes()
            reason = retention_reason(canonical, raw)
            if reason is None:
                removals[path] = hashlib.sha256(raw).digest()
                files.append(
                    {
                        "path": path,
                        "status": "remove",
                        "added_lines": 0,
                        "removed_lines": len(raw.splitlines()),
                        "reason": "obsolete control-plane workflow superseded by cloud_app zero-workflow",
                    }
                )
                continue
            remaining_regular_names.add(entry.name)
            warn = True
        if warn:
            warnings.append(f"{path}: {reason}")
        retained.append(path)
        files.append({"path": path, "status": "retained", "reason": reason, "added_lines": 0, "removed_lines": 0})
    for path, wf_text in kept_local_audit_texts:
        missing_gates = [
            name for name in _workflow_dispatched_gate_filenames(wf_text) if name not in remaining_regular_names
        ]
        if missing_gates:
            warnings.append(
                f"{path}: dispatches deleted or missing {', '.join(missing_gates)} on audit failure (recompute_gate); "
                "remove recompute_gate for cloud_app zero-workflow"
            )
    if mode == "apply":
        def checked_removal(path: str) -> Path:
            target = _validate_managed_path(repo_root, path)
            if (
                target.is_symlink()
                or not target.is_file()
                or hashlib.sha256(target.read_bytes()).digest() != removals[path]
            ):
                raise UpgradeError(f"refusing to delete {path}: file changed after planning", config_valid=True)
            return target

        for path in removals:
            checked_removal(path)
        for path in removals:
            checked_removal(path).unlink()
    drift = mode == "check" and bool(removals)
    return {
        "schema": UPGRADE_REPORT_SCHEMA,
        "mode": mode,
        "to_zero_workflow": True,
        "keep_local_cli_audits": keep_local_cli_audits,
        "status": "drift" if drift else "ok",
        "repo_root": str(repo_root),
        "config_source": source,
        "gate_publisher": "cloud_app",
        "files_removed": list(removals),
        "files_retained": retained,
        "warnings": warnings,
        "files": files,
        "summary": {
            "removed": len(removals),
            "retained": len(retained),
            "workflows_before": len(files),
            "workflows_after": len(retained),
        },
        "validation": {"config_valid": True, "actionlint": "skipped"},
    }, (EXIT_DRIFT if drift else EXIT_OK)


def _run_pin_only_upgrade(
    *,
    repo_root: Path,
    mode: str,
    pin: str | None,
    force: bool = False,
) -> tuple[dict[str, Any], int]:
    from . import agent_rules as cm_agent_rules

    if not pin:
        raise UpgradeError("--pin-only requires --pin <tag-or-sha>")
    pin_ref = _validate_pin_ref(pin)
    planned_files: list[dict[str, Any]] = []
    writes: list[tuple[str, Path, str, int]] = []
    pin_rel = cm_migration.STANDALONE_PIN_RELATIVE_PATH
    pin_path = _validate_managed_path(repo_root, pin_rel)
    if pin_path.is_file():
        old_text = _read_utf8(pin_path, pin_rel)
        new_text = _update_standalone_pin_ref_in_place(old_text, pin_ref)
        if new_text != old_text:
            planned_files.append({"path": pin_rel, "status": "update", "added_lines": 1, "removed_lines": 1})
            writes.append((pin_rel, pin_path, new_text, stat.S_IMODE(pin_path.stat().st_mode) or 0o644))
        else:
            planned_files.append({"path": pin_rel, "status": "unchanged", "added_lines": 0, "removed_lines": 0})
    rules_rel = cm_agent_rules.AGENT_RULES_PATH
    rules_path = _validate_managed_path(repo_root, rules_rel)
    if rules_path.is_file() or force:
        expected_rules = cm_agent_rules.render_agent_rules_markdown()
        if not rules_path.is_file():
            planned_files.append(
                {
                    "path": rules_rel,
                    "status": "create",
                    "added_lines": len(expected_rules.splitlines()),
                    "removed_lines": 0,
                }
            )
            writes.append((rules_rel, rules_path, expected_rules, 0o644))
        else:
            existing_rules = _read_utf8(rules_path, rules_rel)
            if existing_rules == expected_rules:
                planned_files.append({"path": rules_rel, "status": "unchanged", "added_lines": 0, "removed_lines": 0})
            elif force:
                planned_files.append(
                    {
                        "path": rules_rel,
                        "status": "update",
                        "added_lines": len(expected_rules.splitlines()),
                        "removed_lines": len(existing_rules.splitlines()),
                    }
                )
                writes.append((rules_rel, rules_path, expected_rules, 0o644))
            else:
                planned_files.append(
                    {
                        "path": rules_rel,
                        "status": "preserved",
                        "added_lines": 0,
                        "removed_lines": 0,
                        "reason": "locally customized; pass --force to overwrite",
                    }
                )
    if mode == "apply":
        for _, target_path, content, file_mode in writes:
            _atomic_write(target_path, content, mode=file_mode)
    counts = {
        "created": sum(1 for f in planned_files if f["status"] == "create"),
        "updated": sum(1 for f in planned_files if f["status"] == "update"),
        "unchanged": sum(1 for f in planned_files if f["status"] == "unchanged"),
        "preserved": sum(1 for f in planned_files if f["status"] == "preserved"),
    }
    has_changes = bool(writes)
    return {
        "schema": UPGRADE_REPORT_SCHEMA,
        "mode": mode,
        "pin_only": True,
        "scope_note": PIN_ONLY_SCOPE_NOTE,
        "status": "drift" if (mode == "check" and has_changes) else "ok",
        "repo_root": str(repo_root),
        "profile": None,
        "pin_ref": pin_ref,
        "builders": [],
        "preserved_customizations": [],
        "preserved_overrides": [],
        "obsolete_managed_workflows": [],
        "warnings": [],
        "manual_review": [],
        "summary": counts,
        "files": planned_files,
        "validation": {"config_valid": None, "actionlint": "skipped"},
    }, (EXIT_DRIFT if (mode == "check" and has_changes) else EXIT_OK)


def run_upgrade(
    *,
    repo: str | Path = ".",
    config: str | None = None,
    profile: str | None = None,
    pin: str | None = None,
    dry_run: bool = False,
    check: bool = False,
    apply: bool = False,
    pin_only: bool = False,
    force: bool = False,
    to_zero_workflow: bool = False,
    keep_local_cli_audits: bool = False,
    sync_builder_identity: bool = False,
) -> tuple[dict[str, Any], int]:
    if sum(bool(x) for x in (apply, dry_run, check)) > 1:
        raise UpgradeError("cannot combine --apply, --dry-run, and --check")
    if keep_local_cli_audits and not to_zero_workflow:
        raise UpgradeError("--keep-local-cli-audits is only supported with --to-zero-workflow")
    raw_repo = Path(repo).expanduser()
    if raw_repo.is_symlink() or not raw_repo.is_dir():
        raise UpgradeError(f"invalid or symlinked repo root: {raw_repo}")
    repo_root = raw_repo.resolve()
    if to_zero_workflow:
        conflicts = {
            "--pin-only": pin_only,
            "--force": force,
            "--pin": pin is not None,
            "--sync-builder-identity": sync_builder_identity,
        }
        if bad := [flag for flag, enabled in conflicts.items() if enabled]:
            raise UpgradeError(f"--to-zero-workflow cannot be combined with {', '.join(bad)}")
        mode = "check" if check else "apply" if apply else "dry-run"
        return _run_zero_workflow_upgrade(
            repo_root, mode, config, profile, keep_local_cli_audits=keep_local_cli_audits
        )
    mode = "check" if check else ("dry-run" if dry_run else "apply")
    if pin_only:
        if sync_builder_identity:
            raise UpgradeError("--pin-only cannot be combined with --sync-builder-identity")
        return _run_pin_only_upgrade(repo_root=repo_root, mode=mode, pin=pin, force=force)
    if force:
        raise UpgradeError("--force is only supported with --pin-only")
    if sync_builder_identity:
        cfg_path, cfg_rel = _resolve_config_path(repo_root, config)
        raw_cfg = _read_utf8(cfg_path, cfg_rel or "code-mower.yml")
        synced, changed = sync_antigravity_builder_identity(raw_cfg)
        if changed and mode == "apply":
            _atomic_write(cfg_path, synced, mode=stat.S_IMODE(cfg_path.stat().st_mode) or 0o644)
        status = "update" if changed else "unchanged"
        files = [{"path": cfg_rel or "code-mower.yml", "status": status, "added_lines": 0, "removed_lines": 0}]
        return {
            "schema": UPGRADE_REPORT_SCHEMA,
            "mode": mode,
            "status": "drift" if (mode == "check" and changed) else "ok",
            "repo_root": str(repo_root),
            "profile": profile,
            "pin_ref": pin,
            "builders": [],
            "preserved_customizations": [],
            "preserved_overrides": [],
            "obsolete_managed_workflows": [],
            "warnings": [],
            "summary": {"created": 0, "updated": int(changed), "unchanged": int(not changed), "preserved": 0},
            "files": files,
            "validation": {"config_valid": True, "actionlint": "skipped"},
        }, (EXIT_DRIFT if (mode == "check" and changed) else EXIT_OK)
    from . import policy_spec

    policy = _validate_managed_path(repo_root, policy_spec.POLICY_SPEC_PATH)
    if policy.exists():
        return _run_zero_workflow_upgrade(
            repo_root,
            "check" if check else ("apply" if apply else "dry-run"),
            config,
            profile,
            keep_local_cli_audits=False,
        )
    raise UpgradeError(
        "legacy workflow-template upgrade has been removed in v3; "
        "initialize zero-workflow policy with `code-mower init --apply` and prune obsolete workflows "
        "with `code-mower upgrade --to-zero-workflow [--apply]`"
    )


def render_upgrade_text(report: Mapping[str, Any]) -> str:
    s, v = report["summary"], report["validation"]
    if report.get("to_zero_workflow"):
        mode_label = (
            "to-zero-workflow, keep-local-cli-audits"
            if report.get("keep_local_cli_audits")
            else "to-zero-workflow"
        )
        return (
            "\n".join(
                [
                    f"Code Mower upgrade ({report['mode']}, {mode_label})  cloud_app via {report['config_source']}",
                    f"Workflows {s['workflows_before']} -> {s['workflows_after']} ({s['removed']} removed, {s['retained']} retained)",
                    *(f"  {item['status'].upper()} {item['path']}" for item in report["files"]),
                    *(f"  WARNING {warning}" for warning in report["warnings"]),
                ]
            )
            + "\n"
        )
    is_pin_only = bool(report.get("pin_only"))
    changed = [f for f in report["files"] if f["status"] in {"create", "update", "chmod", "remove"}]
    preserved_files = [f for f in report["files"] if f["status"] == "preserved" and f.get("reason")]
    warnings = report.get("warnings") or []
    next_line = (
        "review `git diff` and open a single repo-level PR with these upgraded files."
        if changed and report["mode"] == "apply"
        else (
            "rerun with --apply to apply changes."
            if changed
            else "repository is already up to date; no changes needed."
        )
    )
    repo_scope = "mode: pin-only" if is_pin_only else f"profile: {report.get('profile')}"
    config_state = "not-required" if is_pin_only else ("valid" if v["config_valid"] else "invalid")
    summary_line = (
        f"Summary: {s['created']} created, {s['updated']} updated, "
        f"{s['unchanged']} unchanged, {s['preserved']} preserved"
    )
    return (
        "\n".join(
            [
                f"Code Mower upgrade ({report['mode']}{', pin-only' if is_pin_only else ''})",
                f"Repo: {report['repo_root']} ({repo_scope})",
                f"Pin ref: {report.get('pin_ref') or 'none'}",
                f"Validation: config={config_state}, actionlint={v['actionlint']}",
                *([f"Note: {report['scope_note']}"] if report.get("scope_note") else []),
                summary_line,
                *(f"  {f['status'].upper()} {f['path']} (+{f['added_lines']}/-{f['removed_lines']})" for f in changed),
                *(f"  PRESERVED {f['path']} ({f['reason']})" for f in preserved_files),
                *([f"Warnings ({len(warnings)}):", *(f"  WARNING {w}" for w in warnings)] if warnings else []),
                f"Next: {next_line}",
            ]
        )
        + "\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="code-mower upgrade",
        description="Migrate legacy repositories to Code Mower zero-workflow (.code-mower/policy.yml).",
    )
    p.add_argument("--repo", default=None, help="Target repo root")
    p.add_argument("--config", default=None, help="Path to code-mower.yml")
    p.add_argument("--profile", default=None, help="Config profile to evaluate")
    p.add_argument("--pin", default=None, help="Standalone version tag or commit SHA (for --pin-only)")
    mg = p.add_mutually_exclusive_group()
    mg.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    mg.add_argument("--check", action="store_true", help="Exit 1 on drift without modifying disk")
    mg.add_argument("--apply", action="store_true", help="Apply planned changes to disk")
    p.add_argument(
        "--to-zero-workflow",
        action="store_true",
        help="Preview obsolete cloud_app workflow removals, or delete them with --apply",
    )
    p.add_argument(
        "--keep-local-cli-audits",
        action="store_true",
        help="With --to-zero-workflow, retain self-hosted local_cli audit workflows (local-cli-audit.yml, local-audit-request.yml, local-audit-publication.yml)",
    )
    p.add_argument(
        "--pin-only",
        action="store_true",
        help="Update only tools/code_mower_standalone_pin.env (when present) and .code-mower/AGENT_RULES.md.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite locally customized .code-mower/AGENT_RULES.md during --pin-only upgrades",
    )
    p.add_argument(
        "--sync-builder-identity",
        action="store_true",
        help="Safely add missing antigravity entries to code-mower.yml builder_identity",
    )
    for flgs, kw in (
        (("--fleet",), {"action": "store_true", "help": "Orchestrate a fleet upgrade (Cloud Gate verify, local CLI, drained remote SSH worker, fleet doctor)"}),
        (("--version", "--target-version"), {"dest": "version", "default": None, "help": "Target release version for --fleet (default: latest PyPI)"}),
        (("--fleet-config",), {"type": Path, "default": None, "help": "Path to fleet.json for --fleet"}),
        (("--cloud-gate-url",), {"default": None, "help": "Cloud Gate URL for --fleet"}),
        (("--cloud-gate-timeout",), {"type": float, "default": None, "help": "Seconds to wait for Cloud Gate /readyz convergence (--fleet)"}),
        (("--worker-host",), {"default": None, "help": "Remote SSH host (or user@host) running the audit worker for --fleet"}),
        (("--worker-id",), {"default": None, "help": "Drain target for --fleet (must be '*' when upgrading workers)"}),
        (("--drain-timeout",), {"type": float, "default": None, "help": "Seconds to wait for in-flight worker jobs to drain (--fleet)"}),
        (("--settle-timeout",), {"type": float, "default": None, "help": "Seconds to wait for upgraded worker heartbeat convergence (--fleet)"}),
        (("--env-file",), {"type": Path, "default": None, "help": "Worker env file containing CODE_MOWER_WORKER_TOKEN (--fleet)"}),
        (("--allow-insecure-localhost",), {"action": "store_true", "help": "Allow http://localhost control-plane URLs for local dev (--fleet)"}),
        (("--skip-local",), {"action": "store_true", "help": "Skip local CLI upgrade (--fleet)"}),
        (("--skip-cloud-gate",), {"action": "store_true", "help": "Skip Cloud Gate /readyz verification (--fleet)"}),
        (("--skip-worker",), {"action": "store_true", "help": "Skip worker drain/upgrade (--fleet)"}),
        (("--skip-doctor",), {"action": "store_true", "help": "Skip post-upgrade fleet doctor (--fleet)"}),
        (("--skip-smoke",), {"action": "store_true", "help": "Skip worker provider smoke in post-upgrade fleet doctor (--fleet)"}),
    ):
        p.add_argument(*flgs, **kw)
    p.add_argument("--json", action="store_true", help="Emit JSON report")
    args = p.parse_args(argv)
    fleet_only_used = any((
        args.version is not None, args.fleet_config is not None, args.cloud_gate_url is not None,
        args.worker_host is not None, args.worker_id is not None, args.env_file is not None,
        args.allow_insecure_localhost, args.skip_local, args.skip_cloud_gate, args.skip_worker,
        args.skip_doctor, args.skip_smoke, args.cloud_gate_timeout is not None,
        args.drain_timeout is not None, args.settle_timeout is not None,
    ))
    if args.fleet:
        bad_single = [f for f, u in (("--repo", args.repo is not None), ("--config", args.config is not None), ("--profile", args.profile is not None), ("--pin", args.pin is not None), ("--check", args.check), ("--to-zero-workflow", args.to_zero_workflow), ("--keep-local-cli-audits", args.keep_local_cli_audits), ("--pin-only", args.pin_only), ("--force", args.force), ("--sync-builder-identity", args.sync_builder_identity)) if u]
        if bad_single:
            msg = f"--fleet cannot be combined with single-repo flag(s): {', '.join(bad_single)}"
            print(json.dumps({"schema_version": "code_mower.upgrade_fleet.v1", "mode": "apply" if args.apply else "dry-run", "ok": False, "status": "error", "error": msg}, indent=2, sort_keys=True) if args.json else f"error: {msg}", file=sys.stdout if args.json else sys.stderr)
            return EXIT_ERROR
        from . import upgrade_fleet
        return upgrade_fleet.main_fleet_upgrade(args)
    if fleet_only_used:
        msg = "fleet-only upgrade flags require --fleet"
        print(json.dumps({"schema": UPGRADE_REPORT_SCHEMA, "mode": "error", "status": "error", "error": msg}, indent=2, sort_keys=True) if args.json else f"error: {msg}", file=sys.stdout if args.json else sys.stderr)
        return EXIT_ERROR
    mode = "check" if args.check else ("apply" if args.apply else ("dry-run" if (args.dry_run or args.to_zero_workflow) else "apply"))
    try:
        report, code = run_upgrade(
            repo=(args.repo if args.repo is not None else "."),
            config=args.config,
            profile=args.profile,
            pin=args.pin,
            dry_run=args.dry_run,
            check=args.check,
            apply=args.apply,
            pin_only=args.pin_only,
            force=args.force,
            to_zero_workflow=args.to_zero_workflow,
            keep_local_cli_audits=args.keep_local_cli_audits,
            sync_builder_identity=args.sync_builder_identity,
        )
    except (UpgradeError, OSError) as exc:
        cfg_ok, lint_st = (exc.config_valid, exc.actionlint) if isinstance(exc, UpgradeError) else (False, "skipped")
        if args.json:
            print(
                json.dumps(
                    {
                        "schema": UPGRADE_REPORT_SCHEMA,
                        "mode": mode,
                        "status": "error",
                        "error": str(exc),
                        "validation": {"config_valid": cfg_ok, "actionlint": lint_st},
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(
        json.dumps(report, indent=2, sort_keys=True) if args.json else render_upgrade_text(report),
        end="\n" if args.json else "",
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
