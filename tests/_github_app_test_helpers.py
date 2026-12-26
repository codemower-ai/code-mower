"""Shared test fixtures, mock server, and base classes for GitHub App unit tests."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from code_mower import audit_publication
from code_mower.github_app import (
    GitHubAppClient,
    GitHubAppConfig,
    InstallationTokenProvider,
    RawHttpResponse,
    Reconciler,
    ReconciliationCheckpoint,
    RepositoryAllowlist,
    compute_webhook_signature,
    get_profile,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
WEBHOOK_HMAC_FIXTURE = "unit-test-webhook-hmac"
HAS_CRYPTOGRAPHY = importlib.util.find_spec("cryptography") is not None
HAS_OPENSSL = shutil.which("openssl") is not None


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _generate_ephemeral_rsa_pair() -> tuple[str, str]:
    """Generate a temporary RSA keypair in memory for RS256 verification tests."""

    if HAS_CRYPTOGRAPHY:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        pub = key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        return priv, pub

    priv_proc = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
        check=True,
        capture_output=True,
    )
    pub_proc = subprocess.run(
        ["openssl", "pkey", "-pubout"],
        input=priv_proc.stdout,
        check=True,
        capture_output=True,
    )
    return priv_proc.stdout.decode("utf-8"), pub_proc.stdout.decode("utf-8")


def _verify_rs256_signature(signing_input: bytes, signature: bytes, public_pem: str) -> bool:
    if HAS_CRYPTOGRAPHY:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        pub_key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
        pub_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        return True

    r_pub, w_pub = os.pipe()
    r_sig, w_sig = os.pipe()
    os.write(w_pub, public_pem.encode("utf-8"))
    os.close(w_pub)
    os.write(w_sig, signature)
    os.close(w_sig)
    try:
        completed = subprocess.run(
            [
                "openssl",
                "dgst",
                "-sha256",
                "-verify",
                f"/dev/fd/{r_pub}",
                "-signature",
                f"/dev/fd/{r_sig}",
            ],
            input=signing_input,
            pass_fds=(r_pub, r_sig),
            capture_output=True,
            check=False,
        )
        return completed.returncode == 0
    finally:
        os.close(r_pub)
        os.close(r_sig)


def _dummy_signer(signing_input: bytes) -> bytes:
    return b"sig:" + signing_input[:16]


def _json_response(
    status: int,
    payload: Any,
    *,
    headers: dict[str, str] | None = None,
) -> RawHttpResponse:
    merged = {"content-type": "application/json"}
    if headers:
        merged.update({k.lower(): v for k, v in headers.items()})
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    return RawHttpResponse(status=status, headers=merged, body=body)


def _token_response(
    *,
    token: str = "ghs_mock_installation_token",
    expires_at: datetime,
    permissions: dict[str, str],
) -> RawHttpResponse:
    return _json_response(
        201,
        {
            "token": token,
            "expires_at": expires_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "permissions": permissions,
            "repository_selection": "selected",
        },
    )


def _make_config(
    *,
    profile_name: str = "shadow",
    repos: tuple[str, ...] = ("acme/widget",),
    allow_checks_write: bool = False,
    allow_actions_read: bool = False,
    app_slug: str | None = None,
) -> GitHubAppConfig:
    return GitHubAppConfig(
        app_id="123456",
        installation_id=789012,
        private_key_pem="unused-when-signer-injected",
        repository_allowlist=RepositoryAllowlist(repos),
        profile=get_profile(profile_name),
        allow_checks_write=allow_checks_write,
        allow_actions_read=allow_actions_read,
        app_slug=app_slug,
    )


def _make_publication_run(
    value: dict[str, Any],
    *,
    run_id: int,
    comment_id: int,
    workflow_head_sha: str,
    repo: str = "acme/widget",
    repo_id: int = 101,
    default_branch: str = "main",
    status: str = "completed",
    conclusion: str | None = "success",
    job_status: str = "completed",
    job_conclusion: str | None = "success",
) -> dict[str, Any]:
    """Build a realistic GitHub Actions workflow run + publication_jobs dict."""

    return {
        "id": run_id,
        "path": audit_publication.WORKFLOW,
        "name": audit_publication.WORKFLOW_NAME,
        "event": "repository_dispatch",
        "run_attempt": 1,
        "status": status,
        "conclusion": conclusion,
        "head_branch": default_branch,
        "head_sha": workflow_head_sha,
        "repository": {"id": repo_id, "full_name": repo},
        "head_repository": {"id": repo_id},
        "publication_jobs": [
            {
                "id": run_id + 300,
                "run_id": run_id,
                "name": audit_publication.receipt_name(value, comment_id),
                "status": job_status,
                "conclusion": job_conclusion,
            }
        ],
    }


class FakeClock:
    def __init__(self, initial: float = 1_770_000_000.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeGitHubServer:
    """In-memory mock GitHub REST API for reconciliation fixture scenarios."""

    def __init__(
        self,
        *,
        profile_name: str = "active",
        allow_actions_read: bool = False,
        app_bot_login: str = "code-mower-app[bot]",
    ) -> None:
        self.profile = get_profile(profile_name)
        self.allow_actions_read = allow_actions_read
        self.app_bot_login = app_bot_login
        self.clock = FakeClock(1_770_000_000.0)
        self.prs: dict[tuple[str, int], dict[str, Any]] = {}
        self.check_runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.statuses: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.files: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.timelines: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.workflow_runs: dict[tuple[str, int], dict[str, Any]] = {}
        self.workflow_run_jobs: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.pr_error_status: dict[tuple[str, int], int] = {}
        self.repo_list_error_status: dict[str, int] = {}
        self.repo_etags: dict[str, str] = {}
        self.posted_statuses: list[tuple[str, str, dict[str, Any]]] = []
        self.revoked = False
        self._next_pub_id = 1000

    def set_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        head_sha: str,
        labels: tuple[str, ...] = (),
        state: str = "open",
        draft: bool = False,
        base_ref: str = "main",
        base_sha: str = "0" * 40,
        repo_id: int = 101,
        repo_private: bool | None = None,
        updated_at: str = "2026-12-07T00:00:00Z",
        etag: str | None = None,
    ) -> None:
        slug = repo.lower()
        repo_obj: dict[str, Any] = {"id": repo_id, "full_name": slug, "default_branch": "main"}
        if repo_private is not None:
            repo_obj["private"] = repo_private
        self.prs[(slug, pr_number)] = {
            "number": pr_number,
            "state": state,
            "draft": draft,
            "updated_at": updated_at,
            "user": {"login": "contributor"},
            "labels": [{"name": label} for label in labels],
            "head": {"sha": head_sha, "ref": f"feat/pr-{pr_number}"},
            "base": {
                "ref": base_ref,
                "sha": base_sha,
                "repo": repo_obj,
            },
        }
        if etag is not None:
            self.repo_etags[slug] = etag

    def set_checks(self, repo: str, head_sha: str, runs: list[dict[str, Any]]) -> None:
        self.check_runs[(repo.lower(), head_sha.lower())] = runs

    def add_audit_status(
        self,
        repo: str,
        head_sha: str,
        *,
        lane: str,
        state: str = "success",
        creator: str | None = "github-actions[bot]",
    ) -> None:
        entry: dict[str, Any] = {
            "context": f"code-mower/audit/{lane}",
            "state": state,
            "description": f"{lane} exact-HEAD audit {state}",
        }
        if creator is not None:
            entry["creator"] = {"login": creator}
        self.statuses.setdefault((repo.lower(), head_sha.lower()), []).insert(0, entry)

    def add_attested_audit(
        self,
        repo: str,
        head_sha: str,
        *,
        lane: str,
        verdict: str = "PASS",
        pr_numbers: tuple[int, ...] | None = None,
    ) -> None:
        """Attach canonical default-branch-attested CODE_MOWER_AUDIT_PUBLICATION comments."""

        slug = repo.lower()
        target_sha = head_sha.lower()
        if pr_numbers is None:
            targets = [
                num
                for (r, num), pr in sorted(self.prs.items())
                if r == slug and str((pr.get("head") or {}).get("sha") or "").lower() == target_sha
            ]
        else:
            targets = list(pr_numbers)
        for pr_num in targets:
            self._next_pub_id += 1
            cid = self._next_pub_id
            self.add_audit_publication_comment(
                slug,
                pr_num,
                lane=lane,
                head_sha=target_sha,
                verdict=verdict,
                comment_id=cid,
                run_id=90_000 + cid,
                attested=True,
            )

    def add_audit_publication_comment(
        self,
        repo: str,
        pr_number: int,
        *,
        lane: str,
        head_sha: str,
        verdict: str = "PASS",
        author: str = "github-actions[bot]",
        created_at: int = 1_770_000_010,
        comment_id: int = 1,
        repo_id: int = 101,
        run_id: int = 9001,
        workflow_head_sha: str | None = None,
        attested: bool = True,
        receipt_status: str = "completed",
        receipt_conclusion: str = "success",
        findings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        slug = repo.lower()
        wf_sha = (workflow_head_sha or ("d" * 40)).lower()
        value: dict[str, Any] = {
            "schema": audit_publication.SCHEMA,
            "repository_id": repo_id,
            "pr_number": pr_number,
            "head_sha_start": head_sha.lower(),
            "head_sha_end": head_sha.lower(),
            "lane": lane,
            "verdict": verdict,
            "created_at": created_at,
            "source_run_id": run_id + 100,
            "source_run_attempt": 1,
            "source_job_id": run_id + 200,
        }
        if findings is not None:
            value["findings"] = findings
        body = audit_publication.render(value, {"id": run_id, "head_sha": wf_sha}, comment_id)
        comment = {
            "id": comment_id,
            "user": {"login": author},
            "body": body,
        }
        self.comments.setdefault((slug, pr_number), []).append(comment)
        if attested:
            self.workflow_runs[(slug, run_id)] = {
                "id": run_id,
                "path": audit_publication.WORKFLOW,
                "name": audit_publication.WORKFLOW_NAME,
                "event": "repository_dispatch",
                "run_attempt": 1,
                "status": receipt_status,
                "conclusion": receipt_conclusion,
                "head_branch": "main",
                "head_sha": wf_sha,
                "repository": {"id": repo_id, "full_name": slug},
                "head_repository": {"id": repo_id},
            }
            self.workflow_run_jobs[(slug, run_id)] = [
                {
                    "id": run_id + 300,
                    "run_id": run_id,
                    "name": audit_publication.receipt_name(value, comment_id),
                    "status": receipt_status,
                    "conclusion": receipt_conclusion,
                }
            ]
        return value

    def auth_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse:
        del method, url, headers, body, timeout
        if self.revoked:
            return _json_response(403, {"message": "Installation suspended"})
        perms = dict(self.profile.required_permissions)
        if self.allow_actions_read:
            perms["actions"] = "read"
        return _token_response(
            expires_at=datetime.fromtimestamp(self.clock() + 3600, tz=timezone.utc),
            permissions=perms,
        )

    def api_transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> RawHttpResponse:
        del timeout
        if self.revoked:
            return _json_response(403, {"message": "Installation suspended"})

        path = url.split("https://api.github.com", 1)[1]
        base_path, _, _query = path.partition("?")
        parts = base_path.strip("/").split("/")
        # /repos/{owner}/{name}/...
        assert parts[0] == "repos"
        slug = f"{parts[1]}/{parts[2]}".lower()
        tail = parts[3:]

        if method == "GET" and tail == ["pulls"]:
            if slug in self.repo_list_error_status:
                code = self.repo_list_error_status[slug]
                return _json_response(code, {"message": f"error {code}"})
            etag = self.repo_etags.get(slug, 'W/"v1"')
            open_prs = [
                pr
                for (r, _num), pr in sorted(self.prs.items())
                if r == slug and pr["state"] == "open"
            ]
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["50"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            if page == 1 and headers.get("If-None-Match") == etag and len(open_prs) <= per_page:
                return RawHttpResponse(status=304, headers={"etag": etag}, body=b"")
            page_items = open_prs[start:end]
            resp_headers: dict[str, str] = {"etag": etag} if etag else {}
            if end < len(open_prs):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/pulls'
                    f'?state=open&per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 2 and tail[0] == "pulls":
            pr_num = int(tail[1])
            if (slug, pr_num) in self.pr_error_status:
                code = self.pr_error_status[(slug, pr_num)]
                return _json_response(code, {"message": f"pr error {code}"})
            pr = self.prs.get((slug, pr_num))
            if pr is None:
                return _json_response(404, {"message": "Not Found"})
            pr_payload = dict(pr)
            if "changed_files" not in pr_payload:
                pr_payload["changed_files"] = len(self.files.get((slug, pr_num), []))
            return _json_response(200, pr_payload)

        if method == "GET" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "comments":
            pr_num = int(tail[1])
            return _json_response(200, list(self.comments.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "issues" and tail[2] == "timeline":
            pr_num = int(tail[1])
            return _json_response(200, list(self.timelines.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "files":
            pr_num = int(tail[1])
            return _json_response(200, self.files.get((slug, pr_num), []))

        if method == "GET" and len(tail) == 3 and tail[0] == "pulls" and tail[2] == "reviews":
            pr_num = int(tail[1])
            return _json_response(200, list(self.reviews.get((slug, pr_num), [])))

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "check-runs":
            sha = tail[1].lower()
            return _json_response(200, {"check_runs": self.check_runs.get((slug, sha), [])})

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "statuses":
            sha = tail[1].lower()
            all_statuses = list(self.statuses.get((slug, sha), []))
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["100"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            page_items = all_statuses[start:end]
            resp_headers: dict[str, str] = {}
            if end < len(all_statuses):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/commits/{sha}/statuses'
                    f'?per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 3 and tail[0] == "commits" and tail[2] == "pulls":
            sha = tail[1].lower()
            matching_prs = [
                pr
                for (r, _num), pr in sorted(self.prs.items())
                if r == slug and str((pr.get("head") or {}).get("sha") or "").lower() == sha
            ]
            params = parse_qs(_query)
            per_page = int(params.get("per_page", ["100"])[0])
            page = int(params.get("page", ["1"])[0])
            start = (page - 1) * per_page
            end = start + per_page
            page_items = matching_prs[start:end]
            resp_headers = {}
            if end < len(matching_prs):
                resp_headers["link"] = (
                    f'<https://api.github.com/repos/{slug}/commits/{sha}/pulls'
                    f'?per_page={per_page}&page={page + 1}>; rel="next"'
                )
            return _json_response(200, page_items, headers=resp_headers)

        if method == "GET" and len(tail) == 3 and tail[0] == "actions" and tail[1] == "runs":
            run_id = int(tail[2])
            run_obj = self.workflow_runs.get((slug, run_id))
            if run_obj is None:
                return _json_response(404, {"message": "Not Found"})
            return _json_response(200, run_obj)

        if (
            method == "GET"
            and len(tail) == 4
            and tail[0] == "actions"
            and tail[1] == "runs"
            and tail[3] == "jobs"
        ):
            run_id = int(tail[2])
            if (
                (slug, run_id) not in self.workflow_runs
                and (slug, run_id) not in self.workflow_run_jobs
            ):
                return _json_response(404, {"message": "Not Found"})
            jobs_list = list(self.workflow_run_jobs.get((slug, run_id), []))
            return _json_response(200, {"total_count": len(jobs_list), "jobs": jobs_list})

        if method == "POST" and len(tail) == 2 and tail[0] == "statuses":
            sha = tail[1].lower()
            payload = json.loads(body.decode("utf-8")) if body else {}
            stored = {**payload, "creator": {"login": self.app_bot_login}}
            self.posted_statuses.append((slug, sha, stored))
            self.statuses.setdefault((slug, sha), []).insert(0, stored)
            return _json_response(201, stored)

        raise AssertionError(f"unhandled mock GitHub API request: {method} {path}")


class ReconciliationTestCase(unittest.TestCase):
    def _make_reconciler(
        self,
        server: FakeGitHubServer,
        *,
        profile_name: str = "active",
        repos: tuple[str, ...] = ("acme/widget",),
        checkpoint: ReconciliationCheckpoint | None = None,
        allow_actions_read: bool | None = None,
        trusted_audit_app_slugs: tuple[str, ...] = (),
        trusted_audit_creators: tuple[str, ...] = (),
        owner_logins: tuple[str, ...] = (),
    ) -> Reconciler:
        resolved_actions_read = (
            server.allow_actions_read if allow_actions_read is None else allow_actions_read
        )
        config = _make_config(
            profile_name=profile_name,
            repos=repos,
            allow_actions_read=resolved_actions_read,
        )
        provider = InstallationTokenProvider(
            config,
            transport=server.auth_transport,
            signer=_dummy_signer,
            clock=server.clock,
        )
        client = GitHubAppClient(
            provider,
            transport=server.api_transport,
            clock=server.clock,
            sleep=server.clock.sleep,
        )
        return Reconciler(
            client,
            webhook_secret=WEBHOOK_HMAC_FIXTURE,
            checkpoint=checkpoint,
            clock=server.clock,
            trusted_audit_app_slugs=trusted_audit_app_slugs,
            trusted_audit_creators=trusted_audit_creators,
            owner_logins=owner_logins,
        )

    def _signed_headers(
        self, body: bytes, *, delivery_id: str, event_type: str
    ) -> dict[str, str]:
        return {
            "X-Hub-Signature-256": compute_webhook_signature(body, WEBHOOK_HMAC_FIXTURE),
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": event_type,
        }
