#!/bin/bash
set -euo pipefail

pkgdir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

pass() { printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n' "$1" >&2; exit 1; }

# 1. Static syntax and metadata checks.
bash -n "$pkgdir/granola-launcher.sh"
pass "granola-launcher.sh bash syntax"

python3 - "$pkgdir/patch-asar.py" "$pkgdir/com.granola.app.json" "$pkgdir/PKGBUILD" <<'PY'
import ast, json, pathlib, subprocess, sys

patch_py = pathlib.Path(sys.argv[1])
ast.parse(patch_py.read_text("utf-8"), filename=str(patch_py))

manifest = json.loads(pathlib.Path(sys.argv[2]).read_text("utf-8"))
assert manifest["name"] == "com.granola.app", manifest
assert manifest["type"] == "stdio", manifest
assert manifest["path"] == "/usr/lib/granola/resources/native-host/chrome-extension-host", manifest
expected_origins = {
    "chrome-extension://opaadbjlebbbnmjjgdmdllingedoleml/",
    "chrome-extension://ephifgbopdapgehlpnakaddgmmgcbmjp/",
    "chrome-extension://fihphjchjdimokpleomddhnapnobdphn/",
}
assert set(manifest["allowed_origins"]) == expected_origins, manifest["allowed_origins"]

pkgbuild = pathlib.Path(sys.argv[3])
backup_out = subprocess.check_output(
    ["bash", "-c", 'source "$1" >/dev/null 2>&1; printf "%s\n" "${backup[@]}"', "_", str(pkgbuild)],
    text=True,
).splitlines()
expected_backup = [
    "etc/chromium/native-messaging-hosts/com.granola.app.json",
    "etc/opt/chrome/native-messaging-hosts/com.granola.app.json",
    "etc/brave/native-messaging-hosts/com.granola.app.json",
    "etc/opt/edge/native-messaging-hosts/com.granola.app.json",
]
assert sorted(backup_out) == sorted(expected_backup), f"backup=() mismatch: {backup_out}"
PY
pass "patch-asar.py syntax, com.granola.app.json manifest, and PKGBUILD backup=()"

HAS_NODE=0
if command -v node >/dev/null 2>&1; then
  HAS_NODE=1
  node --check "$pkgdir/nub-drag.js"
  node --check "$pkgdir/chrome-extension-bridge.js"
  pass "nub-drag.js and chrome-extension-bridge.js syntax"
else
  printf 'SKIP: node not installed; skipping JS syntax, nub-drag, and bridge tests\n'
fi

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$pkgdir/granola.desktop"
  pass "granola.desktop FreeDesktop validation"
else
  printf 'SKIP: desktop-file-validate not installed\n'
fi

# 2. Synthetic ASAR test for patch-asar.py (all 8 patches + integrity + fail-loudly).
python3 - "$pkgdir/patch-asar.py" "$tmp" <<'PY'
import hashlib, json, pathlib, struct, subprocess, sys

patch_script = pathlib.Path(sys.argv[1])
tmp = pathlib.Path(sys.argv[2])
BLOCK_SIZE = 4 * 1024 * 1024


def compute_integrity(content: bytes) -> dict:
    h = hashlib.sha256(content).hexdigest()
    blocks = [h] if not content else [
        hashlib.sha256(content[i : i + BLOCK_SIZE]).hexdigest()
        for i in range(0, len(content), BLOCK_SIZE)
    ]
    return {"algorithm": "SHA256", "hash": h, "blockSize": BLOCK_SIZE, "blocks": blocks}


def build_asar(path: pathlib.Path, files: dict[str, bytes], unpacked: tuple[str, ...] = ()) -> None:
    root: dict = {"files": {}}
    chunks: list[bytes] = []
    offset = 0

    def ensure_dir(parts: list[str]) -> dict:
        node = root
        for part in parts:
            node = node["files"].setdefault(part, {"files": {}})
        return node

    for rel, content in files.items():
        parts = rel.split("/")
        parent = ensure_dir(parts[:-1])
        parent["files"][parts[-1]] = {
            "size": len(content),
            "offset": str(offset),
            "integrity": compute_integrity(content),
        }
        chunks.append(content)
        offset += len(content)

    for rel in unpacked:
        parts = rel.split("/")
        parent = ensure_dir(parts[:-1])
        parent["files"][parts[-1]] = {"size": 123, "unpacked": True}

    json_bytes = json.dumps(root, separators=(",", ":")).encode("utf-8")
    padded = (len(json_bytes) + 3) & ~3
    header = struct.pack("<4I", 4, 8 + padded, 4 + padded, len(json_bytes))
    path.write_bytes(header + json_bytes + b"\x00" * (padded - len(json_bytes)) + b"".join(chunks))


def read_asar_map(path: pathlib.Path) -> tuple[dict, dict[str, bytes]]:
    raw = path.read_bytes()
    u0, u1, u2, u3 = struct.unpack_from("<4I", raw, 0)
    assert u0 == 4 and u1 == u2 + 4
    data_offset = 8 + u1
    assert data_offset == 16 + ((u3 + 3) & ~3)
    meta = json.loads(raw[16 : 16 + u3].decode("utf-8"))
    out: dict[str, bytes] = {}
    max_end = 0

    def walk(node: dict, prefix: str = "") -> None:
        nonlocal max_end
        for k, v in node["files"].items():
            rel = f"{prefix}/{k}" if prefix else k
            if "files" in v:
                walk(v, rel)
            elif v.get("unpacked"):
                continue
            else:
                off = int(v["offset"])
                sz = int(v["size"])
                content = raw[data_offset + off : data_offset + off + sz]
                assert len(content) == sz
                assert v["integrity"] == compute_integrity(content), f"integrity mismatch for {rel}"
                out[rel] = content
                max_end = max(max_end, off + sz)

    walk(meta)
    assert data_offset + max_end == len(raw)
    return meta, out


win32_branch = 'process.platform === "win32" ? t({ audio: { name: "All loopback devices", id: "loopbackAllDevices" } })'
linux_branch = (
    ' : t({ audio: {\n'
    '\t\t\tname: "All loopback devices",\n'
    '\t\t\tid: "loopbackAllDevices"\n'
    '\t\t} });\n'
)
second_instance = (
    'q.on("second-instance", async (e, t) => {\n'
    '\tif (fLt(t)) return;\n'
    '\tlet n = WPt(t), r = n && lLt(n) ? n : null;\n'
    '\tG("info", "second-instance", { has_deep_link: !!r }), await P$();\n'
    '\tlet i = Kr();\n'
    '\ti?.isMinimized() && i.restore(), r && NQ(r);\n'
    '});\n'
)
main_src = (
    'import { app as q } from "electron";\n'
    'const plat = process.platform === "win32" ? "Windows" : process.platform;\n'
    + win32_branch + linux_branch
    + 'const icon = O(Tre, "favicon.ico");\n'
    + 'const hidden = !q.isPackaged && process.env.GRANOLA_START_WINDOW_HIDDEN === "1";\n'
    + second_instance
    + 'h9t(() => C$("managed_update_quit")), fLt(process.argv), jQ();\n'
).encode("utf-8")

primary_src = (
    'const a = isWin?`Windows`:window.electron.platform;\n'
    'const b = isWin?`Windows`:window.electron.platform;\n'
    'function guardFn(x,y){return y.isLoginInProgressRoute||!!y.calendarError||!!x.data.inAppCalendarLinking}\n'
    'switch(ev){case`login-complete`:{let err=getErr(),flag=!payload.data.inAppCalendarLinking;'
    'if(!guardFn(payload,{isLoginInProgressRoute:onRoute,calendarError:err})){'
    'log(`info`,`login-complete-ignored-not-on-login-in-progress`,{path:loc.pathname});break}'
    'payload.data.handoff&&setHandoff(!0),mark(payload),(flag||payload.data.inAppCalendarLinking||!curUser||err)&&await finish(payload);break}}\n'
).encode("utf-8")

brief_src = b'const c = isWin?`Windows`:window.electron.platform;\n'
pkg_json = b'{"name":"@granola/desktop","version":"7.971.5"}\n'

good_asar = tmp / "good.asar"
build_asar(
    good_asar,
    {
        "package.json": pkg_json,
        "empty.txt": b"",
        "dist-electron/main/index.js": main_src,
        "dist-app/assets/primary-TEST123.js": primary_src,
        "dist-app/assets/useBriefEmailConnector-TEST456.js": brief_src,
    },
    unpacked=("node_modules/electron-click-drag-plugin/index.js",),
)

res = subprocess.run([sys.executable, str(patch_script), str(good_asar)], capture_output=True, text=True)
assert res.returncode == 0, f"patch-asar.py failed: {res.stderr}"

meta, contents = read_asar_map(good_asar)
assert contents["package.json"] == pkg_json
assert contents["empty.txt"] == b""
assert meta["files"]["node_modules"]["files"]["electron-click-drag-plugin"]["files"]["index.js"]["unpacked"] is True

patched_main = contents["dist-electron/main/index.js"].decode("utf-8")
assert patched_main.startswith(
    'import { createRequire as __omarchyCreateRequire } from "node:module"; '
    '__omarchyCreateRequire(import.meta.url)("/usr/lib/granola/nub-drag.js");\n'
)
assert 'process.platform === "win32" ? "Windows" : "Windows";' in patched_main
assert win32_branch in patched_main, "win32 branch should remain untouched"
assert ': t({ audio: "loopback" });' in patched_main
assert 'O(yQ, "mac-icon.png")' in patched_main
assert '(process.env.GRANOLA_START_HIDDEN === "1" || process.env.GRANOLA_START_WINDOW_HIDDEN === "1")' in patched_main
assert 'let e = WPt(process.argv);' in patched_main
assert 'NQ(e)' in patched_main

patched_primary = contents["dist-app/assets/primary-TEST123.js"].decode("utf-8")
assert patched_primary.count("?`Windows`:`Windows`") == 2
assert "function guardFn(x,y){return y.isLoginInProgressRoute||!!y.calendarError||!!x.data.inAppCalendarLinking}" in patched_primary
assert "if(curUser&&!guardFn(payload,{isLoginInProgressRoute:onRoute,calendarError:err}))" in patched_primary

patched_brief = contents["dist-app/assets/useBriefEmailConnector-TEST456.js"].decode("utf-8")
assert patched_brief.count("?`Windows`:`Windows`") == 1

# Re-patching an already patched ASAR must fail loudly.
res_again = subprocess.run([sys.executable, str(patch_script), str(good_asar)], capture_output=True, text=True)
assert res_again.returncode != 0, "expected already-patched ASAR to fail"

# Missing pattern must fail loudly without leaving a corrupt archive.
bad_asar = tmp / "bad.asar"
build_asar(
    bad_asar,
    {
        "dist-electron/main/index.js": b'console.log("changed upstream");\n',
        "dist-app/assets/primary-TEST123.js": primary_src,
        "dist-app/assets/useBriefEmailConnector-TEST456.js": brief_src,
    },
)
before = bad_asar.read_bytes()
res_bad = subprocess.run([sys.executable, str(patch_script), str(bad_asar)], capture_output=True, text=True)
assert res_bad.returncode != 0, "expected missing pattern to fail"
assert bad_asar.read_bytes() == before, "failed patch must not mutate original ASAR"
PY
pass "patch-asar.py synthetic patch, startup deep-link, Login CSRF guard, integrity verification, and failure guards"

# 3. Launcher tests (flags, env vars, --start-hidden, overrides, Granola-scoped PipeWire guard).
grep -Fq 'exec /usr/lib/granola/granola ' "$pkgdir/granola-launcher.sh" ||
  fail "granola-launcher.sh must exec /usr/lib/granola/granola"

stub="$tmp/granola-stub"
cat >"$stub" <<'EOF'
#!/usr/bin/env python3
import json, os, sys
print(json.dumps({
    "args": sys.argv[1:],
    "electron_run_as_node": os.environ.get("ELECTRON_RUN_AS_NODE"),
    "start_hidden": os.environ.get("GRANOLA_START_HIDDEN"),
    "features": os.environ.get("GRANOLA_FEATURES"),
}))
EOF
chmod +x "$stub"

test_launcher="$tmp/granola-launcher-test.sh"
sed "s|/usr/lib/granola/granola|$stub|g" "$pkgdir/granola-launcher.sh" >"$test_launcher"
chmod +x "$test_launcher"

python3 - "$test_launcher" "$tmp" <<'PY'
import json, os, pathlib, subprocess, sys, time

launcher = sys.argv[1]
tmp = pathlib.Path(sys.argv[2])


def run_launcher(args, env_overrides=None, flags_conf=None):
    cfg = tmp / f"cfg-{time.time_ns()}"
    cfg.mkdir()
    if flags_conf is not None:
        (cfg / "granola-flags.conf").write_text(flags_conf, encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp),
        "XDG_CONFIG_HOME": str(cfg),
        "XDG_RUNTIME_DIR": str(cfg),
        "GRANOLA_DISABLE_PIPEWIRE_GUARD": "1",
    }
    if env_overrides:
        env.update(env_overrides)
    out = subprocess.check_output([launcher, *args], env=env, text=True)
    return json.loads(out)


# Wayland defaults + ELECTRON_RUN_AS_NODE cleared + GRANOLA_FEATURES default.
r = run_launcher(
    ["--foo"],
    env_overrides={"WAYLAND_DISPLAY": "wayland-1", "ELECTRON_RUN_AS_NODE": "1"},
)
assert r["args"] == ["--ozone-platform=wayland", "--password-store=gnome-libsecret", "--foo"], r
assert r["electron_run_as_node"] is None, r
assert r["start_hidden"] is None, r
assert json.loads(r["features"]) == {"UPDATE_CHECKS": False}, r

# X11 (no WAYLAND_DISPLAY) skips --ozone-platform=wayland but keeps password store.
r = run_launcher(["--bar"])
assert r["args"] == ["--password-store=gnome-libsecret", "--bar"], r

# granola-flags.conf parsing, comments, user overrides, and --start-hidden stripping.
r = run_launcher(
    ["granola://auth"],
    env_overrides={"WAYLAND_DISPLAY": "wayland-1", "GRANOLA_FEATURES": '{"UPDATE_CHECKS":true}'},
    flags_conf=(
        "# leading comment\n"
        "\n"
        "--ozone-platform=x11 --password-store=basic # inline comment\n"
        "--start-hidden\n"
        "--enable-gpu-rasterization\n"
    ),
)
assert r["args"] == [
    "--ozone-platform=x11",
    "--password-store=basic",
    "--enable-gpu-rasterization",
    "granola://auth",
], r
assert r["start_hidden"] == "1", r
assert r["features"] == '{"UPDATE_CHECKS":true}', r

# CLI --start-hidden stripping and --ozone-platform-hint override.
r = run_launcher(
    ["--start-hidden", "--ozone-platform-hint=auto"],
    env_overrides={"XDG_SESSION_TYPE": "wayland"},
)
assert r["args"] == ["--password-store=gnome-libsecret", "--ozone-platform-hint=auto"], r
assert r["start_hidden"] == "1", r

# PipeWire guard test with mock pactl:
# - ignores unrelated recorder source-outputs on the same .monitor source
# - ignores Granola's own microphone (non-.monitor) source-outputs
# - restores a multi-channel .monitor drop for Granola's own child process
# - sets LC_ALL=C on every pactl command and closes flock FD 9
# - exits cleanly and releases the lock before $tmp teardown.
mock_bin = tmp / "mock-bin"
mock_bin.mkdir()
set_log = tmp / "pactl-set.log"
check_log = tmp / "pactl-checks.log"
child_pid_file = tmp / "granola-child.pid"
unrelated_proc = subprocess.Popen(["sleep", "5"])

try:
    mock_pactl = mock_bin / "pactl"
    mock_pactl.write_text(f"""#!/bin/bash
if [[ -e /proc/$$/fd/9 ]]; then
  echo "FD9_LEAKED $1" >> "{check_log}"
fi
if [[ "${{LC_ALL:-}}" != "C" ]]; then
  echo "LOCALE_NOT_C $1 ${{LC_ALL:-unset}}" >> "{check_log}"
fi
case "$1" in
  subscribe)
    # Wait briefly until the Granola stub writes its child audio-service PID.
    for _ in $(seq 1 40); do
      [[ -s "{child_pid_file}" ]] && break
      sleep 0.02
    done
    echo "Event 'new' on source-output #7"
    echo "Event 'new' on source-output #8"
    echo "Event 'new' on source-output #9"
    sleep 0.8
    ;;
  list)
    if [[ "$2" == "source-outputs" ]]; then
      gpid=$(cat "{child_pid_file}" 2>/dev/null || echo 1)
      cat <<EOF
Source Output #7
	Source: 49
	Properties:
		application.name = "gpu-screen-recorder"
		application.process.id = "{unrelated_proc.pid}"
		application.process.binary = "gpu-screen-recorder"

Source Output #8
	Source: 200
	Properties:
		application.name = "Granola"
		application.process.id = "$gpid"
		application.process.binary = "granola"

Source Output #9
	Source: 49
	Properties:
		application.name = "Granola"
		application.process.id = "$gpid"
		application.process.binary = "granola"
EOF
    elif [[ "$2" == "short" && "$3" == "sources" ]]; then
      printf '49\\ttest_sink.monitor\\tPipeWire\\tfloat32le 2ch 48000Hz\\tRUNNING\\n'
      printf '200\\ttest_mic\\tPipeWire\\ts32le 2ch 48000Hz\\tRUNNING\\n'
    fi
    ;;
  get-source-volume)
    echo "Volume: front-left: 65536 / 100% / 0.00 dB,   front-right: 32768 /  50% / -18.06 dB"
    ;;
  set-source-volume)
    echo "$2 $3" >> "{set_log}"
    ;;
esac
""", encoding="utf-8")
    mock_pactl.chmod(0o755)

    sleep_stub = tmp / "granola-sleep-stub"
    sleep_stub.write_text(f"""#!/bin/bash
sleep 0.5 &
echo $! > "{child_pid_file}"
wait
""", encoding="utf-8")
    sleep_stub.chmod(0o755)

    pw_launcher = tmp / "granola-pw-launcher.sh"
    pw_launcher.write_text(
        pathlib.Path(launcher).read_text("utf-8").replace(str(tmp / "granola-stub"), str(sleep_stub)),
        encoding="utf-8",
    )
    pw_launcher.chmod(0o755)

    pw_runtime = tmp / "pw-runtime"
    pw_runtime.mkdir()
    lock_path = pw_runtime / f"granola-pw-monitor-{os.getuid()}.lock"

    # Simulate a quick restart: hold the flock briefly (as a previous watcher
    # winding down would) and release it while the new Granola stub is alive.
    import fcntl
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        sleep_stub.write_text(f"""#!/bin/bash
sleep 1.4 &
echo $! > "{child_pid_file}"
wait
""", encoding="utf-8")
        sleep_stub.chmod(0o755)

        proc = subprocess.Popen(
            [str(pw_launcher), "granola://oauth-cold-launch"],
            env={
                "PATH": f"{mock_bin}:{os.environ['PATH']}",
                "HOME": str(tmp),
                "LC_ALL": "C.UTF-8",
                "XDG_CONFIG_HOME": str(pw_runtime),
                "XDG_RUNTIME_DIR": str(pw_runtime),
            },
        )
        time.sleep(0.35)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    assert proc.wait() == 0

    # Wait for the background watcher to observe parent exit and release its lock.
    subprocess.run(["flock", "-w", "8", str(lock_path), "true"], check=True)

    assert not check_log.exists(), f"pactl env/fd violation: {check_log.read_text('utf-8')}"
    lines = set_log.read_text("utf-8").splitlines() if set_log.exists() else []
    assert lines == ["test_sink.monitor 65536"], (
        f"expected exactly 1 Granola monitor restore after lock handoff (ignoring unrelated recorder & mic), got: {lines}"
    )
finally:
    unrelated_proc.terminate()
    unrelated_proc.wait()
PY
pass "granola-launcher.sh flags, overrides, --start-hidden, and Granola-scoped PipeWire guard"

if (( HAS_NODE )); then
  # 4. Chrome extension bridge: non-socket skip, 1 MiB host->browser cap, framing & mid-frame drop recovery.
  node - "$pkgdir/chrome-extension-bridge.js" "$tmp" <<'JSEOF'
'use strict';
const assert = require('assert');
const { spawn } = require('child_process');
const fs = require('fs');
const net = require('net');
const path = require('path');

const [bridgePath, tmpDir] = process.argv.slice(2);
const decoyFile = path.join(tmpDir, 'not-a-socket.sock');
fs.writeFileSync(decoyFile, 'decoy');
const missingSock = path.join(tmpDir, 'missing.sock');
const liveSock = path.join(tmpDir, 'live.sock');

function encodeNative(obj) {
  const payload = Buffer.from(JSON.stringify(obj), 'utf8');
  const header = Buffer.allocUnsafe(4);
  header.writeUInt32LE(payload.length, 0);
  return Buffer.concat([header, payload]);
}

let connCount = 0;
let sawReply1 = false;
let conn1Closed = false;
let sentSeq2 = false;
let child = null;
const receivedByServer = [];

function maybeSendSeq2() {
  if (sentSeq2 || !sawReply1 || !conn1Closed || !child) return;
  sentSeq2 = true;
  child.stdin.write(encodeNative({ seq: 2 }));
}

const server = net.createServer((sock) => {
  connCount += 1;
  const idx = connCount;
  let buf = '';
  if (idx === 1) {
    sock.on('close', () => {
      conn1Closed = true;
      maybeSendSeq2();
    });
  }
  sock.on('data', (chunk) => {
    buf += chunk.toString('utf8');
    let nl;
    while ((nl = buf.indexOf('\n')) !== -1) {
      const line = buf.slice(0, nl).trim();
      buf = buf.slice(nl + 1);
      if (!line) continue;
      const msg = JSON.parse(line);
      receivedByServer.push(msg);
      if (idx === 1 && msg.seq === 1) {
        // Oversized (>1 MiB) host->browser message must be dropped cleanly.
        const oversized = JSON.stringify({ huge: 'x'.repeat(1024 * 1024 + 32) });
        sock.write(oversized + '\n');
        // Reply cleanly, then flush a partial mid-frame line and close cleanly.
        sock.write(JSON.stringify({ reply: 1 }) + '\n');
        sock.end('{"partial":"corrupt-without-newline');
      } else if (idx === 2 && msg.seq === 2) {
        sock.write(JSON.stringify({ reply: 2, recovered: true }) + '\n');
      }
    }
  });
});

server.listen(liveSock, () => {
  child = spawn(process.execPath, [bridgePath], {
    env: {
      ...process.env,
      GRANOLA_EXTENSION_SOCKETS: [decoyFile, missingSock, liveSock].join(path.delimiter),
    },
    stdio: ['pipe', 'pipe', 'inherit'],
  });

  const receivedByChrome = [];
  let stdoutBuf = Buffer.alloc(0);
  const timeout = setTimeout(() => {
    child.kill('SIGKILL');
    server.close();
    console.error('FAIL: chrome-extension-bridge test timed out', {
      connCount,
      sawReply1,
      conn1Closed,
      receivedByServer,
      receivedByChrome,
    });
    process.exit(1);
  }, 5000);

  child.stdout.on('data', (chunk) => {
    stdoutBuf = Buffer.concat([stdoutBuf, chunk]);
    while (stdoutBuf.length >= 4) {
      const len = stdoutBuf.readUInt32LE(0);
      if (stdoutBuf.length < 4 + len) break;
      const msg = JSON.parse(stdoutBuf.subarray(4, 4 + len).toString('utf8'));
      stdoutBuf = stdoutBuf.subarray(4 + len);
      receivedByChrome.push(msg);

      if (msg.reply === 1) {
        sawReply1 = true;
        maybeSendSeq2();
      } else if (msg.reply === 2) {
        child.stdin.end();
      }
    }
  });

  child.on('exit', (code) => {
    clearTimeout(timeout);
    server.close();
    assert.strictEqual(code, 0, `expected bridge exit 0, got ${code}`);
    assert.strictEqual(connCount, 2, `expected 2 connections, got ${connCount}`);
    assert.deepStrictEqual(receivedByServer, [{ seq: 1 }, { seq: 2 }]);
    assert.deepStrictEqual(receivedByChrome, [
      { reply: 1 },
      { reply: 2, recovered: true },
    ]);
  });

  child.stdin.write(encodeNative({ seq: 1 }));
});
JSEOF
  pass "chrome-extension-bridge.js UID/socket check, 1 MiB cap, framing, and mid-frame drop recovery"

  # 5. nub-drag.js unit tests: Hyprland 0.55/0.56 classic fallback + 0.57 Lua,
  # tiled click guard, Wayland getBounds() persistence, no-evdev release/compositor
  # grab termination, synchronous first-click start-drag, and native Wayland Sway IPC.
  node - "$pkgdir/nub-drag.js" "$tmp" <<'JSEOF'
'use strict';
const assert = require('assert');
const { EventEmitter } = require('events');
const fs = require('fs');
const Module = require('module');
const net = require('net');
const path = require('path');

const [nubDragPath, tmpDir] = process.argv.slice(2);

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function makeMockWin() {
  const win = new EventEmitter();
  const wc = new EventEmitter();
  wc.sent = [];
  wc.send = (ch, ...args) => wc.sent.push([ch, ...args]);
  win.webContents = wc;
  win.destroyed = false;
  win.isDestroyed = () => win.destroyed;
  win.getTitle = () => 'Nub';
  // Simulate native Wayland: getBounds() always reports origin (0, 0) even after setBounds().
  win.getBounds = () => ({ x: 0, y: 0, width: 34, height: 80 });
  win.setBoundsCalls = [];
  win.setBounds = (b) => win.setBoundsCalls.push(b);
  return win;
}

function loadNubDrag({ cursorPoint = { x: 0, y: 0 }, blockEvdev = true }) {
  const app = new EventEmitter();
  const ipcMain = new EventEmitter();
  const windows = [];
  const electronMock = {
    app,
    ipcMain,
    BrowserWindow: { getAllWindows: () => windows },
    screen: { getCursorScreenPoint: () => cursorPoint },
  };

  const origLoad = Module._load;
  const origOpenSync = fs.openSync;
  if (blockEvdev) {
    fs.openSync = function (p, ...rest) {
      if (String(p).startsWith('/dev/input/')) {
        const err = new Error('EACCES');
        err.code = 'EACCES';
        throw err;
      }
      return origOpenSync.call(fs, p, ...rest);
    };
  }
  Module._load = function (request, parent, isMain) {
    if (request === 'electron') return electronMock;
    return origLoad.call(this, request, parent, isMain);
  };
  delete require.cache[require.resolve(nubDragPath)];
  let mod;
  try {
    mod = require(nubDragPath);
  } finally {
    Module._load = origLoad;
  }

  return {
    mod,
    app,
    ipcMain,
    windows,
    restore() {
      mod.finishDrag(false);
      fs.openSync = origOpenSync;
    },
  };
}

function startHyprMock(sockPath, state) {
  fs.mkdirSync(path.dirname(sockPath), { recursive: true });
  try { fs.unlinkSync(sockPath); } catch {}
  const server = net.createServer((sock) => {
    let cmd = '';
    sock.setEncoding('utf8');
    sock.on('data', (c) => { cmd += c; });
    sock.on('end', () => {
      state.commands.push(cmd);
      if (cmd === 'j/clients') {
        sock.end(JSON.stringify([{
          pid: process.pid,
          title: 'Nub',
          address: '0x1234abcd',
          floating: state.floating,
          at: [state.at[0], state.at[1]],
          size: [34, 80],
        }]));
        return;
      }
      if (cmd === 'cursorpos') {
        sock.end(`${state.cursor[0]}, ${state.cursor[1]}`);
        return;
      }
      if (cmd.startsWith('dispatch hl.dsp.')) {
        if (state.luaSupported) {
          if (cmd.includes('.float(')) state.floating = true;
          const m = cmd.match(/x\s*=\s*(-?\d+),\s*y\s*=\s*(-?\d+)/);
          if (cmd.includes('.move(') && m) state.at = [Number(m[1]), Number(m[2])];
          sock.end('ok');
        } else {
          sock.end('Invalid dispatcher, requested "hl.dsp..." does not exist');
        }
        return;
      }
      if (cmd.startsWith('dispatch togglefloating ')) {
        state.floating = !state.floating;
        sock.end('ok');
        return;
      }
      if (cmd.startsWith('dispatch resizewindowpixel ')) {
        sock.end('ok');
        return;
      }
      if (cmd.startsWith('dispatch movewindowpixel exact ')) {
        const m = cmd.match(/exact\s+(-?\d+)\s+(-?\d+)/);
        if (m) state.at = [Number(m[1]), Number(m[2])];
        sock.end('ok');
        return;
      }
      sock.end('error: unknown');
    });
  });
  return new Promise((resolve) => server.listen(sockPath, () => resolve(server)));
}

function startSwayMock(sockPath, state) {
  try { fs.unlinkSync(sockPath); } catch {}
  const MAGIC = Buffer.from('i3-ipc', 'ascii');
  const server = net.createServer((sock) => {
    let buf = Buffer.alloc(0);
    sock.on('data', (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      while (buf.length >= 14) {
        const len = buf.readUInt32LE(6);
        const type = buf.readUInt32LE(10);
        if (buf.length < 14 + len) break;
        const payload = buf.subarray(14, 14 + len).toString('utf8');
        buf = buf.subarray(14 + len);
        let replyObj;
        if (type === 4) {
          const nubNode = {
            id: 4242,
            pid: process.pid,
            name: 'Nub',
            type: state.floating ? 'floating_con' : 'con',
            rect: { x: state.rect.x, y: state.rect.y, width: 34, height: 80 },
          };
          replyObj = {
            id: 1,
            type: 'root',
            nodes: state.floating ? [] : [nubNode],
            floating_nodes: state.floating ? [nubNode] : [],
          };
        } else {
          state.commands.push(payload);
          if (payload.includes('floating enable')) state.floating = true;
          if (payload.includes('move position cursor')) {
            state.rect.x = state.cursor[0] - 17;
            state.rect.y = state.cursor[1] - 40;
          }
          replyObj = [{ success: true }];
        }
        const out = Buffer.from(JSON.stringify(replyObj), 'utf8');
        const hdr = Buffer.alloc(14);
        MAGIC.copy(hdr, 0);
        hdr.writeUInt32LE(out.length, 6);
        hdr.writeUInt32LE(type, 10);
        sock.write(Buffer.concat([hdr, out]));
      }
    });
  });
  return new Promise((resolve) => server.listen(sockPath, () => resolve(server)));
}

(async () => {
  const savedEnv = {
    HYPRLAND_INSTANCE_SIGNATURE: process.env.HYPRLAND_INSTANCE_SIGNATURE,
    XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR,
    SWAYSOCK: process.env.SWAYSOCK,
  };
  try {
    // 1. Hyprland 0.55/0.56 classic fallback + tiled click guard + Wayland getBounds() + no-evdev mouseLeave.
    {
      const runtimeDir = path.join(tmpDir, 'hypr-classic');
      const sig = 'sig-classic';
      const sockPath = path.join(runtimeDir, 'hypr', sig, '.socket.sock');
      const state = { floating: false, at: [200, 150], cursor: [210, 170], luaSupported: false, commands: [] };
      const srv = await startHyprMock(sockPath, state);
      process.env.XDG_RUNTIME_DIR = runtimeDir;
      process.env.HYPRLAND_INSTANCE_SIGNATURE = sig;
      delete process.env.SWAYSOCK;

      const env = loadNubDrag({ blockEvdev: true });
      const win = makeMockWin();
      env.windows.push(win);
      env.app.emit('browser-window-created', {}, win);

      let savedBounds = null;
      env.ipcMain.on('nub:start-drag', () => { throw new Error('should not await dynamic import'); });
      env.ipcMain.on('nub:end-drag', () => { savedBounds = win.getBounds(); });

      // 1a. Quick first click (mouseUp already fired before nub:start-drag arrives) never floats or moves.
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseDown', button: 'left', x: 10, y: 20 });
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseUp', button: 'left', x: 10, y: 20 });
      env.ipcMain.emit('nub:start-drag', { sender: win.webContents });
      await sleep(40);
      assert.strictEqual(state.floating, false, 'quick click must not untile Nub');
      assert.strictEqual(state.commands.length, 0, 'released quick click must not query Hyprland');

      // 1b. Normal click with 2px jitter (<= 3px threshold) never untiles a tiled Nub.
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseDown', button: 'left', x: 10, y: 20 });
      env.ipcMain.emit('nub:start-drag', { sender: win.webContents });
      state.cursor = [212, 171];
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseMove', button: 'left', x: 12, y: 21 });
      await sleep(60);
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseUp', button: 'left', x: 12, y: 21 });
      env.ipcMain.emit('nub:end-drag', { sender: win.webContents });
      assert.strictEqual(state.floating, false, 'normal click must not untile a tiled Nub');
      assert.ok(
        !state.commands.some((c) => c.startsWith('dispatch ')),
        `normal click dispatched move/float: ${state.commands.join('; ')}`,
      );

      // 1c. Real drag (> 3px) falls back to classic dispatchers on Hyprland 0.55/0.56,
      // stops immediately on mouseLeave (compositor grab, no evdev), and reports dragged bounds via getBounds().
      state.cursor = [210, 170];
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseDown', button: 'left', x: 10, y: 20 });
      env.ipcMain.emit('nub:start-drag', { sender: win.webContents });
      await sleep(30);
      state.cursor = [610, 470];
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseMove', button: 'left', x: 410, y: 320 });
      await sleep(70);
      assert.strictEqual(state.floating, true, 'real drag should float tiled Nub');
      assert.deepStrictEqual(state.at, [600, 450], 'classic movewindowpixel should move Nub');
      assert.ok(
        state.commands.some((c) => c.startsWith('dispatch movewindowpixel exact 600 450,address:0x1234abcd')),
        `expected classic movewindowpixel, got: ${state.commands.join('; ')}`,
      );

      // Simulate compositor pointer grab (mouseLeave without evdev or renderer mouseUp).
      savedBounds = null;
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseLeave', x: 410, y: 320 });
      state.cursor = [999, 999];
      await sleep(70);
      assert.deepStrictEqual(state.at, [600, 450], 'Nub must stop moving after mouseLeave');
      assert.deepStrictEqual(savedBounds, { x: 600, y: 450, width: 34, height: 80 }, 'Wayland getBounds() must return dragged origin');
      assert.ok(win.webContents.sent.some(([ch]) => ch === 'nub:drag-ended'), 'renderer must receive nub:drag-ended');

      env.restore();
      srv.close();
    }

    // 2. Native Wayland Sway (screen.getCursorScreenPoint() returns (0,0), SWAYSOCK set, no Hyprland).
    {
      const swaySock = path.join(tmpDir, 'sway.sock');
      const state = { floating: false, rect: { x: 100, y: 100 }, cursor: [520, 340], commands: [] };
      const srv = await startSwayMock(swaySock, state);
      delete process.env.HYPRLAND_INSTANCE_SIGNATURE;
      process.env.SWAYSOCK = swaySock;

      const env = loadNubDrag({ cursorPoint: { x: 0, y: 0 }, blockEvdev: true });
      const win = makeMockWin();
      env.windows.push(win);
      env.app.emit('browser-window-created', {}, win);

      let savedBounds = null;
      env.ipcMain.on('nub:start-drag', () => {});
      env.ipcMain.on('nub:end-drag', () => { savedBounds = win.getBounds(); });

      win.webContents.emit('before-mouse-event', {}, { type: 'mouseDown', button: 'left', x: 10, y: 20 });
      env.ipcMain.emit('nub:start-drag', { sender: win.webContents });
      await sleep(30);
      // Small 2px jitter must not move or float.
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseMove', button: 'left', x: 11, y: 21 });
      await sleep(30);
      assert.strictEqual(state.commands.length, 0, 'Sway click jitter must not move window');

      // Real drag (> 3px) moves via Sway IPC `move position cursor` and updates getBounds().
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseMove', button: 'left', x: 35, y: 50 });
      await sleep(50);
      assert.strictEqual(state.floating, true, 'Sway drag should enable floating');
      assert.ok(
        state.commands.some((c) => c.includes('[con_id=4242]') && c.includes('move position cursor')),
        `expected Sway IPC move position cursor, got: ${state.commands.join('; ')}`,
      );
      win.webContents.emit('before-mouse-event', {}, { type: 'mouseUp', button: 'left', x: 17, y: 40 });
      env.ipcMain.emit('nub:end-drag', { sender: win.webContents });
      assert.deepStrictEqual(savedBounds, { x: 503, y: 300, width: 34, height: 80 }, 'Sway drag must persist GET_TREE rect');

      env.restore();
      srv.close();
    }
  } finally {
    for (const [k, v] of Object.entries(savedEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
JSEOF
  pass "nub-drag.js Hyprland classic/Lua fallback, tiled click guard, Wayland bounds, compositor-grab stop, and native Sway IPC"
fi
