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
expect(recovery.Retry, recovery.parse_chunklist, chunklist([b"data"])[:-1])
expect(recovery.Invalid, recovery.parse_chunklist, chunklist([b"data"]) + b"x")

# A chunklist signed the way Apple signs one is accepted, with its chunks. A throwaway 2048-bit key stands in for
# Apple's, whose private half nobody has.
import random
rng = random.Random(1)
def prime(bits):
    while True:
        n = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if all(pow(a, n - 1, n) == 1 for a in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)):
            return n
while True:
    p, q = prime(1024), prime(1024)
    phi = (p - 1) * (q - 1)
    if p != q and phi % 0x10001 and (p * q).bit_length() == 2048:
        break
key, private = p * q, pow(0x10001, -1, phi)
unsigned = chunklist([b"abcd", b"ef"], b"")
padding = int("1" + "f" * 404 + "003031300d060960864801650304020105000420" + "0" * 64, 16)
signature = pow(padding | int.from_bytes(hashlib.sha256(unsigned).digest(), "big"), private, key)
signed = unsigned + signature.to_bytes(256, "little")
apple_key, recovery.APPLE_EFI_ROM_KEY = recovery.APPLE_EFI_ROM_KEY, key
assert recovery.parse_chunklist(signed) == [(4, hashlib.sha256(b"abcd").digest()), (2, hashlib.sha256(b"ef").digest())], \
    "a correctly signed chunklist was not accepted"
tampered = bytearray(signed)
tampered[recovery.HEADER.size] ^= 1
expect(recovery.Invalid, recovery.parse_chunklist, bytes(tampered))
recovery.APPLE_EFI_ROM_KEY = apple_key
expect(recovery.Invalid, recovery.parse_chunklist, signed)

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
    redirect = False
    def log_message(self, *args):
        pass
    def do_GET(self):
        if Server.redirect and self.path == "/":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/elsewhere")
            self.end_headers()
            return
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
Server.redirect = True
expect(recovery.Invalid, recovery.session)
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

installed() {
  run_fetcher "$scratch/pci-t2" "$scratch/brcm" -r 2>&1 | grep -q "BCM4355 is already installed"
}

fake_pci "$scratch/pci-t2" 106b:1801 14e4:43dc
mkdir -p "$scratch/brcm" "$scratch/state"
: > "$scratch/brcm/brcmfmac4355c1-pcie.apple,hawaii.bin"
! installed || fail "an empty firmware image should not count as installed"
echo firmware > "$scratch/brcm/brcmfmac4355c1-pcie.apple,hawaii.bin"
out=$(run_fetcher "$scratch/pci-t2" "$scratch/brcm" -r) || fail "a T2 Mac with its firmware should exit 0"
[[ $out == *"BCM4355 is already installed"* ]] || fail "a T2 Mac with its firmware should not fetch again"

# An install cut short, or one whose files went missing since, is fetched again.
touch "$scratch/state/installing"
! installed || fail "an install that was cut short should not count as installed"
rm "$scratch/state/installing"
printf 'brcmfmac4355c1-pcie.apple,hawaii.bin\nbrcmfmac4355c1-pcie.apple,hawaii.txt\n' > "$scratch/state/installed-files"
! installed || fail "an install missing a recorded file should not count as installed"
echo nvram > "$scratch/brcm/brcmfmac4355c1-pcie.apple,hawaii.txt"
installed || fail "an install with every recorded file should count as installed"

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
