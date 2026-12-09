"""Advisory PR size and complexity guardrails with stacked-PR guidance (#1179)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PR_BUDGET_SCHEMA = "code_mower.prBudget.v1"
DEFAULT_MAX_LOC, DEFAULT_MAX_FILES, DEFAULT_MAX_DIFF_BYTES = 600, 15, 180_000

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_GIT_RE = re.compile(r'^Binary files (.+?) and (b/.+|/dev/null|"b/.+") differ$')
_BINARY_GENERIC_RE = re.compile(r"^Binary files (.+) and (.+) differ$")
_TOKEN_RE = re.compile(r'"(?:\\.|[^"\\])*"|\S+')


def _validate_int(value: object, name: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be {'a positive integer' if minimum == 1 else 'a non-negative integer'}")
    return value


@dataclass(frozen=True)
class PrBudgetThresholds:
    """Configurable advisory size thresholds for a PR diff."""

    max_loc: int = DEFAULT_MAX_LOC
    max_files: int = DEFAULT_MAX_FILES
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES

    def __post_init__(self) -> None:
        for name in ("max_loc", "max_files", "max_diff_bytes"):
            _validate_int(getattr(self, name), name, minimum=1)

    def to_dict(self) -> dict[str, int]:
        return {"max_loc": self.max_loc, "max_files": self.max_files, "max_diff_bytes": self.max_diff_bytes}


@dataclass(frozen=True)
class PrBudgetReport:
    """Advisory PR size and complexity evaluation report."""

    changed_loc: int
    added_lines: int
    deleted_lines: int
    changed_files: int
    diff_bytes: int
    within_budget: bool
    breaches: tuple[str, ...] = ()
    recommendations: tuple[str, ...] = ()
    thresholds: PrBudgetThresholds = field(default_factory=PrBudgetThresholds)

    def __post_init__(self) -> None:
        for name in ("changed_loc", "added_lines", "deleted_lines", "changed_files", "diff_bytes"):
            _validate_int(getattr(self, name), name, minimum=0)
        if self.changed_loc != self.added_lines + self.deleted_lines:
            raise ValueError("changed_loc must equal added_lines + deleted_lines")
        if type(self.within_budget) is not bool:
            raise ValueError("within_budget must be a boolean")
        if not isinstance(self.thresholds, PrBudgetThresholds):
            raise TypeError("thresholds must be a PrBudgetThresholds instance")
        for name in ("breaches", "recommendations"):
            val = getattr(self, name)
            if not isinstance(val, tuple) or not all(isinstance(item, str) for item in val):
                raise TypeError(f"{name} must be a tuple of strings")
        if self.within_budget != (not self.breaches):
            raise ValueError("within_budget must match whether breaches is empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PR_BUDGET_SCHEMA, "advisory": True,
            "changed_loc": self.changed_loc, "added_lines": self.added_lines, "deleted_lines": self.deleted_lines,
            "changed_files": self.changed_files, "diff_bytes": self.diff_bytes, "within_budget": self.within_budget,
            "thresholds": self.thresholds.to_dict(), "breaches": list(self.breaches), "recommendations": list(self.recommendations),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrBudgetReport:
        raw_t = data.get("thresholds")
        thresholds = (
            PrBudgetThresholds(max_loc=raw_t["max_loc"], max_files=raw_t["max_files"], max_diff_bytes=raw_t["max_diff_bytes"])
            if isinstance(raw_t, Mapping) else PrBudgetThresholds()
        )
        raw_b, raw_r = data.get("breaches", ()), data.get("recommendations", ())
        if not isinstance(raw_b, (list, tuple)) or not isinstance(raw_r, (list, tuple)):
            raise TypeError("breaches and recommendations must be lists or tuples")
        return cls(
            changed_loc=data["changed_loc"], added_lines=data["added_lines"], deleted_lines=data["deleted_lines"],
            changed_files=data["changed_files"], diff_bytes=data["diff_bytes"], within_budget=data["within_budget"],
            breaches=tuple(raw_b), recommendations=tuple(raw_r), thresholds=thresholds,
        )


def _norm_path(raw: str, *, prefix: str = "", strip_tab: bool = True) -> str | None:
    cleaned = raw.rstrip("\r\n")
    if strip_tab:
        cleaned = cleaned.split("\t", 1)[0]
    if not cleaned or cleaned == "/dev/null":
        return None
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        cleaned = cleaned[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if prefix and cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix) :]
    return cleaned or None


def _git_header_path(line: str) -> str | None:
    rest = line[11:].rstrip("\r\n")
    if not rest:
        return None
    half = (len(rest) - 1) // 2
    if rest.startswith("a/") and half > 2 and rest[half : half + 3] == " b/" and rest[2:half] == rest[half + 3 :]:
        return rest[2:half]
    if '"' in rest:
        tokens = _TOKEN_RE.findall(rest)
        return _norm_path(tokens[-1], prefix="b/", strip_tab=False) if tokens else None
    if " b/" in rest:
        return _norm_path("b/" + rest.rsplit(" b/", 1)[1], prefix="b/", strip_tab=False)
    parts = rest.split(" ")
    return _norm_path(parts[-1], prefix="b/", strip_tab=False) if parts else None


def compute_diff_budget_metrics(diff_text: str | bytes, *, diff_bytes: int | None = None) -> tuple[int, int, int, int]:
    """Parse a unified diff into `(added_lines, deleted_lines, changed_files, diff_bytes)`."""
    if isinstance(diff_text, bytes):
        measured, text = len(diff_text), diff_text.decode("utf-8", errors="replace")
    elif isinstance(diff_text, str):
        measured, text = len(diff_text.encode("utf-8")), diff_text
    else:
        raise TypeError("diff_text must be str or bytes")
    byte_count = measured if diff_bytes is None else _validate_int(diff_bytes, "diff_bytes", minimum=0)

    norm = text.replace("\r\n", "\n")
    lines = (norm[:-1] if norm.endswith("\n") else norm).split("\n") if norm else []
    added = deleted = old_rem = new_rem = 0
    files: set[str] = set()
    in_git = in_hunk = in_binary = False
    git_new = git_old = git_fb = plain_old = None

    def _flush() -> None:
        nonlocal in_git, git_new, git_old, git_fb
        if in_git and (chosen := git_new or git_old or git_fb):
            files.add(chosen)
        in_git, git_new, git_old, git_fb = False, None, None, None

    for line in lines:
        if in_binary:
            if not line.startswith("diff --git "):
                continue
            in_binary = False
        if in_hunk:
            if line.startswith("\\"):
                continue
            if old_rem > 0 or new_rem > 0:
                if line.startswith("+") and new_rem > 0:
                    added, new_rem = added + 1, new_rem - 1
                    continue
                if line.startswith("-") and old_rem > 0:
                    deleted, old_rem = deleted + 1, old_rem - 1
                    continue
                if (line.startswith(" ") or line == "") and old_rem > 0 and new_rem > 0:
                    old_rem, new_rem = old_rem - 1, new_rem - 1
                    continue
                in_hunk = False
            elif line.startswith(("diff --git ", "@@ ", "--- ", "+++ ", "Binary files ")) or line == "GIT binary patch":
                in_hunk = False
            elif line.startswith(("+", "-", " ")) or line == "":
                added, deleted = added + int(line.startswith("+")), deleted + int(line.startswith("-"))
                continue
            else:
                in_hunk = False
        if line.startswith("diff --git "):
            _flush()
            in_git, in_hunk, plain_old, git_fb = True, False, None, _git_header_path(line)
        elif line == "GIT binary patch":
            in_binary, in_hunk = True, False
        elif (bm := _BINARY_GIT_RE.match(line) or _BINARY_GENERIC_RE.match(line)) is not None:
            in_hunk = False
            p_old = _norm_path(bm.group(1), prefix="a/", strip_tab=False)
            p_new = _norm_path(bm.group(2), prefix="b/", strip_tab=False)
            if in_git:
                git_new, git_old = p_new or git_new, git_old or p_old
            elif chosen := (p_new or p_old):
                files.add(chosen)
        elif (hm := _HUNK_RE.match(line)) is not None:
            in_hunk = True
            old_rem = int(hm.group(2)) if hm.group(2) is not None else 1
            new_rem = int(hm.group(4)) if hm.group(4) is not None else 1
        elif in_git:
            if line.startswith(("rename to ", "copy to ")):
                git_new = _norm_path(line.split(" to ", 1)[1], strip_tab=False) or git_new
            elif line.startswith("+++ "):
                git_new = _norm_path(line[4:], prefix="b/") or git_new
            elif line.startswith("--- ") and git_old is None:
                git_old = _norm_path(line[4:], prefix="a/")
        elif line.startswith("--- "):
            plain_old = _norm_path(line[4:], prefix="a/")
        elif line.startswith("+++ "):
            if chosen := (_norm_path(line[4:], prefix="b/") or plain_old):
                files.add(chosen)
            plain_old = None
    _flush()
    return (added, deleted, len(files), byte_count)


def evaluate_pr_budget(
    *, added_lines: int, deleted_lines: int, changed_files: int, diff_bytes: int, thresholds: PrBudgetThresholds | None = None
) -> PrBudgetReport:
    """Evaluate PR diff metrics against advisory thresholds and emit stacked-PR guidance."""
    added, deleted = _validate_int(added_lines, "added_lines", minimum=0), _validate_int(deleted_lines, "deleted_lines", minimum=0)
    files, nbytes = _validate_int(changed_files, "changed_files", minimum=0), _validate_int(diff_bytes, "diff_bytes", minimum=0)
    limits = PrBudgetThresholds() if thresholds is None else thresholds
    if not isinstance(limits, PrBudgetThresholds):
        raise TypeError("thresholds must be a PrBudgetThresholds instance")
    changed_loc, breaches, recommendations = added + deleted, [], []
    if changed_loc > limits.max_loc:
        breaches.append(f"changed LOC ({changed_loc}) exceeds advisory budget ({limits.max_loc})")
        recommendations.append(
            f"Split into sequential stacked PRs (<= {limits.max_loc} changed LOC each, "
            "e.g., schema/core -> wiring/CLI -> tests/UI) so independent audits converge in 1-2 rounds."
        )
    if files > limits.max_files:
        breaches.append(f"changed files ({files}) exceeds advisory budget ({limits.max_files})")
        recommendations.append(
            f"Slice changes vertically by subsystem or module to stay within <= {limits.max_files} files per PR and keep review scope focused."
        )
    if nbytes > limits.max_diff_bytes:
        breaches.append(f"diff size ({nbytes} bytes) exceeds advisory budget ({limits.max_diff_bytes} bytes)")
        recommendations.append(
            f"Keep each PR diff under {limits.max_diff_bytes} bytes by separating generated artifacts, fixtures, or large refactors into prerequisite stacked PRs."
        )
    return PrBudgetReport(
        changed_loc=changed_loc, added_lines=added, deleted_lines=deleted, changed_files=files, diff_bytes=nbytes,
        within_budget=not breaches, breaches=tuple(breaches), recommendations=tuple(recommendations), thresholds=limits,
    )


def format_pr_budget_summary(report: PrBudgetReport) -> str:
    """Render a concise plain-English advisory PR budget summary."""
    if not isinstance(report, PrBudgetReport):
        raise TypeError("report must be a PrBudgetReport instance")
    t = report.thresholds
    lines = [
        f"PR budget (advisory): {'WITHIN BUDGET' if report.within_budget else 'EXCEEDED'} ("
        f"{report.changed_loc} LOC [+{report.added_lines}/-{report.deleted_lines}] {'<=' if report.changed_loc <= t.max_loc else '>'} {t.max_loc}, "
        f"{report.changed_files} file(s) {'<=' if report.changed_files <= t.max_files else '>'} {t.max_files}, "
        f"{report.diff_bytes} bytes {'<=' if report.diff_bytes <= t.max_diff_bytes else '>'} {t.max_diff_bytes})"
    ]
    if report.breaches:
        lines.extend(["Breaches:", *(f"  - {item}" for item in report.breaches)])
    if report.recommendations:
        lines.extend(["Recommendations:", *(f"  - {item}" for item in report.recommendations)])
    return "\n".join(lines) + "\n"
