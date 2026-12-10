#!/usr/bin/env python3
"""Single-command repository workflow upgrade preserving repo customizations."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import config as cm_config
from . import migration as cm_migration
from . import workflow_actionlint as wf_lint

UPGRADE_REPORT_SCHEMA = "code_mower.upgradeReport.v1"
EXIT_OK, EXIT_DRIFT, EXIT_ERROR = 0, 1, 2
PIN_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
SAFE_REPO_URL_RE = re.compile(r"(?:https://|git@)[A-Za-z0-9._:/@-]{1,256}")
STANDALONE_REPO_URL_KEY = "CODE_MOWER_STANDALONE_REPO_URL"
STANDALONE_REF_KEY = cm_migration.STANDALONE_PIN_REF_KEY
APP_TOKEN_MARKERS = ("CODE_MOWER_APP_ID", "CODE_MOWER_APP_PRIVATE_KEY")
APP_TOKEN_ACTION = "create-github-app-token"


class UpgradeError(RuntimeError):
    """Fail-closed error for invalid config, paths, pin refs, or workflow lint."""

    def __init__(self, msg: str, *, config_valid: bool = False, actionlint: str = "skipped") -> None:
        super().__init__(msg)
        self.config_valid, self.actionlint = config_valid, actionlint


def _validate_pin_ref(raw_ref: str) -> str:
    if (not raw_ref or raw_ref != raw_ref.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_ref)
            or not PIN_REF_RE.fullmatch(raw_ref) or ".." in raw_ref or "//" in raw_ref
            or raw_ref.endswith("/") or cm_migration._is_standalone_pin_placeholder(raw_ref)):
        raise UpgradeError(f"invalid --pin ref: {raw_ref!r}")
    return raw_ref


def _validate_managed_path(repo_root: Path, rel_path: str) -> Path:
    path_obj = Path(rel_path)
    if (not rel_path or "\\" in rel_path or any(ord(c) < 32 or ord(c) == 127 for c in rel_path)
            or path_obj.is_absolute() or not path_obj.parts or any(p in {"", ".", ".."} for p in path_obj.parts)):
        raise UpgradeError(f"unsafe managed path: {rel_path!r}")
    cur = repo_root
    for part in path_obj.parts:
        cur = cur / part
        if cur.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}")
    if cur.exists() and cur.is_dir():
        raise UpgradeError(f"managed path is a directory, expected file: {rel_path}")
    try:
        cur.resolve().relative_to(repo_root)
    except ValueError as exc:
        raise UpgradeError(f"managed path escapes repo root: {rel_path}") from exc
    return cur


def _read_utf8(path: Path, rel_path: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UpgradeError(f"cannot read UTF-8 file {rel_path}: {exc}", config_valid=True) from exc


def _resolve_config_path(repo_root: Path, config_arg: str | None) -> tuple[Path, str | None]:
    if config_arg is None:
        path = _validate_managed_path(repo_root, "code-mower.yml")
        if not path.is_file():
            raise UpgradeError("missing code-mower.yml; run `code-mower init` first or pass --config")
        return path, "code-mower.yml"
    cand = Path(config_arg).expanduser()
    if not cand.is_absolute() and ".." not in cand.parts and ((repo_root / cand).exists() or (repo_root / cand).is_symlink()):
        return _validate_managed_path(repo_root, cand.as_posix()), cand.as_posix()
    if cand.is_symlink() or not cand.is_file():
        raise UpgradeError(f"invalid or missing config path: {config_arg}")
    resolved = cand.resolve()
    try:
        rel = resolved.relative_to(repo_root).as_posix()
    except ValueError:
        return resolved, None
    return _validate_managed_path(repo_root, rel), rel


def _detect_builders(repo_root: Path, cfg: Mapping[str, Any], builders_arg: str | None, init_mod: Any) -> tuple[str, ...]:
    if builders_arg is not None:
        try:
            return tuple(init_mod._parse_builder_lanes(builders_arg)) if builders_arg.strip() else ()
        except cm_config.ConfigError as exc:
            raise UpgradeError(str(exc), config_valid=True) from exc
    owner = cfg.get("owner_surface")
    detected = [str(i).strip() for i in owner["lane_runner_builders"] if str(i).strip()] if isinstance(owner, Mapping) and isinstance(owner.get("lane_runner_builders"), list) else []
    repo_only = [{"path": p, "classification": "repo-only"} for p in sorted(cm_migration.SETUP_DRIFT_BUILDER_PATHS) if _validate_managed_path(repo_root, p).is_file()]
    detected.extend(str(x) for x in (cm_migration._setup_drift_builder_hint(files=repo_only, builders_supplied=False).get("suggested_builders") or ()))
    if _validate_managed_path(repo_root, "docs/lanes/devin.md").is_file():
        detected.append("devin")
    return tuple(dict.fromkeys(detected))


def _detect_standalone_pin(repo_root: Path, pin_arg: str | None) -> tuple[str | None, str | None, bool]:
    existing_url, existing_ref = None, ""
    pin_rel = cm_migration.STANDALONE_PIN_RELATIVE_PATH
    pin_path = _validate_managed_path(repo_root, pin_rel)
    if pin_path.is_file():
        pin_text = _read_utf8(pin_path, pin_rel)
        if (m := re.search(rf"^\s*{STANDALONE_REPO_URL_KEY}\s*=\s*['\"]?([^'\"\n#]+)", pin_text, re.M)) and "/OWNER/" not in m.group(1) and SAFE_REPO_URL_RE.fullmatch(m.group(1).strip()):
            existing_url = m.group(1).strip()
        existing_ref = cm_migration._parse_standalone_pin_ref(pin_text)
    if pin_arg is not None:
        return _validate_pin_ref(pin_arg), existing_url, bool(existing_url)
    if existing_ref and not cm_migration._is_standalone_pin_placeholder(existing_ref):
        return _validate_pin_ref(existing_ref), existing_url, True
    wf_dir = repo_root / ".github" / "workflows"
    if not (repo_root / ".github").is_symlink() and not wf_dir.is_symlink() and wf_dir.is_dir():
        for wf in sorted(wf_dir.glob("*.yml")):
            if not wf.is_symlink() and wf.is_file() and (ref := cm_migration._parse_standalone_pin_ref(_read_utf8(wf, wf.name))) and not cm_migration._is_standalone_pin_placeholder(ref):
                return _validate_pin_ref(ref), existing_url, True
    return None, existing_url, bool(existing_url)


def _step_blocks(lines: Sequence[str]) -> list[tuple[int, int, int]]:
    spans, idx = [], 0
    while idx < len(lines):
        if not (m := re.match(r"^(\s+)-\s+", lines[idx])):
            idx += 1
            continue
        ind, start, idx = len(m.group(1)), idx, idx + 1
        while idx < len(lines) and (not lines[idx].strip() or len(lines[idx]) - len(lines[idx].lstrip(" ")) > ind):
            idx += 1
        end = idx
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        spans.append((ind, start, end))
    return spans


def _with_kv(lines: Sequence[str]) -> tuple[int, int, dict[str, str]]:
    w_ind, kv, end = None, {}, len(lines)
    for idx, ln in enumerate(lines):
        if not (s := ln.strip()) or s.startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if w_ind is None:
            w_ind = ind if s == "with:" else None
        elif ind <= w_ind:
            end = idx
            break
        elif ":" in s:
            kv[s.partition(":")[0].strip()] = s
    return (-1 if w_ind is None else end), (w_ind or 0), kv


def _preserve_github_app_token_step(existing: str, generated: str) -> tuple[str, bool]:
    if not all(m in existing for m in APP_TOKEN_MARKERS):
        return generated, False
    ex_lines = existing.splitlines()
    blocks = [(i, ex_lines[s:e]) for i, s, e in _step_blocks(ex_lines) if any(m in "\n".join(ex_lines[s:e]) for m in (*APP_TOKEN_MARKERS, APP_TOKEN_ACTION))]
    if not blocks:
        return generated, False
    gen_lines, nl = generated.splitlines(), ("\n" if generated.endswith("\n") else "")
    if all(m in generated for m in APP_TOKEN_MARKERS):
        ex_apps = [b for _, b in blocks if APP_TOKEN_ACTION in "\n".join(b)]
        gen_apps = [(s, e) for _, s, e in _step_blocks(gen_lines) if APP_TOKEN_ACTION in "\n".join(gen_lines[s:e])]
        for ex_blk, (s, e) in reversed(list(zip(ex_apps, gen_apps, strict=False))):
            end_rel, w_ind, have = _with_kv(gen_lines[s:e])
            if end_rel >= 0 and (add := [f"{' ' * (w_ind + 2)}{v}" for k, v in _with_kv(ex_blk)[2].items() if k not in have and not k.startswith("permission-")]):
                gen_lines[s + end_rel : s + end_rel] = add
        return "\n".join(gen_lines) + nl, True
    if not (spans := _step_blocks(gen_lines)):
        return generated, False
    t_ind, first_s, first_e = spans[0]
    ins = first_e + 1 if "actions/checkout" in "\n".join(gen_lines[first_s:first_e]) else first_s
    injected, app_id = [], ""
    for s_ind, blk in blocks:
        d, btxt = t_ind - s_ind, "\n".join(blk)
        if APP_TOKEN_ACTION in btxt and (m_id := re.search(r"^\s*id:\s*([A-Za-z0-9_-]+)\s*$", btxt, re.M)):
            app_id = m_id.group(1)
        injected.extend(("" if not ln.strip() else ((" " * d) + ln if d >= 0 else ln[min(-d, len(ln) - len(ln.lstrip(" "))) :])) for ln in blk)
        injected.append("")
    out = "\n".join(gen_lines[:ins] + injected + gen_lines[ins:]) + nl
    if app_id:
        out = re.sub(r"(GH_TOKEN|GITHUB_TOKEN):\s*\$\{\{\s*github\.token\s*\}\}", rf"\1: ${{{{ steps.{app_id}.outputs.token || github.token }}}}", out)
    return out, True


def _atomic_write(repo_root: Path, rel_path: str, text: str, mode: int) -> None:
    target = _validate_managed_path(repo_root, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, prefix=".code-mower-upgrade-", suffix=".tmp", delete=False) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            tmp_path = Path(f.name)
        os.chmod(tmp_path, mode)
        if target.is_symlink():
            raise UpgradeError(f"refusing symlink at managed path: {rel_path}", config_valid=True)
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def run_upgrade(
    *, repo: str | Path = ".", config: str | None = None, profile: str | None = None, pin: str | None = None,
    builders: str | None = None, dry_run: bool = False, check: bool = False, no_actionlint: bool = False,
) -> tuple[dict[str, Any], int]:
    mode, raw_repo = ("check" if check else ("dry-run" if dry_run else "apply")), Path(repo).expanduser()
    if raw_repo.is_symlink() or not raw_repo.is_dir():
        raise UpgradeError(f"invalid or symlinked repo root: {raw_repo}")
    repo_root = raw_repo.resolve()
    config_path, config_rel = _resolve_config_path(repo_root, config)
    try:
        loaded_cfg = cm_config.load_config(config_path)
    except cm_config.ConfigError as exc:
        raise UpgradeError(f"invalid config: {exc}") from exc
    if issues := cm_config.validate_config(loaded_cfg):
        raise UpgradeError(f"invalid config:\n{cm_config._format_issues(issues)}")
    profiles = loaded_cfg.get("profiles")
    if not isinstance(profiles, Mapping) or not profiles:
        raise UpgradeError("config defines no profiles")
    profile_id = profile if profile is not None else ("recommended" if "recommended" in profiles else str(next(iter(profiles))))
    if profile_id not in profiles:
        raise UpgradeError(f"unknown profile {profile_id!r}", config_valid=True)
    init_mod = cm_migration._load_init_module()
    builder_lanes = _detect_builders(repo_root, loaded_cfg, builders, init_mod)
    pin_ref, existing_url, pin_preserved = _detect_standalone_pin(repo_root, pin)
    try:
        plan = init_mod.render_init_plan(loaded_cfg, profile_id=profile_id, config_path=str(config_path), builders=builder_lanes, repo_root=repo_root, source_kind="explicit_repository_config")
    except cm_config.ConfigError as exc:
        raise UpgradeError(str(exc), config_valid=True) from exc
    generated_map = cm_migration._generated_setup_files_from_plan(plan, source_root=init_mod._repo_root().resolve(), code_mower_init=init_mod)
    modes = {str(e["path"]): (0o755 if str(e["path"]).endswith(".sh") or e.get("mode") == "0755" else 0o644) for e in plan.data["generated_files"]}
    skip_paths = {init_mod.ADOPTION_CONFIG_PATH, *([config_rel] if config_rel else [])}
    preserved = {config_rel or init_mod.ADOPTION_CONFIG_PATH, *(["standalone_pin"] if pin_preserved else [])}
    planned_files, workflows, writes, counts = [], [], [], {"created": 0, "updated": 0, "unchanged": 0}
    for rel_path in sorted(p for p in generated_map if p not in skip_paths):
        if (rendered := generated_map[rel_path]) is None:
            raise UpgradeError(f"failed to materialize managed file: {rel_path}", config_valid=True)
        target = _validate_managed_path(repo_root, rel_path)
        existing = _read_utf8(target, rel_path) if target.is_file() else None
        if rel_path == cm_migration.STANDALONE_PIN_RELATIVE_PATH:
            if existing_url:
                rendered = re.sub(rf"(?m)^{STANDALONE_REPO_URL_KEY}=.*$", lambda _m: f'{STANDALONE_REPO_URL_KEY}="{existing_url}"', rendered)
            if pin_ref:
                rendered = re.sub(rf"(?m)^{STANDALONE_REF_KEY}=.*$", lambda _m: f'{STANDALONE_REF_KEY}="{pin_ref}"', rendered)
        if existing is not None and wf_lint.is_github_workflow_path(rel_path):
            rendered, app_ok = _preserve_github_app_token_step(existing, rendered)
            if app_ok:
                preserved.add("github_app_token_step")
        if wf_lint.is_github_workflow_path(rel_path):
            workflows.append(wf_lint.GeneratedWorkflow(path=rel_path, text=rendered))
        if existing is None:
            status, added, removed = "create", len(rendered.splitlines()), 0
        elif existing == rendered:
            status, added, removed = "unchanged", 0, 0
        else:
            diff = [ln for ln in difflib.unified_diff(existing.splitlines(True), rendered.splitlines(True), lineterm="\n", n=0) if not ln.startswith(("+++", "---", "@@"))]
            status, added, removed = "update", sum(ln.startswith("+") for ln in diff), sum(ln.startswith("-") for ln in diff)
        counts[{"create": "created", "update": "updated", "unchanged": "unchanged"}[status]] += 1
        if status != "unchanged":
            writes.append((rel_path, rendered, modes.get(rel_path, 0o644)))
        planned_files.append({"path": rel_path, "status": status, "added_lines": added, "removed_lines": removed})
    lint_status = "skipped_by_flag"
    if not no_actionlint:
        try:
            wf_lint.run_actionlint_on_workflows(workflows)
            lint_status = "passed"
        except wf_lint.WorkflowLintUnavailable:
            lint_status = "skipped_not_installed"
        except wf_lint.WorkflowLintError as exc:
            raise UpgradeError(str(exc), config_valid=True, actionlint="failed") from exc
    if mode == "apply":
        for rel_path, text, file_mode in writes:
            _atomic_write(repo_root, rel_path, text, file_mode)
    has_changes = bool(counts["created"] or counts["updated"])
    return {
        "schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "status": "drift" if (mode == "check" and has_changes) else "ok",
        "repo_root": str(repo_root), "pin_ref": pin_ref, "builders": list(builder_lanes),
        "preserved_customizations": sorted(preserved), "summary": counts, "files": planned_files,
        "validation": {"config_valid": True, "actionlint": lint_status},
    }, (EXIT_DRIFT if (mode == "check" and has_changes) else EXIT_OK)


def render_upgrade_text(report: Mapping[str, Any]) -> str:
    s, v, changed = report["summary"], report["validation"], [f for f in report["files"] if f["status"] != "unchanged"]
    next_map = {
        "apply": "review `git diff` and open a single repo-level PR with these upgraded files.",
        "dry-run": "rerun without --dry-run to apply, then review `git diff` and open a single repo-level PR.",
        "check": "run `code-mower upgrade` to apply, then review `git diff` and open a single repo-level PR.",
    }
    return "\n".join([
        f"Code Mower upgrade ({report['mode']})", f"Repo: {report['repo_root']}",
        f"Builders: {', '.join(report['builders']) or 'none'}", f"Pin ref: {report['pin_ref'] or 'none'}",
        f"Preserved: {', '.join(report['preserved_customizations']) or 'none'}",
        f"Validation: config={'valid' if v['config_valid'] else 'invalid'}, actionlint={v['actionlint']}",
        f"Summary: {s['created']} created, {s['updated']} updated, {s['unchanged']} unchanged",
        *(f"  {f['status'].upper()} {f['path']} (+{f['added_lines']}/-{f['removed_lines']})" for f in changed),
        f"Next: {next_map[report['mode']] if changed else 'repository is already up to date; no changes needed.'}",
    ]) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="code-mower upgrade", description="Upgrade managed Code Mower workflows while preserving custom repo config.")
    for flag, default, h in (("--repo", ".", "Target repo root"), ("--config", None, "Path to code-mower.yml"), ("--profile", None, "Profile to render"), ("--pin", None, "Standalone version tag or commit SHA"), ("--builders", None, "Comma-separated builder lanes")):
        p.add_argument(flag, default=default, help=h)
    mg = p.add_mutually_exclusive_group()
    mg.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    mg.add_argument("--check", action="store_true", help="Exit 1 on drift without modifying disk")
    p.add_argument("--json", action="store_true", help="Emit JSON report")
    p.add_argument("--no-actionlint", action="store_true", help="Skip actionlint validation")
    args = p.parse_args(argv)
    mode = "check" if args.check else ("dry-run" if args.dry_run else "apply")
    try:
        report, code = run_upgrade(repo=args.repo, config=args.config, profile=args.profile, pin=args.pin, builders=args.builders, dry_run=args.dry_run, check=args.check, no_actionlint=args.no_actionlint)
    except (UpgradeError, OSError) as exc:
        cfg_ok, lint_st = (exc.config_valid, exc.actionlint) if isinstance(exc, UpgradeError) else (False, "skipped")
        if args.json:
            print(json.dumps({"schema": UPGRADE_REPORT_SCHEMA, "mode": mode, "status": "error", "error": str(exc), "validation": {"config_valid": cfg_ok, "actionlint": lint_st}}, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_upgrade_text(report), end="\n" if args.json else "")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
