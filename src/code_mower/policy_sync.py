"""Sync validated repo policy projections to Hosted Cloud Gate (`code-mower policy sync-cloud`)."""
from __future__ import annotations

import argparse, difflib, json, os, re, stat, subprocess, sys, tempfile  # noqa: E401
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import error as url_error, request as url_request
from urllib.parse import urlparse, urlsplit

from . import config as cm_config, policy_spec
from .github_app import policy_parity
from .github_app.webhook import compute_webhook_signature

SYNC_CLOUD_SCHEMA = "code_mower.policySyncCloud.v1"
POLICY_SYNC_RETIRED_GUIDANCE = (
    "POST /policy-sync is retired; commit .code-mower/policy.yml on your default branch "
    "and enable CODE_MOWER_GITHUB_APP_ALLOW_POLICY_AUTO_READ=1 on Cloud Gate"
)
RAILWAY_ENV_VAR = "CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON"
CLOUD_GATE_URL_ENV, DEFAULT_POLICY_SYNC_TOKEN_ENV = "CODE_MOWER_CLOUD_GATE_URL", "CODE_MOWER_POLICY_SYNC_TOKEN"
DEFAULT_WORKER_TOKEN_ENV = DEFAULT_POLICY_SYNC_TOKEN_ENV
MAX_POLICIES_JSON_BYTES, MAX_ENV_FILE_BYTES, MAX_RESPONSE_BYTES = 2 * 1024 * 1024, 65_536, 65_536
_REPO_SLUG_RE = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_RAILWAY_SERVICE_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_ENV_NAME_RE = re.compile(r"\A[A-Z][A-Z0-9_]{0,63}\Z")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MISSING = object()


class PolicySyncError(ValueError):
    """Raised when policy sync inputs, validation, or target updates fail closed."""


def validate_repo_slug(raw: str) -> str:
    """Validate and normalize an ``owner/repo`` slug fail-closed."""
    if not isinstance(raw, str) or raw != raw.strip() or raw.startswith("-") or not _REPO_SLUG_RE.fullmatch(raw) or any(s in {".", ".."} or ".." in s for s in raw.split("/", 1)):
        raise PolicySyncError(f"invalid --repo slug {raw!r}; expected owner/repo")
    return raw.lower()


def validate_railway_service(raw: str) -> str:
    """Validate a Railway service name before passing it to the Railway CLI."""
    if not isinstance(raw, str) or raw != raw.strip() or not _RAILWAY_SERVICE_RE.fullmatch(raw):
        raise PolicySyncError(f"invalid --railway-service {raw!r}; expected [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
    return raw


def validate_cloud_gate_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/") if isinstance(raw, str) else ""
    try: parts = urlsplit(cleaned); _ = parts.port  # noqa: E701,E702
    except ValueError: raise PolicySyncError("--cloud-gate-url must be a clean https:// (or http://localhost) base URL") from None  # noqa: E701
    if parts.username or parts.password: raise PolicySyncError("--cloud-gate-url must not contain embedded credentials")  # noqa: E701
    if not cleaned or not (host := (parts.hostname or "").lower()) or parts.query or parts.fragment or ".." in parts.path or "//" in parts.path or any(ch.isspace() or ord(ch) < 32 for ch in cleaned) or not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK_HOSTS)):
        raise PolicySyncError("--cloud-gate-url must be a clean https:// (or http://localhost) base URL")
    return cleaned
def _default_config_dir(env: Mapping[str, str]) -> Path:
    return Path(raw).expanduser() if (raw := str(env.get("CODE_MOWER_CONFIG_DIR") or "").strip()) else ((Path(xdg).expanduser() / "code-mower") if (xdg := str(env.get("XDG_CONFIG_HOME") or "").strip()) else (Path.home() / ".config" / "code-mower"))
def resolve_cloud_gate_url(explicit: str | None, *, env: Mapping[str, str] | None = None) -> str | None:
    if explicit is not None: return validate_cloud_gate_url(explicit)  # noqa: E701
    source = os.environ if env is None else env
    if env_url := str(source.get(CLOUD_GATE_URL_ENV) or "").strip(): return validate_cloud_gate_url(env_url)  # noqa: E701
    if not os.path.lexists(fleet_path := _default_config_dir(source) / "fleet.json"): return None  # noqa: E701
    try: data = json.loads(_read_regular_file(fleet_path, label="fleet config", max_bytes=MAX_ENV_FILE_BYTES))  # noqa: E701
    except (PolicySyncError, ValueError): return None  # noqa: E701
    return validate_cloud_gate_url(raw_url) if isinstance(data, Mapping) and isinstance(raw_url := data.get("cloud_gate_url"), str) and raw_url.strip() else None
def resolve_worker_token(token_env: str = DEFAULT_POLICY_SYNC_TOKEN_ENV, *, env: Mapping[str, str] | None = None) -> str:
    if not isinstance(token_env, str) or not _ENV_NAME_RE.fullmatch(token_env): raise PolicySyncError(f"invalid --worker-token-env {token_env!r}")  # noqa: E701
    source = os.environ if env is None else env
    if val := str(source.get(token_env) or "").strip(): return val  # noqa: E701
    if os.path.lexists(worker_env := _default_config_dir(source) / "worker.env"):
        for raw_line in _read_regular_file(worker_env, label="worker env file", max_bytes=MAX_ENV_FILE_BYTES, require_private=True).splitlines():
            line = raw_line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line and (kv := line.split("=", 1))[0].strip() == token_env:
                val = kv[1].strip()
                if stripped := (val[1:-1] if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'} else val).strip(): return stripped  # noqa: E701
    raise PolicySyncError(f"missing worker token; set {token_env} or store it in 0600 {worker_env}")
class _NoRedirectHandler(url_request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any: raise url_error.HTTPError(req.full_url, code, "redirects are disallowed", headers, fp)  # noqa: E701
def _parse_json_mapping(raw: bytes) -> Mapping[str, Any] | None:
    if not raw or len(raw) > MAX_RESPONSE_BYTES: return None  # noqa: E701
    try: parsed = json.loads(raw.decode("utf-8"))  # noqa: E701
    except (UnicodeDecodeError, ValueError): return None  # noqa: E701
    return parsed if isinstance(parsed, Mapping) else None
def apply_cloud_gate_policy(cloud_gate_url: str, repo_slug: str, projection: Mapping[str, Any], *, worker_token: str, updated_by: str = "policy-sync", timeout: float = 15.0) -> dict[str, Any]:
    body = json.dumps({"repo": repo_slug, "projection": dict(projection), "updated_by": updated_by}, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")
    req = url_request.Request(f"{validate_cloud_gate_url(cloud_gate_url)}/policy-sync", data=body, method="POST", headers={"Content-Type": "application/json", "Accept": "application/json", "X-Code-Mower-Signature-256": compute_webhook_signature(body, worker_token)})
    try:
        with url_request.build_opener(_NoRedirectHandler()).open(req, timeout=timeout) as resp: status, raw = int(resp.status), resp.read(MAX_RESPONSE_BYTES + 1)  # noqa: E701
    except url_error.HTTPError as exc:
        err_raw = b""
        try: err_raw = exc.read(MAX_RESPONSE_BYTES + 1) if hasattr(exc, "read") else b""  # noqa: E701
        except OSError: pass  # noqa: E701
        finally: exc.close()  # noqa: E701
        err_parsed = _parse_json_mapping(err_raw)
        if exc.code == 410 or (err_parsed and err_parsed.get("error") == "policy_sync_retired"):
            raw_detail = err_parsed.get("detail") if err_parsed else None
            cleaned = raw_detail.strip() if isinstance(raw_detail, str) else ""
            detail = cleaned if (cleaned and len(cleaned) <= 240 and all(32 <= ord(c) < 127 for c in cleaned)) else POLICY_SYNC_RETIRED_GUIDANCE
            raise PolicySyncError(f"cloud gate /policy-sync retired (HTTP {exc.code}): {detail}") from None
        raise PolicySyncError(f"cloud gate /policy-sync rejected update (HTTP {exc.code})") from None
    except (url_error.URLError, OSError) as exc: raise PolicySyncError(f"cloud gate /policy-sync request failed ({type(exc).__name__})") from None  # noqa: E701
    parsed = _parse_json_mapping(raw) if status == 200 else None
    if not isinstance(parsed, Mapping) or parsed.get("ok") is not True: raise PolicySyncError(f"cloud gate /policy-sync failed validation (HTTP {status})")  # noqa: E701
    return dict(parsed)


def _slug_from_github_remote(raw_url: str) -> str | None:
    url = raw_url.strip()
    if not url or "\\" in url or any(ch.isspace() for ch in url):
        return None
    if url.lower().startswith("git@github.com:"):
        raw_path = url.split(":", 1)[1]
        if raw_path.startswith("/") or any(ch in raw_path for ch in ("?", "#")):
            return None
    else:
        try:
            parsed = urlparse(url)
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
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    return "/".join(parts) if len(parts) == 2 and all(parts) else None


def infer_repo_slug(repo_root: Path | None = None, *, git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> str:
    """Infer ``owner/repo`` from a GitHub ``git remote get-url origin`` fail-closed."""
    try:
        proc = (subprocess.run if git_runner is None else git_runner)(["git", "remote", "get-url", "origin"], cwd=str(repo_root) if repo_root is not None else None, check=False, shell=False, text=True, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PolicySyncError(f"unable to infer --repo from git origin: {type(exc).__name__}") from None
    if proc.returncode != 0 or (slug := _slug_from_github_remote(proc.stdout)) is None:
        raise PolicySyncError("unable to infer --repo from GitHub git remote 'origin'; pass --repo OWNER/REPO")
    return validate_repo_slug(slug)


def _read_regular_file(path: Path, *, label: str, max_bytes: int, require_private: bool = False) -> str:
    if path.is_symlink():
        raise PolicySyncError(f"{label} must not be a symlink: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise PolicySyncError(f"unable to read {label} {path}: {exc}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise PolicySyncError(f"{label} must be a regular file <= {max_bytes}B: {path}")
        if require_private and ((stat.S_IMODE(st.st_mode) & 0o077) != 0 or (hasattr(os, "getuid") and st.st_uid != os.getuid())):
            raise PolicySyncError(f"{label} must be owned by current user with 0600 permissions: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd, raw = -1, handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        raise PolicySyncError(f"{label} exceeds maximum size ({max_bytes}B): {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PolicySyncError(f"{label} is not valid UTF-8: {exc}") from None


def _projection_from_repo_policy(policy: policy_parity.RepoPolicy) -> dict[str, Any]:
    return {
        "p2_round_limit": policy.p2_round_limit, "p2_limit_require_owner": policy.p2_limit_require_owner,
        "protected_paths": list(policy.protected_paths), "decision_authorities": list(policy.decision_authorities),
        "owner_logins": list(policy.owner_logins),
        **({"gate_publisher": policy.gate_publisher} if policy.gate_publisher_explicit else {}),
        **{k: v for k in policy_parity._PR_SIZE_KEYS if (v := getattr(policy, k)) is not None},
        **({"pr_ops_config": policy.pr_ops_config} if policy.pr_ops_config is not None else {}),
        **({"auto_approve": policy.auto_approve.to_dict()} if policy.auto_approve is not None else {}),
        **({"auto_merge": policy.auto_merge.to_dict()} if policy.auto_merge != policy_parity.AutoMergePolicy() else {}),
        **({"blocker_severities": list(policy.blocker_severities)} if policy.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES else {}),
        **({"path_profile_rules": dict(policy.path_profile_rules)} if policy.path_profile_rules else {}),
        **({"policy_profile": policy.policy_profile} if policy.policy_profile is not None and policy.blocker_severities != cm_config.VALID_BLOCKER_SEVERITIES else {}),
    }


def load_validated_projection(policy_path: Path | None = None, *, repo_root: Path = Path(".")) -> tuple[Path, dict[str, Any]]:
    """Load, strictly validate, export, and round-trip verify a repo's Cloud Gate policy projection."""
    try:
        resolved = cm_config.resolve_repo_config_path(repo_root) if policy_path is None else Path(policy_path)
    except cm_config.ConfigError as exc:
        raise PolicySyncError(str(exc)) from None
    text = _read_regular_file(resolved, label="policy file", max_bytes=cm_config.MAX_TRUSTED_CONFIG_BYTES)
    try:
        raw = policy_spec._parse_strict_yaml(text, label=str(resolved))
    except cm_config.ConfigError as exc:
        raise PolicySyncError(str(exc)) from None
    if not isinstance(raw, Mapping):
        raise PolicySyncError(f"invalid policy in {resolved}: top-level document must be a mapping")
    is_v2 = (resolved.name == "policy.yml" and resolved.parent.name == ".code-mower") or policy_spec._is_v2_version(raw.get("version"))
    try:
        if is_v2:
            spec = policy_spec.parse_policy_spec(raw)
            projection = policy_spec.export_cloud_gate_projection(spec)
            compiled = policy_spec.compile_policy_spec_to_config(spec)
            if not spec.max_pr_lines_explicit:
                compiled["audit"].pop("max_pr_lines", None)
            expected = policy_parity._policy_from_config(compiled)
        else:
            if issues := cm_config.validate_config(raw):
                raise PolicySyncError(f"invalid v1 policy in {resolved}: {'; '.join(f'{i.path}: {i.message}' for i in issues)}")
            policy_parity._validate_yaml_policy_identities(raw)
            raw_pr_ops = {k: v for k, v in raw.items() if k in policy_parity._PR_OPS_KEYS and (k != "owner_surface" or v is not None)}
            expected = policy_parity._policy_from_config(raw)
            if raw_pr_ops:
                policy_parity._optional_fields({"pr_ops_config": raw_pr_ops, **({"auto_approve": raw["auto_approve"]} if "auto_approve" in raw else {}), **({"auto_merge": raw["auto_merge"]} if "auto_merge" in raw else {})}, expected.protected_paths, projection=True)
            projection = _projection_from_repo_policy(expected)
    except PolicySyncError:
        raise
    except (cm_config.ConfigError, ValueError, TypeError) as exc:
        raise PolicySyncError(f"invalid policy in {resolved}: {exc}") from None
    roundtripped = policy_parity.parse_repo_policy_projection(projection)
    if roundtripped.policy_error is not None or roundtripped != expected:
        raise PolicySyncError(f"exported policy projection failed round-trip validation for {resolved}")
    return resolved, projection


def load_existing_policies(path: Path) -> dict[str, Any]:
    """Strictly load and validate an existing ``CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON`` object file."""
    text = _read_regular_file(path, label="existing JSON file", max_bytes=MAX_POLICIES_JSON_BYTES).strip()
    if not text:
        raise PolicySyncError(f"existing JSON file is empty: {path}")

    def _reject_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise PolicySyncError(f"duplicate JSON key {k!r} in {path}")
            out[k] = v
        return out

    try:
        parsed = json.loads(text, object_pairs_hook=_reject_dupes, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"invalid JSON constant {c!r}")))
    except PolicySyncError:
        raise
    except (ValueError, TypeError, RecursionError) as exc:
        raise PolicySyncError(f"invalid JSON in {path}: {exc}") from None
    if not isinstance(parsed, dict):
        raise PolicySyncError(f"existing JSON in {path} must be a JSON object mapping repo slugs to policies")
    normalized: dict[str, Any] = {}
    for raw_key, val in parsed.items():
        if not isinstance(raw_key, str) or raw_key != raw_key.strip():
            raise PolicySyncError(f"existing JSON in {path} contains an invalid repo key {raw_key!r}")
        key = validate_repo_slug(raw_key)
        if key in normalized:
            raise PolicySyncError(f"existing JSON in {path} contains case-duplicate repo key {raw_key!r}")
        if policy_parity._parse_repo_policy_entry(val).policy_error is not None:
            raise PolicySyncError(f"existing JSON in {path} contains invalid policy entry for {key!r}")
        normalized[key] = val
    return dict(sorted(normalized.items()))


def _compute_diff(repo_slug: str, previous: Any, projection: Mapping[str, Any]) -> tuple[str, list[str], list[str]]:
    new_text = json.dumps(projection, indent=2, sort_keys=True) + "\n"
    if previous is _MISSING:
        change, changed_keys, prev_text = "added", sorted(projection), ""
    else:
        prev_text = json.dumps(previous, indent=2, sort_keys=True) + "\n"
        if prev_text == new_text:
            return "unchanged", [], []
        change = "updated"
        changed_keys = (
            sorted(k for k in set(previous) | set(projection) if json.dumps(previous.get(k, _MISSING) if k in previous else None, sort_keys=True) != json.dumps(projection.get(k) if k in projection else None, sort_keys=True) or (k in previous) != (k in projection))
            if isinstance(previous, Mapping) else sorted(projection)
        )
    unified = list(difflib.unified_diff(prev_text.splitlines(), new_text.splitlines(), fromfile=f"before/{repo_slug}", tofile=f"after/{repo_slug}", lineterm=""))
    return change, changed_keys, unified


def _serialize_policies_json(payload: Mapping[str, Any], *, compact: bool = False) -> str:
    content = json.dumps(payload, separators=(",", ":"), sort_keys=True) if compact else json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if len(content.encode("utf-8")) > MAX_POLICIES_JSON_BYTES:
        raise PolicySyncError(f"merged policies JSON exceeds maximum size ({MAX_POLICIES_JSON_BYTES}B)")
    return content


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write sorted JSON to ``path``, rejecting symlinks and non-regular targets."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise PolicySyncError(f"output path must be a regular non-symlink file: {path}")
    content = _serialize_policies_json(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=".policy-sync-", suffix=".tmp", delete=False) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise PolicySyncError(f"output path must not be a symlink: {path}")
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        raise PolicySyncError(f"failed to write output file {path}: {exc}") from None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def apply_railway_variable(service: str, merged: Mapping[str, Any], *, runner: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> None:
    """Update ``CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON`` on a Railway service without reading other secrets."""
    svc = validate_railway_service(service)
    cmd = ["railway", "variables", "--service", svc, "--set", f"{RAILWAY_ENV_VAR}={_serialize_policies_json(merged, compact=True)}"]
    try:
        proc = (subprocess.run if runner is None else runner)(cmd, check=False, shell=False, text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise PolicySyncError(f"railway CLI timed out after 30s for service {svc!r}") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise PolicySyncError(f"failed to invoke railway CLI for service {svc!r}: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise PolicySyncError(f"railway variables update failed for service {svc!r} (exit {proc.returncode})")


def sync_cloud_policy(
    *, repo: str | None = None, policy_path: Path | None = None, existing_json_path: Path | None = None,
    output_path: Path | None = None, railway_service: str | None = None, cloud_gate_url: str | None = None,
    worker_token_env: str = DEFAULT_WORKER_TOKEN_ENV, apply: bool = False,
    repo_root: Path = Path("."), env: Mapping[str, str] | None = None,
    git_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    railway_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Validate, merge, diff, and optionally apply a repo's Cloud Gate policy projection."""
    repo_slug = validate_repo_slug(repo) if repo is not None else infer_repo_slug(repo_root, git_runner=git_runner)
    if not isinstance(worker_token_env, str) or not _ENV_NAME_RE.fullmatch(worker_token_env):
        raise PolicySyncError(f"invalid --worker-token-env {worker_token_env!r}")
    validated_service = validate_railway_service(railway_service) if railway_service is not None else None
    explicit_url = validate_cloud_gate_url(cloud_gate_url) if cloud_gate_url is not None else None
    explicit_count = sum(x is not None for x in (output_path, validated_service, explicit_url))
    if apply and explicit_count > 1:
        raise PolicySyncError("--apply requires exactly one target: --cloud-gate-url, --output, or --railway-service")
    resolved_url = explicit_url if explicit_url is not None else (resolve_cloud_gate_url(None, env=env) if (output_path is None and validated_service is None) else None)
    if apply and output_path is None and validated_service is None and resolved_url is None:
        raise PolicySyncError("--apply requires exactly one target: --cloud-gate-url, --output, or --railway-service")
    if apply and validated_service is not None and existing_json_path is None:
        raise PolicySyncError("--apply with --railway-service requires --existing-json to merge without clobbering other repositories (pass a JSON file containing {} to bootstrap)")
    if output_path is not None and (output_path.is_symlink() or (output_path.exists() and not output_path.is_file())):
        raise PolicySyncError(f"output path must be a regular non-symlink file: {output_path}")
    if apply and output_path is not None and output_path.exists() and existing_json_path is None:
        raise PolicySyncError(f"--apply will not overwrite existing output file {output_path} without --existing-json; pass --existing-json {output_path} to merge safely")
    resolved_policy, projection = load_validated_projection(policy_path, repo_root=repo_root)
    policy_real = resolved_policy.resolve()
    if output_path is not None and (output_path.resolve() == policy_real or (output_path.exists() and os.path.samefile(output_path, resolved_policy))):
        raise PolicySyncError(f"output path must not overwrite source policy file: {output_path}")
    if existing_json_path is not None and (existing_json_path.resolve() == policy_real or (existing_json_path.exists() and os.path.samefile(existing_json_path, resolved_policy))):
        raise PolicySyncError(f"existing JSON path must not match source policy file: {existing_json_path}")
    existing = load_existing_policies(existing_json_path) if existing_json_path is not None else {}
    merged = dict(sorted({**existing, repo_slug: projection}.items()))
    _serialize_policies_json(merged)
    change, changed_keys, unified = _compute_diff(repo_slug, existing.get(repo_slug, _MISSING), projection)
    remote_result: dict[str, Any] | None = None
    if apply:
        if resolved_url is not None:
            try:
                token = resolve_worker_token(worker_token_env, env=env)
            except PolicySyncError as exc:
                if "missing worker token" in str(exc):
                    raise PolicySyncError(f"{POLICY_SYNC_RETIRED_GUIDANCE} ({worker_token_env} is unset)") from None
                raise
            remote_result = apply_cloud_gate_policy(resolved_url, repo_slug, projection, worker_token=token)
        elif validated_service is not None:
            apply_railway_variable(validated_service, merged, runner=railway_runner)
        else:
            assert output_path is not None
            atomic_write_json(output_path, merged)
    return {
        "schema": SYNC_CLOUD_SCHEMA, "repo": repo_slug, "policy_path": str(resolved_policy),
        "mode": "apply" if apply else "dry_run", "applied": bool(apply), "change": change,
        "preserved_repos": [k for k in merged if k != repo_slug], "diff": {"changed_keys": changed_keys, "unified": unified},
        "projection": projection, "merged_policies": merged,
        **({"cloud_gate_response": remote_result} if remote_result is not None else {}),
        "targets": {"cloud_gate_url": resolved_url, "output": str(output_path) if output_path is not None else None, "railway_service": validated_service},
    }


def render_sync_text(result: Mapping[str, Any]) -> str:
    """Render a deterministic human-readable policy sync summary and projection JSON."""
    targets = result.get("targets") or {}
    t_parts = [
        *([f"cloud_gate_url={targets['cloud_gate_url']}"] if targets.get("cloud_gate_url") else []),
        *([f"output={targets['output']}"] if targets.get("output") else []),
        *([f"railway_service={targets['railway_service']}"] if targets.get("railway_service") else []),
    ]
    lines = [
        f"Code Mower Policy Sync Cloud ({result['mode']})", f"Repo:       {result['repo']}",
        f"Policy:     {result['policy_path']}", f"Change:     {result['change']} (preserved other repos: {len(result.get('preserved_repos') or ())})",
        f"Targets:    {', '.join(t_parts) or 'none (dry-run)'}",
        *(["Diff:", *unified] if (unified := (result.get("diff") or {}).get("unified")) else []),
        "Projection JSON:", json.dumps(result["projection"], indent=2, sort_keys=True),
    ]
    return "\n".join(lines) + "\n"


def _opt_path(raw: str | None, *, flag: str) -> Path | None:
    if raw is None:
        return None
    if not raw.strip():
        raise PolicySyncError(f"{flag} must not be empty")
    return Path(raw)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``code-mower policy sync-cloud``."""
    parser = argparse.ArgumentParser(
        prog="code-mower policy sync-cloud",
        description=f"Validate and export/sync repo policy projection for Hosted Cloud Gate. Note: {POLICY_SYNC_RETIRED_GUIDANCE}.",
    )
    parser.add_argument("--repo", default=None, help="Repository slug (owner/repo); inferred from git origin if omitted.")
    parser.add_argument("--policy", default=None, help="Path to .code-mower/policy.yml or code-mower.yml.")
    parser.add_argument("--existing-json", default=None, help="Existing CODE_MOWER_GITHUB_APP_REPO_POLICIES_JSON file to merge into.")
    parser.add_argument("--cloud-gate-url", default=None, help=f"Retired Hosted Cloud Gate /policy-sync base URL (HTTP 410 Gone; fallback: {CLOUD_GATE_URL_ENV} or fleet.json). Use .code-mower/policy.yml auto-read instead.")
    parser.add_argument("--policy-sync-token-env", "--worker-token-env", dest="worker_token_env", default=DEFAULT_POLICY_SYNC_TOKEN_ENV, help=f"Env var / worker.env key for HMAC policy-sync token (default: {DEFAULT_POLICY_SYNC_TOKEN_ENV}).")
    parser.add_argument("--output", default=None, help="File path to atomically write merged JSON when --apply is set.")
    parser.add_argument("--railway-service", default=None, help="Railway service name to update when --apply is set.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview normalized projection and diff without writes (default).")
    mode.add_argument("--apply", action="store_true", help="Apply projection to --cloud-gate-url, --output, or --railway-service.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args(argv)
    if args.cloud_gate_url:
        print(f"warning: {POLICY_SYNC_RETIRED_GUIDANCE}", file=sys.stderr)
    try:
        result = sync_cloud_policy(
            repo=args.repo, policy_path=_opt_path(args.policy, flag="--policy"),
            existing_json_path=_opt_path(args.existing_json, flag="--existing-json"),
            output_path=_opt_path(args.output, flag="--output"), railway_service=args.railway_service,
            cloud_gate_url=args.cloud_gate_url, worker_token_env=args.worker_token_env, apply=bool(args.apply),
        )
    except (PolicySyncError, cm_config.ConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else render_sync_text(result), end="\n" if args.json else "")
    return 0
