#!/usr/bin/env python3
"""Initialize Code Mower zero-workflow policy (.code-mower/policy.yml)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from code_mower import agent_rules as code_mower_agent_rules
from code_mower import secrets as code_mower_secrets
from code_mower.config import ConfigError, load_config  # noqa: F401 - re-exported for callers

LOCAL_AUDIT_WORKFLOW_PATH = ".github/workflows/local-cli-audit.yml"
AUDIT_PUBLICATION_WORKFLOW_PATH = ".github/workflows/local-audit-publication.yml"
AGENT_RULES_PATH = code_mower_agent_rules.AGENT_RULES_PATH
GATE_WORKFLOW_PATH = ".github/workflows/code-mower-gate.yml"
THIN_WORKFLOW_PATH = code_mower_agent_rules.THIN_WORKFLOW_RELPATH

DEFAULT_APPLY_OUTPUT_DIR = ".code-mower.generated"
ADOPTION_CONFIG_PATH = "code-mower.yml"
PACKAGED_STARTER_CONFIG_NAME = "code-mower.example.yml"
OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GEMINI_AUTH_FILE_ENV = "GEMINI_API_KEY_FILE"
GEMINI_AUTH_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def _running_as_package() -> bool:
    return bool(__package__ and __package__ != "tools")


def _repo_root() -> Path:
    if _running_as_package():
        return Path.cwd()
    return Path(__file__).resolve().parents[1]


def root_adoption_config_present(repo_root: str | Path | None = None) -> bool:
    """Check whether a root code-mower.yml exists without changing config selection."""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    try:
        return (root / ADOPTION_CONFIG_PATH).is_file()
    except OSError:
        return False


def _resolve_config_path(config_arg: str) -> Path:
    path = Path(config_arg)
    if path.is_file() or config_arg != PACKAGED_STARTER_CONFIG_NAME:
        return path
    script_path = Path(__file__).resolve()
    candidates = [
        script_path.parent / "templates" / PACKAGED_STARTER_CONFIG_NAME
        if _running_as_package()
        else script_path.parents[1] / PACKAGED_STARTER_CONFIG_NAME
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return path


def _normalize_repo_slug(value: str, *, option: str = "--repo") -> str:
    slug = value.strip().strip("/")
    if not OWNER_REPO_RE.fullmatch(slug):
        raise ConfigError(f"{option} expects an OWNER/REPO slug")
    return slug


def _github_repo_slug_from_remote(remote_url: str) -> str:
    remote = remote_url.strip()
    if remote.startswith("git@github.com:"):
        remote = remote.removeprefix("git@github.com:")
    elif remote.startswith("https://github.com/"):
        remote = remote.removeprefix("https://github.com/")
    elif remote.startswith("http://github.com/"):
        remote = remote.removeprefix("http://github.com/")
    elif remote.startswith("ssh://git@github.com/"):
        remote = remote.removeprefix("ssh://git@github.com/")
    else:
        return ""
    slug = remote.removesuffix(".git").strip("/")
    return slug if OWNER_REPO_RE.fullmatch(slug) else ""


def _detect_github_repo_slug(repo_path: Path, *, git_bin: str = "git") -> str:
    try:
        completed = subprocess.run(
            [git_bin, "-C", str(repo_path), "config", "--get", "remote.origin.url"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError:
        return ""
    if completed.returncode != 0:
        return ""
    return _github_repo_slug_from_remote(completed.stdout)


def _default_branches_from_config(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    repos = config.get("repositories") if isinstance(config, Mapping) else None
    return tuple(
        dict.fromkeys(
            b.strip()
            for r in (repos if isinstance(repos, list) else ())
            if isinstance(r, Mapping) and isinstance(b := r.get("default_branch"), str) and b.strip()
        )
    ) or ("main",)


def _extract_pr_branch_patterns(pr_cfg: Mapping[str, Any]) -> tuple[str, ...] | None:
    from .p2_gate_bridge import _UNSUPPORTED_BRANCH_GLOB_CHARS

    if (set(pr_cfg) - {"types", "branches", "branches-ignore"}) or (
        "types" in pr_cfg
        and (
            not isinstance(
                raw_types := ([pr_cfg["types"]] if isinstance(pr_cfg["types"], str) else pr_cfg["types"]),
                list,
            )
            or not {"opened", "synchronize"}.issubset(
                {t.strip().lower() for t in raw_types if isinstance(t, str)}
            )
        )
    ):
        return None
    has_b, has_bi = "branches" in pr_cfg, "branches-ignore" in pr_cfg
    if not has_b and not has_bi:
        return ()
    items = [raw] if isinstance(raw := (pr_cfg["branches"] if has_b else pr_cfg["branches-ignore"]), str) else raw
    if (
        (has_b and has_bi)
        or not isinstance(items, list)
        or not items
        or any(
            not isinstance(x, str)
            or not (p := x.strip())
            or p == "!"
            or any(c in _UNSUPPORTED_BRANCH_GLOB_CHARS for c in p)
            for x in items
        )
        or all(x.strip().startswith("!") for x in items)
    ):
        return None
    return (
        tuple(x.strip() for x in items)
        if has_b
        else ("**", *((p := x.strip())[1:] if p.startswith("!") else f"!{p}" for x in items))
    )


def _is_unconditional_pr_trigger(on_val: Any, *, default_branches: Sequence[str] = ("main",)) -> bool:
    if on_val == "pull_request" or (isinstance(on_val, list) and "pull_request" in on_val):
        return True
    if not isinstance(on_val, Mapping) or "pull_request" not in on_val:
        return False
    if (pr_cfg := on_val["pull_request"]) is None:
        return True
    if not isinstance(pr_cfg, Mapping) or (pats := _extract_pr_branch_patterns(pr_cfg)) is None:
        return False
    from .p2_gate_bridge import _gha_branches_match

    return not pats or (bool(default_branches) and all(_gha_branches_match(pats, b) for b in default_branches))


def _load_workflow_on(path: Path) -> Any:
    try:
        parsed = None if (path.is_symlink() or not path.is_file()) else yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return (parsed.get("on") if "on" in parsed else parsed.get(True)) if isinstance(parsed, Mapping) else None


def _uses_pr_ci_branch_filter(repo_root: str | Path | None, req_pr_paths: Sequence[str]) -> bool:
    return any(
        isinstance(ov := _load_workflow_on(Path(repo_root) / rel), Mapping)
        and isinstance(pc := ov.get("pull_request"), Mapping)
        and (pc.get("branches") is not None or pc.get("branches-ignore") is not None)
        for rel in (req_pr_paths if repo_root is not None else ())
    )


def _has_push_ci_workflows(repo_root: str | Path | None) -> bool:
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename

    return (
        repo_root is not None
        and (wf_dir := Path(repo_root) / ".github" / "workflows").is_dir()
        and any(
            path.suffix.lower() in {".yml", ".yaml"}
            and not _is_auxiliary_code_mower_workflow_filename(path.name)
            and (
                (ov := _load_workflow_on(path)) == "push"
                or (isinstance(ov, list) and "push" in ov)
                or (
                    isinstance(ov, Mapping)
                    and "push" in ov
                    and (
                        not isinstance(pc := ov["push"], Mapping)
                        or not ("tags" in pc and not ("branches" in pc or "branches-ignore" in pc))
                    )
                )
            )
            for path in sorted(wf_dir.iterdir())
        )
    )


def _discover_pr_ci_workflows(
    repo_root: str | Path | None,
    *,
    unconditional_only: bool = False,
    return_paths: bool = False,
    legacy_v1110: bool = False,
    legacy_ref_strip: bool = False,
    default_branches: Sequence[str] = ("main",),
) -> tuple[str, ...]:
    if repo_root is None:
        return ()
    wf_dir = Path(repo_root) / ".github" / "workflows"
    if not wf_dir.is_dir():
        return ()
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename

    v1110_skip_prefixes = (
        "code-mower-",
        "local-cli-audit",
        "local-audit-",
        "dispatch-lanes",
        "lane-mac-runner",
        "needs-owner-",
        "weekly-status",
        "release",
        "cloud-dogfood",
    )
    eff_branches: Sequence[str] = () if (legacy_v1110 or legacy_ref_strip) else default_branches
    names: list[str] = []
    for path in sorted(wf_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        if legacy_v1110:
            if (
                path.suffix not in {".yml", ".yaml"}
                or path.name.startswith(v1110_skip_prefixes)
                or path.stem.endswith(("-audit-labeler", "-clear-stale"))
            ):
                continue
        elif legacy_ref_strip:
            stripped_name = re.sub(r"^(.+?\.ya?ml)@.*$", r"\1", path.name, flags=re.IGNORECASE)
            if path.suffix.lower() not in {".yml", ".yaml"} or _is_auxiliary_code_mower_workflow_filename(stripped_name):
                continue
        elif path.suffix.lower() not in {".yml", ".yaml"} or _is_auxiliary_code_mower_workflow_filename(path.name):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(parsed, Mapping):
            continue
        on_val = parsed.get("on") if "on" in parsed else parsed.get(True)
        has_pr = (
            on_val == "pull_request"
            or (isinstance(on_val, list) and "pull_request" in on_val)
            or (isinstance(on_val, Mapping) and "pull_request" in on_val)
        )
        if not has_pr or (unconditional_only and not _is_unconditional_pr_trigger(on_val, default_branches=eff_branches)):
            continue
        raw_name = parsed.get("name")
        rel_path = f".github/workflows/{path.name}"
        entry = rel_path if return_paths else (raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else rel_path)
        if entry and not any(ord(c) < 32 or ord(c) == 127 for c in entry) and entry not in names:
            names.append(entry)
    return tuple(names)


def _extract_pr_filter_patterns(raw: Any, *, is_path: bool = False) -> tuple[str, ...] | None:
    from .p2_gate_bridge import _normalize_gha_filter_patterns

    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list):
        return None
    try:
        return _normalize_gha_filter_patterns(items, field="paths" if is_path else "branches", is_path=is_path)
    except ValueError:
        return None


def _extract_conditional_pr_descriptor(
    on_val: Any,
    *,
    rel_path: str,
    default_branches: Sequence[str],
) -> tuple[dict[str, Any] | None, bool]:
    if on_val == "pull_request" or (isinstance(on_val, list) and "pull_request" in on_val):
        return None, True
    if not isinstance(on_val, Mapping) or "pull_request" not in on_val:
        return None, True
    if (pr_cfg := on_val["pull_request"]) is None:
        return None, True
    if not isinstance(pr_cfg, Mapping) or (set(pr_cfg) - {"types", "branches", "branches-ignore", "paths", "paths-ignore"}):
        return None, False
    if "types" in pr_cfg:
        raw_types = [pr_cfg["types"]] if isinstance(pr_cfg["types"], str) else pr_cfg["types"]
        if not isinstance(raw_types, list) or not raw_types or any(not isinstance(t, str) or not t.strip() for t in raw_types):
            return None, False
        type_set = {t.strip().lower() for t in raw_types}
        if "synchronize" not in type_set:
            return None, True
        if "opened" not in type_set:
            return None, False
    has_b, has_bi, has_p, has_pi = (
        "branches" in pr_cfg,
        "branches-ignore" in pr_cfg,
        "paths" in pr_cfg,
        "paths-ignore" in pr_cfg,
    )
    if (has_b and has_bi) or (has_p and has_pi):
        return None, False
    if not (has_b or has_bi or has_p or has_pi):
        return None, True
    if len(rel_path) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in rel_path):
        return None, False
    desc: dict[str, Any] = {"path": rel_path}
    for src_key, dst_key, is_path in (
        ("branches", "branches", False),
        ("branches-ignore", "branches_ignore", False),
        ("paths", "paths", True),
        ("paths-ignore", "paths_ignore", True),
    ):
        if src_key in pr_cfg:
            if (pats := _extract_pr_filter_patterns(pr_cfg[src_key], is_path=is_path)) is None:
                return None, False
            desc[dst_key] = list(pats)
    if not has_p and not has_pi:
        from .p2_gate_bridge import _gha_branches_match

        if bool(default_branches) and (
            all(_gha_branches_match(desc["branches"], b) for b in default_branches)
            if has_b
            else all(not _gha_branches_match(desc["branches_ignore"], b) for b in default_branches)
        ):
            return None, True
    return desc, True


def _discover_conditional_pr_ci_workflows(
    repo_root: str | Path | None,
    *,
    default_branches: Sequence[str] = ("main",),
) -> tuple[tuple[dict[str, Any], ...], bool]:
    if repo_root is None or not (wf_dir := Path(repo_root) / ".github" / "workflows").is_dir():
        return (), True
    from .p2_gate_bridge import _is_auxiliary_code_mower_workflow_filename

    out: list[dict[str, Any]] = []
    complete = True
    for path in sorted(wf_dir.iterdir()):
        if (
            path.is_symlink()
            or not path.is_file()
            or path.suffix.lower() not in {".yml", ".yaml"}
            or _is_auxiliary_code_mower_workflow_filename(path.name)
        ):
            continue
        try:
            parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:
            complete = False
            continue
        if parsed is None:
            continue
        if not isinstance(parsed, Mapping):
            complete = False
            continue
        on_val = parsed.get("on") if "on" in parsed else parsed.get(True)
        desc, ok = _extract_conditional_pr_descriptor(
            on_val, rel_path=f".github/workflows/{path.name}", default_branches=default_branches
        )
        if not ok:
            complete = False
        elif desc is not None:
            if len(out) >= 100:
                return (), False
            out.append(desc)
    return tuple(out), complete


def default_auth_config_dir(home_dir: Path | None = None) -> Path:
    return (home_dir or Path.home()) / ".config" / "code-mower"


def default_gemini_auth_path(home_dir: Path | None = None) -> Path:
    return default_auth_config_dir(home_dir) / "gemini.env"


def _shell_export_line(name: str, value: str) -> str:
    return f"export {name}={shlex.quote(value)}"


def _parse_gemini_secret_source(text: str) -> str:
    return code_mower_secrets.parse_secret_file_text(
        text,
        supported_env_names=set(GEMINI_AUTH_ENV_NAMES),
    ).value


def write_gemini_auth_file(
    secret_value: str,
    path: Path | None = None,
    *,
    force: bool = False,
) -> dict[str, Any]:
    value = _parse_gemini_secret_source(secret_value)
    if not value:
        raise ConfigError("Gemini key source was empty or not a supported Gemini key assignment")
    destination = (path or default_gemini_auth_path()).expanduser()
    if destination.is_symlink():
        raise ConfigError(f"{destination} is a symlink; refusing to write secrets through it")
    if destination.exists() and not destination.is_file():
        raise ConfigError(f"{destination} is not a regular file; refusing to write secrets")
    if destination.exists() and not force:
        raise ConfigError(f"{destination} already exists; pass --force to overwrite it")
    parent_existed = destination.parent.exists()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if path is None or not parent_existed:
        destination.parent.chmod(0o700)
    if destination.exists():
        destination.chmod(0o600)
    flags = os.O_WRONLY | os.O_CREAT
    flags |= os.O_TRUNC if force else os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(destination, flags, 0o600)
    except FileExistsError as exc:
        raise ConfigError(f"{destination} already exists; pass --force to overwrite it") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(value + "\n")
    finally:
        if fd != -1:
            os.close(fd)
    destination.chmod(0o600)
    return {
        "mode": "auth",
        "provider": "gemini",
        "path": str(destination),
        "file_env": GEMINI_AUTH_FILE_ENV,
        "shell_export": _shell_export_line(GEMINI_AUTH_FILE_ENV, str(destination)),
    }


def _render_gemini_auth_instructions(path: Path | None = None) -> str:
    destination = (path or default_gemini_auth_path()).expanduser()
    return "\n".join(
        [
            "Code Mower Gemini auth setup",
            f"Credential file: {destination}",
            "",
            "Write the key without putting it in shell history:",
            f"  printf '%s\\n' \"$GEMINI_API_KEY\" | code-mower init auth gemini --from-stdin --path {shlex.quote(str(destination))}",
            "",
            "Then make the file discoverable:",
            f"  {_shell_export_line(GEMINI_AUTH_FILE_ENV, str(destination))}",
            "",
        ]
    )


def _auth_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="code-mower init auth")
    subparsers = parser.add_subparsers(dest="provider", required=True)
    gemini = subparsers.add_parser("gemini")
    gemini.add_argument(
        "--from-stdin",
        action="store_true",
        help="read the Gemini key or GEMINI_API_KEY assignment from stdin",
    )
    gemini.add_argument(
        "--from-env",
        nargs="?",
        const="GEMINI_API_KEY",
        help="read the key from an environment variable, defaulting to GEMINI_API_KEY",
    )
    gemini.add_argument(
        "--path",
        type=Path,
        default=None,
        help="credential file path, defaulting to ~/.config/code-mower/gemini.env",
    )
    gemini.add_argument("--force", action="store_true", help="overwrite an existing file")
    gemini.add_argument("--print-shell", action="store_true", help="print shell export setup")
    gemini.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.provider != "gemini":  # pragma: no cover - argparse guards this.
        raise AssertionError(f"unhandled auth provider: {args.provider}")
    if args.from_stdin and args.from_env:
        print("error: choose either --from-stdin or --from-env", file=sys.stderr)
        return 1
    if not args.from_stdin and not args.from_env:
        text = _render_gemini_auth_instructions(args.path)
        if args.json:
            print(
                json.dumps(
                    {
                        "mode": "auth",
                        "provider": "gemini",
                        "path": str((args.path or default_gemini_auth_path()).expanduser()),
                        "file_env": GEMINI_AUTH_FILE_ENV,
                        "created": False,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(text, end="")
        return 0

    if args.from_stdin:
        source_text = sys.stdin.read()
    else:
        env_name = str(args.from_env)
        if env_name not in GEMINI_AUTH_ENV_NAMES:
            print(
                "error: --from-env must be GEMINI_API_KEY or GOOGLE_API_KEY",
                file=sys.stderr,
            )
            return 1
        source_text = os.environ.get(env_name, "")
        if not source_text:
            print(f"error: {env_name} is not set", file=sys.stderr)
            return 1

    try:
        result = write_gemini_auth_file(source_text, args.path, force=args.force)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps({**result, "created": True}, indent=2, sort_keys=True))
    else:
        print(f"Code Mower Gemini auth file written: {result['path']}")
        if args.print_shell:
            print(result["shell_export"])
        else:
            print(f"Set {GEMINI_AUTH_FILE_ENV} for future shells:")
            print(f"  {result['shell_export']}")
    return 0


def _init_v2(args: argparse.Namespace) -> None:
    from dataclasses import replace

    from code_mower import onboarding_v2, upgrade

    if args.apply and args.dry_run:
        raise ValueError("choose either --dry-run or --apply")
    with_starter_ci = bool(getattr(args, "with_starter_ci", False))
    no_ci_required = bool(getattr(args, "no_ci_required", False))
    if with_starter_ci and no_ci_required:
        raise ValueError("choose either --with-starter-ci or --no-ci-required")
    repo_root = Path.cwd().resolve()
    env = onboarding_v2.detect_repo_environment(repo_root)
    preset = args.preset or onboarding_v2.prompt_preset_selection(
        default="team",
        output=sys.stderr,
        is_interactive=False if args.json else None,
    )
    target = repo_root
    if args.output_dir is not None:
        raw_target = Path(args.output_dir).expanduser()
        if raw_target.is_symlink() or (
            not raw_target.is_absolute() and any(p.is_symlink() for p in raw_target.parents)
        ):
            raise ValueError(f"refusing symlink at output directory: {raw_target}")
        target = raw_target.resolve()
    plan_env = (
        replace(
            env,
            has_security_md=onboarding_v2._has_security_md(target),
            has_root_security_policy=onboarding_v2._has_root_security_policy(target),
        )
        if target != repo_root
        else env
    )
    include_security_md = not getattr(args, "no_security_md", False)
    if args.apply and not args.json and not plan_env.ci_workflows and not with_starter_ci and not no_ci_required:
        choice = onboarding_v2.prompt_missing_ci_choice(
            ecosystem=plan_env.ci_ecosystem,
            output=sys.stderr,
        )
        if choice == "starter":
            with_starter_ci = True
        elif choice == "no_ci":
            no_ci_required = True
    plan = onboarding_v2.build_zero_guesswork_plan(
        plan_env,
        preset=preset,
        workflow_mode="zero_workflow",
        include_security_md=include_security_md,
        ci_required=not no_ci_required,
        with_starter_ci=with_starter_ci,
    )
    mode = "apply" if args.apply else "dry-run"
    workflows = [path for path, _ in plan.workflows_to_write]
    security_md_status = plan.security_md_status
    written: list[str] = []
    if args.apply:
        files = [(plan.policy_path, plan.policy_yml), *plan.workflows_to_write]
        if security_md_status == "planned":
            files.append((plan.security_md_path, plan.security_md_content))
        created_dirs: list[Path] = []
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            for path, _ in files:
                if not path.isprintable() or re.match(r"^[a-zA-Z]:", path):
                    raise ValueError(f"unsafe output path: {path!r}")
                dest = upgrade._validate_managed_path(target, path)
                if dest.exists():
                    raise ConfigError(
                        f"refusing to overwrite existing {path}; remove it or choose a fresh --output-dir"
                    )
            for path, content in files:
                dest = upgrade._validate_managed_path(target, path)
                missing = []
                for parent in dest.parents:
                    if parent.exists():
                        break
                    missing.append(parent)
                for parent in reversed(missing):
                    parent.mkdir()
                    created_dirs.append(parent)
                fd = os.open(dest, flags, 0o644)
                written.append(path)
                try:
                    stream = os.fdopen(fd, "w", encoding="utf-8")
                except BaseException:
                    os.close(fd)
                    raise
                with stream:
                    stream.write(content)
        except BaseException as exc:
            for path in reversed(written):
                with suppress(OSError, upgrade.UpgradeError):
                    upgrade._validate_managed_path(target, path).unlink()
            for parent in reversed(created_dirs):
                with suppress(OSError):
                    parent.rmdir()
            if isinstance(exc, upgrade.UpgradeError):
                raise ConfigError(str(exc)) from exc
            raise
        if plan.security_md_path in written:
            security_md_status = "written"
    if args.json:
        print(
            json.dumps(
                {
                    **plan.to_dict(),
                    "schema": "code_mower.initV2.v1",
                    "mode": mode,
                    "security_md_status": security_md_status,
                    "workflows_to_write": workflows,
                    "written_files": written,
                    "environment": env.to_dict(),
                },
                indent=2,
            )
        )
        return
    print(f"Code Mower init ({mode})  preset={plan.preset}  workflow_mode={plan.workflow_mode}")
    print(f"{'Wrote' if args.apply else 'Preview'} {plan.policy_path} ({len(plan.policy_yml.splitlines())} lines)")
    if not args.apply:
        print(plan.policy_yml.rstrip())
    if security_md_status == "written":
        print(f"Wrote {plan.security_md_path} ({len(plan.security_md_content.splitlines())} lines)")
    elif security_md_status == "planned":
        print(
            f"Preview {plan.security_md_path} "
            f"({len(plan.security_md_content.splitlines())} lines, {len(plan.security_md_content.encode('utf-8'))} bytes)"
        )
    elif security_md_status == "exists":
        print(f"Preserved existing {plan.security_md_path} (not overwritten)")
    else:
        print(f"Skipped {plan.security_md_path} (--no-security-md)")
    print(f"Workflows to write ({len(workflows)}):", *workflows)
    if args.apply and workflows:
        print(f"Wrote {', '.join(workflows)}")
    print(f"Workflows to prune manually ({len(plan.workflows_to_prune)}):", *plan.workflows_to_prune)
    if plan.missing_ci_warning:
        print(f"Warning: {plan.missing_ci_warning}")
        eco = plan.starter_ci_ecosystem or "generic"
        if args.apply:
            print(f"  - Add starter CI ({eco}): add .github/workflows/ci.yml (or run `code-mower init --apply --with-starter-ci --output-dir .code-mower.generated` and copy .github/workflows/ci.yml)")
            print("  - Pure docs/notes repo without CI: add `ci_required: false` to .code-mower/policy.yml")
        else:
            print(f"  - Add starter CI ({eco}): code-mower init --apply --with-starter-ci")
            print("  - Pure docs/notes repo without CI: code-mower init --apply --no-ci-required")
    for index, step in enumerate(plan.next_steps, 1):
        print(f"{index}. {step}")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["auth"]:
        return _auth_main(argv[1:])

    parser = argparse.ArgumentParser(
        prog="code-mower init",
        description=__doc__,
        allow_abbrev=False,
        epilog=(
            "Cold-adopter quickstart (<5 min): "
            "code-mower replay --last 5 (optional; sends local commit diffs to configured reviewer CLIs) "
            "-> code-mower init --apply -> code-mower smoke."
        ),
    )
    parser.add_argument(
        "--preset",
        choices=("solo", "team", "regulated"),
        default=None,
        help="choose a policy preset (default: team)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="preview .code-mower/policy.yml and docs/SECURITY.md without writing files",
    )
    parser.add_argument(
        "--apply", action="store_true", help="write .code-mower/policy.yml and docs/SECURITY.md (when absent)",
    )
    parser.add_argument(
        "--no-security-md",
        action="store_true",
        help="skip scaffolding docs/SECURITY.md threat model template",
    )
    parser.add_argument(
        "--with-starter-ci",
        action="store_true",
        help="write a minimal, SHA-pinned .github/workflows/ci.yml starter workflow",
    )
    parser.add_argument(
        "--no-ci-required",
        action="store_true",
        help="set ci_required: false in .code-mower/policy.yml (for pure docs/notes repos without CI)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="optional output directory for --apply mode (defaults to current repository root)",
    )
    parser.add_argument("--v2", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--zero-workflow", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="emit plan or apply result as JSON")
    args = parser.parse_args(argv)

    try:
        _init_v2(args)
        return 0
    except (ValueError, ConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
