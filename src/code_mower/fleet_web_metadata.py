"""Web release-facts and package.json metadata scanners for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Any
import json
import math
import re

from .doctor_checks.models import STATUS_FAIL, STATUS_PASS, STATUS_WARN, DoctorCheck
from .self_update import _parse_version, validate_version

RELEASE_FACTS_CANDIDATES = ("release-facts.json", "src/data/release-facts.json", "data/release-facts.json", "public/release-facts.json", "src/lib/release-facts.generated.js")
_JS_TRACKED_KEYS = frozenset({"CODE_MOWER_CLIENT_VERSION", "CODE_MOWER_CLIENT_RELEASE_TAG", "CODE_MOWER_CLIENT_PACKAGE_SPEC"})
_JS_PKG_SPEC_RE = re.compile(
    r"^[ \t]*code[-_]mower(?:\[[ \t]*[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:[ \t]*,[ \t]*[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)*[ \t]*\])?"
    r"[ \t]*==[ \t]*(\S+)[ \t]*\Z",
    re.IGNORECASE,
)
_JS_IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*\Z", re.ASCII)
_JS_SINGLE_STR_RE = re.compile(r"^'[^'\\\x00-\x1f]*'\Z")
_JSON_RELEASE_FACT_KEYS = ("version", "latestVersion", "latest_version", "cliVersion", "publicClientVersion", "release")

FetchRepoFileFn = Callable[[str], tuple[str | None, int | None, str | None]]


def _json_or_none(text: str) -> Any:
    with suppress(ValueError, TypeError, RecursionError):
        return json.loads(text)
    return None


def _norm_ver(raw: str | None) -> str | None:
    if isinstance(raw, str) and (cleaned := raw.strip().lstrip("vV")):
        with suppress(ValueError):
            return validate_version(cleaned)
    return None


def _vers_equal(left: str, right: str) -> bool:
    with suppress(ValueError):
        return _parse_version(left) == _parse_version(right)
    return left == right


def _safe_rel_path(name: str) -> bool:
    return (
        bool(name) and len(name) <= 255 and not name.startswith("/") and not name.endswith("/")
        and ".." not in name and "//" not in name and "@{" not in name
        and not any(c in ":~^?*[\\#" or c.isspace() or ord(c) < 32 for c in name)
    )


def _safe_ver(val: str) -> str:
    return val if _norm_ver(val) is not None else "<redacted>"


def _parse_js_export_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("export") or len(line) <= 6 or line[6] not in (" ", "\t"):
        return None
    rest = line[6:].lstrip(" \t")
    if not rest.startswith("const") or len(rest) <= 5 or rest[5] not in (" ", "\t"):
        return None
    rest = rest[5:].lstrip(" \t")
    if "=" not in rest:
        return None
    lhs, rhs = rest.split("=", 1)
    key = lhs.rstrip(" \t")
    if not _JS_IDENT_RE.fullmatch(key):
        return None
    raw_lit = rhs.strip(" \t")
    if raw_lit.endswith(";"):
        raw_lit = raw_lit[:-1].rstrip(" \t")
    if raw_lit.endswith("const"):
        before_const = raw_lit[:-5]
        if before_const and before_const[-1] in (" ", "\t"):
            before_as = before_const.rstrip(" \t")
            if before_as.endswith("as"):
                before_as_sep = before_as[:-2]
                if before_as_sep and before_as_sep[-1] in (" ", "\t"):
                    raw_lit = before_as_sep.rstrip(" \t")
    return (key, raw_lit) if raw_lit else None


def _parse_js_release_facts(rf_path: str, rf_text: str) -> tuple[list[tuple[str, str]], str | None]:
    rf_text = rf_text.removeprefix("\ufeff")
    if any(ch in rf_text for ch in ("\u2028", "\u2029", "\x00")):
        return [], "unsupported JS release-facts syntax"
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in rf_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip(" \t")
        if not line or line.startswith("//"):
            continue
        parsed = _parse_js_export_line(line)
        if parsed is None:
            return [], "unsupported JS release-facts syntax"
        key, raw_lit = parsed
        if key in seen:
            return [], f"duplicate JS export: {key}"
        seen.add(key)
        if _JS_SINGLE_STR_RE.fullmatch(raw_lit):
            val: Any = raw_lit[1:-1]
        else:
            try:
                val = json.loads(raw_lit)
            except (ValueError, RecursionError):
                return [], f"unparsed {key} declaration"
            if not (val is None or isinstance(val, (str, bool, int)) or (isinstance(val, float) and math.isfinite(val))):
                return [], f"unparsed {key} declaration"
        if key in _JS_TRACKED_KEYS:
            if not isinstance(val, str):
                return [], f"unparsed {key} declaration"
            norm_val = val
            if key == "CODE_MOWER_CLIENT_PACKAGE_SPEC":
                norm_val = pm.group(1) if (pm := _JS_PKG_SPEC_RE.fullmatch(val)) else ""
            items.append((f"{rf_path}:{key}", norm_val))
    return items, None


def _extract_release_fact_items(rf_path: str, rf_text: str) -> tuple[list[tuple[str, str]], str | None]:
    if rf_path.lower().endswith((".js", ".mjs", ".cjs", ".ts")):
        return _parse_js_release_facts(rf_path, rf_text)
    rf_data = _json_or_none(rf_text)
    if not isinstance(rf_data, Mapping):
        return [], "invalid JSON"
    rf_items = [
        (f"{rf_path}:{k}", v.strip())
        for k in _JSON_RELEASE_FACT_KEYS
        if isinstance(v := rf_data.get(k), str) and v.strip()
    ]
    if isinstance(rf_pub := rf_data.get("publicClient"), Mapping) and isinstance(rf_pub.get("version"), str) and rf_pub["version"].strip():
        rf_items.append((f"{rf_path}:publicClient.version", rf_pub["version"].strip()))
    return rf_items, None


def check_web_metadata(
    repo: str,
    target_ver: str,
    *,
    fetch_file: FetchRepoFileFn,
) -> DoctorCheck | None:
    """Validate package.json codemower block and release-facts alignment against target_ver."""
    cname = f"fleet.repo.{repo}.web_metadata"
    pkg_text, status, err = fetch_file("package.json")
    if err is not None:
        return None if status == 404 else DoctorCheck(cname, STATUS_WARN, f"could not read package.json: {err}", detail={"repo": repo})
    pkg = _json_or_none(pkg_text or "")
    if not isinstance(pkg, Mapping) or ("codemower" in pkg and not isinstance(pkg.get("codemower"), Mapping)):
        return DoctorCheck(cname, STATUS_FAIL, "package.json is invalid JSON or invalid codemower block", detail={"repo": repo})
    cm = pkg.get("codemower")
    if not isinstance(cm, Mapping):
        return None
    observed: dict[str, str] = {}
    drifted: list[str] = []
    pub = cm.get("publicClient")
    raw_pub = pub.get("version") if isinstance(pub, Mapping) else cm.get("version")
    if isinstance(raw_pub, str) and (rp := raw_pub.strip()):
        observed["package.json:codemower.publicClient.version"] = _safe_ver(rp)
        if not (norm := _norm_ver(rp)) or not _vers_equal(norm, target_ver):
            drifted.append(f"package.json ({_safe_ver(rp)} != v{target_ver})")
    else:
        drifted.append("package.json codemower.publicClient.version missing")
    declared_rf = cm.get("releaseFactsPath")
    rf_clean = declared_rf.strip() if isinstance(declared_rf, str) else ""
    rf_valid = _safe_rel_path(rf_clean)
    if declared_rf is not None and not rf_valid:
        drifted.append("invalid codemower.releaseFactsPath")
    rf_found, rf_found_path = False, None
    candidates = ([rf_clean] if rf_valid else []) if declared_rf is not None else RELEASE_FACTS_CANDIDATES
    for rf_path in dict.fromkeys(candidates):
        rf_text, rf_status, rf_err = fetch_file(rf_path)
        if rf_err is not None and rf_status == 404 and declared_rf is None:
            continue
        rf_found, rf_found_path = True, rf_path
        if rf_err is not None:
            reason = "missing (HTTP 404)" if rf_status == 404 else f"unreadable ({rf_err})"
            drifted.append(f"{rf_path} {reason}")
            break
        rf_items, rf_parse_err = _extract_release_fact_items(rf_path, rf_text or "")
        if rf_parse_err is not None:
            drifted.append(f"{rf_path} unreadable ({rf_parse_err})")
            break
        if not rf_items:
            drifted.append(f"{rf_path} missing version field")
        else:
            for lb, v in rf_items:
                observed[lb] = _safe_ver(v)
                if lb.endswith(":CODE_MOWER_CLIENT_RELEASE_TAG"):
                    is_drifted = v != f"v{target_ver}"
                else:
                    norm_item = _norm_ver(v)
                    is_drifted = not norm_item or not _vers_equal(norm_item, target_ver)
                if is_drifted:
                    drifted.append(f"{lb} ({_safe_ver(v)} != v{target_ver})")
        break
    detail: dict[str, Any] = {"repo": repo, "target_version": target_ver, "observed": observed, "drifted": drifted, "release_facts_found": rf_found}
    if rf_found_path:
        detail["release_facts_path"] = rf_found_path
    if drifted:
        return DoctorCheck(cname, STATUS_FAIL, f"web metadata drift: {', '.join(drifted)}", detail=detail, remediation="Sync package.json codemower.publicClient.version and release-facts with the latest release.")
    if rf_found:
        return DoctorCheck(cname, STATUS_PASS, f"web metadata aligned at v{target_ver}", detail=detail)
    return DoctorCheck(cname, STATUS_WARN, f"package.json aligned at v{target_ver}, but no release-facts file found", detail=detail)
