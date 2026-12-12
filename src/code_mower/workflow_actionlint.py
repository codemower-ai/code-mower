"""Helpers for linting generated GitHub Actions workflows."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

import yaml

_YAML_BASE_LOADER = getattr(yaml, "CBaseLoader", yaml.BaseLoader)
_YAML_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _yaml_load_base(text: str) -> object:
    try:
        return yaml.load(text, Loader=_YAML_BASE_LOADER)
    except yaml.YAMLError:
        if _YAML_BASE_LOADER is yaml.BaseLoader:
            raise
        return yaml.load(text, Loader=yaml.BaseLoader)


def _yaml_load_safe(text: str) -> object:
    try:
        return yaml.load(text, Loader=_YAML_SAFE_LOADER)
    except yaml.YAMLError:
        if _YAML_SAFE_LOADER is yaml.SafeLoader:
            raise
        return yaml.load(text, Loader=yaml.SafeLoader)


ACTIONLINT_IGNORES = ("SC2016", "SC2034")
BUILTIN_SELF_HOSTED_LABELS = {
    "self-hosted",
    "linux",
    "windows",
    "macos",
    "x64",
    "arm",
    "arm64",
}
INLINE_RUNS_ON_RE = re.compile(r"^\s*runs-on:\s*(?P<value>\[.*\])\s*(?:#.*)?$")
_PLAIN_YAML_RUNNER_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_YAML_NON_STRING_KEYWORDS = frozenset(
    {
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "y",
        "n",
        "null",
        "nan",
        "inf",
    }
)

RunFn = Callable[..., subprocess.CompletedProcess[str]]
WhichFn = Callable[[str], str | None]


class WorkflowLintError(RuntimeError):
    """Raised when generated workflow linting cannot prove workflows valid."""


class WorkflowLintUnavailable(WorkflowLintError):
    """Raised when actionlint is not installed or cannot be resolved."""


@dataclass(frozen=True)
class GeneratedWorkflow:
    path: str
    text: str


@dataclass(frozen=True)
class WorkflowLintResult:
    actionlint_bin: str
    workflow_count: int
    workflows: tuple[str, ...]
    custom_runner_labels: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "actionlint_bin": self.actionlint_bin,
            "workflow_count": self.workflow_count,
            "workflows": list(self.workflows),
            "custom_runner_labels": list(self.custom_runner_labels),
        }


def is_github_workflow_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return normalized.startswith(".github/workflows/") and normalized.endswith(
        (".yml", ".yaml")
    )


def _unquote_yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        try:
            decoded = _yaml_load_base(value)
        except yaml.YAMLError:
            decoded = None
        if isinstance(decoded, str):
            return decoded
        return value[1:-1]
    return value


def _parse_inline_labels(raw: str) -> tuple[str, ...]:
    try:
        parsed = _yaml_load_base(f"[{raw}]")
    except yaml.YAMLError:
        parsed = None
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return tuple(item.strip() for item in parsed if item.strip())
    labels = []
    for item in raw.split(","):
        label = _unquote_yaml_scalar(item)
        if label:
            labels.append(label)
    return tuple(labels)


def _labels_from_runs_on_value(runs_on: object) -> tuple[str, ...]:
    if isinstance(runs_on, Mapping):
        runs_on = runs_on.get("labels")
    if isinstance(runs_on, list):
        items = [
            item.strip()
            for item in runs_on
            if isinstance(item, str) and item.strip()
        ]
        if "self-hosted" in {label.lower() for label in items}:
            return tuple(items)
    return ()


def self_hosted_runs_on_labels(text: str) -> tuple[tuple[str, ...], ...]:
    """Return each self-hosted ``runs-on`` label set from a workflow text.

    Uses PyYAML's string-preserving ``BaseLoader`` to parse complete workflow
    YAML without implicit bool/number coercion (preserving unquoted ``on``/
    ``off``/``08`` as exact strings while decoding quoted escapes, brackets,
    and Unicode), with a line-level fallback for partial workflow fragments.
    """

    try:
        payload = _yaml_load_base(text)
    except yaml.YAMLError:
        payload = None
    if isinstance(payload, Mapping):
        jobs = payload.get("jobs")
        if isinstance(jobs, Mapping):
            parsed_blocks: list[tuple[str, ...]] = []
            for job in jobs.values():
                if not isinstance(job, Mapping) or "runs-on" not in job:
                    continue
                labels = _labels_from_runs_on_value(job["runs-on"])
                if labels:
                    parsed_blocks.append(labels)
            return tuple(parsed_blocks)

    blocks: list[tuple[str, ...]] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("runs-on:") and stripped != "runs-on:":
            raw_value = stripped.split(":", 1)[1].strip()
            if raw_value.startswith("["):
                try:
                    parsed_inline = _yaml_load_base(raw_value)
                except yaml.YAMLError:
                    parsed_inline = None
                labels = _labels_from_runs_on_value(parsed_inline)
                if not labels:
                    inner = raw_value[1:-1] if raw_value.endswith("]") else raw_value[1:]
                    candidate = _parse_inline_labels(inner)
                    if "self-hosted" in {label.lower() for label in candidate}:
                        labels = candidate
                if labels:
                    blocks.append(labels)
            index += 1
            continue

        if stripped != "runs-on:":
            index += 1
            continue

        indent = len(line) - len(line.lstrip(" "))
        block_labels: list[str] = []
        index += 1
        while index < len(lines):
            child = lines[index]
            child_indent = len(child) - len(child.lstrip(" "))
            child_stripped = child.strip()
            if child_indent <= indent or not child_stripped:
                break
            if child_stripped.startswith("- "):
                block_labels.append(_unquote_yaml_scalar(child_stripped[2:]))
            index += 1
        if "self-hosted" in {label.lower() for label in block_labels}:
            blocks.append(tuple(label for label in block_labels if label))
    return tuple(blocks)


def custom_self_hosted_runner_labels(workflows: Sequence[GeneratedWorkflow]) -> tuple[str, ...]:
    labels: set[str] = set()
    for workflow in workflows:
        for label_set in self_hosted_runs_on_labels(workflow.text):
            for label in label_set:
                if label.lower() not in BUILTIN_SELF_HOSTED_LABELS:
                    labels.add(label)
    return tuple(sorted(labels))


def _yaml_runner_label(label: str) -> str:
    """Emit an unquoted YAML scalar only when unambiguous in both YAML 1.1 and 1.2."""

    if (
        _PLAIN_YAML_RUNNER_LABEL_RE.fullmatch(label)
        and label.lower() not in _YAML_NON_STRING_KEYWORDS
    ):
        try:
            parsed = _yaml_load_safe(label)
        except yaml.YAMLError:
            parsed = None
        if type(parsed) is str and parsed == label:
            return label
    return json.dumps(label, ensure_ascii=False)


def actionlint_config_text(labels: Sequence[str]) -> str:
    lines = ["self-hosted-runner:", "  labels:"]
    unique = sorted({label for label in labels if label})
    if not unique:
        unique = ["code-mower-audit"]
    lines.extend(f"    - {_yaml_runner_label(label)}" for label in unique)
    return "\n".join(lines) + "\n"


def _safe_temp_workflow_path(root: Path, relative_path: str) -> Path:
    path = Path(relative_path)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise WorkflowLintError(f"unsafe workflow path for actionlint: {relative_path}")
    destination = root.joinpath(path)
    try:
        destination.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise WorkflowLintError(
            f"workflow path escapes actionlint temp dir: {relative_path}"
        ) from exc
    return destination


def _resolve_actionlint(
    actionlint_bin: str,
    *,
    which: WhichFn = shutil.which,
) -> str:
    resolved = which(actionlint_bin)
    if resolved:
        return resolved
    path = Path(actionlint_bin).expanduser()
    if path.is_file():
        return str(path.resolve())
    raise WorkflowLintUnavailable(
        f"actionlint executable not found: {actionlint_bin}. "
        "Install actionlint and rerun Code Mower init."
    )


def run_actionlint_on_workflows(
    workflows: Sequence[GeneratedWorkflow],
    *,
    actionlint_bin: str = "actionlint",
    run: RunFn = subprocess.run,
    which: WhichFn = shutil.which,
    env: Mapping[str, str] | None = None,
) -> WorkflowLintResult:
    workflow_items = tuple(workflows)
    if not workflow_items:
        return WorkflowLintResult(
            actionlint_bin=actionlint_bin,
            workflow_count=0,
            workflows=(),
            custom_runner_labels=(),
        )

    resolved = _resolve_actionlint(actionlint_bin, which=which)
    custom_labels = custom_self_hosted_runner_labels(workflow_items)
    with tempfile.TemporaryDirectory(prefix="code-mower-actionlint-") as raw:
        temp_root = Path(raw)
        paths: list[Path] = []
        for workflow in workflow_items:
            destination = _safe_temp_workflow_path(temp_root, workflow.path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(workflow.text, encoding="utf-8")
            paths.append(destination)

        config_path = temp_root / "actionlint-self-hosted.yml"
        config_path.write_text(actionlint_config_text(custom_labels), encoding="utf-8")
        command = [resolved, "-config-file", str(config_path)]
        for code in ACTIONLINT_IGNORES:
            command.extend(("-ignore", code))
        command.extend(str(path) for path in paths)
        completed = run(
            command,
            cwd=temp_root,
            env=dict(env) if env is not None else None,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    if completed.returncode != 0:
        stdout = (completed.stdout or "")[-4000:]
        stderr = (completed.stderr or "")[-4000:]
        raise WorkflowLintError(
            "actionlint failed for generated workflows: "
            f"returncode={completed.returncode}; stdout={stdout!r}; stderr={stderr!r}"
        )
    return WorkflowLintResult(
        actionlint_bin=resolved,
        workflow_count=len(workflow_items),
        workflows=tuple(workflow.path for workflow in workflow_items),
        custom_runner_labels=custom_labels,
    )
