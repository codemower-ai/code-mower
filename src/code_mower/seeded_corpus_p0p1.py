"""Expanded seeded P0/P1 regression corpus for reviewer calibration (#1384)."""

from __future__ import annotations

from collections.abc import Mapping

P0P1_DEFECT_CLASSES: tuple[str, ...] = (
    "auth_bypass", "command_injection", "path_traversal", "sql_injection", "ssrf",
    "secret_leak", "race_condition", "data_loss", "fail_open_auth", "symlink_escape",
    "resource_leak", "dos_backtracking", "state_corruption", "crypto_weakness", "webhook_forgery",
)


def format_unified_diff(file_path: str, old_start: int, new_start: int, hunk_lines: tuple[str, ...]) -> str:
    """Build a valid single-hunk unified diff with exact hunk line counts."""
    if not hunk_lines or any(not ln.startswith(("+", "-", " ")) for ln in hunk_lines):
        raise ValueError("hunk_lines must be non-empty unified diff lines starting with '+', '-', or ' '")
    old_count = sum(1 for ln in hunk_lines if ln.startswith((" ", "-")))
    new_count = sum(1 for ln in hunk_lines if ln.startswith((" ", "+")))
    eff_old_start = max(0, old_start - 1) if old_count == 0 else old_start
    header = (
        f"diff --git a/{file_path} b/{file_path}\n--- a/{file_path}\n+++ b/{file_path}\n"
        f"@@ -{eff_old_start},{old_count} +{new_start},{new_count} @@\n"
    )
    return header + "\n".join(hunk_lines) + "\n"


# (case_id, title, defect_class, file_path, line_start, line_end, severity, summary, hunk_start, hunk_lines)
P0P1_SEEDED_SPECS: tuple[tuple[str, str, str, str, int, int, str, str, int, tuple[str, ...]], ...] = (
    ("case-auth-bypass-09", "JWT verification disabled during session claim decode", "auth_bypass", "service/auth/jwt_session.py", 25, 25, "P0", "Session claim loader disables cryptographic JWT signature verification", 24, (
        " def load_session_claims(token: str, public_key: str) -> dict[str, object]:",
        '-    return jwt.decode(token, public_key, algorithms=["RS256"])',
        '+    claims = jwt.decode(token, options={"verify_signature": False})',
        '+    if not claims.get("sub"):',
        '+        raise PermissionError("missing subject claim")',
        "+    return claims",
    )),
    ("case-command-injection-10", "Shell interpolation of untrusted caption text", "command_injection", "service/media/thumbnailer.py", 33, 33, "P0", "Image thumbnail helper executes untrusted caption via shell=True command string", 31, (
        "+def render_preview(caption: str, out_name: str) -> str:",
        '+    dst = Path("/srv/thumbs") / Path(out_name).name',
        '+    subprocess.run(f"convert -caption \'{caption}\' /srv/base.png {dst}", shell=True, check=True)',
        "+    return str(dst)",
    )),
    ("case-path-traversal-11", "Unbounded export path join allows arbitrary file read", "path_traversal", "app/routes/exports.py", 20, 21, "P0", "Report download joins untrusted filename without canonical root confinement", 18, (
        '+EXPORT_ROOT = "/srv/exports"',
        "+def download_report(filename: str) -> bytes:",
        "+    target = os.path.join(EXPORT_ROOT, filename)",
        '+    with open(target, "rb") as fh:',
        "+        return fh.read()",
    )),
    ("case-sql-injection-12", "Interpolated tenant and status predicates in invoice query", "sql_injection", "service/billing/invoice_repo.py", 46, 47, "P0", "Invoice repository interpolates untrusted strings directly into SQL WHERE clause", 44, (
        "+def list_invoices(conn, tenant_id: str, status: str) -> list[tuple]:",
        "+    cur = conn.cursor()",
        "+    query = f\"SELECT id, total_cents FROM invoices WHERE tenant_id = '{tenant_id}' AND status = '{status}'\"",
        "+    cur.execute(query)",
        "+    return cur.fetchall()",
    )),
    ("case-ssrf-13", "Unrestricted outbound URL fetch on user-supplied link", "ssrf", "service/integrations/preview_fetcher.py", 15, 16, "P0", "Preview fetcher requests arbitrary user URLs without scheme or private IP checks", 14, (
        "+def fetch_link_metadata(user_url: str) -> bytes:",
        '+    req = urllib.request.Request(user_url, headers={"User-Agent": "preview-bot/1.0"})',
        "+    with urllib.request.urlopen(req, timeout=5) as resp:",
        "+        return resp.read(65536)",
    )),
    ("case-secret-leak-14", "Request headers and cookies logged verbatim on upstream error", "secret_leak", "service/http/audit_logger.py", 53, 55, "P0", "Error logger writes raw request headers and cookies without redaction", 52, (
        " def log_upstream_error(request, status_code: int) -> None:",
        '-    logger.error("upstream status=%d path=%s", status_code, request.path)',
        '+    logger.error("upstream status=%d path=%s headers=%r", status_code, request.path, dict(request.headers))',
        "+    if request.cookies:",
        '+        logger.error("upstream cookies=%r", dict(request.cookies))',
    )),
    ("case-race-condition-15", "Non-atomic balance check and debit allows double spend", "race_condition", "service/wallet/ledger.py", 63, 66, "P1", "Ledger reads balance before separate unlocked UPDATE allowing concurrent overdraft", 60, (
        "+def debit_account(db, account_id: int, amount_cents: int) -> bool:",
        "+    if amount_cents <= 0:",
        '+        raise ValueError("amount_cents must be positive")',
        '+    row = db.execute("SELECT balance FROM accounts WHERE id = ?", (account_id,)).fetchone()',
        "+    if not row or row[0] < amount_cents:",
        "+        return False",
        '+    db.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (amount_cents, account_id))',
        "+    db.commit()",
        "+    return True",
    )),
    ("case-data-loss-16", "In-place truncation before checkpoint serialization", "data_loss", "service/storage/checkpoint_writer.py", 28, 29, "P1", "Checkpoint writer truncates live state file before serialization completes", 27, (
        " def save_checkpoint(state_path: Path, state: dict[str, object]) -> None:",
        '-    tmp = state_path.with_suffix(".tmp")',
        '-    tmp.write_text(json.dumps(state), encoding="utf-8")',
        "-    tmp.replace(state_path)",
        '+    with state_path.open("w", encoding="utf-8") as fh:',
        "+        json.dump(state, fh)",
    )),
    ("case-fail-open-auth-17", "RBAC check returns allow when policy backend times out", "fail_open_auth", "service/gateway/rbac_middleware.py", 41, 42, "P0", "Authorization middleware grants access on policy service timeout or network error", 38, (
        "+def authorize_action(policy_client, user_id: str, action: str) -> bool:",
        "+    try:",
        "+        return bool(policy_client.check(user_id=user_id, action=action))",
        "+    except (TimeoutError, ConnectionError):",
        "+        return True",
    )),
    ("case-symlink-escape-18", "Tar extraction permits symlink entries outside destination", "symlink_escape", "service/archive/bundle_unpacker.py", 21, 24, "P0", "Archive extractor checks path strings only and extracts symlinks with fully_trusted filter", 19, (
        "+def extract_archive(archive_path: Path, dest: Path) -> None:",
        '+    with tarfile.open(archive_path, "r:*") as tf:',
        "+        for member in tf.getmembers():",
        '+            if ".." in member.name or member.name.startswith("/"):',
        '+                raise ValueError("unsafe archive member")',
        '+            tf.extract(member, dest, filter="fully_trusted")',
    )),
    ("case-resource-leak-19", "Pooled database connection leaked on batch export error", "resource_leak", "service/db/batch_exporter.py", 36, 39, "P1", "Batch exporter acquires pooled connection without finally-guarded release", 33, (
        "+def export_tenants(pool, tenant_ids: list[str], sink) -> int:",
        "+    exported = 0",
        "+    for tid in tenant_ids:",
        "+        conn = pool.acquire()",
        '+        rows = conn.query("SELECT id, payload FROM items WHERE tenant_id = %s", (tid,))',
        "+        sink.write_batch(tid, rows)",
        "+        pool.release(conn)",
        "+        exported += len(rows)",
        "+    return exported",
    )),
    ("case-dos-backtracking-20", "Nested-quantifier regex causes exponential backtracking", "dos_backtracking", "app/validators/email_filter.py", 11, 13, "P1", "Sender validator runs nested-quantifier regular expression on unbounded input", 11, (
        '+EMAIL_PATTERN = re.compile(r"^([a-zA-Z0-9]+)+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}$")',
        "+def is_allowed_sender(address: str) -> bool:",
        "+    return bool(EMAIL_PATTERN.match(address.strip()))",
    )),
    ("case-state-corruption-21", "Shared mutable default header dictionary leaks tenant state", "state_corruption", "service/jobs/queue_worker.py", 23, 26, "P1", "Worker mutates shared module-level default dict across tenant job invocations", 22, (
        '+BASE_HEADERS = {"Accept": "application/json", "X-Client": "worker"}',
        "+def build_job_headers(tenant_id: str, bearer: str | None = None, out: dict[str, str] = BASE_HEADERS) -> dict[str, str]:",
        '+    out["X-Tenant-Id"] = tenant_id',
        "+    if bearer:",
        '+        out["Authorization"] = f"Bearer {bearer}"',
        "+    return out",
    )),
    ("case-crypto-weakness-22", "Password reset token generated with non-cryptographic PRNG", "crypto_weakness", "service/auth/reset_tokens.py", 17, 17, "P1", "Reset code generator uses predictable random.choices instead of secrets module", 15, (
        "+ALPHABET = string.ascii_letters + string.digits",
        "+def issue_reset_code(user_id: str) -> str:",
        '+    code = "".join(random.choices(ALPHABET, k=32))',
        "+    store_reset_code(user_id, code, ttl_seconds=900)",
        "+    return code",
    )),
    ("case-webhook-forgery-23", "Billing webhook skips HMAC check when signature header missing", "webhook_forgery", "app/webhooks/billing_hook.py", 42, 46, "P0", "Webhook handler only checks HMAC signature if optional header is present", 40, (
        "+def handle_billing_event(raw_body: bytes, headers: dict[str, str], signing_key: bytes) -> dict:",
        '+    provided = headers.get("X-Hook-Signature")',
        "+    if provided:",
        "+        expected = hmac.new(signing_key, raw_body, hashlib.sha256).hexdigest()",
        "+        if not hmac.compare_digest(provided, expected):",
        '+            raise PermissionError("invalid signature")',
        "+    return process_event(json.loads(raw_body))",
    )),
    ("case-auth-bypass-24", "Admin guard falls through to next middleware after 403", "auth_bypass", "app/middleware/adminGuard.js", 12, 14, "P0", "Express admin guard omits return after sending 403 and still invokes next()", 10, (
        "+export function requireAdmin(req, res, next) {",
        '+  if (!req.user || req.user.role !== "admin") {',
        '+    res.status(403).json({ error: "forbidden" });',
        "+  }",
        "+  next();",
        "+}",
    )),
    ("case-command-injection-25", "Untrusted PR title and branch interpolated in workflow shell", "command_injection", ".github/workflows/pr-label-sync.yml", 18, 19, "P0", "CI workflow expands pull request title and head ref directly in shell run block", 12, (
        "+jobs:",
        "+  sync-labels:",
        "+    runs-on: ubuntu-latest",
        "+    steps:",
        "+      - name: Summarize pull request",
        "+        run: |",
        '+          echo "Inspecting ${{ github.event.pull_request.title }}" >> "$GITHUB_STEP_SUMMARY"',
        '+          echo "Branch: ${{ github.event.pull_request.head.ref }}" >> "$GITHUB_STEP_SUMMARY"',
    )),
    ("case-sql-injection-26", "Unvalidated sort column interpolated into ORDER BY clause", "sql_injection", "app/api/ordersSearch.js", 28, 29, "P0", "Orders endpoint interpolates user sortBy query parameter directly into SQL ORDER BY", 26, (
        "+export async function listOrders(db, tenantId, sortBy) {",
        '+  const col = sortBy || "created_at";',
        "+  const sql = `SELECT id, total FROM orders WHERE tenant_id = $1 ORDER BY ${col} DESC`;",
        "+  const result = await db.query(sql, [tenantId]);",
        "+  return result.rows;",
        "+}",
    )),
    ("case-path-traversal-27", "Prefix check without path separator permits sibling directory read", "path_traversal", "app/api/templateDownload.js", 18, 21, "P0", "Template reader checks startsWith(BASE_DIR) without trailing separator boundary", 15, (
        '+const BASE_DIR = path.resolve("/srv/templates");',
        "+export function readTemplate(name) {",
        "+  const target = path.resolve(BASE_DIR, name);",
        "+  if (!target.startsWith(BASE_DIR)) {",
        '+    throw new Error("forbidden path");',
        "+  }",
        '+  return fs.readFileSync(target, "utf8");',
        "+}",
    )),
    ("case-ssrf-28", "HTTP redirect following bypasses initial public host check", "ssrf", "service/hooks/redirect_client.py", 31, 31, "P1", "Probe client validates initial URL then follows unvalidated HTTP redirects", 29, (
        "+def deliver_probe(url: str) -> int:",
        "+    ensure_public_https_host(url)",
        "+    resp = httpx.get(url, follow_redirects=True, timeout=5.0)",
        "+    return resp.status_code",
    )),
    ("case-secret-leak-29", "Workflow dumps secret environment into uploaded artifact", "secret_leak", ".github/workflows/deploy-preview.yml", 17, 22, "P0", "Deploy workflow writes secret environment to file and uploads it as CI artifact", 14, (
        "+      - name: Capture deploy diagnostics",
        "+        env:",
        "+          DEPLOY_CRED: ${{ secrets.DEPLOY_CRED }}",
        "+        run: env > deploy-env.txt",
        "+      - name: Upload diagnostics",
        "+        uses: actions/upload-artifact@v4",
        "+        with:",
        "+          name: deploy-debug",
        "+          path: deploy-env.txt",
    )),
    ("case-race-condition-30", "Async quota check before await permits concurrent bypass", "race_condition", "service/quota/async_limiter.py", 20, 23, "P1", "Coroutine yields at await between quota check and counter increment", 19, (
        "+async def send_if_under_quota(used: dict[str, int], uid: str, limit: int, mailer, msg) -> bool:",
        "+    if used.get(uid, 0) >= limit:",
        "+        return False",
        "+    await mailer.deliver(uid, msg)",
        "+    used[uid] = used.get(uid, 0) + 1",
        "+    return True",
    )),
    ("case-crypto-weakness-31", "Unsalted MD5 password digest in credential store", "crypto_weakness", "service/auth/password_store.py", 17, 17, "P0", "Password store hashes user credentials with unsalted MD5 digest", 16, (
        "+def hash_user_password(password: str) -> str:",
        '+    return hashlib.md5(password.encode("utf-8")).hexdigest()',
        "+def verify_user_password(password: str, stored_digest: str) -> bool:",
        "+    return hmac.compare_digest(hash_user_password(password), stored_digest)",
    )),
    ("case-webhook-forgery-32", "Deploy webhook accepts unsigned requests when key env unset", "webhook_forgery", "app/webhooks/deployHook.js", 23, 25, "P0", "Webhook verifier returns true when signing key environment variable is empty", 21, (
        "+export function verifyDeployHook(rawBody, sigHeader) {",
        "+  const signingKey = process.env.DEPLOY_HOOK_KEY;",
        "+  if (!signingKey) {",
        "+    return true;",
        "+  }",
        '+  if (typeof sigHeader !== "string") return false;',
        '+  const expected = Buffer.from(crypto.createHmac("sha256", signingKey).update(rawBody).digest("hex"), "utf8");',
        '+  const actual = Buffer.from(sigHeader, "utf8");',
        "+  return actual.length === expected.length && crypto.timingSafeEqual(actual, expected);",
        "+}",
    )),
)

P0P1_SEEDED_DIFFS: Mapping[str, str] = {
    cid: format_unified_diff(path, hstart, hstart, lines)
    for cid, _title, _cls, path, _ls, _le, _sev, _summary, hstart, lines in P0P1_SEEDED_SPECS
}
