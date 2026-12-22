#!/usr/bin/env python3
"""Render current release facts from release.yml into maintained documentation."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from code_mower.release_metadata import ReleaseMetadataError, load_release_metadata  # noqa: E402


START = "<!-- code-mower:release-facts:start -->"
END = "<!-- code-mower:release-facts:end -->"
_EXCLUDED_DOC_RE = re.compile(r"(?:^docs/archive/|^docs/v[0-9]+(?:[-.][0-9]+)*-(?:release-notes|qualification|release-runbook|truth-baseline|effectiveness-assessment|context-qualification|guided-context-qualification)\.md\Z|^docs/release-history\.md\Z)")
_HISTORICAL_H2_RE = re.compile(r"(?i)^#{1,6}\s+(?!.*\b(?:migrat\w*|upgrad\w*)\b).*(?:\b(?:history|historical|changelog|archived|legacy)\b|\bv[0-9]+\.[0-9]+\.[0-9]+\s+post-merge\s+release\s+runbook\b)")
_HIST_HEADING_SKIP_RE = re.compile(r"(?i)(?:^(?!.*\b(?:migrat\w*|upgrad\w*)\b).*\b(?:history|historical|changelog|prior|previous|archived|legacy)\b|\b(?:post-merge\s+release\s+runbook|onward|compatibility|shipped\s+in|foundation\s+in|complete\s+for|phase\s+[0-9])\b)")
_SEMVER_VER = r"[0-9]+\.[0-9]+\.[0-9]+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview|post|dev)[-_.]?[0-9]*)?"
_HEADING_VER_RE = re.compile(rf"(?i)(?:^#{{1,6}}\s+|(?:\bcode[-_\s]?mower|\bcurrent|\brelease|\bupgrad\w*|\bto|\bin|\band)\s+)[`*_]*v({_SEMVER_VER})[`*_]*(?![0-9A-Za-z_-]|\.[0-9A-Za-z])")
_CM_CMD_RE = re.compile(r"(?:\bcode-mower(?=\s)|release_identity\.py)")
_CLAUSE_SPLIT_RE = re.compile(r"(?:;|(?<!\be\.g)(?<!\bi\.e)\.(?=\s|$)|\band\b|\bbut\b)", re.IGNORECASE)
_HISTORICAL_PREFIX_RE = re.compile(r"(?i)(?:(?:\bsince|\bdeprecated\s+in|\bintroduced\s+in|\bsuperseded|\b(?:upgrad(?:e|ed|ing)|migrat(?:e|ed|ing|ion))\s+from(?:\s+(?:legacy|prior|previous|older|release|code\s+mower))*|\bmcp\s+sdk)\s+[`'\"]?\s*\Z|(?:\bfor\s+example\b|\be\.g\.)[,:]?\s+(?:published\s+)?[`'\"]?\s*\Z)")
_EXAMPLE_PREFIX_RE = re.compile(r"(?i)(?:\bfor\s+example\b|\be\.g\.)[,:]?\s+(?:published\s+)?[`'\"]?\s*\Z")
_PEP440_VER = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?"
_VER_END = r"(?![0-9A-Za-z_-]|\.[0-9A-Za-z])"
_PLACEHOLDER_TAG_RE = re.compile(rf"`v({_PEP440_VER})`")
_CURRENT_SURFACE_PATTERNS: tuple[tuple[str, bool, re.Pattern[str]], ...] = (
    ("package-spec", False, re.compile(rf"(?i)(?<![A-Za-z0-9_.-])code[-_]mower(?:\[[A-Za-z0-9._,\s-]+\])?\s*={{2,3}}\s*v?({_PEP440_VER}){_VER_END}")),
    ("upgrade-version", False, re.compile(rf"(?i)(?<![A-Za-z0-9-])--(?:target-|to-)?version(?:\s+|=)[`'\"]?v?({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("cli-version", False, re.compile(rf"(?<![A-Za-z0-9_.-])code-mower\s+v?({_PEP440_VER}){_VER_END}")),
    ("reusable-ref", False, re.compile(rf"(?i)(?<![A-Za-z0-9-])--reusable-ref(?:\s+|=)[`'\"]?v({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("cmd-ref", False, re.compile(rf"(?i)(?<![A-Za-z0-9-])--(?:target-ref|ref|pin|tag)(?:\s+|=)[`'\"]?v({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("release-var", False, re.compile(rf"(?:(?:RELEASE_(?:VERSION|TAG)|CODE_MOWER_(?:STANDALONE_REF|VERSION|TAG))(?:=|:?-))[`'\"]?v?({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("git-pin", False, re.compile(rf"codemower-ai/code-mower\.git@v({_PEP440_VER}){_VER_END}")),
    ("current-version", True, re.compile(rf"(?i)\bcurrent\s+[`*_]*v({_PEP440_VER})[`*_]*{_VER_END}")),
    ("runtime-image", False, re.compile(rf"code-mower-runtime:v({_PEP440_VER}){_VER_END}")),
    ("start-here", True, re.compile(rf"(?i)\bStart\s+here\s*\(v({_PEP440_VER})\)")),
    ("blob-tag", False, re.compile(rf"github\.com/codemower-ai/code-mower/blob/v({_PEP440_VER})/")),
    ("blob-label", False, re.compile(rf"\[[^\]\n]*?`?v({_PEP440_VER})`?[^\]\n]*\]\(https://github\.com/codemower-ai/code-mower/blob/v{_PEP440_VER}/")),
    ("release-link", False, re.compile(rf"github\.com/codemower-ai/code-mower/releases/tag/v({_PEP440_VER})")),
    ("release-label", False, re.compile(rf"\[[^\]\n]*?`?v({_PEP440_VER})`?[^\]\n]*\]\(https://github\.com/codemower-ai/code-mower/releases/tag/v{_PEP440_VER}\)")),
    ("release-tag", False, re.compile(rf"(?i)(?:\bCode\s+Mower\s+|\bConfirm\s+|\bGitHub\s+tag\s+|\bLive\s+|\brecommended\s+in\s+)[`*_]*v({_SEMVER_VER})[`*_]*{_VER_END}")),
    ("install-pin-tag", False, re.compile(rf"(?i)(?<![A-Za-z0-9=-])[`*_]*v({_SEMVER_VER})[`*_]*\s+(?:pin|source\s+pin|publication|uses\s+the\s+exact\s+install\s+pin|posture|deployment\s+posture|supervised-pilot\s+source|hosted\s+app|retains\s+the|qualification\s+contract|runbook)\b")),
    ("release-line", False, re.compile(rf"(?i)(?<![A-Za-z0-9=-])[`*_]*v?({_SEMVER_VER})[`*_]*\s+is\s+the\s+supervised-pilot\s+release\s+line\b")),
    ("current-claim", True, re.compile(rf"(?i)\b(?:remain(?:s)?\s+(?:outside|available\s+in|included\s+in)|are\s+outside|on\s+clean\s+repositories\s+in)\s+[`*_]*v({_SEMVER_VER})[`*_]*{_VER_END}")),
)


def _replace_region(text: str, body: str, path: Path) -> str:
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) >= text.index(END):
        raise ValueError(f"{path} must contain exactly one ordered release-facts region")
    prefix, rest = text.split(START, 1)
    _, suffix = rest.split(END, 1)
    return f"{prefix}{START}\n{body.rstrip()}\n{END}{suffix}"


def _readme_body(metadata) -> str:
    notes = metadata.documents["notes"]
    qualification = metadata.documents["qualification"]
    return (
        f"This source defines Code Mower `{metadata.tag}`, with package spec\n"
        f"`{metadata.package_spec}`. Confirm the release tag on GitHub Releases and the package\n"
        "version on the selected index before using an index install command; source version\n"
        "and publication state are separate facts.\n"
        f"Python {metadata.python_minimum} or newer is required.\n"
        f"See the [release notes](https://github.com/codemower-ai/code-mower/blob/main/{notes})\n"
        f"and [qualification contract](https://github.com/codemower-ai/code-mower/blob/main/{qualification})."
    )


def _install_body(metadata) -> str:
    qualification = Path(metadata.documents["qualification"]).name
    runbook = Path(metadata.documents["runbook"]).name
    return (
        f"{metadata.tag} uses the exact install pin `{metadata.package_spec}` and requires Python\n"
        f"{metadata.python_minimum} or newer. Confirm that version is published on the selected index, then\n"
        "verify the command path and version after installing. The\n"
        f"[qualification contract]({qualification}) defines the required evidence. Use the\n"
        f"[candidate runbook]({runbook}) for prepublication local-wheel rehearsals."
    )


def _publication_body(metadata) -> str:
    runbook = Path(metadata.documents["runbook"]).name
    qualification = Path(metadata.documents["qualification"]).name
    return (
        "Code Mower users install from PyPI. For the current release, build the immutable\n"
        "merge-SHA candidate first, qualify those retained bytes, then tag and publish the\n"
        "unchanged SHA. The release workflow retrieves and verifies the candidate without\n"
        f"rebuilding. Follow the [{metadata.tag} runbook]({runbook}) and\n"
        f"[qualification contract]({qualification}); observed evidence belongs on the release\n"
        "issue and GitHub Release.\n\n"
        "```bash\n"
        f'CODE_MOWER_PYTHON="$(command -v python{metadata.python_minimum})"\n'
        f'pipx install --python "$CODE_MOWER_PYTHON" {metadata.package_spec}\n'
        "```"
    )


def _current_package_version(repo_root: Path, metadata_version: str) -> str:
    if not (pyproject := repo_root / "pyproject.toml").is_file(): return metadata_version  # noqa: E701
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version") if isinstance(data.get("project"), dict) else None
    if not isinstance(version, str) or not version.strip(): raise ValueError("pyproject.toml is missing [project].version")  # noqa: E701
    if version.strip() != metadata_version: raise ValueError(f"pyproject.toml version ({version.strip()}) does not match release.yml ({metadata_version})")  # noqa: E701
    return version.strip()
def _load_frozen_doc_paths(repo_root: Path) -> set[str]:
    if not (manifest := repo_root / "docs" / "docs-manifest.yml").is_file() or manifest.is_symlink(): return set()  # noqa: E701
    try: data = yaml.safe_load(manifest.read_text(encoding="utf-8"))  # noqa: E701
    except yaml.YAMLError as exc: raise ValueError(f"cannot parse docs/docs-manifest.yml: {exc}") from exc  # noqa: E701
    return {str(e["path"]) for e in docs if isinstance(e, dict) and isinstance(e.get("path"), str) and e.get("status") in {"frozen", "archived"}} if isinstance(data, dict) and isinstance(docs := data.get("documents"), list) else set()
def find_active_doc_version_drift(repo_root: Path, current_version: str, *, previous_version: str | None = None) -> list[str]:
    candidates = ([r] if (r := repo_root / "README.md").is_file() and not r.is_symlink() else []) + (sorted(d.rglob("*.md")) if (d := repo_root / "docs").is_dir() else [])
    if not candidates: return []  # noqa: E701
    frozen, findings = _load_frozen_doc_paths(repo_root), []
    for path in candidates:
        if path.is_symlink() or not path.is_file() or (rel := path.relative_to(repo_root).as_posix()) in frozen or _EXCLUDED_DOC_RE.search(rel): continue  # noqa: E701
        lines = path.read_text(encoding="utf-8").splitlines()
        if re.search(r"\b(?:this document records the historical |historical:\s+this (?:transcript|document) is pinned to .*not current installation guidance)\b", " ".join(s.lower() for s in (x.strip() for x in lines) if s)[:400]): continue  # noqa: E701
        in_fence, in_hist_para, in_cm_cmd, scopes, pending_hist, cur_depth, sec_lines, prev_line, placeholders = False, False, False, list[tuple[int, bool]](), None, 0, 0, "", set[str]()
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith(("```", "~~~")): in_fence, prev_line, in_cm_cmd = not in_fence, "", False; continue  # noqa: E701, E702
            hm = None if in_fence else re.match(r"^(#{1,6})\s+", stripped)
            if hm is not None:
                cur_depth = len(hm.group(1))
                while scopes and scopes[-1][0] >= cur_depth: scopes.pop()  # noqa: E701
                if _HISTORICAL_H2_RE.match(stripped): scopes.append((cur_depth, True))  # noqa: E701
                elif scopes and scopes[-1][1] and re.search(r"(?i)\bcurrent\b", stripped): scopes.append((cur_depth, False))  # noqa: E701
                pending_hist, in_hist_para, sec_lines, prev_line, placeholders = None, False, 0, "", (set() if cur_depth <= 2 else placeholders)
            if not stripped:
                if pending_hist is not None and not (scopes and scopes[-1][1]): scopes.append((pending_hist, True)); pending_hist = None  # noqa: E701, E702
                in_hist_para, prev_line, in_cm_cmd = False, "", False; continue  # noqa: E702
            is_cm_cmd, in_hist = in_cm_cmd or bool(_CM_CMD_RE.search(line)), bool(scopes and scopes[-1][1])
            if not in_fence and hm is None:
                sec_lines += 1
                if not in_hist and pending_hist is None and sec_lines <= 3 and re.search(r"(?i)\bthe\s+following\b(?:(?!\.\s|[!?;]).)*\b(?:is|are)\s+historical\s+evidence\b", stripped): pending_hist = cur_depth or 1  # noqa: E701
                if sec_lines <= 5 and ("placeholder" in stripped.lower() or "placeholder" in prev_line.lower()): placeholders.update(t for t in _PLACEHOLDER_TAG_RE.findall(f"{prev_line} {stripped}") if t.startswith(f"{current_version}-"))  # noqa: E701
            if not in_hist:
                if hm is not None and not _HIST_HEADING_SKIP_RE.search(stripped) and re.match(r"(?i)^#{1,6}\s+(?:[`*_]*v[0-9]+\.[0-9]+\.[0-9]+\b|.*\b(?:code[-_\s]?mower|release|current|client|migrat\w*|upgrad\w*|what'?s\s+new|runbook|qualification|cloud\s+gate)\b)", stripped):
                    for m in _HEADING_VER_RE.finditer(stripped):
                        if (found := m.group(1)) != current_version and not _HISTORICAL_PREFIX_RE.search(_CLAUSE_SPLIT_RE.split(stripped[:m.start()])[-1][-48:]): findings.append(f"{rel}:{lineno}: stale heading-version {found!r} (expected {current_version!r})")  # noqa: E701
                for kind, strict_current, rx in _CURRENT_SURFACE_PATTERNS:
                    for m in rx.finditer(line):
                        if (found := m.group(1)) == current_version or (kind == "runtime-image" and found in placeholders) or (in_hist_para and kind in {"release-link", "release-label"}) or (pending_hist is not None and re.search(r"(?i)^(?:(?!\.\s|[!?;]).)*\b(?:is|are)\s+historical\s+evidence\b", line[m.end():])): continue  # noqa: E701
                        pfx = line[:m.start()]
                        if kind in {"upgrade-version", "cmd-ref"} and not (in_cm_cmd or _CM_CMD_RE.search(re.split(r"[`;|]|&&|\|\|", pfx)[-1])): continue  # noqa: E701
                        if kind in {"blob-tag", "release-link"} and (lb := pfx.rfind("[")) != -1 and "](" in pfx[lb:]: pfx = pfx[:lb]  # noqa: E701
                        carry_prev = bool(prev_line) and not in_fence and not re.match(r"^(?:[-*+]\s|\d+\.\s|#|\|)", stripped)
                        clause = _CLAUSE_SPLIT_RE.split(f"{prev_line} {pfx}" if carry_prev else pfx)[-1][-48:]
                        if kind in {"release-link", "release-label"} and previous_version and found == previous_version and (kind == "release-link" or m.group(0).endswith(f"/tag/v{found})")) and re.search(r"(?i)\bpublished\s+baseline(?:\s+is)?\s*\Z", clause): continue  # noqa: E701
                        if not (_EXAMPLE_PREFIX_RE if strict_current else _HISTORICAL_PREFIX_RE).search(clause): findings.append(f"{rel}:{lineno}: stale {kind} {found!r} (expected {current_version!r})")  # noqa: E701
            if not in_fence and re.search(r"(?i),\s*building\s+on\s*\Z", stripped): in_hist_para = True  # noqa: E701
            in_cm_cmd, prev_line = is_cm_cmd and stripped.endswith("\\"), ("" if in_fence else stripped)
    return findings


def render(repo_root: Path, *, check: bool) -> list[str]:
    metadata = load_release_metadata(repo_root)
    regions = {
        Path("README.md"): _readme_body(metadata),
        Path(metadata.documents["installation"]): _install_body(metadata),
        Path(metadata.documents["publication"]): _publication_body(metadata),
    }
    changed: list[str] = []
    for relative, body in regions.items():
        path = repo_root / relative
        current = path.read_text(encoding="utf-8")
        rendered = _replace_region(current, body, path)
        if current != rendered:
            changed.append(relative.as_posix())
            if not check:
                path.write_text(rendered, encoding="utf-8")
    if check:
        drift = find_active_doc_version_drift(repo_root, _current_package_version(repo_root, metadata.version), previous_version=metadata.previous_version)
        errors = [*(["release facts are stale in: " + ", ".join(changed)] if changed else []), *(["active-doc version drift detected:\n  " + "\n  ".join(drift)] if drift else [])]
        if errors:
            raise ValueError("; ".join(errors))
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        changed = render(args.repo.expanduser().resolve(), check=args.check)
    except (OSError, ValueError, ReleaseMetadataError) as exc:
        parser.exit(1, f"Release rendering refused: {exc}\n")
    print("release facts are current" if not changed else "updated: " + ", ".join(changed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
