#!/bin/bash
set -euo pipefail

unset ELECTRON_RUN_AS_NODE PYTHONPATH PYTHONHOME

# Mirror upstream apps/desktop/electron/data-paths.mjs:resolveDesktopHermesHome()
# and hermes_cli/_startup_fast.py:normalize_hermes_home_env() (expanding ~ and
# $VARS before checking for an empty override, falling back to the account home
# when HOME is unset), preserving explicit profile-specific HERMES_HOME for
# Electron's credential filtering and CLI probes while keeping synthesized
# isolated homes out of Electron's environment.
mapfile -d '' -t home_fields < <(/usr/bin/python -I - <<'PY'
import os
import pwd
import sys

def _account_home() -> str:
    h = os.environ.get("HOME", "")
    if h:
        return h
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return os.path.expanduser("~")

home = _account_home()
raw_hh = os.environ.get("HERMES_HOME", "")
raw_ud = os.environ.get("HERMES_DESKTOP_USER_DATA_DIR", "")
raw_suf = os.environ.get("HERMES_DATA_DIR_SUFFIX", "")

def norm_lex(p: str) -> str:
    return os.path.normpath(os.path.abspath(p))

expanded_hh = ""
if raw_hh.strip():
    expanded_hh = os.path.expanduser(os.path.expandvars(raw_hh.strip())).strip()

export_home = "1"
launch_home = ""
is_profile_home = "0"
if expanded_hh:
    launch_home = norm_lex(expanded_hh)
    hermes_home = launch_home
    parent = os.path.dirname(hermes_home)
    if os.path.basename(parent).lower() == "profiles":
        hermes_home = os.path.dirname(parent) or "/"
        if hermes_home != launch_home:
            is_profile_home = "1"
elif raw_ud:
    hermes_home = os.path.join(norm_lex(raw_ud), "hermes-home")
    export_home = "0"
elif raw_suf:
    hermes_home = norm_lex(os.path.join(home, ".hermes" + raw_suf))
    export_home = "0"
else:
    hermes_home = norm_lex(os.path.join(home, ".hermes"))
    launch_home = hermes_home

sys.stdout.write(f"{hermes_home}\0{launch_home}\0{export_home}\0{is_profile_home}\0")
PY
)
hermes_home="${home_fields[0]}"
launch_home="${home_fields[1]}"
export_home="${home_fields[2]}"
is_profile_home="${home_fields[3]:-0}"
if [[ $export_home == 1 ]]; then
  export HERMES_HOME="$launch_home"
else
  unset HERMES_HOME
fi
runtime="$hermes_home/hermes-agent"
# Both app locations use namespaces, never a user-writable setuid helper.
if [[ -z ${HERMES_DESKTOP_CHECK_COMPAT_ROOT:-} && ${HERMES_DESKTOP_PREDICT_SELECTION:-} != 1 ]]; then
  if ! timeout 5 unshare --user --map-root-user true 2>/dev/null; then
    echo "Hermes Desktop requires working unprivileged user namespaces for its sandbox." >&2
    exit 1
  fi
fi
self_wrapper=$(realpath -- "$0" 2>/dev/null || printf '%s' "$0")

# Resolve native vs patched packaged app selection, bounded --version health,
# order-aware scoped AST gateway-ensure compatibility, live update markers/locks
# (rechecked before every subprocess attempt, retry, and execve), and optional
# runtime settings extraction in one isolated Python process so all subprocesses
# share process-group cleanup, selector-based output caps, and E2BIG fallback.
exec /usr/bin/python -I - "$runtime" "$hermes_home" "$launch_home" "$export_home" "$is_profile_home" "$self_wrapper" "$@" <<'PY'
import ast
import errno
import fcntl
import json
import math
import os
from pathlib import Path
import pwd
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time

rt_str, hermes_home, launch_home, export_home_flag, is_profile_flag, self_wrapper, *args = sys.argv[1:]
runtime = Path(rt_str)
export_home = export_home_flag == "1"
is_profile_home = is_profile_flag == "1"
PACKAGED_APP = "/opt/hermes-desktop/Hermes"
BUNDLE_SWAP_RELAUNCH_FLAG = "--hermes-bundle-swap-relaunched"
DEFERRED_WRAPPER_ENV = "HERMES_DESKTOP_DEFERRED_UPDATE_WRAPPER"
DEFERRED_ARGS_ENV = "HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON"
DEFERRED_ARGS_CHUNKS_ENV = "HERMES_DESKTOP_DEFERRED_CALLER_ARGS_CHUNKS"
DEFERRED_ARGS_CHUNK_PREFIX = "HERMES_DESKTOP_DEFERRED_CALLER_ARGS_JSON_"
DEFERRED_DROP_ENV = "HERMES_DESKTOP_DEFERRED_DROP_ENV"
DEFERRED_HANDOFF_RUN_ID_ENV = "HERMES_DESKTOP_DEFERRED_HANDOFF_RUN_ID"
DEFERRED_HANDOFF_STARTED_AT_ENV = "HERMES_DESKTOP_DEFERRED_HANDOFF_STARTED_AT"
DEFERRED_COUNT_ENV = "HERMES_DESKTOP_DEFERRED_RELAUNCH_COUNT"
OPEN_UPDATES_ON_LAUNCH_ENV = "HERMES_DESKTOP_OPEN_UPDATES_ON_LAUNCH"
CLI_CHECKOUT_ROOT_ENV = "HERMES_DESKTOP_CLI_CHECKOUT_ROOT"
PUBLISHED_CHECKOUT_ROOT_ENV = "HERMES_DESKTOP_PUBLISHED_CHECKOUT_ROOT"
COMPAT_WRAPPER_ENV = "HERMES_DESKTOP_COMPAT_WRAPPER"
CHECK_COMPAT_ROOT_ENV = "HERMES_DESKTOP_CHECK_COMPAT_ROOT"
PREDICT_SELECTION_ENV = "HERMES_DESKTOP_PREDICT_SELECTION"
MAX_DEFERRED_RELAUNCHES = 3
MAX_PROBE_BYTES = 1024 * 1024
MAX_ARG_BYTES = 131071
MAX_ENV_CHUNK_CHARS = 16000
MAX_TOTAL_FLAG_BYTES = 512 * 1024
_URI_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")

home_dir = os.environ.get("HOME", "")
if not home_dir:
    try:
        home_dir = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        home_dir = os.path.expanduser("~")

def _is_uri_token(token: str) -> bool:
    return bool(_URI_RE.match(token))

def _is_valid_ozone_value(token: str) -> bool:
    return bool(token.strip()) and "\0" not in token and not token.startswith("-") and not _is_uri_token(token)

def _args_need_patched_electron(argv: list[str]) -> bool:
    for i, arg in enumerate(argv):
        if not isinstance(arg, str):
            continue
        if arg == "--" or "\0" in arg:
            return True
        if len(os.fsencode(arg)) > MAX_ARG_BYTES:
            return True
        if arg in ("--ozone-platform-hint", "--ozone-platform"):
            if i + 1 >= len(argv) or not isinstance(argv[i + 1], str) or not _is_valid_ozone_value(argv[i + 1]):
                return True
            if arg == "--ozone-platform-hint":
                return True
            if len(os.fsencode(f"{arg}={argv[i + 1]}")) > MAX_ARG_BYTES:
                return True
    return False

def is_exec_file(path_str: str) -> bool:
    return bool(path_str) and os.path.isabs(path_str) and os.path.isfile(path_str) and os.access(path_str, os.X_OK)

def _discover_native_binary() -> str:
    # electron-builder names the app linux-unpacked on x86_64 and
    # linux-arm64-unpacked on aarch64; upstream main_desktop.py checks both
    # `Hermes` and lowercase `hermes` and opens the newest.
    best = ""
    best_mtime = -1.0
    for rel in (
        "apps/desktop/release/linux-unpacked/Hermes",
        "apps/desktop/release/linux-unpacked/hermes",
        "apps/desktop/release/linux-arm64-unpacked/Hermes",
        "apps/desktop/release/linux-arm64-unpacked/hermes",
    ):
        cand = str(runtime / rel)
        if not is_exec_file(cand):
            continue
        try:
            mtime = os.stat(cand).st_mtime
        except OSError:
            continue
        if not best or mtime > best_mtime:
            best = cand
            best_mtime = mtime
    return best

ignore_existing_env = os.environ.get("HERMES_DESKTOP_IGNORE_EXISTING") == "1"
override_root_raw = os.environ.get("HERMES_DESKTOP_HERMES_ROOT", "")
override_root_path = Path(override_root_raw) if override_root_raw.strip() else None
override_cli_raw = os.environ.get("HERMES_DESKTOP_HERMES", "")
has_cli_override = bool(override_cli_raw.strip())
has_explicit_override = (override_root_path is not None) or has_cli_override
hard_packaged_only = (not export_home) or ignore_existing_env or has_explicit_override
open_updates_on_launch = os.environ.get(OPEN_UPDATES_ON_LAUNCH_ENV) == "1"
prefer_patched_for_caller = is_profile_home or _args_need_patched_electron(args) or open_updates_on_launch or has_explicit_override
native_candidate = "" if hard_packaged_only else _discover_native_binary()
has_native = bool(native_candidate)

def _gitdir_update_lock_exists(cur: Path) -> bool:
    dot = cur / ".git"
    try:
        if dot.is_dir():
            return (dot / "hermes-update.lock").is_file()
        if dot.is_file():
            first = dot.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                gd = (cur / first[7:].strip()).resolve()
                if (gd / "hermes-update.lock").is_file():
                    return True
                commondir_f = gd / "commondir"
                if commondir_f.is_file():
                    common = commondir_f.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").splitlines()[0].strip()
                    if common and ((gd / common).resolve() / "hermes-update.lock").is_file():
                        return True
    except (OSError, IndexError, ValueError):
        pass
    return False

def _is_posix_shell_shebang(first_line: str) -> bool:
    if not first_line.startswith("#!"):
        return False
    tokens = first_line[2:].strip().split()
    if not tokens:
        return False
    interp = os.path.basename(tokens[0])
    if interp == "env":
        idx = 1
        while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            return False
        interp = os.path.basename(tokens[idx])
    return interp in ("sh", "bash", "dash", "ash", "ksh", "mksh", "zsh")

def _parse_shell_statements(body: str) -> list[tuple[list[tuple[str, bool, bool, bool, bool]], str, str, bool]] | None:
    statements: list[list] = []
    cur_stmt: list[tuple[str, bool, bool, bool, bool]] = []
    cur: list[str] = []
    has = False
    has_exp = False
    has_exp_before_eq = False
    has_cmd_sub = False
    in_sq = False
    in_dq = False

    def _mark_exp() -> None:
        nonlocal has_exp, has_exp_before_eq
        has_exp = True
        if "=" not in "".join(cur):
            has_exp_before_eq = True

    def _flush_word() -> None:
        nonlocal has, has_exp, has_exp_before_eq, has_cmd_sub
        if has:
            cur_stmt.append(("".join(cur), has_exp, has_exp_before_eq, has_cmd_sub, False))
            cur.clear()
            has = False
            has_exp = False
            has_exp_before_eq = False
            has_cmd_sub = False

    def _flush_stmt(next_sep: str) -> bool:
        _flush_word()
        if cur_stmt:
            statements.append([list(cur_stmt), prev_sep, next_sep, False])
            cur_stmt.clear()
            return True
        return False

    subst_depth = 0
    param_brace_depth = 0
    prev_sep = ""
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                cur.append(ch)
            i += 1
            continue
        if in_dq:
            if ch == '"':
                in_dq = False
                i += 1
            elif ch == "\\" and i + 1 < n:
                nxt = body[i + 1]
                if nxt == "\n":
                    i += 2
                elif nxt == "\r" and i + 2 < n and body[i + 2] == "\n":
                    i += 3
                elif nxt in '$`"\\':
                    cur.append(nxt)
                    i += 2
                else:
                    cur.append("\\")
                    i += 1
            else:
                if ch in "$`":
                    _mark_exp()
                    if ch == "`" or (ch == "$" and i + 1 < n and body[i + 1] == "("):
                        has_cmd_sub = True
                cur.append(ch)
                i += 1
            continue
        if ch == "#" and not has and subst_depth == 0 and param_brace_depth == 0:
            while i < n and body[i] != "\n":
                i += 1
            flushed = _flush_stmt("\n")
            if flushed or prev_sep not in ("&&", "||", "|"):
                prev_sep = "\n"
            continue
        if ch == "$" and i + 1 < n and body[i + 1] == "(":
            _mark_exp()
            has_cmd_sub = True
            subst_depth += 1
            cur.append("$(")
            has = True
            i += 2
            continue
        if subst_depth > 0:
            if ch == "(":
                subst_depth += 1
            elif ch == ")":
                subst_depth -= 1
            cur.append(ch)
            has = True
            i += 1
            continue
        if ch == "$" and i + 1 < n and body[i + 1] == "{":
            _mark_exp()
            param_brace_depth += 1
            cur.append("${")
            has = True
            i += 2
            continue
        if param_brace_depth > 0:
            if ch == "{":
                param_brace_depth += 1
            elif ch == "}":
                param_brace_depth -= 1
            elif ch in "$`":
                _mark_exp()
                if ch == "`" or (ch == "$" and i + 1 < n and body[i + 1] == "("):
                    has_cmd_sub = True
            cur.append(ch)
            has = True
            i += 1
            continue
        if ch in "\n;":
            sep = ";;" if (ch == ";" and i + 1 < n and body[i + 1] == ";") else ch
            i += 2 if sep == ";;" else 1
            flushed = _flush_stmt(sep)
            if sep != "\n" or flushed or prev_sep not in ("&&", "||", "|"):
                prev_sep = sep
            continue
        if ch == "&" and i + 1 < n and body[i + 1] == ">":
            _flush_word()
            op = "&>>" if (i + 2 < n and body[i + 2] == ">") else "&>"
            cur_stmt.append((op, False, False, False, True))
            i += len(op)
            continue
        if ch in "&|":
            sep = (ch + ch) if (i + 1 < n and body[i + 1] == ch) else ch
            i += len(sep)
            if not _flush_stmt(sep) and statements:
                last_w = statements[-1][0]
                if len(last_w) == 1 and not last_w[0][4] and last_w[0][0] in (")", "}"):
                    statements[-1][2] = sep
            prev_sep = sep
            continue
        if ch in "()":
            _flush_stmt(ch)
            statements.append([[(ch, False, False, False, False)], prev_sep, ch, False])
            prev_sep = ch
            i += 1
            continue
        if ch in "{}" and not has:
            _flush_stmt(ch)
            statements.append([[(ch, False, False, False, False)], prev_sep, ch, False])
            prev_sep = ch
            i += 1
            continue
        if ch in "<>":
            if has and not has_exp and not has_cmd_sub and "".join(cur).isdigit():
                cur.clear()
                has = False
            else:
                _flush_word()
            if ch == "<" and body[i:i + 3] in ("<<-", "<<<"):
                op = body[i:i + 3]
            elif body[i:i + 2] in ("<<", ">>", "<&", ">&", "<>", ">|"):
                op = body[i:i + 2]
            else:
                op = ch
            cur_stmt.append((op, False, False, False, True))
            i += len(op)
            continue
        if ch in " \t\r":
            _flush_word()
            i += 1
            continue
        if ch == "'":
            in_sq = True
            has = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            has = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = body[i + 1]
            if nxt == "\n":
                i += 2
            elif nxt == "\r" and i + 2 < n and body[i + 2] == "\n":
                i += 3
            else:
                cur.append(nxt)
                has = True
                i += 2
            continue
        if ch in "$`":
            _mark_exp()
            if ch == "`" or (ch == "$" and i + 1 < n and body[i + 1] == "("):
                has_cmd_sub = True
        cur.append(ch)
        has = True
        i += 1
    if in_sq or in_dq or subst_depth != 0 or param_brace_depth != 0:
        return None
    _flush_stmt("")
    grp_stack: list[tuple[str, int]] = []
    close_to_open: dict[int, int] = {}
    for gi, g_ent in enumerate(statements):
        ws = g_ent[0]
        if len(ws) == 1 and not ws[0][4]:
            gv = ws[0][0]
            if gv in ("(", "{"):
                grp_stack.append((gv, gi))
            elif gv == ")" and grp_stack and grp_stack[-1][0] == "(":
                close_to_open[gi] = grp_stack.pop()[1]
            elif gv == "}" and grp_stack and grp_stack[-1][0] == "{":
                close_to_open[gi] = grp_stack.pop()[1]
    def _is_redir_only(ws) -> bool:
        ri_chk = 0
        saw_rd = False
        while ri_chk < len(ws):
            if not ws[ri_chk][4]:
                return False
            saw_rd = True
            ri_chk += 1
            if ri_chk < len(ws) and not ws[ri_chk][4]:
                ri_chk += 1
        return saw_rd

    for gi, g_ent in enumerate(statements):
        if gi in close_to_open:
            oi = close_to_open[gi]
            tsep = g_ent[2]
            if tsep not in ("&", "|") and gi + 1 < len(statements) and _is_redir_only(statements[gi + 1][0]):
                tsep = statements[gi + 1][2]
            if tsep in ("&", "|") or statements[oi][1] == "|":
                statements[oi][3] = True
                statements[gi][3] = True
    for si in range(len(statements) - 1, -1, -1):
        if statements[si][2] == "&":
            statements[si][3] = True
        elif si + 1 < len(statements) and statements[si + 1][3] and (
            statements[si][2] in ("&&", "||", "|") or (si in close_to_open and _is_redir_only(statements[si + 1][0]))
        ):
            statements[si][3] = True
        if si in close_to_open and statements[si][3]:
            statements[close_to_open[si]][3] = True
    return [tuple(s) for s in statements]

def _inspect_shell_forwarder_targets_ex(cand: str, cwd: str | None = None) -> tuple[list[str], list[str], list[str], bool, bool]:
    # Recognize upstream-generated shell forwarders (`#!/bin/sh\nexec /B/.hermes/bin/hermes "$@"`)
    # including `env`, shell/Python interpreter forwarding, and direct non-exec forwarding without executing them.
    # Relative executables resolve ONLY against invocation `cwd` (never the script's directory).
    exec_targets: list[str] = []
    exec_binaries: list[str] = []
    direct_roots: list[str] = []
    uses_caller_relative_exec = False
    has_unresolved_exec = False
    visited: set[tuple[str, str, bool, bool, bool, bool, bool, str]] = set()
    queue: list[tuple[str, int, str | None, bool, bool, bool, bool, bool, str]] = [(cand, 0, cwd, False, False, False, False, False, "auto")]
    posix_shells = {"sh", "bash", "dash", "ash", "ksh", "mksh", "zsh"}
    safe_builtins = {
        "exit", ":", "true", "false", "return", "shift", "set", "echo", "printf",
        "test", "[", "[[", "read", "local", "typeset", "declare", "readonly",
        "umask", "trap", "wait", "break", "continue",
    }

    def _is_native_binary_hdr(buf: bytes) -> bool:
        return len(buf) >= 4 and buf[:4] in (
            b"\x7fELF",
            b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
            b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
        )

    def _direct_root_with_parent(cand_p: str) -> Path | None:
        try:
            parent_real = os.path.realpath(os.path.dirname(cand_p))
            parent_res = os.path.join(parent_real, os.path.basename(cand_p))
            pr = _direct_staged_root_from_path(parent_res) or _direct_checkout_root_from_root_executable(parent_res)
            if pr is not None:
                return pr
        except OSError:
            pass
        try:
            rp = os.path.realpath(cand_p)
            rr = _direct_staged_root_from_path(rp) or _direct_checkout_root_from_root_executable(rp)
            if rr is not None:
                return rr
        except OSError:
            pass
        return _direct_staged_root_from_path(cand_p) or _direct_checkout_root_from_root_executable(cand_p)

    def _is_python_interp(name: str) -> bool:
        return bool(re.match(r"^python(\d+(\.\d+)?)?$", name, re.IGNORECASE))

    def _join_raw(base: str | None, rel: str) -> str | None:
        if not base:
            return None
        return (base + rel) if base.endswith("/") else (base + "/" + rel)

    def _extract_sys_path(toks: list[tuple[str, bool, bool, bool]]) -> list[str]:
        found: list[str] = []
        for tok, _exp, _ebe, _cs in toks:
            for m in re.finditer(r"sys\.path\.insert\(\s*0\s*,\s*('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")\s*\)", tok):
                try:
                    extracted = ast.literal_eval(m.group(1))
                except (ValueError, SyntaxError):
                    extracted = None
                if isinstance(extracted, str) and os.path.isabs(extracted):
                    found.append(extracted)
        return found

    def _resolve_exec_path(raw_path: str, eff_cwd: str | None) -> tuple[str | None, bool]:
        if not raw_path:
            return None, True
        if os.path.isabs(raw_path):
            return raw_path, False
        if "/" in raw_path:
            return _join_raw(eff_cwd, raw_path), True
        return None, True

    def _resolve_script_path(raw_path: str, eff_cwd: str | None) -> tuple[str | None, bool]:
        if not raw_path:
            return None, True
        if os.path.isabs(raw_path):
            return raw_path, False
        return _join_raw(eff_cwd, raw_path), True

    def _analyze_exec_tokens(
        tokens: list[tuple[str, bool, bool, bool]],
        depth: int,
        eff_cwd: str | None,
        init_cwd_pinned: bool = False,
        init_path_mod: bool = False,
        init_pypath_mod: bool = False,
        init_pyhome_mod: bool = False,
        init_pyvenv_mod: bool = False,
        strip_exec_opts: bool = True,
    ) -> None:
        nonlocal uses_caller_relative_exec, has_unresolved_exec
        idx = 0
        custom_argv0: tuple[str, bool, bool] | None = None
        exec_login_argv0 = False
        active_cwd = eff_cwd
        cwd_pinned = init_cwd_pinned
        env_modified_path = init_path_mod
        env_modified_pypath = init_pypath_mod
        env_modified_pyhome = init_pyhome_mod
        env_modified_pyvenv = init_pyvenv_mod
        while strip_exec_opts and idx < len(tokens):
            tok, tok_exp, _tok_ebe, tok_cs = tokens[idx]
            if tok_exp or tok_cs:
                has_unresolved_exec = True
                return
            if tok == "--":
                idx += 1
                break
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                cl_ex = tok[1:]
                cons_ex = False
                bad_ex = False
                for ci_ex, ch_ex in enumerate(cl_ex):
                    if ch_ex == "c":
                        env_modified_path = True
                        env_modified_pypath = False
                        env_modified_pyhome = False
                        env_modified_pyvenv = False
                        continue
                    if ch_ex == "l":
                        exec_login_argv0 = True
                        continue
                    if ch_ex == "a":
                        if ci_ex + 1 < len(cl_ex):
                            custom_argv0 = (cl_ex[ci_ex + 1:], tok_exp, tok_cs)
                            break
                        if idx + 1 >= len(tokens) or tokens[idx + 1][3]:
                            bad_ex = True
                        else:
                            custom_argv0 = (tokens[idx + 1][0], tokens[idx + 1][1], tokens[idx + 1][3])
                            cons_ex = True
                        break
                    bad_ex = True
                    break
                if bad_ex:
                    has_unresolved_exec = True
                    return
                idx += 2 if cons_ex else 1
                continue
            if tok.startswith("-"):
                has_unresolved_exec = True
                return
            break

        while idx < len(tokens):
            cmd, cmd_exp, _cmd_ebe, cmd_cs = tokens[idx]
            if cmd_exp or cmd_cs or not cmd:
                has_unresolved_exec = True
                return
            if os.path.basename(cmd) != "env":
                break
            if env_modified_path and "/" not in cmd and "\\" not in cmd:
                has_unresolved_exec = True
            env_init_cwd = active_cwd
            env_init_pinned = cwd_pinned
            pending_chdir: tuple[str, bool] | None = None
            next_argv0: tuple[str, bool, bool] | None = None
            after_dash = False
            idx += 1
            while idx < len(tokens):
                arg, arg_exp, arg_ebe, arg_cs = tokens[idx]
                if arg_cs:
                    has_unresolved_exec = True
                    return
                if not after_dash:
                    if arg == "--":
                        after_dash = True
                        idx += 1
                        continue
                    if arg in ("-", "--ignore-environment", "--null"):
                        if arg != "--null":
                            env_modified_path = True
                            env_modified_pypath = False
                            env_modified_pyhome = False
                            env_modified_pyvenv = False
                        idx += 1
                        continue
                    if arg == "--unset":
                        if idx + 1 >= len(tokens):
                            has_unresolved_exec = True
                            return
                        uv, ue = tokens[idx + 1][0], tokens[idx + 1][1]
                        if uv == "PATH" or ue:
                            env_modified_path = True
                        elif uv == "PYTHONPATH":
                            env_modified_pypath = False
                        elif uv == "PYTHONHOME":
                            env_modified_pyhome = False
                        elif uv == "__PYVENV_LAUNCHER__":
                            env_modified_pyvenv = False
                        idx += 2
                        continue
                    if arg.startswith("--unset="):
                        uv = arg.split("=", 1)[1]
                        if uv == "PATH" or arg_exp:
                            env_modified_path = True
                        elif uv == "PYTHONPATH":
                            env_modified_pypath = False
                        elif uv == "PYTHONHOME":
                            env_modified_pyhome = False
                        elif uv == "__PYVENV_LAUNCHER__":
                            env_modified_pyvenv = False
                        idx += 1
                        continue
                    if arg == "--argv0":
                        if idx + 1 >= len(tokens):
                            has_unresolved_exec = True
                            return
                        next_argv0 = (tokens[idx + 1][0], tokens[idx + 1][1], tokens[idx + 1][3])
                        idx += 2
                        continue
                    if arg.startswith("--argv0="):
                        next_argv0 = (arg.split("=", 1)[1], arg_exp, arg_cs)
                        idx += 1
                        continue
                    if arg == "--chdir":
                        if idx + 1 >= len(tokens):
                            has_unresolved_exec = True
                            return
                        d_tok, d_exp, _d_ebe, d_cs = tokens[idx + 1]
                        pending_chdir = (d_tok, d_exp or d_cs)
                        idx += 2
                        continue
                    if arg.startswith("--chdir="):
                        pending_chdir = (arg.split("=", 1)[1], arg_exp)
                        idx += 1
                        continue
                    if arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
                        cl = arg[1:]
                        cons_next = False
                        bad_opt = False
                        for ci, ch in enumerate(cl):
                            if ch == "i":
                                env_modified_path = True
                                env_modified_pypath = False
                                env_modified_pyhome = False
                                env_modified_pyvenv = False
                                continue
                            if ch == "0":
                                continue
                            if ch == "a":
                                if ci + 1 < len(cl):
                                    next_argv0 = (cl[ci + 1:], arg_exp, arg_cs)
                                    break
                                if idx + 1 >= len(tokens):
                                    bad_opt = True
                                else:
                                    next_argv0 = (tokens[idx + 1][0], tokens[idx + 1][1], tokens[idx + 1][3])
                                    cons_next = True
                                break
                            if ch == "u":
                                if ci + 1 < len(cl):
                                    uv = cl[ci + 1:]
                                    if uv == "PATH" or arg_exp:
                                        env_modified_path = True
                                    elif uv == "PYTHONPATH":
                                        env_modified_pypath = False
                                    elif uv == "PYTHONHOME":
                                        env_modified_pyhome = False
                                    elif uv == "__PYVENV_LAUNCHER__":
                                        env_modified_pyvenv = False
                                elif idx + 1 >= len(tokens):
                                    bad_opt = True
                                else:
                                    uv, ue = tokens[idx + 1][0], tokens[idx + 1][1]
                                    if uv == "PATH" or ue:
                                        env_modified_path = True
                                    elif uv == "PYTHONPATH":
                                        env_modified_pypath = False
                                    elif uv == "PYTHONHOME":
                                        env_modified_pyhome = False
                                    elif uv == "__PYVENV_LAUNCHER__":
                                        env_modified_pyvenv = False
                                    cons_next = True
                                break
                            if ch == "C":
                                if ci + 1 < len(cl):
                                    pending_chdir = (cl[ci + 1:], arg_exp)
                                elif idx + 1 >= len(tokens):
                                    bad_opt = True
                                else:
                                    d_tok, d_exp, _d_ebe, d_cs = tokens[idx + 1]
                                    pending_chdir = (d_tok, d_exp or d_cs)
                                    cons_next = True
                                break
                            bad_opt = True
                            break
                        if bad_opt:
                            has_unresolved_exec = True
                            return
                        idx += 2 if cons_next else 1
                        continue
                    if arg.startswith("-"):
                        has_unresolved_exec = True
                        return
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", arg):
                    if arg_ebe:
                        env_modified_path = True
                        env_modified_pypath = True
                        env_modified_pyhome = True
                        env_modified_pyvenv = True
                    elif arg.startswith("PATH="):
                        env_modified_path = True
                    elif arg.startswith("PYTHONPATH="):
                        env_modified_pypath = True
                    elif arg.startswith("PYTHONHOME="):
                        env_modified_pyhome = True
                    elif arg.startswith("__PYVENV_LAUNCHER__="):
                        env_modified_pyvenv = True
                    idx += 1
                    continue
                break
            if pending_chdir is not None:
                dv, de = pending_chdir
                if de or not dv:
                    has_unresolved_exec = True
                    active_cwd = None
                    cwd_pinned = False
                elif os.path.isabs(dv):
                    active_cwd = dv
                    cwd_pinned = True
                else:
                    if not env_init_pinned:
                        uses_caller_relative_exec = True
                    active_cwd = _join_raw(env_init_cwd, dv)
                    cwd_pinned = env_init_pinned
            custom_argv0 = next_argv0
            exec_login_argv0 = False

        if idx >= len(tokens):
            has_unresolved_exec = True
            return
        tgt, tgt_exp, _tgt_ebe, tgt_cs = tokens[idx]
        rest = tokens[idx + 1:]
        if any(r[3] for r in rest):
            has_unresolved_exec = True
        embedded = _extract_sys_path(rest)
        direct_roots.extend(embedded)
        if not tgt or tgt_exp or tgt_cs:
            has_unresolved_exec = True
            return
        is_bare_cmd = "/" not in tgt and "\\" not in tgt
        if env_modified_path and is_bare_cmd:
            has_unresolved_exec = True
        base = os.path.basename(tgt)
        if custom_argv0 is not None:
            av0_v, av0_e, av0_cs = custom_argv0
            if av0_e or av0_cs or not av0_v:
                has_unresolved_exec = True
            else:
                if "/" in av0_v or "\\" in av0_v:
                    av0_abs, av0_rel = _resolve_exec_path(av0_v, active_cwd)
                    if av0_rel and not cwd_pinned:
                        uses_caller_relative_exec = True
                    if av0_abs and (_direct_root_with_parent(av0_abs) is not None or _is_python_interp(base)):
                        exec_targets.append(av0_abs)
                if _is_python_interp(base):
                    has_unresolved_exec = True
        if exec_login_argv0 and _is_python_interp(base):
            has_unresolved_exec = True
        if base in posix_shells:
            abs_sh, _ = _resolve_exec_path(tgt, active_cwd)
            if abs_sh:
                exec_binaries.append(abs_sh)
            elif is_bare_cmd:
                has_unresolved_exec = True
            if not os.path.isabs(tgt) and "/" in tgt and not cwd_pinned:
                uses_caller_relative_exec = True
            s_idx = 0
            saw_sh_c = False
            while s_idx < len(rest):
                st_tok = rest[s_idx][0]
                if st_tok == "--":
                    s_idx += 1
                    break
                if st_tok in ("-o", "+o"):
                    s_idx += 2
                    continue
                if re.match(r"^[-+][A-Za-z]+$", st_tok):
                    if st_tok.startswith("-") and "c" in st_tok:
                        saw_sh_c = True
                        s_idx += 1
                        break
                    s_idx += 1
                    continue
                break
            if saw_sh_c:
                if s_idx >= len(rest):
                    has_unresolved_exec = True
                    return
                inline_val, inline_exp, _inline_ebe, inline_cs = rest[s_idx]
                if inline_exp or inline_cs:
                    has_unresolved_exec = True
                    return
                _walk_sh_body(
                    inline_val,
                    depth + 1,
                    active_cwd,
                    cwd_pinned,
                    env_modified_path,
                    env_modified_pypath,
                    env_modified_pyhome,
                    env_modified_pyvenv,
                    strict_inline=True,
                )
                return
            if s_idx < len(rest):
                sc_tok, sc_exp, _sc_ebe, sc_cs = rest[s_idx]
                if sc_exp or sc_cs:
                    has_unresolved_exec = True
                    return
                abs_sc, rel_sc = _resolve_script_path(sc_tok, active_cwd)
                if rel_sc and not cwd_pinned:
                    uses_caller_relative_exec = True
                if abs_sc:
                    exec_targets.append(abs_sc)
                    exec_binaries.append(abs_sc)
                    queue.append((abs_sc, depth + 1, active_cwd, cwd_pinned, env_modified_path, env_modified_pypath, env_modified_pyhome, env_modified_pyvenv, "sh"))
            else:
                has_unresolved_exec = True
            return
        if _is_python_interp(base):
            if is_bare_cmd:
                has_unresolved_exec = True
            if not os.path.isabs(tgt) and "/" in tgt and not cwd_pinned:
                uses_caller_relative_exec = True
            p_idx = 0
            saw_code = False
            saw_mod = False
            py_safe_path = False
            py_ignore_env = False
            code_arg_bad = False
            mod_arg_bad = False
            while p_idx < len(rest):
                pt, pexp, _pebe, pcs = rest[p_idx]
                if pt == "--":
                    p_idx += 1
                    break
                if pt == "-" or not pt.startswith("-"):
                    break
                if pt == "--check-hash-based-pycs":
                    p_idx += 2
                    continue
                if pt.startswith("--"):
                    p_idx += 1
                    continue
                cluster = pt[1:]
                stop_opts = False
                consume_next = False
                for ci, ch in enumerate(cluster):
                    if ch == "c":
                        saw_code = True
                        if ci + 1 < len(cluster):
                            code_arg_bad = pexp or pcs
                        else:
                            code_arg_bad = (p_idx + 1 >= len(rest)) or rest[p_idx + 1][1] or rest[p_idx + 1][3]
                        stop_opts = True
                        break
                    if ch == "m":
                        saw_mod = True
                        if ci + 1 < len(cluster):
                            mod_arg_bad = pexp or pcs
                        else:
                            mod_arg_bad = (p_idx + 1 >= len(rest)) or rest[p_idx + 1][1] or rest[p_idx + 1][3]
                        stop_opts = True
                        break
                    if ch in ("W", "X"):
                        if ci + 1 >= len(cluster):
                            consume_next = True
                        break
                    if ch == "I":
                        py_safe_path = True
                        py_ignore_env = True
                    elif ch == "E":
                        py_ignore_env = True
                    elif ch == "P":
                        py_safe_path = True
                if stop_opts:
                    break
                p_idx += 2 if consume_next else 1
            if ((env_modified_pypath or env_modified_pyhome) and not py_ignore_env) or env_modified_pyvenv:
                has_unresolved_exec = True
            if saw_code:
                if code_arg_bad:
                    has_unresolved_exec = True
                abs_py, rel_py = _resolve_exec_path(tgt, active_cwd)
                if rel_py and not cwd_pinned and "/" in tgt:
                    uses_caller_relative_exec = True
                if abs_py:
                    exec_binaries.append(abs_py)
                    if _direct_root_with_parent(abs_py) is not None:
                        exec_targets.append(abs_py)
                if not py_safe_path:
                    if not cwd_pinned:
                        uses_caller_relative_exec = True
                    if active_cwd:
                        try:
                            canon_cwd = os.path.realpath(active_cwd)
                        except OSError:
                            canon_cwd = os.path.abspath(active_cwd)
                        interp_root = None
                        if abs_py:
                            interp_p = _direct_root_with_parent(abs_py)
                            interp_root = str(interp_p) if interp_p is not None else None
                        cwd_path = Path(canon_cwd)
                        cwd_looks_checkout = (
                            _has_checkout_main_py(cwd_path)
                            or (cwd_path / ".hermes-update.lock").is_file()
                            or _gitdir_update_lock_exists(cwd_path)
                        )
                        if cwd_looks_checkout or (cwd_pinned and canon_cwd != interp_root):
                            direct_roots.append(canon_cwd)
                return
            if saw_mod:
                if mod_arg_bad:
                    has_unresolved_exec = True
                abs_py, rel_py = _resolve_exec_path(tgt, active_cwd)
                if rel_py and not cwd_pinned and "/" in tgt:
                    uses_caller_relative_exec = True
                if abs_py:
                    exec_targets.append(abs_py)
                    exec_binaries.append(abs_py)
                if not py_safe_path:
                    if not cwd_pinned:
                        uses_caller_relative_exec = True
                    if active_cwd:
                        try:
                            canon_cwd = os.path.realpath(active_cwd)
                        except OSError:
                            canon_cwd = os.path.abspath(active_cwd)
                        interp_root = None
                        if abs_py:
                            interp_p = _direct_root_with_parent(abs_py)
                            interp_root = str(interp_p) if interp_p is not None else None
                        cwd_path = Path(canon_cwd)
                        cwd_looks_checkout = (
                            _has_checkout_main_py(cwd_path)
                            or (cwd_path / ".hermes-update.lock").is_file()
                            or _gitdir_update_lock_exists(cwd_path)
                        )
                        if cwd_looks_checkout or (cwd_pinned and canon_cwd != interp_root):
                            direct_roots.append(canon_cwd)
                return
            if p_idx < len(rest):
                py_sc, py_exp, _py_ebe, py_cs = rest[p_idx]
                if not py_exp and not py_cs and py_sc != "-":
                    abs_sc, rel_sc = _resolve_script_path(py_sc, active_cwd)
                    if rel_sc and not cwd_pinned:
                        uses_caller_relative_exec = True
                    if abs_sc:
                        exec_targets.append(abs_sc)
                        exec_binaries.append(abs_sc)
                        queue.append((abs_sc, depth + 1, active_cwd, cwd_pinned, env_modified_path, False if py_ignore_env else env_modified_pypath, False if py_ignore_env else env_modified_pyhome, env_modified_pyvenv, "py"))
                else:
                    has_unresolved_exec = True
                abs_py, rel_py = _resolve_exec_path(tgt, active_cwd)
                if rel_py and not cwd_pinned and "/" in tgt:
                    uses_caller_relative_exec = True
                if abs_py:
                    exec_binaries.append(abs_py)
                    if _direct_root_with_parent(abs_py) is not None:
                        exec_targets.append(abs_py)
            else:
                abs_py, _ = _resolve_exec_path(tgt, active_cwd)
                if abs_py:
                    exec_binaries.append(abs_py)
                    if _direct_root_with_parent(abs_py) is not None:
                        exec_targets.append(abs_py)
                has_unresolved_exec = True
            return
        abs_tgt, rel_tgt = _resolve_exec_path(tgt, active_cwd)
        if rel_tgt and not cwd_pinned and "/" in tgt:
            uses_caller_relative_exec = True
        if abs_tgt:
            exec_targets.append(abs_tgt)
            exec_binaries.append(abs_tgt)
            queue.append((abs_tgt, depth + 1, active_cwd, cwd_pinned, env_modified_path, env_modified_pypath, env_modified_pyhome, env_modified_pyvenv, "auto"))
        else:
            has_unresolved_exec = True

    def _walk_sh_body(
        body_text: str,
        depth: int,
        init_cwd: str | None,
        init_cwd_pinned: bool,
        init_path_mod: bool,
        init_pypath_mod: bool,
        init_pyhome_mod: bool,
        init_pyvenv_mod: bool,
        strict_inline: bool = False,
    ) -> None:
        nonlocal uses_caller_relative_exec, has_unresolved_exec
        parsed_stmts = _parse_shell_statements(body_text)
        if parsed_stmts is None:
            has_unresolved_exec = True
            return
        body_cwd = init_cwd
        body_cwd_pinned = init_cwd_pinned
        body_path_mod = init_path_mod
        body_pypath_mod = init_pypath_mod
        body_pyhome_mod = init_pyhome_mod
        body_pyvenv_mod = init_pyvenv_mod
        body_ro_pypath = False
        body_ro_pyhome = False
        body_ro_pyvenv = False
        body_ro_any = False
        branch_depth = 0
        frame_stack: list[tuple] = []
        saw_inline_exec = False
        for raw_stmt, prev_sep, next_sep, in_bg in parsed_stmts:
            if len(raw_stmt) == 1 and not raw_stmt[0][1] and not raw_stmt[0][3] and not raw_stmt[0][4]:
                if raw_stmt[0][0] == "(":
                    frame_stack.append(("sub", body_cwd, body_cwd_pinned, body_path_mod, body_pypath_mod, body_pyhome_mod, body_pyvenv_mod, body_ro_pypath, body_ro_pyhome, body_ro_pyvenv, body_ro_any))
                    continue
                if raw_stmt[0][0] == ")":
                    if frame_stack and frame_stack[-1][0] == "sub":
                        _, body_cwd, body_cwd_pinned, body_path_mod, body_pypath_mod, body_pyhome_mod, body_pyvenv_mod, body_ro_pypath, body_ro_pyhome, body_ro_pyvenv, body_ro_any = frame_stack.pop()
                    continue
                if raw_stmt[0][0] == "{":
                    if in_bg or prev_sep == "|":
                        frame_stack.append(("sub", body_cwd, body_cwd_pinned, body_path_mod, body_pypath_mod, body_pyhome_mod, body_pyvenv_mod, body_ro_pypath, body_ro_pyhome, body_ro_pyvenv, body_ro_any))
                    else:
                        frame_stack.append(("brace",))
                    continue
                if raw_stmt[0][0] == "}":
                    if frame_stack:
                        if frame_stack[-1][0] == "sub":
                            _, body_cwd, body_cwd_pinned, body_path_mod, body_pypath_mod, body_pyhome_mod, body_pyvenv_mod, body_ro_pypath, body_ro_pyhome, body_ro_pyvenv, body_ro_any = frame_stack.pop()
                        elif frame_stack[-1][0] == "brace":
                            frame_stack.pop()
                    continue
            stmt: list[tuple[str, bool, bool, bool]] = []
            ri_s = 0
            while ri_s < len(raw_stmt):
                rv, rexp, rebe, rcs, is_rd = raw_stmt[ri_s]
                if is_rd:
                    if rv in ("<<", "<<-"):
                        has_unresolved_exec = True
                    ri_s += 1
                    if ri_s < len(raw_stmt) and not raw_stmt[ri_s][4]:
                        if raw_stmt[ri_s][3]:
                            has_unresolved_exec = True
                        ri_s += 1
                    continue
                stmt.append((rv, rexp, rebe, rcs))
                ri_s += 1
            if not stmt:
                continue
            while stmt:
                kw = stmt[0][0]
                if kw in ("if", "while", "until"):
                    branch_depth += 1
                    if strict_inline:
                        has_unresolved_exec = True
                    stmt = stmt[1:]
                    continue
                if kw in ("then", "else", "elif", "do", "!"):
                    stmt = stmt[1:]
                    continue
                break
            if not stmt:
                continue
            head_tok = stmt[0][0]
            if head_tok == "for":
                branch_depth += 1
                if strict_inline:
                    has_unresolved_exec = True
                continue
            if head_tok == "case":
                branch_depth += 1
                frame_stack.append(("case",))
                if strict_inline:
                    has_unresolved_exec = True
                continue
            if head_tok in ("fi", "done"):
                branch_depth = max(0, branch_depth - 1)
                continue
            if head_tok == "esac":
                branch_depth = max(0, branch_depth - 1)
                if frame_stack and frame_stack[-1][0] == "case":
                    frame_stack.pop()
                continue
            asg_i = 0
            stmt_path_mod = False
            stmt_pypath_mod = False
            stmt_pyhome_mod = False
            stmt_pyvenv_mod = False
            while asg_i < len(stmt) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", stmt[asg_i][0]):
                av, _ae, aebe, acs = stmt[asg_i]
                if acs:
                    has_unresolved_exec = True
                base_v = av.split("=", 1)[0].rstrip("+")
                if aebe:
                    stmt_path_mod = True
                    stmt_pypath_mod = True
                    stmt_pyhome_mod = True
                    stmt_pyvenv_mod = True
                elif base_v == "PATH":
                    stmt_path_mod = True
                elif base_v == "PYTHONPATH":
                    stmt_pypath_mod = True
                elif base_v == "PYTHONHOME":
                    stmt_pyhome_mod = True
                elif base_v == "__PYVENV_LAUNCHER__":
                    stmt_pyvenv_mod = True
                asg_i += 1
            is_pipe_or_bg = prev_sep == "|" or next_sep in ("|", "&") or in_bg
            is_cond = (branch_depth > 0) or (prev_sep in ("&&", "||")) or is_pipe_or_bg
            if asg_i == len(stmt):
                first_tok, first_exp, _first_ebe, first_cs = stmt[0]
                if len(stmt) == 1 and first_tok.startswith("_omarchy_hermes_root=") and not first_exp and not first_cs:
                    val = first_tok.split("=", 1)[1]
                    if val and os.path.isabs(val):
                        direct_roots.append(val)
                if not is_pipe_or_bg:
                    if stmt_path_mod:
                        body_path_mod = True
                    if stmt_pypath_mod:
                        body_pypath_mod = True
                    if stmt_pyhome_mod:
                        body_pyhome_mod = True
                    if stmt_pyvenv_mod:
                        body_pyvenv_mod = True
                if strict_inline and any(te or tcs for _, te, _, tcs in stmt):
                    has_unresolved_exec = True
                continue
            cmd_stmt = stmt[asg_i:]
            first_tok, first_exp, _first_ebe, first_cs = cmd_stmt[0]
            if first_tok in ("export", "declare", "typeset", "local", "readonly"):
                if any(t[3] for t in cmd_stmt):
                    has_unresolved_exec = True
                if not is_pipe_or_bg:
                    is_ro_cmd = first_tok == "readonly"
                    if first_tok in ("declare", "typeset", "local"):
                        for ov, oe, _oebe, ocs in cmd_stmt[1:]:
                            if ov == "--":
                                break
                            if ("=" not in ov and (oe or ocs)) or (ov.startswith("-") and "r" in ov[1:]):
                                is_ro_cmd = True
                    past_dd = False
                    for av, _ae, aebe, acs in cmd_stmt[1:]:
                        if not past_dd and av == "--":
                            past_dd = True
                            continue
                        if not past_dd and (av.startswith("-") or av.startswith("+")):
                            continue
                        vname = av.split("=", 1)[0].rstrip("+")
                        dyn = aebe or acs
                        if dyn or vname == "PATH":
                            body_path_mod = True
                        if dyn or vname == "PYTHONPATH":
                            body_pypath_mod = True
                        if dyn or vname == "PYTHONHOME":
                            body_pyhome_mod = True
                        if dyn or vname == "__PYVENV_LAUNCHER__":
                            body_pyvenv_mod = True
                        if is_ro_cmd:
                            if dyn:
                                body_ro_any = True
                            elif vname == "PYTHONPATH":
                                body_ro_pypath = True
                            elif vname == "PYTHONHOME":
                                body_ro_pyhome = True
                            elif vname == "__PYVENV_LAUNCHER__":
                                body_ro_pyvenv = True
                if strict_inline:
                    has_unresolved_exec = True
                continue
            if first_tok == "unset":
                if not is_pipe_or_bg:
                    unset_fn = False
                    unset_bad_opt = False
                    ui = 1
                    while ui < len(cmd_stmt):
                        uv_tok, uv_exp, _uv_ebe, uv_cs = cmd_stmt[ui]
                        if uv_exp or uv_cs:
                            unset_bad_opt = True
                            break
                        if uv_tok == "--":
                            ui += 1
                            break
                        if uv_tok.startswith("-") and len(uv_tok) > 1:
                            for ch_u in uv_tok[1:]:
                                if ch_u == "f":
                                    unset_fn = True
                                elif ch_u != "v":
                                    unset_bad_opt = True
                            ui += 1
                            continue
                        break
                    if not unset_fn:
                        for av, ae, _aebe, acs in cmd_stmt[ui:]:
                            if ae or acs or av == "PATH":
                                body_path_mod = True
                            elif not unset_bad_opt and not is_cond:
                                if av == "PYTHONPATH" and not body_ro_any and not body_ro_pypath:
                                    body_pypath_mod = False
                                elif av == "PYTHONHOME" and not body_ro_any and not body_ro_pyhome:
                                    body_pyhome_mod = False
                                elif av == "__PYVENV_LAUNCHER__" and not body_ro_any and not body_ro_pyvenv:
                                    body_pyvenv_mod = False
                if strict_inline:
                    has_unresolved_exec = True
                continue
            if first_tok == "cd":
                if is_pipe_or_bg:
                    if prev_sep == "|":
                        body_cwd_pinned = False
                    if strict_inline:
                        has_unresolved_exec = True
                    continue
                if is_cond or len(cmd_stmt) < 2:
                    body_cwd_pinned = False
                    if len(cmd_stmt) >= 2:
                        cond_v, cond_e, _cond_ebe, cond_cs = cmd_stmt[1]
                        if not cond_e and not cond_cs and cond_v and not cond_v.startswith("-"):
                            cond_p = cond_v if os.path.isabs(cond_v) else _join_raw(body_cwd, cond_v)
                            if cond_p:
                                try:
                                    canon_cond = os.path.realpath(cond_p)
                                except OSError:
                                    canon_cond = os.path.abspath(cond_p)
                                cp = Path(canon_cond)
                                if _has_checkout_main_py(cp) or (cp / ".hermes-update.lock").is_file() or _gitdir_update_lock_exists(cp):
                                    direct_roots.append(canon_cond)
                    if strict_inline:
                        has_unresolved_exec = True
                    continue
                cd_v, cd_e, _cd_ebe, cd_cs = cmd_stmt[1]
                if cd_e or cd_cs or not cd_v or cd_v.startswith("-"):
                    has_unresolved_exec = True
                    body_cwd = None
                    body_cwd_pinned = False
                elif os.path.isabs(cd_v):
                    log_c = os.path.normpath(cd_v)
                    try:
                        phys_r = os.path.realpath(cd_v)
                    except OSError:
                        phys_r = os.path.abspath(cd_v)
                    try:
                        log_r = os.path.realpath(log_c)
                    except OSError:
                        log_r = os.path.abspath(log_c)
                    if phys_r != log_r:
                        uses_caller_relative_exec = True
                        has_unresolved_exec = True
                        body_cwd_pinned = False
                        for lr in (phys_r, log_r):
                            if lr:
                                lp = Path(lr)
                                if _has_checkout_main_py(lp) or (lp / ".hermes-update.lock").is_file() or _gitdir_update_lock_exists(lp):
                                    direct_roots.append(lr)
                    else:
                        body_cwd_pinned = True
                    body_cwd = log_c
                else:
                    if not body_cwd_pinned:
                        uses_caller_relative_exec = True
                    if cd_v not in (".", "..") and not cd_v.startswith(("./", "../")):
                        # POSIX/Bash `cd` searches CDPATH for unanchored relative operands.
                        uses_caller_relative_exec = True
                        has_unresolved_exec = True
                        body_cwd_pinned = False
                    if body_cwd:
                        phys_c = _join_raw(body_cwd, cd_v)
                        log_c = os.path.normpath(os.path.join(body_cwd, cd_v))
                        try:
                            phys_r = os.path.realpath(phys_c) if phys_c else ""
                        except OSError:
                            phys_r = os.path.abspath(phys_c) if phys_c else ""
                        try:
                            log_r = os.path.realpath(log_c)
                        except OSError:
                            log_r = os.path.abspath(log_c)
                        if phys_r != log_r:
                            uses_caller_relative_exec = True
                            has_unresolved_exec = True
                            body_cwd_pinned = False
                            for lr in (phys_r, log_r):
                                if lr:
                                    lp = Path(lr)
                                    if _has_checkout_main_py(lp) or (lp / ".hermes-update.lock").is_file() or _gitdir_update_lock_exists(lp):
                                        direct_roots.append(lr)
                        body_cwd = phys_c
                    else:
                        body_cwd = None
                continue
            if first_tok in ("pushd", "popd"):
                if not is_pipe_or_bg:
                    uses_caller_relative_exec = True
                    has_unresolved_exec = True
                    body_cwd = None
                    body_cwd_pinned = False
                elif strict_inline:
                    has_unresolved_exec = True
                continue
            if first_tok == "exec":
                saw_inline_exec = True
                if len(cmd_stmt) < 2:
                    if strict_inline:
                        has_unresolved_exec = True
                    continue
                _analyze_exec_tokens(
                    cmd_stmt[1:],
                    depth,
                    body_cwd,
                    body_cwd_pinned,
                    body_path_mod or stmt_path_mod,
                    body_pypath_mod or stmt_pypath_mod,
                    body_pyhome_mod or stmt_pyhome_mod,
                    body_pyvenv_mod or stmt_pyvenv_mod,
                    strip_exec_opts=True,
                )
                continue
            if first_exp or first_cs or first_tok in ("eval", ".", "source", "command", "builtin"):
                has_unresolved_exec = True
                continue
            fbase = os.path.basename(first_tok)
            if (
                "/" in first_tok
                or "\\" in first_tok
                or fbase == "env"
                or fbase in posix_shells
                or _is_python_interp(fbase)
                or fbase == "hermes"
                or fbase.startswith("hermes-")
            ):
                if strict_inline:
                    has_unresolved_exec = True
                _analyze_exec_tokens(
                    cmd_stmt,
                    depth,
                    body_cwd,
                    body_cwd_pinned,
                    body_path_mod or stmt_path_mod,
                    body_pypath_mod or stmt_pypath_mod,
                    body_pyhome_mod or stmt_pyhome_mod,
                    body_pyvenv_mod or stmt_pyvenv_mod,
                    strip_exec_opts=False,
                )
                continue
            if first_tok in safe_builtins and not any(t[3] for t in cmd_stmt):
                if strict_inline and first_tok not in ("exit", ":", "true"):
                    has_unresolved_exec = True
                continue
            if strict_inline or body_path_mod or stmt_path_mod or any(t[3] for t in cmd_stmt) or any(t[0] in ("$@", "$*") for t in cmd_stmt[1:]):
                has_unresolved_exec = True
        if strict_inline and not saw_inline_exec:
            has_unresolved_exec = True

    while queue:
        fpath, depth, cur_cwd, cur_cwd_pinned, cur_path_mod, cur_pypath_mod, cur_pyhome_mod, cur_pyvenv_mod, cur_mode = queue.pop(0)
        if depth > 4:
            has_unresolved_exec = True
            continue
        try:
            resolved = os.path.realpath(fpath)
        except OSError:
            resolved = os.path.abspath(fpath)
        visit_key = (resolved, cur_cwd or "", cur_cwd_pinned, cur_path_mod, cur_pypath_mod, cur_pyhome_mod, cur_pyvenv_mod, cur_mode)
        if visit_key in visited:
            continue
        visited.add(visit_key)
        large_file = False
        try:
            st = os.stat(resolved)
            if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
                continue
            if st.st_size > 32768:
                large_file = True
                with open(resolved, "rb") as _fh:
                    raw = _fh.read(512)
            else:
                raw = Path(resolved).read_bytes()
        except OSError:
            continue
        if _is_native_binary_hdr(raw):
            if cur_mode == "sh":
                has_unresolved_exec = True
            continue
        has_shebang = raw.startswith(b"#!")
        if cur_mode == "py":
            continue
        if not has_shebang:
            if b"\x00" in raw:
                if cur_mode == "sh":
                    has_unresolved_exec = True
                continue
            if large_file:
                has_unresolved_exec = True
                continue
            _walk_sh_body(
                raw.decode("utf-8", errors="ignore"),
                depth,
                cur_cwd,
                cur_cwd_pinned,
                cur_path_mod,
                cur_pypath_mod,
                cur_pyhome_mod,
                cur_pyvenv_mod,
            )
            continue
        first_line_bytes = raw.split(b"\n", 1)[0]
        if b"\x00" in first_line_bytes or (not large_file and b"\x00" in raw):
            continue
        text = raw.decode("utf-8", errors="ignore")
        first_line = text.split("\n", 1)[0].rstrip("\r")
        sb_toks = first_line[2:].strip().split()
        sb_interp: str | None = None
        sb_args: list[str] = []
        sb_mod_path = False
        sb_mod_pypath = False
        sb_mod_pyhome = False
        sb_mod_pyvenv = False
        sb_split = False
        if sb_toks:
            if os.path.basename(sb_toks[0]) == "env":
                si = 1
                sb_after_dash = False
                while si < len(sb_toks):
                    st_arg = sb_toks[si]
                    if not sb_after_dash:
                        if st_arg == "--":
                            sb_after_dash = True
                            si += 1
                            continue
                        if st_arg == "-S" or st_arg.startswith("-S") or st_arg == "--split-string" or st_arg.startswith("--split-string="):
                            sb_split = True
                            si += 1
                            continue
                        if st_arg in ("-", "-i", "--ignore-environment"):
                            sb_mod_path = True
                            si += 1
                            continue
                        if st_arg in ("-u", "--unset"):
                            if si + 1 < len(sb_toks) and sb_toks[si + 1] == "PATH":
                                sb_mod_path = True
                            si += 2
                            continue
                        if st_arg.startswith("--unset="):
                            if st_arg.split("=", 1)[1] == "PATH":
                                sb_mod_path = True
                            si += 1
                            continue
                        if st_arg in ("-C", "--chdir", "-a", "--argv0"):
                            si += 2
                            continue
                        if st_arg.startswith("-") and not st_arg.startswith("--") and len(st_arg) > 1:
                            cl_sb = st_arg[1:]
                            cons_sb = False
                            for ci_sb, ch_sb in enumerate(cl_sb):
                                if ch_sb == "i":
                                    sb_mod_path = True
                                elif ch_sb == "S":
                                    sb_split = True
                                    break
                                elif ch_sb == "u":
                                    uv_sb = cl_sb[ci_sb + 1:] if ci_sb + 1 < len(cl_sb) else (sb_toks[si + 1] if si + 1 < len(sb_toks) else "")
                                    if ci_sb + 1 >= len(cl_sb):
                                        cons_sb = True
                                    if uv_sb == "PATH":
                                        sb_mod_path = True
                                    break
                                elif ch_sb in ("C", "a"):
                                    if ci_sb + 1 >= len(cl_sb):
                                        cons_sb = True
                                    break
                            si += 2 if cons_sb else 1
                            continue
                        if st_arg.startswith("-"):
                            si += 1
                            continue
                    if "=" in st_arg:
                        if st_arg.startswith("PATH="):
                            sb_mod_path = True
                        elif st_arg.startswith("PYTHONPATH="):
                            sb_mod_pypath = True
                        elif st_arg.startswith("PYTHONHOME="):
                            sb_mod_pyhome = True
                        elif st_arg.startswith("__PYVENV_LAUNCHER__="):
                            sb_mod_pyvenv = True
                        si += 1
                        continue
                    break
                sb_interp = sb_toks[si] if si < len(sb_toks) else None
                sb_args = sb_toks[si + 1:] if si + 1 < len(sb_toks) else []
            else:
                sb_interp = sb_toks[0]
                sb_args = sb_toks[1:]
        if sb_split or ((cur_path_mod or sb_mod_path) and (not sb_interp or not os.path.isabs(sb_interp))):
            has_unresolved_exec = True
        is_shell_sb = sb_interp is not None and os.path.basename(sb_interp) in posix_shells
        if not is_shell_sb and cur_mode != "sh":
            if sb_interp:
                if _is_python_interp(os.path.basename(sb_interp)):
                    sb_py_ignore_env = False
                    sb_skip_next = False
                    for sa in sb_args:
                        if sb_skip_next:
                            sb_skip_next = False
                            continue
                        if sa == "--" or not sa.startswith("-") or sa == "-":
                            break
                        if sa == "--check-hash-based-pycs":
                            sb_skip_next = True
                            continue
                        if sa.startswith("--"):
                            continue
                        cl_sa = sa[1:]
                        stop_sa = False
                        for ci_sa, ch_sa in enumerate(cl_sa):
                            if ch_sa in ("I", "E"):
                                sb_py_ignore_env = True
                            elif ch_sa in ("W", "X"):
                                if ci_sa + 1 >= len(cl_sa):
                                    sb_skip_next = True
                                break
                            elif ch_sa in ("c", "m"):
                                stop_sa = True
                                break
                        if stop_sa:
                            break
                    if ((cur_pypath_mod or sb_mod_pypath or cur_pyhome_mod or sb_mod_pyhome) and not sb_py_ignore_env) or cur_pyvenv_mod or sb_mod_pyvenv:
                        has_unresolved_exec = True
                if os.path.isabs(sb_interp):
                    exec_binaries.append(sb_interp)
                    if _direct_root_with_parent(sb_interp) is not None:
                        exec_targets.append(sb_interp)
                elif "/" in sb_interp:
                    uses_caller_relative_exec = True
                    has_unresolved_exec = True
                elif not (cur_path_mod or sb_mod_path):
                    resolved_sb = None
                    rel_path_ent = False
                    for p_ent in os.environ.get("PATH", "").split(os.pathsep):
                        if not p_ent or not os.path.isabs(p_ent):
                            rel_path_ent = True
                            break
                        cand_sb = os.path.join(p_ent, sb_interp)
                        if os.path.isfile(cand_sb) and os.access(cand_sb, os.X_OK):
                            resolved_sb = cand_sb
                            break
                    if resolved_sb:
                        exec_binaries.append(resolved_sb)
                        if _direct_root_with_parent(resolved_sb) is not None:
                            exec_targets.append(resolved_sb)
                    else:
                        if rel_path_ent:
                            uses_caller_relative_exec = True
                        has_unresolved_exec = True
            continue
        if large_file:
            has_unresolved_exec = True
            continue
        body = text.split("\n", 1)[1] if "\n" in text else ""
        _walk_sh_body(
            body,
            depth,
            cur_cwd,
            cur_cwd_pinned,
            cur_path_mod or sb_mod_path,
            cur_pypath_mod or sb_mod_pypath,
            cur_pyhome_mod or sb_mod_pyhome,
            cur_pyvenv_mod or sb_mod_pyvenv,
        )
    return exec_targets, exec_binaries, direct_roots, uses_caller_relative_exec, has_unresolved_exec

def _inspect_shell_forwarder_targets(cand: str, cwd: str | None = None) -> tuple[list[str], list[str]]:
    exec_targets, _exec_binaries, direct_roots, _uses_rel, _unres = _inspect_shell_forwarder_targets_ex(cand, cwd=cwd)
    return exec_targets, direct_roots

def _is_hermes_home_dir(dir_path: Path) -> bool:
    candidates: set[str] = set()
    for raw_h in (hermes_home, launch_home, os.path.join(home_dir, ".hermes") if home_dir else ""):
        if not raw_h:
            continue
        candidates.add(os.path.abspath(raw_h))
        try:
            candidates.add(os.path.realpath(raw_h))
        except OSError:
            pass
    abs_d = os.path.abspath(str(dir_path))
    if abs_d in candidates:
        return True
    try:
        real_d = os.path.realpath(str(dir_path))
        if real_d in candidates:
            return True
    except OSError:
        real_d = abs_d
    return os.path.exists(os.path.join(real_d, "hermes-agent"))

def _is_regular_main_py(root_path: Path) -> bool:
    try:
        st = os.lstat(root_path / "hermes_cli/main.py")
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return False

def _has_checkout_main_py(root_path: Path) -> bool:
    mp = root_path / "hermes_cli/main.py"
    try:
        return mp.exists() or mp.is_symlink()
    except OSError:
        return False

def _direct_checkout_root_from_root_executable(candidate: str) -> Path | None:
    cur = Path(candidate).parent
    if str(cur) == candidate:
        return None
    probe_dirs = [cur.parent, cur] if cur.name == "hermes_cli" else [cur]
    for pdir in probe_dirs:
        if str(pdir) == candidate:
            continue
        try:
            if _has_checkout_main_py(pdir) or (pdir / ".hermes-update.lock").is_file() or _gitdir_update_lock_exists(pdir):
                try:
                    return Path(os.path.realpath(pdir))
                except OSError:
                    return pdir
        except OSError:
            pass
    return None

def _direct_staged_root_from_path(candidate: str) -> Path | None:
    p = Path(candidate)
    bin_dir = p.parent
    parent_dir = bin_dir.parent
    if bin_dir.name.lower() in ("bin", "scripts") and parent_dir.name in (".hermes", "venv", ".venv"):
        if parent_dir.name == ".hermes" and _is_hermes_home_dir(parent_dir):
            return None
        root_cand = parent_dir.parent
        if root_cand != parent_dir:
            try:
                return Path(os.path.realpath(root_cand))
            except OSError:
                return root_cand
    return None

def _direct_staged_checkout_roots(cand: str, cwd: str | None = None) -> list[Path]:
    if not cand or "\0" in cand:
        return []
    exec_targets, direct_roots = _inspect_shell_forwarder_targets(cand, cwd=cwd)
    out: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | None) -> None:
        if p is None:
            return
        try:
            canon = Path(os.path.realpath(p))
        except OSError:
            canon = p
        key = str(canon)
        if key not in seen:
            seen.add(key)
            out.append(canon)

    for dr in direct_roots:
        _add(Path(dr))
    for t in exec_targets:
        try:
            parent_real = os.path.realpath(os.path.dirname(t))
            parent_res = os.path.join(parent_real, os.path.basename(t))
            _add(_direct_staged_root_from_path(parent_res) or _direct_checkout_root_from_root_executable(parent_res))
        except OSError:
            pass
        try:
            rt_t = os.path.realpath(t)
            _add(_direct_staged_root_from_path(rt_t) or _direct_checkout_root_from_root_executable(rt_t))
        except OSError:
            pass
        _add(_direct_staged_root_from_path(t) or _direct_checkout_root_from_root_executable(t))
    try:
        rc = os.path.realpath(cand)
        _add(_direct_staged_root_from_path(rc) or _direct_checkout_root_from_root_executable(rc))
    except OSError:
        pass
    lex = os.path.abspath(cand)
    _add(_direct_staged_root_from_path(lex) or _direct_checkout_root_from_root_executable(lex))
    return out

def _direct_staged_checkout_root(cand: str, cwd: str | None = None) -> Path | None:
    roots = _direct_staged_checkout_roots(cand, cwd=cwd)
    return roots[0] if len(roots) == 1 else None

def _single_file_fingerprint(target: str) -> str | None:
    try:
        lst = os.lstat(target)
        parts = [f"l:{lst.st_dev}:{lst.st_ino}:{lst.st_size}:{lst.st_mtime_ns}:{lst.st_ctime_ns}"]
        if stat.S_ISLNK(lst.st_mode):
            try:
                parts.append(f"t:{os.readlink(target)}")
            except OSError:
                pass
        st = os.stat(target)
        parts.append(f"s:{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}")
        try:
            parts.append(f"r:{os.path.realpath(target)}")
        except OSError:
            pass
        if stat.S_ISREG(st.st_mode) and st.st_size <= 65536:
            try:
                import hashlib
                parts.append(f"h:{hashlib.sha256(Path(target).read_bytes()).hexdigest()}")
            except OSError:
                pass
        return "|".join(parts)
    except OSError:
        return None

def _launcher_fingerprint(cand: str, cwd: str | None = None) -> str | None:
    outer = _single_file_fingerprint(cand)
    if outer is None:
        return None
    parts = [outer]
    exec_targets, exec_binaries, direct_roots, _uses_rel, _unres = _inspect_shell_forwarder_targets_ex(cand, cwd=cwd)
    seen_bins: set[str] = set()
    for tgt in (*exec_targets, *exec_binaries):
        if tgt in seen_bins:
            continue
        seen_bins.add(tgt)
        parts.append(f"x:{tgt}=>{_single_file_fingerprint(tgt) or 'missing'}")
    for dr in direct_roots:
        try:
            parts.append(f"d:{dr}=>{os.path.realpath(dr)}")
        except OSError:
            parts.append(f"d:{dr}=>{os.path.abspath(dr)}")
    return "||".join(parts)

def _derive_checkout_roots_from_launcher(cand: str, cwd: str | None = None) -> list[Path]:
    if not cand or "\0" in cand:
        return []
    exec_targets, direct_roots = _inspect_shell_forwarder_targets(cand, cwd=cwd)

    # Prioritize upstream forwarder targets and resolved physical targets over
    # lexical paths so an unrelated dotfiles `.git` above ~/.local/bin/hermes
    # never hides the real checkout.
    roots_to_walk: list[Path] = []
    def _add_start(p: str) -> None:
        try:
            r = Path(os.path.realpath(p))
            if r not in roots_to_walk:
                roots_to_walk.append(r)
        except OSError:
            pass
        try:
            abs_p = os.path.abspath(p)
            parent_r = os.path.realpath(os.path.dirname(abs_p))
            pr = Path(os.path.join(parent_r, os.path.basename(abs_p)))
            if pr not in roots_to_walk:
                roots_to_walk.append(pr)
        except OSError:
            pass
        lex = Path(os.path.abspath(p))
        if lex not in roots_to_walk:
            roots_to_walk.append(lex)

    for t in exec_targets:
        _add_start(t)
    _add_start(cand)

    hermes_roots: list[Path] = []
    git_roots: list[Path] = []
    seen_hermes: set[str] = set()
    seen_git: set[str] = set()

    def _add(dst: list[Path], seen: set[str], p: Path) -> None:
        try:
            canon = Path(os.path.realpath(p))
        except OSError:
            canon = p
        key = str(canon)
        if key not in seen:
            seen.add(key)
            dst.append(canon)

    for dr in direct_roots:
        _add(hermes_roots, seen_hermes, Path(dr))

    for start in roots_to_walk:
        direct = _direct_staged_root_from_path(str(start))
        if direct is not None:
            _add(hermes_roots, seen_hermes, direct)
        cur = start.parent
        for _ in range(6):
            try:
                if _has_checkout_main_py(cur) or (cur / ".hermes-update.lock").is_file() or _gitdir_update_lock_exists(cur):
                    _add(hermes_roots, seen_hermes, cur)
                    break
                if (cur / ".git").exists():
                    _add(git_roots, seen_git, cur)
            except OSError:
                pass
            if cur.parent == cur:
                break
            cur = cur.parent
    return hermes_roots if hermes_roots else git_roots

def _derive_checkout_root_from_launcher(cand: str, cwd: str | None = None) -> Path | None:
    roots = _derive_checkout_roots_from_launcher(cand, cwd=cwd)
    return roots[0] if roots else None

def _cli_override_checkout_roots() -> list[Path]:
    if not has_cli_override or "\0" in override_cli_raw:
        return []
    cand = override_cli_raw if "/" in override_cli_raw else (shutil.which(override_cli_raw) or "")
    if not cand:
        return []
    return _derive_checkout_roots_from_launcher(cand, cwd=os.getcwd())

def _cli_override_checkout_root() -> Path | None:
    if not has_cli_override or "\0" in override_cli_raw:
        return None
    cand = override_cli_raw if "/" in override_cli_raw else (shutil.which(override_cli_raw) or "")
    if not cand:
        return None
    _et, _eb, _dr, uses_rel, has_unres = _inspect_shell_forwarder_targets_ex(cand, cwd=os.getcwd())
    if uses_rel or has_unres:
        return None
    roots = _derive_checkout_roots_from_launcher(cand, cwd=os.getcwd())
    return roots[0] if len(roots) == 1 else None

_JS_WS = " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
raw_timeout = os.environ.get("HERMES_PROBE_TIMEOUT_MS", "").lstrip(_JS_WS)
m_timeout = re.match(r"^([+-]?)([0-9]+)", raw_timeout)
ms = 15000.0
if m_timeout:
    sign, digits = m_timeout.group(1), m_timeout.group(2).lstrip("0") or "0"
    try:
        parsed = float(sign + digits)
    except (ValueError, OverflowError):
        parsed = float("nan")
    if math.isfinite(parsed) and parsed > 0:
        ms = parsed
probe_timeout = min(ms, 120000.0) / 1000.0

probe_cwd = rt_str if runtime.is_dir() else None
base_env = {**os.environ, "HERMES_HOME": launch_home or hermes_home}
base_env.pop("HERMES_INSTALL_ROOT", None)
pm_env = {**os.environ, "HERMES_HOME": hermes_home}
pm_env.pop("HERMES_INSTALL_ROOT", None)

def _read_boot_time():
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("btime "):
                return int(line.split()[1], 10)
    except (OSError, ValueError, IndexError):
        return None
    return None

def _proc_alive_and_ct(pid: int, btime):
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False, None
    rparen = raw.rfind(")")
    if rparen == -1:
        return False, None
    fields = raw[rparen + 2:].split()
    if len(fields) <= 19 or fields[0] in ("Z", "X", "x"):
        return False, None
    if btime is None:
        return True, None
    try:
        clk = os.sysconf("SC_CLK_TCK")
        if clk <= 0:
            return True, None
        return True, btime + int(fields[19], 10) / float(clk)
    except (OSError, ValueError):
        return True, None

def _parse_bounded_uint(text: str, max_val: int, max_digits: int):
    if not re.fullmatch(r"[0-9]+", text):
        return None
    stripped = text.lstrip("0") or "0"
    if len(stripped) > max_digits:
        return None
    val = int(stripped, 10)
    return val if val <= max_val else None

_RUN_ID_RE = re.compile(r"^run:([A-Za-z0-9._-]{1,128})$")

def _judge_update_marker_detail(raw: str, *, own_pids, is_alive_fn, create_time_fn, now_s: float):
    if raw.startswith("\ufeff"):
        raw = raw[1:]
    lines = [(line[:-1] if line.endswith("\r") else line).strip(" \t") for line in raw.split("\n")]
    if len(lines) < 2:
        return False, None, None
    pid = _parse_bounded_uint(lines[0], 0xFFFFFFFF, 10)
    started_at = _parse_bounded_uint(lines[1], 18446744073709551615, 20)
    if pid is None or started_at is None:
        return False, None, None
    ct = None
    if len(lines) > 2:
        m_ct = re.fullmatch(r"ct:([0-9]+(?:\.[0-9]+)?)", lines[2])
        if m_ct:
            ct = float(m_ct.group(1))
    delegate = None
    run_id = None
    for line in lines[3:]:
        if delegate is None:
            m_del = re.fullmatch(r"delegate:([0-9]+) ct:([0-9]+(?:\.[0-9]+)?)", line)
            if m_del:
                dpid = _parse_bounded_uint(m_del.group(1), 0xFFFFFFFF, 10)
                if dpid is not None:
                    delegate = (dpid, float(m_del.group(2)))
                    continue
        if run_id is None:
            m_run = _RUN_ID_RE.fullmatch(line)
            if m_run:
                run_id = m_run.group(1)
    identities = [(pid, ct)] + ([delegate] if delegate is not None else [])
    for cand_pid, cand_ct in identities:
        if cand_pid == 0 or cand_pid in own_pids:
            continue
        if not is_alive_fn(cand_pid):
            continue
        actual_ct = None if cand_ct is None else create_time_fn(cand_pid)
        if cand_ct is None or actual_ct is None:
            if now_s - started_at <= 1200:
                return True, run_id, started_at
        elif math.isfinite(cand_ct) and abs(cand_ct - actual_ct) <= 2.0:
            return True, run_id, started_at
    return False, None, None

def judge_update_marker_text(raw: str, *, own_pids, is_alive_fn, create_time_fn, now_s: float) -> bool:
    return _judge_update_marker_detail(
        raw,
        own_pids=own_pids,
        is_alive_fn=is_alive_fn,
        create_time_fn=create_time_fn,
        now_s=now_s,
    )[0]

def _checkout_lock_path(rt_path: Path):
    dot = rt_path / ".git"
    plain = rt_path / ".hermes-update.lock"
    gitdir = dot
    try:
        st = dot.stat()
    except (FileNotFoundError, NotADirectoryError):
        return plain
    except OSError:
        return None
    if stat.S_ISREG(st.st_mode):
        try:
            first = dot.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").split("\n", 1)[0].rstrip("\r").strip(" \t")
        except OSError:
            return None
        if not first.startswith("gitdir:"):
            return plain
        named = first[7:].strip(" \t")
        if "\0" in named:
            return None
        try:
            gitdir = (rt_path / named).resolve() if named else rt_path
        except (OSError, ValueError):
            return None
    elif not stat.S_ISDIR(st.st_mode):
        return plain
    commondir = gitdir / "commondir"
    try:
        cst = commondir.stat()
    except (FileNotFoundError, NotADirectoryError):
        cst = None
    except OSError:
        return None
    if cst is not None and stat.S_ISREG(cst.st_mode):
        try:
            common = commondir.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").split("\n", 1)[0].rstrip("\r").strip(" \t")
            if "\0" in common:
                return None
            if common:
                gitdir = (gitdir / common).resolve()
        except (OSError, ValueError):
            return None
    return gitdir / "hermes-update.lock"

def _checkout_lock_held(rt_path: Path) -> bool:
    try:
        rt_st = rt_path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if not stat.S_ISDIR(rt_st.st_mode):
        return False
    lock_path = _checkout_lock_path(rt_path)
    if lock_path is None:
        return True
    fd = -1
    try:
        try:
            fd = os.open(str(lock_path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return True
            if exc.errno in (errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL):
                return False
            return True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

observed_handoff_identity = None
published_install_root: Path | None = None

def has_live_update_marker(hermes_home_path: Path) -> bool:
    global observed_handoff_identity
    marker_live = False
    marker = hermes_home_path / ".hermes-update-in-progress"
    if not marker.is_symlink() and marker.is_file():
        now_s = time.time()
        raw_bytes = None
        st = None
        fd = -1
        try:
            fd = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_size <= 16384:
                chunks = []
                total = 0
                while total <= 16384:
                    chunk = os.read(fd, 16385 - total)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total <= 16384:
                    raw_bytes = b"".join(chunks)
        except OSError:
            raw_bytes = None
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if raw_bytes == b"" and st is not None:
            marker_live = (now_s - st.st_mtime) < 5.0
        elif raw_bytes is not None:
            raw = raw_bytes.decode("utf-8", errors="replace")
            # Bash replaced itself via exec, so os.getpid() is this wrapper and
            # os.getppid() belongs to the caller (which may be a live updater).
            own_pids = {os.getpid()}
            btime = _read_boot_time()
            cache = {}
            def _lookup(p: int):
                if p not in cache:
                    cache[p] = _proc_alive_and_ct(p, btime)
                return cache[p]
            marker_live, run_id, started_at = _judge_update_marker_detail(
                raw,
                own_pids=own_pids,
                is_alive_fn=lambda p: _lookup(p)[0],
                create_time_fn=lambda p: _lookup(p)[1],
                now_s=now_s,
            )
            if marker_live:
                # Replace the observed handoff identity tuple atomically so an
                # inherited run_id from an earlier relaunch is never mixed with
                # a newer marker's started_at.
                observed_handoff_identity = (run_id, started_at)
    if marker_live:
        return True
    if _checkout_lock_held(runtime):
        return True
    if override_root_path is not None and _checkout_lock_held(override_root_path):
        return True
    for cli_override_root in _cli_override_checkout_roots():
        if _checkout_lock_held(cli_override_root):
            return True
    if published_install_root is not None and _checkout_lock_held(published_install_root):
        return True
    for _pr in active_probe_roots:
        if _checkout_lock_held(_pr):
            return True
    return False

def _pgroup_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

def _kill_process_group(proc: subprocess.Popen, capture_stdout: bool) -> None:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.02)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is not None and not _pgroup_alive(pgid):
            break
        time.sleep(0.02)
    if proc.poll() is None or _pgroup_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    if capture_stdout and proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass
    try:
        proc.wait(timeout=0.5)
    except (OSError, subprocess.TimeoutExpired):
        pass

def _read_bounded_stdout(proc: subprocess.Popen, deadline: float):
    fd = proc.stdout.fileno()
    chunks = []
    total = 0
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            rc = proc.poll()
            if rc == -signal.SIGTERM:
                return "sigterm", ""
            if rc is not None and rc != 0:
                return "fail", ""
            rem = deadline - time.monotonic()
            if rem <= 0:
                return "timeout", ""
            events = sel.select(timeout=min(rem, 0.1))
            if not events:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_PROBE_BYTES:
                return "overflow", ""
            chunks.append(chunk)
            rc = proc.poll()
            if rc == -signal.SIGTERM:
                return "sigterm", ""
            if rc is not None and rc != 0:
                return "fail", ""
    rem = deadline - time.monotonic()
    if rem <= 0:
        return "timeout", ""
    try:
        proc.wait(timeout=rem)
    except subprocess.TimeoutExpired:
        return "timeout", ""
    return "done", b"".join(chunks).decode("utf-8", errors="replace")

hermes_home_path = Path(hermes_home)
_active_probe_proc: subprocess.Popen | None = None

def _handle_wrapper_sigterm(_signum, _frame):
    proc = _active_probe_proc
    if proc is not None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    os._exit(128 + signal.SIGTERM)

signal.signal(signal.SIGTERM, _handle_wrapper_sigterm)

def run_bounded(cmd, *, env=base_env, retries=0, capture_stdout=True, treat_sigterm_as_timeout=False, cwd=probe_cwd, check_live_update=True, launcher_path=None, expected_fp=None, launcher_cwd=None):
    global _active_probe_proc
    fp_cwd = launcher_cwd if launcher_cwd is not None else (str(cwd) if cwd is not None else None)
    initial_fp = expected_fp if expected_fp is not None else (_launcher_fingerprint(launcher_path, cwd=fp_cwd) if (check_live_update and launcher_path) else None)
    def _launcher_changed_or_locked() -> bool:
        if not launcher_path:
            return False
        if _register_and_check_launcher_targets(launcher_path, cwd=fp_cwd) is not None:
            return True
        if initial_fp is not None and _launcher_fingerprint(launcher_path, cwd=fp_cwd) != initial_fp:
            return True
        return False

    for attempt in range(retries + 1):
        if check_live_update and not ignore_existing_env:
            if has_live_update_marker(hermes_home_path):
                return "live_update", ""
            if _launcher_changed_or_locked():
                return "live_update", ""
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            return "fail", ""
        _active_probe_proc = proc
        try:
            deadline = time.monotonic() + probe_timeout
            if capture_stdout:
                try:
                    read_st, out = _read_bounded_stdout(proc, deadline)
                except Exception:
                    _kill_process_group(proc, True)
                    return "fail", ""
                if read_st == "overflow":
                    _kill_process_group(proc, True)
                    return "overflow", ""
                if read_st == "fail":
                    _kill_process_group(proc, True)
                    if check_live_update and not ignore_existing_env and (_launcher_changed_or_locked() or has_live_update_marker(hermes_home_path)):
                        return "live_update", ""
                    return "fail", ""
                if read_st == "sigterm":
                    _kill_process_group(proc, True)
                    if check_live_update and not ignore_existing_env and (_launcher_changed_or_locked() or has_live_update_marker(hermes_home_path)):
                        return "live_update", ""
                    if treat_sigterm_as_timeout:
                        if attempt < retries:
                            continue
                        return "timeout", ""
                    return "fail", ""
                if read_st == "timeout":
                    _kill_process_group(proc, True)
                    if attempt < retries:
                        continue
                    return "timeout", ""
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            else:
                try:
                    proc.wait(timeout=probe_timeout)
                    out = ""
                except subprocess.TimeoutExpired:
                    _kill_process_group(proc, False)
                    if attempt < retries:
                        continue
                    return "timeout", ""
            if proc.returncode == -signal.SIGTERM:
                # Always reap remaining process-group descendants after a self-SIGTERM,
                # independent of retry policy.
                if _pgroup_alive(proc.pid):
                    _kill_process_group(proc, False)
                if check_live_update and not ignore_existing_env and (_launcher_changed_or_locked() or has_live_update_marker(hermes_home_path)):
                    return "live_update", ""
                if treat_sigterm_as_timeout:
                    if attempt < retries:
                        continue
                    return "timeout", ""
                return "fail", ""
            if proc.returncode != 0 and _pgroup_alive(proc.pid):
                _kill_process_group(proc, False)
            if check_live_update and not ignore_existing_env:
                if _launcher_changed_or_locked():
                    return "live_update", ""
                if has_live_update_marker(hermes_home_path):
                    return "live_update", ""
            return ("ok", out) if proc.returncode == 0 else ("fail", "")
        finally:
            if _active_probe_proc is proc:
                _active_probe_proc = None
    return "timeout", ""

def _const_truthiness(node: ast.AST) -> bool | None:
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _const_truthiness(node.operand)
        return (not inner) if inner is not None else None
    if isinstance(node, ast.BoolOp):
        vals = [_const_truthiness(v) for v in node.values]
        if isinstance(node.op, ast.And):
            if any(v is False for v in vals):
                return False
            if all(v is True for v in vals):
                return True
            return None
        if isinstance(node.op, ast.Or):
            if any(v is True for v in vals):
                return True
            if all(v is False for v in vals):
                return False
            return None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if not node.elts:
            return False
        if not any(isinstance(e, ast.Starred) for e in node.elts):
            return True
    if isinstance(node, ast.Dict):
        if not node.keys:
            return False
        if all(k is not None for k in node.keys):
            return True
    return None

def _block_may_break(stmts) -> bool:
    for s in stmts:
        if isinstance(s, ast.Break):
            return True
        if isinstance(s, ast.If):
            truth = _const_truthiness(s.test)
            if truth is True:
                if _block_may_break(s.body):
                    return True
            elif truth is False:
                if _block_may_break(s.orelse):
                    return True
            else:
                if _block_may_break(s.body) or _block_may_break(s.orelse):
                    return True
        elif isinstance(s, (ast.For, ast.AsyncFor)):
            if _block_may_break(s.orelse):
                return True
        elif isinstance(s, ast.While):
            truth = _const_truthiness(s.test)
            if truth is not True and _block_may_break(s.orelse):
                return True
        elif isinstance(s, (ast.With, ast.AsyncWith)):
            if _block_may_break(s.body):
                return True
        elif isinstance(s, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            if (
                _block_may_break(s.body)
                or any(_block_may_break(h.body) for h in s.handlers)
                or _block_may_break(s.orelse)
                or _block_may_break(s.finalbody)
            ):
                return True
        elif isinstance(s, ast.Match):
            if any(_block_may_break(getattr(c, "body", ())) for c in getattr(s, "cases", ())):
                return True
        if _stmt_always_terminates(s, allow_raise=True, allow_loop_ctrl=True):
            break
    return False

def _expr_may_raise(node: ast.AST | None) -> bool:
    if node is None or isinstance(node, ast.Constant):
        return False
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_expr_may_raise(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return any(_expr_may_raise(k) or _expr_may_raise(v) for k, v in zip(node.keys, node.values))
    return True

def _stmt_may_raise(stmt: ast.AST) -> bool:
    if isinstance(stmt, ast.Pass):
        return False
    if isinstance(stmt, ast.Return):
        return _expr_may_raise(stmt.value)
    if isinstance(stmt, (ast.Break, ast.Continue)):
        return False
    return True

def _block_always_terminates(
    stmts,
    allow_raise: bool = True,
    allow_loop_ctrl: bool = True,
    suppress_exc: bool = False,
) -> bool:
    for s in stmts:
        if _stmt_always_terminates(s, allow_raise, allow_loop_ctrl, suppress_exc):
            return True
        if suppress_exc and _stmt_may_raise(s):
            return False
    return False

def _stmt_always_terminates(
    stmt: ast.AST,
    allow_raise: bool = True,
    allow_loop_ctrl: bool = True,
    suppress_exc: bool = False,
) -> bool:
    if isinstance(stmt, ast.Return):
        return not (suppress_exc and _expr_may_raise(stmt.value))
    if isinstance(stmt, (ast.Break, ast.Continue)):
        return allow_loop_ctrl
    if isinstance(stmt, ast.Raise):
        return allow_raise and not suppress_exc
    if isinstance(stmt, ast.If):
        if suppress_exc and _expr_may_raise(stmt.test):
            return False
        truth = _const_truthiness(stmt.test)
        if truth is True:
            return _block_always_terminates(stmt.body, allow_raise, allow_loop_ctrl, suppress_exc)
        if truth is False:
            return _block_always_terminates(stmt.orelse, allow_raise, allow_loop_ctrl, suppress_exc)
        return (
            bool(stmt.body)
            and bool(stmt.orelse)
            and _block_always_terminates(stmt.body, allow_raise, allow_loop_ctrl, suppress_exc)
            and _block_always_terminates(stmt.orelse, allow_raise, allow_loop_ctrl, suppress_exc)
        )
    if isinstance(stmt, ast.While):
        if suppress_exc and _expr_may_raise(stmt.test):
            return False
        truth = _const_truthiness(stmt.test)
        if truth is False:
            return _block_always_terminates(stmt.orelse, allow_raise, allow_loop_ctrl, suppress_exc)
        if truth is True:
            if suppress_exc:
                return (not _block_may_break(stmt.body)) and _block_always_terminates(
                    stmt.body, allow_raise=False, allow_loop_ctrl=False, suppress_exc=True
                )
            return not _block_may_break(stmt.body)
        return False
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        if (
            suppress_exc
            or len(stmt.items) > 1
            or any(it.optional_vars is not None and not isinstance(it.optional_vars, ast.Name) for it in stmt.items)
        ):
            # Entering a nested/later context manager or unpacking an `as` target
            # can raise and be suppressed by an enclosing/manager `__exit__`.
            return False
        # A context manager's __exit__ may suppress exceptions, so only a body
        # that provably terminates without hitting a preceding raisable statement
        # terminates the enclosing block.
        return _block_always_terminates(stmt.body, allow_raise=False, allow_loop_ctrl=allow_loop_ctrl, suppress_exc=True)
    if isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
        if _block_always_terminates(stmt.finalbody, allow_raise, allow_loop_ctrl, suppress_exc):
            return True
        if not stmt.handlers:
            return _block_always_terminates(stmt.body, allow_raise, allow_loop_ctrl, suppress_exc)
        if suppress_exc and not any(h.type is None for h in stmt.handlers) and any(_stmt_may_raise(s) for s in stmt.body):
            return False
        all_handlers_term = all(
            _block_always_terminates(h.body, allow_raise, allow_loop_ctrl, suppress_exc)
            for h in stmt.handlers
        )
        if not all_handlers_term:
            return False
        return (
            _block_always_terminates(stmt.body, allow_raise, allow_loop_ctrl, suppress_exc)
            or _block_always_terminates(stmt.orelse, allow_raise, allow_loop_ctrl, suppress_exc)
        )
    return False

def _stmt_may_terminate(stmt: ast.AST, in_loop: bool = False) -> bool:
    if isinstance(stmt, (ast.Return, ast.Raise)):
        return True
    if isinstance(stmt, (ast.Break, ast.Continue)):
        return in_loop
    if isinstance(stmt, ast.If):
        truth = _const_truthiness(stmt.test)
        if truth is True:
            return any(_stmt_may_terminate(s, in_loop) for s in stmt.body)
        if truth is False:
            return any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
        return (
            any(_stmt_may_terminate(s, in_loop) for s in stmt.body)
            or any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
        )
    if isinstance(stmt, ast.While):
        truth = _const_truthiness(stmt.test)
        if truth is False:
            return any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
        if truth is True:
            return True
        return (
            any(_stmt_may_terminate(s, in_loop=False) for s in stmt.body)
            or any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
        )
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return (
            any(_stmt_may_terminate(s, in_loop=False) for s in stmt.body)
            or any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
        )
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return any(_stmt_may_terminate(s, in_loop) for s in stmt.body)
    if isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
        return (
            any(_stmt_may_terminate(s, in_loop) for s in stmt.body)
            or any(_stmt_may_terminate(s, in_loop) for h in stmt.handlers for s in h.body)
            or any(_stmt_may_terminate(s, in_loop) for s in stmt.orelse)
            or any(_stmt_may_terminate(s, in_loop) for s in stmt.finalbody)
        )
    if isinstance(stmt, ast.Match):
        return any(_stmt_may_terminate(s, in_loop) for c in getattr(stmt, "cases", ()) for s in getattr(c, "body", ()))
    return False

def _trim_after_terminal(stmts, base_cond: bool = False, in_loop: bool = False) -> list[tuple[ast.AST, bool, bool]]:
    out = []
    cond = base_cond
    for s in stmts:
        out.append((s, cond, in_loop))
        if _stmt_always_terminates(s, allow_loop_ctrl=in_loop):
            break
        if _stmt_may_terminate(s, in_loop=in_loop):
            cond = True
    return out

def _collect_scoped_stmts(tree: ast.AST):
    # Collect (stmt, is_conditional) pairs per lexical scope in source order without
    # recursion depth bombs, skipping provably unreachable branches and code after
    # unconditional return/raise/break/continue statements.
    scope_stmts = {0: []}
    funcs_by_name = {}
    func_parent_scope: dict[int, int] = {}
    stack = [(0, list(reversed(_trim_after_terminal(getattr(tree, "body", ()), False, False))))]
    while stack:
        scope_id, pending = stack[-1]
        if not pending:
            stack.pop()
            continue
        stmt, is_cond, in_loop = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs_by_name.setdefault(stmt.name, []).append(stmt)
            child_scope = id(stmt)
            func_parent_scope[child_scope] = scope_id
            scope_stmts[child_scope] = []
            stack.append((child_scope, list(reversed(_trim_after_terminal(stmt.body, False, False)))))
            continue
        if isinstance(stmt, ast.ClassDef):
            child_scope = id(stmt)
            func_parent_scope[child_scope] = scope_id
            scope_stmts[child_scope] = []
            stack.append((child_scope, list(reversed(_trim_after_terminal(stmt.body, False, False)))))
            continue
        scope_stmts[scope_id].append((stmt, is_cond))
        # Descend into reachable compound control-flow bodies in source order.
        sub_lists: list[list[tuple]] = []
        if isinstance(stmt, ast.If):
            truth = _const_truthiness(stmt.test)
            if truth is True:
                if stmt.body:
                    sub_lists.append(_trim_after_terminal(stmt.body, is_cond, in_loop))
            elif truth is False:
                if stmt.orelse:
                    sub_lists.append(_trim_after_terminal(stmt.orelse, is_cond, in_loop))
            else:
                arm_lists = []
                if stmt.body:
                    arm_lists.append((_trim_after_terminal(stmt.body, True, in_loop), _block_always_terminates(stmt.body, allow_loop_ctrl=in_loop)))
                if stmt.orelse:
                    arm_lists.append((_trim_after_terminal(stmt.orelse, True, in_loop), _block_always_terminates(stmt.orelse, allow_loop_ctrl=in_loop)))
                if arm_lists:
                    seq = [(("_branch_save",), is_cond, in_loop)]
                    for arm_stmts, arm_term in arm_lists:
                        seq.append((("_branch_arm_start",), True, in_loop))
                        seq.extend(arm_stmts)
                        seq.append((("_branch_arm_end", arm_term), True, in_loop))
                    seq.append((("_branch_join", not bool(stmt.orelse)), is_cond, in_loop))
                    sub_lists.append(seq)
        elif isinstance(stmt, ast.While):
            truth = _const_truthiness(stmt.test)
            if truth is False:
                if stmt.orelse:
                    sub_lists.append(_trim_after_terminal(stmt.orelse, is_cond, in_loop))
            elif truth is True:
                if stmt.body:
                    sub_lists.append(_trim_after_terminal(stmt.body, is_cond, True))
            else:
                seq = [(("_branch_save",), is_cond, in_loop)]
                if stmt.body:
                    seq.append((("_branch_arm_start",), True, True))
                    seq.extend(_trim_after_terminal(stmt.body, True, True))
                    seq.append((("_branch_arm_end", False), True, True))
                if stmt.orelse:
                    seq.append((("_branch_arm_start",), True, in_loop))
                    seq.extend(_trim_after_terminal(stmt.orelse, True, in_loop))
                    seq.append((("_branch_arm_end", False), True, in_loop))
                seq.append((("_branch_join", True), is_cond, in_loop))
                sub_lists.append(seq)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            seq = [(("_branch_save",), is_cond, in_loop)]
            if stmt.body:
                seq.append((("_branch_arm_start",), True, True))
                seq.extend(_trim_after_terminal(stmt.body, True, True))
                seq.append((("_branch_arm_end", False), True, True))
            if stmt.orelse:
                seq.append((("_branch_arm_start",), True, in_loop))
                seq.extend(_trim_after_terminal(stmt.orelse, True, in_loop))
                seq.append((("_branch_arm_end", False), True, in_loop))
            seq.append((("_branch_join", True), is_cond, in_loop))
            sub_lists.append(seq)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            if stmt.body:
                sub_lists.append(_trim_after_terminal(stmt.body, is_cond, in_loop))
        elif isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            if stmt.body:
                sub_lists.append(_trim_after_terminal(stmt.body, is_cond, in_loop))
            handler_arms = []
            for h in getattr(stmt, "handlers", ()):
                h_seq = []
                if isinstance(h.name, str) and h.name:
                    h_seq.append((("_unbind", [h.name]), True, in_loop))
                if getattr(h, "body", None):
                    h_seq.extend(_trim_after_terminal(h.body, True, in_loop))
                if h_seq:
                    handler_arms.append((h_seq, _block_always_terminates(getattr(h, "body", ()), allow_loop_ctrl=in_loop)))
            if stmt.orelse and not _block_always_terminates(stmt.body, allow_loop_ctrl=in_loop):
                handler_arms.append((_trim_after_terminal(stmt.orelse, True, in_loop), _block_always_terminates(stmt.orelse, allow_loop_ctrl=in_loop)))
            if handler_arms:
                seq = [(("_branch_save",), is_cond, in_loop)]
                for arm_stmts, arm_term in handler_arms:
                    seq.append((("_branch_arm_start",), True, in_loop))
                    seq.extend(arm_stmts)
                    seq.append((("_branch_arm_end", arm_term), True, in_loop))
                seq.append((("_branch_join", True), is_cond, in_loop))
                sub_lists.append(seq)
            if stmt.finalbody:
                sub_lists.append(_trim_after_terminal(stmt.finalbody, is_cond, in_loop))
        elif isinstance(stmt, ast.Match):
            cases = [c for c in getattr(stmt, "cases", ()) if getattr(c, "body", None)]
            if cases:
                seq = [(("_branch_save",), is_cond, in_loop)]
                for c in cases:
                    seq.append((("_branch_arm_start",), True, in_loop))
                    seq.extend(_trim_after_terminal(c.body, True, in_loop))
                    seq.append((("_branch_arm_end", _block_always_terminates(c.body, allow_loop_ctrl=in_loop)), True, in_loop))
                seq.append((("_branch_join", True), is_cond, in_loop))
                sub_lists.append(seq)
        for sl in reversed(sub_lists):
            pending.extend(reversed(sl))
    return scope_stmts, funcs_by_name, func_parent_scope

def _stmt_header_nodes(stmt: ast.AST) -> list[ast.AST]:
    # Inspect only a statement's own expressions; child bodies are visited in
    # source order as separate statements in scope_stmts so branch reassignments
    # take effect before later calls inside the branch.
    if isinstance(stmt, (ast.If, ast.While)):
        return [stmt.test]
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
        return [stmt.target, stmt.iter]
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        return list(stmt.items)
    if isinstance(stmt, ast.Match):
        return [stmt.subject]
    if isinstance(stmt, (ast.Try, getattr(ast, "TryStar", ast.Try))):
        return [h.type for h in stmt.handlers if h.type is not None]
    return [stmt]

def _const_int_index(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) is int
    ):
        return -node.operand.value
    return None

def _iter_expr_events_iterative(stmt: ast.AST):
    # Yield ("named", NamedExpr, shadowed, expr_cond), ("call_recv", ...),
    # ("call_arg", ...), and ("call", Call, shadowed, expr_cond) in exact
    # left-to-right Python evaluation order while tracking comprehension
    # shadowing, short-circuit / ternary conditionality, and dead branches.
    events = []
    stack = [("visit", node, frozenset(), False) for node in reversed(_stmt_header_nodes(stmt))]
    while stack:
        action, node, shadowed, expr_cond = stack.pop()
        if action in ("named", "call_recv", "call_arg", "call"):
            events.append((action, node, shadowed, expr_cond))
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Lambda):
            # Only default argument expressions evaluate when a lambda is defined;
            # its body does not run unless called and must never leak walrus bindings
            # or register arguments into the enclosing scope.
            defaults = [d for d in (*node.args.defaults, *node.args.kw_defaults) if d is not None]
            for d in reversed(defaults):
                stack.append(("visit", d, shadowed, expr_cond))
            continue
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            cur_cond = expr_cond
            sub_items = []
            for val in node.values:
                sub_items.append(("visit", val, shadowed, cur_cond))
                truth = _const_truthiness(val)
                if is_and:
                    if truth is False:
                        break
                    if truth is None:
                        cur_cond = True
                else:
                    if truth is True:
                        break
                    if truth is None:
                        cur_cond = True
            stack.extend(reversed(sub_items))
            continue
        if isinstance(node, ast.IfExp):
            truth = _const_truthiness(node.test)
            sub_items = [("visit", node.test, shadowed, expr_cond)]
            if truth is True:
                sub_items.append(("visit", node.body, shadowed, expr_cond))
            elif truth is False:
                sub_items.append(("visit", node.orelse, shadowed, expr_cond))
            else:
                sub_items.append(("visit", node.body, shadowed, True))
                sub_items.append(("visit", node.orelse, shadowed, True))
            stack.extend(reversed(sub_items))
            continue
        if isinstance(node, ast.GeneratorExp):
            # Creating a generator evaluates only the outermost generator's iter;
            # the element expression, conditions, and inner clauses remain deferred
            # until iterated and must not count as executed in the enclosing scope.
            if node.generators:
                stack.append(("visit", node.generators[0].iter, shadowed, expr_cond))
            continue
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            comp_shadow = set(shadowed)
            # Outer scope evaluates only the first generator's iter unconditionally;
            # later clauses, filters, and element expressions execute 0+ times (conditional)
            # and skip completely when the outermost iterable is provably empty.
            first_empty = (
                bool(node.generators)
                and isinstance(node.generators[0].iter, (ast.Tuple, ast.List, ast.Set, ast.Dict))
                and not (
                    isinstance(node.generators[0].iter, ast.Dict)
                    and node.generators[0].iter.keys
                )
                and not (
                    isinstance(node.generators[0].iter, (ast.Tuple, ast.List, ast.Set))
                    and node.generators[0].iter.elts
                )
            )
            sub_items = []
            if node.generators:
                sub_items.append(("visit", node.generators[0].iter, shadowed, expr_cond))
            if not first_empty:
                for g_idx, gen in enumerate(node.generators):
                    if g_idx > 0:
                        sub_items.append(("visit", gen.iter, frozenset(comp_shadow), True))
                    comp_shadow.update(_extract_target_names(gen.target))
                    inner_sh = frozenset(comp_shadow)
                    for cond in gen.ifs:
                        sub_items.append(("visit", cond, inner_sh, True))
                inner_sh = frozenset(comp_shadow)
                if isinstance(node, ast.DictComp):
                    sub_items.append(("visit", node.key, inner_sh, True))
                    sub_items.append(("visit", node.value, inner_sh, True))
                else:
                    sub_items.append(("visit", node.elt, inner_sh, True))
            stack.extend(reversed(sub_items))
            continue
        if isinstance(node, ast.NamedExpr):
            # Evaluate RHS first, then bind target.
            stack.append(("named", node, shadowed, expr_cond))
            stack.append(("visit", node.value, shadowed, expr_cond))
            continue
        if isinstance(node, ast.Call):
            # Evaluate callee first, snapshot receiver ownership before argument
            # evaluation, then evaluate each positional/keyword argument left-to-right
            # (snapshotting its ownership immediately when evaluated), then call.
            stack.append(("call", node, shadowed, expr_cond))
            arg_entries = []
            for idx, a in enumerate(node.args):
                arg_entries.append((("pos", idx), a))
            for kw_idx, kw in enumerate(node.keywords):
                arg_entries.append((("kw", kw_idx), kw.value))
            for arg_key, arg_node in reversed(arg_entries):
                stack.append(("call_arg", (node, arg_key, arg_node), shadowed, expr_cond))
                stack.append(("visit", arg_node, shadowed, expr_cond))
            stack.append(("call_recv", node, shadowed, expr_cond))
            stack.append(("visit", node.func, shadowed, expr_cond))
            continue
        children = list(ast.iter_child_nodes(node))
        stack.extend(("visit", c, shadowed, expr_cond) for c in reversed(children))
    return events

def _add_argument_accepts_bare_flag(call: ast.Call, empty_kwarg_name: str | None = None) -> str:
    def _action_verdict(val: ast.AST) -> str:
        if isinstance(val, ast.Constant):
            if val.value in ("store_true", "store_false", "store_const", "append_const", "count", "help", "version"):
                return "yes"
            return "no"
        if isinstance(val, ast.Attribute) and val.attr == "BooleanOptionalAction":
            return "yes"
        if isinstance(val, ast.Name) and val.id == "BooleanOptionalAction":
            return "yes"
        return "indeterminate"

    def _nargs_verdict(val: ast.AST) -> str:
        if isinstance(val, ast.Constant):
            if val.value in ("?", "*", 0):
                return "yes"
            return "no"
        return "indeterminate"

    saw_indeterminate = False
    for kw in call.keywords:
        if kw.arg == "action":
            v = _action_verdict(kw.value)
            if v == "yes":
                return "yes"
            if v == "indeterminate":
                saw_indeterminate = True
        elif kw.arg == "nargs":
            v = _nargs_verdict(kw.value)
            if v == "yes":
                return "yes"
            if v == "indeterminate":
                saw_indeterminate = True
        elif kw.arg is None:
            if empty_kwarg_name and isinstance(kw.value, ast.Name) and kw.value.id == empty_kwarg_name:
                continue
            if isinstance(kw.value, ast.Dict):
                dict_action: ast.AST | None = None
                dict_nargs: ast.AST | None = None
                for dk, dv in zip(kw.value.keys, kw.value.values):
                    if dk is None or not isinstance(dk, ast.Constant) or not isinstance(dk.value, str):
                        saw_indeterminate = True
                        continue
                    if dk.value == "action":
                        dict_action = dv
                    elif dk.value == "nargs":
                        dict_nargs = dv
                if dict_action is not None:
                    v = _action_verdict(dict_action)
                    if v == "yes":
                        return "yes"
                    if v == "indeterminate":
                        saw_indeterminate = True
                if dict_nargs is not None:
                    v = _nargs_verdict(dict_nargs)
                    if v == "yes":
                        return "yes"
                    if v == "indeterminate":
                        saw_indeterminate = True
            else:
                saw_indeterminate = True
    return "indeterminate" if saw_indeterminate else "no"

def _call_is_add_parser_named(call: ast.Call, parser_name: str) -> bool:
    fn = call.func
    fname = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
    if fname != "add_parser":
        return False
    if call.args and isinstance(call.args[0], ast.Constant) and call.args[0].value == parser_name:
        return True
    return any(
        kw.arg == "name" and isinstance(kw.value, ast.Constant) and kw.value.value == parser_name
        for kw in call.keywords
    )

def _call_has_dest_gateway_command(call: ast.Call) -> bool:
    return any(kw.arg == "dest" and isinstance(kw.value, ast.Constant) and kw.value.value == "gateway_command" for kw in call.keywords)

def _formal_param_names(fdef) -> tuple[list[str], set[str], str | None]:
    pos_args = [a.arg for a in fdef.args.posonlyargs] + [a.arg for a in fdef.args.args]
    kw_allowed = {a.arg for a in fdef.args.args} | {a.arg for a in fdef.args.kwonlyargs}
    vararg = fdef.args.vararg.arg if fdef.args.vararg else None
    return pos_args, kw_allowed, vararg

def _extract_target_names(node: ast.AST | None) -> list[str]:
    if node is None:
        return []
    names = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.Name):
            names.append(cur.id)
        elif isinstance(cur, (ast.Tuple, ast.List)):
            stack.extend(reversed(cur.elts))
        elif isinstance(cur, ast.Starred):
            stack.append(cur.value)
    return names

def _assigned_name_targets(stmt: ast.AST) -> list[str]:
    names = []
    if isinstance(stmt, ast.Assign):
        for tgt in stmt.targets:
            names.extend(_extract_target_names(tgt))
    elif isinstance(stmt, ast.AnnAssign):
        names.extend(_extract_target_names(stmt.target))
    elif isinstance(stmt, ast.AugAssign):
        names.extend(_extract_target_names(stmt.target))
    elif isinstance(stmt, ast.NamedExpr):
        names.extend(_extract_target_names(stmt.target))
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        names.extend(_extract_target_names(stmt.target))
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            names.extend(_extract_target_names(item.optional_vars))
    return names

def _is_ensure_parser_expr(node: ast.AST, gw_sub: set[str], ens: set[str]) -> bool:
    # Recognize direct ensure variable, chained gw_sub.add_parser('ensure'),
    # or an argparse argument group / mutually exclusive group created from one.
    if isinstance(node, ast.Name):
        return node.id in ens
    if isinstance(node, ast.NamedExpr):
        return _is_ensure_parser_expr(node.value, gw_sub, ens)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr == "add_parser" and isinstance(node.func.value, ast.Name) and node.func.value.id in gw_sub and _call_is_add_parser_named(node, "ensure"):
            return True
        if attr in ("add_argument_group", "add_mutually_exclusive_group"):
            return _is_ensure_parser_expr(node.func.value, gw_sub, ens)
    return False

def _ensure_root_var(node: ast.AST, ens: set[str]) -> str | None:
    if isinstance(node, ast.Name):
        return node.id if node.id in ens else None
    if isinstance(node, ast.NamedExpr):
        return _ensure_root_var(node.value, ens)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("add_argument_group", "add_mutually_exclusive_group"):
        return _ensure_root_var(node.func.value, ens)
    return None

def check_packaged_compat(*, force_check: bool = False, target_root: Path | None = None) -> str:
    # Order-aware, scope-tracked, iterative static parser inspection: verifies
    # `gateway ensure --json` registration on the gateway subparser itself
    # before falling back to packaged v1.0.8 without triggering CLI maintenance.
    if has_native and not force_check and target_root is None:
        return "ok"
    inspect_root = target_root if target_root is not None else runtime
    def _inspect_parser(path: Path):
        if not path.is_file():
            return None
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
            scope_stmts, funcs_by_name, func_parent_scope = _collect_scoped_stmts(tree)
        except (OSError, SyntaxError, ValueError, RecursionError):
            return "indeterminate"

        func_free_vars: dict[int, set[str]] = {}
        for _flist in funcs_by_name.values():
            for _fd in _flist:
                _params = (
                    {a.arg for a in _fd.args.posonlyargs}
                    | {a.arg for a in _fd.args.args}
                    | {a.arg for a in _fd.args.kwonlyargs}
                )
                if _fd.args.vararg:
                    _params.add(_fd.args.vararg.arg)
                if _fd.args.kwarg:
                    _params.add(_fd.args.kwarg.arg)
                _loaded: set[str] = set()
                _local_assigned: set[str] = set()
                _nonlocal_global: set[str] = set()
                _fstack: list[ast.AST] = list(_fd.body)
                _fsteps = 0
                while _fstack and _fsteps < 2048:
                    _fsteps += 1
                    _fn = _fstack.pop()
                    if isinstance(_fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _local_assigned.add(_fn.name)
                        for _d in _fn.args.defaults:
                            _fstack.append(_d)
                        for _d in _fn.args.kw_defaults:
                            if _d is not None:
                                _fstack.append(_d)
                        continue
                    if isinstance(_fn, ast.ClassDef):
                        _local_assigned.add(_fn.name)
                        continue
                    if isinstance(_fn, (ast.Nonlocal, ast.Global)):
                        _nonlocal_global.update(_fn.names)
                        continue
                    if isinstance(_fn, ast.Name):
                        if isinstance(_fn.ctx, ast.Load):
                            _loaded.add(_fn.id)
                        elif isinstance(_fn.ctx, (ast.Store, ast.Del)):
                            _local_assigned.add(_fn.id)
                        continue
                    _fstack.extend(ast.iter_child_nodes(_fn))
                func_free_vars[id(_fd)] = _loaded - _params - (_local_assigned - _nonlocal_global)

        saw_gateway = False
        ensure_has_json = False
        # Seeded parameter ownership propagated into helper functions across fixed-point passes.
        # seeded_ensure_json_pairs stores (callee_scope, parser_param, flag_param, vararg_pos, vararg_len)
        # where vararg_pos is None for a scalar param or int>=0 for exact index inside *vararg
        # (and vararg_len is the exact tuple length when statically known, enabling negative indexing).
        seeded_gw_parser = set()
        seeded_gw_subparser = set()
        seeded_ensure = set()
        seeded_ensure_uncond = set()
        seeded_ensure_cond = set()
        seeded_ensure_json_pairs = set()
        seeded_ensure_json_pairs_uncond = set()
        seeded_indeterminate_params: set[tuple[int, str]] = set()
        seeded_kw_nonempty = set()
        scope_kwarg_names: dict[int, str] = {}
        for _flist in funcs_by_name.values():
            for _fd in _flist:
                if _fd.args.kwarg:
                    scope_kwarg_names[id(_fd)] = _fd.args.kwarg.arg

        def _collect_branch_exprs(expr: ast.AST) -> list[ast.AST]:
            out_b: list[ast.AST] = []
            stack: list[ast.AST] = [expr]
            while stack:
                cur = stack.pop()
                while isinstance(cur, ast.NamedExpr):
                    cur = cur.target
                if isinstance(cur, ast.IfExp):
                    truth = _const_truthiness(cur.test)
                    if truth is True:
                        stack.append(cur.body)
                    elif truth is False:
                        stack.append(cur.orelse)
                    else:
                        stack.append(cur.orelse)
                        stack.append(cur.body)
                elif isinstance(cur, ast.BoolOp) and cur.values:
                    is_and = isinstance(cur.op, ast.And)
                    last_idx = len(cur.values) - 1
                    kept: list[ast.AST] = []
                    for idx_v, v in enumerate(cur.values):
                        vt = _const_truthiness(v)
                        if idx_v < last_idx and ((is_and and vt is True) or (not is_and and vt is False)):
                            continue
                        kept.append(v)
                        if (is_and and vt is False) or (not is_and and vt is True):
                            break
                    for v in reversed(kept):
                        stack.append(v)
                else:
                    out_b.append(cur)
            return out_b

        def _simplify_branch_expr(expr: ast.AST | None, _depth: int = 0) -> ast.AST | None:
            if expr is None or _depth > 8:
                return expr
            cur = expr
            for _ in range(16):
                branches = _collect_branch_exprs(cur)
                nxt = branches[0] if len(branches) == 1 else cur
                if isinstance(nxt, ast.Subscript):
                    bv = _simplify_branch_expr(nxt.value, _depth + 1)
                    if isinstance(bv, (ast.List, ast.Tuple)) and not any(isinstance(e, ast.Starred) for e in bv.elts):
                        if isinstance(nxt.slice, ast.Slice):
                            lo = None if nxt.slice.lower is None else _const_int_index(_simplify_branch_expr(nxt.slice.lower, _depth + 1))
                            hi = None if nxt.slice.upper is None else _const_int_index(_simplify_branch_expr(nxt.slice.upper, _depth + 1))
                            st = None if nxt.slice.step is None else _const_int_index(_simplify_branch_expr(nxt.slice.step, _depth + 1))
                            lo_ok = (nxt.slice.lower is None) or (lo is not None)
                            hi_ok = (nxt.slice.upper is None) or (hi is not None)
                            st_ok = (nxt.slice.step is None) or (st is not None and st != 0)
                            if lo_ok and hi_ok and st_ok:
                                nxt = ast.Tuple(elts=list(bv.elts[slice(lo, hi, st)]), ctx=ast.Load())
                        else:
                            idx_v = _const_int_index(_simplify_branch_expr(nxt.slice, _depth + 1))
                            if idx_v is not None and -len(bv.elts) <= idx_v < len(bv.elts):
                                nxt = bv.elts[idx_v]
                elif isinstance(nxt, ast.BinOp) and isinstance(nxt.op, ast.Add):
                    lv_in = nxt.left.value if isinstance(nxt.left, ast.NamedExpr) else nxt.left
                    rv_in = nxt.right.value if isinstance(nxt.right, ast.NamedExpr) else nxt.right
                    lv = _simplify_branch_expr(lv_in, _depth + 1)
                    rv = _simplify_branch_expr(rv_in, _depth + 1)
                    if isinstance(lv, ast.Constant) and isinstance(rv, ast.Constant) and isinstance(lv.value, str) and isinstance(rv.value, str):
                        nxt = ast.Constant(value=lv.value + rv.value)
                    elif isinstance(lv, (ast.List, ast.Tuple)) and isinstance(rv, (ast.List, ast.Tuple)) and not any(isinstance(e, ast.Starred) for e in lv.elts) and not any(isinstance(e, ast.Starred) for e in rv.elts):
                        nxt = ast.Tuple(elts=list(lv.elts) + list(rv.elts), ctx=ast.Load())
                elif isinstance(nxt, ast.JoinedStr):
                    parts: list[str] = []
                    all_const = True
                    for jv in nxt.values:
                        if isinstance(jv, ast.Constant) and isinstance(jv.value, str):
                            parts.append(jv.value)
                        elif isinstance(jv, ast.FormattedValue) and jv.conversion == -1 and jv.format_spec is None:
                            fv = _simplify_branch_expr(jv.value, _depth + 1)
                            if isinstance(fv, ast.Constant) and isinstance(fv.value, str):
                                parts.append(fv.value)
                            else:
                                all_const = False
                                break
                        else:
                            all_const = False
                            break
                    if all_const:
                        nxt = ast.Constant(value="".join(parts))
                if nxt is cur:
                    break
                cur = nxt
            return cur

        def _apply_binding(targets: list[str], rhs: ast.AST | None, gw_p: set[str], gw_sub: set[str], ens: set[str], ens_json_pairs: set, json_lits: set):
            nonlocal saw_gateway
            rhs = _simplify_branch_expr(rhs)
            while isinstance(rhs, ast.NamedExpr):
                rhs = rhs.target
            is_new_gw_p = False
            is_new_gw_sub = False
            is_new_ens = False
            copied_parser_pairs = set()
            copied_flag_pairs = set()
            copied_json_lits = set()
            if isinstance(rhs, ast.Constant) and rhs.value == "--json":
                copied_json_lits.add((None, None))
            elif isinstance(rhs, (ast.Tuple, ast.List)):
                has_star = any(isinstance(e, ast.Starred) for e in rhs.elts)
                seq_len = None if has_star else len(rhs.elts)
                seen_star = False
                for idx_e, raw_elt in enumerate(rhs.elts):
                    elt = _simplify_branch_expr(raw_elt)
                    if isinstance(elt, ast.Starred):
                        seen_star = True
                        sv = _simplify_branch_expr(elt.value)
                        if isinstance(sv, ast.Name) and any(jv == sv.id and jvp is not None for (jv, jvp, _jvl) in json_lits):
                            copied_json_lits.add((-1, None))
                        elif isinstance(sv, (ast.Tuple, ast.List)):
                            sub_stack = list(sv.elts)
                            while sub_stack:
                                se = _simplify_branch_expr(sub_stack.pop())
                                if isinstance(se, ast.Starred):
                                    ssv = _simplify_branch_expr(se.value)
                                    if isinstance(ssv, ast.Name) and any(jv == ssv.id and jvp is not None for (jv, jvp, _jvl) in json_lits):
                                        copied_json_lits.add((-1, None))
                                    elif isinstance(ssv, (ast.Tuple, ast.List)):
                                        sub_stack.extend(ssv.elts)
                                elif (isinstance(se, ast.Constant) and se.value == "--json") or _flag_set_matches_arg(se, json_lits):
                                    copied_json_lits.add((-1, None))
                        continue
                    pos = -1 if seen_star else idx_e
                    if (isinstance(elt, ast.Constant) and elt.value == "--json") or _flag_set_matches_arg(elt, json_lits):
                        copied_json_lits.add((pos, seq_len))
                    else:
                        for p_owner in {p for (p, _f, _vp, _vl) in ens_json_pairs}:
                            if _flag_set_matches_arg(elt, {(f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if p == p_owner}):
                                copied_flag_pairs.add((p_owner, pos, seq_len))
            elif isinstance(rhs, ast.Call):
                if _call_is_add_parser_named(rhs, "gateway"):
                    is_new_gw_p = True
                    saw_gateway = True
                elif isinstance(rhs.func, ast.Attribute) and rhs.func.attr == "add_subparsers":
                    owner_ok = isinstance(rhs.func.value, ast.Name) and rhs.func.value.id in gw_p
                    chained_gw = isinstance(rhs.func.value, ast.Call) and _call_is_add_parser_named(rhs.func.value, "gateway")
                    if owner_ok or chained_gw or _call_has_dest_gateway_command(rhs):
                        is_new_gw_sub = True
                        saw_gateway = True
                elif _is_ensure_parser_expr(rhs, gw_sub, ens):
                    is_new_ens = True
                    src_var = _ensure_root_var(rhs, ens)
                    if src_var is not None:
                        for (p, f, vpos, vlen) in ens_json_pairs:
                            if p == src_var:
                                copied_parser_pairs.add((f, vpos, vlen))
            elif isinstance(rhs, ast.Name):
                is_new_gw_p = rhs.id in gw_p
                is_new_gw_sub = rhs.id in gw_sub
                is_new_ens = rhs.id in ens
                for (p, f, vpos, vlen) in ens_json_pairs:
                    if p == rhs.id:
                        copied_parser_pairs.add((f, vpos, vlen))
                    if f == rhs.id:
                        copied_flag_pairs.add((p, vpos, vlen))
                for (jv, jvp, jvl) in json_lits:
                    if jv == rhs.id:
                        copied_json_lits.add((jvp, jvl))
            elif isinstance(rhs, ast.Subscript) and isinstance(rhs.value, ast.Name):
                sub_idx = _const_int_index(rhs.slice)
                if sub_idx is not None:
                    for (p, f, vpos, vlen) in ens_json_pairs:
                        if f != rhs.value.id or vpos is None:
                            continue
                        if (sub_idx >= 0 and vpos == sub_idx) or (sub_idx < 0 and vlen is not None and (vlen + sub_idx) == vpos):
                            copied_flag_pairs.add((p, None, None))
                    for (jv, jvp, jvl) in json_lits:
                        if jv != rhs.value.id or jvp is None:
                            continue
                        if (sub_idx >= 0 and jvp == sub_idx) or (sub_idx < 0 and jvl is not None and (jvl + sub_idx) == jvp):
                            copied_json_lits.add((None, None))
            for name in targets:
                gw_p.discard(name)
                gw_sub.discard(name)
                ens.discard(name)
                ens_json_pairs = {(p, f, vpos, vlen) for (p, f, vpos, vlen) in ens_json_pairs if p != name and f != name}
                json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv != name}
                if is_new_gw_p:
                    gw_p.add(name)
                if is_new_gw_sub:
                    gw_sub.add(name)
                if is_new_ens:
                    ens.add(name)
                for (f, vpos, vlen) in copied_parser_pairs:
                    if f != name:
                        ens_json_pairs.add((name, f, vpos, vlen))
                for (p, vpos, vlen) in copied_flag_pairs:
                    if p != name:
                        ens_json_pairs.add((p, name, vpos, vlen))
                for (jvp, jvl) in copied_json_lits:
                    json_lits.add((name, jvp, jvl))
            return ens_json_pairs, json_lits

        def _flag_set_matches_arg(arg_expr: ast.AST, flag_set: set) -> bool:
            arg_expr = _simplify_branch_expr(arg_expr)
            while isinstance(arg_expr, ast.NamedExpr):
                arg_expr = arg_expr.target
            if isinstance(arg_expr, ast.Starred):
                sv = _simplify_branch_expr(arg_expr.value)
                while isinstance(sv, ast.NamedExpr):
                    sv = sv.target
                if isinstance(sv, ast.Name):
                    return any(f == sv.id and vp is not None for (f, vp, _vl) in flag_set)
                return False
            if isinstance(arg_expr, ast.Name):
                return any(f == arg_expr.id and vp is None for (f, vp, _vl) in flag_set)
            if isinstance(arg_expr, ast.Subscript) and isinstance(arg_expr.value, ast.Name):
                sub_idx = _const_int_index(arg_expr.slice)
                if sub_idx is None:
                    return False
                for (f, vp, vl) in flag_set:
                    if f != arg_expr.value.id or vp is None:
                        continue
                    if (sub_idx >= 0 and vp == sub_idx) or (sub_idx < 0 and vl is not None and (vl + sub_idx) == vp):
                        return True
            return False

        def _update_active_flag_sets(flag_maps: list[dict], tgt_names: list[str], rhs_expr: ast.AST, shadowed: frozenset) -> None:
            rhs_expr = _simplify_branch_expr(rhs_expr)
            while isinstance(rhs_expr, ast.NamedExpr):
                rhs_expr = rhs_expr.target
            for fmap in flag_maps:
                for key, fset in list(fmap.items()):
                    copied = set()
                    if isinstance(rhs_expr, ast.Name) and rhs_expr.id not in shadowed:
                        for (f, vp, vl) in fset:
                            if f == rhs_expr.id:
                                copied.add((vp, vl))
                    elif isinstance(rhs_expr, ast.Subscript) and isinstance(rhs_expr.value, ast.Name) and rhs_expr.value.id not in shadowed:
                        sub_idx = _const_int_index(rhs_expr.slice)
                        if sub_idx is not None:
                            for (f, vp, vl) in fset:
                                if f != rhs_expr.value.id or vp is None:
                                    continue
                                if (sub_idx >= 0 and vp == sub_idx) or (sub_idx < 0 and vl is not None and (vl + sub_idx) == vp):
                                    copied.add((None, None))
                    next_set = {(f, vp, vl) for (f, vp, vl) in fset if f not in tgt_names}
                    for name in tgt_names:
                        for (vp, vl) in copied:
                            next_set.add((name, vp, vl))
                    fmap[key] = next_set

        def _vararg_subscript_matches(p_var: str, f_name: str, idx_val: int, pairs: set) -> bool:
            for (p, f, vpos, vlen) in pairs:
                if p != p_var or f != f_name or vpos is None:
                    continue
                if idx_val >= 0 and vpos == idx_val:
                    return True
                if idx_val < 0 and vlen is not None and (vlen + idx_val) == vpos:
                    return True
            return False

        saw_indeterminate_ensure = False
        for _pass in range(len(scope_stmts) + 2):
            changed = False
            saw_indeterminate_ensure = False
            for scope_id, stmts in scope_stmts.items():
                gw_p = {v for (s, v) in seeded_gw_parser if s == scope_id}
                gw_sub = {v for (s, v) in seeded_gw_subparser if s == scope_id}
                ens = {v for (s, v) in seeded_ensure if s == scope_id}
                ens_json_pairs = {(p, f, vpos, vlen) for (s, p, f, vpos, vlen) in seeded_ensure_json_pairs if s == scope_id}
                scope_uncond_pairs = {(p, f, vpos, vlen) for (s, p, f, vpos, vlen) in seeded_ensure_json_pairs_uncond if s == scope_id}
                cond_ens: set[str] = set()
                cond_gw: set[str] = set()
                cond_flags: set[str] = {f for pair in ens_json_pairs if pair not in scope_uncond_pairs for (_p, f, _vp, _vl) in (pair,)}
                scope_empty_kw = scope_kwarg_names.get(scope_id) if scope_id not in seeded_kw_nonempty else None
                json_lits = set()
                list_aliases: dict[str, int] = {}
                list_lengths: dict[int, int | None] = {}
                indeterminate_lists: set[int] = set()
                may_alias_groups: set[int] = set()
                known_seq_gids: set[int] = set()
                indeterminate_scalars: set[str] = {v for (s, v) in seeded_indeterminate_params if s == scope_id}
                ens_seq_pos: dict[str, set[int]] = {}
                ens_seq_cond: set[str] = set()
                bound_ens_add: dict[str, str | None] = {}
                next_alias_gid = 1
                branch_stack: list[tuple[tuple, list[tuple]]] = []

                def _snap_scope_state():
                    return (
                        set(gw_p), set(gw_sub), set(ens),
                        set(cond_ens), set(cond_gw), set(cond_flags),
                        set(ens_json_pairs), set(json_lits),
                        dict(list_aliases), dict(list_lengths),
                        set(indeterminate_lists), set(indeterminate_scalars),
                        set(may_alias_groups),
                        {k: set(v) for k, v in ens_seq_pos.items()},
                        set(ens_seq_cond),
                        set(known_seq_gids),
                        dict(bound_ens_add),
                    )

                def _restore_scope_state(st) -> None:
                    nonlocal gw_p, gw_sub, ens, cond_ens, cond_gw, cond_flags
                    nonlocal ens_json_pairs, json_lits, list_aliases, list_lengths
                    nonlocal indeterminate_lists, indeterminate_scalars, may_alias_groups
                    nonlocal ens_seq_pos, ens_seq_cond, known_seq_gids, bound_ens_add
                    (
                        s_gwp, s_gws, s_ens, s_cens, s_cgw, s_cfl,
                        s_pairs, s_jlits, s_la, s_ll, s_il, s_is, s_ma,
                        s_esp, s_esc, s_ksg, s_bea,
                    ) = st
                    gw_p = set(s_gwp); gw_sub = set(s_gws); ens = set(s_ens)
                    cond_ens = set(s_cens); cond_gw = set(s_cgw); cond_flags = set(s_cfl)
                    ens_json_pairs = set(s_pairs); json_lits = set(s_jlits)
                    list_aliases = dict(s_la); list_lengths = dict(s_ll)
                    indeterminate_lists = set(s_il); indeterminate_scalars = set(s_is)
                    may_alias_groups = set(s_ma)
                    ens_seq_pos = {k: set(v) for k, v in s_esp.items()}
                    ens_seq_cond = set(s_esc)
                    known_seq_gids = set(s_ksg)
                    bound_ens_add = dict(s_bea)

                def _join_scope_states(states: list[tuple]) -> None:
                    nonlocal gw_p, gw_sub, ens, cond_ens, cond_gw, cond_flags
                    nonlocal ens_json_pairs, json_lits, list_aliases, list_lengths
                    nonlocal indeterminate_lists, indeterminate_scalars, may_alias_groups
                    nonlocal ens_seq_pos, ens_seq_cond, known_seq_gids, bound_ens_add
                    nonlocal next_alias_gid
                    if not states:
                        return
                    if len(states) == 1:
                        _restore_scope_state(states[0])
                        return
                    u_gwp = set().union(*(s[0] for s in states))
                    i_gwp = set(states[0][0]).intersection(*(s[0] for s in states[1:]))
                    u_gws = set().union(*(s[1] for s in states))
                    i_gws = set(states[0][1]).intersection(*(s[1] for s in states[1:]))
                    u_ens = set().union(*(s[2] for s in states))
                    i_ens = set(states[0][2]).intersection(*(s[2] for s in states[1:]))
                    u_cens = set().union(*(s[3] for s in states)) | (u_ens - i_ens)
                    u_cgw = set().union(*(s[4] for s in states)) | (u_gwp - i_gwp) | (u_gws - i_gws)
                    u_pairs = set().union(*(s[6] for s in states))
                    i_pairs = set(states[0][6]).intersection(*(s[6] for s in states[1:]))
                    u_jlits = set().union(*(s[7] for s in states))
                    i_jlits = set(states[0][7]).intersection(*(s[7] for s in states[1:]))
                    u_cfl = set().union(*(s[5] for s in states))
                    for (_p, f, _vp, _vl) in (u_pairs - i_pairs):
                        u_cfl.add(f)
                    for (jv, _jvp, _jvl) in (u_jlits - i_jlits):
                        u_cfl.add(jv)
                    # Merge mutable-list alias groups across branches via union-find so
                    # any variable whose alias partners or lengths diverge across paths
                    # becomes a may-alias group instead of keeping only the last arm.
                    all_la_vars = set().union(*(s[8].keys() for s in states))
                    uf_parent = {v: v for v in all_la_vars}
                    def _uf_find(x: str) -> str:
                        while uf_parent[x] != x:
                            uf_parent[x] = uf_parent[uf_parent[x]]
                            x = uf_parent[x]
                        return x
                    def _uf_union(a: str, b: str) -> None:
                        ra, rb = _uf_find(a), _uf_find(b)
                        if ra != rb:
                            uf_parent[rb] = ra
                    for s in states:
                        by_gid: dict[int, list[str]] = {}
                        for v, g in s[8].items():
                            by_gid.setdefault(g, []).append(v)
                        for members in by_gid.values():
                            first_m = members[0]
                            for m in members[1:]:
                                _uf_union(first_m, m)
                    comps: dict[str, set[str]] = {}
                    for v in all_la_vars:
                        comps.setdefault(_uf_find(v), set()).add(v)
                    new_la: dict[str, int] = {}
                    new_ll: dict[int, int | None] = {}
                    new_il: set[int] = set()
                    new_ma: set[int] = set()
                    new_ksg: set[int] = set()
                    for comp in comps.values():
                        mgid = next_alias_gid
                        next_alias_gid += 1
                        is_may = False
                        is_indet = False
                        all_seq = True
                        lens_seen: set[int | None] = set()
                        for v in comp:
                            new_la[v] = mgid
                            sig_first = None
                            for si, s in enumerate(states):
                                g_s = s[8].get(v)
                                if g_s is None:
                                    sig = None
                                    all_seq = False
                                else:
                                    sig = frozenset(u for u, gu in s[8].items() if gu == g_s)
                                    lens_seen.add(s[9].get(g_s))
                                    if g_s in s[10]:
                                        is_indet = True
                                    if g_s in s[12]:
                                        is_may = True
                                    if g_s not in s[15]:
                                        all_seq = False
                                if si == 0:
                                    sig_first = sig
                                elif sig != sig_first:
                                    is_may = True
                        if is_may:
                            new_ma.add(mgid)
                        if is_indet:
                            new_il.add(mgid)
                        if all_seq:
                            new_ksg.add(mgid)
                        new_ll[mgid] = next(iter(lens_seen)) if (not is_may and len(lens_seen) == 1) else None
                    gw_p = u_gwp; gw_sub = u_gws; ens = u_ens
                    cond_ens = u_cens; cond_gw = u_cgw; cond_flags = u_cfl
                    ens_json_pairs = u_pairs; json_lits = u_jlits
                    list_aliases = new_la; list_lengths = new_ll
                    indeterminate_lists = new_il; may_alias_groups = new_ma
                    known_seq_gids = new_ksg
                    indeterminate_scalars = set().union(*(s[11] for s in states))
                    all_esp_keys = set().union(*(s[13].keys() for s in states))
                    new_esp: dict[str, set[int]] = {}
                    new_esc = set().union(*(s[14] for s in states))
                    for k in all_esp_keys:
                        union_p = set().union(*(s[13].get(k, set()) for s in states))
                        if union_p:
                            new_esp[k] = union_p
                            first_p = states[0][13].get(k)
                            if any(s[13].get(k) != first_p for s in states[1:]):
                                new_esc.add(k)
                    ens_seq_pos = new_esp
                    ens_seq_cond = new_esc
                    new_bea: dict[str, str | None] = {}
                    for k in set().union(*(s[16].keys() for s in states)):
                        roots_seen = {s[16][k] for s in states if k in s[16]}
                        new_bea[k] = next(iter(roots_seen)) if len(roots_seen) == 1 else None
                    bound_ens_add = new_bea

                def _alias_members(var_name: str) -> set[str]:
                    gid = list_aliases.get(var_name)
                    if gid is None:
                        return {var_name}
                    return {v for v, g in list_aliases.items() if g == gid} | {var_name}

                def _unwrap_named_members(node: ast.AST, cur_shadowed: frozenset) -> set[str]:
                    names: set[str] = set()
                    cur = node
                    while isinstance(cur, ast.NamedExpr):
                        if isinstance(cur.target, ast.Name) and cur.target.id not in cur_shadowed:
                            names.add(cur.target.id)
                        cur = cur.value
                    if isinstance(cur, ast.Name) and cur.id not in cur_shadowed:
                        names.add(cur.id)
                    out: set[str] = set()
                    for n in names:
                        out.update(_alias_members(n))
                    return out

                def _expr_adds_json(expr: ast.AST, cur_jlits: set, cur_shadowed: frozenset) -> str:
                    cur = expr
                    while isinstance(cur, ast.NamedExpr):
                        cur = cur.target
                    if isinstance(cur, ast.Constant):
                        return "yes" if cur.value == "--json" else "no"
                    if isinstance(cur, ast.Name) and cur.id not in cur_shadowed:
                        if any(jv == cur.id and jvp is None for (jv, jvp, _jvl) in cur_jlits):
                            return "yes"
                        return "unknown"
                    if isinstance(cur, ast.Subscript) and isinstance(cur.value, ast.Name) and cur.value.id not in cur_shadowed:
                        if _flag_set_matches_arg(cur, cur_jlits):
                            return "yes"
                        return "unknown"
                    return "unknown"

                def _expr_may_produce_json_seq(expr: ast.AST, src_map: dict[str, int], cur_jlits: set, cur_shadowed: frozenset) -> bool:
                    stack: list[ast.AST] = [expr]
                    while stack:
                        cur = stack.pop()
                        while isinstance(cur, ast.NamedExpr):
                            cur = cur.target
                        if isinstance(cur, ast.Constant):
                            continue
                        if isinstance(cur, ast.Name):
                            if cur.id in cur_shadowed:
                                continue
                            if any(jv == cur.id for (jv, _jvp, _jvl) in cur_jlits) or any(f == cur.id for (_p, f, _vp, _vl) in ens_json_pairs):
                                return True
                            bg = src_map.get(cur.id)
                            if bg is not None and bg in indeterminate_lists:
                                return True
                            continue
                        if isinstance(cur, (ast.List, ast.Tuple)):
                            for elt in cur.elts:
                                if isinstance(elt, ast.Starred):
                                    stack.append(elt.value)
                                elif _expr_adds_json(elt, cur_jlits, cur_shadowed) != "no":
                                    return True
                            continue
                        if isinstance(cur, (ast.IfExp, ast.BoolOp)):
                            stack.extend(_collect_branch_exprs(cur))
                            continue
                        if isinstance(cur, ast.Subscript):
                            stack.append(cur.value)
                            continue
                        if isinstance(cur, ast.Call):
                            if isinstance(cur.func, ast.Attribute) and cur.func.attr == "copy" and not cur.args and not cur.keywords:
                                stack.append(cur.func.value)
                                continue
                            if isinstance(cur.func, ast.Name) and cur.func.id in ("list", "tuple") and len(cur.args) == 1 and not cur.keywords:
                                stack.append(cur.args[0])
                                continue
                            if isinstance(cur.func, ast.Attribute) and cur.func.attr in ("add_parser", "add_subparsers", "add_argument_group", "add_mutually_exclusive_group", "add_argument"):
                                continue
                            return True
                        if isinstance(cur, ast.BinOp):
                            if isinstance(cur.op, ast.Add):
                                def _is_known_seq(op_n: ast.AST) -> bool:
                                    return isinstance(op_n, (ast.List, ast.Tuple)) or (
                                        isinstance(op_n, ast.Name) and op_n.id not in cur_shadowed and src_map.get(op_n.id) in known_seq_gids
                                    )
                                if _is_known_seq(cur.left) and _is_known_seq(cur.right):
                                    stack.append(cur.left)
                                    stack.append(cur.right)
                                    continue
                                return True
                            if isinstance(cur.op, ast.Mult):
                                if isinstance(cur.left, (ast.List, ast.Tuple)) and isinstance(cur.right, ast.Constant) and isinstance(cur.right.value, int):
                                    stack.append(cur.left)
                                    continue
                                if isinstance(cur.right, (ast.List, ast.Tuple)) and isinstance(cur.left, ast.Constant) and isinstance(cur.left.value, int):
                                    stack.append(cur.right)
                                    continue
                                return True
                            return True
                        return True
                    return False

                def _arg_refs_indeterminate_list(arg_expr: ast.AST, cur_shadowed: frozenset) -> bool:
                    stack: list[ast.AST] = [arg_expr]
                    while stack:
                        cur = _simplify_branch_expr(stack.pop())
                        while isinstance(cur, ast.NamedExpr):
                            cur = cur.target
                        if isinstance(cur, ast.Name):
                            if cur.id not in cur_shadowed and cur.id in indeterminate_scalars:
                                return True
                            continue
                        if isinstance(cur, (ast.IfExp, ast.BoolOp)):
                            for br in _collect_branch_exprs(cur):
                                if isinstance(br, ast.Constant):
                                    if br.value == "--json":
                                        return True
                                elif isinstance(br, ast.Name):
                                    if br.id not in cur_shadowed and (
                                        br.id in indeterminate_scalars
                                        or any(jv == br.id for (jv, _jvp, _jvl) in json_lits)
                                        or any(f == br.id for (_p, f, _vp, _vl) in ens_json_pairs)
                                        or list_aliases.get(br.id) in indeterminate_lists
                                    ):
                                        return True
                                elif _expr_may_produce_json_seq(br, list_aliases, json_lits, cur_shadowed):
                                    return True
                            continue
                        if isinstance(cur, ast.Starred):
                            sv = _simplify_branch_expr(cur.value)
                            while isinstance(sv, ast.NamedExpr):
                                sv = sv.target
                            if isinstance(sv, ast.Name):
                                if sv.id not in cur_shadowed and (list_aliases.get(sv.id) in indeterminate_lists or sv.id in indeterminate_scalars):
                                    return True
                            elif isinstance(sv, (ast.List, ast.Tuple)):
                                stack.extend(sv.elts)
                            elif _expr_may_produce_json_seq(sv, list_aliases, json_lits, cur_shadowed):
                                return True
                            continue
                        if isinstance(cur, ast.Subscript):
                            if isinstance(cur.value, ast.Name):
                                if cur.value.id not in cur_shadowed:
                                    if list_aliases.get(cur.value.id) in indeterminate_lists:
                                        return True
                                    if _const_int_index(cur.slice) is None and _expr_may_produce_json_seq(cur.value, list_aliases, json_lits, cur_shadowed):
                                        return True
                            elif _expr_may_produce_json_seq(cur.value, list_aliases, json_lits, cur_shadowed):
                                return True
                            continue
                        if not isinstance(cur, ast.Constant) and _expr_may_produce_json_seq(cur, list_aliases, json_lits, cur_shadowed):
                            return True
                    return False

                def _arg_is_cond_flag(arg_expr: ast.AST, cur_shadowed: frozenset) -> bool:
                    cur = _simplify_branch_expr(arg_expr)
                    while isinstance(cur, ast.NamedExpr):
                        cur = cur.target
                    if isinstance(cur, ast.Name):
                        return cur.id not in cur_shadowed and cur.id in cond_flags
                    if isinstance(cur, ast.Starred):
                        sv = _simplify_branch_expr(cur.value)
                        while isinstance(sv, ast.NamedExpr):
                            sv = sv.target
                        if isinstance(sv, ast.Name):
                            return sv.id not in cur_shadowed and sv.id in cond_flags
                        if isinstance(sv, (ast.List, ast.Tuple)):
                            return any(_arg_is_cond_flag(e, cur_shadowed) for e in sv.elts)
                        return False
                    if isinstance(cur, ast.Subscript) and isinstance(cur.value, ast.Name):
                        return cur.value.id not in cur_shadowed and cur.value.id in cond_flags
                    return False

                def _mutate_list_append_extend(members: set[str], elts, rhs_expr, cur_jlits: set, cur_shadowed: frozenset, is_cond_mut: bool = False) -> None:
                    nonlocal json_lits, ens_json_pairs
                    gids = {list_aliases[m] for m in members if m in list_aliases}
                    gid = next(iter(gids)) if len(gids) == 1 else None
                    if (gid is not None and gid in may_alias_groups) or is_cond_mut:
                        if gid is not None:
                            list_lengths[gid] = None
                            indeterminate_lists.add(gid)
                        cond_flags.update(members)
                        return
                    cur_len = list_lengths.get(gid) if gid is not None else None
                    if elts is not None:
                        new_len = (cur_len + len(elts)) if cur_len is not None else None
                        json_lits = {(jv, jvp, new_len if jv in members else jvl) for (jv, jvp, jvl) in json_lits}
                        ens_json_pairs = {(p, f, vp, new_len if f in members else vl) for (p, f, vp, vl) in ens_json_pairs}
                        for off, elt in enumerate(elts):
                            kind = _expr_adds_json(elt, cur_jlits, cur_shadowed)
                            if kind == "yes":
                                elt_is_cond = _arg_is_cond_flag(elt, cur_shadowed)
                                pos = (cur_len + off) if cur_len is not None else -1
                                for m in members:
                                    json_lits.add((m, pos, new_len))
                                if elt_is_cond:
                                    cond_flags.update(members)
                                    if gid is not None:
                                        indeterminate_lists.add(gid)
                                elif pos < 0 and gid is not None:
                                    indeterminate_lists.add(gid)
                            elif kind == "unknown" and gid is not None:
                                indeterminate_lists.add(gid)
                        if gid is not None:
                            list_lengths[gid] = new_len
                    else:
                        cur_rhs = rhs_expr
                        while isinstance(cur_rhs, ast.NamedExpr):
                            cur_rhs = cur_rhs.target
                        if isinstance(cur_rhs, ast.Name) and cur_rhs.id not in cur_shadowed:
                            rhs_gid = list_aliases.get(cur_rhs.id)
                            rhs_len = list_lengths.get(rhs_gid) if rhs_gid is not None else None
                            rhs_entries = [(jvp, jvl) for (jv, jvp, jvl) in cur_jlits if jv == cur_rhs.id and jvp is not None]
                            if (
                                cur_len is not None
                                and rhs_gid is not None
                                and rhs_len is not None
                                and rhs_gid not in indeterminate_lists
                                and all(jvp >= 0 for (jvp, _jvl) in rhs_entries)
                            ):
                                new_len = cur_len + rhs_len
                                json_lits = {(jv, jvp, new_len if jv in members else jvl) for (jv, jvp, jvl) in json_lits}
                                ens_json_pairs = {(p, f, vp, new_len if f in members else vl) for (p, f, vp, vl) in ens_json_pairs}
                                for (jvp, _jvl) in rhs_entries:
                                    for m in members:
                                        json_lits.add((m, cur_len + jvp, new_len))
                                if cur_rhs.id in cond_flags:
                                    cond_flags.update(members)
                                    if gid is not None:
                                        indeterminate_lists.add(gid)
                                if gid is not None:
                                    list_lengths[gid] = new_len
                                return
                            json_lits = {(jv, jvp, None if jv in members else jvl) for (jv, jvp, jvl) in json_lits}
                            ens_json_pairs = {(p, f, vp, None if f in members else vl) for (p, f, vp, vl) in ens_json_pairs}
                            if gid is not None:
                                list_lengths[gid] = None
                            if rhs_entries:
                                for m in members:
                                    json_lits.add((m, -1, None))
                                if cur_rhs.id in cond_flags:
                                    cond_flags.update(members)
                                if gid is not None:
                                    indeterminate_lists.add(gid)
                            if gid is not None and (rhs_gid is None or rhs_gid in indeterminate_lists or rhs_len is None or cur_len is None):
                                indeterminate_lists.add(gid)
                        else:
                            json_lits = {(jv, jvp, None if jv in members else jvl) for (jv, jvp, jvl) in json_lits}
                            ens_json_pairs = {(p, f, vp, None if f in members else vl) for (p, f, vp, vl) in ens_json_pairs}
                            if isinstance(cur_rhs, (ast.List, ast.Tuple)):
                                has_any_json = False
                                has_cond_json = False
                                for elt in cur_rhs.elts:
                                    if isinstance(elt, ast.Starred):
                                        if isinstance(elt.value, ast.Name) and elt.value.id not in cur_shadowed and any(jv == elt.value.id and jvp is not None for (jv, jvp, _jvl) in cur_jlits):
                                            has_any_json = True
                                            if elt.value.id in cond_flags:
                                                has_cond_json = True
                                    elif _expr_adds_json(elt, cur_jlits, cur_shadowed) == "yes":
                                        has_any_json = True
                                        if _arg_is_cond_flag(elt, cur_shadowed):
                                            has_cond_json = True
                                if has_any_json:
                                    for m in members:
                                        json_lits.add((m, -1, None))
                                    if has_cond_json:
                                        cond_flags.update(members)
                            if gid is not None:
                                list_lengths[gid] = None
                                indeterminate_lists.add(gid)

                def _update_list_alias(target_names: list[str], rhs_expr: ast.AST | None, base_aliases: dict[str, int] | None = None) -> None:
                    nonlocal next_alias_gid
                    src_map = base_aliases if base_aliases is not None else list_aliases
                    if rhs_expr is not None:
                        branches = _collect_branch_exprs(rhs_expr)
                        if len(branches) > 1:
                            # Conditional alias expression (`alias = flags if enabled else []`,
                            # `alias = enabled and flags`, `alias = flags[:] or other`): link all
                            # referenced list variables with targets in a may-alias group and preserve
                            # uncertainty whenever any branch may yield `--json`.
                            involved: set[str] = set()
                            was_indet_b = False
                            is_indet_s = False
                            for raw_b in branches:
                                b = _simplify_branch_expr(raw_b)
                                if isinstance(b, ast.Name):
                                    if b.id in indeterminate_scalars or any(jv == b.id and jvp is None for (jv, jvp, _jvl) in json_lits):
                                        is_indet_s = True
                                    if any(jv == b.id for (jv, _jvp, _jvl) in json_lits) or any(f == b.id for (_p, f, _vp, _vl) in ens_json_pairs):
                                        was_indet_b = True
                                    if b.id in src_map:
                                        bg = src_map[b.id]
                                        if bg in indeterminate_lists:
                                            was_indet_b = True
                                        involved.update(u for u, gu in src_map.items() if gu == bg)
                                        involved.add(b.id)
                                elif isinstance(b, (ast.List, ast.Tuple)):
                                    if _expr_may_produce_json_seq(b, src_map, json_lits, frozenset()):
                                        was_indet_b = True
                                elif isinstance(b, ast.Constant):
                                    if b.value == "--json":
                                        is_indet_s = True
                                elif isinstance(b, ast.Subscript):
                                    if isinstance(b.slice, ast.Slice):
                                        if _expr_may_produce_json_seq(b.value, src_map, json_lits, frozenset()):
                                            was_indet_b = True
                                    else:
                                        if isinstance(b.value, ast.Name):
                                            bg = src_map.get(b.value.id)
                                            if (bg is not None and bg in indeterminate_lists) or _flag_set_matches_arg(b, json_lits):
                                                is_indet_s = True
                                            if _const_int_index(b.slice) is None and _expr_may_produce_json_seq(b.value, src_map, json_lits, frozenset()):
                                                is_indet_s = True
                                                was_indet_b = True
                                        elif _expr_may_produce_json_seq(b.value, src_map, json_lits, frozenset()):
                                            is_indet_s = True
                                            was_indet_b = True
                                else:
                                    if _expr_may_produce_json_seq(b, src_map, json_lits, frozenset()):
                                        was_indet_b = True
                                        is_indet_s = True
                            mgid = next_alias_gid
                            next_alias_gid += 1
                            if involved:
                                involved.update(target_names)
                                for iv in involved:
                                    list_aliases[iv] = mgid
                                may_alias_groups.add(mgid)
                                list_lengths[mgid] = None
                                if was_indet_b:
                                    indeterminate_lists.add(mgid)
                            else:
                                has_any_seq = was_indet_b or any(isinstance(b, (ast.List, ast.Tuple)) for b in branches)
                                for tname in target_names:
                                    if has_any_seq:
                                        list_aliases[tname] = mgid
                                    else:
                                        list_aliases.pop(tname, None)
                                if has_any_seq:
                                    list_lengths[mgid] = None
                                    if was_indet_b:
                                        indeterminate_lists.add(mgid)
                            for tname in target_names:
                                if is_indet_s:
                                    indeterminate_scalars.add(tname)
                                else:
                                    indeterminate_scalars.discard(tname)
                            return
                        rhs_expr = branches[0]
                    new_gid = None
                    is_indet_scalar = False
                    if isinstance(rhs_expr, (ast.List, ast.Tuple)):
                        new_gid = next_alias_gid
                        next_alias_gid += 1
                        known_seq_gids.add(new_gid)
                        has_star = any(isinstance(e, ast.Starred) for e in rhs_expr.elts)
                        list_lengths[new_gid] = None if has_star else len(rhs_expr.elts)
                        has_indet_elt = False
                        for raw_e in rhs_expr.elts:
                            e = _simplify_branch_expr(raw_e)
                            if isinstance(e, ast.Name) and (
                                e.id in indeterminate_scalars
                                or src_map.get(e.id) in indeterminate_lists
                                or any(jv == e.id and jvp is not None for (jv, jvp, _jvl) in json_lits)
                                or any(f == e.id and vp is not None for (_p, f, vp, _vl) in ens_json_pairs)
                            ):
                                has_indet_elt = True
                            elif isinstance(e, ast.Starred):
                                esv = _simplify_branch_expr(e.value)
                                if (isinstance(esv, ast.Name) and src_map.get(esv.id) in indeterminate_lists) or (
                                    not isinstance(esv, (ast.Name, ast.List, ast.Tuple)) and _expr_may_produce_json_seq(esv, src_map, json_lits, frozenset())
                                ):
                                    has_indet_elt = True
                            elif isinstance(e, ast.Subscript):
                                if (isinstance(e.value, ast.Name) and src_map.get(e.value.id) in indeterminate_lists) or (
                                    (_const_int_index(e.slice) is None or not isinstance(e.value, ast.Name))
                                    and _expr_may_produce_json_seq(e.value, src_map, json_lits, frozenset())
                                ):
                                    has_indet_elt = True
                            elif not isinstance(e, (ast.Constant, ast.Name)):
                                if _arg_refs_indeterminate_list(e, frozenset()):
                                    has_indet_elt = True
                        if has_star or has_indet_elt:
                            indeterminate_lists.add(new_gid)
                    elif isinstance(rhs_expr, ast.Name):
                        if rhs_expr.id in indeterminate_scalars:
                            is_indet_scalar = True
                        if rhs_expr.id in src_map:
                            new_gid = src_map[rhs_expr.id]
                        else:
                            new_gid = next_alias_gid
                            next_alias_gid += 1
                            list_lengths[new_gid] = None
                            list_aliases[rhs_expr.id] = new_gid
                    elif isinstance(rhs_expr, ast.Subscript):
                        if isinstance(rhs_expr.slice, ast.Slice):
                            if _expr_may_produce_json_seq(rhs_expr.value, src_map, json_lits, frozenset()):
                                new_gid = next_alias_gid
                                next_alias_gid += 1
                                list_lengths[new_gid] = None
                                indeterminate_lists.add(new_gid)
                        elif isinstance(rhs_expr.value, ast.Name):
                            sgid = src_map.get(rhs_expr.value.id)
                            if (sgid is not None and sgid in indeterminate_lists) or (
                                _const_int_index(rhs_expr.slice) is None
                                and _expr_may_produce_json_seq(rhs_expr.value, src_map, json_lits, frozenset())
                            ):
                                is_indet_scalar = True
                        elif _expr_may_produce_json_seq(rhs_expr.value, src_map, json_lits, frozenset()):
                            is_indet_scalar = True
                    elif rhs_expr is not None and not isinstance(rhs_expr, ast.Constant):
                        if _expr_may_produce_json_seq(rhs_expr, src_map, json_lits, frozenset()):
                            new_gid = next_alias_gid
                            next_alias_gid += 1
                            list_lengths[new_gid] = None
                            indeterminate_lists.add(new_gid)
                            is_indet_scalar = True
                    for tname in target_names:
                        if is_indet_scalar:
                            indeterminate_scalars.add(tname)
                        else:
                            indeterminate_scalars.discard(tname)
                        if new_gid is not None:
                            list_aliases[tname] = new_gid
                        else:
                            list_aliases.pop(tname, None)

                def _expr_may_contain_ens_seq(
                    expr: ast.AST | None,
                    cur_ens: set[str],
                    cur_gws: set[str],
                    cur_shadowed: frozenset,
                    base_seq_pos: dict[str, set[int]] | None = None,
                    base_bound_add: dict[str, str | None] | None = None,
                ) -> bool:
                    if expr is None:
                        return False
                    seq_map = base_seq_pos if base_seq_pos is not None else ens_seq_pos
                    badd_set = base_bound_add if base_bound_add is not None else bound_ens_add
                    stack: list[ast.AST] = [expr]
                    steps = 0
                    while stack and steps < 128:
                        steps += 1
                        cur = _simplify_branch_expr(stack.pop())
                        while isinstance(cur, ast.NamedExpr):
                            cur = cur.target
                        if isinstance(cur, ast.Name):
                            if cur.id not in cur_shadowed and (cur.id in cur_ens or cur.id in seq_map or cur.id in badd_set):
                                return True
                            continue
                        if isinstance(cur, ast.Attribute) and cur.attr in ("add_argument", "add_argument_group", "add_mutually_exclusive_group"):
                            stack.append(cur.value)
                            continue
                        if _is_ensure_parser_expr(cur, cur_gws, cur_ens):
                            return True
                        if isinstance(cur, (ast.List, ast.Tuple, ast.Set)):
                            stack.extend(cur.elts)
                            continue
                        if isinstance(cur, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
                            stack.append(cur.elt)
                            for gen in cur.generators:
                                stack.append(gen.iter)
                            continue
                        if isinstance(cur, ast.DictComp):
                            stack.append(cur.value)
                            for gen in cur.generators:
                                stack.append(gen.iter)
                            continue
                        if isinstance(cur, ast.Dict):
                            stack.extend(v for v in cur.values if v is not None)
                            continue
                        if isinstance(cur, ast.Starred):
                            stack.append(cur.value)
                            continue
                        if isinstance(cur, (ast.IfExp, ast.BoolOp)):
                            stack.extend(_collect_branch_exprs(cur))
                            continue
                        if isinstance(cur, ast.Subscript):
                            stack.append(cur.value)
                            continue
                        if isinstance(cur, ast.BinOp):
                            stack.append(cur.left)
                            stack.append(cur.right)
                            continue
                        if isinstance(cur, ast.Call):
                            if isinstance(cur.func, ast.Attribute) and cur.func.attr == "copy" and not cur.args and not cur.keywords:
                                stack.append(cur.func.value)
                                continue
                            if isinstance(cur.func, ast.Name) and cur.func.id in ("list", "tuple") and len(cur.args) == 1 and not cur.keywords:
                                stack.append(cur.args[0])
                                continue
                            if id(cur) in call_result_snap and call_result_snap[id(cur)][2]:
                                return True
                            continue
                    return False

                def _update_ens_seq_binding(
                    target_names: list[str],
                    rhs_expr: ast.AST | None,
                    cur_ens: set[str],
                    cur_gws: set[str],
                    cur_cond_ens: set[str],
                    is_cond_bind: bool = False,
                    base_seq_pos: dict[str, set[int]] | None = None,
                    base_seq_cond: set[str] | None = None,
                    base_bound_add: dict[str, str | None] | None = None,
                ) -> None:
                    src_pos = base_seq_pos if base_seq_pos is not None else ens_seq_pos
                    src_cond = base_seq_cond if base_seq_cond is not None else ens_seq_cond
                    new_pos: set[int] = set()
                    is_c = is_cond_bind
                    if rhs_expr is not None:
                        branches = _collect_branch_exprs(rhs_expr)
                        if len(branches) > 1:
                            is_c = True
                        for raw_b in branches:
                            b = _simplify_branch_expr(raw_b)
                            if isinstance(b, ast.Name):
                                if b.id in src_pos:
                                    new_pos.update(src_pos[b.id])
                                    if b.id in src_cond:
                                        is_c = True
                            elif isinstance(b, (ast.List, ast.Tuple)):
                                seen_st = False
                                for ie, raw_elt in enumerate(b.elts):
                                    elt = _simplify_branch_expr(raw_elt)
                                    if isinstance(elt, ast.Starred):
                                        seen_st = True
                                        if _expr_may_contain_ens_seq(elt.value, cur_ens, cur_gws, frozenset(), src_pos, base_bound_add):
                                            new_pos.add(-1)
                                            is_c = True
                                        continue
                                    _eo_e = _is_ensure_parser_expr(elt, cur_gws, cur_ens) or (isinstance(elt, ast.Name) and elt.id in cur_ens) or (isinstance(elt, ast.Call) and id(elt) in call_result_snap and call_result_snap[id(elt)][2])
                                    if _eo_e:
                                        new_pos.add(-1 if seen_st else ie)
                                        if isinstance(elt, ast.Name) and elt.id in cur_cond_ens:
                                            is_c = True
                                    elif _expr_may_contain_ens_seq(elt, cur_ens, cur_gws, frozenset(), src_pos, base_bound_add):
                                        new_pos.add(-1)
                                        is_c = True
                            elif _expr_may_contain_ens_seq(b, cur_ens, cur_gws, frozenset(), src_pos, base_bound_add):
                                new_pos.add(-1)
                                is_c = True
                    for tname in target_names:
                        if is_cond_bind:
                            if new_pos:
                                ens_seq_pos.setdefault(tname, set()).update(new_pos)
                                ens_seq_cond.add(tname)
                            elif tname in ens_seq_pos:
                                ens_seq_cond.add(tname)
                        else:
                            if new_pos:
                                ens_seq_pos[tname] = set(new_pos)
                                if is_c:
                                    ens_seq_cond.add(tname)
                                else:
                                    ens_seq_cond.discard(tname)
                            else:
                                ens_seq_pos.pop(tname, None)
                                ens_seq_cond.discard(tname)

                for stmt, stmt_is_cond in stmts:
                    if isinstance(stmt, tuple):
                        tag = stmt[0]
                        if tag == "_unbind":
                            ens_json_pairs, json_lits = _apply_binding(stmt[1], None, gw_p, gw_sub, ens, ens_json_pairs, json_lits)
                            for _unb in stmt[1]:
                                cond_ens.discard(_unb)
                                cond_gw.discard(_unb)
                                cond_flags.discard(_unb)
                                list_aliases.pop(_unb, None)
                                indeterminate_scalars.discard(_unb)
                                ens_seq_pos.pop(_unb, None)
                                ens_seq_cond.discard(_unb)
                                bound_ens_add.pop(_unb, None)
                        elif tag == "_branch_save":
                            branch_stack.append((_snap_scope_state(), []))
                        elif tag == "_branch_arm_start":
                            if branch_stack:
                                _restore_scope_state(branch_stack[-1][0])
                        elif tag == "_branch_arm_end":
                            if branch_stack and not stmt[1]:
                                branch_stack[-1][1].append(_snap_scope_state())
                        elif tag == "_branch_join":
                            if branch_stack:
                                pre_st, arm_sts = branch_stack.pop()
                                if stmt[1]:
                                    arm_sts.append(pre_st)
                                _join_scope_states(arm_sts if arm_sts else [pre_st])
                        continue

                    events = _iter_expr_events_iterative(stmt)
                    call_recv_snap = {}
                    call_arg_snap = {}
                    call_result_snap = {}
                    active_call_recv_flags = {}
                    call_arg_recv_flags = {}
                    active_call_arg_ens_flags = {}
                    call_arg_ens_flags_snap = {}
                    call_arg_json_lits = {}
                    call_arg_cond_flags: dict = {}
                    call_arg_indet_list: dict = {}

                    def _expr_ownership(expr: ast.AST, cur_gwp: set[str], cur_gws: set[str], cur_ens: set[str]):
                        # Consult already-evaluated call results so nested calls
                        # like `mp.add_argument_group((mp:=ep))` preserve receiver
                        # ownership and captured flags from BEFORE their own arguments ran.
                        expr = _simplify_branch_expr(expr)
                        if isinstance(expr, ast.Call) and id(expr) in call_result_snap:
                            return call_result_snap[id(expr)]
                        if isinstance(expr, ast.Name):
                            return (
                                expr.id in cur_gwp,
                                expr.id in cur_gws,
                                expr.id in cur_ens,
                                expr.id if expr.id in cur_ens else None,
                                None,
                                expr.id in cond_ens,
                            )
                        if isinstance(expr, ast.NamedExpr):
                            return _expr_ownership(expr.target, cur_gwp, cur_gws, cur_ens)
                        if isinstance(expr, (ast.IfExp, ast.BoolOp)):
                            any_gwp = any_gws = any_ens = False
                            for br in _collect_branch_exprs(expr):
                                if br is expr or isinstance(br, (ast.IfExp, ast.BoolOp)):
                                    continue
                                b_gwp, b_gws, b_ens, _br, _bf, _bec = _expr_ownership(br, cur_gwp, cur_gws, cur_ens)
                                if b_gwp:
                                    any_gwp = True
                                if b_gws:
                                    any_gws = True
                                if b_ens:
                                    any_ens = True
                            if any_gwp or any_gws or any_ens:
                                return (any_gwp, any_gws, any_ens, None, None, True)
                        if isinstance(expr, ast.Subscript):
                            sv = _simplify_branch_expr(expr.value)
                            while isinstance(sv, ast.NamedExpr):
                                sv = sv.target
                            if isinstance(sv, ast.Name) and sv.id in ens_seq_pos:
                                sub_idx = _const_int_index(_simplify_branch_expr(expr.slice))
                                ep_positions = ens_seq_pos[sv.id]
                                sgid = list_aliases.get(sv.id)
                                slen = list_lengths.get(sgid) if sgid is not None else None
                                is_seq_c = (sv.id in ens_seq_cond) or (sgid is not None and sgid in indeterminate_lists)
                                if sub_idx is not None:
                                    norm_idx = (slen + sub_idx) if (sub_idx < 0 and slen is not None) else sub_idx
                                    if norm_idx in ep_positions:
                                        return (False, False, True, None, None, is_seq_c)
                                    if -1 in ep_positions or (sub_idx < 0 and slen is None):
                                        return (False, False, True, None, None, True)
                                else:
                                    return (False, False, True, None, None, True)
                            elif _expr_may_contain_ens_seq(sv, cur_ens, cur_gws, frozenset()):
                                return (False, False, True, None, None, True)
                        is_ens = _is_ensure_parser_expr(expr, cur_gws, cur_ens)
                        ens_root = _ensure_root_var(expr, cur_ens) if is_ens else None
                        is_cond_e = (ens_root in cond_ens) if ens_root is not None else False
                        if not is_cond_e and is_ens and isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
                            rv = expr.func.value
                            if isinstance(rv, ast.Name) and rv.id in cond_gw:
                                is_cond_e = True
                        return (
                            False,
                            False,
                            is_ens,
                            ens_root,
                            None,
                            is_cond_e,
                        )

                    def _rhs_is_cond_ownership(rhs_expr: ast.AST | None, shadowed_names: frozenset) -> tuple[bool, bool, bool]:
                        if rhs_expr is None:
                            return False, False, False
                        cur = _simplify_branch_expr(rhs_expr)
                        if isinstance(cur, ast.Call) and id(cur) in call_result_snap:
                            r_gwp, r_gws, r_ens, _r_root, _r_flags, r_ec = call_result_snap[id(cur)]
                            return bool(r_ec), bool(r_ec and (r_gwp or r_gws)), False
                        while isinstance(cur, ast.NamedExpr):
                            cur = cur.target
                        if isinstance(cur, ast.Name) and cur.id not in shadowed_names:
                            return cur.id in cond_ens, cur.id in cond_gw, cur.id in cond_flags
                        if isinstance(cur, (ast.List, ast.Tuple)):
                            elem_cond = any(_arg_is_cond_flag(elt, shadowed_names) for elt in cur.elts)
                            return False, False, elem_cond
                        if isinstance(cur, ast.Subscript):
                            sub_e_cond = False
                            _sub_eo = _expr_ownership(cur, gw_p, gw_sub, ens)
                            if _sub_eo[2] and _sub_eo[5]:
                                sub_e_cond = True
                            sub_f_cond = isinstance(cur.value, ast.Name) and cur.value.id not in shadowed_names and cur.value.id in cond_flags
                            return sub_e_cond, False, sub_f_cond
                        if isinstance(cur, ast.Call) and isinstance(cur.func, ast.Attribute):
                            rv = cur.func.value
                            while isinstance(rv, ast.NamedExpr):
                                rv = rv.target
                            if isinstance(rv, ast.Name) and rv.id not in shadowed_names:
                                return (rv.id in cond_ens or rv.id in cond_gw), (rv.id in cond_gw), False
                        return False, False, False

                    def _merge_binding_into_scope(
                        tgt_names: list[str],
                        tmp_gwp: set[str],
                        tmp_gws: set[str],
                        tmp_ens: set[str],
                        tmp_pairs: set,
                        tmp_jlits: set,
                        is_cond_bind: bool,
                        rhs_cond_ens: bool,
                        rhs_cond_gw: bool,
                        rhs_cond_flag: bool,
                    ) -> None:
                        nonlocal ens_json_pairs, json_lits
                        for name in tgt_names:
                            old_gwp = name in gw_p
                            old_gws = name in gw_sub
                            old_ens = name in ens
                            old_c_ens = name in cond_ens
                            old_c_gw = name in cond_gw
                            old_c_flag = name in cond_flags
                            new_gwp = name in tmp_gwp
                            new_gws = name in tmp_gws
                            new_ens = name in tmp_ens
                            old_name_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if p == name or f == name}
                            new_name_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in tmp_pairs if p == name or f == name}
                            old_name_jlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv == name}
                            new_name_jlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in tmp_jlits if jv == name}
                            if is_cond_bind:
                                if old_gwp or new_gwp:
                                    gw_p.add(name)
                                    if old_gwp != new_gwp or old_c_gw or rhs_cond_gw:
                                        cond_gw.add(name)
                                if old_gws or new_gws:
                                    gw_sub.add(name)
                                    if old_gws != new_gws or old_c_gw or rhs_cond_gw:
                                        cond_gw.add(name)
                                if old_ens or new_ens:
                                    ens.add(name)
                                    if old_ens != new_ens or old_c_ens or rhs_cond_ens:
                                        cond_ens.add(name)
                                ens_json_pairs.update(new_name_pairs)
                                json_lits.update(new_name_jlits)
                                if old_name_pairs != new_name_pairs or old_name_jlits != new_name_jlits or old_c_flag or rhs_cond_flag:
                                    if old_name_pairs or new_name_pairs or old_name_jlits or new_name_jlits:
                                        cond_flags.add(name)
                            else:
                                gw_p.discard(name)
                                gw_sub.discard(name)
                                ens.discard(name)
                                cond_ens.discard(name)
                                cond_gw.discard(name)
                                cond_flags.discard(name)
                                ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if p != name and f != name}
                                json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv != name}
                                if new_gwp:
                                    gw_p.add(name)
                                    if rhs_cond_gw:
                                        cond_gw.add(name)
                                if new_gws:
                                    gw_sub.add(name)
                                    if rhs_cond_gw:
                                        cond_gw.add(name)
                                if new_ens:
                                    ens.add(name)
                                    if rhs_cond_ens:
                                        cond_ens.add(name)
                                ens_json_pairs.update(new_name_pairs)
                                json_lits.update(new_name_jlits)
                                if rhs_cond_flag and (new_name_pairs or new_name_jlits):
                                    cond_flags.add(name)

                    def _bound_ens_add_root(
                        rhs_expr: ast.AST | None,
                        cur_gwp: set[str],
                        cur_gws: set[str],
                        cur_ens: set[str],
                        cur_shadowed: frozenset,
                        cur_badd: dict[str, str | None] | None = None,
                        base_seq_pos: dict[str, set[int]] | None = None,
                    ) -> tuple[bool, str | None]:
                        if rhs_expr is None:
                            return False, None
                        bmap = cur_badd if cur_badd is not None else bound_ens_add
                        branches = _collect_branch_exprs(rhs_expr)
                        found = False
                        roots: set[str | None] = set()
                        for raw_b in branches:
                            b = _simplify_branch_expr(raw_b)
                            while isinstance(b, ast.NamedExpr):
                                b = b.target
                            if isinstance(b, ast.Name) and b.id not in cur_shadowed and b.id in bmap:
                                found = True
                                roots.add(bmap[b.id])
                            elif isinstance(b, ast.Attribute) and b.attr == "add_argument":
                                eo_b = _expr_ownership(b.value, cur_gwp, cur_gws, cur_ens)
                                if eo_b[2] or _expr_may_contain_ens_seq(
                                    b.value, cur_ens, cur_gws, cur_shadowed, base_seq_pos, bmap
                                ):
                                    found = True
                                    roots.add(eo_b[3] if eo_b[2] else None)
                        if not found:
                            return False, None
                        return True, (next(iter(roots)) if len(roots) == 1 else None)

                    # Process walrus (:=) bindings, receiver snapshots, per-arg
                    # snapshots, and calls in exact left-to-right evaluation order.
                    for ev_kind, ev_node, shadowed, ev_cond in events:
                        eff_is_cond = stmt_is_cond or ev_cond
                        eff_gwp = gw_p - shadowed
                        eff_gws = gw_sub - shadowed
                        eff_ens = ens - shadowed
                        eff_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if p not in shadowed and f not in shadowed}
                        eff_jlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv not in shadowed}
                        if ev_kind == "named":
                            # Evaluate RHS against unshadowed names, bind target in enclosing scope.
                            tgt_names = _extract_target_names(ev_node.target)
                            tmp_gwp, tmp_gws, tmp_ens, tmp_pairs, tmp_jlits = (
                                set(eff_gwp), set(eff_gws), set(eff_ens), set(eff_pairs), set(eff_jlits)
                            )
                            ev_rhs = _simplify_branch_expr(ev_node.value)
                            rhs_ce, rhs_cg, rhs_cf = _rhs_is_cond_ownership(ev_rhs, shadowed)
                            if isinstance(ev_rhs, ast.Call) and id(ev_rhs) in call_result_snap:
                                r_gwp, r_gws, r_ens, r_root, r_flags, r_ec = call_result_snap[id(ev_rhs)]
                                rhs_ce = rhs_ce or bool(r_ec)
                                for name in tgt_names:
                                    tmp_gwp.discard(name); tmp_gws.discard(name); tmp_ens.discard(name)
                                    tmp_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in tmp_pairs if p != name and f != name}
                                    tmp_jlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in tmp_jlits if jv != name}
                                    if r_gwp: tmp_gwp.add(name)
                                    if r_gws: tmp_gws.add(name)
                                    if r_ens: tmp_ens.add(name)
                                    if r_flags is not None:
                                        for (f, vp, vl) in r_flags:
                                            if f != name:
                                                tmp_pairs.add((name, f, vp, vl))
                                    elif r_root is not None:
                                        for (p, f, vp, vl) in eff_pairs:
                                            if p == r_root and f != name:
                                                tmp_pairs.add((name, f, vp, vl))
                            else:
                                tmp_pairs, tmp_jlits = _apply_binding(tgt_names, ev_rhs, tmp_gwp, tmp_gws, tmp_ens, tmp_pairs, tmp_jlits)
                                if isinstance(ev_rhs, (ast.Subscript, ast.IfExp, ast.BoolOp)):
                                    _sub_eo = _expr_ownership(ev_rhs, eff_gwp, eff_gws, eff_ens)
                                    if _sub_eo[0]:
                                        rhs_cg = rhs_cg or bool(_sub_eo[5])
                                        for name in tgt_names:
                                            tmp_gwp.add(name)
                                    if _sub_eo[1]:
                                        rhs_cg = rhs_cg or bool(_sub_eo[5])
                                        for name in tgt_names:
                                            tmp_gws.add(name)
                                    if _sub_eo[2]:
                                        rhs_ce = rhs_ce or bool(_sub_eo[5])
                                        for name in tgt_names:
                                            tmp_ens.add(name)
                            _merge_binding_into_scope(
                                tgt_names,
                                tmp_gwp,
                                tmp_gws,
                                tmp_ens,
                                tmp_pairs,
                                tmp_jlits,
                                ev_cond,
                                rhs_ce,
                                rhs_cg,
                                rhs_cf,
                            )
                            if not ev_cond:
                                _update_list_alias(
                                    tgt_names,
                                    None if (isinstance(ev_rhs, ast.Name) and ev_rhs.id in shadowed) else ev_rhs,
                                )
                                _update_ens_seq_binding(tgt_names, ev_rhs, eff_ens, eff_gws, cond_ens, False)
                                _is_badd, _badd_root = _bound_ens_add_root(ev_rhs, eff_gwp, eff_gws, eff_ens, shadowed)
                                for _tn in tgt_names:
                                    if _is_badd:
                                        bound_ens_add[_tn] = _badd_root
                                    else:
                                        bound_ens_add.pop(_tn, None)
                                _update_active_flag_sets(
                                    [active_call_recv_flags, active_call_arg_ens_flags],
                                    tgt_names,
                                    ev_rhs,
                                    shadowed,
                                )
                            else:
                                _update_ens_seq_binding(tgt_names, ev_node.value, eff_ens, eff_gws, cond_ens, True)
                                _is_badd, _badd_root = _bound_ens_add_root(ev_node.value, eff_gwp, eff_gws, eff_ens, shadowed)
                                if _is_badd:
                                    for _tn in tgt_names:
                                        bound_ens_add[_tn] = _badd_root if (_tn not in bound_ens_add or bound_ens_add[_tn] == _badd_root) else None
                                # Conditional walrus alias rebinding (`enabled and (alias := flags)`):
                                # merge existing and new list alias groups into a may-alias group.
                                involved: set[str] = set()
                                was_indet_a = False
                                for tn in tgt_names:
                                    if tn in list_aliases:
                                        if list_aliases[tn] in indeterminate_lists:
                                            was_indet_a = True
                                        involved.update(_alias_members(tn))
                                for rb in _collect_branch_exprs(ev_node.value):
                                    if isinstance(rb, ast.Name) and rb.id not in shadowed:
                                        if rb.id in list_aliases:
                                            if list_aliases[rb.id] in indeterminate_lists:
                                                was_indet_a = True
                                            involved.update(_alias_members(rb.id))
                                        elif involved:
                                            involved.add(rb.id)
                                    if _expr_may_produce_json_seq(rb, list_aliases, eff_jlits, shadowed):
                                        was_indet_a = True
                                if involved or was_indet_a:
                                    involved.update(tgt_names)
                                    mgid = next_alias_gid
                                    next_alias_gid += 1
                                    for iv in involved:
                                        list_aliases[iv] = mgid
                                    list_lengths[mgid] = None
                                    may_alias_groups.add(mgid)
                                    if was_indet_a:
                                        indeterminate_lists.add(mgid)
                            continue

                        if ev_kind == "call_recv":
                            if isinstance(ev_node.func, ast.Attribute):
                                recv = ev_node.func.value
                                r_gwp, r_gws, r_ens, r_root, r_flags, r_ec = _expr_ownership(recv, eff_gwp, eff_gws, eff_ens)
                                call_recv_snap[id(ev_node)] = (r_gwp, r_gws, r_ens, r_root, eff_pairs, r_flags, r_ec)
                                if r_ens:
                                    if r_flags is not None:
                                        active_call_recv_flags[id(ev_node)] = set(r_flags)
                                    elif r_root is not None:
                                        active_call_recv_flags[id(ev_node)] = {
                                            (f, vp, vl) for (p, f, vp, vl) in eff_pairs if p == r_root
                                        }
                            continue

                        if ev_kind == "call_arg":
                            owner_call, arg_key, arg_node = ev_node
                            a_gwp, a_gws, a_ens, a_root, a_flags, a_ec = _expr_ownership(arg_node, eff_gwp, eff_gws, eff_ens)
                            call_arg_snap[(id(owner_call), arg_key)] = (a_gwp, a_gws, a_ens, a_root, eff_pairs, a_flags, a_ec)
                            call_arg_json_lits[(id(owner_call), arg_key)] = set(eff_jlits)
                            call_arg_cond_flags[(id(owner_call), arg_key)] = _arg_is_cond_flag(arg_node, shadowed)
                            call_arg_indet_list[(id(owner_call), arg_key)] = _arg_refs_indeterminate_list(arg_node, shadowed)
                            if id(owner_call) in active_call_recv_flags:
                                call_arg_recv_flags[(id(owner_call), arg_key)] = {
                                    (f, vp, vl)
                                    for (f, vp, vl) in active_call_recv_flags[id(owner_call)]
                                    if f not in shadowed
                                }
                            for (oc_id, ens_ak), fset in list(active_call_arg_ens_flags.items()):
                                if oc_id == id(owner_call):
                                    call_arg_ens_flags_snap[(oc_id, ens_ak, arg_key)] = {
                                        (f, vp, vl) for (f, vp, vl) in fset if f not in shadowed
                                    }
                            if a_ens:
                                if a_flags is not None:
                                    active_call_arg_ens_flags[(id(owner_call), arg_key)] = set(a_flags)
                                elif a_root is not None:
                                    active_call_arg_ens_flags[(id(owner_call), arg_key)] = {
                                        (f, vp, vl) for (p, f, vp, vl) in eff_pairs if p == a_root
                                    }
                            continue

                        call = ev_node
                        recv_final_flags = active_call_recv_flags.pop(id(call), None)
                        for _ek in [k for k in active_call_arg_ens_flags if k[0] == id(call)]:
                            active_call_arg_ens_flags.pop(_ek, None)
                        if _call_is_add_parser_named(call, "gateway"):
                            saw_gateway = True
                        elif isinstance(call.func, ast.Attribute) and call.func.attr == "add_subparsers" and _call_has_dest_gateway_command(call):
                            saw_gateway = True

                        # Record the evaluated ownership (and captured flag set)
                        # produced by this call so chained calls / assignments read
                        # pre-argument receivers even when the receiver var is rebound.
                        if isinstance(call.func, ast.Attribute):
                            rc_gwp, rc_gws, rc_ens, rc_root, rc_pairs, rc_flags, rc_ec = call_recv_snap.get(
                                id(call), (False, False, False, None, eff_pairs, None, False)
                            )
                            res_gwp = _call_is_add_parser_named(call, "gateway")
                            res_gws = (
                                call.func.attr == "add_subparsers"
                                and (rc_gwp or _call_has_dest_gateway_command(call))
                            )
                            is_group_call = rc_ens and call.func.attr in ("add_argument_group", "add_mutually_exclusive_group")
                            is_pop_ens = (
                                call.func.attr == "pop"
                                and _expr_may_contain_ens_seq(call.func.value, eff_ens, eff_gws, shadowed)
                            )
                            res_ens = (rc_gws and _call_is_add_parser_named(call, "ensure")) or is_group_call or is_pop_ens
                            res_root = rc_root if is_group_call else None
                            res_flags = set(recv_final_flags) if (is_group_call and recv_final_flags is not None) else (set(rc_flags) if (is_group_call and rc_flags is not None) else None)
                            rc_is_cond_gw = isinstance(call.func.value, ast.Name) and call.func.value.id in cond_gw
                            res_ec = bool(rc_ec or is_pop_ens or (res_ens and rc_is_cond_gw))
                            call_result_snap[id(call)] = (res_gwp, res_gws, res_ens, res_root, res_flags, res_ec)

                        # Update or invalidate mutable list variables (and all aliases,
                        # including ast.NamedExpr receivers like `(alias := flags).clear()`):
                        # track literal appends/extends and updated lengths across aliases.
                        if (
                            isinstance(call.func, ast.Attribute)
                            and call.func.attr in ("clear", "pop", "remove", "insert", "reverse", "sort", "append", "extend")
                        ):
                            mut_members = _unwrap_named_members(call.func.value, shadowed)
                            if mut_members:
                                mut_gids = {list_aliases[m] for m in mut_members if m in list_aliases}
                                if call.func.attr in ("append", "extend", "insert"):
                                    if any(_expr_may_contain_ens_seq(a, eff_ens, eff_gws, shadowed) for a in call.args):
                                        for m in mut_members:
                                            ens_seq_pos.setdefault(m, set()).add(-1)
                                            ens_seq_cond.add(m)
                                    if call.func.attr == "insert":
                                        for m in mut_members:
                                            if m in ens_seq_pos:
                                                ens_seq_pos[m] = {-1}
                                                ens_seq_cond.add(m)
                                elif call.func.attr == "clear":
                                    if not ev_cond and not any(g in may_alias_groups for g in mut_gids):
                                        for m in mut_members:
                                            ens_seq_pos.pop(m, None)
                                            ens_seq_cond.discard(m)
                                    else:
                                        for m in mut_members:
                                            if m in ens_seq_pos:
                                                ens_seq_cond.add(m)
                                else:
                                    for m in mut_members:
                                        if m in ens_seq_pos:
                                            ens_seq_pos[m] = {-1}
                                            ens_seq_cond.add(m)
                                if call.func.attr == "append" and len(call.args) == 1 and not call.keywords and not isinstance(call.args[0], ast.Starred):
                                    _mutate_list_append_extend(mut_members, [call.args[0]], None, eff_jlits, shadowed, is_cond_mut=ev_cond)
                                elif call.func.attr == "extend" and len(call.args) == 1 and not call.keywords and not isinstance(call.args[0], ast.Starred):
                                    ext_arg = call.args[0]
                                    if isinstance(ext_arg, (ast.List, ast.Tuple)) and not any(isinstance(e, ast.Starred) for e in ext_arg.elts):
                                        _mutate_list_append_extend(mut_members, list(ext_arg.elts), None, eff_jlits, shadowed, is_cond_mut=ev_cond)
                                    else:
                                        _mutate_list_append_extend(mut_members, None, ext_arg, eff_jlits, shadowed, is_cond_mut=ev_cond)
                                elif call.func.attr == "clear":
                                    had_json = any(jv in mut_members for (jv, _jvp, _jvl) in json_lits) or any(f in mut_members for (_p, f, _vp, _vl) in ens_json_pairs)
                                    json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv not in mut_members}
                                    ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if f not in mut_members}
                                    for g in mut_gids:
                                        if ev_cond or g in may_alias_groups:
                                            list_lengths[g] = None
                                            if had_json:
                                                indeterminate_lists.add(g)
                                        else:
                                            list_lengths[g] = 0
                                            indeterminate_lists.discard(g)
                                elif call.func.attr in ("reverse", "sort"):
                                    had_json = any(jv in mut_members and jvp is not None for (jv, jvp, _jvl) in json_lits) or any(f in mut_members for (_p, f, _vp, _vl) in ens_json_pairs)
                                    json_lits = {(jv, -1 if (jv in mut_members and jvp is not None) else jvp, jvl) for (jv, jvp, jvl) in json_lits}
                                    ens_json_pairs = {(p, f, -1 if (f in mut_members and vp is not None) else vp, vl) for (p, f, vp, vl) in ens_json_pairs}
                                    if had_json:
                                        for g in mut_gids:
                                            indeterminate_lists.add(g)
                                else:
                                    had_json = any(jv in mut_members and jvp is not None for (jv, jvp, _jvl) in json_lits) or any(f in mut_members for (_p, f, _vp, _vl) in ens_json_pairs)
                                    json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv not in mut_members}
                                    ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if f not in mut_members}
                                    for g in mut_gids:
                                        list_lengths[g] = None
                                        if had_json or call.func.attr in ("insert", "append", "extend"):
                                            indeterminate_lists.add(g)

                        # Direct `.add_argument('--json', action=...)` or `.add_argument(*names / flag, action=...)`
                        # on an active ensure parser (or its argument/mutually-exclusive group).
                        bare_flag_verdict = (
                            _add_argument_accepts_bare_flag(call, empty_kwarg_name=scope_empty_kw)
                            if (isinstance(call.func, ast.Attribute) and call.func.attr == "add_argument")
                            else "no"
                        )
                        if bare_flag_verdict != "no":
                            if id(call) in call_recv_snap:
                                _rgp, _rgs, recv_is_ens, p_var, recv_pairs, recv_flags_snap, recv_is_cond = call_recv_snap.pop(id(call))
                            else:
                                recv = call.func.value
                                _rgp, _rgs, recv_is_ens, p_var, recv_flags_snap, recv_is_cond = _expr_ownership(recv, eff_gwp, eff_gws, eff_ens)
                                recv_pairs = eff_pairs
                            if recv_is_ens:
                                matched_json = False
                                matched_uncond = False
                                for idx, a in enumerate(call.args):
                                    if not ensure_has_json and call_arg_indet_list.get((id(call), ("pos", idx)), _arg_refs_indeterminate_list(a, shadowed)):
                                        saw_indeterminate_ensure = True
                                    a_flag_cond = call_arg_cond_flags.get((id(call), ("pos", idx)), _arg_is_cond_flag(a, shadowed))
                                    arg_jlits = call_arg_json_lits.get((id(call), ("pos", idx)), eff_jlits)
                                    # Expand inline starred literal sequences (`*['-j', '--json']`) so each
                                    # element goes through constant folding and flag matching identically.
                                    cand_elems: list[ast.AST] = []
                                    exp_stack: list[ast.AST] = [a]
                                    while exp_stack:
                                        ce = _simplify_branch_expr(exp_stack.pop())
                                        if isinstance(ce, ast.Starred):
                                            csv = _simplify_branch_expr(ce.value)
                                            if isinstance(csv, (ast.Tuple, ast.List)):
                                                exp_stack.extend(reversed(csv.elts))
                                                continue
                                        cand_elems.append(ce)
                                    for ce in cand_elems:
                                        ce_cond = a_flag_cond or _arg_is_cond_flag(ce, shadowed)
                                        if isinstance(ce, ast.Constant) and ce.value == "--json":
                                            matched_json = True
                                            matched_uncond = True
                                            continue
                                        if _flag_set_matches_arg(ce, arg_jlits):
                                            matched_json = True
                                            if not ce_cond:
                                                matched_uncond = True
                                            continue
                                        if (id(call), ("pos", idx)) in call_arg_recv_flags:
                                            if _flag_set_matches_arg(ce, call_arg_recv_flags[(id(call), ("pos", idx))]):
                                                matched_json = True
                                                if not ce_cond and (scope_id not in seeded_ensure_cond or (p_var is not None and _flag_set_matches_arg(ce, {(f, vp, vl) for (p, f, vp, vl) in scope_uncond_pairs if p == p_var}))):
                                                    matched_uncond = True
                                            continue
                                        if recv_flags_snap is not None:
                                            if _flag_set_matches_arg(ce, recv_flags_snap):
                                                matched_json = True
                                                if not ce_cond and (scope_id not in seeded_ensure_cond or (p_var is not None and _flag_set_matches_arg(ce, {(f, vp, vl) for (p, f, vp, vl) in scope_uncond_pairs if p == p_var}))):
                                                    matched_uncond = True
                                            continue
                                        if p_var is not None:
                                            arg_pairs = call_arg_snap.get(
                                                (id(call), ("pos", idx)),
                                                (False, False, False, None, recv_pairs, None, False),
                                            )[4]
                                            if _flag_set_matches_arg(ce, {(f, vp, vl) for (p, f, vp, vl) in arg_pairs if p == p_var}):
                                                matched_json = True
                                                if not ce_cond and (scope_id not in seeded_ensure_cond or _flag_set_matches_arg(ce, {(f, vp, vl) for (p, f, vp, vl) in scope_uncond_pairs if p == p_var})):
                                                    matched_uncond = True
                                if matched_json:
                                    callee_cond_only = scope_id in seeded_ensure_cond and scope_id not in seeded_ensure_uncond
                                    if bare_flag_verdict == "yes" and not eff_is_cond and not recv_is_cond and not callee_cond_only and matched_uncond:
                                        ensure_has_json = True
                                    else:
                                        saw_indeterminate_ensure = True
                        # Bound `add = ep.add_argument; add(*names, action=...)` invocation:
                        # reuse direct-call flag matching (including helper-propagated pairs and inline *literals).
                        if (
                            not ensure_has_json
                            and isinstance(call.func, ast.Name)
                            and call.func.id not in shadowed
                            and call.func.id in bound_ens_add
                        ):
                            b_add_verdict = _add_argument_accepts_bare_flag(call, empty_kwarg_name=scope_empty_kw)
                            if b_add_verdict != "no":
                                b_p_var = bound_ens_add[call.func.id]
                                for idx, a in enumerate(call.args):
                                    if call_arg_indet_list.get((id(call), ("pos", idx)), _arg_refs_indeterminate_list(a, shadowed)):
                                        saw_indeterminate_ensure = True
                                        break
                                    arg_jlits = call_arg_json_lits.get((id(call), ("pos", idx)), eff_jlits)
                                    arg_pairs = call_arg_snap.get(
                                        (id(call), ("pos", idx)),
                                        (False, False, False, None, eff_pairs, None, False),
                                    )[4]
                                    b_pair_flags = {(f, vp, vl) for (p, f, vp, vl) in arg_pairs if (b_p_var is None or p == b_p_var)}
                                    cand_elems_b: list[ast.AST] = []
                                    exp_stack_b: list[ast.AST] = [a]
                                    while exp_stack_b:
                                        ce_b = _simplify_branch_expr(exp_stack_b.pop())
                                        if isinstance(ce_b, ast.Starred):
                                            csv_b = _simplify_branch_expr(ce_b.value)
                                            if isinstance(csv_b, (ast.Tuple, ast.List)):
                                                exp_stack_b.extend(reversed(csv_b.elts))
                                                continue
                                        cand_elems_b.append(ce_b)
                                    if any(
                                        (isinstance(ce_b, ast.Constant) and ce_b.value == "--json")
                                        or _flag_set_matches_arg(ce_b, arg_jlits)
                                        or _flag_set_matches_arg(ce_b, b_pair_flags)
                                        for ce_b in cand_elems_b
                                    ):
                                        saw_indeterminate_ensure = True
                                        break

                        # Propagate active ownership into unambiguous local helper functions
                        # using per-argument ownership snapshots captured at evaluation time.
                        if isinstance(call.func, ast.Name):
                            cands = funcs_by_name.get(call.func.id)
                            if cands and len(cands) > 1:
                                _local_cands = [f for f in cands if func_parent_scope.get(id(f)) == scope_id]
                                if len(_local_cands) == 1:
                                    cands = _local_cands
                            if cands and len(cands) == 1:
                                fdef = cands[0]
                                callee_scope = id(fdef)
                                call_is_cond = eff_is_cond or (scope_id in seeded_ensure_cond and scope_id not in seeded_ensure_uncond)
                                pos_args, kw_allowed, vararg_name = _formal_param_names(fdef)
                                # Propagate enclosing-scope closure captures into nested local helpers
                                # (e.g. `def add_output(): ep.add_argument('--json', ...); add_output()`).
                                _is_enclosed_callee = False
                                _anc = func_parent_scope.get(callee_scope)
                                for _ in range(16):
                                    if _anc is None:
                                        break
                                    if _anc == scope_id:
                                        _is_enclosed_callee = True
                                        break
                                    _anc = func_parent_scope.get(_anc)
                                passed_ens = []
                                if _is_enclosed_callee:
                                    for _fv in func_free_vars.get(callee_scope, ()):
                                        if _fv in shadowed:
                                            continue
                                        if _fv in eff_gwp and (callee_scope, _fv) not in seeded_gw_parser:
                                            seeded_gw_parser.add((callee_scope, _fv))
                                            changed = True
                                        if _fv in eff_gws and (callee_scope, _fv) not in seeded_gw_subparser:
                                            seeded_gw_subparser.add((callee_scope, _fv))
                                            changed = True
                                        if _fv in eff_ens:
                                            passed_ens.append((_fv, _fv, ("closure", _fv)))
                                            if callee_scope not in seeded_ensure_cond:
                                                seeded_ensure_cond.add(callee_scope)
                                                changed = True
                                            if (callee_scope, _fv) not in seeded_ensure:
                                                seeded_ensure.add((callee_scope, _fv))
                                                changed = True
                                        if _fv in ens_seq_pos or _fv in bound_ens_add:
                                            saw_indeterminate_ensure = True
                                        if (
                                            _fv in indeterminate_scalars
                                            or list_aliases.get(_fv) in indeterminate_lists
                                            or any(jv == _fv for (jv, _jvp, _jvl) in eff_jlits)
                                            or any(f == _fv for (_p, f, _vp, _vl) in eff_pairs)
                                        ):
                                            if (callee_scope, _fv) not in seeded_indeterminate_params:
                                                seeded_indeterminate_params.add((callee_scope, _fv))
                                                changed = True
                                # Compute expanded positional stream (flattening inline `*[ep, '-j', '--json']`
                                # literals) BEFORE binding parser ownership so starred helper calls preserve
                                # both parser and flag parameter positions.
                                expanded_call_args: list[tuple[int, ast.AST]] = []
                                has_dynamic_star = False
                                for idx, raw_arg in enumerate(call.args):
                                    exp_stack = [raw_arg]
                                    while exp_stack:
                                        ea = _simplify_branch_expr(exp_stack.pop())
                                        if isinstance(ea, ast.Starred):
                                            esv = _simplify_branch_expr(ea.value)
                                            if isinstance(esv, (ast.Tuple, ast.List)):
                                                exp_stack.extend(reversed(esv.elts))
                                                continue
                                            has_dynamic_star = True
                                        expanded_call_args.append((idx, ea))
                                saw_star_in_pos = False
                                for e_idx, (orig_idx, arg) in enumerate(expanded_call_args):
                                    if isinstance(arg, ast.Starred):
                                        esv = _simplify_branch_expr(arg.value)
                                        if not saw_star_in_pos and isinstance(esv, ast.Name) and esv.id not in shadowed and esv.id in ens_seq_pos:
                                            ep_positions = ens_seq_pos[esv.id]
                                            ep_is_cond = (esv.id in ens_seq_cond) or (list_aliases.get(esv.id) in indeterminate_lists)
                                            for ep_pos in ep_positions:
                                                if ep_pos < 0 or ep_is_cond:
                                                    saw_indeterminate_ensure = True
                                                    continue
                                                t_pidx = e_idx + ep_pos
                                                if t_pidx < len(pos_args):
                                                    p_name = pos_args[t_pidx]
                                                    passed_ens.append((None, p_name, ("pos", orig_idx)))
                                                    if call_is_cond:
                                                        if callee_scope not in seeded_ensure_cond:
                                                            seeded_ensure_cond.add(callee_scope)
                                                            changed = True
                                                    elif callee_scope not in seeded_ensure_uncond:
                                                        seeded_ensure_uncond.add(callee_scope)
                                                        changed = True
                                                    if (callee_scope, p_name) not in seeded_ensure:
                                                        seeded_ensure.add((callee_scope, p_name))
                                                        changed = True
                                        elif isinstance(esv, ast.Name) and esv.id not in shadowed and esv.id in ens_seq_pos:
                                            saw_indeterminate_ensure = True
                                        elif _expr_may_contain_ens_seq(esv, eff_ens, eff_gws, shadowed):
                                            saw_indeterminate_ensure = True
                                        saw_star_in_pos = True
                                        continue
                                    if saw_star_in_pos:
                                        continue
                                    if e_idx < len(pos_args):
                                        p_name = pos_args[e_idx]
                                        if arg is call.args[orig_idx]:
                                            a_gwp, a_gws, a_ens, a_root, _ap, _af, a_ec = call_arg_snap.get(
                                                (id(call), ("pos", orig_idx)),
                                                (*_expr_ownership(arg, eff_gwp, eff_gws, eff_ens)[:4], eff_pairs, None, False),
                                            )
                                        else:
                                            _eo = _expr_ownership(arg, eff_gwp, eff_gws, eff_ens)
                                            a_gwp, a_gws, a_ens, a_root, a_ec = _eo[0], _eo[1], _eo[2], _eo[3], _eo[5]
                                        if a_gwp and (callee_scope, p_name) not in seeded_gw_parser:
                                            seeded_gw_parser.add((callee_scope, p_name))
                                            changed = True
                                        if a_gws and (callee_scope, p_name) not in seeded_gw_subparser:
                                            seeded_gw_subparser.add((callee_scope, p_name))
                                            changed = True
                                        if a_ens:
                                            passed_ens.append((a_root, p_name, ("pos", orig_idx)))
                                            if call_is_cond or a_ec:
                                                if callee_scope not in seeded_ensure_cond:
                                                    seeded_ensure_cond.add(callee_scope)
                                                    changed = True
                                            elif callee_scope not in seeded_ensure_uncond:
                                                seeded_ensure_uncond.add(callee_scope)
                                                changed = True
                                            if (callee_scope, p_name) not in seeded_ensure:
                                                seeded_ensure.add((callee_scope, p_name))
                                                changed = True
                                for kw_idx, kw in enumerate(call.keywords):
                                    if kw.arg and kw.arg in kw_allowed:
                                        a_gwp, a_gws, a_ens, a_root, _ap, _af, a_ec = call_arg_snap.get(
                                            (id(call), ("kw", kw_idx)),
                                            (*_expr_ownership(kw.value, eff_gwp, eff_gws, eff_ens)[:4], eff_pairs, None, False),
                                        )
                                        if a_gwp and (callee_scope, kw.arg) not in seeded_gw_parser:
                                            seeded_gw_parser.add((callee_scope, kw.arg))
                                            changed = True
                                        if a_gws and (callee_scope, kw.arg) not in seeded_gw_subparser:
                                            seeded_gw_subparser.add((callee_scope, kw.arg))
                                            changed = True
                                        if a_ens:
                                            passed_ens.append((a_root, kw.arg, ("kw", kw_idx)))
                                            if call_is_cond or a_ec:
                                                if callee_scope not in seeded_ensure_cond:
                                                    seeded_ensure_cond.add(callee_scope)
                                                    changed = True
                                            elif callee_scope not in seeded_ensure_uncond:
                                                seeded_ensure_uncond.add(callee_scope)
                                                changed = True
                                            if (callee_scope, kw.arg) not in seeded_ensure:
                                                seeded_ensure.add((callee_scope, kw.arg))
                                                changed = True
                                call_vlen = (len(expanded_call_args) - len(pos_args)) if (not has_dynamic_star and len(expanded_call_args) >= len(pos_args)) else None
                                if passed_ens and fdef.args.kwarg and any(kw.arg is None or (kw.arg not in kw_allowed and kw.arg in ("action", "nargs")) for kw in call.keywords):
                                    if callee_scope not in seeded_kw_nonempty:
                                        seeded_kw_nonempty.add(callee_scope)
                                        changed = True
                                # Bind '--json' passed at this exact call site to exact formal param or vararg offset.
                                for caller_ens_var, callee_ens_param, caller_ens_key in passed_ens:
                                    saw_unknown_star = False
                                    for e_idx, (orig_idx, arg) in enumerate(expanded_call_args):
                                        arg_pairs = call_arg_snap.get(
                                            (id(call), ("pos", orig_idx)),
                                            (False, False, False, None, eff_pairs, None, False),
                                        )[4]
                                        arg_jlits = call_arg_json_lits.get((id(call), ("pos", orig_idx)), eff_jlits)
                                        captured_fset = call_arg_ens_flags_snap.get((id(call), caller_ens_key, ("pos", orig_idx)))
                                        effective_fset = (
                                            captured_fset
                                            if captured_fset is not None
                                            else (
                                                {(f, vp, vl) for (p, f, vp, vl) in arg_pairs if p == caller_ens_var}
                                                if caller_ens_var is not None
                                                else set()
                                            )
                                        )
                                        combined_fset = effective_fset | arg_jlits
                                        if call_arg_indet_list.get((id(call), ("pos", orig_idx)), False) or _arg_refs_indeterminate_list(arg, shadowed):
                                            saw_indeterminate_ensure = True
                                        arg_flag_cond = call_arg_cond_flags.get((id(call), ("pos", orig_idx)), False) or _arg_is_cond_flag(arg, shadowed)
                                        if isinstance(arg, ast.Starred):
                                            sv = _simplify_branch_expr(arg.value)
                                            if isinstance(sv, ast.Name):
                                                only_tail_star = (e_idx == len(expanded_call_args) - 1)
                                                for (f, vpos, vlen) in combined_fset:
                                                    if f == sv.id and vpos is not None:
                                                        if saw_unknown_star or vpos < 0:
                                                            saw_indeterminate_ensure = True
                                                            continue
                                                        t_idx = e_idx + vpos
                                                        if t_idx < len(pos_args):
                                                            pair = (callee_scope, callee_ens_param, pos_args[t_idx], None, None)
                                                        elif vararg_name is not None:
                                                            fwd_vlen = (e_idx + vlen - len(pos_args)) if (only_tail_star and vlen is not None and e_idx + vlen >= len(pos_args)) else None
                                                            pair = (callee_scope, callee_ens_param, vararg_name, t_idx - len(pos_args), fwd_vlen)
                                                        else:
                                                            continue
                                                        if pair not in seeded_ensure_json_pairs:
                                                            seeded_ensure_json_pairs.add(pair)
                                                            changed = True
                                                        if not call_is_cond and not arg_flag_cond and pair not in seeded_ensure_json_pairs_uncond:
                                                            seeded_ensure_json_pairs_uncond.add(pair)
                                                            changed = True
                                            elif _expr_may_produce_json_seq(sv, list_aliases, arg_jlits, shadowed):
                                                saw_indeterminate_ensure = True
                                            saw_unknown_star = True
                                            continue
                                        is_json_lit = isinstance(arg, ast.Constant) and arg.value == "--json"
                                        is_fwd_var = _flag_set_matches_arg(arg, combined_fset)
                                        if is_json_lit or is_fwd_var:
                                            if saw_unknown_star:
                                                saw_indeterminate_ensure = True
                                                continue
                                            if e_idx < len(pos_args):
                                                pair = (callee_scope, callee_ens_param, pos_args[e_idx], None, None)
                                            elif vararg_name is not None:
                                                pair = (callee_scope, callee_ens_param, vararg_name, e_idx - len(pos_args), call_vlen)
                                            else:
                                                continue
                                            if pair not in seeded_ensure_json_pairs:
                                                seeded_ensure_json_pairs.add(pair)
                                                changed = True
                                            if not call_is_cond and not arg_flag_cond and pair not in seeded_ensure_json_pairs_uncond:
                                                seeded_ensure_json_pairs_uncond.add(pair)
                                                changed = True
                                    for kw_idx, kw in enumerate(call.keywords):
                                        if kw.arg and kw.arg in kw_allowed:
                                            kw_pairs = call_arg_snap.get(
                                                (id(call), ("kw", kw_idx)),
                                                (False, False, False, None, eff_pairs, None, False),
                                            )[4]
                                            kw_jlits = call_arg_json_lits.get((id(call), ("kw", kw_idx)), eff_jlits)
                                            captured_kfset = call_arg_ens_flags_snap.get((id(call), caller_ens_key, ("kw", kw_idx)))
                                            effective_kfset = (
                                                captured_kfset
                                                if captured_kfset is not None
                                                else (
                                                    {(f, vp, vl) for (p, f, vp, vl) in kw_pairs if p == caller_ens_var}
                                                    if caller_ens_var is not None
                                                    else set()
                                                )
                                            )
                                            combined_kfset = effective_kfset | kw_jlits
                                            kw_val = _simplify_branch_expr(kw.value)
                                            if call_arg_indet_list.get((id(call), ("kw", kw_idx)), _arg_refs_indeterminate_list(kw_val, shadowed)):
                                                if (callee_scope, kw.arg) not in seeded_indeterminate_params:
                                                    seeded_indeterminate_params.add((callee_scope, kw.arg))
                                                    changed = True
                                            kw_flag_cond = call_arg_cond_flags.get((id(call), ("kw", kw_idx)), _arg_is_cond_flag(kw_val, shadowed))
                                            is_json_lit = isinstance(kw_val, ast.Constant) and kw_val.value == "--json"
                                            is_fwd_var = _flag_set_matches_arg(kw_val, combined_kfset)
                                            if is_json_lit or is_fwd_var:
                                                pair = (callee_scope, callee_ens_param, kw.arg, None, None)
                                                if pair not in seeded_ensure_json_pairs:
                                                    seeded_ensure_json_pairs.add(pair)
                                                    changed = True
                                                if not call_is_cond and not kw_flag_cond and pair not in seeded_ensure_json_pairs_uncond:
                                                    seeded_ensure_json_pairs_uncond.add(pair)
                                                    changed = True
                                    # Propagate omitted formal parameters with default values (e.g. `flag='--json'`).
                                    has_kw_star = any(kw.arg is None for kw in call.keywords)
                                    explicit_params = {kw.arg for kw in call.keywords if kw.arg}
                                    if not has_dynamic_star:
                                        explicit_params.update(pos_args[:len(expanded_call_args)])
                                    default_pairs: list[tuple[str, ast.AST]] = []
                                    if fdef.args.defaults:
                                        for _dp, _dv in zip(pos_args[len(pos_args) - len(fdef.args.defaults):], fdef.args.defaults):
                                            default_pairs.append((_dp, _dv))
                                    for _ka, _dv in zip(fdef.args.kwonlyargs, fdef.args.kw_defaults):
                                        if _dv is not None:
                                            default_pairs.append((_ka.arg, _dv))
                                    for _dp, _raw_dv in default_pairs:
                                        if _dp in explicit_params:
                                            continue
                                        _dv_s = _simplify_branch_expr(_raw_dv)
                                        if isinstance(_dv_s, ast.Constant) and _dv_s.value == "--json" and not has_dynamic_star and not has_kw_star:
                                            pair = (callee_scope, callee_ens_param, _dp, None, None)
                                            if pair not in seeded_ensure_json_pairs:
                                                seeded_ensure_json_pairs.add(pair)
                                                changed = True
                                            if not call_is_cond and pair not in seeded_ensure_json_pairs_uncond:
                                                seeded_ensure_json_pairs_uncond.add(pair)
                                                changed = True
                                        elif _dv_s is not None and (
                                            (isinstance(_dv_s, ast.Constant) and _dv_s.value == "--json")
                                            or _expr_may_produce_json_seq(_dv_s, list_aliases, eff_jlits, shadowed)
                                        ):
                                            if (callee_scope, _dp) not in seeded_indeterminate_params:
                                                seeded_indeterminate_params.add((callee_scope, _dp))
                                                changed = True

                        # If an ensure parser escapes into an unresolvable/external callable
                        # (not a recognized argparse method, local helper, or tracked list mutation),
                        # treat compatibility as indeterminate rather than false fail.
                        if not ensure_has_json:
                            _is_known_helper = isinstance(call.func, ast.Name) and (
                                len(funcs_by_name.get(call.func.id) or ()) == 1
                                or len([f for f in (funcs_by_name.get(call.func.id) or ()) if func_parent_scope.get(id(f)) == scope_id]) == 1
                            )
                            _is_known_bound_add = isinstance(call.func, ast.Name) and call.func.id not in shadowed and call.func.id in bound_ens_add
                            _is_known_attr = isinstance(call.func, ast.Attribute) and call.func.attr in (
                                "add_argument", "add_argument_group", "add_mutually_exclusive_group",
                                "set_defaults", "add_subparsers", "add_parser",
                                "clear", "pop", "remove", "insert", "reverse", "sort", "append", "extend",
                                "copy",
                            )
                            _is_known_ctor = isinstance(call.func, ast.Name) and call.func.id in ("list", "tuple")
                            if not _is_known_helper and not _is_known_bound_add and not _is_known_attr and not _is_known_ctor:
                                if (
                                    (isinstance(call.func, ast.Attribute) and _expr_may_contain_ens_seq(call.func.value, eff_ens, eff_gws, shadowed))
                                    or (not isinstance(call.func, ast.Attribute) and _expr_may_contain_ens_seq(call.func, eff_ens, eff_gws, shadowed))
                                    or any(_expr_may_contain_ens_seq(a, eff_ens, eff_gws, shadowed) for a in call.args)
                                    or any(_expr_may_contain_ens_seq(kw.value, eff_ens, eff_gws, shadowed) for kw in call.keywords)
                                ):
                                    saw_indeterminate_ensure = True

                    # Invalidate subscript targets (`flags[0] = ...`, `flags[0:0] = ...`,
                    # `flags[0], x = ...`, `del flags[0]`) across the container and all of
                    # its mutable list aliases, invalidating lengths for slices/deletes.
                    mutated_containers = set()
                    mutated_slice_containers = set()
                    mutated_exact_indices: dict[str, set[int]] = {}
                    mutated_uncertain_rhs: set[str] = set()
                    def _rhs_may_be_json(rhs_node: ast.AST | None, is_slice_sub: bool) -> bool:
                        if rhs_node is None:
                            return False
                        if is_slice_sub:
                            if isinstance(rhs_node, (ast.List, ast.Tuple)):
                                return any(_expr_adds_json(elt, json_lits, frozenset()) != "no" for elt in rhs_node.elts)
                            return True
                        return _expr_adds_json(rhs_node, json_lits, frozenset()) != "no"
                    def _collect_subscript_targets(node: ast.AST, paired_rhs: ast.AST | None = None) -> None:
                        stack: list[tuple[ast.AST, ast.AST | None]] = [(node, paired_rhs)]
                        while stack:
                            cur, cur_rhs = stack.pop()
                            if isinstance(cur, (ast.Tuple, ast.List)):
                                if (
                                    isinstance(cur_rhs, (ast.Tuple, ast.List))
                                    and not any(isinstance(e, ast.Starred) for e in cur.elts)
                                    and not any(isinstance(e, ast.Starred) for e in cur_rhs.elts)
                                    and len(cur.elts) == len(cur_rhs.elts)
                                ):
                                    for te, re_n in zip(cur.elts, cur_rhs.elts):
                                        stack.append((te, re_n))
                                else:
                                    for te in cur.elts:
                                        stack.append((te, None))
                            elif isinstance(cur, ast.Starred):
                                stack.append((cur.value, None))
                            elif isinstance(cur, ast.Subscript):
                                is_slice_sub = isinstance(cur.slice, ast.Slice)
                                exact_idx = None if is_slice_sub else _const_int_index(cur.slice)
                                base = cur.value
                                while isinstance(base, (ast.Subscript, ast.NamedExpr)):
                                    if isinstance(base, ast.NamedExpr):
                                        if isinstance(base.target, ast.Name):
                                            members = _alias_members(base.target.id)
                                            mutated_containers.update(members)
                                            if is_slice_sub:
                                                mutated_slice_containers.update(members)
                                        base = base.value
                                    else:
                                        base = base.value
                                if isinstance(base, ast.Name):
                                    members = _alias_members(base.id)
                                    mutated_containers.update(members)
                                    if is_slice_sub:
                                        mutated_slice_containers.update(members)
                                    if exact_idx is not None and isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                                        for m in members:
                                            mutated_exact_indices.setdefault(m, set()).add(exact_idx)
                                    if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                                        if cur_rhs is None or _rhs_may_be_json(cur_rhs, is_slice_sub):
                                            mutated_uncertain_rhs.update(members)
                    if isinstance(stmt, ast.Assign):
                        for t in stmt.targets:
                            _collect_subscript_targets(t, stmt.value)
                    elif isinstance(stmt, (ast.AugAssign, ast.AnnAssign)):
                        _collect_subscript_targets(stmt.target, stmt.value)
                    elif isinstance(stmt, ast.Delete):
                        for t in stmt.targets:
                            _collect_subscript_targets(t, None)
                    if mutated_containers:
                        if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign)) and _expr_may_contain_ens_seq(stmt.value, ens, gw_sub, frozenset()):
                            for m in mutated_containers:
                                ens_seq_pos.setdefault(m, set()).add(-1)
                                ens_seq_cond.add(m)
                        else:
                            for m in mutated_containers:
                                if m in ens_seq_pos:
                                    ens_seq_pos[m] = {-1}
                                    ens_seq_cond.add(m)
                        had_json_in_mut = any(jv in mutated_containers for (jv, _jvp, _jvl) in json_lits) or any(f in mutated_containers for (_p, f, _vp, _vl) in ens_json_pairs)
                        remaining_json_members: set[str] = set()
                        for (jv, jvp, jvl) in json_lits:
                            if jv not in mutated_containers or jvp is None:
                                continue
                            if jv in mutated_slice_containers or isinstance(stmt, ast.Delete):
                                remaining_json_members.add(jv)
                                continue
                            ex = mutated_exact_indices.get(jv)
                            if not ex:
                                remaining_json_members.add(jv)
                                continue
                            norm_ex = {i if i >= 0 else (jvl + i) for i in ex if i >= 0 or jvl is not None}
                            if jvp < 0 or jvp not in norm_ex:
                                remaining_json_members.add(jv)
                        json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv not in mutated_containers}
                        ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if f not in mutated_containers}
                        for m in mutated_containers:
                            g = list_aliases.get(m)
                            if g is not None:
                                if isinstance(stmt, ast.Delete) or m in mutated_slice_containers or g in may_alias_groups:
                                    list_lengths[g] = None
                                if m in remaining_json_members or m in mutated_uncertain_rhs or (g in may_alias_groups and had_json_in_mut):
                                    indeterminate_lists.add(g)

                    # In-place list augmented assignment (`alias += [...]`) mutates the
                    # shared list object across all aliases: track literal additions and
                    # updated lengths across aliases; mark dynamic additions indeterminate.
                    handled_aug = False
                    if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name) and (stmt.target.id in list_aliases or stmt.target.id in ens_seq_pos):
                        aug_members = _alias_members(stmt.target.id)
                        if isinstance(stmt.op, ast.Add):
                            if _expr_may_contain_ens_seq(stmt.value, ens, gw_sub, frozenset()):
                                for m in aug_members:
                                    ens_seq_pos.setdefault(m, set()).add(-1)
                                    ens_seq_cond.add(m)
                            else:
                                for m in aug_members:
                                    if m in ens_seq_pos:
                                        ens_seq_pos[m] = {-1}
                                        ens_seq_cond.add(m)
                            if stmt.target.id in list_aliases:
                                if isinstance(stmt.value, (ast.List, ast.Tuple)) and not any(isinstance(e, ast.Starred) for e in stmt.value.elts):
                                    _mutate_list_append_extend(aug_members, list(stmt.value.elts), None, json_lits, frozenset())
                                else:
                                    _mutate_list_append_extend(aug_members, None, stmt.value, json_lits, frozenset())
                            handled_aug = True
                        else:
                            json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv not in aug_members}
                            ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if f not in aug_members}
                            for m in aug_members:
                                if m in ens_seq_pos:
                                    ens_seq_pos[m] = {-1}
                                    ens_seq_cond.add(m)
                                g = list_aliases.get(m)
                                if g is not None:
                                    list_lengths[g] = None

                    # Update variable ownership in execution order (reassignment, tuple unpacking,
                    # loop targets, and with-as bindings invalidate old ownership).
                    handled_unpack = False
                    stmt_val_simp = _simplify_branch_expr(stmt.value) if isinstance(stmt, ast.Assign) else None
                    if isinstance(stmt, ast.Assign) and isinstance(stmt_val_simp, (ast.Tuple, ast.List)) and not any(isinstance(e, ast.Starred) for e in stmt_val_simp.elts):
                        unpack_targets = [
                            t for t in stmt.targets
                            if isinstance(t, (ast.Tuple, ast.List))
                            and not any(isinstance(te, ast.Starred) for te in t.elts)
                            and len(t.elts) == len(stmt_val_simp.elts)
                        ]
                        if len(unpack_targets) == len(stmt.targets) and unpack_targets:
                            handled_unpack = True
                            snap_gwp, snap_gws, snap_ens = set(gw_p), set(gw_sub), set(ens)
                            snap_c_ens, snap_c_gw, snap_c_flags = set(cond_ens), set(cond_gw), set(cond_flags)
                            snap_pairs, snap_jlits = set(ens_json_pairs), set(json_lits)
                            snap_aliases = dict(list_aliases)
                            snap_ens_seq_pos = {k: set(v) for k, v in ens_seq_pos.items()}
                            snap_ens_seq_cond = set(ens_seq_cond)
                            snap_bound_add = dict(bound_ens_add)
                            for ut in unpack_targets:
                                src_to_dst: dict[str, list[str]] = {}
                                overwritten_names: set[str] = set()
                                nested_indet_scalars: set[str] = set()
                                elem_bindings = []
                                for te, re_node in zip(ut.elts, stmt_val_simp.elts):
                                    t_names = _extract_target_names(te)
                                    if not t_names:
                                        continue
                                    overwritten_names.update(t_names)
                                    re_simp = _simplify_branch_expr(re_node)
                                    if isinstance(te, (ast.Tuple, ast.List)):
                                        if _expr_may_contain_ens_seq(re_simp, snap_ens, snap_gws, frozenset(), snap_ens_seq_pos, snap_bound_add):
                                            saw_indeterminate_ensure = True
                                        if re_simp is not None and _expr_may_produce_json_seq(re_simp, snap_aliases, snap_jlits, frozenset()):
                                            nested_indet_scalars.update(t_names)
                                    if isinstance(re_simp, ast.Name):
                                        src_to_dst.setdefault(re_simp.id, []).extend(t_names)
                                    tgwp, tgws, tens = set(snap_gwp), set(snap_gws), set(snap_ens)
                                    tpairs, tjlits = set(snap_pairs), set(snap_jlits)
                                    r_ce, r_cg, r_cf = _rhs_is_cond_ownership(re_simp, frozenset())
                                    if isinstance(re_simp, ast.Call) and id(re_simp) in call_result_snap:
                                        cr_gwp, cr_gws, cr_ens, cr_root, cr_flags, cr_ec = call_result_snap[id(re_simp)]
                                        r_ce = r_ce or bool(cr_ec)
                                        for name in t_names:
                                            tgwp.discard(name); tgws.discard(name); tens.discard(name)
                                            tpairs = {(p, f, vp, vl) for (p, f, vp, vl) in tpairs if p != name and f != name}
                                            tjlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in tjlits if jv != name}
                                            if cr_gwp: tgwp.add(name)
                                            if cr_gws: tgws.add(name)
                                            if cr_ens: tens.add(name)
                                            if cr_flags is not None:
                                                for (f, vp, vl) in cr_flags:
                                                    if f != name:
                                                        tpairs.add((name, f, vp, vl))
                                            elif cr_root is not None:
                                                for (p, f, vp, vl) in snap_pairs:
                                                    if p == cr_root and f != name:
                                                        tpairs.add((name, f, vp, vl))
                                    else:
                                        tpairs, tjlits = _apply_binding(t_names, re_simp, tgwp, tgws, tens, tpairs, tjlits)
                                        if isinstance(re_simp, (ast.Subscript, ast.IfExp, ast.BoolOp)):
                                            _sub_eo = _expr_ownership(re_simp, snap_gwp, snap_gws, snap_ens)
                                            if _sub_eo[0]:
                                                r_cg = r_cg or bool(_sub_eo[5])
                                                for name in t_names:
                                                    tgwp.add(name)
                                            if _sub_eo[1]:
                                                r_cg = r_cg or bool(_sub_eo[5])
                                                for name in t_names:
                                                    tgws.add(name)
                                            if _sub_eo[2]:
                                                r_ce = r_ce or bool(_sub_eo[5])
                                                for name in t_names:
                                                    tens.add(name)
                                    if isinstance(re_simp, ast.Name):
                                        r_ce = r_ce or (re_simp.id in snap_c_ens)
                                        r_cg = r_cg or (re_simp.id in snap_c_gw)
                                        r_cf = r_cf or (re_simp.id in snap_c_flags)
                                    elem_bindings.append((t_names, re_simp, tgwp, tgws, tens, tpairs, tjlits, r_ce, r_cg, r_cf))
                                for name in overwritten_names:
                                    gw_p.discard(name); gw_sub.discard(name); ens.discard(name)
                                    cond_ens.discard(name); cond_gw.discard(name); cond_flags.discard(name)
                                    bound_ens_add.pop(name, None)
                                    ens_json_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in ens_json_pairs if p != name and f != name}
                                    json_lits = {(jv, jvp, jvl) for (jv, jvp, jvl) in json_lits if jv != name}
                                for t_names, re_node, tgwp, tgws, tens, tpairs, tjlits, r_ce, r_cg, r_cf in elem_bindings:
                                    _update_list_alias(t_names, re_node, snap_aliases)
                                    _update_ens_seq_binding(t_names, re_node, snap_ens, snap_gws, snap_c_ens, False, snap_ens_seq_pos, snap_ens_seq_cond, snap_bound_add)
                                    _is_badd_u, _badd_root_u = _bound_ens_add_root(re_node, snap_gwp, snap_gws, snap_ens, frozenset(), snap_bound_add, snap_ens_seq_pos)
                                    if _is_badd_u:
                                        for _tn_u in t_names:
                                            bound_ens_add[_tn_u] = _badd_root_u
                                    for name in t_names:
                                        if name in nested_indet_scalars:
                                            indeterminate_scalars.add(name)
                                        if name in tgwp:
                                            gw_p.add(name)
                                            if r_cg: cond_gw.add(name)
                                        if name in tgws:
                                            gw_sub.add(name)
                                            if r_cg: cond_gw.add(name)
                                        if name in tens:
                                            ens.add(name)
                                            if r_ce: cond_ens.add(name)
                                        for (p, f, vp, vl) in tpairs:
                                            if (p == name and f not in overwritten_names) or (f == name and p not in overwritten_names):
                                                ens_json_pairs.add((p, f, vp, vl))
                                                if r_cf: cond_flags.add(name)
                                        for (jv, jvp, jvl) in tjlits:
                                            if jv == name:
                                                json_lits.add((jv, jvp, jvl))
                                                if r_cf: cond_flags.add(name)
                                # Preserve simultaneous parser+flag renames (`p2, option = p, flag`).
                                for (sp, sf, vp, vl) in snap_pairs:
                                    for dp in src_to_dst.get(sp, ()):
                                        for df in src_to_dst.get(sf, ()):
                                            if dp != df:
                                                ens_json_pairs.add((dp, df, vp, vl))
                                                if sf in snap_c_flags:
                                                    cond_flags.add(df)
                    assigned = [] if (handled_unpack or handled_aug) else _assigned_name_targets(stmt)
                    if assigned:
                        is_fallback_unpack_json = False
                        if isinstance(stmt, (ast.For, ast.AsyncFor)):
                            if _expr_may_contain_ens_seq(stmt.iter, ens, gw_sub, frozenset()):
                                saw_indeterminate_ensure = True
                            if _expr_may_produce_json_seq(stmt.iter, list_aliases, json_lits, frozenset()):
                                is_fallback_unpack_json = True
                        elif isinstance(stmt, ast.Assign) and any(isinstance(t, (ast.Tuple, ast.List)) for t in stmt.targets):
                            if _expr_may_contain_ens_seq(stmt.value, ens, gw_sub, frozenset()):
                                saw_indeterminate_ensure = True
                            if _expr_may_produce_json_seq(stmt.value, list_aliases, json_lits, frozenset()):
                                is_fallback_unpack_json = True
                        rhs = stmt.value if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) else None
                        rhs_simp = _simplify_branch_expr(rhs)
                        _update_list_alias(assigned, rhs_simp)
                        if is_fallback_unpack_json:
                            indeterminate_scalars.update(assigned)
                        _update_ens_seq_binding(assigned, rhs_simp, ens, gw_sub, cond_ens, False)
                        _is_badd_a, _badd_root_a = _bound_ens_add_root(rhs_simp, gw_p, gw_sub, ens, frozenset())
                        for _tn_a in assigned:
                            if _is_badd_a:
                                bound_ens_add[_tn_a] = _badd_root_a
                            else:
                                bound_ens_add.pop(_tn_a, None)
                        tmp_gwp, tmp_gws, tmp_ens = set(gw_p), set(gw_sub), set(ens)
                        tmp_pairs, tmp_jlits = set(ens_json_pairs), set(json_lits)
                        rhs_ce, rhs_cg, rhs_cf = _rhs_is_cond_ownership(rhs_simp, frozenset())
                        if isinstance(rhs_simp, ast.Call) and id(rhs_simp) in call_result_snap:
                            r_gwp, r_gws, r_ens, r_root, r_flags, r_ec = call_result_snap[id(rhs_simp)]
                            rhs_ce = rhs_ce or bool(r_ec)
                            orig_pairs = set(ens_json_pairs)
                            for name in assigned:
                                tmp_gwp.discard(name); tmp_gws.discard(name); tmp_ens.discard(name)
                                tmp_pairs = {(p, f, vp, vl) for (p, f, vp, vl) in tmp_pairs if p != name and f != name}
                                tmp_jlits = {(jv, jvp, jvl) for (jv, jvp, jvl) in tmp_jlits if jv != name}
                                if r_gwp: tmp_gwp.add(name)
                                if r_gws: tmp_gws.add(name)
                                if r_ens: tmp_ens.add(name)
                                if r_flags is not None:
                                    for (f, vp, vl) in r_flags:
                                        if f != name:
                                            tmp_pairs.add((name, f, vp, vl))
                                elif r_root is not None:
                                    for (p, f, vp, vl) in orig_pairs:
                                        if p == r_root and f != name:
                                            tmp_pairs.add((name, f, vp, vl))
                        else:
                            tmp_pairs, tmp_jlits = _apply_binding(assigned, rhs_simp, tmp_gwp, tmp_gws, tmp_ens, tmp_pairs, tmp_jlits)
                            if isinstance(rhs_simp, (ast.Subscript, ast.IfExp, ast.BoolOp)):
                                _sub_eo = _expr_ownership(rhs_simp, gw_p, gw_sub, ens)
                                if _sub_eo[0]:
                                    rhs_cg = rhs_cg or bool(_sub_eo[5])
                                    for name in assigned:
                                        tmp_gwp.add(name)
                                if _sub_eo[1]:
                                    rhs_cg = rhs_cg or bool(_sub_eo[5])
                                    for name in assigned:
                                        tmp_gws.add(name)
                                if _sub_eo[2]:
                                    rhs_ce = rhs_ce or bool(_sub_eo[5])
                                    for name in assigned:
                                        tmp_ens.add(name)
                        _merge_binding_into_scope(
                            assigned,
                            tmp_gwp,
                            tmp_gws,
                            tmp_ens,
                            tmp_pairs,
                            tmp_jlits,
                            False,
                            rhs_ce,
                            rhs_cg,
                            rhs_cf,
                        )
            if ensure_has_json or not changed:
                break
        if ensure_has_json:
            return "ok"
        if saw_indeterminate_ensure:
            return "indeterminate"
        if saw_gateway:
            return "fail"
        return "indeterminate"
    res = _inspect_parser(inspect_root / "hermes_cli/subcommands/gateway.py")
    if res is not None:
        return res
    res_main = _inspect_parser(inspect_root / "hermes_cli/main.py")
    if res_main is not None:
        return res_main
    return "indeterminate"

check_compat_root_raw = os.environ.get(CHECK_COMPAT_ROOT_ENV, "")
if check_compat_root_raw:
    if "\0" in check_compat_root_raw:
        print("indeterminate")
        sys.exit(0)
    print(check_packaged_compat(force_check=True, target_root=Path(check_compat_root_raw)))
    sys.exit(0)

def resolve_pm_python(launcher: str, expected_fp: str | None = None, target_root: Path = runtime, launcher_cwd: str | None = None):
    target_rt_str = str(target_root)
    target_cwd = launcher_cwd if launcher_cwd is not None else (target_rt_str if target_root.is_dir() else None)
    if not ignore_existing_env:
        if _register_and_check_launcher_targets(launcher, cwd=target_cwd) is not None:
            return "live_update", ""
        if expected_fp is not None and _launcher_fingerprint(launcher, cwd=target_cwd) != expected_fp:
            return "live_update", ""
    st, out = run_bounded(
        [launcher, "--print-runtime-command"],
        env=pm_env,
        cwd=target_cwd,
        launcher_path=launcher,
        expected_fp=expected_fp,
        launcher_cwd=target_cwd,
    )
    if st == "live_update":
        return "live_update", ""
    if st != "ok":
        return "fail", ""
    if not ignore_existing_env and expected_fp is not None and _launcher_fingerprint(launcher, cwd=target_cwd) != expected_fp:
        return "live_update", ""
    try:
        command = json.loads(out)
    except (ValueError, RecursionError):
        return "fail", ""
    if not (isinstance(command, list) and command and isinstance(command[0], str) and "\0" not in command[0] and is_exec_file(command[0])):
        return "fail", ""
    store_py = command[0]
    code = (
        "from pathlib import Path\n"
        "import sys\n"
        "rt = Path(sys.argv[1])\n"
        "sys.path.insert(0, str(rt))\n"
        "from pm.environments import committed_venv\n"
        "env = committed_venv(rt)\n"
        "if env is not None:\n"
        "    cand = env / 'bin/python'\n"
        "    if cand.is_absolute():\n"
        "        print(cand)\n"
    )
    st2, out2 = run_bounded(
        [store_py, "-I", "-c", code, target_rt_str],
        env=pm_env,
        cwd=target_cwd,
        launcher_path=launcher,
        expected_fp=expected_fp,
        launcher_cwd=target_cwd,
    )
    if st2 == "live_update":
        return "live_update", ""
    if st2 != "ok":
        return "fail", ""
    cand = out2.strip()
    if "\0" in cand:
        return "fail", ""
    return ("ok", cand) if is_exec_file(cand) else ("fail", "")

def _parse_install_dir_report(ver_out: str) -> tuple[str, Path | None]:
    if "\0" in ver_out:
        return "invalid", None
    norm_lines = ver_out.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    raw_matches = [ln[len("Install directory:"):] for ln in norm_lines if ln.startswith("Install directory:")]
    if not raw_matches:
        return "absent", None
    resolved_root: Path | None = None
    for raw_after in raw_matches:
        if raw_after.startswith(" "):
            raw_after = raw_after[1:]
        trimmed = raw_after.strip(" \t")
        if not raw_after or not trimmed or "\0" in raw_after:
            return "invalid", None
        cands = (raw_after, trimmed) if trimmed != raw_after else (raw_after,)
        line_root: Path | None = None
        for cand in cands:
            if not cand or not os.path.isabs(cand) or not os.path.isdir(cand):
                continue
            try:
                line_root = Path(cand).resolve(strict=True)
                break
            except (OSError, ValueError):
                continue
        if line_root is None:
            return "invalid", None
        if resolved_root is None:
            resolved_root = line_root
        elif resolved_root != line_root:
            return "invalid", None
    return "valid", resolved_root

def _extract_install_dir(ver_out: str) -> Path | None:
    state, root = _parse_install_dir_report(ver_out)
    return root if state == "valid" else None

def _version_output_matches_root(ver_out: str, expected_root: Path, *, require_reported: bool = False) -> bool:
    state, reported = _parse_install_dir_report(ver_out)
    if state == "invalid":
        return False
    if state == "absent":
        return (not require_reported) and ("\0" not in ver_out) and bool(re.search(r"hermes", ver_out, re.IGNORECASE))
    try:
        return reported == expected_root.resolve(strict=True)
    except (OSError, ValueError):
        return False

def matches_install_dir(ver_out: str) -> bool:
    return _version_output_matches_root(ver_out, runtime, require_reported=True)

has_existing = 0
live_update = 0
probe_timed_out = 0
canonical_legacy_only = False
selected_legacy = False
selected_launcher = ""
selected_launcher_fp: str | None = None
selected_launcher_cwd: str | None = None
selected_root: Path = runtime
hist_timed_out_cands = set()
active_probe_roots: list[Path] = []
runtime_python = ""
main_py = runtime / "hermes_cli/main.py"
staged_cli = runtime / ".hermes/bin/hermes"

def _register_and_check_launcher_targets(launcher_path: str, cwd: str | None = None) -> Path | None:
    derived = _derive_checkout_roots_from_launcher(launcher_path, cwd=cwd)
    for dr in derived:
        if dr not in active_probe_roots:
            active_probe_roots.append(dr)
    for dr in derived:
        if _checkout_lock_held(dr):
            return dr
    return None

def _selected_launcher_drifted_or_locked() -> bool:
    if not selected_launcher:
        return False
    sel_cwd = selected_launcher_cwd if selected_launcher_cwd is not None else (str(selected_root) if selected_root.is_dir() else None)
    if _register_and_check_launcher_targets(selected_launcher, cwd=sel_cwd) is not None:
        return True
    if selected_launcher_fp is not None and _launcher_fingerprint(selected_launcher, cwd=sel_cwd) != selected_launcher_fp:
        return True
    return False

def _staged_launcher_mismatches_root(launcher_path: str, expected_root: Path) -> bool:
    exp_cwd = str(expected_root)
    _exec_targets, _exec_binaries, _direct_roots, uses_caller_rel, has_unres_exec = _inspect_shell_forwarder_targets_ex(launcher_path, cwd=exp_cwd)
    if uses_caller_rel or has_unres_exec:
        return True
    direct_roots = _direct_staged_checkout_roots(launcher_path, cwd=exp_cwd)
    if not direct_roots:
        return False
    try:
        expected_canon = expected_root.resolve()
    except OSError:
        expected_canon = expected_root
    for direct in direct_roots:
        try:
            if direct.resolve() != expected_canon:
                return True
        except OSError:
            if str(direct) != str(expected_canon):
                return True
    return False

if not ignore_existing_env:
    if has_live_update_marker(hermes_home_path):
        has_existing = 1
        live_update = 1
    elif staged_cli.is_file():
        staged_fp = _launcher_fingerprint(str(staged_cli), cwd=rt_str)
        held_staged_target = _register_and_check_launcher_targets(str(staged_cli), cwd=rt_str)
        if held_staged_target is not None:
            has_existing = 1
            live_update = 1
            try:
                if held_staged_target.resolve() != runtime.resolve():
                    published_install_root = held_staged_target
            except OSError:
                published_install_root = held_staged_target
        elif _staged_launcher_mismatches_root(str(staged_cli), runtime):
            # Reject cross-checkout or caller-relative staged launcher (after gating
            # its physical target above) so A's settings never pair with B's binary.
            pass
        elif os.access(staged_cli, os.X_OK) and _is_regular_main_py(runtime):
            st, sout = run_bounded(
                [str(staged_cli), "--version"],
                retries=1,
                capture_stdout=True,
                treat_sigterm_as_timeout=False,
                launcher_path=str(staged_cli),
                expected_fp=staged_fp,
                launcher_cwd=rt_str,
            )
            if st == "live_update":
                has_existing = 1
                live_update = 1
            elif st == "timeout":
                if check_packaged_compat(force_check=True) in ("ok", "indeterminate"):
                    has_existing = 1
                    probe_timed_out = 1
            elif st == "ok" and _version_output_matches_root(sout, runtime, require_reported=((runtime / "pm").is_dir() or (runtime / "hermes_cli/_launchers.py").is_file())):
                if check_packaged_compat() in ("ok", "indeterminate"):
                    has_existing = 1
                    selected_launcher = str(staged_cli)
                    selected_launcher_fp = staged_fp
                    selected_launcher_cwd = rt_str
                    pm_st, pm_py = resolve_pm_python(str(staged_cli), expected_fp=staged_fp, launcher_cwd=rt_str)
                    if pm_st == "live_update":
                        live_update = 1
                        runtime_python = ""
                    else:
                        runtime_python = pm_py
                else:
                    canonical_legacy_only = True
    elif _is_regular_main_py(runtime):
        timed_out = False
        matched_cli = ""
        rejected_hist = False
        selected_legacy = False
        if (runtime / "hermes_cli/_launchers.py").is_file():
            cands = []
            if export_home and home_dir:
                cands.append(os.path.join(home_dir, ".local/bin/hermes"))
            cands.append(os.path.join(hermes_home, "bin/hermes"))
            seen = set()
            hist_cwd = rt_str if runtime.is_dir() else os.getcwd()
            hist_env = {**base_env, "HERMES_INSTALL_ROOT": rt_str}
            for cand in cands:
                if cand in seen or not is_exec_file(cand):
                    continue
                seen.add(cand)
                cand_fp = _launcher_fingerprint(cand, cwd=hist_cwd)
                held_hist_target = _register_and_check_launcher_targets(cand, cwd=hist_cwd)
                if held_hist_target is not None:
                    has_existing = 1
                    live_update = 1
                    try:
                        if held_hist_target.resolve() != runtime.resolve():
                            published_install_root = held_hist_target
                    except OSError:
                        published_install_root = held_hist_target
                    break
                st, out = run_bounded([cand, "--version"], env=hist_env, cwd=hist_cwd, launcher_path=cand, expected_fp=cand_fp, launcher_cwd=hist_cwd)
                if st == "live_update":
                    has_existing = 1
                    live_update = 1
                    break
                if st == "timeout":
                    timed_out = True
                    hist_timed_out_cands.add(cand)
                    continue
                if st == "ok" and matches_install_dir(out):
                    if _staged_launcher_mismatches_root(cand, runtime):
                        rejected_hist = True
                        continue
                    hst, hout = run_bounded(
                        [cand, "--version"],
                        env=base_env,
                        cwd=hist_cwd,
                        retries=1,
                        capture_stdout=True,
                        treat_sigterm_as_timeout=False,
                        launcher_path=cand,
                        expected_fp=cand_fp,
                        launcher_cwd=hist_cwd,
                    )
                    if hst == "live_update":
                        matched_cli = cand
                        has_existing = 1
                        live_update = 1
                        break
                    if hst == "timeout":
                        timed_out = True
                        hist_timed_out_cands.add(cand)
                        continue
                    if hst == "ok" and _version_output_matches_root(hout, runtime, require_reported=True):
                        matched_cli = cand
                        if check_packaged_compat() in ("ok", "indeterminate"):
                            has_existing = 1
                            selected_launcher = cand
                            selected_launcher_fp = cand_fp
                            selected_launcher_cwd = hist_cwd
                            pm_st, pm_py = resolve_pm_python(cand, expected_fp=cand_fp, launcher_cwd=hist_cwd)
                            if pm_st == "live_update":
                                live_update = 1
                                runtime_python = ""
                            else:
                                runtime_python = pm_py
                        else:
                            canonical_legacy_only = True
                        break
                    rejected_hist = True
                    continue
        if not live_update and not matched_cli and not rejected_hist and not (runtime / "pm").exists():
            legacy_cli = runtime / "venv/bin/hermes"
            if legacy_cli.is_file():
                selected_legacy = True
                legacy_fp = _launcher_fingerprint(str(legacy_cli), cwd=rt_str)
                held_leg_target = _register_and_check_launcher_targets(str(legacy_cli), cwd=rt_str)
                if held_leg_target is not None:
                    has_existing = 1
                    live_update = 1
                    try:
                        if held_leg_target.resolve() != runtime.resolve():
                            published_install_root = held_leg_target
                    except OSError:
                        published_install_root = held_leg_target
                elif _staged_launcher_mismatches_root(str(legacy_cli), runtime):
                    pass
                elif os.access(legacy_cli, os.X_OK):
                    st, lout = run_bounded(
                        [str(legacy_cli), "--version"],
                        retries=1,
                        capture_stdout=True,
                        treat_sigterm_as_timeout=False,
                        launcher_path=str(legacy_cli),
                        expected_fp=legacy_fp,
                        launcher_cwd=rt_str,
                    )
                    if st == "live_update":
                        has_existing = 1
                        live_update = 1
                    elif st == "timeout":
                        if check_packaged_compat(force_check=True) in ("ok", "indeterminate"):
                            has_existing = 1
                            probe_timed_out = 1
                    elif st == "ok" and _version_output_matches_root(lout, runtime, require_reported=((runtime / "pm").is_dir() or (runtime / "hermes_cli/_launchers.py").is_file())):
                        if check_packaged_compat() in ("ok", "indeterminate"):
                            has_existing = 1
                            selected_launcher = str(legacy_cli)
                            selected_launcher_fp = legacy_fp
                            selected_launcher_cwd = rt_str
                            legacy_py = str(runtime / "venv/bin/python")
                            if is_exec_file(legacy_py):
                                runtime_python = legacy_py
                        else:
                            canonical_legacy_only = True
        if not live_update and not has_existing and not matched_cli and not selected_legacy and timed_out:
            if check_packaged_compat(force_check=True) in ("ok", "indeterminate"):
                has_existing = 1
                probe_timed_out = 1

    # Mirror Electron's rung 5 (resolvePublishedLauncherInstall): when the
    # canonical runtime is absent, broken, or legacy with no native app to serve
    # it, inspect published user-bin launchers so a working or held custom
    # checkout is neither hidden behind HERMES_DESKTOP_IGNORE_EXISTING=1 nor missed.
    if not live_update and not has_existing and not (canonical_legacy_only and has_native) and not has_explicit_override:
        pub_cands = []
        if export_home and home_dir:
            pub_cands.append(os.path.join(home_dir, ".local/bin/hermes"))
        pub_cands.append(os.path.join(hermes_home, "bin/hermes"))
        try:
            canon_resolved = runtime.resolve(strict=True)
        except OSError:
            canon_resolved = None
        seen_pub = set()
        pub_timed_out = False
        pub_timed_out_root: Path | None = None
        pub_discovery_cwd = os.getcwd()
        for cand in pub_cands:
            if cand in seen_pub or not is_exec_file(cand):
                continue
            seen_pub.add(cand)
            cand_fp = _launcher_fingerprint(cand, cwd=pub_discovery_cwd)
            static_pubs = _derive_checkout_roots_from_launcher(cand, cwd=pub_discovery_cwd)
            for sp in static_pubs:
                if sp not in active_probe_roots:
                    active_probe_roots.append(sp)
            held_static = next((sp for sp in static_pubs if _checkout_lock_held(sp)), None)
            if held_static is not None:
                published_install_root = held_static
                has_existing = 1
                live_update = 1
                break
            if selected_legacy and cand in hist_timed_out_cands:
                continue
            _pub_et, _pub_eb, _pub_dr, pub_uses_rel, pub_has_unres = _inspect_shell_forwarder_targets_ex(cand, cwd=pub_discovery_cwd)
            if pub_uses_rel:
                continue
            direct_pub_roots = _direct_staged_checkout_roots(cand, cwd=pub_discovery_cwd)
            unambiguous_pub = (
                direct_pub_roots[0]
                if (not pub_uses_rel and not pub_has_unres and len(direct_pub_roots) == 1)
                else None
            )
            pst, pout = run_bounded(
                [cand, "--version"],
                env=base_env,
                cwd=pub_discovery_cwd,
                launcher_path=cand,
                expected_fp=cand_fp,
                launcher_cwd=pub_discovery_cwd,
            )
            if pst == "live_update":
                held_now = next((sp for sp in static_pubs if _checkout_lock_held(sp)), None)
                if held_now is not None:
                    published_install_root = held_now
                elif unambiguous_pub is not None:
                    published_install_root = unambiguous_pub
                has_existing = 1
                live_update = 1
                break
            if pst == "timeout":
                # Keep checking remaining candidates (matching Electron's rung 5)
                # so a healthy second published launcher is not hidden by an earlier timeout.
                pub_timed_out = True
                if pub_timed_out_root is None and unambiguous_pub is not None:
                    pub_timed_out_root = unambiguous_pub
                continue
            if pst == "ok":
                rep_state, rep_root = _parse_install_dir_report(pout)
                if rep_state == "invalid":
                    continue
                pub_root = rep_root if rep_state == "valid" else unambiguous_pub
                if pub_root is None:
                    continue
                if canon_resolved is not None and pub_root == canon_resolved:
                    continue
                # Register pub_root BEFORE compatibility and installation-launcher probes
                # so run_bounded() and final selection always guard it.
                if pub_root not in active_probe_roots:
                    active_probe_roots.append(pub_root)
                # Check checkout lock BEFORE requiring hermes_cli/main.py so a
                # checkout mid-update with transiently missing files still blocks.
                if _checkout_lock_held(pub_root):
                    published_install_root = pub_root
                    has_existing = 1
                    live_update = 1
                    break
                if not _is_regular_main_py(pub_root):
                    continue
                compat_verdict = check_packaged_compat(force_check=True, target_root=pub_root)
                if _checkout_lock_held(pub_root):
                    published_install_root = pub_root
                    has_existing = 1
                    live_update = 1
                    break
                if compat_verdict not in ("ok", "indeterminate"):
                    continue
                # Mirror Electron's resolveSourceInstallationBackend(pub_root):
                # validate staged, historical exact-root (HERMES_INSTALL_ROOT=pub_root),
                # or pre-PM legacy launcher before committing pub_root for settings.
                pub_rt_str = str(pub_root)
                staged_pub = pub_root / ".hermes/bin/hermes"
                pub_launcher = ""
                pub_launcher_fp: str | None = None
                pub_launcher_cwd: str | None = None
                pub_confirmed = False
                if staged_pub.is_file():
                    staged_pub_fp = _launcher_fingerprint(str(staged_pub), cwd=pub_rt_str)
                    held_sp = _register_and_check_launcher_targets(str(staged_pub), cwd=pub_rt_str)
                    if held_sp is not None:
                        published_install_root = held_sp
                        has_existing = 1
                        live_update = 1
                        break
                    if _staged_launcher_mismatches_root(str(staged_pub), pub_root):
                        continue
                    if not os.access(staged_pub, os.X_OK):
                        continue
                    ust, usout = run_bounded(
                        [str(staged_pub), "--version"],
                        env=base_env,
                        cwd=pub_rt_str,
                        retries=1,
                        capture_stdout=True,
                        treat_sigterm_as_timeout=False,
                        launcher_path=str(staged_pub),
                        expected_fp=staged_pub_fp,
                        launcher_cwd=pub_rt_str,
                    )
                    if ust == "live_update" or _checkout_lock_held(pub_root):
                        published_install_root = pub_root
                        has_existing = 1
                        live_update = 1
                        break
                    if ust == "timeout":
                        pub_timed_out = True
                        if pub_timed_out_root is None:
                            pub_timed_out_root = pub_root
                        continue
                    if ust != "ok" or not _version_output_matches_root(usout, pub_root, require_reported=((pub_root / "pm").is_dir() or (pub_root / "hermes_cli/_launchers.py").is_file())):
                        continue
                    pub_launcher = str(staged_pub)
                    pub_launcher_fp = staged_pub_fp
                    pub_launcher_cwd = pub_rt_str
                    pub_confirmed = True
                else:
                    pub_hist_timed_out = False
                    pub_hist_rejected = False
                    if (pub_root / "hermes_cli/_launchers.py").is_file():
                        pub_hist_env = {**base_env, "HERMES_INSTALL_ROOT": pub_rt_str}
                        seen_ph = set()
                        for hcand in pub_cands:
                            if hcand in seen_ph or not is_exec_file(hcand):
                                continue
                            seen_ph.add(hcand)
                            hcand_fp = _launcher_fingerprint(hcand, cwd=pub_rt_str)
                            held_hp = _register_and_check_launcher_targets(hcand, cwd=pub_rt_str)
                            if held_hp is not None:
                                published_install_root = held_hp
                                has_existing = 1
                                live_update = 1
                                break
                            hist_st, hist_out = run_bounded(
                                [hcand, "--version"],
                                env=pub_hist_env,
                                cwd=pub_rt_str,
                                launcher_path=hcand,
                                expected_fp=hcand_fp,
                                launcher_cwd=pub_rt_str,
                            )
                            if hist_st == "live_update" or _checkout_lock_held(pub_root):
                                published_install_root = pub_root
                                has_existing = 1
                                live_update = 1
                                break
                            if hist_st == "timeout":
                                pub_hist_timed_out = True
                                continue
                            if hist_st == "ok" and _extract_install_dir(hist_out) == pub_root:
                                if _staged_launcher_mismatches_root(hcand, pub_root):
                                    pub_hist_rejected = True
                                    continue
                                h_use_st, h_use_out = run_bounded(
                                    [hcand, "--version"],
                                    env=base_env,
                                    cwd=pub_rt_str,
                                    retries=1,
                                    capture_stdout=True,
                                    treat_sigterm_as_timeout=False,
                                    launcher_path=hcand,
                                    expected_fp=hcand_fp,
                                    launcher_cwd=pub_rt_str,
                                )
                                if h_use_st == "live_update" or _checkout_lock_held(pub_root):
                                    published_install_root = pub_root
                                    has_existing = 1
                                    live_update = 1
                                    break
                                if h_use_st == "timeout":
                                    pub_hist_timed_out = True
                                    continue
                                if h_use_st == "ok" and _version_output_matches_root(h_use_out, pub_root, require_reported=True):
                                    pub_launcher = hcand
                                    pub_launcher_fp = hcand_fp
                                    pub_launcher_cwd = pub_rt_str
                                    pub_confirmed = True
                                    pub_hist_rejected = False
                                    break
                                pub_hist_rejected = True
                                continue
                    if live_update:
                        break
                    if not pub_confirmed and not pub_hist_rejected and not (pub_root / "pm").exists():
                        pub_legacy_cli = pub_root / "venv/bin/hermes"
                        if pub_legacy_cli.is_file():
                            pub_leg_fp = _launcher_fingerprint(str(pub_legacy_cli), cwd=pub_rt_str)
                            held_pl = _register_and_check_launcher_targets(str(pub_legacy_cli), cwd=pub_rt_str)
                            if held_pl is not None:
                                published_install_root = held_pl
                                has_existing = 1
                                live_update = 1
                                break
                            if not _staged_launcher_mismatches_root(str(pub_legacy_cli), pub_root) and os.access(pub_legacy_cli, os.X_OK):
                                l_use_st, l_use_out = run_bounded(
                                    [str(pub_legacy_cli), "--version"],
                                    env=base_env,
                                    cwd=pub_rt_str,
                                    retries=1,
                                    capture_stdout=True,
                                    treat_sigterm_as_timeout=False,
                                    launcher_path=str(pub_legacy_cli),
                                    expected_fp=pub_leg_fp,
                                    launcher_cwd=pub_rt_str,
                                )
                                if l_use_st == "live_update" or _checkout_lock_held(pub_root):
                                    published_install_root = pub_root
                                    has_existing = 1
                                    live_update = 1
                                    break
                                if l_use_st == "timeout":
                                    pub_hist_timed_out = True
                                elif l_use_st == "ok" and _version_output_matches_root(l_use_out, pub_root, require_reported=((pub_root / "pm").is_dir() or (pub_root / "hermes_cli/_launchers.py").is_file())):
                                    pub_launcher = str(pub_legacy_cli)
                                    pub_launcher_fp = pub_leg_fp
                                    pub_launcher_cwd = pub_rt_str
                                    pub_confirmed = True
                    if not pub_confirmed:
                        if pub_hist_timed_out:
                            pub_timed_out = True
                            if pub_timed_out_root is None:
                                pub_timed_out_root = pub_root
                        continue
                published_install_root = pub_root
                selected_root = pub_root
                selected_launcher = pub_launcher
                selected_launcher_fp = pub_launcher_fp
                selected_launcher_cwd = pub_launcher_cwd
                has_existing = 1
                pm_st, pm_py = resolve_pm_python(pub_launcher, expected_fp=pub_launcher_fp, target_root=pub_root, launcher_cwd=pub_launcher_cwd)
                if pm_st == "live_update":
                    live_update = 1
                    runtime_python = ""
                elif pm_st == "ok":
                    runtime_python = pm_py
                elif not (pub_root / "pm").exists():
                    pub_legacy_py = str(pub_root / "venv/bin/python")
                    if is_exec_file(pub_legacy_py):
                        runtime_python = pub_legacy_py
                break
        if not live_update and not has_existing and pub_timed_out:
            has_existing = 1
            probe_timed_out = 1
            if pub_timed_out_root is not None:
                published_install_root = pub_timed_out_root

def _clear_deferred_env(target_env: dict[str, str], *, preserve_handoff_id: bool = False) -> None:
    for _k in (
        DEFERRED_WRAPPER_ENV,
        DEFERRED_ARGS_ENV,
        DEFERRED_ARGS_CHUNKS_ENV,
        DEFERRED_DROP_ENV,
        DEFERRED_COUNT_ENV,
        CHECK_COMPAT_ROOT_ENV,
        PREDICT_SELECTION_ENV,
    ):
        target_env.pop(_k, None)
    if not preserve_handoff_id:
        target_env.pop(DEFERRED_HANDOFF_RUN_ID_ENV, None)
        target_env.pop(DEFERRED_HANDOFF_STARTED_AT_ENV, None)
    for _k in [k for k in target_env if k.startswith(DEFERRED_ARGS_CHUNK_PREFIX)]:
        target_env.pop(_k, None)

def _options_before_double_dash(argv: list[str]) -> list[str]:
    try:
        return argv[:argv.index("--")]
    except ValueError:
        return argv

def _strip_relaunch_flag(argv: list[str]) -> list[str]:
    try:
        idx = argv.index("--")
        head, tail = argv[:idx], argv[idx:]
    except ValueError:
        head, tail = argv, []
    return [a for a in head if a != BUNDLE_SWAP_RELAUNCH_FLAG] + tail

is_deferred_relaunch = BUNDLE_SWAP_RELAUNCH_FLAG in _options_before_double_dash(args)
try:
    raw_defer_count = int(os.environ.get(DEFERRED_COUNT_ENV, "0"))
    defer_count = raw_defer_count if raw_defer_count >= 0 else 0
except ValueError:
    defer_count = 0
if is_deferred_relaunch and defer_count == 0:
    defer_count = 1
env = os.environ.copy()
env.pop("HERMES_INSTALL_ROOT", None)
_clear_deferred_env(env, preserve_handoff_id=is_deferred_relaunch)
flags, gpu, store, ozone, a11y = [], "auto", "auto", "auto", True
used_settings = False
settings_path_override = None
config_needs_patched = False

def _load_runtime_settings() -> None:
    global flags, gpu, store, ozone, a11y, used_settings, settings_path_override, live_update, config_needs_patched
    active_rt = selected_root
    active_rt_str = str(active_rt)
    if not (has_existing == 1 and live_update == 0 and probe_timed_out == 0 and is_exec_file(runtime_python) and _is_regular_main_py(active_rt)):
        return
    helper = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "rt = sys.argv[1]\n"
        "hh = sys.argv[2]\n"
        "sys.path.insert(0, rt)\n"
        "os.environ['HERMES_HOME'] = hh\n"
        "if Path(rt, 'hermes_cli/main_desktop.py').is_file():\n"
        "    from hermes_cli.main_desktop import _desktop_launch_options\n"
        "else:\n"
        "    from hermes_cli.main import _desktop_launch_options\n"
        "from hermes_constants import with_hermes_node_path\n"
        "raw_flags, raw_gpu, raw_store, raw_ozone, *extra = _desktop_launch_options()\n"
        "try:\n"
        "    from hermes_cli.config import load_config\n"
        "    _cfg_raw = ((load_config() or {}).get('desktop') or {}).get('electron_flags')\n"
        "    if isinstance(_cfg_raw, (list, tuple)):\n"
        "        raw_flags = [str(f) for f in _cfg_raw]\n"
        "except Exception:\n"
        "    pass\n"
        "if not isinstance(raw_flags, (list, tuple)) or not all(isinstance(f, str) for f in raw_flags):\n"
        "    raise TypeError('desktop.electron_flags must be a sequence of strings')\n"
        "raw_flags = list(raw_flags)\n"
        "total_b = 0\n"
        "oversized_or_nul = False\n"
        "for f in raw_flags:\n"
        "    eb = len(os.fsencode(f))\n"
        "    total_b += eb\n"
        "    if '\\0' in f or eb > 131071 or total_b > 524288:\n"
        "        oversized_or_nul = True\n"
        "        break\n"
        "if oversized_or_nul:\n"
        "    print(json.dumps({'invalid_flags': True, 'needs_patched': True}))\n"
        "else:\n"
        "    node_env = with_hermes_node_path({**os.environ, 'HERMES_HOME': hh})\n"
        "    print(json.dumps({\n"
        "        'flags': raw_flags,\n"
        "        'gpu': raw_gpu if isinstance(raw_gpu, str) else 'auto',\n"
        "        'store': raw_store if isinstance(raw_store, str) else 'auto',\n"
        "        'ozone': raw_ozone if isinstance(raw_ozone, str) else 'auto',\n"
        "        'a11y': bool(extra[0]) if extra else True,\n"
        "        'path': node_env.get('PATH'),\n"
        "    }))\n"
    )
    if not ignore_existing_env and (has_live_update_marker(hermes_home_path) or _selected_launcher_drifted_or_locked()):
        live_update = 1
        return
    child_env = {**env, "HERMES_HOME": hermes_home}
    st, out = run_bounded(
        [runtime_python, "-I", "-c", helper, active_rt_str, hermes_home],
        env=child_env,
        retries=0,
        capture_stdout=True,
        cwd=None,
        launcher_path=(selected_launcher or None),
        expected_fp=selected_launcher_fp,
        launcher_cwd=(selected_launcher_cwd if selected_launcher_cwd is not None else (active_rt_str if active_rt.is_dir() else None)),
    )
    if st == "live_update":
        live_update = 1
        return
    if st == "overflow":
        config_needs_patched = True
    try:
        if st != "ok":
            raise RuntimeError(f"settings probe status={st}")
        payload = json.loads(out)
        if not isinstance(payload, dict):
            raise TypeError("settings payload must be a dict")
        if payload.get("needs_patched"):
            config_needs_patched = True
        if payload.get("invalid_flags"):
            raise ValueError("desktop.electron_flags contains NUL or exceeds safe limits")
        raw_flags = payload.get("flags", [])
        if not isinstance(raw_flags, list):
            raise TypeError("desktop.electron_flags must be a list")
        # Record patched-Electron requirement BEFORE rejecting NUL-bearing or
        # oversized flags so Electron's own YAML reader cannot run unpatched.
        if _args_need_patched_electron(raw_flags):
            config_needs_patched = True
        total_flag_bytes = 0
        for f in raw_flags:
            if not isinstance(f, str) or "\0" in f:
                raise TypeError("desktop.electron_flags entries must be NUL-free strings")
            enc_len = len(os.fsencode(f))
            if enc_len > MAX_ARG_BYTES:
                raise ValueError("desktop.electron_flags entry exceeds MAX_ARG_STRLEN")
            total_flag_bytes += enc_len
            if total_flag_bytes > MAX_TOTAL_FLAG_BYTES:
                raise ValueError("desktop.electron_flags total size exceeds safe limit")
        raw_gpu = payload.get("gpu", "auto")
        raw_store = payload.get("store", "auto")
        raw_ozone = payload.get("ozone", "auto")
        raw_a11y = payload.get("a11y", True)
        raw_path = payload.get("path")
        flags = list(raw_flags)
        gpu = raw_gpu if isinstance(raw_gpu, str) and "\0" not in raw_gpu and len(os.fsencode(raw_gpu)) <= MAX_ARG_BYTES else "auto"
        store = raw_store if isinstance(raw_store, str) and "\0" not in raw_store and len(os.fsencode(raw_store)) <= MAX_ARG_BYTES else "auto"
        ozone = raw_ozone if isinstance(raw_ozone, str) and "\0" not in raw_ozone and len(os.fsencode(raw_ozone)) <= MAX_ARG_BYTES else "auto"
        a11y = bool(raw_a11y)
        if isinstance(raw_path, str) and "\0" not in raw_path and len(os.fsencode(raw_path)) <= MAX_ARG_BYTES:
            settings_path_override = raw_path
        used_settings = True
    except (ValueError, TypeError, RecursionError, RuntimeError):
        flags, gpu, store, ozone, a11y = [], "auto", "auto", "auto", True
        settings_path_override = None
        used_settings = False
        print("Could not load Hermes desktop settings; using launch defaults.", file=sys.stderr)

_load_runtime_settings()

def _normalize_ozone_switches(argv: list[str], *, drop_dangling: bool = False) -> list[str]:
    out = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            out.extend(argv[i:])
            break
        if arg == "--js-flags" and drop_dangling:
            if i + 1 < len(argv) and argv[i + 1] != "--":
                nxt = argv[i + 1]
                if not nxt.strip():
                    # Consume empty/whitespace value placeholder so a following switch
                    # (e.g. `--disable-gpu`) cannot slide into `--js-flags`.
                    i += 2
                    continue
                joined = f"--js-flags={nxt}"
                if len(os.fsencode(joined)) <= MAX_ARG_BYTES:
                    out.append(joined)
                    i += 2
                    continue
                i += 2
                continue
            i += 1
            continue
        if arg in ("--ozone-platform", "--ozone-platform-hint"):
            if i + 1 < len(argv):
                nxt = argv[i + 1]
                if drop_dangling and not nxt.strip():
                    # Consume empty/whitespace placeholder from YAML so a later token cannot slide in.
                    i += 2
                    continue
                if _is_valid_ozone_value(nxt):
                    joined = f"{arg}={nxt}"
                    if len(os.fsencode(joined)) <= MAX_ARG_BYTES:
                        out.append(joined)
                        i += 2
                        continue
                    if drop_dangling:
                        i += 2
                        continue
                    out.append(arg)
                    out.append(nxt)
                    i += 2
                    continue
            if drop_dangling:
                i += 1
                continue
        if drop_dangling and not arg.strip():
            i += 1
            continue
        out.append(arg)
        i += 1
    return out

def _has_nvidia_proprietary() -> bool:
    try:
        return "Open Kernel Module" not in Path("/proc/driver/nvidia/version").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False

def _is_remote_display(current_env: dict[str, str]) -> bool:
    if current_env.get("SSH_CONNECTION") or current_env.get("SSH_CLIENT") or current_env.get("SSH_TTY"):
        return True
    display = current_env.get("DISPLAY", "")
    return ":" in display and bool(display.split(":", 1)[0])

def _resolve_final_exec(with_settings: bool, *, _rechecked: bool = False):
    global has_existing, live_update, used_settings
    currently_live = (not ignore_existing_env) and (has_live_update_marker(hermes_home_path) or _selected_launcher_drifted_or_locked())
    if currently_live:
        has_existing = 1
        live_update = 1
        with_settings = False
        used_settings = False

    if not native_candidate or has_existing == 0 or live_update == 1 or probe_timed_out == 1 or ignore_existing_env or published_install_root is not None:
        native = PACKAGED_APP
        packaged_app = True
    elif (prefer_patched_for_caller or config_needs_patched) and check_packaged_compat(force_check=True) in ("ok", "indeterminate"):
        native = PACKAGED_APP
        packaged_app = True
    elif is_exec_file(native_candidate):
        native = native_candidate
        packaged_app = False
    else:
        native = PACKAGED_APP
        packaged_app = True

    # Never hand an incompatible legacy checkout to packaged v1.0.8 once no
    # update holds the checkout, even if an earlier probe latched live_update,
    # the native binary disappeared mid-launch, or HERMES_DESKTOP_IGNORE_EXISTING=0.
    # Assess compatibility against the effective backend when an explicit override is set.
    compat_root: Path | None
    if override_root_path is not None and _is_regular_main_py(override_root_path):
        compat_root = override_root_path
    elif has_cli_override:
        compat_root = _cli_override_checkout_root()
    elif published_install_root is not None:
        compat_root = published_install_root
    else:
        compat_root = runtime

    definitively_incompatible = False
    if (
        packaged_app
        and not currently_live
        and not ignore_existing_env
        and compat_root is not None
        and check_packaged_compat(force_check=True, target_root=compat_root) == "fail"
    ):
        has_existing = 0
        definitively_incompatible = True
        with_settings = False
        used_settings = False

    launch_env = env.copy()
    launch_env.pop(CHECK_COMPAT_ROOT_ENV, None)
    launch_env.pop(PREDICT_SELECTION_ENV, None)
    if packaged_app and has_cli_override:
        cli_hint_root = _cli_override_checkout_root()
        if cli_hint_root is not None:
            launch_env[CLI_CHECKOUT_ROOT_ENV] = str(cli_hint_root)
        else:
            launch_env.pop(CLI_CHECKOUT_ROOT_ENV, None)
    else:
        launch_env.pop(CLI_CHECKOUT_ROOT_ENV, None)
    if packaged_app and published_install_root is not None:
        launch_env[PUBLISHED_CHECKOUT_ROOT_ENV] = str(published_install_root)
    else:
        launch_env.pop(PUBLISHED_CHECKOUT_ROOT_ENV, None)
    if packaged_app:
        launch_env[COMPAT_WRAPPER_ENV] = self_wrapper
    else:
        launch_env.pop(COMPAT_WRAPPER_ENV, None)
    if not export_home:
        launch_env.pop("HERMES_HOME", None)
    if not packaged_app:
        if open_updates_on_launch:
            print(
                "Opening the legacy Hermes Desktop build for compatibility with the current CLI; open Updates from the menu to retry the update.",
                file=sys.stderr,
            )
        launch_env.pop(OPEN_UPDATES_ON_LAUNCH_ENV, None)
    if definitively_incompatible and not has_explicit_override:
        launch_env["HERMES_DESKTOP_IGNORE_EXISTING"] = "1"
    elif has_existing == 0 and not has_explicit_override:
        if not launch_env.get("HERMES_DESKTOP_IGNORE_EXISTING"):
            launch_env["HERMES_DESKTOP_IGNORE_EXISTING"] = "1"

    cur_flags = flags if with_settings else []
    cur_gpu = gpu if with_settings else "auto"
    cur_store = store if with_settings else "auto"
    cur_ozone = ozone if with_settings else "auto"
    cur_a11y = a11y if with_settings else True
    if with_settings and settings_path_override is not None:
        launch_env["PATH"] = settings_path_override

    # Mirror hermes_cli/main_desktop.py: Chromium's ProcessSingleton binds
    # $TMPDIR/scoped_dirXXXXXX/SingletonSocket (33 bytes after TMPDIR) inside Linux's
    # 107-byte sun_path limit.
    tmpdir = launch_env.get("TMPDIR", "")
    if len(os.fsencode(tmpdir)) > 74 and os.path.isdir("/tmp"):
        launch_env["HERMES_DESKTOP_TMPDIR"] = tmpdir
        launch_env["TMPDIR"] = "/tmp"

    synthesized_env_keys = []
    launch_env["HERMES_DESKTOP_CWD"] = os.getcwd()
    if cur_gpu != "auto" and "HERMES_DESKTOP_DISABLE_GPU" not in launch_env:
        launch_env["HERMES_DESKTOP_DISABLE_GPU"] = cur_gpu
        synthesized_env_keys.append("HERMES_DESKTOP_DISABLE_GPU")
    if cur_ozone != "auto" and "ELECTRON_OZONE_PLATFORM_HINT" not in launch_env:
        launch_env["ELECTRON_OZONE_PLATFORM_HINT"] = cur_ozone
        synthesized_env_keys.append("ELECTRON_OZONE_PLATFORM_HINT")
    if "HERMES_DESKTOP_PASSWORD_STORE" not in launch_env:
        launch_env["HERMES_DESKTOP_PASSWORD_STORE"] = cur_store if cur_store != "auto" else "gnome-libsecret"
        synthesized_env_keys.append("HERMES_DESKTOP_PASSWORD_STORE")
    # The app keeps its accessibility tree on unless told otherwise, so bridge only the opt-out.
    if not cur_a11y and "HERMES_DESKTOP_RENDERER_ACCESSIBILITY" not in launch_env:
        launch_env["HERMES_DESKTOP_RENDERER_ACCESSIBILITY"] = "0"
        synthesized_env_keys.append("HERMES_DESKTOP_RENDERER_ACCESSIBILITY")

    _clear_deferred_env(launch_env, preserve_handoff_id=is_deferred_relaunch)
    effective_caller_args = list(args)
    can_defer_relaunch = (
        live_update == 1
        and has_existing == 1
        and not ignore_existing_env
        and (not is_deferred_relaunch or defer_count < MAX_DEFERRED_RELAUNCHES)
    )
    if can_defer_relaunch:
        if is_deferred_relaunch:
            effective_caller_args = _strip_relaunch_flag(effective_caller_args)
        launch_env[DEFERRED_WRAPPER_ENV] = self_wrapper
        launch_env[DEFERRED_COUNT_ENV] = str(defer_count + 1)
        launch_env[DEFERRED_DROP_ENV] = json.dumps(synthesized_env_keys, separators=(",", ":"))
        try:
            args_json = json.dumps(effective_caller_args, ensure_ascii=False, separators=(",", ":"))
            args_json_bytes = len(os.fsencode(f"{DEFERRED_ARGS_ENV}={args_json}"))
        except UnicodeEncodeError:
            args_json = json.dumps(effective_caller_args, ensure_ascii=True, separators=(",", ":"))
            args_json_bytes = len(os.fsencode(f"{DEFERRED_ARGS_ENV}={args_json}"))
        if args_json_bytes <= MAX_ARG_BYTES:
            launch_env[DEFERRED_ARGS_ENV] = args_json
        else:
            chunks = [args_json[i:i + MAX_ENV_CHUNK_CHARS] for i in range(0, len(args_json), MAX_ENV_CHUNK_CHARS)]
            launch_env[DEFERRED_ARGS_CHUNKS_ENV] = str(len(chunks))
            for idx, chunk in enumerate(chunks):
                launch_env[f"{DEFERRED_ARGS_CHUNK_PREFIX}{idx}"] = chunk

    # Always propagate any wrapper-observed live update identity atomically to
    # packaged Electron — even if that update finished mid-wrapper and
    # compatibility failed (`has_existing = 0`) — replacing any inherited pair.
    if packaged_app and observed_handoff_identity is not None:
        obs_run_id, obs_started_at = observed_handoff_identity
        launch_env.pop(DEFERRED_HANDOFF_RUN_ID_ENV, None)
        launch_env.pop(DEFERRED_HANDOFF_STARTED_AT_ENV, None)
        if obs_run_id is not None:
            launch_env[DEFERRED_HANDOFF_RUN_ID_ENV] = obs_run_id
        if obs_started_at is not None:
            launch_env[DEFERRED_HANDOFF_STARTED_AT_ENV] = str(obs_started_at)

    norm_flags = _normalize_ozone_switches(list(cur_flags), drop_dangling=True)
    if "--" in norm_flags:
        combined = norm_flags + effective_caller_args
    else:
        combined = norm_flags + _normalize_ozone_switches(effective_caller_args, drop_dangling=False)

    # v1.0.8+ handles Wayland, X11, NVIDIA proprietary fallback, forwarded displays,
    # and config.yaml electron_flags inside apps/desktop/electron/wslg-launch.ts.
    # Keep the wrapper's automatic Wayland default only for older native releases.
    uses_upstream_wslg_launch = packaged_app or (bool(rt_str) and (runtime / "apps/desktop/electron/wslg-launch.ts").is_file())
    effective_opts = _options_before_double_dash(combined)
    if (
        not uses_upstream_wslg_launch
        and (launch_env.get("WAYLAND_DISPLAY") or launch_env.get("XDG_SESSION_TYPE") == "wayland")
        and not _is_remote_display(launch_env)
        and "ELECTRON_OZONE_PLATFORM_HINT" not in launch_env
        and not any(arg == "--ozone-platform" or arg.startswith(("--ozone-platform=", "--ozone-platform-hint=")) for arg in effective_opts)
        and not _has_nvidia_proprietary()
    ):
        combined.insert(0, "--ozone-platform=wayland")

    # Recheck for a live update right before execve so an update starting during
    # compatibility inspection or argument preparation recomputes packaged
    # selection without runtime settings and exports deferred-relaunch state.
    if not currently_live and not ignore_existing_env and not _rechecked and (has_live_update_marker(hermes_home_path) or _selected_launcher_drifted_or_locked()):
        has_existing = 1
        live_update = 1
        used_settings = False
        return _resolve_final_exec(with_settings=False, _rechecked=True)

    return native, [native, "--disable-setuid-sandbox", *combined], launch_env

native, exec_argv, exec_env = _resolve_final_exec(with_settings=used_settings)
if os.environ.get(PREDICT_SELECTION_ENV) == "1":
    print("packaged" if native == PACKAGED_APP else "legacy-native")
    sys.exit(0)
try:
    os.execve(native, exec_argv, exec_env)
except OSError as exc:
    if exc.errno == errno.E2BIG and used_settings:
        print("Hermes desktop settings exceeded Linux argument limits; retrying with launch defaults.", file=sys.stderr)
        used_settings = False
        native, exec_argv, exec_env = _resolve_final_exec(with_settings=False)
        try:
            os.execve(native, exec_argv, exec_env)
        except OSError as exc2:
            if exc2.errno == errno.E2BIG and (DEFERRED_ARGS_ENV in exec_env or DEFERRED_ARGS_CHUNKS_ENV in exec_env):
                for _k in [k for k in exec_env if k == DEFERRED_ARGS_ENV or k == DEFERRED_ARGS_CHUNKS_ENV or k.startswith(DEFERRED_ARGS_CHUNK_PREFIX)]:
                    exec_env.pop(_k, None)
                os.execve(native, exec_argv, exec_env)
            raise
    elif exc.errno == errno.E2BIG and (DEFERRED_ARGS_ENV in exec_env or DEFERRED_ARGS_CHUNKS_ENV in exec_env):
        for _k in [k for k in exec_env if k == DEFERRED_ARGS_ENV or k == DEFERRED_ARGS_CHUNKS_ENV or k.startswith(DEFERRED_ARGS_CHUNK_PREFIX)]:
            exec_env.pop(_k, None)
        os.execve(native, exec_argv, exec_env)
    raise
PY
