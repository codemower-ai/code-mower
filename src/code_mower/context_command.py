"""Private evidence handoff and explicit publication of context input metadata."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import context_review
from .claude_audit_pr import _decision_authorities_for_repo
from .context_contract import ContextError, ContextRequest, _object, manifest_packet_references, normalize_policy
from .context_delivery import SUPPORTED_HOSTS, SUPPORTED_RECIPIENTS, attach, deliver, read_binding, render_evidence
from .context_packets import consuming_revision, load_authorized
from .context_store import ContextStore, strict_json
from .context_work_order import _safe_slug, _utc_now, _write_json
from .provider_runners import fetch_issue_comments, fetch_pull_request, post_pr_comment
from .provider_runners.github_auth import resolve_github_token_from_env_or_gh
from .provider_runners.github_pr import _gh_request
from .session import detect_host_from_env


EXTERNAL_CONTEXT_SCHEMA = "code_mower.externalContextManifest.v1"
DEFAULT_EXTERNAL_CONTEXT_DIR = Path(".code-mower/context/external")
TEXT_EXTENSIONS = frozenset({
    ".css", ".csv", ".html", ".json", ".md", ".py", ".rst",
    ".sh", ".toml", ".ts", ".tsx", ".txt", ".yaml", ".yml",
})


def _read_text_prefix(path: Path, max_chars: int) -> tuple[str, bool]:
    for errors in ("strict", "replace"):
        try:
            with path.open("r", encoding="utf-8", errors=errors) as handle:
                text = handle.read(max_chars + 1)
            return text[:max_chars], len(text) > max_chars
        except UnicodeDecodeError:
            continue
        except OSError as exc:
            raise ValueError(f"could not read {path}: {exc}") from exc
    raise AssertionError("unreachable")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _external_context_entry(
    source: Path, *, output_dir: Path, include_preview: bool, max_preview_chars: int
) -> dict[str, Any]:
    resolved = source.expanduser().resolve()
    if not resolved.exists():
        raise ValueError(f"external context file does not exist: {source}")
    if not resolved.is_file():
        raise ValueError(f"external context path must be a file: {source}")
    entry: dict[str, Any] = {
        "source_path": str(resolved),
        "filename": resolved.name,
        "extension": resolved.suffix.lower(),
        "bytes": resolved.stat().st_size,
        "sha256": _sha256_file(resolved),
        "text_preview_included": False,
        "cloud_policy": "metadata-only by default; raw file stays local",
    }
    if include_preview and resolved.suffix.lower() in TEXT_EXTENSIONS:
        preview, preview_truncated = _read_text_prefix(resolved, max_preview_chars)
        preview_name = f"{_safe_slug(resolved.stem, 'external')}-{entry['sha256'][:10]}.preview.txt"
        preview_path = output_dir / "previews" / preview_name
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_text(preview.rstrip() + "\n", encoding="utf-8")
        entry.update({
            "text_preview_included": True,
            "text_preview_path": str(preview_path),
            "text_preview_chars": len(preview),
            "text_preview_truncated": preview_truncated,
        })
    return entry


def _external_context_entry_key(entry: Mapping[str, Any]) -> str:
    if source_path := str(entry.get("source_path") or ""):
        return f"source:{source_path}"
    if sha256 := str(entry.get("sha256") or ""):
        return f"sha256:{sha256}"
    return f"filename:{entry.get('filename', '')}"


def _read_existing_external_context_manifest(manifest_path: Path) -> Mapping[str, Any]:
    if not manifest_path.exists():
        return {}
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read existing external context manifest {manifest_path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("external context manifest must be an object")
    return payload


def _merge_external_context_entries(
    existing: Sequence[Mapping[str, Any]], added: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    for entry in existing:
        positions[_external_context_entry_key(entry)] = len(merged)
        merged.append(dict(entry))
    for entry in added:
        key = _external_context_entry_key(entry)
        if key in positions:
            merged[positions[key]] = dict(entry)
        else:
            positions[key] = len(merged)
            merged.append(dict(entry))
    return merged


def add_external_context(
    paths: Sequence[Path],
    *,
    output_dir: Path = DEFAULT_EXTERNAL_CONTEXT_DIR,
    include_preview: bool = False,
    max_preview_chars: int = 8000,
) -> dict[str, Any]:
    if not paths:
        raise ValueError("at least one --external file is required")
    if max_preview_chars < 0:
        raise ValueError("--max-preview-chars must be greater than or equal to zero")
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "external-context-manifest.json"
    existing_manifest = _read_existing_external_context_manifest(manifest_path)
    packet_references = manifest_packet_references(existing_manifest)
    raw_entries = existing_manifest.get("entries", [])
    existing_entries = [dict(e) for e in raw_entries if isinstance(e, Mapping)] if isinstance(raw_entries, list) else []
    added_entries = [
        _external_context_entry(p, output_dir=output_dir, include_preview=include_preview, max_preview_chars=max_preview_chars)
        for p in paths
    ]
    entries = _merge_external_context_entries(existing_entries, added_entries)
    added_keys = {_external_context_entry_key(entry) for entry in added_entries}
    preserved_entry_count = sum(1 for entry in existing_entries if _external_context_entry_key(entry) not in added_keys)
    manifest: dict[str, Any] = {
        "mode": "external-context-add",
        "schema": EXTERNAL_CONTEXT_SCHEMA,
        "created_at": _utc_now(),
        "output_dir": str(output_dir),
        "entry_count": len(entries),
        "added_entry_count": len(added_entries),
        "preserved_entry_count": preserved_entry_count,
        "entries": entries,
        "cloud_policy": (
            "This manifest records local external context metadata. Do not upload "
            "raw external docs or previews unless a user explicitly opts in."
        ),
    }
    if "provider_packets" in existing_manifest:
        manifest["provider_packets"] = list(packet_references)
    _write_json(manifest_path, manifest)
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def _render_external_context_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Code Mower external context manifest",
        f"Entries: {report.get('entry_count', 0)}",
        f"Manifest: {report.get('manifest_path')}",
        "",
        "Files:",
    ]
    for entry in report.get("entries", []) or []:
        if isinstance(entry, Mapping):
            preview = " preview" if entry.get("text_preview_included") else ""
            lines.append(f"- {entry.get('filename')} ({entry.get('bytes')} bytes){preview}")
    return "\n".join(lines) + "\n"


def _github():
    token = resolve_github_token_from_env_or_gh()
    if not token:
        raise ContextError("GitHub authorization is required for review input metadata")
    return token


def _private_spec():
    return strict_json(sys.stdin.buffer.read(262_145))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="code-mower context")
    sub = parser.add_subparsers(dest="command", required=True)
    attach_parser = sub.add_parser("attach", help="Attach evidence to a PR and publish only its input revision metadata")
    attach_parser.add_argument("--connection", required=True)
    attach_parser.add_argument("--unavailable", action="store_true", help="Explicitly declare unavailable context; optional work may continue with a fresh code-only review")
    attach_parser.add_argument("--request-stdin", action="store_true", required=True)
    attach_parser.add_argument("--host", choices=SUPPORTED_HOSTS, default=detect_host_from_env())
    for verb in ("deliver", "feedback"):
        command = sub.add_parser(verb, help="Output private evidence or findings only after authorization")
        command.add_argument("--revision", help="Previously attached PR input revision")
        command.add_argument("--packet", help="Packet handle for a work order before its PR exists")
        command.add_argument("--connection")
        command.add_argument("--request-stdin", action="store_true")
        command.add_argument("--recipient", required=True, help="Approved host:role, such as codex:builder")
        if verb == "feedback":
            command.add_argument("--reviewer", choices=SUPPORTED_HOSTS, required=True)
    for command in (attach_parser, *[sub.choices[name] for name in ("deliver", "feedback")]):
        command.add_argument("--state-dir", type=Path)
        command.add_argument("--repo-path", type=Path, default=Path.cwd(), help="Target repository checkout for trusted base configuration")
        command.add_argument("--base-ref", default="origin/main", help="Trusted review/configuration base, for example origin/develop")
    args = parser.parse_args(argv)
    try:
        store = ContextStore(args.state_dir)
        if args.command == "deliver" and args.packet:
            if args.revision or not args.connection or not args.request_stdin:
                raise ContextError("packet delivery requires a connection and private request on stdin")
            spec = _object(_private_spec(), {"repository", "work_item", "policy"})
            if args.recipient not in SUPPORTED_RECIPIENTS or args.recipient.endswith(":reviewer"):
                raise ContextError("independent reviewers consume an attached review revision")
            packet = load_authorized(store, args.connection, args.packet, spec["policy"],
                ContextRequest(spec["repository"], spec["work_item"], args.recipient,
                               consuming_revision(args.repo_path)))
            print(render_evidence(packet, args.packet), end="")
            return 0
        if args.command in ('deliver', 'feedback') and (args.connection or args.request_stdin):
            raise ContextError('an attached revision already binds its connection and work item')
        authorities = _decision_authorities_for_repo(args.repo_path, (), trusted_ref=args.base_ref)
        token = _github()
        if args.command == "attach":
            fields = {"repository", "work_item", "policy", "pr"}
            spec = _object(_private_spec(), fields if args.unavailable else fields | {"packet"})
            policy = normalize_policy(spec['policy'])
            if policy is None or policy['connection'] != args.connection:
                raise ContextError('select the connection named by the work-item policy')
            if args.host not in SUPPORTED_HOSTS:
                raise ContextError("supply the calling host when attaching context")
            if type(spec["pr"]) is not int or spec["pr"] < 1:
                raise ContextError("context attachment requires a PR number")
            actor = _gh_request("GET", "/user", token=token)
            if str(actor.get("login", "")).lower() not in {name.lower() for name in authorities}:
                raise ContextError("the GitHub actor must be a configured Code Mower control authority on the trusted base")
            pr = fetch_pull_request(spec["repository"], spec["pr"], token=token)
            head = pr["head"]["sha"]
            def publish(metadata):
                latest = fetch_pull_request(spec["repository"], spec["pr"], token=token)
                if latest["head"]["sha"] != head:
                    raise ContextError("PR head changed before context attachment; retry against its current head")
                # Mark the dependent gate pending before enabling the handoff.
                _gh_request("POST", f"/repos/{spec['repository']}/statuses/{head}", token=token, body={
                    "context": "code-mower/gate", "state": "pending",
                    "description": "Context input changed; waiting for current review",
                })
                post_pr_comment(spec["repository"], spec["pr"], context_review.INPUT_HEADER + "\n\n"
                    + "Selected evidence changed. Independent reviews must match this input and the current code head.\n\n"
                    + context_review.marker(metadata), token=token)
            if args.unavailable:
                from .context_audit import required_for_repo
                required = policy['required'] or required_for_repo(args.repo_path, args.base_ref)
                metadata = {'revision': uuid.uuid4().hex, 'head': head, 'required': required,
                    'state': 'required_unavailable' if required else 'optional_unavailable',
                    'expires_at': (datetime.now(timezone.utc) + timedelta(seconds=policy['max_age_seconds'])).isoformat()}
                # No credential read, provider call, evidence binding or fallback.
                # The current trusted gate independently rejects policy downgrade.
                publish(metadata)
            else:
                # The actual consuming checkout, derived from --repo-path, not
                # the remote PR head: a checkout at a different commit, or a
                # directory that is not a Git checkout at all, must fail
                # before any evidence is reserved or published.
                metadata = attach(store, args.connection, spec["packet"], spec["policy"],
                    ContextRequest(spec["repository"], spec["work_item"], args.host + ":orchestrator"),
                    pr=spec["pr"], head=head, publish=publish,
                    consuming_revision=consuming_revision(args.repo_path))
            print(json.dumps({"status": "attached", **metadata}, sort_keys=True))
            return 0
        if not args.revision or args.packet:
            raise ContextError("this delivery requires an attached review revision")
        binding = read_binding(store, args.revision)
        current = context_review.latest_input(fetch_issue_comments(binding["repository"], binding["pr"], token=token),
                                             authorities=authorities)
        if current is None:
            raise ContextError("no trusted current context input is declared")
        head = fetch_pull_request(binding["repository"], binding["pr"], token=token)["head"]["sha"]
        # The actual consuming checkout, derived from --repo-path, not the
        # remote PR head: a checkout at a different commit, or a directory
        # that is not a Git checkout at all, must fail before any evidence or
        # feedback is produced.
        delivery = deliver(store, args.revision, repository=binding["repository"], pr=binding["pr"], head=head,
                           recipient=args.recipient, current=current,
                           consuming_revision=consuming_revision(args.repo_path))
        if args.command == "feedback":
            feedback = delivery.binding["feedback"].get(args.reviewer)
            if feedback is None:
                raise ContextError("no authorized feedback is available for this reviewer")
            print(feedback)
        else:
            print(delivery.text, end="")
        return 0
    except Exception:
        print("context delivery unavailable; verify the selected connection, current input and control authority", file=sys.stderr)
        return 1


def context_main(argv: list[str] | None = None) -> int:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    if effective_argv[:1] == ["doctor"]:
        from .context_readiness import main as readiness_main
        return readiness_main(effective_argv[1:])
    if effective_argv[:1] in (["attach"], ["deliver"], ["feedback"]):
        return main(effective_argv)
    if effective_argv[:1] == ["fetch"]:
        from .context_packets import main as packets_main
        return packets_main(effective_argv[1:])
    if effective_argv[:1] in (["connect"], ["verify"], ["status"], ["disconnect"], ["identity"]):
        from .context_connections import main as connection_main
        return connection_main(effective_argv)
    parser = argparse.ArgumentParser(prog="code-mower context")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in (
        "connect", "verify", "status", "disconnect", "identity",
        "doctor", "fetch", "attach", "deliver", "feedback",
    ):
        subparsers.add_parser(
            name, add_help=False, help="Manage an optional private context connection"
        )
    add_parser = subparsers.add_parser("add")
    add_parser.add_argument("--external", type=Path, action="append", default=[])
    add_parser.add_argument("--output-dir", type=Path, default=DEFAULT_EXTERNAL_CONTEXT_DIR)
    add_parser.add_argument("--include-preview", action="store_true")
    add_parser.add_argument("--max-preview-chars", type=int, default=8000)
    add_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(effective_argv)

    if args.command == "add":
        try:
            report = add_external_context(
                args.external,
                output_dir=args.output_dir,
                include_preview=args.include_preview,
                max_preview_chars=args.max_preview_chars,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(_render_external_context_text(report), end="")
        return 0
    raise AssertionError(f"unhandled context command: {args.command}")
