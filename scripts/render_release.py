#!/usr/bin/env python3
"""Render current release facts and canonical active-doc version pins from release.yml."""

from __future__ import annotations

import argparse
import os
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
HIST_START = "<!-- code-mower:historical:start -->"
HIST_END = "<!-- code-mower:historical:end -->"
_EXCLUDED_DOC_RE = re.compile(r"(?:^docs/archive/|^docs/v[0-9]+(?:[-.][0-9]+)*-(?:release-notes|qualification|release-runbook|truth-baseline|effectiveness-assessment|context-qualification|guided-context-qualification)\.md\Z|^docs/release-history\.md\Z)")
_ACTIVE_ROOT_DOCS: tuple[str, ...] = ("README.md", "SECURITY.md")
_ACTIVE_SUPPORTING_DOCS: frozenset[str] = frozenset({
    "docs/early-adopter-invite-runbook.md",
    "docs/thin-onboarding.md",
})
_PEP440_VER = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?"
_VER_END = r"(?![0-9A-Za-z_+-]|\.[0-9A-Za-z*])"
_CLI_VAL = r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s`'"|;&()-][^\s`'"|;&()]*)"""
_CLI_FLAGS = rf"(?:[ \t]+--[a-z][a-z0-9-]*(?:={_CLI_VAL}|[ \t]+{_CLI_VAL})?)*?"
_PIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package-spec", re.compile(rf"(?i)(?<![A-Za-z0-9_.-])code[-_.]+mower(?:\s*\[[A-Za-z0-9._,\s-]+\])?\s*==\s*v?({_PEP440_VER}){_VER_END}")),
    ("git-pin", re.compile(rf"(?i)(?<![A-Za-z0-9_.-])codemower-ai/code-mower(?:\.git)?@v({_PEP440_VER}){_VER_END}")),
    ("github-tag-url", re.compile(rf"(?<![A-Za-z0-9.-])github\.com/codemower-ai/code-mower/(?:blob|tree|releases/tag)/v({_PEP440_VER})(?:/|{_VER_END})")),
    ("source-identity", re.compile(rf"This source defines Code Mower `?v({_PEP440_VER})`?{_VER_END}")),
    ("cli-version-flag", re.compile(rf"(?<![A-Za-z0-9_.-])code-mower[ \t]+(?:self-update|upgrade){_CLI_FLAGS}[ \t]+--(?:version(?:[ \t]+|=)[\"']?v?|pin(?:[ \t]+|=)[\"']?v)({_PEP440_VER}){_VER_END}")),
    ("release-version-default", re.compile(rf"(?<![A-Za-z0-9_])RELEASE_VERSION=\"?\$\{{RELEASE_VERSION:-({_PEP440_VER})\}}\"?")),
    ("release-identity-tag", re.compile(rf"(?<![A-Za-z0-9_.-])release_identity\.py[ \t]+--tag(?:[ \t]+|=)[\"']?v({_PEP440_VER}){_VER_END}")),
    ("pypi-tag-example", re.compile(rf"Choose the exact release tag, such as `v({_PEP440_VER})`")),
    ("pypi-init-version", re.compile(rf"in `pyproject\.toml` and `src/code_mower/__init__\.py` to `({_PEP440_VER})`")),
    ("pypi-changelog-num", re.compile(rf"Add exactly one matching `## ({_PEP440_VER})`")),
    ("pypi-changelog-vtag", re.compile(rf"\(or `## v({_PEP440_VER})`\) CHANGELOG heading")),
    ("pypi-neutral-heading", re.compile(rf"A neutral heading such as `## ({_PEP440_VER}) — release`")),
    ("pypi-substitute-note", re.compile(rf"^substitute v({_PEP440_VER}): its candidate-before-tag procedure")),
    ("cli-version-output", re.compile(rf"(?<![A-Za-z0-9_])(?:must print|Expect)[ \t]+`code-mower[ \t]+({_PEP440_VER})`")),
    ("invite-start-here", re.compile(rf"(?<!\S)Start here \(v({_PEP440_VER})\):")),
    ("thin-onboarding-intro", re.compile(rf"(?<!\S)In `v({_PEP440_VER})`, Code Mower's standard onboarding\b")),
    ("thin-onboarding-callout", re.compile(rf"^>[ \t]+\*\*v({_PEP440_VER}) zero-workflow\b")),
    ("current-version-phrase", re.compile(rf"(?<!\S)(?:and )?remain available in (?:current )?v({_PEP440_VER}){_VER_END}")),
    ("install-migration-intro", re.compile(rf"^In v({_PEP440_VER}), (?:new repositories use|legacy copied-workflow)\b")),
    ("confirm-tag-published", re.compile(rf"\bConfirm `v({_PEP440_VER})` is published\b")),
    ("use-tag-pin-below", re.compile(rf"\bbefore using the `v({_PEP440_VER})` pin below\b")),
    ("verify-tag-and-spec", re.compile(rf"\bVerify the v({_PEP440_VER}) tag and `code-mower==")),
    ("uses-exact-install-pin", re.compile(rf"(?<!\S)v({_PEP440_VER}) uses the exact install pin `code-mower==")),
    ("source-defines-entrypoint", re.compile(rf"\bThe v({_PEP440_VER}) source defines package-index entrypoint\b")),
    ("checklist-pilot-source", re.compile(rf"\bThe v({_PEP440_VER}) supervised-pilot source includes\b")),
    ("github-tag-paren", re.compile(rf"\(GitHub tag `v({_PEP440_VER})`\)\. Confirm that the tag and package version are published\b")),
    ("install-cloud-gate-ver", re.compile(rf"\*\*Pure Cloud Gate \(`v({_PEP440_VER})`\)\.\*\* Follow the \[zero-workflow onboarding guide\]")),
    ("upgrade-tool-heading", re.compile(rf"^## 2\. Upgrade The Tool To v({_PEP440_VER}){_VER_END}")),
    ("quickstart-source-pin", re.compile(rf"\bnot the v({_PEP440_VER}) source pin\)")),
    ("quickstart-release-line", re.compile(rf"^`({_PEP440_VER})` is the supervised-pilot release line\.")),
    ("readme-after-pub", re.compile(rf"\bAfter v({_PEP440_VER}) publication, use the$")),
    ("rehearsal-sequence", re.compile(rf"^v({_PEP440_VER}) sequence\.")),
    ("rehearsal-candidate-first", re.compile(rf"\bFor v({_PEP440_VER}) build the merge-SHA candidate first\b")),
    ("readme-slack-surface", re.compile(rf"^v({_PEP440_VER}) retains the basic Slack control surface\b")),
    ("security-slack-surface", re.compile(rf"(?<!\S)`v({_PEP440_VER})` retains the basic Slack control surface\b")),
    ("cloud-gate-upgrade-target", re.compile(rf"\bupgrading an enforced Cloud Gate instance to `v({_PEP440_VER})`")),
    ("capabilities-posture-header", re.compile(rf"^\|\s*Area\s*\|\s*v({_PEP440_VER})\s+posture\s*\|")),
    ("outside-current-version", re.compile(rf"\b(?:are|remain) outside v({_PEP440_VER}){_VER_END}")),
    ("slack-still-rejects", re.compile(rf"(?<!\S)v({_PEP440_VER}) still rejects\b")),
    ("slack-hosted-app", re.compile(rf"\bThe v({_PEP440_VER}) hosted app\b")),
)
_CHECK_ONLY_PIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("readme-whats-new", re.compile(rf"^### What's New In v({_PEP440_VER}){_VER_END}")),
)
_MD_TAG_LINK_RE = re.compile(
    rf"\[([^\[\]\n]+)\]\((https?://github\.com/codemower-ai/code-mower/(?:blob|tree|releases/tag)/v({_PEP440_VER})(?:/|{_VER_END})[^)\s]*)\)"
)
_LABEL_VTAG_RE = re.compile(rf"(?<![A-Za-z0-9_.-])v({_PEP440_VER}){_VER_END}")
_QUALIFICATION_LINK_RE = re.compile(rf"\[v({_PEP440_VER}) qualification contract\]\((v[0-9a-zA-Z._-]+-qualification\.md)\)")
_RUNBOOK_LINK_RE = re.compile(r"\[((?:the )?(?:candidate|current) runbook)\]\((v[0-9a-zA-Z._-]+-release-runbook\.md)\)")
_SECURITY_SUPPORTED_RE = re.compile(rf"\bSecurity fixes target the latest published ([0-9]+)\.x release \((current release line: )?v({_PEP440_VER})\) and `main`\.")


def _replace_region(text: str, body: str, path: Path) -> str:
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) >= text.index(END):
        raise ValueError(f"{path} must contain exactly one ordered release-facts region")
    prefix, rest = text.split(START, 1)
    _, suffix = rest.split(END, 1)
    eol = "\r\n" if rest.startswith("\r\n") else "\n"
    rendered_body = eol.join(body.rstrip().splitlines())
    return f"{prefix}{START}{eol}{rendered_body}{eol}{END}{suffix}"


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


def _resolve_repo_path(root: Path, relative: Path) -> Path:
    rel_posix = relative.as_posix()
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"path escapes repository root: {rel_posix!r}")
    cur = root
    for part in relative.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"refusing symlinked path: {rel_posix!r}")
    if not cur.resolve().is_relative_to(root):
        raise ValueError(f"path escapes repository root: {rel_posix!r}")
    return cur


def _resolve_doc_path(
    root: Path, relative: Path, *, allow_readme: bool = False, allow_root_docs: bool = False,
) -> Path:
    resolved = _resolve_repo_path(root, relative)
    norm = resolved.relative_to(root)
    if (
        (allow_readme and norm.as_posix() == "README.md")
        or (allow_root_docs and norm.as_posix() in _ACTIVE_ROOT_DOCS)
        or (len(norm.parts) >= 2 and norm.parts[0] == "docs" and norm.suffix == ".md")
    ):
        return resolved
    raise ValueError(f"managed doc path must be a docs/*.md file: {relative.as_posix()!r}")


def _current_package_version(repo_root: Path, metadata_version: str) -> str:
    pyproject = _resolve_repo_path(repo_root.expanduser().resolve(), Path("pyproject.toml"))
    if not pyproject.is_file():
        return metadata_version
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version") if isinstance(data.get("project"), dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("pyproject.toml is missing [project].version")
    if version.strip() != metadata_version:
        raise ValueError(f"pyproject.toml version ({version.strip()}) does not match release.yml ({metadata_version})")
    return version.strip()


def _load_canonical_doc_paths(repo_root: Path) -> set[str] | None:
    root = repo_root.expanduser().resolve()
    manifest = _resolve_repo_path(root, Path("docs/docs-manifest.yml"))
    if not manifest.is_file():
        return None
    try:
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"cannot parse docs/docs-manifest.yml: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(docs := data.get("documents"), list):
        raise ValueError("docs/docs-manifest.yml must define a documents list")
    out: set[str] = set()
    for entry in docs:
        if not isinstance(entry, dict):
            raise ValueError("docs/docs-manifest.yml entries must be mappings")
        status = entry.get("status")
        rel = entry.get("path")
        if status == "canonical":
            if not isinstance(rel, str) or not rel.strip():
                raise ValueError("docs/docs-manifest.yml canonical entry is missing path")
            out.add(_resolve_doc_path(root, Path(rel)).relative_to(root).as_posix())
        elif status == "supporting" and isinstance(rel, str) and Path(rel.strip()).as_posix() in _ACTIVE_SUPPORTING_DOCS:
            out.add(_resolve_doc_path(root, Path(rel.strip())).relative_to(root).as_posix())
    return out


def _iter_active_doc_paths(root: Path) -> list[Path]:
    canonical = _load_canonical_doc_paths(root)
    candidates: list[Path] = []
    seen: set[Path] = set()
    for root_doc in _ACTIVE_ROOT_DOCS:
        if (doc_path := _resolve_doc_path(root, Path(root_doc), allow_root_docs=True)).is_file():
            candidates.append(doc_path)
            seen.add(doc_path)
    if canonical is not None:
        for rel in sorted(canonical):
            if not _EXCLUDED_DOC_RE.search(rel) and (path := _resolve_repo_path(root, Path(rel))).is_file() and path not in seen:
                candidates.append(path)
                seen.add(path)
        return candidates
    if not (docs_dir := _resolve_repo_path(root, Path("docs"))).is_dir():
        return candidates
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(docs_dir, followlinks=False):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _EXCLUDED_DOC_RE.search((Path(dirpath) / d).relative_to(root).as_posix() + "/")
            and _resolve_repo_path(root, (Path(dirpath) / d).relative_to(root))
        ]
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            rel_path = (Path(dirpath) / name).relative_to(root)
            if not _EXCLUDED_DOC_RE.search(rel_path.as_posix()) and (safe := _resolve_repo_path(root, rel_path)).is_file() and safe not in seen:
                found.append(safe)
                seen.add(safe)
    return candidates + sorted(found, key=lambda p: p.relative_to(root).as_posix())


def _scan_and_rewrite_doc(
    text: str, rel: str, current_version: str, *, doc_links: tuple[str, str] | None = None,
) -> tuple[str, list[str]]:
    findings: list[str] = []
    out_lines: list[str] = []
    in_hist = False
    qual_doc, runbook_doc = doc_links if doc_links is not None else (None, None)
    for lineno, raw_line in enumerate(text.splitlines(keepends=True), 1):
        line = raw_line.rstrip("\r\n")
        eol = raw_line[len(line):]
        stripped = line.strip()
        if stripped in (HIST_START, HIST_END):
            want = stripped == HIST_START
            if want == in_hist:
                raise ValueError(f"{rel}:{lineno}: {'nested' if want else 'unmatched'} {stripped} marker")
            in_hist = want
            out_lines.append(raw_line)
            continue
        if in_hist:
            out_lines.append(raw_line)
            continue
        updated = line
        def _sync_md_tag_link(m: re.Match[str], lineno: int = lineno) -> str:
            label, url, url_ver = m.group(1), m.group(2), m.group(3)
            tags = list(_LABEL_VTAG_RE.finditer(label))
            if len(tags) != 1 or (label_ver := tags[0].group(1)) == current_version or label_ver != url_ver:
                return m.group(0)
            findings.append(f"{rel}:{lineno}: stale github-tag-link-label {label_ver!r} (expected {current_version!r})")
            s, e = tags[0].start(1), tags[0].end(1)
            return f"[{label[:s]}{current_version}{label[e:]}]({url})"
        updated = _MD_TAG_LINK_RE.sub(_sync_md_tag_link, updated)
        def _sync_security_supported(m: re.Match[str], lineno: int = lineno) -> str:
            series, label, found = m.group(1), m.group(2) or "", m.group(3)
            want_series = current_version.split("!", 1)[-1].split(".", 1)[0]
            if series == want_series and found == current_version:
                return m.group(0)
            findings.append(
                f"{rel}:{lineno}: stale security-supported-version '{series}.x (v{found})' "
                f"(expected '{want_series}.x (v{current_version})')"
            )
            return f"Security fixes target the latest published {want_series}.x release ({label}v{current_version}) and `main`."
        updated = _SECURITY_SUPPORTED_RE.sub(_sync_security_supported, updated)
        if qual_doc is not None and runbook_doc is not None:
            def _sync_qual(m: re.Match[str], lineno: int = lineno) -> str:
                if m.group(1) == current_version and m.group(2) == qual_doc:
                    return m.group(0)
                findings.append(f"{rel}:{lineno}: stale qualification-link {m.group(2)!r} (expected {qual_doc!r})")
                return f"[v{current_version} qualification contract]({qual_doc})"
            def _sync_runbook(m: re.Match[str], lineno: int = lineno) -> str:
                if m.group(2) == runbook_doc:
                    return m.group(0)
                findings.append(f"{rel}:{lineno}: stale runbook-link {m.group(2)!r} (expected {runbook_doc!r})")
                return f"[{m.group(1)}]({runbook_doc})"
            updated = _QUALIFICATION_LINK_RE.sub(_sync_qual, updated)
            updated = _RUNBOOK_LINK_RE.sub(_sync_runbook, updated)
        for kind, rx in _PIN_PATTERNS:
            def _sub(m: re.Match[str], kind: str = kind, lineno: int = lineno) -> str:
                if (found := m.group(1)) == current_version:
                    return m.group(0)
                findings.append(f"{rel}:{lineno}: stale {kind} {found!r} (expected {current_version!r})")
                s, e = m.start(1) - m.start(0), m.end(1) - m.start(0)
                return f"{m.group(0)[:s]}{current_version}{m.group(0)[e:]}"
            updated = rx.sub(_sub, updated)
        for kind, rx in _CHECK_ONLY_PIN_PATTERNS:
            for m in rx.finditer(updated):
                if (found := m.group(1)) != current_version:
                    findings.append(
                        f"{rel}:{lineno}: stale {kind} {found!r} (expected {current_version!r}; "
                        "wrap prior release highlights in historical markers and add a new section)"
                    )
        out_lines.append(updated + eol)
    if in_hist:
        raise ValueError(f"{rel}: unclosed {HIST_START} marker")
    return "".join(out_lines), findings


def _read_exact(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_exact(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(content)


def _stage_active_docs(
    root: Path, current_version: str, staged: dict[Path, tuple[str, str]],
    *, doc_links: tuple[str, str] | None = None,
) -> list[str]:
    findings: list[str] = []
    for path in _iter_active_doc_paths(root):
        rel = path.relative_to(root).as_posix()
        orig = staged[path][0] if path in staged else _read_exact(path)
        cur = staged[path][1] if path in staged else orig
        rewritten, doc_findings = _scan_and_rewrite_doc(cur, rel, current_version, doc_links=doc_links)
        findings.extend(doc_findings)
        if rewritten != orig:
            staged[path] = (orig, rewritten)
        else:
            staged.pop(path, None)
    return findings


def _commit_staged(root: Path, staged: dict[Path, tuple[str, str]]) -> list[str]:
    changed: set[str] = set()
    for path, (orig, new_text) in staged.items():
        if new_text != orig:
            _write_exact(path, new_text)
            changed.add(path.relative_to(root).as_posix())
    return sorted(changed, key=lambda p: (p not in _ACTIVE_ROOT_DOCS, p))


def find_active_doc_version_drift(
    repo_root: Path, current_version: str, *, doc_links: tuple[str, str] | None = None,
) -> list[str]:
    return _stage_active_docs(repo_root.expanduser().resolve(), current_version, {}, doc_links=doc_links)


def sync_active_doc_version_pins(
    repo_root: Path, current_version: str, *, check: bool = False, doc_links: tuple[str, str] | None = None,
) -> list[str]:
    root = repo_root.expanduser().resolve()
    staged: dict[Path, tuple[str, str]] = {}
    findings = _stage_active_docs(root, current_version, staged, doc_links=doc_links)
    if check:
        if findings:
            raise ValueError("active-doc version drift detected:\n  " + "\n  ".join(findings))
        return []
    return _commit_staged(root, staged)


def render(repo_root: Path, *, check: bool) -> list[str]:
    root = repo_root.expanduser().resolve()
    _resolve_repo_path(root, Path("release.yml"))
    metadata = load_release_metadata(root)
    current_version = _current_package_version(root, metadata.version)
    doc_links = (Path(metadata.documents["qualification"]).name, Path(metadata.documents["runbook"]).name)
    regions = {
        Path("README.md"): _readme_body(metadata),
        Path(metadata.documents["installation"]): _install_body(metadata),
        Path(metadata.documents["publication"]): _publication_body(metadata),
    }
    region_changed: list[str] = []
    staged: dict[Path, tuple[str, str]] = {}
    for relative, body in regions.items():
        path = _resolve_doc_path(root, relative, allow_readme=True)
        orig = _read_exact(path)
        _scan_and_rewrite_doc(orig, relative.as_posix(), current_version, doc_links=doc_links)
        rendered = _replace_region(orig, body, path)
        if orig != rendered:
            region_changed.append(relative.as_posix())
            staged[path] = (orig, rendered)
    if check:
        drift = find_active_doc_version_drift(root, current_version, doc_links=doc_links)
        errors = [*(["release facts are stale in: " + ", ".join(region_changed)] if region_changed else []), *(["active-doc version drift detected:\n  " + "\n  ".join(drift)] if drift else [])]
        if errors:
            raise ValueError("; ".join(errors))
        return []
    _stage_active_docs(root, current_version, staged, doc_links=doc_links)
    return _commit_staged(root, staged)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Render release-facts regions and synchronize canonical active-doc version pins "
            "outside historical blocks from release.yml."
        )
    )
    parser.add_argument("--repo", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Fail closed if release-facts regions or active-doc version pins are stale.")
    mode.add_argument("--write", action="store_true", help="Write updated release-facts regions and active-doc version pins in place (default).")
    args = parser.parse_args(argv)
    try:
        changed = render(args.repo.expanduser().resolve(), check=args.check)
    except (OSError, ValueError, ReleaseMetadataError) as exc:
        parser.exit(1, f"Release rendering refused: {exc}\n")
    print("release facts are current" if not changed else "updated: " + ", ".join(changed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
