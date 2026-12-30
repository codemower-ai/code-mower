"""Upload payload construction and network posting for CodeMower.com."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .bundle import (
    BUNDLE_SCHEMA,
    EXCLUDED_CONTENT,
    MAX_EVENT_COUNT,
    validate_metadata_payload,
)
from .endpoints import validate_upload_endpoint
from .errors import CloudBundleError
from .events import normalize_event, validate_cloud_event
from .export import build_provenance_summary
from .manifest import bundle_manifest_identity, load_bundle_manifest, read_bundle_manifest
from .reports import included_report_payloads


UPLOAD_SCHEMA = "code_mower.cloudUpload.v1"
_OK_RESPONSE_STATUSES = frozenset({"ok", "accepted", "success", "succeeded", "stored", "uploaded", "ingested"})
_INGEST_AGGREGATE_REFRESH_STATUSES = frozenset({"complete", "not_needed", "stale"})
INGEST_RECEIPT_KEYS = frozenset({
    "ok", "stored", "uploadId", "createdAt", "reportCount", "reportKinds",
    "acceptedEventCount", "duplicateEventCount", "eventCount", "eventTypes",
    "aggregateRefreshStatus", "reportTextStored",
})
INGEST_ONLY_RECEIPT_KEYS = INGEST_RECEIPT_KEYS - frozenset({"ok", "stored"})
_LEGACY_ACCEPTED_COUNT_KEYS = frozenset({"accepted", "accepted_count", "ingested", "ingested_count", "stored", "stored_count"})
_LEGACY_INSERTED_COUNT_KEYS = frozenset({"inserted", "inserted_count"})
_LEGACY_DUPLICATE_COUNT_KEYS = frozenset({"duplicate", "duplicates", "duplicate_count", "deduplicated"})
_LEGACY_REJECTED_LIST_OR_INT_KEYS = frozenset({"rejected", "failed", "dropped"})
_LEGACY_REJECTED_COUNT_KEYS = frozenset({"rejected_count", "failed_count", "dropped_count"})
_LEGACY_ALLOWED_KEYS = (
    frozenset({"ok", "status", "error", "errors"})
    | _LEGACY_ACCEPTED_COUNT_KEYS
    | _LEGACY_INSERTED_COUNT_KEYS
    | _LEGACY_DUPLICATE_COUNT_KEYS
    | _LEGACY_REJECTED_LIST_OR_INT_KEYS
    | _LEGACY_REJECTED_COUNT_KEYS
)


def nonneg_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _unique_str_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) and item == item.strip() and bool(item) for item in value):
        return None
    return value if len(set(value)) == len(value) else None


def _single_response_count(response: Mapping[str, Any], keys: frozenset[str]) -> tuple[bool, int | None]:
    vals: list[int] = []
    for k in keys:
        if k in response:
            n = nonneg_int(response[k])
            if n is None:
                return False, None
            vals.append(n)
    if len(set(vals)) > 1:
        return False, None
    return True, (vals[0] if vals else None)


def parse_utc_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.UTC) if parsed.tzinfo is not None else None


def valid_ingest_receipt(
    response: Mapping[str, Any],
    *,
    sent_event_count: int,
    sent_event_type_counts: Mapping[str, int] | None = None,
    sent_report_count: int | None = None,
    sent_report_kinds: frozenset[str] | None = None,
    sent_report_text_included: bool | None = None,
) -> bool:
    """Validate a strict-subset CodeMower `/api/ingest` JSON receipt fail-closed."""
    if (
        not isinstance(response, Mapping)
        or response.get("ok") is not True
        or type(sent_event_count) is not int
        or sent_event_count < 0
        or not set(response.keys()).issubset(INGEST_RECEIPT_KEYS)
        or response.get("stored") is not True
    ):
        return False
    acc = nonneg_int(response.get("acceptedEventCount"))
    ins = nonneg_int(response.get("eventCount"))
    dup = nonneg_int(response.get("duplicateEventCount"))
    if acc is None or ins is None or dup is None or acc != sent_event_count or (ins + dup) != sent_event_count:
        return False
    if "uploadId" in response and (not isinstance(response["uploadId"], str) or not response["uploadId"].strip()):
        return False
    if "createdAt" in response and parse_utc_timestamp(response["createdAt"]) is None:
        return False
    rts = response.get("reportTextStored")
    if "reportTextStored" in response and not isinstance(rts, bool):
        return False
    if "aggregateRefreshStatus" in response:
        ars = response["aggregateRefreshStatus"]
        if not isinstance(ars, str) or ars.strip().lower() not in _INGEST_AGGREGATE_REFRESH_STATUSES:
            return False
    rc = nonneg_int(response["reportCount"]) if "reportCount" in response else None
    if "reportCount" in response and (rc is None or (sent_report_count is not None and rc != sent_report_count)):
        return False
    rk = _unique_str_list(response["reportKinds"]) if "reportKinds" in response else None
    if "reportKinds" in response and (rk is None or (sent_report_kinds is not None and set(rk) != sent_report_kinds)):
        return False
    if rc is not None and rk is not None and ((rc == 0) != (len(rk) == 0) or len(rk) > rc):
        return False
    if rts is True and (
        sent_report_count == 0
        or rc == 0
        or (rk is not None and len(rk) == 0)
        or sent_report_text_included is False
    ):
        return False
    if "eventTypes" in response:
        et = _unique_str_list(response["eventTypes"])
        if et is None or ((ins == 0) != (len(et) == 0)) or len(et) > ins:
            return False
        if sent_event_type_counts is not None:
            et_set = set(et)
            if (
                not et_set.issubset(sent_event_type_counts)
                or sum(sent_event_type_counts[t] for t in et_set) < ins
                or any(c > dup and t not in et_set for t, c in sent_event_type_counts.items())
            ):
                return False
    return True


def ingest_response_accepted(
    response: Any,
    *,
    sent_event_count: int,
    sent_event_type_counts: Mapping[str, int] | None = None,
    sent_report_count: int | None = None,
    sent_report_kinds: frozenset[str] | None = None,
    sent_report_text_included: bool | None = None,
) -> bool:
    """Validate a CodeMower `/api/ingest` or strict-subset legacy JSON acknowledgement."""
    if not isinstance(response, dict) or response.get("ok") is not True or type(sent_event_count) is not int or sent_event_count < 0:
        return False
    if type(response.get("stored")) is bool or bool(set(response) & INGEST_ONLY_RECEIPT_KEYS):
        return valid_ingest_receipt(
            response,
            sent_event_count=sent_event_count,
            sent_event_type_counts=sent_event_type_counts,
            sent_report_count=sent_report_count,
            sent_report_kinds=sent_report_kinds,
            sent_report_text_included=sent_report_text_included,
        )
    if not set(response).issubset(_LEGACY_ALLOWED_KEYS):
        return False
    if "status" in response:
        raw_status = response["status"]
        if not isinstance(raw_status, str) or raw_status.strip().lower() not in _OK_RESPONSE_STATUSES:
            return False
    if "error" in response and response["error"] != "":
        return False
    if "errors" in response and response["errors"] != []:
        return False
    for rej_key in _LEGACY_REJECTED_LIST_OR_INT_KEYS:
        if rej_key in response and response[rej_key] != [] and nonneg_int(response[rej_key]) != 0:
            return False
    for rej_key in _LEGACY_REJECTED_COUNT_KEYS:
        if rej_key in response and nonneg_int(response[rej_key]) != 0:
            return False
    ok_acc, acc = _single_response_count(response, _LEGACY_ACCEPTED_COUNT_KEYS)
    ok_ins, ins = _single_response_count(response, _LEGACY_INSERTED_COUNT_KEYS)
    ok_dup, dup = _single_response_count(response, _LEGACY_DUPLICATE_COUNT_KEYS)
    if not (ok_acc and ok_ins and ok_dup):
        return False
    if sent_event_count == 0:
        return (acc in (None, 0)) and (ins in (None, 0)) and (dup in (None, 0))
    if acc is None and ins is None and dup is None:
        return False
    if acc is not None and ins is not None:
        return acc == sent_event_count and (ins + (dup or 0)) == sent_event_count
    if acc is not None:
        return (acc == sent_event_count and (dup or 0) == 0) or (acc == 0 and dup == sent_event_count)
    return (ins or 0) + (dup or 0) == sent_event_count


def _validate_upload_endpoint(endpoint: str) -> None:
    try:
        validate_upload_endpoint(endpoint)
    except ValueError as exc:
        raise CloudBundleError(str(exc)) from exc


def build_upload_payload_from_manifest(
    manifest: dict[str, Any],
    *,
    reports: list[dict[str, Any]] | None = None,
    include_reports: bool = False,
) -> dict[str, Any]:
    """Assemble one upload payload from an already-loaded bundle manifest.

    The single place the upload payload shape is written down, so a caller that
    holds a manifest in memory (no bundle directory on disk) posts exactly the
    same payload as one built from an exported bundle, and the metadata-only
    validation both go through is the same call.
    """

    validate_metadata_payload(manifest)
    return {
        "schema": UPLOAD_SCHEMA,
        "bundle_schema": manifest.get("schema"),
        "privacy_mode": manifest.get("privacy_mode", ""),
        "upload_mode": "reports_included" if include_reports else "metadata_only",
        "repo_slug": manifest.get("repo_slug", ""),
        "team_id": manifest.get("team_id", ""),
        "install_id": manifest.get("install_id", ""),
        "provenance": manifest.get("provenance", {}),
        "excluded_content": manifest.get("excluded_content", []),
        "reports": list(reports or []),
        "events": manifest.get("events", []),
        "notes": [
            "This upload payload is built from an explicit local bundle.",
            "Report contents are included only when --include-reports is set.",
        ],
    }


def build_upload_payload(
    *,
    bundle_dir: Path,
    include_reports: bool = False,
) -> dict[str, Any]:
    bundle_dir = bundle_dir.expanduser()
    if not bundle_dir.is_dir():
        raise CloudBundleError(f"bundle directory does not exist: {bundle_dir}")
    manifest = load_bundle_manifest(bundle_dir)
    return build_upload_payload_from_manifest(
        manifest,
        reports=included_report_payloads(
            manifest,
            bundle_dir,
            include_reports=include_reports,
        ),
        include_reports=include_reports,
    )


def build_upload_payload_with_identity(
    *,
    bundle_dir: Path,
    include_reports: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return an upload payload plus the identity of the bytes it was built from.

    The payload and its manifest digest/event identity come from a single read,
    so a same-shape manifest substituted after the read cannot be reported as
    the thing that was previewed or submitted.
    """

    bundle_dir = bundle_dir.expanduser()
    if not bundle_dir.is_dir():
        raise CloudBundleError(f"bundle directory does not exist: {bundle_dir}")
    manifest, manifest_bytes = read_bundle_manifest(bundle_dir)
    payload = build_upload_payload_from_manifest(
        manifest,
        reports=included_report_payloads(
            manifest,
            bundle_dir,
            include_reports=include_reports,
        ),
        include_reports=include_reports,
    )
    return payload, bundle_manifest_identity(manifest, manifest_bytes)


def build_event_upload_payload(
    *,
    events: list[dict[str, Any]],
    repo_slug: str = "",
    team_id: str = "",
    install_id: str = "",
) -> dict[str, Any]:
    """Build a metadata-only upload payload from events already held in memory.

    For callers that publish structured events they just derived from local
    state -- release campaign evidence, for one -- rather than from an exported
    bundle directory. Reports are structurally impossible here: the payload
    carries no report entries at all, so no report text can cross the boundary.
    Events go through the same ``normalize_event``/``validate_cloud_event``
    boundary and the same metadata-only manifest validation as an exported
    bundle's, and the same ``MAX_EVENT_COUNT`` bound applies.
    """

    normalized = [
        validate_cloud_event(
            normalize_event(dict(event), str(event.get("event_type") or ""))
        )
        for event in events
    ]
    if len(normalized) > MAX_EVENT_COUNT:
        raise CloudBundleError(
            f"too many events: {len(normalized)}; max {MAX_EVENT_COUNT}"
        )
    manifest = {
        "schema": BUNDLE_SCHEMA,
        "privacy_mode": "metadata_only",
        "repo_slug": repo_slug,
        "team_id": team_id,
        "install_id": install_id,
        "provenance": build_provenance_summary(normalized),
        "excluded_content": list(EXCLUDED_CONTENT),
        "events": normalized,
    }
    return build_upload_payload_from_manifest(manifest)


def post_upload_payload(
    *,
    payload: dict[str, Any],
    endpoint: str,
    token: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    _validate_upload_endpoint(endpoint)
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "code-mower-cloud-upload",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_body = response.read().decode("utf-8")
            status = response.getcode()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise CloudBundleError(f"upload failed with HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise CloudBundleError(f"upload failed: {exc.reason}") from exc
    try:
        parsed = json.loads(response_body) if response_body else {}
    except json.JSONDecodeError as exc:
        raise CloudBundleError(f"upload response was not JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise CloudBundleError("upload response JSON must be an object")
    return {
        "mode": "cloud-upload",
        "endpoint": endpoint,
        "status": status,
        "response": parsed,
    }
