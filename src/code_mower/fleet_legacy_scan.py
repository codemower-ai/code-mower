"""Legacy workflow metadata predicates and shell-parsing helpers for `doctor --fleet`."""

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


def _strip_redirections_and_fds(scanned: Sequence[tuple[str, str, int]]) -> tuple[list[str], dict[int, tuple[str, Any]]]:
    words: list[str] = []
    fd_map: dict[int, tuple[str, Any]] = {0: ("pipe", None), 1: ("stdout", None), 2: ("stderr", None)}
    i, n = 0, len(scanned)
    while i < n:
        tok, kind, _ = scanned[i]
        is_fd = kind == "fd" and i + 1 < n and scanned[i + 1][1] == "op"
        if is_fd or kind == "op":
            op_idx = i + 1 if is_fd else i
            op, _, op_pos = scanned[op_idx]
            target = scanned[op_idx + 1][0] if (op_idx + 1 < n and scanned[op_idx + 1][1] != "op") else None
            if op in {"&>", "&>>"} and not is_fd:
                dst = fd_map[src_fd] if ((src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}) else ("other", None)
                fd_map[1] = fd_map[2] = dst
            elif (fd := _parse_fd_num(tok) if is_fd else (0 if (op == "<<<" or op in _STDIN_OVERRIDE_OPS) else 1)) is not None:
                if op == "<<<":
                    fd_map[fd] = ("herestring", target)
                elif op in {"<<", "<<-"} and target is not None:
                    fd_map[fd] = ("heredoc", op_pos)
                elif op in {"<&", ">&"} and target is not None:
                    if (src_fd := _parse_fd_num(target)) is not None:
                        fd_map[fd] = fd_map.get(src_fd, ("other", None))
                    elif target.endswith("-") and (src_fd := _parse_fd_num(target[:-1])) is not None:
                        src_val = fd_map.get(src_fd, ("other", None))
                        if src_fd != fd:
                            fd_map[src_fd] = ("other", None)
                        fd_map[fd] = src_val
                    elif not is_fd and op == ">&" and target != "-":
                        dst = fd_map[src_fd] if ((src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}) else ("other", None)
                        fd_map[1] = fd_map[2] = dst
                    else:
                        fd_map[fd] = ("other", None)
                elif op in {"<", "<>"} and (src_fd := _fd_path_num(target)) is not None:
                    fd_map[fd] = fd_map.get(src_fd, ("other", None))
                elif op in {">", ">>"} and fd != 0 and (src_fd := _fd_path_num(target)) is not None and fd_map.get(src_fd) in {("stdout", None), ("stderr", None)}:
                    fd_map[fd] = fd_map[src_fd]
                else:
                    fd_map[fd] = ("other", None)
            i = op_idx + (2 if target is not None else 1)
        else:
            words.append(tok)
            i += 1
    return words, fd_map


def _parse_shell_opts_detail(toks: Sequence[str], idx: int) -> tuple[int, bool, bool, bool, bool, bool]:
    base, j, n = _tok_basename(toks[idx]), idx + 1, len(toks)
    saw_c = saw_s = noexec = non_exec = verbose = info_exit = False

    def _apply_named(name: str, enabling: bool) -> None:
        nonlocal noexec, verbose
        norm = name.lower().replace("_", "")
        if base == "zsh":
            norm = norm.replace("-", "")
            if norm == "exec": noexec = not enabling; return  # noqa: E701, E702
            if norm == "noverbose": verbose = not enabling; return  # noqa: E701, E702
        if norm == "noexec": noexec = enabling  # noqa: E701
        elif norm == "verbose": verbose = enabling  # noqa: E701

    while j < n and toks[j].startswith(("-", "+")):
        opt = toks[j]
        if opt in {"--", "-"}:
            return j + 1, saw_c, saw_s, noexec or non_exec, verbose, info_exit
        if opt.startswith("--"):
            if base in {"bash", "zsh"} and opt in {"--version", "--help"}:
                non_exec = info_exit = True
            elif base == "bash" and opt in {"--dump-strings", "--dump-po-strings"}:
                non_exec = True
            elif base == "zsh" or (base == "bash" and opt in {"--noexec", "--verbose"}):
                _apply_named(opt[2:], True)
            j += 2 if (base == "bash" and opt in {"--rcfile", "--init-file"}) else 1
            continue
        enabling, arg_pos = opt.startswith("-"), j + 1
        for k, c in enumerate(opt[1:]):
            if enabling and c == "c": saw_c = True  # noqa: E701
            elif enabling and c == "s": saw_s = True  # noqa: E701
            elif c == "n": noexec = enabling  # noqa: E701
            elif c == "v": verbose = enabling  # noqa: E701
            elif enabling and c == "D" and base == "bash": non_exec = True  # noqa: E701
            elif c == "o":
                if base == "zsh" and (rest := opt[k + 2 :]):
                    _apply_named(rest, enabling)
                    break
                if arg_pos < n:
                    _apply_named(toks[arg_pos], enabling)
                arg_pos += 1
            elif c == "O" and base == "bash":
                arg_pos += 1
        j = arg_pos
    return j, saw_c, saw_s, noexec or non_exec, verbose, info_exit


def _parse_shell_opts(toks: Sequence[str], idx: int) -> tuple[int, bool, bool, bool]:
    j, saw_c, saw_s, noexec, _, _ = _parse_shell_opts_detail(toks, idx)
    return j, saw_c, saw_s, noexec


def _skip_shell_prefixes(seg: Sequence[str], *, check_standalone: bool = False) -> tuple[int, bool]:
    idx, n = 0, len(seg)
    while idx < n:
        tok = seg[idx]
        if tok in _SHELL_LEAD_KEYWORDS: idx += 1; continue  # noqa: E701, E702
        if tok == "export": return (n, any(bool(_STANDALONE_ASSIGN_RE.match(t)) for t in seg[idx + 1 :])) if check_standalone else (idx, False)  # noqa: E701
        if _SHELL_ASSIGN_RE.match(tok):
            if check_standalone and _STANDALONE_ASSIGN_RE.match(tok): return idx, True  # noqa: E701
            idx += 1; continue  # noqa: E702
        base = _tok_basename(tok)
        if base == "env":
            idx += 1
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"-u", "-C"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            continue
        if base in {"timeout", "gtimeout"}:
            idx += 1
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"-k", "-s", "--kill-after", "--signal"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            idx += 1; continue  # noqa: E702
        if base in {"uv", "poetry"} and idx + 1 < n and seg[idx + 1] == "run":
            idx += 2
            while idx < n and seg[idx].startswith("-"):
                opt = seg[idx]; idx += 2 if opt in {"--project", "--directory", "--with", "--python", "--spec", "-p"} else 1  # noqa: E702
                if opt == "--": break  # noqa: E701
            continue
        break
    return idx, False


def _shell_input_fd(toks: Sequence[str]) -> int | None:
    idx, _ = _skip_shell_prefixes(toks)
    if idx >= len(toks) or _tok_basename(toks[idx]) not in {"sh", "bash", "zsh", "dash"}:
        return None
    j, saw_c, saw_s, noexec = _parse_shell_opts(toks, idx)
    if saw_c or noexec:
        return None
    if saw_s or j >= len(toks):
        return 0
    return _fd_path_num(toks[j])


def _pipe_propagated_sources(words: Sequence[str], fd_map: Mapping[int, tuple[str, Any]]) -> list[tuple[str, Any]]:
    idx, _ = _skip_shell_prefixes(words)
    stdout_to_pipe = fd_map.get(1) == ("stdout", None)
    stderr_to_pipe = fd_map.get(2) == ("stdout", None)
    if idx < len(words):
        base = _tok_basename(words[idx])
        if base in {"sh", "bash", "zsh", "dash"}:
            j, saw_c, saw_s, noexec, verbose, info_exit = _parse_shell_opts_detail(words, idx)
            if noexec:
                if verbose and not info_exit and not saw_c and stderr_to_pipe:
                    in_fd = 0 if (saw_s or j >= len(words)) else _fd_path_num(words[j])
                    return [src] if (in_fd is not None and (src := fd_map.get(in_fd)) is not None) else []
                return []
            return [fd_map[0]] if stdout_to_pipe else []
        if base == "tee":
            writes_pipe = stdout_to_pipe
            end_opts = False
            for w in words[idx + 1 :]:
                if not end_opts and w == "--":
                    end_opts = True
                elif not end_opts and w.startswith("-") and w != "-":
                    if w in {"--help", "--version"}:
                        return []
                elif (fd := _fd_path_num(w)) is not None and fd_map.get(fd) == ("stdout", None):
                    writes_pipe = True
            return [fd_map[0]] if writes_pipe else []
        if base == "cat":
            if not stdout_to_pipe:
                return []
            args: list[str] = []
            end_opts = False
            for w in words[idx + 1 :]:
                if not end_opts and w == "--":
                    end_opts = True
                elif not end_opts and w.startswith("-") and w != "-":
                    continue
                else:
                    args.append(w)
            if args:
                return [src for a in args if (fd := (0 if a == "-" else _fd_path_num(a))) is not None and (src := fd_map.get(fd)) is not None]
    return [fd_map[0]] if stdout_to_pipe else []


def _mask_gha_exprs(text: str) -> str:
    if "${{" not in text: return text  # noqa: E701
    out, i, n = [], 0, len(text)
    while i < n:
        if (pos := text.find("${{", i)) < 0: out.append(text[i:]); break  # noqa: E701, E702
        out.append(text[i:pos])
        j, in_sq = pos + 3, False
        while j < n:
            if in_sq:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'": j += 2; continue  # noqa: E701, E702
                    in_sq = False
            elif text[j] == "'": in_sq = True  # noqa: E701
            elif text[j] == "}" and j + 1 < n and text[j + 1] == "}": out.append("__GHA_EXPR__"); i = j + 2; break  # noqa: E701, E702
            j += 1
        else: out.append(text[pos:]); break  # noqa: E701, E702
    return "".join(out)


def _extract_unquoted_heredoc_cmdsubs(line: str) -> list[str]:
    if "$(" not in line and "`" not in line: return []  # noqa: E701
    out, i, n = [], 0, len(line)
    while i < n:
        if line[i] == "\\": i += 2; continue  # noqa: E701, E702
        if line[i] == "`":
            j = i + 1
            while j < n:
                if line[j] == "\\": j += 2; continue  # noqa: E701, E702
                if line[j] == "`": out.append(line[i + 1 : j]); i = j + 1; break  # noqa: E701, E702
                j += 1
            else: break  # noqa: E701
            continue
        if line[i] == "$" and i + 1 < n and line[i + 1] == "(":
            if i + 2 < n and line[i + 2] == "(": i += 3; continue  # noqa: E701, E702
            depth, in_sq, in_dq, esc, j = 1, False, False, False, i + 2
            while j < n and depth > 0:
                c = line[j]
                if esc: esc = False  # noqa: E701
                elif c == "\\" and not in_sq: esc = True  # noqa: E701
                elif c == "'" and not in_dq: in_sq = not in_sq  # noqa: E701
                elif c == '"' and not in_sq: in_dq = not in_dq  # noqa: E701
                elif not in_sq and not in_dq: depth += 1 if c == "(" else (-1 if c == ")" else 0)  # noqa: E701
                j += 1
            if depth != 0: break  # noqa: E701
            out.append(line[i + 2 : j - 1]); i = j; continue  # noqa: E702
        i += 1
    return out
