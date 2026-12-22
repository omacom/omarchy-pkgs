#!/bin/bash
set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
fetcher="$package_dir/apple-bcm-firmware-fetcher.sh"
recovery="$package_dir/apple-bcm-recovery-image.py"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# The recovery download: Apple's signature gates the chunklist, the chunklist gates every byte of the image, and
# nothing outside apple.com is fetched.
python3 -I - "$recovery" "$scratch" <<'PY'
import hashlib, http.server, importlib.util, io, os, struct, sys, threading

spec = importlib.util.spec_from_file_location("recovery", sys.argv[1])
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
scratch = sys.argv[2]

def expect(error, fn, *args):
    try:
        fn(*args)
    except error:
        return
    raise SystemExit(f"FAIL: {fn.__name__} did not raise {error.__name__}")

def chunklist(chunks, signature=b"\x01" * 256):
    count = len(chunks)
    header = recovery.HEADER.pack(b"CNKL", recovery.HEADER.size, 1, 1, 1, count, recovery.HEADER.size,
                                  recovery.HEADER.size + recovery.CHUNK.size * count)
    return header + b"".join(recovery.CHUNK.pack(len(c), hashlib.sha256(c).digest()) for c in chunks) + signature

expect(recovery.Invalid, recovery.parse_chunklist, chunklist([b"data"]))
expect(recovery.Retry, recovery.parse_chunklist, b"<html>captive portal</html>" * 4)
expect(recovery.Retry, recovery.parse_chunklist, b"CNKL")
expect(recovery.Invalid, recovery.parse_chunklist, chunklist([b"data"])[:-1])

chunks = [(4, hashlib.sha256(b"abcd").digest()), (2, hashlib.sha256(b"ef").digest())]
out = io.BytesIO()
recovery.copy_verified(chunks, io.BytesIO(b"abcdef"), out)
assert out.getvalue() == b"abcdef", "verified copy lost data"
out = io.BytesIO()
expect(recovery.Retry, recovery.copy_verified, chunks, io.BytesIO(b"abcXef"), out)
assert out.getvalue() == b"", "a chunk that failed its hash was written"
expect(recovery.Retry, recovery.copy_verified, chunks, io.BytesIO(b"abcdefg"), io.BytesIO())
expect(recovery.Retry, recovery.copy_verified, chunks, io.BytesIO(b"abcde"), io.BytesIO())
expect(recovery.Invalid, recovery.copy_verified, [(recovery.MAX_IMAGE + 1, b"")], io.BytesIO(), io.BytesIO())

class Server(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def do_GET(self):
        self.send_response(200)
        self.send_header("Set-Cookie", "session=test; Path=/")
        self.end_headers()
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        here = f"http://127.0.0.1:{self.server.server_port}"
        self.wfile.write(f"AP: 000-00000\nAU: {here}/BaseSystem.dmg\nAT: t\nCU: {here}/BaseSystem.chunklist\nCT: t\n".encode())

server = http.server.HTTPServer(("127.0.0.1", 0), Server)
threading.Thread(target=server.serve_forever, daemon=True).start()
recovery.SERVER = f"http://127.0.0.1:{server.server_port}"
expect(recovery.Invalid, recovery.download, scratch)
assert not os.listdir(scratch), "a download outside apple.com left files behind"
server.shutdown()
PY

# The fetcher: only T2 Macs fetch, and one whose chip's firmware is installed does nothing more.
fake_pci() {
  local root=$1 dev
  shift
  mkdir -p "$root"
  for dev in "$@"; do
    mkdir -p "$root/$dev"
    echo "0x${dev%%:*}" > "$root/$dev/vendor"
    echo "0x${dev##*:}" > "$root/$dev/device"
  done
}

run_fetcher() {
  APPLE_BCM_PCI_DIR=$1 APPLE_BCM_FIRMWARE_DIR=$2 APPLE_BCM_FETCHER_STATE="$scratch/state" \
    APPLE_BCM_WORK_DIR="$scratch" bash "$fetcher" "${@:3}"
}

fake_pci "$scratch/pci-other" 8086:1578 14e4:43dc
out=$(run_fetcher "$scratch/pci-other" "$scratch/brcm" -r) || fail "a Mac without a T2 should exit 0"
[[ $out == *"Not a T2 Mac"* ]] || fail "a Mac without a T2 should say there is nothing to fetch"
[[ ! -e $scratch/brcm ]] || fail "a Mac without a T2 should not touch the firmware directory"

fake_pci "$scratch/pci-t2" 106b:1801 14e4:43dc
mkdir -p "$scratch/brcm"
: > "$scratch/brcm/brcmfmac4355c1-pcie.apple,hawaii.bin"
out=$(run_fetcher "$scratch/pci-t2" "$scratch/brcm" -r) || fail "a T2 Mac with its firmware should exit 0"
[[ $out == *"BCM4355 is already installed"* ]] || fail "a T2 Mac with its firmware should not fetch again"

# Another chip's firmware does not count as this one's.
fake_pci "$scratch/pci-t2-4364" 106b:1802 14e4:4464
if (( EUID != 0 )); then
  if out=$(run_fetcher "$scratch/pci-t2-4364" "$scratch/brcm" -r 2>&1); then
    fail "a T2 Mac missing its firmware should not succeed without root"
  fi
  [[ $out == *"must be run as root"* ]] || fail "a T2 Mac missing its firmware should go on to fetch it"
fi

grep -qx 'ExecStart=/usr/bin/apple-bcm-firmware-fetcher -r' "$package_dir/apple-bcm-firmware-fetcher.service" ||
  fail "the service must allow the recovery download"

echo "ok - apple-bcm-firmware-fetcher"
