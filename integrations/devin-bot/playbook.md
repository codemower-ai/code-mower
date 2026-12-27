# Code Mower Devin Playbook

Copy this playbook into Devin for any repository governed by Code Mower.

## 1. Repository Rules First

- Read `.code-mower/AGENT_RULES.md` (and `AGENTS.md` / `CONTRIBUTING.md` if present) before editing files.
- Configure Devin's builder identity independently (do not chain with `&&` after `self-update`, which editable installs reject):
  ```bash
  code-mower agent setup --builder devin
  ```
- Optional (PyPI-managed installs only): run `code-mower self-update` separately on schedule.

## 2. Commit Provenance & PR Labeling

- Stamp `CODE_MOWER_BUILDER:devin` in every commit's **final trailer paragraph**.
- If Devin adds `Co-Authored-By:`, place `CODE_MOWER_BUILDER:devin` **directly above** `Co-Authored-By:` with **no blank line** between them (and one blank line separating the commit body from the trailer block):
  ```text
  feat(scope): concise summary of change

  CODE_MOWER_BUILDER:devin
  Co-Authored-By: Devin <devin-ai-integration[bot]@users.noreply.github.com>
  ```
- Preserve `CODE_MOWER_BUILDER:devin` when amending, rebasing, or squashing.
- Label every Devin-authored PR with `builder:devin`.

## 3. PR Size Budget & Advisory Preflight

- Keep every PR at `<= 600` changed lines (`<= 15` files); split larger work into sequential stacked PRs.
- Run focused local tests and linters, commit your changes, then fetch target-branch/merge-base history (unshallowing if shallow) and run advisory preflight after committing and before every push (for manual local preflight against a non-default target branch, pass `--base origin/<target-ref>`; set `PREFLIGHT_LANE=claude` or `codex` in single-reviewer workspaces):
  ```bash
  set -e
  is_shallow="$(git rev-parse --is-shallow-repository)"
  [ "$is_shallow" != "true" ] || git fetch --no-tags --unshallow origin
  git fetch --no-tags origin "+refs/heads/<target-ref>:refs/remotes/origin/<target-ref>"
  code-mower preflight --builder devin --base origin/<target-ref> --lane "${PREFLIGHT_LANE:-auto}"
  ```
- Run those steps fail-fast (`set -e`): if unshallow or `git fetch` exits non-zero, **stop immediately without running preflight or pushing** and report the blocker to the maintainer. Fix every blocking finding (exit `1`), recommit (preserving `CODE_MOWER_BUILDER:devin`), and rerun preflight until it exits `0`; on exit `2` or any non-zero CLI/auth/execution error, **stop without pushing** and report the blocker to the maintainer.
- Preflight is **advisory only**: it never replaces external Claude/Codex audits and never satisfies `code-mower/gate`.

## 4. Auto-Fix Loop on Blocked Audits

When `codex-audit-blocked` or `claude-audit-blocked` is applied to a `builder:devin` PR for an audited head SHA (`<PR_HEAD_SHA>`):

1. **Isolate checkout and verify head SHA freshness, open default-branch same-repo target, & live lane state:** Execute each fix-round wakeup in its own isolated clone or `git worktree` (separate working tree and Git index — never share a mutable checkout across concurrent Claude/Codex wakeups, so concurrent runs cannot mix or overwrite each other's edits before `PREFLIGHTED_SHA` is committed). Confirm the PR is still open (`state == open`), limit automated fix rounds strictly to PRs targeting the repository's default branch (`base.ref == default_branch`, since `audit_publication.py` rejects non-default base targets as `untrusted review target`), reject fork PRs (`head.repo.full_name != base.repo.full_name`), verify the push remote (`origin`) matches the PR's `head.repo` and `head.ref`, check out the PR branch/SHA first in that isolated checkout, and verify `<PR_HEAD_SHA>` matches **both** the current remote PR head and local `git rev-parse HEAD`, that the live PR still carries `builder:devin` and `<lane>-audit-blocked` without `<lane>-audit-done` or `needs-<lane>-audit` (if `<lane>-audit-blocked` briefly coexists with either `<lane>-audit-done` or `needs-<lane>-audit` while `apply_label_decision()` is settling, retry the live label check with a bounded timeout up to 30s before skipping — still honoring a genuine requeue if `needs-<lane>-audit` persists after settling), that the lane is not `UNKNOWN`, that no newer trusted context/requeue comment supersedes the attested publication, and that `code-mower/gate` is not `SUCCESS` for `<PR_HEAD_SHA>`. If the PR is closed/merged, moved, targets a non-default branch, is a fork, no longer carries `builder:devin`, or was cleared/requeued/superseded (e.g., newer direct-comment PASS, active `needs-<lane>-audit`, changed audit context, or maintainer decision override), **skip the stale wakeup** (or escalate if superseded by a newer context/requeue) and exit without pushing. Use the latest `attested()` publication comment below strictly as the verified source of findings.
2. **Fetch, attest, and extract findings directly from the verified publication comment for `<PR_HEAD_SHA>`:**
   ```bash
   gh api repos/owner/repo
   gh api --paginate repos/owner/repo/issues/<N>/comments
   gh api repos/owner/repo/actions/runs/<RUN_ID>
   gh api --paginate --slurp repos/owner/repo/actions/runs/<RUN_ID>/jobs
   ```
   Do not trust `github-actions[bot]` login + timestamp or any manual substitute check: flatten every page's `jobs` array from `/actions/runs/<RUN_ID>/jobs` into `run["publication_jobs"]` (mirroring `audit_publication.load_run()`), then verify the **latest comment** for the triggering lane exclusively by calling `code_mower.audit_publication.attested()` directly from a **trusted, isolated host installation outside the PR checkout** (e.g., `python -I` from the host's pinned PyPI install, outside the PR repo dir — never import from an editable checkout inside the PR workspace, and pass GitHub API responses strictly as data). `attested()` verifies repository, default branch, `repository_dispatch` event, `run_attempt == 1`, completed `.github/workflows/local-audit-publication.yml` run, receipt job `receipt_name(metadata, comment_id)` binding `comment_id` to canonical `CODE_MOWER_AUDIT_PUBLICATION` metadata SHA-256 for exact `<PR_HEAD_SHA>`, and canonical rendered body matching `CODE_MOWER_AUDIT_RUN` `run_id`/`comment_id`/`body_sha256`. Confirm no newer trusted direct-comment verdict (`BLOCKED` or `PASS`) for the triggering lane on `<PR_HEAD_SHA>` supersedes the selected `attested()` publication (if a newer direct-comment verdict supersedes it, **stop and escalate to the maintainer** and never act on older findings). Verify its verdict is `"BLOCKED"`: if the latest attested verdict for `<PR_HEAD_SHA>` is already `"PASS"`, **skip editing** as superseded; if `"UNKNOWN"`, missing, or `attested()` fails, **stop and escalate to the maintainer**. After `attested()` succeeds, extract metadata with `code_mower.audit_publication.metadata(body)` from the `CODE_MOWER_AUDIT_PUBLICATION` payload and act **only** on complete, non-truncated findings (`findings` non-empty, `findings_truncated is False`, and if `findings_total` is present `findings_total == len(findings)`). If findings are omitted/metadata-only or truncated, **stop immediately and escalate to the maintainer** (no fallback to older or unattested comments). (`code-mower audit-findings --repo owner/repo --pr <N> --sha <PR_HEAD_SHA> --json` is an optional human-readable convenience CLI only, not an unattested source of truth for automated edits.)
3. **Fix findings and verify locally:** Published structured findings carry only `(severity, file, line, finding_id, minimized title)` while full review prose stays on the audit runner host. Address every blocking `P0`, `P1`, and `P2` finding cleanly with targeted tests and linters; if a minimized title provides too little detail to verify the defect or write a sound fix without guessing, **stop and escalate to the maintainer**.
4. **Commit first:** Commit your fix with `CODE_MOWER_BUILDER:devin` directly above `Co-Authored-By:` (no blank line) and record the exact commit SHA (`PREFLIGHTED_SHA="$(git rev-parse HEAD)"`) verified by preflight.
5. **Fetch target branch/merge history and run preflight after committing and before pushing (fail-fast):**
   ```bash
   set -e
   is_shallow="$(git rev-parse --is-shallow-repository)"
   [ "$is_shallow" != "true" ] || git fetch --no-tags --unshallow origin
   git fetch --no-tags origin "+refs/heads/<default-branch>:refs/remotes/origin/<default-branch>"
   code-mower preflight --builder devin --base origin/<default-branch> --lane "${PREFLIGHT_LANE:-auto}" --json
   ```
   Execute fail-fast (`set -e`): if unshallow or `git fetch` exits non-zero, **stop immediately without running preflight or pushing** and escalate to the maintainer (never run preflight against a stale `origin/<default-branch>`). Require `preflight` to exit `0` before pushing, extract `head_sha` from the `preflight --json` report, and verify `head_sha == PREFLIGHTED_SHA` (the intended fix commit SHA — if they differ, **stop without pushing and escalate to the maintainer** so a concurrent shared-checkout wakeup cannot publish an unverified commit): on exit `1` (blocking findings), fix, recommit, and rerun; on exit `2` or any other non-zero CLI/auth/execution error, **stop without pushing** and report the blocker to the maintainer.
6. **Push:** Immediately before `git push`, re-confirm the **remote** PR state and **local** fix commit separately: (a) the PR is still open (`state == open`), still targets the default branch (`base.ref == default_branch`, catching retargeted PRs), is not a fork (`head.repo.full_name == base.repo.full_name`), the push remote matches the PR's `head.repo` + `head.ref`, the **remote** PR head still equals `<PR_HEAD_SHA>`, `builder:devin` and `<lane>-audit-blocked` are still present (removing `builder:devin` aborts any delayed or running fix round), `<lane>-audit-done` and `needs-<lane>-audit` are absent, `code-mower/gate` is not `SUCCESS` for `<PR_HEAD_SHA>`, the same verified `BLOCKED` verdict is still current, the lane is not `UNKNOWN`, and no newer trusted context/requeue comment supersedes the attested publication; and (b) **local** `PREFLIGHTED_SHA` matches the `head_sha` reported by `preflight --json` and is a fast-forward descendant of `<PR_HEAD_SHA>` (if any check fails, **stop without pushing** and escalate if superseded). Otherwise push the verified commit SHA (never mutable `HEAD`, so concurrent wakeups sharing a checkout cannot publish an unverified commit) using compare-and-swap lease binding: `git push --force-with-lease="refs/heads/${PR_BRANCH}:${PR_HEAD_SHA}" origin "${PREFLIGHTED_SHA}:refs/heads/${PR_BRANCH}"` so Git atomically rejects the push if the remote branch moved or was reset. Fresh audits for the new head SHA require the repo's trusted rearm path (trusted dispatcher, maintainer request, or configured auto-rearm workflow — never self-applied by Devin) to clear stale `<lane>-audit-blocked` labels before re-applying `needs-claude-audit` and `needs-codex-audit` (so a subsequent block emits a fresh `pull_request.labeled` event); automatic rearm via `pull_request.synchronize` requires pushing with an event-generating GitHub App token or PAT (Actions' default `GITHUB_TOKEN` suppresses downstream workflow events), or an explicitly arranged trusted rearm.

## 5. Strict Authority Guardrails (Never Violate)

- **Never self-audit** your own PR or strip/mislabel builder provenance.
- **Never mutate audit labels** (`*-audit-pass`, `*-audit-blocked`, `*-audit-needs-*`).
- **Never self-approve**, never use `gh pr merge --admin`, and never bypass branch protection. Wait for `code-mower/gate` (`SUCCESS`) and green required CI checks before merge.
- **Never open per-agent workflow upgrade PRs**; repo workflows are upgraded centrally via `code-mower upgrade`.

## 6. Shared-Workstation & Worktree Hygiene

- Do your own edits in an isolated worktree on a `devin/<topic>` branch created from a freshly fetched `origin/<default-branch>` (or target base branch for stacked PRs; never a potentially stale local `main`); Devin's `devin/<timestamp>-<slug>` convention fits `devin/<topic>`.
- Never reset, rebase, check out, prune, remove, or push to another builder's branch or worktree (including temporary audit/preflight worktrees; read-only inspection is fine).
- On a primary `main` checkout, fast-forward (`git pull --ff-only`) only when it is already on `main` with a clean working tree—if it is on another branch or has uncommitted edits, leave it untouched and note why.
- Background watchers and scheduled jobs must never mutate a shared checkout (no `checkout`, `reset`, `pull`, or in-place build).
