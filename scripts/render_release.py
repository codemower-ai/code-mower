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
HIST_START = "<!-- code-mower:historical:start -->"
HIST_END = "<!-- code-mower:historical:end -->"
_EXCLUDED_DOC_RE = re.compile(r"(?:^docs/archive/|^docs/v[0-9]+(?:[-.][0-9]+)*-(?:release-notes|qualification|release-runbook|truth-baseline|effectiveness-assessment|context-qualification|guided-context-qualification)\.md\Z|^docs/release-history\.md\Z)")
_PEP440_VER = r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?"
_VER_END = r"(?![0-9A-Za-z_+-]|\.[0-9A-Za-z])"
_CURRENT_RELEASE_RE = re.compile(rf"(?i)\bcurrent\s+release[:\s]+[`*_]*v?({_PEP440_VER})[`*_]*{_VER_END}")
_PIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("package-spec", re.compile(rf"(?i)(?<![A-Za-z0-9_.-])code[-_.]+mower(?:\[[A-Za-z0-9._,\s-]+\])?\s*={{2,3}}\s*v?({_PEP440_VER}){_VER_END}")),
    ("git-pin", re.compile(rf"codemower-ai/code-mower\.git@v({_PEP440_VER}){_VER_END}")),
    ("cli-version", re.compile(rf"(?<![A-Za-z0-9_.-])code-mower\s+v?({_PEP440_VER}){_VER_END}")),
    ("cli-version-flag", re.compile(rf"(?i)(?<![A-Za-z0-9-])--(?:(?:target-)?version|pin|target)(?:\s+|=)[`'\"]?v?({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("reusable-ref", re.compile(rf"(?i)(?<![A-Za-z0-9-])--(?:reusable|standalone)-ref(?:\s+|=)[`'\"]?v?({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("release-tag-flag", re.compile(rf"(?i)(?<![A-Za-z0-9-])--(?:release-)?tag(?:\s+|=)[`'\"]?v({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("release-var", re.compile(rf"(?<![A-Za-z0-9_])(?:RELEASE_(?:VERSION|TAG)|CODE_MOWER_(?:STANDALONE_REF|VERSION|TAG))(?:=|:\s+|:?-)[`'\"]?v?({_PEP440_VER})[`'\"]?{_VER_END}")),
    ("github-tag-url", re.compile(rf"github\.com/codemower-ai/code-mower/(?:blob|releases/tag)/v({_PEP440_VER})(?:/|{_VER_END})")),
    ("current-release", _CURRENT_RELEASE_RE),
    ("release-heading", re.compile(rf"(?i)^\s*#{{1,6}}\s+(?:[0-9]+\.\s+)?(?:code\s+mower(?:\s+release)?|what'?s\s+new\s+in|what\s+changes\s+in|upgrad(?:e|ing)(?:\s+the\s+tool)?\s+to|current)\s+[`*_]*v([0-9]+\.[0-9]+\.[0-9]+(?:[-_.]?(?:a|b|c|rc|alpha|beta|pre|preview)[-_.]?[0-9]*)?(?:(?:-[0-9]+)|(?:[-_.]?(?:post|rev|r)[-_.]?[0-9]*))?(?:[-_.]?dev[-_.]?[0-9]*)?(?:\+[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*)?){_VER_END}(?!\s*(?:\+|\bonward\b|\band\s+later\b))")),
)
_LINE_EXEMPT_RE = re.compile(r"(?i)(?:\bsince|\bsuperseded|\bdeprecated\s+in|\bintroduced\s+in|\bfor\s+example\b|\be\.g\.)[,:]?\s*[`'\"]?\s*\Z")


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
def _load_canonical_doc_paths(repo_root: Path) -> set[str] | None:
    if not (manifest := repo_root / "docs" / "docs-manifest.yml").is_file() or manifest.is_symlink(): return None  # noqa: E701
    try: data = yaml.safe_load(manifest.read_text(encoding="utf-8"))  # noqa: E701
    except yaml.YAMLError as exc: raise ValueError(f"cannot parse docs/docs-manifest.yml: {exc}") from exc  # noqa: E701
    if not isinstance(data, dict) or not isinstance(docs := data.get("documents"), list): raise ValueError("docs/docs-manifest.yml must define a documents list")  # noqa: E701
    root_resolved, out = repo_root.resolve(), set[str]()
    for e in docs:
        if isinstance(e, dict) and isinstance(p := e.get("path"), str) and e.get("status") == "canonical":
            if Path(p).is_absolute() or not (repo_root / p).resolve().is_relative_to(root_resolved): raise ValueError(f"docs/docs-manifest.yml canonical path escapes repository root: {p!r}")  # noqa: E701
            out.add(p)
    return out
def find_active_doc_version_drift(repo_root: Path, current_version: str) -> list[str]:
    canonical = _load_canonical_doc_paths(repo_root)
    candidates = ([r] if (r := repo_root / "README.md").is_file() and not r.is_symlink() else []) + (sorted(repo_root / p for p in canonical) if canonical is not None else (sorted(d.rglob("*.md")) if (d := repo_root / "docs").is_dir() else []))
    findings: list[str] = []
    for path in candidates:
        if path.is_symlink() or not path.is_file() or _EXCLUDED_DOC_RE.search(rel := path.relative_to(repo_root).as_posix()): continue  # noqa: E701
        in_hist, prev, cont_buf, cont_ln, code_buf = False, "", "", 0, None
        for lineno, line in enumerate([*path.read_text(encoding="utf-8").splitlines(), ""], 1):
            stripped = line.strip()
            if stripped in (HIST_START, HIST_END):
                if (want := stripped == HIST_START) == in_hist: raise ValueError(f"{rel}:{lineno}: {'nested' if want else 'unmatched'} {stripped} marker")  # noqa: E701
                in_hist, prev, cont_buf, cont_ln, code_buf = want, "", "", 0, None; continue  # noqa: E702
            if not in_hist:
                if (len(stripped) - len(stripped.rstrip("\\"))) % 2: cont_buf, cont_ln = (f"{cont_buf} {stripped[:-1].rstrip()}" if cont_buf else stripped[:-1].rstrip()), (cont_ln or lineno); continue  # noqa: E701, E702
                eff_line, eff_ln, cont_buf, cont_ln = (f"{cont_buf} {stripped}" if cont_buf else line), (cont_ln or lineno), "", 0
                p_tail = code_buf if (code_buf is not None and not stripped.startswith("```")) else None
                for kind, rx in _PIN_PATTERNS:
                    for m in rx.finditer(eff_line):
                        if (found := m.group(1)) == current_version: continue  # noqa: E701
                        seg = re.split(r"[`;|]|&&|\|\|", f"{p_tail} {eff_line[:m.start()]}" if (p_tail is not None and "`" not in eff_line[:m.start()]) else eff_line[:m.start()])[-1]
                        if (kind == "cli-version-flag" and not re.search(r"(?i)(?:\bcode-mower|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower(?:\.cli)?)\s+(?:self-update|upgrade(?:\s+--fleet)?|worker\s+self-update|runners?\s+upgrade|doctor(?:\s+--fleet)?|fleet\s+heartbeat)\b", seg)) or (kind == "release-tag-flag" and not re.search(r"(?i)(?:\b(?:release_identity|release_candidate|release_qualify|rehearse_release)\.py\b|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower\.release_(?:identity|qualify)\b|(?:\bcode-mower|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower(?:\.cli)?)\s+release\b)", seg)): continue  # noqa: E701
                        if not _LINE_EXEMPT_RE.search((f"{prev} {eff_line[:m.start()]}" if prev else eff_line[:m.start()])[-40:]): findings.append(f"{rel}:{eff_ln}: stale {kind} {found!r} (expected {current_version!r})")  # noqa: E701
                    if p_tail is not None and stripped and kind in {"package-spec", "cli-version", "cli-version-flag", "reusable-ref", "release-tag-flag"}:
                        for mw in rx.finditer(jc := f"{p_tail} {stripped.split('`', 1)[0]}"):
                            if mw.start() < len(p_tail) < mw.end() and (fw := mw.group(1)) != current_version and not _LINE_EXEMPT_RE.search(f"{prev} {jc[:mw.start()]}"[-40:]):
                                seg_w = re.split(r"[`;|]|&&|\|\|", jc[:mw.start()])[-1]
                                if not ((kind == "cli-version-flag" and not re.search(r"(?i)(?:\bcode-mower|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower(?:\.cli)?)\s+(?:self-update|upgrade(?:\s+--fleet)?|worker\s+self-update|runners?\s+upgrade|doctor(?:\s+--fleet)?|fleet\s+heartbeat)\b", seg_w)) or (kind == "release-tag-flag" and not re.search(r"(?i)(?:\b(?:release_identity|release_candidate|release_qualify|rehearse_release)\.py\b|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower\.release_(?:identity|qualify)\b|(?:\bcode-mower|\bpython(?:\d+(?:\.\d+)*)?\s+(?:-[A-Za-z]+\s+)*-m\s+code_mower(?:\.cli)?)\s+release\b)", seg_w))): findings.append(f"{rel}:{eff_ln}: stale {kind} {fw!r} (expected {current_version!r})")  # noqa: E701
                if prev and stripped and (m_w := _CURRENT_RELEASE_RE.search(joined := f"{prev} {stripped}")) and m_w.start() < len(prev) < m_w.end() and (fw := m_w.group(1)) != current_version and not _LINE_EXEMPT_RE.search(joined[:m_w.start()][-40:]): findings.append(f"{rel}:{eff_ln}: stale current-release {fw!r} (expected {current_version!r})")  # noqa: E701
                code_buf = None if (not stripped or stripped.startswith("```")) else ((f"{code_buf} {stripped}" if "`" not in stripped else (stripped.rsplit("`", 1)[-1] if stripped.count("`") % 2 == 0 else None)) if code_buf is not None else (stripped.rsplit("`", 1)[-1] if stripped.count("`") % 2 == 1 else None))
            prev = stripped
        if in_hist: raise ValueError(f"{rel}: unclosed {HIST_START} marker")  # noqa: E701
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
        drift = find_active_doc_version_drift(repo_root, _current_package_version(repo_root, metadata.version))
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
