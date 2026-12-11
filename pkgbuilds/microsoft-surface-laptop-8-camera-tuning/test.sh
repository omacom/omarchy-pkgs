#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
extractor="$package_dir/extract-camera-tuning.py"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# A small Chromatix file in the layout of Microsoft's: the three trigger trees
# the extractor reads, with decoys it must pass over (another lux band, another
# value on the second level, a symbol of another name).
python3 -I - "$scratch" <<'PY' || fail "the test tuning files are written"
import os, struct, sys
out = sys.argv[1]

def chromatix(trees):
    symbols = {}
    next_id = [5000]

    def build(leaves, depth):
        groups = {}
        for path, values in leaves:
            groups.setdefault(path[depth], []).append((path, values))
        records = b''
        for (start, end), items in groups.items():
            next_id[0] += 2
            sid = next_id[0]
            if depth == len(items[0][0]) - 1:
                symbols[sid + 1] = ('leaf', struct.pack(f'<{len(items[0][1])}f', *items[0][1]))
                records += struct.pack('<ff4I', start, end, 0, sid, 1, sid)
            else:
                symbols[sid] = ('node', build(items, depth + 1))
                records += struct.pack('<ff4I', start, end, len(items), sid, 0, sid)
        return records

    for sid, name, leaves in trees:
        symbols[sid] = (name, build(leaves, 0))
    data = b''
    table = b''
    for sid, (name, blob) in symbols.items():
        table += struct.pack('<I40siII', sid, name.encode(), -1, len(data), len(blob))
        data += blob
    head = b'QTI Chromatix Header\0'.ljust(0xa0, b'\0') + struct.pack('<II', 0xa8, 2)
    sections = 0xa8 + 24
    head += struct.pack('<6I', 0, sections, len(table), 1, sections + len(table), len(data))
    return head + table + data

root = [(1.0, 100.0), (1.0, 16.0), (0.0, 0.0)]
black = [(root + [(1.0, 200.0), (1.0, 10000.0)], [1000.0] * 4)]
identity = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
ccm = []
for lux in ((1.0, 250.0), (270.0, 330.0)):
    for i, cct in enumerate(((2000.0, 3000.0), (3000.0, 4000.0), (4000.0, 5000.0), (5000.0, 7000.0))):
        matrix = [v + (i + 1 if lux[0] == 270.0 else 9) for v in identity]
        ccm.append((root + [lux, cct], matrix + [0.5] * 3))

def shading(scale):
    # Rows rise from 1.0 at the top to 2.2 at the bottom; R doubles G, B halves it.
    g = [1.0 + 0.1 * y for y in range(13) for _ in range(17)]
    return [v * 2 for v in g] + g + g + [v / 2 for v in g] + [0.0] * 8 if scale else [9.0] * 892

lsc = []
for second in ((1.0, 2.0), (2.0, 3.0)):
    for lux in ((1.0, 320.0), (400.0, 1000.0)):
        for cct in ((1.0, 3000.0), (3500.0, 4500.0), (6500.0, 10000.0)):
            good = second == (1.0, 2.0) and lux == (400.0, 1000.0)
            lsc.append(([(1.0, 100.0), second, (1.0, 16.0), (0.0, 0.0), lux, cct], shading(good)))

trees = [(626, 'mod_demuxblklevel14_trigger_data', black),
         (1216, 'mod_cc13_trigger_data', ccm),
         (689, 'mod_lsc41_trigger_data', lsc)]
open(os.path.join(out, 'good.bin'), 'wb').write(chromatix(trees))
open(os.path.join(out, 'renamed.bin'), 'wb').write(chromatix([(626, 'mod_other_trigger_data', black)] + trees[1:]))
open(os.path.join(out, 'no-band.bin'), 'wb').write(chromatix(trees[:1] + [(1216, 'mod_cc13_trigger_data', ccm[:4])] + trees[2:]))
PY

python3 -I "$extractor" "$scratch/good.bin" "$scratch/out" || fail "the extractor reads a tuning file"
python3 -I - "$scratch/out" <<'PY' || fail "the extractor writes the black level, the indoor colour matrices and the dim-light lens shading"
import os, re, sys
out = sys.argv[1]
simple = open(os.path.join(out, 'simple/ov02c10.yaml')).read()
softisp = open(os.path.join(out, 'softisp/ov02c10.yaml')).read()
for text in simple, softisp:
    assert 'blackLevel: 4000\n' in text, 'the 14-bit black level on the 16-bit scale'
    cts = re.findall(r'^        - ct: (\d+)\n          ccm: \[ (.*) \]$', text, re.M)
    assert [int(ct) for ct, _ in cts] == [2500, 3500, 4500, 6000], cts
    for i, (_, values) in enumerate(cts):
        assert values == ', '.join(f'{v + i + 1:.4f}' for v in (1, 0, 0, 0, 1, 0, 0, 0, 1)), values
    assert text.splitlines()[-1] == '...' and '  - Awb:\n' in text and '  - Agc:\n' in text
assert 'Lsc' not in simple, 'libcamera 0.7 has no lens shading algorithm'
sets = re.findall(r'^        - ct: (\d+)\n          r: \[ (.*) \]\n          g: \[ (.*) \]\n          b: \[ (.*) \]$', softisp, re.M)
assert [int(s[0]) for s in sets] == [2800, 4000, 6500], sets
for _, *channels in sets:
    r, g, b = ([int(v) for v in c.split(', ')] for c in channels)
    assert len(r) == len(g) == len(b) == 17 * 17
    assert g[0] == 64 and g[-1] == round(2.2 * 64), 'gains in UQ2.6 over the full height'
    assert g[17] == round(1.075 * 64) and g[8 * 17] == round(1.6 * 64), 'rows in between are interpolated'
    assert r == g and b == g, 'red and blue are scaled to green, as white balance runs before shading'
PY

for bad in renamed no-band; do
  if python3 -I "$extractor" "$scratch/$bad.bin" "$scratch/$bad" 2>/dev/null; then
    fail "a tuning file without the expected tables is rejected ($bad)"
  fi
  [[ ! -e $scratch/$bad ]] || fail "a rejected tuning file writes nothing ($bad)"
done
printf 'not a tuning file' >"$scratch/other.bin"
if python3 -I "$extractor" "$scratch/other.bin" "$scratch/other" 2>/dev/null; then
  fail "a file that is not a Chromatix file is rejected"
fi

source "$package_dir/PKGBUILD"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"
(( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"
[[ ${source[0]} == https://download.microsoft.com/*.msi ]] || fail "the tuning comes from Microsoft's download"
[[ " ${license[*]} " == *" LicenseRef-proprietary "* ]] || fail "the license names Microsoft's data"

# package() on stand-ins for what the build makes: the tuning lands where
# Omarchy's camera relay looks for it, one file per soft ISP name.
srcdir="$scratch/src"
pkgdir="$scratch/pkg"
mkdir -p "$srcdir"
cp -r "$scratch/out" "$srcdir/ipa"
cp "$package_dir/README.package.md" "$package_dir/LICENSE" "$srcdir/"
(cd "$srcdir" && package) || fail "package() installs the package"
for ipa in simple softisp; do
  cmp -s "$pkgdir/usr/share/microsoft-surface-laptop-8-camera-tuning/ipa/$ipa/ov02c10.yaml" "$scratch/out/$ipa/ov02c10.yaml" ||
    fail "the $ipa tuning is installed"
done

echo "ok - microsoft-surface-laptop-8-camera-tuning"
