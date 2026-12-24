"""Effort-tiered audit classification (`low` / `medium` / `high`) for Code Mower."""
from __future__ import annotations

import os
import re
import subprocess
import threading
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

if __package__ in {None, "", "tools"}:
    import policy_profiles  # type: ignore
else:
    from . import policy_profiles

EFFORT_TIERS: tuple[str, ...] = ("low", "medium", "high")
EFFORT_POLICY_VALUES: tuple[str, ...] = ("auto", "low", "medium", "high")
HIGH_RISK_PATH_PATTERNS: tuple[str, ...] = (
    "auth/", "security/", "migrations/", ".github/workflows/",
    ".code-mower/", "code-mower.yml", "CODEOWNERS", "gate/", "src/code_mower/", "tools/",
)
_JS_TEST_EXTS: tuple[str, ...] = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_TEST_CODE_EXTS: tuple[str, ...] = (".py", ".go", ".rs", *_JS_TEST_EXTS)
_REGULAR_MODES = frozenset({"100644", "100755"})
_GIT_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_MAX_RAW_DIFF_BYTES = 2 * 1024 * 1024


def _import_config() -> Any:
    if __package__ in {None, "", "tools"}:
        try: import config as cm_config  # type: ignore  # noqa: E701
        except ImportError: import code_mower_config as cm_config  # type: ignore  # noqa: E701
        return cm_config
    from . import config as cm_config
    return cm_config


def parse_audit_effort(raw: Any, *, field_name: str = "effort") -> str | None:
    """Validate optional audit effort setting (`auto`, `low`, `medium`, `high`, or `None`)."""
    if raw is None: return None  # noqa: E701
    if not isinstance(raw, str) or (cleaned := raw.strip().lower()) not in EFFORT_POLICY_VALUES:
        raise ValueError(f"{field_name} must be one of {', '.join(EFFORT_POLICY_VALUES)} or null")
    return cleaned


def is_test_only_path(path: str) -> bool:
    """Return True iff `path` is a safe repo-relative test source file with no hidden segments."""
    if not isinstance(path, str) or not path or path != path.strip() or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path): return False  # noqa: E701
    parts = path.split("/")
    if any(p in {"", ".", ".."} or p.startswith(".") for p in parts): return False  # noqa: E701
    name = parts[-1]
    if len(parts) >= 2 and parts[0] == "tests":
        return any(name.endswith(ext) and len(name) > len(ext) for ext in _TEST_CODE_EXTS)
    if (name.startswith("test_") and name.endswith(".py") and len(name) > 8) or (name.endswith("_test.py") and len(name) > 8): return True  # noqa: E701
    if name.endswith("_test.go") and len(name) > 8: return True  # noqa: E701
    return any(name.endswith(f".{tag}{ext}") and len(name) > len(tag) + len(ext) + 1 for tag in ("test", "spec") for ext in _JS_TEST_EXTS)


def _extract_rule_patterns(path_profile_rules: Sequence[Any] | Mapping[str, str] | None) -> tuple[str, ...]:
    if path_profile_rules is None: return ()  # noqa: E701
    if isinstance(path_profile_rules, Mapping): return tuple(policy_profiles.parse_path_profile_rules(path_profile_rules).keys())  # noqa: E701
    if isinstance(path_profile_rules, (str, bytes, bytearray)) or not isinstance(path_profile_rules, Sequence):
        raise ValueError("path_profile_rules must be a mapping or sequence of path patterns")
    return tuple(policy_profiles._validate_path_pattern(item[0] if isinstance(item, tuple) and len(item) == 2 else item) for item in path_profile_rules)


def classify_diff_effort_tier(raw_git_diff_z: bytes, *, protected_paths: Sequence[str] = (), path_profile_rules: Sequence[Any] | Mapping[str, str] | None = ()) -> str:
    """Fail-closed effort tier classifier (`low` / `medium` / `high`) over `git diff --no-renames --raw -z`."""
    if not isinstance(raw_git_diff_z, (bytes, bytearray)) or not raw_git_diff_z or not raw_git_diff_z.endswith(b"\x00"): return "high"  # noqa: E701
    tokens = bytes(raw_git_diff_z[:-1]).split(b"\x00")
    if not tokens or len(tokens) % 2 != 0: return "high"  # noqa: E701
    entries, seen_cf, oid_len = [], set(), None
    for idx in range(0, len(tokens), 2):
        try: meta, rel_path = tokens[idx].decode("utf-8"), tokens[idx + 1].decode("utf-8")  # noqa: E701
        except UnicodeDecodeError: return "high"  # noqa: E701
        if not meta.startswith(":") or len(parts := meta[1:].split()) != 5: return "high"  # noqa: E701
        old_mode, new_mode, old_oid, new_oid, status = parts
        if not (_GIT_OID_RE.fullmatch(old_oid) and _GIT_OID_RE.fullmatch(new_oid)) or len(old_oid) != len(new_oid): return "high"  # noqa: E701
        if oid_len is None: oid_len = len(old_oid)  # noqa: E701
        elif len(old_oid) != oid_len: return "high"  # noqa: E701
        z1, z2 = set(old_oid) == {"0"}, set(new_oid) == {"0"}
        valid_regular = (status == "A" and old_mode == "000000" and new_mode in _REGULAR_MODES and z1 and not z2) or (status == "M" and old_mode in _REGULAR_MODES and new_mode in _REGULAR_MODES and not z1 and not z2 and (old_mode != new_mode or old_oid != new_oid)) or (status == "D" and old_mode in _REGULAR_MODES and new_mode == "000000" and not z1 and z2)
        norm_path = policy_profiles._normalize_changed_path(rel_path) if valid_regular else None
        if norm_path is None or (cf := norm_path.casefold()) in seen_cf: return "high"  # noqa: E701
        seen_cf.add(cf); entries.append((norm_path, status, old_mode, new_mode))  # noqa: E702
    if not entries: return "high"  # noqa: E701
    cm_config, paths = _import_config(), [path for path, _, _, _ in entries]
    try:
        if isinstance(protected_paths, (str, bytes, bytearray)) or not isinstance(protected_paths, Iterable): return "high"  # noqa: E701
        if cm_config.matched_protected_paths(paths, tuple(dict.fromkeys((*cm_config.DEFAULT_PROTECTED_PATHS, *protected_paths)))): return "high"  # noqa: E701
        extra_patterns = _extract_rule_patterns(path_profile_rules)
    except (TypeError, ValueError):
        return "high"
    high_risk = (*HIGH_RISK_PATH_PATTERNS, *policy_profiles.DEFAULT_CRITICAL_REGULATED_PATH_PROFILES, *extra_patterns)
    if any(policy_profiles._pattern_matches_path(pat, p) for p in paths for pat in high_risk): return "high"  # noqa: E701
    all_low = True
    for path, status, old_mode, new_mode in entries:
        is_low_path = cm_config.is_docs_only_path(path) or is_test_only_path(path)
        if not is_low_path and (status == "D" or (status == "M" and old_mode != new_mode)): return "high"  # noqa: E701
        if not (is_low_path and ((status == "A" and old_mode == "000000" and new_mode == "100644") or (status == "M" and old_mode == "100644" and new_mode == "100644"))):
            all_low = False
    return "low" if all_low else "medium"


def _read_bounded_git_bytes(repo_root: Path | str, args: Sequence[str], *, env: Mapping[str, str], max_bytes: int | None = None, timeout: float = 30.0) -> bytes | None:
    limit = _MAX_RAW_DIFF_BYTES if max_bytes is None else max_bytes
    proc = subprocess.Popen(["git", "-C", str(repo_root), *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=env)
    buf, failed = bytearray(), [False]
    def _drain() -> None:
        assert proc.stdout is not None
        try:
            while chunk := proc.stdout.read(min(65536, limit - len(buf) + 1)):
                buf.extend(chunk)
                if len(buf) > limit:
                    failed[0] = True
                    with suppress(OSError): proc.kill()  # noqa: E701
                    break
        except OSError:
            failed[0] = True
            with suppress(OSError): proc.kill()  # noqa: E701
        finally:
            with suppress(OSError): proc.stdout.close()  # noqa: E701
    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try: rc = proc.wait(timeout=timeout)  # noqa: E701
    except subprocess.TimeoutExpired: return None  # noqa: E701
    finally:
        if proc.poll() is None:
            with suppress(OSError, subprocess.SubprocessError): proc.kill(); proc.wait(timeout=5)  # noqa: E701, E702
        reader.join(timeout=2)
    return bytes(buf) if (rc == 0 and not failed[0] and not reader.is_alive()) else None


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_NO_REPLACE_OBJECTS": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"})
    return env


def _default_git_text(repo_root: Path, args: Sequence[str]) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False, timeout=30, stdin=subprocess.DEVNULL, env=_clean_git_env())
    if proc.returncode != 0:
        raise ValueError("git command failed")
    return proc.stdout


def _resolve_unambiguous_commit(repo_root: Path | str, ref: str, *, env: Mapping[str, str]) -> str | None:
    if not isinstance(ref, str) or not (clean := ref.strip()) or clean != ref or clean.startswith("-"): return None  # noqa: E701
    proc = subprocess.run(["git", "-C", str(repo_root), "--no-replace-objects", "-c", "core.warnAmbiguousRefs=true", "rev-parse", "--verify", "--end-of-options", f"{clean}^{{commit}}"], capture_output=True, text=True, check=False, timeout=30, stdin=subprocess.DEVNULL, env=env)
    sha = str(proc.stdout or "").strip().lower()
    return sha if proc.returncode == 0 and not proc.stderr and _GIT_SHA40_RE.fullmatch(sha) else None


def resolve_effort_for_git_diff(repo_root: Path | str, trusted_ref: str, head_ref: str, run_git: Any = None, *, configured_effort: str | None, protected_paths: Sequence[str] = (), path_profile_rules: Sequence[Any] | Mapping[str, str] | None = ()) -> str | None:
    """Resolve effective effort tier for a git diff, failing closed to `high` on git errors."""
    parsed = parse_audit_effort(configured_effort, field_name="effort")
    if parsed is None or parsed in EFFORT_TIERS: return parsed  # noqa: E701
    env = _clean_git_env()
    try:
        b_sha, h_sha = _resolve_unambiguous_commit(repo_root, trusted_ref, env=env), _resolve_unambiguous_commit(repo_root, head_ref, env=env)
        if b_sha is None or h_sha is None: return "high"  # noqa: E701
        mb_res = subprocess.run(["git", "-C", str(repo_root), "--no-replace-objects", "merge-base", "--all", b_sha, h_sha], capture_output=True, text=True, check=False, timeout=30, stdin=subprocess.DEVNULL, env=env)
        mb_lines = [ln.strip().lower() for ln in str(mb_res.stdout or "").splitlines() if ln.strip()]
        if mb_res.returncode != 0 or len(mb_lines) != 1 or not _GIT_SHA40_RE.fullmatch(mb_lines[0]): return "high"  # noqa: E701
        raw_diff = _read_bounded_git_bytes(repo_root, ["--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none", "--no-renames", "--no-abbrev", "--raw", "-z", mb_lines[0], h_sha, "--"], env=env)
        return classify_diff_effort_tier(raw_diff, protected_paths=protected_paths, path_profile_rules=path_profile_rules) if raw_diff is not None else "high"
    except (OSError, subprocess.SubprocessError, ValueError):
        return "high"


def resolve_trusted_effort_for_git_diff(local_repo: Path | str, trusted_ref: str, head_ref: str, run_git: Any = None, *, path_profile_rules: Mapping[str, str] | None = None) -> str | None:
    """Resolve effective effort tier from trusted base repo config (`None` when unconfigured)."""
    cm_config = _import_config()
    try:
        pinned_base = _resolve_unambiguous_commit(local_repo, trusted_ref, env=_clean_git_env())
        if pinned_base is None: return "high"  # noqa: E701
        safe_git = lambda rp, args: _default_git_text(rp, ["--no-replace-objects", *args])  # noqa: E731
        cfg, _ = cm_config.read_trusted_repo_config(Path(local_repo), pinned_base, safe_git)
        if cfg is None or (configured := cm_config.configured_audit_effort(cfg)) is None: return None  # noqa: E701
        prot, raw_audit = cm_config.protected_paths_from_config(cfg), cfg.get("audit")
        # Mirror config.resolve_docs_only_blocker_severities: honor legacy raw audit.path_profile_rules fail-closed.
        cfg_rules = raw_audit.get("path_profile_rules") if isinstance(raw_audit, Mapping) else None
        merged_rules: dict[str, str] = {}
        if cfg_rules is not None:
            if not isinstance(cfg_rules, Mapping): return "high"  # noqa: E701
            merged_rules.update(policy_profiles.parse_path_profile_rules(cfg_rules))
        if path_profile_rules:
            merged_rules.update(policy_profiles.parse_path_profile_rules(path_profile_rules))
    except Exception:
        return "high"
    return resolve_effort_for_git_diff(local_repo, pinned_base, head_ref, run_git, configured_effort=configured, protected_paths=prot, path_profile_rules=merged_rules or ())
