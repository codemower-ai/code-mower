"""Pinned ACP registry parser, bounded offline cache, lock records, and drift detection."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from types import MappingProxyType
from typing import Any
import uuid

from .errors import AcpError
from .models import VALID_ROLES

ACP_REGISTRY_SCHEMA_VERSION, ACP_LOCK_RECORD_SCHEMA = 1, "code_mower.acpLockRecord.v1"
SUPPORTED_REGISTRY_SCHEMA_VERSIONS: frozenset[int | str] = frozenset({1, "code_mower.acpRegistryIndex.v1"})
DEFAULT_MAX_REGISTRY_BYTES, MAX_REGISTRY_ENTRIES = 1_048_576, 1_000
SUPPORTED_DISTRIBUTION_KINDS, SUPPORTED_TRANSPORTS = frozenset({"binary", "uvx", "npx", "pip"}), frozenset({"acp", "acp_stdio"})
INTEGRITY_PINNED_DIGEST, INTEGRITY_UNVERIFIED_MISSING, QUALIFICATION_UNTESTED = "pinned_digest", "unverified_missing_digest", "untested"
MOVING_VERSION_TAGS = frozenset({"latest", "canary", "nightly", "next", "head", "main", "master", "edge", "rolling", "unpinned", "current", "stable", "tip"})
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish", "ash", "cmd", "powershell", "pwsh"})
_PKG_MANAGERS = frozenset({"npx", "npm", "pnpm", "pnpx", "yarn", "bunx", "uvx", "uv", "pip", "pip3", "pipx"})
_ENV_VAL_OPTS = frozenset({"-u", "-C", "-P", "-a", "--unset", "--chdir", "--argv0"})
_NPX_BOOL_FLAGS = frozenset({"-y", "--yes", "-q", "--quiet", "--no-install", "--no"})
_UVX_BOOL_FLAGS = frozenset({"-q", "--quiet", "--offline", "--no-cache"})
_PIP_BOOL_FLAGS = frozenset({"-q", "--quiet", "--no-deps", "--no-cache-dir"})
_FORBIDDEN_AUTH_KEYS = frozenset({"authority_granted", "review_authority", "merge_authority", "grants_review_authority", "grants_merge_authority", "auto_approve"})
_SLUG_RE, _PLAT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z"), re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
_VER_RE, _WILD_RE = re.compile(r"^(?:[0-9]+!)?[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z"), re.compile(r"(?:^|\.)[xX*](?:\.|[-+]|\Z)")
_NPM_PKG_RE, _PY_PKG_RE = re.compile(r"^(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9][A-Za-z0-9._-]*\Z"), re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?\Z")
_NPM_SEMVER_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?\Z")
_PEP440_RE = re.compile(r"^(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?\Z")
_MOVING_SUF_RE, _SHA256_RE = re.compile(r"(?:^|[._+-])(?:latest|canary|nightly|next|head|main|master)\Z"), re.compile(r"^[0-9a-f]{64}\Z")
_SHELL_META = frozenset(";&|`$<>()")
_SECRET_RE = re.compile(r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\b(?:ghp|gho|ghs|ghu|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|\bxox[baprs]-[A-Za-z0-9-]{10,}|\bBearer\s+[A-Za-z0-9._~+/=-]{16,})")

class AcpRegistryError(AcpError, ValueError):
    """Fail-closed error for ACP registry parsing, cache security, or lock validation."""
    def __init__(self, message: str, *, code: str = "acp_registry_error", detail: dict[str, Any] | None = None) -> None:
        super().__init__(message, code=code, detail=detail)

def _req_max_bytes(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise AcpRegistryError("max_bytes must be a positive integer")
    return v
def _has_bad_char(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in s)
def _req_str(v: Any, label: str, *, max_len: int = 128, pat: re.Pattern[str] | None = None) -> str:
    if not isinstance(v, str) or not v or v != v.strip() or len(v) > max_len or _has_bad_char(v) or _SECRET_RE.search(v) or (pat is not None and not pat.fullmatch(v)):
        raise AcpRegistryError(f"invalid {label}")
    return v
def _req_ver(v: Any, label: str) -> str:
    t = _req_str(v, label, pat=_VER_RE)
    if t.lower() in MOVING_VERSION_TAGS or _WILD_RE.search(t) or _MOVING_SUF_RE.search(t.lower()):
        raise AcpRegistryError(f"{label} must be an explicit pinned version")
    return t
def _opt_sha(v: Any) -> str | None:
    if v is not None and (not isinstance(v, str) or not _SHA256_RE.fullmatch(v)):
        raise AcpRegistryError("sha256 must be a 64-character lowercase hex digest")
    return v
def _req_list(v: Any, label: str) -> tuple[str, ...]:
    if isinstance(v, (str, bytes)) or not isinstance(v, (list, tuple)) or len(v) > 64:
        raise AcpRegistryError(f"{label} must be a list of at most 64 strings")
    return tuple(_req_str(item, f"{label}[]") for item in v)
def _exe_base(arg: str) -> str:
    b = arg.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if b.endswith(ext):
            return b[: -len(ext)]
    return b
def _unwrap_env(args: tuple[str, ...]) -> tuple[str, ...]:
    i = 0
    while i < len(args) and _exe_base(args[i]) == "env":
        i, dd = i + 1, False
        while i < len(args):
            tok = args[i]
            if not dd and (tok.startswith("--split-string") or (tok.startswith("-") and not tok.startswith("--") and "S" in tok[1:])):
                raise AcpRegistryError("argv must not use env split-string wrapper")
            if not dd and (tok == "--" or tok in _ENV_VAL_OPTS or tok.startswith("-") or ("=" in tok and not tok.startswith("="))):
                dd, i = dd or tok == "--", i + (2 if tok in _ENV_VAL_OPTS else 1)
            else:
                break
        if i >= len(args):
            raise AcpRegistryError("argv env wrapper must specify a non-shell executable")
    return args[i:]
def _req_argv(v: Any) -> tuple[str, ...]:
    if isinstance(v, (str, bytes)) or not isinstance(v, (list, tuple)) or not (1 <= len(v) <= 64):
        raise AcpRegistryError("argv must be a non-empty list of strings (never a shell string)")
    args = tuple(v)
    if any(not isinstance(s, str) or not s or "\x00" in s or _has_bad_char(s) or _SECRET_RE.search(s) for s in args):
        raise AcpRegistryError("argv elements must be non-empty printable strings without NUL/control/surrogate/secret data")
    exe = args[0]
    if exe != exe.strip() or any(c.isspace() or c in _SHELL_META for c in exe) or _exe_base(exe) in _SHELLS:
        raise AcpRegistryError("argv[0] must be a single non-shell executable without whitespace or shell syntax")
    cmd = _unwrap_env(args)
    if any(c.isspace() or c in _SHELL_META for c in cmd[0]) or _exe_base(cmd[0]) in _SHELLS:
        raise AcpRegistryError("argv must not wrap a shell executable via env")
    return args
def _is_pinned_pkg(spec: str, expected_ver: str | None, *, npm: bool = False, allow_at: bool = True) -> bool:
    sep = "@" if npm else ("==" if "==" in spec else ("@" if allow_at and "@" in spec else ""))
    if not sep or sep not in spec:
        return False
    pkg, ver = spec.rsplit(sep, 1)
    if not (_NPM_PKG_RE if npm else _PY_PKG_RE).fullmatch(pkg):
        return False
    if not (_NPM_SEMVER_RE if npm else _PEP440_RE).fullmatch(ver):
        return False
    try:
        _req_ver(ver, "package_version")
    except AcpRegistryError:
        return False
    return expected_ver is None or ver == expected_ver
def _val_dist_argv(dist: str, argv: tuple[str, ...], version: str) -> None:
    cmd = _unwrap_env(argv)
    base = _exe_base(cmd[0])
    if dist == "binary":
        if base in _PKG_MANAGERS:
            raise AcpRegistryError("binary distribution argv must not invoke a package-manager launcher")
        if base in {"python", "python3"} or base.startswith("python3."):
            for idx, tok in enumerate(cmd[1:], start=1):
                if tok == "--":
                    break
                if tok == "-m" and idx + 1 < len(cmd) and cmd[idx + 1].split(".", 1)[0].lower() in {"pip", "uv", "pipx"}:
                    raise AcpRegistryError("binary distribution argv must not invoke a package manager via python -m")
                if tok.startswith("-m") and len(tok) > 2 and tok[2:].split(".", 1)[0].lower() in {"pip", "uv", "pipx"}:
                    raise AcpRegistryError("binary distribution argv must not invoke a package manager via python -m")
                if not tok.startswith("-"):
                    break
        return
    if dist == "npx":
        if base != "npx":
            raise AcpRegistryError("npx distribution argv must invoke npx")
        pkgs, i, pos = [], 1, None
        while i < len(cmd):
            t = cmd[i]
            if t in _NPX_BOOL_FLAGS:
                i += 1
            elif t in {"-p", "--package"}:
                if i + 1 >= len(cmd):
                    raise AcpRegistryError("npx -p/--package requires a pinned package spec")
                pkgs.append(cmd[i + 1])
                i += 2
            elif t.startswith("--package="):
                pkgs.append(t.split("=", 1)[1])
                i += 1
            elif t == "--":
                pos = cmd[i + 1] if i + 1 < len(cmd) else None
                break
            elif t.startswith("-") and not t.startswith("--") and len(t) > 1:
                flags, matched_p = t[1:], False
                for j, ch in enumerate(flags):
                    if ch in {"y", "q"}:
                        continue
                    if ch == "p":
                        rest = flags[j + 1 :]
                        if rest:
                            pkgs.append(rest)
                            i += 1
                        else:
                            if i + 1 >= len(cmd):
                                raise AcpRegistryError("npx -p/--package requires a pinned package spec")
                            pkgs.append(cmd[i + 1])
                            i += 2
                        matched_p = True
                        break
                    raise AcpRegistryError(f"unsupported npx flag in argv: -{ch}")
                if not matched_p:
                    i += 1
            elif t.startswith("-"):
                raise AcpRegistryError("unsupported npx option in argv")
            else:
                pos = t
                break
        if pos is None or pos.startswith("-") or any(c.isspace() or c in _SHELL_META for c in pos) or _exe_base(pos) in _SHELLS:
            raise AcpRegistryError("npx argv must specify a valid non-shell launch target")
        if pkgs:
            if not all(_is_pinned_pkg(p, None, npm=True) for p in pkgs) or not any(_is_pinned_pkg(p, version, npm=True) for p in pkgs):
                raise AcpRegistryError("npx -p/--package specs must be pinned and match entry version")
        elif not _is_pinned_pkg(pos, version, npm=True):
            raise AcpRegistryError("npx argv package spec must be explicitly pinned to entry version")
    elif dist == "uvx":
        if base == "uvx":
            i = 1
        elif base == "uv" and len(cmd) >= 3 and cmd[1] == "tool" and cmd[2] == "run":
            i = 3
        else:
            raise AcpRegistryError("uvx distribution argv must invoke uvx or 'uv tool run'")
        from_spec, with_specs, pos = None, [], None
        while i < len(cmd):
            t = cmd[i]
            if t in _UVX_BOOL_FLAGS:
                i += 1
            elif t == "--from" or t.startswith("--from="):
                if from_spec is not None or (t == "--from" and i + 1 >= len(cmd)):
                    raise AcpRegistryError("uvx --from must appear at most once with a pinned package spec")
                from_spec, i = (cmd[i + 1], i + 2) if t == "--from" else (t.split("=", 1)[1], i + 1)
            elif t in {"-w", "--with"} or t.startswith("--with=") or (t.startswith("-w") and len(t) > 2):
                if t in {"-w", "--with"} and i + 1 >= len(cmd):
                    raise AcpRegistryError("uvx --with requires a pinned package spec")
                with_specs.append(cmd[i + 1] if t in {"-w", "--with"} else (t.split("=", 1)[1] if t.startswith("--with=") else t[2:]))
                i += 2 if t in {"-w", "--with"} else 1
            elif t in {"-p", "--python"} or t.startswith("--python="):
                val = (cmd[i + 1] if i + 1 < len(cmd) else "") if t in {"-p", "--python"} else t.split("=", 1)[1]
                if not val or val.startswith("-") or any(c.isspace() or c in _SHELL_META for c in val):
                    raise AcpRegistryError("uvx -p/--python requires a valid non-flag value")
                i += 2 if t in {"-p", "--python"} else 1
            elif t == "--":
                pos = cmd[i + 1] if i + 1 < len(cmd) else None
                break
            elif t.startswith("-"):
                raise AcpRegistryError("unsupported uvx option in argv")
            else:
                pos = t
                break
        if pos is None or pos.startswith("-") or any(c.isspace() or c in _SHELL_META for c in pos) or _exe_base(pos) in _SHELLS:
            raise AcpRegistryError("uvx argv must specify a valid non-shell launch target")
        if any(not _is_pinned_pkg(w, None, allow_at=False) for w in with_specs):
            raise AcpRegistryError("uvx --with specs must be explicitly pinned with ==")
        target = from_spec if from_spec is not None else pos
        if not _is_pinned_pkg(target, version, allow_at=True):
            raise AcpRegistryError("uvx argv package spec must be explicitly pinned to entry version")
    elif dist == "pip":
        if base in {"pip", "pip3"}:
            i = 1
        elif base in {"python", "python3"} and len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "pip":
            i = 3
        else:
            raise AcpRegistryError("pip distribution argv must invoke pip or 'python -m pip'")
        if i >= len(cmd) or cmd[i] != "install":
            raise AcpRegistryError("pip distribution argv must use 'install' with pinned ==version spec")
        specs, i = [], i + 1
        while i < len(cmd):
            t = cmd[i]
            if t in _PIP_BOOL_FLAGS:
                i += 1
            elif t == "--":
                specs.extend(cmd[i + 1 :])
                break
            elif t.startswith("-"):
                raise AcpRegistryError("unsupported pip install option in argv")
            else:
                specs.append(t)
                i += 1
        if not specs or not all(_is_pinned_pkg(s, None, allow_at=False) for s in specs) or not any(_is_pinned_pkg(s, version, allow_at=False) for s in specs):
            raise AcpRegistryError("pip argv specs must be pinned with == and match entry version")
def _val_common(aid: Any, ver: Any, aver: Any, tr: Any, dist: Any, sha: Any, integ: Any, qual: Any) -> tuple[str, str, str, str | None]:
    a, v, av = _req_str(aid, "agent_id", max_len=64, pat=_SLUG_RE), _req_ver(ver, "version"), _req_ver(aver, "adapter_version")
    if not isinstance(tr, str) or tr not in SUPPORTED_TRANSPORTS or not isinstance(dist, str) or dist not in SUPPORTED_DISTRIBUTION_KINDS:
        raise AcpRegistryError("unsupported transport or distribution_kind")
    d = _opt_sha(sha)
    if integ != (INTEGRITY_PINNED_DIGEST if d is not None else INTEGRITY_UNVERIFIED_MISSING) or qual != QUALIFICATION_UNTESTED:
        raise AcpRegistryError("invalid integrity_status or non-untested qualification_state")
    return a, v, av, d

@dataclass(frozen=True)
class AcpPlatformLaunchSpec:
    argv: tuple[str, ...]
    sha256: str | None = None
    def __post_init__(self) -> None:
        object.__setattr__(self, "argv", _req_argv(self.argv))
        object.__setattr__(self, "sha256", _opt_sha(self.sha256))
    def to_dict(self) -> dict[str, Any]:
        return {"argv": list(self.argv), **({"sha256": self.sha256} if self.sha256 is not None else {})}
@dataclass(frozen=True)
class AcpRegistryEntry:
    agent_id: str
    display_name: str
    version: str
    adapter_version: str
    transport: str
    distribution_kind: str
    platforms: Mapping[str, AcpPlatformLaunchSpec]
    runtime_requirements: tuple[str, ...] = ()
    auth_methods: tuple[str, ...] = ()
    sha256: str | None = None
    integrity_status: str = INTEGRITY_UNVERIFIED_MISSING
    qualification_state: str = QUALIFICATION_UNTESTED
    def __post_init__(self) -> None:
        aid, ver, aver, d = _val_common(self.agent_id, self.version, self.adapter_version, self.transport, self.distribution_kind, self.sha256, self.integrity_status, self.qualification_state)
        if not isinstance(self.platforms, Mapping) or not self.platforms or any(not isinstance(p, str) or not _PLAT_RE.fullmatch(p) or not isinstance(s, AcpPlatformLaunchSpec) for p, s in self.platforms.items()):
            raise AcpRegistryError("platforms must map valid platform keys to AcpPlatformLaunchSpec")
        for k, v in (("agent_id", aid), ("display_name", _req_str(self.display_name, "display_name")), ("version", ver), ("adapter_version", aver), ("platforms", MappingProxyType(dict(self.platforms))), ("runtime_requirements", _req_list(self.runtime_requirements, "runtime_requirements")), ("auth_methods", _req_list(self.auth_methods, "auth_methods")), ("sha256", d)):
            object.__setattr__(self, k, v)
        for spec in self.platforms.values():
            _val_dist_argv(self.distribution_kind, spec.argv, ver)
    def to_dict(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "display_name": self.display_name, "version": self.version, "adapter_version": self.adapter_version, "transport": self.transport, "distribution_kind": self.distribution_kind, "platforms": {k: v.to_dict() for k, v in sorted(self.platforms.items())}, "runtime_requirements": list(self.runtime_requirements), "auth_methods": list(self.auth_methods), "sha256": self.sha256, "integrity_status": self.integrity_status, "qualification_state": self.qualification_state}
@dataclass(frozen=True)
class AcpRegistryIndex:
    schema_version: int | str
    entries: tuple[AcpRegistryEntry, ...]
    raw_sha256: str
    def get_entry(self, agent_id: str) -> AcpRegistryEntry | None:
        return next((e for e in self.entries if e.agent_id == agent_id), None)
    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, "raw_sha256": self.raw_sha256, "entries": [e.to_dict() for e in self.entries]}
@dataclass(frozen=True)
class RegistryLoadResult:
    status: str
    index: AcpRegistryIndex | None = None
    error: str | None = None
    cache_path: Path | None = None
    def __post_init__(self) -> None:
        if self.status not in {"loaded", "unavailable_offline", "corrupt_cache"} or (self.status == "loaded") != (self.index is not None):
            raise AcpRegistryError("invalid RegistryLoadResult state")
@dataclass(frozen=True)
class AcpLockRecord:
    agent_id: str
    model: str | None
    version: str
    adapter_version: str
    transport: str
    distribution_kind: str
    platform: str
    argv: tuple[str, ...]
    sha256: str | None
    integrity_status: str
    role: str
    authority_granted: bool = False
    schema: str = ACP_LOCK_RECORD_SCHEMA
    adapter_name: str = "code-mower-acp"
    substrate: str = "local_process"
    qualification_state: str = QUALIFICATION_UNTESTED
    def __post_init__(self) -> None:
        if self.schema != ACP_LOCK_RECORD_SCHEMA or self.authority_granted is not False or not isinstance(self.role, str) or self.role not in VALID_ROLES or not isinstance(self.platform, str) or not _PLAT_RE.fullmatch(self.platform):
            raise AcpRegistryError("invalid lock schema, role, platform, or forbidden authority grant")
        aid, ver, aver, d = _val_common(self.agent_id, self.version, self.adapter_version, self.transport, self.distribution_kind, self.sha256, self.integrity_status, self.qualification_state)
        for k, v in (("agent_id", aid), ("model", None if self.model is None else _req_str(self.model, "model")), ("version", ver), ("adapter_version", aver), ("argv", _req_argv(self.argv)), ("sha256", d), ("adapter_name", _req_str(self.adapter_name, "adapter_name", max_len=64, pat=_SLUG_RE)), ("substrate", _req_str(self.substrate, "substrate", max_len=64, pat=_SLUG_RE))):
            object.__setattr__(self, k, v)
        _val_dist_argv(self.distribution_kind, self.argv, ver)
    def to_dict(self) -> dict[str, Any]:
        return {"schema": self.schema, "agent_id": self.agent_id, "model": self.model, "version": self.version, "adapter_name": self.adapter_name, "adapter_version": self.adapter_version, "transport": self.transport, "substrate": self.substrate, "distribution_kind": self.distribution_kind, "platform": self.platform, "argv": list(self.argv), "sha256": self.sha256, "integrity_status": self.integrity_status, "qualification_state": self.qualification_state, "role": self.role, "authority_granted": False}
    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
@dataclass(frozen=True)
class LockDriftReport:
    drifted: bool
    reasons: tuple[str, ...]
    requalification_required: bool
    authority_granted: bool = False
    def __post_init__(self) -> None:
        if self.authority_granted is not False:
            raise AcpRegistryError("drift checks never grant authority")
    def to_dict(self) -> dict[str, Any]:
        return {"drifted": self.drifted, "reasons": list(self.reasons), "requalification_required": self.requalification_required, "authority_granted": False}

def parse_registry_index(raw_bytes: bytes | bytearray, *, max_bytes: int = DEFAULT_MAX_REGISTRY_BYTES) -> AcpRegistryIndex:
    """Parse and strictly validate a bounded pinned ACP registry JSON payload."""
    cap = _req_max_bytes(max_bytes)
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes or len(raw_bytes) > cap:
        raise AcpRegistryError(f"registry payload must be non-empty bytes <= {cap} bytes")
    payload = bytes(raw_bytes)
    try:
        parsed = json.loads(payload.decode("utf-8"), object_pairs_hook=lambda ps: out if len(ps) == len(out := dict(ps)) else (_ for _ in ()).throw(ValueError("duplicate JSON key")), parse_constant=lambda t: (_ for _ in ()).throw(ValueError(t)))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise AcpRegistryError(f"malformed registry JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AcpRegistryError("registry payload must be a JSON object")
    sv = parsed.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, (int, str)) or sv not in SUPPORTED_REGISTRY_SCHEMA_VERSIONS or not isinstance(parsed.get("entries"), list) or len(parsed["entries"]) > MAX_REGISTRY_ENTRIES:
        raise AcpRegistryError("invalid registry root object, schema_version, or entries list")
    entries, seen = [], set()
    for raw in parsed["entries"]:
        if not isinstance(raw, Mapping) or any(k in raw for k in _FORBIDDEN_AUTH_KEYS) or not isinstance(raw.get("platforms"), Mapping) or not raw["platforms"]:
            raise AcpRegistryError("invalid registry entry object, authority field, or platforms mapping")
        if any(not isinstance(p, str) or not _PLAT_RE.fullmatch(p) or not isinstance(s, Mapping) or "shell" in s or not isinstance(s.get("argv"), list) for p, s in raw["platforms"].items()):
            raise AcpRegistryError("platform launch spec requires an argv list and forbids shell keys")
        d = _opt_sha(raw.get("sha256"))
        entry = AcpRegistryEntry(agent_id=raw.get("agent_id"), display_name=raw.get("display_name"), version=raw.get("version"), adapter_version=raw.get("adapter_version"), transport=raw.get("transport"), distribution_kind=raw.get("distribution_kind"), platforms={p: AcpPlatformLaunchSpec(argv=tuple(s["argv"]), sha256=s.get("sha256")) for p, s in raw["platforms"].items()}, runtime_requirements=_req_list(raw.get("runtime_requirements", []), "runtime_requirements"), auth_methods=_req_list(raw.get("auth_methods", []), "auth_methods"), sha256=d, integrity_status=INTEGRITY_PINNED_DIGEST if d is not None else INTEGRITY_UNVERIFIED_MISSING, qualification_state=QUALIFICATION_UNTESTED if raw.get("qualification_state") is None else raw.get("qualification_state"))
        if entry.agent_id in seen:
            raise AcpRegistryError(f"duplicate agent_id in registry index: {entry.agent_id!r}")
        seen.add(entry.agent_id)
        entries.append(entry)
    return AcpRegistryIndex(schema_version=parsed["schema_version"], entries=tuple(entries), raw_sha256=hashlib.sha256(payload).hexdigest())

def _is_posix() -> bool:
    return os.name != "nt" and sys.platform != "win32" and hasattr(os, "getuid")
def _anchor_path(path: str | Path, label: str) -> Path:
    raw = os.fspath(path) if isinstance(path, (str, os.PathLike)) else None
    if not isinstance(raw, str) or not raw or "\x00" in raw or any(0xD800 <= ord(c) <= 0xDFFF for c in raw):
        raise AcpRegistryError(f"{label} must be a non-empty local filesystem path")
    return Path(os.path.abspath(raw))
def _is_reparse_or_link(path: Path, st: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(st.st_mode)
        or (hasattr(os.path, "isjunction") and os.path.isjunction(path))
        or bool(getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
        or bool(getattr(st, "st_reparse_tag", 0))
    )
def _assert_private(st: os.stat_result, path: Path, *, directory: bool = False) -> None:
    if _is_reparse_or_link(path, st) or not (stat.S_ISDIR(st.st_mode) if directory else (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)) or (_is_posix() and st.st_uid != os.getuid()):
        raise AcpRegistryError(f"unsafe or unowned cache path: {path.name}")
def _open_nofollow(path: Path, flags: int, mode: int = 0o600) -> int:
    try:
        return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), mode)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.EISDIR):
            raise AcpRegistryError(f"refusing unsafe cache path: {path.name}") from exc
        raise
def _validate_ancestors(parent: Path, trusted_root: Path | None = None) -> None:
    def _walk(base: Path, parts: tuple[str, ...], darwin_ok: bool, strict_below: bool) -> None:
        cur = base
        uid = os.getuid() if _is_posix() else None
        for part in parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                return
            if _is_reparse_or_link(cur, st):
                if darwin_ok and sys.platform == "darwin" and stat.S_ISLNK(st.st_mode) and len(cur.parts) == 2 and cur.parts[0] == "/" and cur.parts[1] in {"var", "tmp", "etc"} and os.readlink(cur) == f"private/{cur.parts[1]}":
                    continue
                raise AcpRegistryError(f"cache path traverses symlinked or reparse ancestor: {cur.name}")
            if not stat.S_ISDIR(st.st_mode):
                raise AcpRegistryError(f"cache path traverses non-directory ancestor: {cur.name}")
            if uid is not None:
                mode = stat.S_IMODE(st.st_mode)
                if strict_below:
                    if st.st_uid != uid or (mode & 0o077):
                        raise AcpRegistryError(f"cache ancestor below trusted_root must be user-owned 0700: {cur.name}")
                else:
                    if st.st_uid not in (0, uid):
                        raise AcpRegistryError(f"cache ancestor has untrusted owner: {cur.name}")
                    if (mode & 0o022) and not (st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)):
                        raise AcpRegistryError(f"cache ancestor must not be group/world-writable: {cur.name}")
    if trusted_root is None:
        return _walk(Path(parent.anchor), parent.parts[1:], True, False)
    root = _anchor_path(trusted_root, "trusted_root")
    _walk(Path(root.anchor), root.parts[1:], True, False)
    try:
        st_r, rel = os.lstat(root), parent.relative_to(root)
    except (FileNotFoundError, ValueError) as exc:
        raise AcpRegistryError("trusted_root missing or cache path escapes trusted_root") from exc
    if _is_reparse_or_link(root, st_r) or not stat.S_ISDIR(st_r.st_mode):
        raise AcpRegistryError("trusted_root must be a real directory")
    _walk(root, rel.parts, False, True)
    if not Path(os.path.realpath(parent)).is_relative_to(Path(os.path.realpath(root))):
        raise AcpRegistryError("resolved cache parent escapes trusted_root")
def _ensure_secure_parent(parent: Path, trusted_root: Path | None = None) -> tuple[Path, ...]:
    _validate_ancestors(parent, trusted_root)
    missing, cur = [], parent
    while not os.path.lexists(cur):
        if cur.parent == cur:
            raise AcpRegistryError("cannot create cache parent directory")
        missing.append(cur)
        cur = cur.parent
    st = os.lstat(cur)
    if _is_reparse_or_link(cur, st) or not stat.S_ISDIR(st.st_mode):
        raise AcpRegistryError("cache parent ancestor must be a real directory")
    created: list[Path] = []
    posix = _is_posix()
    for d in reversed(missing):
        with suppress(FileExistsError):
            os.mkdir(d, 0o700)
            created.append(d)
        st_d = os.lstat(d)
        _assert_private(st_d, d, directory=True)
        if posix and d in created and stat.S_IMODE(st_d.st_mode) != 0o700:
            os.chmod(d, 0o700)
        elif posix and d not in created and (stat.S_IMODE(st_d.st_mode) & 0o077):
            raise AcpRegistryError("existing cache parent directory must be private (0700)")
    if not missing:
        _assert_private(st, parent, directory=True)
        if posix and (stat.S_IMODE(st.st_mode) & 0o077):
            raise AcpRegistryError("existing cache parent directory must be private (0700)")
    return tuple(created)
def _check_dest(dest: Path) -> None:
    with suppress(FileNotFoundError):
        _assert_private(os.lstat(dest), dest)

def save_cached_registry(cache_path: str | Path, raw_bytes: bytes | bytearray, *, trusted_root: str | Path | None = None, max_bytes: int = DEFAULT_MAX_REGISTRY_BYTES) -> Path:
    """Validate and atomically persist canonical bounded 0o600 local ACP registry JSON."""
    cap = _req_max_bytes(max_bytes)
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes or len(raw_bytes) > cap:
        raise AcpRegistryError(f"registry payload must be non-empty bytes <= {cap} bytes")
    index = parse_registry_index(bytes(raw_bytes), max_bytes=cap)
    canonical_doc = {"schema_version": index.schema_version, "entries": [e.to_dict() for e in index.entries]}
    payload = json.dumps(canonical_doc, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(payload) > cap:
        raise AcpRegistryError(f"canonical registry payload exceeds max_bytes limit ({cap})")
    dest = _anchor_path(cache_path, "cache_path")
    root = None if trusted_root is None else _anchor_path(trusted_root, "trusted_root")
    created = _ensure_secure_parent(dest.parent, root)
    _check_dest(dest)
    if root is not None and not Path(os.path.realpath(dest)).is_relative_to(Path(os.path.realpath(root))):
        raise AcpRegistryError("resolved cache target escapes trusted_root")
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    fd = _open_nofollow(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            _assert_private(os.fstat(fd), tmp)
            if _is_posix() and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            view, off = memoryview(payload), 0
            while off < len(view):
                off += os.write(fd, view[off:])
            os.fsync(fd)
        finally:
            os.close(fd)
        _check_dest(dest)
        os.replace(tmp, dest)
        for d in (dict.fromkeys([dest.parent, *(c.parent for c in reversed(created))]) if _is_posix() else ()):
            dfd = _open_nofollow(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        return dest
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp)
        raise

def load_cached_registry(cache_path: str | Path, *, trusted_root: str | Path | None = None, max_bytes: int = DEFAULT_MAX_REGISTRY_BYTES) -> RegistryLoadResult:
    """Load a bounded offline ACP registry cache without any network calls."""
    cap, path = _req_max_bytes(max_bytes), _anchor_path(cache_path, "cache_path")
    root = None if trusted_root is None else _anchor_path(trusted_root, "trusted_root")
    _validate_ancestors(path.parent, root)
    posix = _is_posix()
    try:
        st_p = os.lstat(path.parent)
        _assert_private(st_p, path.parent, directory=True)
        if posix and (stat.S_IMODE(st_p.st_mode) & 0o077):
            raise AcpRegistryError("cache parent directory must be private (0700)")
        _assert_private(os.lstat(path), path)
        if root is not None and not Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(root))):
            raise AcpRegistryError("resolved cache target escapes trusted_root")
        fd = _open_nofollow(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return RegistryLoadResult(status="unavailable_offline", error="registry cache not found", cache_path=path)
    try:
        st = os.fstat(fd)
        _assert_private(st, path)
        if posix and (stat.S_IMODE(st.st_mode) & 0o022):
            raise AcpRegistryError("cache file must not be group/world-writable")
        chunks, total = [], cap + 1 if st.st_size > cap else 0
        while total <= cap and (chunk := os.read(fd, min(65_536, cap + 1 - total))):
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > cap:
        return RegistryLoadResult(status="corrupt_cache", error=f"cached registry exceeds max_bytes ({cap})", cache_path=path)
    try:
        return RegistryLoadResult(status="loaded", index=parse_registry_index(b"".join(chunks), max_bytes=cap), error=None, cache_path=path)
    except AcpRegistryError as exc:
        return RegistryLoadResult(status="corrupt_cache", error=str(exc), cache_path=path)

def materialize_lock_record(entry: AcpRegistryEntry, *, platform: str, role: str = "builder", model: str | None = None, substrate: str = "local_process", adapter_name: str = "code-mower-acp") -> AcpLockRecord:
    """Materialize a deterministic reviewable lock record without granting authority."""
    if not isinstance(entry, AcpRegistryEntry) or not isinstance(platform, str) or not _PLAT_RE.fullmatch(platform) or platform not in entry.platforms:
        raise AcpRegistryError("invalid entry or unsupported platform for lock record")
    spec = entry.platforms[platform]
    sha = spec.sha256 if spec.sha256 is not None else entry.sha256
    return AcpLockRecord(agent_id=entry.agent_id, model=model, version=entry.version, adapter_version=entry.adapter_version, transport=entry.transport, distribution_kind=entry.distribution_kind, platform=platform, argv=spec.argv, sha256=sha, integrity_status=INTEGRITY_PINNED_DIGEST if sha is not None else INTEGRITY_UNVERIFIED_MISSING, role=role, authority_granted=False, adapter_name=adapter_name, substrate=substrate, qualification_state=entry.qualification_state)

def detect_lock_drift(lock: AcpLockRecord, entry: AcpRegistryEntry, *, platform: str) -> LockDriftReport:
    """Detect any pinned lock drift against a refreshed registry entry."""
    if not isinstance(lock, AcpLockRecord) or not isinstance(entry, AcpRegistryEntry) or not isinstance(platform, str) or not _PLAT_RE.fullmatch(platform) or entry.agent_id != lock.agent_id:
        raise AcpRegistryError("invalid lock, entry, platform, or mismatched agent_id")
    reasons = [r for a, r in (("version", "version_changed"), ("adapter_version", "adapter_version_changed"), ("transport", "transport_changed"), ("distribution_kind", "distribution_kind_changed")) if getattr(entry, a) != getattr(lock, a)]
    if platform != lock.platform:
        reasons.append("platform_changed")
    spec = entry.platforms.get(platform)
    if spec is None:
        reasons.extend(["platform_removed", *(["sha256_changed"] if entry.sha256 != lock.sha256 else [])])
    else:
        sha = spec.sha256 if spec.sha256 is not None else entry.sha256
        reasons.extend([r for cond, r in ((spec.argv != lock.argv, "argv_changed"), (sha != lock.sha256, "sha256_changed"), ((INTEGRITY_PINNED_DIGEST if sha is not None else INTEGRITY_UNVERIFIED_MISSING) != lock.integrity_status, "integrity_status_changed")) if cond])
    return LockDriftReport(drifted=bool(reasons), reasons=tuple(reasons), requalification_required=bool(reasons), authority_granted=False)
