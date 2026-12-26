#!/usr/bin/env python3
"""Exercise the provider against real, isolated tmux buffers and fake terminals."""
import base64
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = ROOT / "pkgbuilds/omarchy-nvim/remote_clipboard.lua"


def stop_proc(proc):
    try:
        proc.kill()
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        finally:
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass


def run_bounded(args, timeout, **kwargs):
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err, True
    except subprocess.TimeoutExpired:
        stop_proc(proc)
        return None, "", "", proc.poll() is not None
    except BaseException:
        stop_proc(proc)
        raise


def drain(fd, seconds=0.1):
    data = b""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            try:
                data += os.read(fd, 65536)
            except OSError:
                break
    return data


with tempfile.TemporaryDirectory(prefix="nvim-tmux-test-") as directory:
    root = Path(directory)
    command = ["tmux", "-S", str(root / "socket"), "-f", "/dev/null"]
    clients = []
    interrupted = []

    def tmux(*args):
        if interrupted:
            raise KeyboardInterrupt
        rc, out, err, _ = run_bounded(
            command + list(args), 15, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert rc is not None, f"tmux {args} timed out"
        assert rc == 0, err or f"tmux {args} exited {rc}"
        return out

    driver = root / "driver.lua"
    driver.write_text(r'''
local request = vim.json.decode(table.concat(vim.fn.readfile(vim.env.TEST_REQUEST), "\n"))
dofile(vim.env.TEST_PROVIDER).setup()
if request.operation == "copy" then
  vim.fn.setreg("+", request.lines, request.regtype or "v")
else
  local value = vim.g.clipboard.paste["+"]()
  local lines = type(value[1]) == "table" and value[1] or value
  io.write(vim.json.encode(lines))
end
''')

    def nvim(operation, lines=None, regtype="v"):
        if interrupted:
            raise KeyboardInterrupt
        request = root / "request.json"
        request.write_text(json.dumps(dict(operation=operation, lines=lines, regtype=regtype)))
        env = dict(os.environ)
        for key in ("WAYLAND_DISPLAY", "DISPLAY", "HERDR_PANE_ID", "SSH_TTY"):
            env.pop(key, None)
        env.update(
            TMUX=tmux("display-message", "-p", "#{socket_path},#{pid},0").strip(),
            TMUX_PANE=tmux("display-message", "-p", "-t", "A:0.0", "#{pane_id}").strip(),
            SSH_CONNECTION="test", TEST_PROVIDER=str(PROVIDER),
            TEST_REQUEST=str(request),
        )
        rc, out, err, _ = run_bounded(
            ["nvim", "--clean", "-n", "--headless", "-i", "NONE", "-l", str(driver)],
            15, env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        assert rc is not None, "nvim timed out"
        assert rc == 0, err or f"nvim exited {rc}"
        if operation == "paste":
            return json.loads(out)

    prev_sigint = signal.getsignal(signal.SIGINT)
    if prev_sigint is not signal.SIG_IGN:
        signal.signal(signal.SIGINT, lambda _s, _f: interrupted.append(True))

    try:
        tmux("new-session", "-d", "-s", "A")
        tmux("new-session", "-d", "-s", "B")
        tmux("set-option", "-s", "terminal-features", "xterm*:clipboard")
        tmux("set-option", "-g", "set-clipboard", "off")
        # Every nvim() call is a separate instance: clearing must be shared.
        nvim("copy", [""])
        assert nvim("paste") == [], "empty server clipboard did not stay empty"
        tmux("set-buffer", "older history")
        nvim("copy", ["private previous value"])
        assert nvim("paste") == ["private previous value"]
        history = tmux("list-buffers")
        for _ in range(2):
            nvim("copy", [""])
            assert nvim("paste") == [], "clear returned stale clipboard text"
        assert tmux("list-buffers") == history, "clear destroyed tmux history"
        tmux("set-buffer", "external copy")
        assert nvim("paste") == ["external copy"], "new copy did not supersede clear"
        nvim("copy", [""])
        nvim("copy", ["new Neovim copy"])
        assert nvim("paste") == ["new Neovim copy"]
        print("ok - shared empty clipboard, preserved history, and subsequent copies")

        for lines, regtype in [(["line"], "V"), (["a", "b"], "v"),
                               (["x" * (1024 * 1024 + 1)], "v"),
                               (["$(touch NEVER) `id`; quotes ' \"", "λ\u001b\n"], "v")]:
            nvim("copy", lines, regtype)
            # Neovim represents embedded NUL bytes as newline inside a list item.
            expected = list(lines)
            if regtype == "V":
                expected.append("")
            actual = nvim("paste")
            assert actual == expected, ("transport changed clipboard bytes", repr(actual)[:200], repr(expected)[:200])
        assert not (root / "NEVER").exists(), "clipboard content executed as shell code"
        print("ok - real transport: linewise, multiline, large and literal/control payloads")

        # Attach three PTYs, never the developer's terminal or clipboard.
        for session in ("A", "A", "B"):
            if interrupted:
                raise KeyboardInterrupt
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))

            def controlling_tty():
                os.setsid()
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)

            env = dict(os.environ, TERM="xterm-256color")
            env.pop("TMUX", None)
            env.pop("TMUX_PANE", None)
            process = subprocess.Popen(
                command + ["attach-session", "-t", session], stdin=slave,
                stdout=slave, stderr=slave, env=env, preexec_fn=controlling_tty,
            )
            os.close(slave)
            clients.append((master, process))
            drain(master)
        for policy in ("off", "on", "external", "off"):
            tmux("set-option", "-s", "set-clipboard", policy)
            for fd, _ in clients:
                drain(fd)
            payload = "synthetic-export-" + policy
            nvim("copy", [payload])
            outputs = [drain(fd, 0.3) for fd, _ in clients]
            exports = [b"\x1b]52;" in output for output in outputs]
            assert not exports[2], "clipboard escaped into an unrelated session"
            if policy == "off":
                assert not any(exports), "set-clipboard off leaked OSC 52"
            else:
                assert sum(exports[:2]) == 1, "expected one selected tmux client"
                assert any(base64.b64encode(payload.encode()) in output for output in outputs[:2])
            assert nvim("paste") == [payload], "export policy broke internal paste"
        print("ok - real clients: export policy, policy changes, selected-client isolation")
    finally:
        leaked = []
        try:
            # Kill sessions first so tmux exits cleanly via exit-empty even in
            # containers where kill-server's self-SIGTERM is blocked by LSM policy.
            # Block SIGINT across shutdown spawns so children inherit a blocked
            # mask across setsid() and cannot be killed by a process-group SIGINT.
            prev_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
            try:
                for shutdown_cmd in (["kill-session", "-t", "A"], ["kill-session", "-t", "B"], ["kill-server"]):
                    try:
                        _, _, _, exited = run_bounded(
                            command + shutdown_cmd,
                            5,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        if not exited:
                            leaked.append(" ".join(shutdown_cmd))
                    except OSError:
                        pass
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, prev_mask)
            for fd, process in clients:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    for stop in (process.terminate, process.kill):
                        try:
                            stop()
                            process.wait(timeout=2)
                            break
                        except (OSError, subprocess.SubprocessError):
                            pass
                    if process.poll() is None:
                        leaked.append(f"client:{process.pid}")

            def server_alive():
                try:
                    with socket.socket(socket.AF_UNIX) as probe:
                        probe.settimeout(0.2)
                        probe.connect(str(root / "socket"))
                except (FileNotFoundError, ConnectionRefusedError):
                    return False
                except OSError:
                    return True
                return True

            deadline = time.monotonic() + 2
            while (alive := server_alive()) and time.monotonic() < deadline:
                time.sleep(0.05)
            if alive:
                leaked.append("server")
        finally:
            if prev_sigint is not signal.SIG_IGN:
                signal.signal(signal.SIGINT, prev_sigint)
        if interrupted:
            raise KeyboardInterrupt
        if leaked and sys.exc_info()[0] is None:
            raise AssertionError(f"tmux processes still alive after cleanup: {leaked}")
