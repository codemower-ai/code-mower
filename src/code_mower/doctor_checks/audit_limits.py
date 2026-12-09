"""Doctor checks for audit budget and diff limits."""

from __future__ import annotations

import contextlib
from pathlib import Path
import re
import statistics
import subprocess
import threading
from typing import Any, Mapping

from code_mower import audit_limits as code_mower_audit_limits
from code_mower import pr_budget as code_mower_pr_budget

from .github_api import _github_api_list
from .models import STATUS_PASS, STATUS_SKIP, STATUS_WARN, DoctorCheck
from .privacy import auth_probe_output_detail

DEFAULT_PR_DIFF_SAMPLE_LIMIT = 20
_DEFAULT_BASE_REF = "origin/main"
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_~.-]{0,199}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_GIT_ARGS = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
    "-c", "core.quotePath=true",
)
_DIFF_FLAGS = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--ignore-submodules=none")


def check_effective_audit_limits(config: Mapping[str, Any]) -> DoctorCheck:
    settings = code_mower_audit_limits.audit_limits_from_config(config)
    return DoctorCheck(
        name="config.audit_limits",
        status=STATUS_PASS,
        message=(
            "audit limits: "
            f"budget={settings.budget_description}; "
            f"max_diff_bytes={settings.max_diff_bytes}; "
            f"max_diff_hard_limit_bytes={settings.max_diff_hard_limit_bytes}"
        ),
        detail={
            "budget_usd": settings.budget_usd,
            "budget_description": settings.budget_description,
            "max_diff_bytes": settings.max_diff_bytes,
            "max_diff_hard_limit_bytes": settings.max_diff_hard_limit_bytes,
        },
    )


def _pull_request_diff_bytes(
    *,
    gh_path: str,
    slug: str,
    number: int,
    http_timeout: int,
) -> tuple[int | None, dict[str, Any]]:
    command = [
        gh_path,
        "api",
        f"repos/{slug}/pulls/{number}",
        "-H",
        "Accept: application/vnd.github.v3.diff",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=http_timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, {"error_type": exc.__class__.__name__}
    output = completed.stdout or completed.stderr or b""
    detail: dict[str, Any] = {
        "returncode": completed.returncode,
        **auth_probe_output_detail(output.decode("utf-8", errors="replace")),
    }
    if completed.returncode != 0:
        return None, detail
    return len(completed.stdout or b""), detail


def check_recent_pr_diff_median(
    *,
    gh_path: str,
    slug: str,
    hard_limit_bytes: int,
    http_timeout: int,
    sample_limit: int = DEFAULT_PR_DIFF_SAMPLE_LIMIT,
) -> DoctorCheck:
    bounded_limit = max(1, min(sample_limit, 50))
    pulls, pulls_detail = _github_api_list(
        gh_path,
        f"repos/{slug}/pulls?state=all&sort=updated&direction=desc&per_page={bounded_limit}",
        http_timeout=http_timeout,
    )
    if pulls is None:
        return DoctorCheck(
            name="github.audit_diff_median",
            status=STATUS_WARN,
            message=f"could not sample recent PR diff sizes for {slug}",
            detail={"repo": slug, **pulls_detail},
            remediation=(
                "Verify gh auth can read pull requests, then rerun "
                "`code-mower doctor --github`."
            ),
        )

    numbers: list[int] = []
    for item in pulls:
        if not isinstance(item, Mapping):
            continue
        raw_number = item.get("number")
        if isinstance(raw_number, bool):
            continue
        try:
            number = int(raw_number)
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.append(number)

    diff_bytes: list[int] = []
    failed_numbers: list[int] = []
    for number in numbers:
        size, _detail = _pull_request_diff_bytes(
            gh_path=gh_path,
            slug=slug,
            number=number,
            http_timeout=http_timeout,
        )
        if size is None:
            failed_numbers.append(number)
            continue
        diff_bytes.append(size)

    if not numbers:
        return DoctorCheck(
            name="github.audit_diff_median",
            status=STATUS_PASS,
            message=f"{slug} has no recent PRs to sample for diff limits",
            detail={
                "repo": slug,
                "sampled_prs": 0,
                "hard_limit_bytes": hard_limit_bytes,
            },
        )
    if not diff_bytes:
        return DoctorCheck(
            name="github.audit_diff_median",
            status=STATUS_WARN,
            message=f"could not read any sampled PR diffs for {slug}",
            detail={
                "repo": slug,
                "sampled_prs": 0,
                "attempted_prs": numbers,
                "failed_prs": failed_numbers,
                "hard_limit_bytes": hard_limit_bytes,
            },
            remediation=(
                "Verify gh auth can read pull request diffs, then rerun "
                "`code-mower doctor --github`."
            ),
        )

    median_bytes = int(statistics.median(diff_bytes))
    detail = {
        "repo": slug,
        "sampled_prs": len(diff_bytes),
        "attempted_prs": numbers,
        "failed_prs": failed_numbers,
        "median_diff_bytes": median_bytes,
        "max_sampled_diff_bytes": max(diff_bytes),
        "hard_limit_bytes": hard_limit_bytes,
    }
    if median_bytes > hard_limit_bytes:
        return DoctorCheck(
            name="github.audit_diff_median",
            status=STATUS_WARN,
            message=(
                f"{slug} median sampled PR diff is {median_bytes} bytes, "
                f"above audit hard limit {hard_limit_bytes} bytes"
            ),
            detail=detail,
            remediation=(
                "Raise audit.max_diff_hard_limit_bytes in code-mower.yml or "
                "split unusually large PRs before relying on local audit gates."
            ),
        )
    return DoctorCheck(
        name="github.audit_diff_median",
        status=STATUS_PASS,
        message=(
            f"{slug} median sampled PR diff is {median_bytes} bytes, "
            f"within audit hard limit {hard_limit_bytes} bytes"
        ),
        detail=detail,
    )


def check_local_pr_budget(
    repo_root: Path | str = ".",
    *,
    base_ref: str = _DEFAULT_BASE_REF,
    thresholds: code_mower_pr_budget.PrBudgetThresholds | None = None,
    timeout: int = 30,
) -> DoctorCheck:
    """Advisory local branch PR size check for `code-mower doctor --pr-budget`."""
    if thresholds is not None and not isinstance(thresholds, code_mower_pr_budget.PrBudgetThresholds):
        raise TypeError("thresholds must be a PrBudgetThresholds instance")
    safe_base = base_ref.strip() if isinstance(base_ref, str) else ""
    if (
        not safe_base
        or _SAFE_GIT_REF_RE.fullmatch(safe_base) is None
        or ".." in safe_base
        or "//" in safe_base
        or safe_base.endswith("/")
        or any(seg.startswith(".") or seg.endswith((".", ".lock")) for seg in safe_base.split("/"))
    ):
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: invalid base git ref")
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: directory unavailable")

    def _git(cwd: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(["git", *_SAFE_GIT_ARGS, *args], cwd=cwd, capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None

    top = _git(root, ("rev-parse", "--show-toplevel"))
    top_text = top.stdout.decode("utf-8", errors="replace").strip() if top and top.returncode == 0 else ""
    if not top_text:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: not inside a git repository")
    toplevel = Path(top_text).resolve()
    head_p = _git(toplevel, ("rev-parse", "--verify", "HEAD^{commit}"))
    base_p = _git(toplevel, ("rev-parse", "--verify", "--end-of-options", f"{safe_base}^{{commit}}"))
    head_sha = head_p.stdout.decode("utf-8", errors="replace").strip().lower() if head_p and head_p.returncode == 0 else ""
    base_sha = base_p.stdout.decode("utf-8", errors="replace").strip().lower() if base_p and base_p.returncode == 0 else ""
    if _HEX_SHA_RE.fullmatch(head_sha) is None or _HEX_SHA_RE.fullmatch(base_sha) is None:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message=f"PR budget check skipped: git ref '{safe_base}' or HEAD unavailable")

    diff_range = f"{base_sha}...{head_sha}"
    numstat = _git(toplevel, (*_DIFF_FLAGS, "--numstat", diff_range))
    if numstat is None or numstat.returncode != 0:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: unable to compute local git diff")
    added = deleted = files = 0
    for line in numstat.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t", 2)
        if line.strip() and len(parts) >= 3:
            files += 1
            added += int(parts[0]) if parts[0].isdigit() else 0
            deleted += int(parts[1]) if parts[1].isdigit() else 0
    if files == 0:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message=f"PR budget check skipped: no local diff against {safe_base}")

    try:
        proc = subprocess.Popen(["git", *_SAFE_GIT_ARGS, *_DIFF_FLAGS, diff_range], cwd=toplevel, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: failed to stream git diff")
    assert proc.stdout is not None
    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        with contextlib.suppress(OSError):
            proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    diff_bytes = 0
    try:
        while chunk := proc.stdout.read(65536):
            diff_bytes += len(chunk)
    finally:
        timer.cancel()
        if timer.is_alive():
            timer.join(timeout=2)
        proc.stdout.close()
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
            rc = -1
    if timed_out.is_set() or rc != 0:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_SKIP, message="PR budget check skipped: git diff size check failed or timed out")

    report = code_mower_pr_budget.evaluate_pr_budget(
        added_lines=added, deleted_lines=deleted, changed_files=files, diff_bytes=diff_bytes, thresholds=thresholds,
    )
    summary = code_mower_pr_budget.format_pr_budget_summary(report)
    if report.within_budget:
        return DoctorCheck(name="runtime.pr_budget", status=STATUS_PASS, message=summary.strip(), detail={"base_ref": safe_base, "pr_budget": report.to_dict()})
    return DoctorCheck(
        name="runtime.pr_budget", status=STATUS_WARN, message=summary.splitlines()[0],
        detail={"base_ref": safe_base, "pr_budget": report.to_dict()}, remediation=" ".join(report.recommendations),
    )
