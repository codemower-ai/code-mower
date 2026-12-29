"""Legacy workflow metadata predicates and shell-segment lexing helpers for `doctor --fleet`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
import re

from . import onboarding_v2

_LEGACY_MANAGED_WORKFLOW_NAMES = frozenset({
    *onboarding_v2.ZERO_WORKFLOW_OBSOLETE_WORKFLOWS,
    *onboarding_v2.ZERO_WORKFLOW_LOCAL_CLI_AUDIT_WORKFLOWS,
    "code-mower.yml",
    "cloud-audit-ubuntu.yml",
    "dispatch-lanes.yml",
    "lane-mac-runner.yml",
    "antigravity-shadow-audit.yml",
    "antigravity-cli-clear-stale.yml",
    "devin-clear-stale.yml",
    "devin-audit-bridge.yml",
    "cursor-cloud-agent-audit-bridge.yml",
    "local-llm-audit.yml",
    "builder-lineage-producer.yml",
})
_LEGACY_WORKFLOW_ENV_PREFIXES = (
    "CODE_MOWER_STANDALONE_",
    "CODE_MOWER_LOCAL_AUDIT_",
    "CODE_MOWER_GATE_",
    "CODE_MOWER_AGENT_PR_",
    "CODE_MOWER_FIX_ROUND_",
)
_LEGACY_WORKFLOW_ENV_KEYS = frozenset({
    "CODE_MOWER_EMBEDDED_GATE",
    "CODE_MOWER_PUBLICATION_CONFIG",
    "CODE_MOWER_AUDIT_STAGE_PATH",
    "CODE_MOWER_AUTHOR_EXCLUSION_JSON",
    "CODE_MOWER_BUILDER_LANES_JSON",
    "CODE_MOWER_MAX_WIP",
    "CODE_MOWER_READY_LABEL",
    "CODE_MOWER_OWNER_LABELS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON",
    "CODE_MOWER_TRUSTED_AUTHORS_JSON_OVERRIDE",
})
_LEGACY_WORKFLOW_TITLES = frozenset({
    "code mower gate",
    "code mower local cli audits",
    "code mower local audit publication",
    "code mower local audit request",
    "code mower agent pr labeler",
    "code mower fix-round dispatch",
    "code mower claude clear stale audits",
    "code mower codex clear stale audits",
    "code mower clear stale audits",
    "claude audit labeler",
    "codex audit labeler",
    "code mower cloud audits (ubuntu)",
    "code mower audit label cleanup",
    "code mower gate health",
    "code mower pr ops",
    "code mower weekly status",
    "code mower owner notify",
    "antigravity shadow audit",
    "dispatch lanes",
    "mac lane runner",
    "staged lineage attribution",
    "devin audit bridge",
    "cursor cloud agent audit bridge",
})
_HOSTED_BRIDGE_ENV_KEYS = frozenset({"PR_NUMBER", "EXPECTED_HEAD_SHA", "NEEDS_LABEL"})
_LEGACY_RUNNER_LABELS = frozenset({"code-mower-audit", "code-mower-lane"})
_DIRECT_AUDIT_SUBCOMMANDS = frozenset({"codex-audit", "claude-audit", "antigravity-cli", "gemini-cli", "devin-cli-audit", "coderabbit-cli", "grok-build", "hermes-cli", "muse-cli", "gate-health"})
_DIRECT_AUDIT_MODULES = frozenset({"codex_audit_pr", "claude_audit_pr", "antigravity_cli_audit_pr", "gemini_cli_audit_pr", "devin_cli_audit_pr", "coderabbit_cli_audit_pr", "grok_build_audit_pr", "hermes_cli_audit_pr", "muse_cli_audit_pr", "local_llm_audit_pr", "gate_health"})
_LEGACY_AUDIT_SCRIPT_NAMES = frozenset({f"run_{m}.sh" for m in _DIRECT_AUDIT_MODULES} | {f"{m}.py" for m in _DIRECT_AUDIT_MODULES} | {"run_antigravity_audit_pr.sh", "run_code_mower_gate.sh", "antigravity_shadow_helper.py"})
_SHELL_LEAD_KEYWORDS = frozenset({"!", "{", "if", "then", "elif", "else", "do", "while", "until", "time", "exec", "command", "nohup"})
_SHELL_ASSIGN_RE, _STANDALONE_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*="), re.compile(r"^CODE_MOWER_STANDALONE_[A-Z0-9_]*=")
_ARRAY_LHS_RE = re.compile(r"(?:^|[ \t])[A-Za-z_][A-Za-z0-9_]*\+?=\Z")
_ANSIC_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
_ANSIC_ESC_RE = re.compile(r"""\\(?:([abefnrtv\\'"?E])|x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|c(.))""", re.DOTALL)
_STDIN_OVERRIDE_OPS = frozenset({"<", "<<", "<<-", "<&", "<>"})
_REDIR_OPS = ("<<<", "<<-", "&>>", "<<", "<>", "<&", "&>", ">>", ">&", "<", ">")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?\Z")
_INLINE_STANDALONE_ASSIGN_RE = re.compile(r"(?m)(?:^|[;&|])[ \t]*(?:(?:export|env)[ \t]+)?(?:[A-Za-z_][A-Za-z0-9_]*=[^\s;&|]+[ \t]+)*CODE_MOWER_STANDALONE_[A-Z0-9_]*=")


def _is_cm_uses(raw: Any) -> bool:
    return isinstance(raw, str) and raw.strip().lower().startswith(("codemower-ai/code-mower/.github/workflows/", "codemower-ai/code-mower@"))


def _env_has_legacy_cm_key(env_map: Any) -> bool:
    return isinstance(env_map, Mapping) and any(
        isinstance(k, str) and ((norm := k.strip().upper()).startswith(_LEGACY_WORKFLOW_ENV_PREFIXES) or norm in _LEGACY_WORKFLOW_ENV_KEYS)
        for k in env_map
    )


def _label_seq_has_cm_runner(raw: Any) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in _LEGACY_RUNNER_LABELS
    if isinstance(raw, list):
        return any(isinstance(v, str) and v.strip().lower() in _LEGACY_RUNNER_LABELS for v in raw)
    return False


def _runs_on_has_cm_label(raw: Any) -> bool:
    if isinstance(raw, Mapping):
        return _label_seq_has_cm_runner(raw.get("labels")) or _label_seq_has_cm_runner(raw.get("group"))
    return _label_seq_has_cm_runner(raw)


def _step_is_hosted_bridge(step: Mapping[str, Any]) -> bool:
    if not (isinstance(sn := step.get("name"), str) and (low := " ".join(sn.split()).lower()).startswith("requeue ") and low.endswith(" hosted review")):
        return False
    env_map = step.get("env")
    return isinstance(env_map, Mapping) and _HOSTED_BRIDGE_ENV_KEYS.issubset({k.strip().upper() for k in env_map if isinstance(k, str)})


def _tok_basename(tok: str) -> str:
    return tok.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()


def _is_direct_audit_cli(args: Sequence[str]) -> bool:
    if not args:
        return False
    sub = args[0].lower()
    return (len(args) >= 2 and args[1].lower() == "audit") if sub == "local-llm" else (sub in _DIRECT_AUDIT_SUBCOMMANDS)


def _decode_ansic_body(body: str) -> str:
    def _rep(m: re.Match[str]) -> str:
        if (s := m.group(1)) is not None:
            return _ANSIC_ESCAPES[s]
        if (o := m.group(5)) is not None:
            return chr(int(o, 8) & 0xFF)
        if (c := m.group(6)) is not None:
            return "\x7f" if c == "?" else chr(ord(c) & 0x1F)
        val = int(m.group(2) or m.group(3) or m.group(4), 16)
        return chr(val) if (val <= 0x10FFFF and not (0xD800 <= val <= 0xDFFF)) else m.group(0)
    return _ANSIC_ESC_RE.sub(_rep, body).split("\x00", 1)[0]


def _scan_segment(seg: str) -> list[tuple[str, str, int]]:
    tokens: list[tuple[str, str, int]] = []
    i, n = 0, len(seg)
    while i < n:
        while i < n and seg[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        if seg[i] in "<>" or (seg[i] == "&" and i + 1 < n and seg[i + 1] == ">"):
            op = next(o for o in _REDIR_OPS if seg.startswith(o, i))
            tokens.append((op, "op", start))
            i += len(op)
            continue
        buf: list[str] = []
        quoted = False
        while i < n and not seg[i].isspace():
            ch = seg[i]
            if ch in "<>" or (ch == "&" and i + 1 < n and seg[i + 1] == ">"):
                break
            if ch == "\\":
                if i + 1 >= n:
                    raise ValueError("trailing escape")
                quoted = True
                buf.append(seg[i + 1])
                i += 2
            elif ch == "$" and i + 1 < n and seg[i + 1] == "'":
                quoted, j = True, i + 2
                while j < n and seg[j] != "'":
                    j += 2 if (seg[j] == "\\" and j + 1 < n) else 1
                if j >= n:
                    raise ValueError("unclosed ANSI-C quote")
                buf.append(_decode_ansic_body(seg[i + 2 : j]))
                i = j + 1
            elif ch == "'":
                quoted = True
                end = seg.find("'", i + 1)
                if end < 0:
                    raise ValueError("unclosed single quote")
                buf.append(seg[i + 1 : end])
                i = end + 1
            elif ch == '"':
                quoted = True
                i += 1
                while i < n and seg[i] != '"':
                    if seg[i] == "\\" and i + 1 < n:
                        nxt = seg[i + 1]
                        buf.append(nxt if nxt in {'"', "\\", "$", "`", "\n"} else "\\" + nxt)
                        i += 2
                    else:
                        buf.append(seg[i])
                        i += 1
                if i >= n:
                    raise ValueError("unclosed double quote")
                i += 1
            else:
                buf.append(ch)
                i += 1
        word = "".join(buf)
        kind = "fd" if (not quoted and word.isascii() and word.isdigit() and i < n and seg[i] in "<>") else "word"
        tokens.append((word, kind, start))
    return tokens


def _parse_fd_num(tok: str | None) -> int | None:
    if tok and tok.isascii() and tok.isdigit() and len(tok) <= 9:
        return int(tok)
    return None


def _fd_path_num(target: str | None) -> int | None:
    if not target:
        return None
    if (std := {"/dev/stdin": 0, "/dev/stdout": 1, "/dev/stderr": 2}.get(target)) is not None:
        return std
    for prefix in ("/dev/fd/", "/proc/self/fd/"):
        if target.startswith(prefix):
            return _parse_fd_num(target[len(prefix) :])
    return None


def _is_legacy_cm_workflow_name(path: str) -> bool:
    name = Path(path).name.lower()
    if not name.endswith((".yml", ".yaml")):
        return False
    canonical = f"{name[:-5] if name.endswith('.yaml') else name[:-4]}.yml"
    return canonical in _LEGACY_MANAGED_WORKFLOW_NAMES
