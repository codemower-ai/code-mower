#!/usr/bin/env bash
set -euo pipefail

script_dir="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
repo_root="$(CDPATH= cd -- "${script_dir}/.." && pwd -P)"
export PYTHONPATH="${repo_root}/src${PYTHONPATH:+:${PYTHONPATH}}"
unset CODE_MOWER_USE_LOCAL
unset CODE_MOWER_USE_STANDALONE

exec "${repo_root}/scripts/dev-python" -m code_mower.antigravity_cli_audit_pr "$@"
