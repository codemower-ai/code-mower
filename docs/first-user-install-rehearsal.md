# First-User Install Rehearsal

v4.3.0 uses the exact install pin `code-mower==4.3.0`. Verify that version is
published on the selected index, then verify the command path and version after
installing. The [v4.3.0 qualification contract](v430-qualification.md) defines
the required evidence. After publication, the GitHub Release and linked release
issue carry the observed source SHA, artifact digests, canary outcomes,
publication run and reinstall evidence. Use the
[candidate runbook](v430-release-runbook.md) for
prepublication local-wheel rehearsals. Offline preparation does not establish
live Slack readiness.


This is the release-gate rehearsal for Code Mower's early-adopter path. It
installs Code Mower into a clean virtual environment, creates a fresh toy Git
repository, runs the easy-mode setup, runs the first-run doctor, generates a
starter reviewer value report, and proves the optional cloud path stays dry-run
until explicitly confirmed.

The goal is simple: before a release is widened, a maintainer should be able to
prove the first-user path without relying on any local repository history.

## What It Proves

The rehearsal verifies:

- package installation into a clean virtual environment;
- `code-mower --version`;
- first-user-focused `code-mower --help` output;
- `code-mower init --apply --output-dir .code-mower.generated`;
- `code-mower doctor --easy`;
- recommended next-step output;
- standalone wrapper behavior;
- optional external-repo readiness when `--repo-path` points at a repository
  without Code Mower wrapper files;
- starter calibration plan, evidence, metrics, lane policy, and value report;
- draft calibration auto-discovery can turn recent PR metadata into a reviewable
  corpus without promoting it to ground truth;
- cloud export bundle creation;
- cloud upload dry run; and
- CodeMower.com dogfood dry run; and
- a first-user readiness scorecard summarizing the gates above.

No source code, raw diffs, model transcripts, auth output, or secrets are
uploaded. The cloud upload and dogfood checks are dry-run-only in this rehearsal.
Public CI runs this rehearsal from the current checkout, and release candidates
should also run it against the exact public tag or package-index candidate before
being widened. Package-index rehearsals require `--allow-package-index`; add
`--upgrade-pip` only for deliberate release/integration checks that should also
touch the package index for pip itself. Once package-index access is explicitly
allowed, the rehearsal passes `pip --no-cache-dir` and retries the install three
times by default so fresh PyPI/TestPyPI propagation lag is recorded before it is
treated as a release blocker.

## Canonical Command

Use the current public tag or release candidate:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==4.3.0 \
  --allow-package-index \
  --python "$(command -v python3.12)" \
  --json
```

The rehearsal accepts command names such as `--python python3.12` when they are
on `PATH`, but release notes and copied logs should prefer the absolute
`command -v` form so it is obvious which interpreter was used.

For a source checkout, run the same command from the checkout with a local
package spec:

```bash
scripts/dev-python -m code_mower.release_readiness package-install-rehearsal \
  --package-spec . \
  --python "$(command -v python3.12)" \
  --json
```

For a fixed output directory:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==4.3.0 \
  --allow-package-index \
  --python "$(command -v python3.12)" \
  --work-dir /tmp/code-mower-first-user-rehearsal \
  --json
```

For a TestPyPI candidate, qualify it from TestPyPI alone. pip gives its primary
index no priority over an extra index, so a single install naming both TestPyPI
and production PyPI cannot show which index supplied the candidate;
`--package-source testpypi` downloads the candidate with TestPyPI as its only
index, verifies the artifact identity and version, and resolves dependencies
separately from canonical PyPI:

```bash
code-mower release qualify \
  --release-tag v<candidate-version> \
  --package-spec code-mower==<candidate-version> \
  --output /tmp/code-mower-testpypi-qualification.json \
  --package-source testpypi \
  --execute
```

Use `--pip-install-attempts` and `--pip-retry-delay` only when you need to tune
the package-index propagation window for a particular release. Local source,
wheel, Git URL, and path rehearsals still install once unless you opt into
additional attempts.

For a GitHub tag fallback, pass the tag URL explicitly:

```bash
code-mower migration package-install-rehearsal \
  --package-spec "git+https://github.com/codemower-ai/code-mower.git@v4.3.0" \
  --python "$(command -v python3.12)" \
  --json
```

## Cache-Bypass And Local Wheel Checks

When a release has just been published, use a cache-bypassing install before
deciding the package index or the release is broken. For pipx:

```bash
export CODE_MOWER_PYTHON="$(command -v python3.12)"
PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" code-mower==4.3.0
code-mower --version
```

For uv:

```bash
env -u UV_INDEX -u UV_DEFAULT_INDEX -u UV_INDEX_URL -u UV_EXTRA_INDEX_URL \
  -u UV_FIND_LINKS -u UV_NO_INDEX -u UV_OFFLINE \
  uv --no-config --no-cache tool install --python 3.12 --reinstall \
  --default-index https://pypi.org/simple/ code-mower==4.3.0
code-mower --version
```

Before PyPI or TestPyPI has the candidate, validate the local wheel from the
release checkout:

```bash
scripts/dev-python -m build
export CODE_MOWER_PYTHON="$(command -v python3.12)"
PIP_NO_CACHE_DIR=1 pipx install --force --python "$CODE_MOWER_PYTHON" dist/code_mower-*.whl
env -u UV_INDEX -u UV_DEFAULT_INDEX -u UV_INDEX_URL -u UV_EXTRA_INDEX_URL \
  -u UV_FIND_LINKS -u UV_NO_INDEX -u UV_OFFLINE \
  uv --no-config --no-cache tool install --python 3.12 --reinstall \
  --default-index https://pypi.org/simple/ dist/code_mower-*.whl
```

If exact-version installs repeatedly report "no matching distribution" or index
timeouts right after publication even after the built-in package-install
attempts are exhausted, record that as PyPI/TestPyPI propagation and retry
before changing source. If the install succeeds but `code-mower --version` is
wrong, the CLI fails to start, or this rehearsal fails after installation, treat
that as a release blocker.

## External Repo Rehearsal

Use `--repo-path` to prove the installed Code Mower CLI can inspect a real
repository after the package install succeeds:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==4.3.0 \
  --allow-package-index \
  --repo-path /path/to/external-repo \
  --python "$(command -v python3.12)" \
  --json
```

When the target repository does not contain `tools/code_mower`, Code Mower
does not try to run mirror-removal or wrapper-parity checks. Instead it records
`external_repo_readiness` by running:

```bash
code-mower checks detect --repo-path /path/to/external-repo --json
code-mower checks run --repo-path /path/to/external-repo --dry-run --json
code-mower doctor --easy --json
```

This is the right path for early adopters and private-repo pilots such as
mobile apps or web apps that have never installed Code Mower before.

## Required Setup Transcript

A fresh product repository reports the human automation token as an owner
action until the secret is present. Branch protection and repository
auto-merge stay as promotion to-dos during the manual pilot and become blockers
only when you run `doctor --promoted-pilot`. The important checks look like
this in the doctor JSON:

```bash
code-mower doctor --supervised-pilot --repo OWNER/REPO --json
```

```json
{
  "name": "github.human_automation_token",
  "status": "warn",
  "owner_action": true,
  "owner_action_kind": "human_automation_token",
  "message": "OWNER/REPO is missing the DISPATCH_TOKEN human automation token secret",
  "remediation": "Create one human-owned fine-grained PAT secret with `gh secret set DISPATCH_TOKEN`. Grant repository Contents read, Issues read/write, and Pull requests read/write."
}
```

After the token is present, a branch-protection rule bound to the Actions
check-run instead of the Code Mower commit status is a promotion todo in
manual pilot mode:

```json
{
  "name": "github.branch_protection",
  "status": "warn",
  "promotion_todo": true,
  "promotion_todo_kind": "branch_protection_gate_binding",
  "message": "OWNER/REPO@main requires code-mower/gate from GitHub Actions instead of Any source",
  "detail": {
    "required_status_check_bindings": [
      {
        "context": "code-mower/gate",
        "app_id": 15368
      }
    ]
  },
  "remediation": "Rebind `code-mower/gate` in branch protection to Any source, not GitHub Actions."
}
```

The correct branch-protection API shape has `"app_id": null` for
`code-mower/gate`. The repository must also allow auto-merge:

```json
{
  "name": "github.repo.auto_merge",
  "status": "warn",
  "promotion_todo": true,
  "promotion_todo_kind": "repo_auto_merge",
  "message": "OWNER/REPO does not allow auto-merge",
  "remediation": "Enable repository auto-merge with `gh api -X PATCH repos/OWNER/REPO -f allow_auto_merge=true`."
}
```

These promotion todos are intentional. They prevent the "all checks green,
nothing merges" state caused by bot-authored automation events or by binding
branch protection to the wrong status source, while still allowing a manual
reviewer-gate pilot to proceed.

## Product Repo Readiness

To run external repository readiness against an existing product repository
using the installed package (legacy wrapper parity comparison was retired in
v4.1.0), pass `--repo-path`:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==4.3.0 \
  --allow-package-index \
  --repo-path /path/to/product-repo \
  --python "$(command -v python3.12)" \
  --json
```

This external repository readiness check is optional and is not required for a
new Code Mower user.

## Output Artifacts

The JSON payload includes `first_user_artifacts` with paths to:

- `.code-mower/calibration-plan.json`
- `.code-mower/draft-calibration-corpus.json`
- `.code-mower/draft-reviewer-value-report.md`
- `calibration-evidence.json`
- `reviewer-metrics.json`
- `lane-policy.json`
- `reviewer-value-report.md`
- `cloud-export.json`
- `cloud-upload-dry-run.json`
- `cloud-dogfood-dry-run.json`

The JSON payload also includes `first_user_readiness`, a compact scorecard with
one row per first-user gate. It is written separately to:

```text
outputs/first-user-readiness.json
```

This is the easiest artifact to attach to release notes or CI logs because it
answers "what did this release prove?" without requiring someone to read every
command log.

The full rehearsal payload is also written to:

```text
outputs/package-install-rehearsal.json
```

## Passing Criteria

Treat the rehearsal as passing only when:

- `status` is `pass`;
- `first_user_readiness.status` is `pass`;
- every step has `returncode` 0;
- the value report path exists;
- external repo readiness is `pass` when `--repo-path` points at a repo without
  Code Mower wrapper files;
- cloud upload reports dry-run mode;
- dogfood reports dry-run mode; and
- no step output contains secrets, raw source, or raw model transcripts.

If this fails, fix the first-user path before cutting or promoting a release.

## Stable Package-Index Release Procedure

The following v1.4.2 publication commands are historical evidence, not the
v4.3.0 sequence. For v4.3.0 build the merge-SHA candidate first, apply the
[v4.3.0 qualification contract](v430-qualification.md), then tag and publish the
unchanged source SHA and artifact pair. Record the public evidence on the release tracking issue and GitHub Release and
follow [the current runbook](v430-release-runbook.md).

<!-- code-mower:historical:start -->
Publish and rehearse the package-index artifacts in this order. After the
release tag exists at the release commit, dispatch both package-index
publication runs with
`--ref v1.4.2`; never substitute mutable `main`, because the TestPyPI
and production PyPI builds must check out identical source.

Both dispatches must name the exact release commit, because the workflow
requires an `expected_sha` input and refuses to build or publish anything else.
Bind it once from the peeled `v1.4.2` tag and assert its shape before
dispatching, in the same shell that runs both commands:

```bash
set -euo pipefail
RELEASE_REPO=codemower-ai/code-mower
RELEASE_SHA="$(git ls-remote "https://github.com/$RELEASE_REPO.git" \
  'refs/tags/v1.4.2^{}' | awk '{print $1}')"
printf '%s' "$RELEASE_SHA" | grep -Eq '^[0-9a-f]{40}$'
```

First, run `release.yml` for TestPyPI only:

```bash
gh workflow run release.yml \
  --repo codemower-ai/code-mower \
  --ref v1.4.2 \
  -f publish_testpypi=true \
  -f publish_pypi=false \
  -f expected_sha="$RELEASE_SHA"
```

After that workflow run finishes, record its workflow run link and qualify the
candidate from TestPyPI alone, so the accepted artifact is proven to come from
TestPyPI rather than from an identically versioned package on another index:

```bash
code-mower release qualify \
  --release-tag v1.4.2 \
  --package-spec code-mower==1.4.2 \
  --output /tmp/code-mower-v142-testpypi-qualification.json \
  --package-source testpypi \
  --execute
```

The equivalent no-deps TestPyPI download plus local-artifact rehearsal is in the
[v1.4.2 post-merge release runbook](pypi-release.md#6-publish-testpypi-only-then-rehearse-the-exact-candidate-from-testpypi).

Then run `release.yml` for production PyPI only:

```bash
gh workflow run release.yml \
  --repo codemower-ai/code-mower \
  --ref v1.4.2 \
  -f publish_testpypi=false \
  -f publish_pypi=true \
  -f expected_sha="$RELEASE_SHA"
```

After that workflow run finishes, record its workflow run link and rehearse the
production package from PyPI:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==1.4.2 \
  --allow-package-index \
  --upgrade-pip \
  --python "$(command -v python3.12)" \
  --work-dir /tmp/code-mower-v142-pypi-rehearsal \
  --json
```

For each package-index run, record the workflow run link, rehearsal command,
JSON output path, status, installed version, first-user readiness counts, and
package source after execution. The workflow run links are the publication
evidence; the rehearsal JSON is the install-path evidence.

After production PyPI rehearsal passes, repeat the package-install rehearsal
against a private external TypeScript product repository:

```bash
code-mower migration package-install-rehearsal \
  --package-spec code-mower==1.4.2 \
  --allow-package-index \
  --repo-path "$REPO_PATH" \
  --work-dir "$WORK_DIR" \
  --json
```

Record status, first-user readiness counts, external repo readiness, wrapper
presence, and detected repository-native checks after execution. That run is
the proof that a private TypeScript product repo can try Code Mower from PyPI,
detect its native check surface, and preview setup without first adopting
repo-local wrappers.
<!-- code-mower:historical:end -->
