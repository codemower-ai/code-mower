"""Reviewer spend ledger helpers.

The ledger is append-only local metadata. It intentionally records model,
timing, token, cost, PR, and SHA fields without source, diffs, prompts,
transcripts, stdout/stderr, or issue body text.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping


SPEND_SCHEMA = "code_mower.reviewerSpend.v1"
EVENT_SCHEMA = "code_mower.benchmarkEvent.v1"
DEFAULT_SPEND_PATH = Path(".code-mower/reviewer-spend.json")
TOKEN_KEYS = {
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "reasoning_tokens",
}
COST_KEYS = {"cost_usd", "total_cost_usd", "usd", "reviewer_usd"}
_IGNORED_EVENT_TYPES = frozenset({"item.started", "item.updated", "item.completed", "thread.started", "turn.started"})
_GEMINI_TOKEN_MAP = (
    ("input_tokens", ("prompt", "input")),
    ("output_tokens", ("candidates", "output")),
    ("cached_input_tokens", ("cached",)),
    ("total_tokens", ("total",)),
)
UNATTRIBUTED_EVIDENCE_LANE = "unreadable-evidence"
LOCK_TIMEOUT_SECONDS = 30.0
LOCK_POLL_SECONDS = 0.05


def utc_now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()


def load_spend_file(path: Path, *, required: bool = False) -> dict[str, Any]:
    try:
        payload = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if required:
            raise ValueError("reviewer spend file is missing") from exc
        return {"schema": SPEND_SCHEMA, "profiles": {}, "runs": []}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"unable to read reviewer spend file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("reviewer spend file must contain a JSON object")
    return payload


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str) and (text := value.strip().replace("$", "")):
        try:
            parsed = float(text)
        except ValueError:
            return None
        return (int(parsed) if parsed.is_integer() else parsed) if math.isfinite(parsed) else None
    return None


def _non_negative_int(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n is not None and n >= 0 and (isinstance(n, int) or n.is_integer()) else None


def _non_negative_float(value: Any) -> float | None:
    n = _number(value)
    return round(float(n), 6) + 0.0 if n is not None and n >= 0 else None


def _normalize_metric_key(key: str) -> str:
    text = key.strip().replace("-", "_").replace(" ", "_")
    text = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", text)
    return re.sub(r"_+", "_", text).lower()


def _json_payloads(text: str) -> Iterable[Any]:
    stripped = text.strip()
    if not stripped:
        return
    if stripped.startswith(("{", "[")):
        try:
            yield json.loads(stripped)
            return
        except json.JSONDecodeError:
            pass
    for line in text.splitlines():
        stripped_line = line.strip()
        if not stripped_line.startswith(("{", "[")):
            continue
        try:
            yield json.loads(stripped_line)
        except json.JSONDecodeError:
            continue


def _sum_model_map(models: Any, metrics: dict[str, float | int], *, gemini_tokens: bool, partial_keys: set[str] | None = None) -> None:
    if not isinstance(models, Mapping) or not models:
        return
    token_sums: dict[str, int] = {}
    token_counts: dict[str, int] = {}
    cost_sum, cost_count = 0.0, 0
    for entry in models.values():
        if not isinstance(entry, Mapping):
            continue
        norm_e = {_normalize_metric_key(str(k)): v for k, v in entry.items()}
        if gemini_tokens and isinstance(tokens := entry.get("tokens"), Mapping):
            norm_t = {_normalize_metric_key(str(k)): v for k, v in tokens.items()}
            for out_key, candidates in _GEMINI_TOKEN_MAP:
                val = next((v for src in candidates if (v := _non_negative_int(norm_t.get(src))) is not None), None)
                if val is not None:
                    token_sums[out_key], token_counts[out_key] = token_sums.get(out_key, 0) + val, token_counts.get(out_key, 0) + 1
        else:
            for k, v in norm_e.items():
                if k in TOKEN_KEYS and (tval := _non_negative_int(v)) is not None:
                    token_sums[k], token_counts[k] = token_sums.get(k, 0) + tval, token_counts.get(k, 0) + 1
        raw_c = next((n for k in ("reviewer_usd", "total_cost_usd", "cost_usd", "usd") if (n := _number(norm_e.get(k))) is not None and n >= 0), None)
        if raw_c is not None:
            cost_sum, cost_count = cost_sum + float(raw_c), cost_count + 1
    for k, total in token_sums.items():
        if token_counts[k] == len(models):
            metrics[k] = total
            if partial_keys is not None:
                partial_keys.discard(k)
        elif partial_keys is not None:
            partial_keys.add(k)
    if cost_count == len(models):
        metrics["cost_usd"] = round(cost_sum, 6) + 0.0


def _apply_flat_section(section: Mapping[str, Any], metrics: dict[str, float | int], *, partial_keys: set[str] | None = None) -> None:
    norm = {_normalize_metric_key(str(k)): v for k, v in section.items()}
    for k, v in norm.items():
        if k in TOKEN_KEYS and (tval := _non_negative_int(v)) is not None:
            metrics[k] = tval
            if partial_keys is not None:
                partial_keys.discard(k)
    if (cost := next((v for k in ("reviewer_usd", "total_cost_usd", "cost_usd", "usd") if (v := _non_negative_float(norm.get(k))) is not None), None)) is not None:
        metrics["cost_usd"] = cost


def _apply_parsed_usage_object(parsed: Any, metrics: dict[str, float | int], *, partial_keys: set[str] | None = None) -> None:
    if isinstance(parsed, list):
        for item in parsed:
            _apply_parsed_usage_object(item, metrics, partial_keys=partial_keys)
        return
    if not isinstance(parsed, Mapping) or ("verdict" in parsed and "findings" in parsed):
        return
    ev_type = parsed.get("type")
    if isinstance(ev_type, str) and ev_type.strip().lower() in _IGNORED_EVENT_TYPES:
        return
    norm_top = {_normalize_metric_key(str(k)): v for k, v in parsed.items()}
    _sum_model_map(norm_top.get("model_usage"), metrics, gemini_tokens=False, partial_keys=partial_keys)
    stats = norm_top.get("stats")
    if isinstance(stats, Mapping):
        _sum_model_map(stats.get("models"), metrics, gemini_tokens=True, partial_keys=partial_keys)
    if isinstance(usage := norm_top.get("usage"), Mapping):
        _apply_flat_section(usage, metrics, partial_keys=partial_keys)
    _apply_flat_section(parsed, metrics, partial_keys=partial_keys)


def extract_usage_metrics(*texts: str) -> dict[str, float | int]:
    metrics: dict[str, float | int] = {}
    for text in texts:
        if isinstance(text, str):
            for parsed in _json_payloads(text):
                _apply_parsed_usage_object(parsed, metrics)
    return metrics


def extract_reviewer_cost_from_envelope(payload_or_text: Any, *extra: Any, derive_total: bool = True) -> dict[str, Any]:
    """Extract sanitized reviewer USD cost and token counts; missing cost is always ``None``."""
    metrics: dict[str, float | int] = {}
    partial_keys: set[str] = set()
    queue: list[Any] = []
    for item in (payload_or_text, *extra):
        queue.extend(item if isinstance(item, (list, tuple)) else (item,))
    for item in queue:
        if isinstance(item, str):
            for parsed in _json_payloads(item):
                _apply_parsed_usage_object(parsed, metrics, partial_keys=partial_keys)
        elif isinstance(item, Mapping):
            _apply_parsed_usage_object(item, metrics, partial_keys=partial_keys)
    in_t = int(metrics["input_tokens"]) if "input_tokens" in metrics else None
    out_t = int(metrics["output_tokens"]) if "output_tokens" in metrics else None
    cached_t = int(metrics["cached_input_tokens"]) if "cached_input_tokens" in metrics else (int(metrics["cache_read_input_tokens"]) if "cache_read_input_tokens" in metrics else None)
    if "total_tokens" in metrics:
        total_t: int | None = int(metrics["total_tokens"])
    elif derive_total and in_t is not None and out_t is not None and not (partial_keys & {"cached_input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}):
        extra_cache = (int(metrics.get("cache_read_input_tokens", 0)) + int(metrics.get("cache_creation_input_tokens", 0))) if ("cache_read_input_tokens" in metrics or "cache_creation_input_tokens" in metrics) else 0
        total_t = in_t + out_t + extra_cache
    else:
        total_t = None
    return {
        "reviewer_usd": round(float(metrics["cost_usd"]), 6) + 0.0 if "cost_usd" in metrics else None,
        "input_tokens": in_t,
        "output_tokens": out_t,
        "cached_input_tokens": cached_t,
        "total_tokens": total_t,
    }


def model_from_env(names: Iterable[str], default: str = "") -> str:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return default


def build_spend_run(
    *,
    lane: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    model: str,
    wall_seconds: float,
    verdict: str,
    usage: Mapping[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    usage = dict(usage or {})
    cost = _number(usage.get("cost_usd"))
    run = {
        "run_id": str(uuid.uuid4()),
        "created_at": created_at or utc_now(),
        "lane": lane,
        "repo": repo,
        "pr_number": int(pr_number),
        "head_sha": head_sha,
        "model": model,
        "wall_seconds": round(float(wall_seconds), 3),
        "verdict": verdict,
    }
    if cost is not None:
        run["cost_usd"] = round(float(cost), 6)
    for key in sorted(TOKEN_KEYS):
        number = _number(usage.get(key))
        if number is not None:
            run[key] = int(number)
    return run


def append_spend_run(path: Path, run: Mapping[str, Any]) -> dict[str, Any]:
    destination = path.expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_fd, lock_path = _acquire_spend_lock(destination)
    try:
        payload = load_spend_file(destination)
        payload.setdefault("schema", SPEND_SCHEMA)
        profiles = payload.get("profiles")
        if profiles is not None and not isinstance(profiles, Mapping):
            raise ValueError("reviewer spend profiles must be an object")
        runs = payload.get("runs", [])
        if not isinstance(runs, list):
            raise ValueError("reviewer spend runs must be a list")
        payload["runs"] = [*runs, dict(run)]
        tmp_path = destination.with_name(
            f".{destination.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(destination)
        return payload
    finally:
        os.close(lock_fd)
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass


def _acquire_spend_lock(path: Path) -> tuple[int, Path]:
    lock_path = path.with_name(f".{path.name}.lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for reviewer spend lock {lock_path}") from exc
            time.sleep(LOCK_POLL_SECONDS)
            continue
        os.write(fd, str(os.getpid()).encode("ascii"))
        return fd, lock_path


def provider_from_lane(lane: str) -> str:
    if lane.startswith("claude"):
        return "claude"
    if lane.startswith("codex"):
        return "codex"
    return lane.split("-", 1)[0]


def spend_runs(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    runs = payload.get("runs", [])
    if runs is None:
        return []
    if not isinstance(runs, list):
        raise ValueError("reviewer spend runs must be a list")
    normalized: list[dict[str, Any]] = []
    for item in runs:
        if not isinstance(item, Mapping):
            continue
        normalized.append(dict(item))
    return normalized


def spend_runs_to_events(
    payload: Mapping[str, Any],
    *,
    repo_slug: str = "",
    team_id: str = "",
    install_id: str = "",
    source: str = "reviewer-spend",
    preserve_unattributable: bool = False,
) -> list[dict[str, Any]]:
    """Convert reviewer spend rows to ``reviewer_run`` events.

    By default this keeps the historical shared semantics: non-mapping rows
    are skipped and rows without a ``lane`` are dropped, with ``cost_usd``
    reported as recorded.  ``preserve_unattributable=True`` opts in to the
    fail-closed behavior used by pr-outcomes: the top-level ``runs`` member
    must exist and be an array, malformed or lane-less rows are preserved
    as ``unreadable-evidence`` events so the caller can count them as
    unattributable incomplete evidence, and their ``cost_usd`` is withheld
    because it cannot be attributed to a specific lane and PR.
    """

    events: list[dict[str, Any]] = []
    if preserve_unattributable:
        if "runs" not in payload or payload["runs"] is None:
            raise ValueError("reviewer spend runs must be an array")
        raw_runs = payload["runs"]
        if not isinstance(raw_runs, list):
            raise ValueError("reviewer spend runs must be a list")
        runs: list[Mapping[str, Any]] = [
            raw if isinstance(raw, Mapping) else {} for raw in raw_runs
        ]
    else:
        runs = spend_runs(payload)
    for run in runs:
        lane = str(run.get("lane") or "").strip()
        pr_number = str(run.get("pr_number") or "").strip()
        identity_complete = bool(lane and pr_number)
        if not lane:
            if not preserve_unattributable:
                continue
            lane = UNATTRIBUTED_EVIDENCE_LANE
        provider = provider_from_lane(lane)
        metrics: dict[str, Any] = {}
        for key in ("wall_seconds", "cost_usd", *sorted(TOKEN_KEYS)):
            if key in run:
                if (
                    preserve_unattributable
                    and key == "cost_usd"
                    and not identity_complete
                ):
                    continue
                metrics[key] = run[key]
        model = str(run.get("model") or "")
        event = {
            "schema": EVENT_SCHEMA,
            "event_id": str(run.get("run_id") or uuid.uuid4()),
            "event_type": "reviewer_run",
            "created_at": str(run.get("created_at") or utc_now()),
            "repo_slug": str(run.get("repo") or repo_slug),
            "team_id": team_id,
            "install_id": install_id,
            "source": source,
            "provider": provider,
            "lens": lane,
            "status": str(run.get("verdict") or "").lower(),
            "tool": {
                "role": "reviewer",
                "tool_name": provider,
                "provider": provider,
                "model": model,
                "model_source": "env" if model else "missing",
                "version_source": "not_probed",
                "integration": "cli",
                "lens": lane,
            },
            "metrics": metrics,
            "dimensions": {
                "lane": lane,
                "pr_number": pr_number,
                "head_sha": str(run.get("head_sha") or ""),
                "spend_run_id": str(run.get("run_id") or ""),
            },
        }
        events.append(event)
    return events
