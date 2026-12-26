#!/usr/bin/env python3
"""Render current release facts from release.yml into maintained documentation."""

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
_PEP440_VER = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?"
_VER_END = r"(?![0-9A-Za-z+-]|_[0-9A-Za-z]|\.[0-9A-Za-z*])"
_TOKEN_START = r"(?<![A-Za-z0-9.-])(?<![A-Za-z0-9]_)"
_CLI_VAL = r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s`'"|;&()-][^\s`'"|;&()]*)"""
_CLI_FLAG_TOKENS = rf"(?:[ \t]+--[a-z][a-z0-9-]*(?:={_CLI_VAL}|[ \t]+{_CLI_VAL})?)*?"
_GITHUB_TAG_URL = rf"https?://github\.com/codemower-ai/code-mower/(?:blob|releases/tag)/v{_PEP440_VER}(?:/|{_VER_END})"
_CO_TAG_RE = re.compile(rf"(?<![A-Za-z0-9./:@=<>!~-])(?<![A-Za-z0-9]_)v({_PEP440_VER}){_VER_END}")
_BLOCK_BREAK_RE = re.compile(r"^[ \t]*(?:[-*+][ \t]+|\d+\.[ \t]+|#+[ \t]+)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(?=[ \t\r\n]+|\Z)")
_NON_TAG_LINK_RE = re.compile(
    r"\[[^\[\]]*\]\((?!https?://github\.com/codemower-ai/code-mower/(?:blob|releases/tag)/v)[^)]*\)"
)
_PIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package-spec", re.compile(rf"(?i){_TOKEN_START}code[-_.]+mower(?:\s*\[[A-Za-z0-9._,\s-]+\])?\s*==\s*v?({_PEP440_VER}){_VER_END}")),
    ("git-pin", re.compile(rf"(?i){_TOKEN_START}codemower-ai/code-mower(?:\.git)?@v({_PEP440_VER}){_VER_END}")),
    ("github-tag-url", re.compile(rf"github\.com/codemower-ai/code-mower/(?:blob|releases/tag)/v({_PEP440_VER})(?:/|{_VER_END})")),
    ("github-tag-link-label", re.compile(rf"\[[^\[\]\n]*?{_TOKEN_START}v({_PEP440_VER}){_VER_END}[^\[\]\n]*\]\({_GITHUB_TAG_URL}")),
    ("cli-version-flag", re.compile(rf"{_TOKEN_START}code-mower[ \t]+(?:self-update|upgrade){_CLI_FLAG_TOKENS}[ \t]+--(?:version(?:[ \t]+|=)[\"']?v?|pin(?:[ \t]+|=)[\"']?v)({_PEP440_VER}){_VER_END}")),
    ("cli-version-output", re.compile(rf"`code-mower[ \t]+({_PEP440_VER})`")),
    ("release-identity-tag", re.compile(rf"{_TOKEN_START}release_identity\.py[ \t]+--tag(?:[ \t]+|=)v({_PEP440_VER}){_VER_END}")),
    ("release-version-env", re.compile(rf'(?<![A-Za-z0-9_])RELEASE_VERSION="\$\{{RELEASE_VERSION:-({_PEP440_VER})\}}"')),
)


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


def _resolve_repo_path(root_resolved: Path, relative: Path) -> Path:
    rel_posix = relative.as_posix()
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"path escapes repository root: {rel_posix!r}")
    current = root_resolved
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"refusing symlinked path: {rel_posix!r}")
    if not current.resolve().is_relative_to(root_resolved):
        raise ValueError(f"path escapes repository root: {rel_posix!r}")
    return current


def _current_package_version(repo_root: Path, metadata_version: str) -> str:
    root_resolved = repo_root.expanduser().resolve()
    pyproject = _resolve_repo_path(root_resolved, Path("pyproject.toml"))
    if not pyproject.is_file():
        return metadata_version
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = data.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("pyproject.toml is missing [project].version")
    cleaned = version.strip()
    if cleaned != metadata_version:
        raise ValueError(
            f"pyproject.toml version ({cleaned}) does not match release.yml ({metadata_version})"
        )
    return cleaned


def _resolve_doc_path(root_resolved: Path, relative: Path, *, allow_readme: bool = False) -> Path:
    resolved = _resolve_repo_path(root_resolved, relative)
    norm_rel = resolved.relative_to(root_resolved)
    is_readme = allow_readme and norm_rel.as_posix() == "README.md"
    is_docs_md = len(norm_rel.parts) >= 2 and norm_rel.parts[0] == "docs" and norm_rel.suffix == ".md"
    if not (is_readme or is_docs_md):
        raise ValueError(f"managed doc path must be a docs/*.md file: {relative.as_posix()!r}")
    return resolved


def _load_canonical_doc_paths(repo_root: Path) -> set[str] | None:
    root_resolved = repo_root.expanduser().resolve()
    manifest = _resolve_repo_path(root_resolved, Path("docs/docs-manifest.yml"))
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
        if entry.get("status") != "canonical":
            continue
        rel_str = entry.get("path")
        if not isinstance(rel_str, str) or not rel_str.strip():
            raise ValueError("docs/docs-manifest.yml canonical entry is missing path")
        resolved = _resolve_doc_path(root_resolved, Path(rel_str))
        out.add(resolved.relative_to(root_resolved).as_posix())
    return out


def _iter_active_doc_paths(repo_root: Path) -> list[Path]:
    root = repo_root.expanduser().resolve()
    canonical = _load_canonical_doc_paths(root)
    candidates: list[Path] = []
    seen: set[Path] = set()
    if (readme := _resolve_repo_path(root, Path("README.md"))).is_file():
        candidates.append(readme)
        seen.add(readme)
    if canonical is not None:
        for rel_str in sorted(canonical):
            if not _EXCLUDED_DOC_RE.search(rel_str):
                path = _resolve_repo_path(root, Path(rel_str))
                if path.is_file() and path not in seen:
                    candidates.append(path)
                    seen.add(path)
        return candidates
    if not (docs_dir := _resolve_repo_path(root, Path("docs"))).is_dir():
        return candidates
    discovered: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(docs_dir, followlinks=False):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not _EXCLUDED_DOC_RE.search((Path(dirpath) / d).relative_to(root).as_posix() + "/")
            and _resolve_repo_path(root, (Path(dirpath) / d).relative_to(root))
        ]
        for filename in sorted(filenames):
            if not filename.endswith(".md"):
                continue
            rel_path = (Path(dirpath) / filename).relative_to(root)
            if _EXCLUDED_DOC_RE.search(rel_path.as_posix()):
                continue
            safe = _resolve_repo_path(root, rel_path)
            if safe.is_file() and safe not in seen:
                discovered.append(safe)
                seen.add(safe)
    candidates.extend(sorted(discovered, key=lambda p: p.relative_to(root).as_posix()))
    return candidates


def _replace_match_version(match: re.Match[str], current_version: str) -> str:
    if match.group(1) == current_version:
        return match.group(0)
    rel_start = match.start(1) - match.start(0)
    rel_end = match.end(1) - match.start(0)
    matched = match.group(0)
    return f"{matched[:rel_start]}{current_version}{matched[rel_end:]}"


def _sync_block_colocated_tags(
    orig_block: list[str], out_block: list[str], current_version: str
) -> list[str]:
    orig_sents = _SENTENCE_SPLIT_RE.split("".join(orig_block))
    out_sents = _SENTENCE_SPLIT_RE.split("".join(out_block))
    if len(orig_sents) != len(out_sents):
        return out_block
    synced: list[str] = []
    for orig_sent, out_sent in zip(orig_sents, out_sents, strict=True):
        stale = {m.group(1) for _, rx in _PIN_PATTERNS for m in rx.finditer(orig_sent) if m.group(1) != current_version}
        if not stale:
            synced.append(out_sent)
            continue
        masked = [m.span() for m in _NON_TAG_LINK_RE.finditer(out_sent)]
        synced.append(_CO_TAG_RE.sub(
            lambda m, stale=stale, masked=masked: (
                _replace_match_version(m, current_version)
                if m.group(1) in stale and not any(a <= m.start() and m.end() <= b for a, b in masked)
                else m.group(0)
            ),
            out_sent,
        ))
    return "".join(synced).splitlines(keepends=True)


def _scan_and_rewrite_doc(text: str, rel: str, current_version: str) -> tuple[str, list[str]]:
    findings: list[str] = []
    out_lines: list[str] = []
    block_orig: list[str] = []
    block_out: list[str] = []
    block_has_stale = False
    in_hist = False
    in_fence = False

    def _flush_block() -> None:
        nonlocal block_has_stale
        if block_out:
            out_lines.extend(
                _sync_block_colocated_tags(block_orig, block_out, current_version)
                if block_has_stale
                else block_out
            )
            block_orig.clear()
            block_out.clear()
            block_has_stale = False

    for lineno, raw_line in enumerate(text.splitlines(keepends=True), 1):
        line = raw_line.rstrip("\r\n")
        eol = raw_line[len(line):]
        stripped = line.strip()
        if stripped in (HIST_START, HIST_END):
            want = stripped == HIST_START
            if want == in_hist:
                raise ValueError(
                    f"{rel}:{lineno}: {'nested' if want else 'unmatched'} {stripped} marker"
                )
            _flush_block()
            in_hist = want
            out_lines.append(raw_line)
            continue
        if in_hist:
            out_lines.append(raw_line)
            continue
        if stripped.startswith("```"):
            _flush_block()
            in_fence = not in_fence
            out_lines.append(raw_line)
            continue
        updated = line
        line_stale = False
        for kind, rx in _PIN_PATTERNS:
            def _sub(match: re.Match[str], kind: str = kind, lineno: int = lineno) -> str:
                nonlocal line_stale
                found = match.group(1)
                if found == current_version:
                    return match.group(0)
                line_stale = True
                findings.append(
                    f"{rel}:{lineno}: stale {kind} {found!r} (expected {current_version!r})"
                )
                return _replace_match_version(match, current_version)
            updated = rx.sub(_sub, updated)
        rendered_line = updated + eol
        if in_fence or not stripped:
            _flush_block()
            out_lines.append(rendered_line)
            continue
        if _BLOCK_BREAK_RE.match(line):
            _flush_block()
        block_orig.append(raw_line)
        block_out.append(rendered_line)
        block_has_stale = block_has_stale or line_stale
    if in_hist:
        raise ValueError(f"{rel}: unclosed {HIST_START} marker")
    _flush_block()
    return "".join(out_lines), findings


def _order_changed_paths(paths: set[str]) -> list[str]:
    return sorted(paths, key=lambda p: (p != "README.md", p))


def _read_text(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return fh.read()


def _write_text(path: Path, content: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        fh.write(content)


def _stage_active_doc_pins(
    root_resolved: Path,
    current_version: str,
    staged: dict[Path, tuple[str, str]],
) -> list[str]:
    findings: list[str] = []
    for path in _iter_active_doc_paths(root_resolved):
        rel = path.relative_to(root_resolved).as_posix()
        original = staged[path][0] if path in staged else _read_text(path)
        current = staged[path][1] if path in staged else original
        rewritten, doc_findings = _scan_and_rewrite_doc(current, rel, current_version)
        findings.extend(doc_findings)
        if rewritten != original:
            staged[path] = (original, rewritten)
        else:
            staged.pop(path, None)
    return findings


def _write_staged(root_resolved: Path, staged: dict[Path, tuple[str, str]]) -> list[str]:
    changed: set[str] = set()
    for path, (original, new_text) in staged.items():
        if new_text != original:
            _write_text(path, new_text)
            changed.add(path.relative_to(root_resolved).as_posix())
    return _order_changed_paths(changed)


def find_active_doc_version_drift(repo_root: Path, current_version: str) -> list[str]:
    root_resolved = repo_root.expanduser().resolve()
    return _stage_active_doc_pins(root_resolved, current_version, {})


def sync_active_doc_version_pins(
    repo_root: Path, current_version: str, *, check: bool = False
) -> list[str]:
    root_resolved = repo_root.expanduser().resolve()
    staged: dict[Path, tuple[str, str]] = {}
    findings = _stage_active_doc_pins(root_resolved, current_version, staged)
    if check:
        if findings:
            raise ValueError("active-doc version drift detected:\n  " + "\n  ".join(findings))
        return []
    return _write_staged(root_resolved, staged)


def render(repo_root: Path, *, check: bool) -> list[str]:
    root_resolved = repo_root.expanduser().resolve()
    _resolve_repo_path(root_resolved, Path("release.yml"))
    metadata = load_release_metadata(root_resolved)
    current_version = _current_package_version(root_resolved, metadata.version)
    regions = {
        Path("README.md"): _readme_body(metadata),
        Path(metadata.documents["installation"]): _install_body(metadata),
        Path(metadata.documents["publication"]): _publication_body(metadata),
    }
    region_changed: list[str] = []
    staged: dict[Path, tuple[str, str]] = {}
    for relative, body in regions.items():
        path = _resolve_doc_path(root_resolved, relative, allow_readme=True)
        original = _read_text(path)
        _scan_and_rewrite_doc(original, relative.as_posix(), current_version)
        rendered = _replace_region(original, body, path)
        if original != rendered:
            region_changed.append(relative.as_posix())
            staged[path] = (original, rendered)
    if check:
        drift = find_active_doc_version_drift(root_resolved, current_version)
        errors = [
            *(["release facts are stale in: " + ", ".join(region_changed)] if region_changed else []),
            *(["active-doc version drift detected:\n  " + "\n  ".join(drift)] if drift else []),
        ]
        if errors:
            raise ValueError("; ".join(errors))
        return []
    _stage_active_doc_pins(root_resolved, current_version, staged)
    return _write_staged(root_resolved, staged)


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
