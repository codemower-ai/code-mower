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
_GIT_ESCAPES: dict[str, int] = {
    "a": 0x07, "b": 0x08, "f": 0x0C, "n": 0x0A, "r": 0x0D, "t": 0x09, "v": 0x0B, '"': 0x22, "\\": 0x5C,
}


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


def _unquote_git_path(text: str) -> str:
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        return text
    inner, out, i = text[1:-1], bytearray(), 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in _GIT_ESCAPES:
                out.append(_GIT_ESCAPES[nxt])
                i += 2
            elif i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                out.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
            else:
                out.extend(nxt.encode("utf-8", errors="surrogateescape"))
                i += 2
        else:
            out.extend(inner[i].encode("utf-8", errors="surrogateescape"))
            i += 1
    return out.decode("utf-8", errors="surrogateescape")


def _norm_path(raw: str, *, strip_tab: bool = True) -> str | None:
    cleaned = raw.rstrip("\r\n")
    if strip_tab:
        cleaned = cleaned.split("\t", 1)[0]
    if not cleaned or cleaned == "/dev/null":
        return None
    return _unquote_git_path(cleaned) or None


def compute_diff_budget_metrics(diff_text: str | bytes, *, diff_bytes: int | None = None) -> tuple[int, int, int, int]:
    """Parse a unified diff into `(added_lines, deleted_lines, changed_files, diff_bytes)`."""
    if isinstance(diff_text, bytes):
        text = diff_text.decode("utf-8", errors="surrogateescape")
        byte_count = len(diff_text) if diff_bytes is None else _validate_int(diff_bytes, "diff_bytes", minimum=0)
    elif isinstance(diff_text, str):
        text = diff_text
        byte_count = (
            len(diff_text.encode("utf-8", errors="surrogateescape"))
            if diff_bytes is None
            else _validate_int(diff_bytes, "diff_bytes", minimum=0)
        )
    else:
        raise TypeError("diff_text must be str or bytes")

    norm = text.replace("\r\n", "\n")
    lines = (norm[:-1] if norm.endswith("\n") else norm).split("\n") if norm else []
    added = deleted = old_rem = new_rem = 0
    files: set[tuple[str, ...]] = set()
    plain_entries: list[tuple[str | None, str | None]] = []
    in_git = in_hunk = in_binary = False
    git_header = git_from = git_to = plain_old = None

    def _flush_git() -> None:
        nonlocal in_git, git_header, git_from, git_to
        if in_git and git_header:
            files.add(("git", git_header, git_from or "", git_to or ""))
        in_git, git_header, git_from, git_to = False, None, None, None

    def _parse_binary_paths(raw_line: str) -> tuple[str | None, str | None]:
        body = raw_line[len("Binary files ") : -len(" differ")]
        if body.startswith("/dev/null and "):
            return None, _norm_path(body[len("/dev/null and ") :], strip_tab=False)
        if body.endswith(" and /dev/null"):
            return _norm_path(body[: -len(" and /dev/null")], strip_tab=False), None
        mid = (len(body) - 5) // 2
        if len(body) >= 7 and (len(body) - 5) % 2 == 0 and body[mid : mid + 5] == " and " and body[:mid] == body[mid + 5 :]:
            path = _norm_path(body[:mid], strip_tab=False)
            return path, path
        if "/" in body:
            first_slash = body.find("/")
            pos = body.find(" and ", first_slash + 1)
            while pos != -1:
                left, right = body[:pos], body[pos + 5 :]
                r_slash = right.find("/")
                if r_slash > 0 and left[first_slash + 1 :] == right[r_slash + 1 :] and right[r_slash + 1 :]:
                    return _norm_path(left, strip_tab=False), _norm_path(right, strip_tab=False)
                pos = body.find(" and ", pos + 1)
        match = _BINARY_GIT_RE.match(raw_line) or _BINARY_GENERIC_RE.match(raw_line)
        if match is None:
            return None, None
        return _norm_path(match.group(1), strip_tab=False), _norm_path(match.group(2), strip_tab=False)

    for line in lines:
        if in_binary:
            if not line.startswith("diff --git "):
                continue
            in_binary = False
        if in_hunk:
            if line.startswith("\\"):
                continue
            if line.startswith("+") and new_rem > 0:
                added, new_rem = added + 1, new_rem - 1
                in_hunk = old_rem > 0 or new_rem > 0
                continue
            if line.startswith("-") and old_rem > 0:
                deleted, old_rem = deleted + 1, old_rem - 1
                in_hunk = old_rem > 0 or new_rem > 0
                continue
            if (line.startswith(" ") or line == "") and old_rem > 0 and new_rem > 0:
                old_rem, new_rem = old_rem - 1, new_rem - 1
                in_hunk = old_rem > 0 or new_rem > 0
                continue
            in_hunk = False
        if line.startswith("diff --git "):
            _flush_git()
            git_header = line[11:].rstrip("\r\n") or None
            in_git, in_hunk, plain_old = True, False, None
        elif line == "GIT binary patch":
            in_binary, in_hunk = True, False
        elif line.startswith("Binary files ") and line.endswith(" differ"):
            in_hunk = False
            if not in_git:
                raw_old, raw_new = _parse_binary_paths(line)
                if raw_old or raw_new:
                    plain_entries.append((raw_old, raw_new))
        elif (hm := _HUNK_RE.match(line)) is not None:
            old_rem = int(hm.group(2)) if hm.group(2) is not None else 1
            new_rem = int(hm.group(4)) if hm.group(4) is not None else 1
            in_hunk = old_rem > 0 or new_rem > 0
        elif in_git:
            if line.startswith(("rename from ", "copy from ")):
                git_from = _norm_path(line.split(" from ", 1)[1], strip_tab=False) or git_from
            elif line.startswith(("rename to ", "copy to ")):
                git_to = _norm_path(line.split(" to ", 1)[1], strip_tab=False) or git_to
        else:
            if line.startswith("--- "):
                plain_old = _norm_path(line[4:])
            elif line.startswith("+++ "):
                plain_new = _norm_path(line[4:])
                if plain_old or plain_new:
                    plain_entries.append((plain_old, plain_new))
                plain_old = None
    _flush_git()

    if plain_entries:
        both = [(o, n) for o, n in plain_entries if o is not None and n is not None]
        saw_prefixed = any(o.startswith("a/") and n.startswith("b/") for o, n in both)
        saw_unprefixed = any(not (o.startswith("a/") and n.startswith("b/")) for o, n in both)
        use_prefix = saw_prefixed and not saw_unprefixed
        for p_old, p_new in plain_entries:
            n = p_new[2:] if use_prefix and p_new and p_new.startswith("b/") else p_new
            o = p_old[2:] if use_prefix and p_old and p_old.startswith("a/") else p_old
            if chosen := (n or o):
                files.add(("plain", chosen))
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
