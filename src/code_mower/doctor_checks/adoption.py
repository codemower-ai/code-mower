"""Repository target resolution helpers for doctor checks."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Mapping


OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def normalize_repo_slug(value: str, *, option: str = "--repo") -> str:
    """Return a validated GitHub owner/repo slug."""

    slug = value.strip().strip("/")
    if not OWNER_REPO_RE.fullmatch(slug):
        raise ValueError(f"{option} expects an OWNER/REPO slug")
    return slug


def repo_slug_from_remote(remote_url: str) -> str:
    """Extract owner/repo from common GitHub remote URL forms."""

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
    remote = remote.rstrip("/").removesuffix(".git")
    parts = remote.split("/")
    if len(parts) != 2:
        return ""
    slug = f"{parts[0]}/{parts[1]}"
    return slug if OWNER_REPO_RE.fullmatch(slug) else ""


def detect_repo_slug(repo_path: Path, *, git_bin: str = "git") -> str:
    """Detect the current checkout's GitHub owner/repo slug."""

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
    return repo_slug_from_remote(completed.stdout)


def config_with_repository_target(
    config: Mapping[str, Any],
    repo_slug: str,
) -> Mapping[str, Any]:
    """Return a config copy whose GitHub checks target repo_slug."""

    repositories = [
        repo for repo in config.get("repositories") or [] if isinstance(repo, Mapping)
    ]
    target_norm = repo_slug.strip().lower()
    declared_repo = next(
        (repo for repo in repositories if str(repo.get("slug") or "").strip().lower() == target_norm),
        None,
    )
    source_repo = (
        declared_repo
        if declared_repo is not None
        else (repositories[0] if repositories else {})
    )
    default_branch = str(source_repo.get("default_branch") or "main")
    local_path_env = str(source_repo.get("local_path_env") or "")
    target: dict[str, str] = {"slug": repo_slug, "default_branch": default_branch}
    if local_path_env:
        target["local_path_env"] = local_path_env
    updated: dict[str, Any] = {**dict(config), "repositories": [target]}
    if declared_repo is None:
        updated.pop("branch_protection", None)
        updated.pop("gate", None)
    if declared_repo is None and isinstance(updated.get("owner_surface"), Mapping):
        updated["owner_surface"] = {
            key: value
            for key, value in updated["owner_surface"].items()
            if key not in {"gate_app_id", "owner_login"}
        }
    return updated


__all__ = [
    "OWNER_REPO_RE",
    "config_with_repository_target",
    "detect_repo_slug",
    "normalize_repo_slug",
    "repo_slug_from_remote",
]
