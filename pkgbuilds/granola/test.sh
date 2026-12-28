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

python3 - "$pkgdir/patch-asar.py" "$pkgdir/com.granola.app.json" <<'PY'
import ast, json, pathlib, sys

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
PY
pass "patch-asar.py syntax and com.granola.app.json manifest"

if command -v node >/dev/null 2>&1; then
  node --check "$pkgdir/nub-drag.js"
  node --check "$pkgdir/chrome-extension-bridge.js"
  pass "nub-drag.js and chrome-extension-bridge.js syntax"
else
  fail "node is required to test granola JS modules"
fi

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$pkgdir/granola.desktop"
  pass "granola.desktop FreeDesktop validation"
else
  printf 'SKIP: desktop-file-validate not installed\n'
fi

# 2. Synthetic ASAR test for patch-asar.py (all 7 patches + integrity + fail-loudly).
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
main_src = (
    'import { app as q } from "electron";\n'
    'const plat = process.platform === "win32" ? "Windows" : process.platform;\n'
    + win32_branch + linux_branch
    + 'const icon = O(Tre, "favicon.ico");\n'
    + 'const hidden = !q.isPackaged && process.env.GRANOLA_START_WINDOW_HIDDEN === "1";\n'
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
pass "patch-asar.py synthetic patch, Login CSRF guard, integrity verification, and failure guards"

# 3. Launcher tests (flags, env vars, --start-hidden, overrides, PipeWire guard).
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
# - works even on cold granola:// URI launch
# - sets LC_ALL=C on pactl subscribe and inner commands
# - closes flock FD 9 before spawning pactl
# - detects a drop on the second channel (front-right < 65536 while front-left == 65536)
# - exits cleanly and releases the lock before $tmp teardown.
mock_bin = tmp / "mock-bin"
mock_bin.mkdir()
set_log = tmp / "pactl-set.log"
check_log = tmp / "pactl-checks.log"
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
    echo "Event 'new' on source-output #7"
    # Stay alive briefly so parent can exit cleanly without leaving an orphan.
    sleep 0.8
    ;;
  get-default-sink)
    echo "test_sink"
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
sleep_stub.write_text("#!/bin/bash\nsleep 0.4\n", encoding="utf-8")
sleep_stub.chmod(0o755)

pw_launcher = tmp / "granola-pw-launcher.sh"
pw_launcher.write_text(
    pathlib.Path(launcher).read_text("utf-8").replace(str(tmp / "granola-stub"), str(sleep_stub)),
    encoding="utf-8",
)
pw_launcher.chmod(0o755)

pw_runtime = tmp / "pw-runtime"
pw_runtime.mkdir()
subprocess.run(
    [str(pw_launcher), "granola://oauth-cold-launch"],
    env={
        "PATH": f"{mock_bin}:{os.environ['PATH']}",
        "HOME": str(tmp),
        "LC_ALL": "C.UTF-8",
        "XDG_CONFIG_HOME": str(pw_runtime),
        "XDG_RUNTIME_DIR": str(pw_runtime),
    },
    check=True,
)
# Wait for the background watcher to observe parent exit and release its lock.
lock_path = pw_runtime / f"granola-pw-monitor-{os.getuid()}.lock"
subprocess.run(["flock", "-w", "8", str(lock_path), "true"], check=True)

assert not check_log.exists(), f"pactl env/fd violation: {check_log.read_text('utf-8')}"
assert set_log.is_file() and "test_sink.monitor 65536" in set_log.read_text("utf-8"), (
    f"expected multi-channel monitor volume restore, got: {set_log.read_text('utf-8') if set_log.exists() else 'missing'}"
)
PY
pass "granola-launcher.sh flags, overrides, --start-hidden, and hardened PipeWire guard"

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
const receivedByServer = [];
const server = net.createServer((sock) => {
  connCount += 1;
  const idx = connCount;
  let buf = '';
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
        // Reply cleanly, then inject a partial mid-frame line and drop the socket.
        sock.write(JSON.stringify({ reply: 1 }) + '\n');
        sock.write('{"partial":"corrupt-without-newline');
        setTimeout(() => sock.destroy(), 20);
      } else if (idx === 2 && msg.seq === 2) {
        sock.write(JSON.stringify({ reply: 2, recovered: true }) + '\n');
      }
    }
  });
});

server.listen(liveSock, () => {
  const child = spawn(process.execPath, [bridgePath], {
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
        // Send second message right around disconnect so it queues and flushes cleanly.
        setTimeout(() => {
          child.stdin.write(encodeNative({ seq: 2 }));
        }, 30);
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
