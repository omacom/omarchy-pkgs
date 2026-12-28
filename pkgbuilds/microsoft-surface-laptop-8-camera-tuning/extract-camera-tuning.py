#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Build libcamera software ISP tuning for the Surface Laptop 8's front camera.

Reads the Windows camera tuning Microsoft ships for the laptop's OV02C10
(com.surface.tuned.ffc_MSHW0770.bin, a Qualcomm Chromatix parameter file) and
writes OUT/simple/ov02c10.yaml for libcamera 0.7 and OUT/softisp/ov02c10.yaml
for libcamera 0.8, whose software ISP adds lens shading correction.

The Chromatix layout, as far as this needs it (little-endian):
- 0xa0: u32 offset of the section table; 0xa4: u32 section count. Each section
  is (u32 id, u32 offset, u32 size): section 0 holds the symbols, section 1 the
  data.
- A symbol is 56 bytes: u32 id, char name[40], i32 -1, u32 offset into the
  data section, u32 size.
- A module's trigger tree (symbol mod_<module>_trigger_data) is a list of
  24-byte records: f32 start, f32 end, u32 child count, u32 first id, u32 leaf,
  u32 last id. A record with children points at the symbol listing them (first
  id); a leaf's parameters are in symbol first id + 1. Each level of the tree
  splits on one condition (lux index, colour temperature and so on), so a
  leaf's path of ranges says when Windows uses its parameters.
"""

import argparse
import os
import struct
import sys

# The trigger trees used, by symbol id in this file. The PKGBUILD pins the file
# by SHA-256, so the ids cannot move under it; names are checked as well.
BLACK_LEVEL_TREE = (626, 'mod_demuxblklevel14_trigger_data')
CCM_TREE = (1216, 'mod_cc13_trigger_data')
LSC_TREE = (689, 'mod_lsc41_trigger_data')

# Lux index bands (higher is darker): the colour matrices of ordinary indoor
# light, and the lens shading of dim light, which is gentler than the shading
# for bright light and so amplifies less noise.
CCM_LUX = (270.0, 330.0)
LSC_LUX = (400.0, 1000.0)
# libcamera takes one colour temperature per lens shading table; Windows gives
# a band.
LSC_CT = {(1.0, 3000.0): 2800, (3500.0, 4500.0): 4000, (6500.0, 10000.0): 6500}

LSC_W, LSC_H = 17, 13  # Windows' grid, R, Gr, Gb, B, then 8 floats of padding
GRID = 17  # libcamera's soft ISP grid, 17 x 17


class Chromatix:
    def __init__(self, data):
        if not data.startswith(b'QTI Chromatix Header\0'):
            raise ValueError('not a Chromatix tuning file')
        self.data = data
        table, count = struct.unpack_from('<II', data, 0xa0)
        sections = {}
        for i in range(count):
            sid, off, size = struct.unpack_from('<III', data, table + 12 * i)
            sections[sid] = (off, size)
        self.base = sections[1][0]
        off, size = sections[0]
        self.symbols = {}
        for p in range(off, off + size - 55, 56):
            sid, = struct.unpack_from('<I', data, p)
            name = data[p + 4:p + 44].split(b'\0')[0].decode('latin1')
            _, doff, dsize = struct.unpack_from('<iII', data, p + 44)
            self.symbols[sid] = (name, doff, dsize)

    def floats(self, sid):
        _, off, size = self.symbols[sid]
        return [round(v, 4) for v in struct.unpack_from(f'<{size // 4}f', self.data, self.base + off)]

    def records(self, sid):
        _, off, size = self.symbols[sid]
        for k in range(size // 24):
            p = self.base + off + 24 * k
            start, end = struct.unpack_from('<ff', self.data, p)
            count, first, leaf, _ = struct.unpack_from('<4I', self.data, p + 8)
            yield (round(start, 1), round(end, 1)), count, first, leaf

    def regions(self, tree):
        """Each leaf of a trigger tree: (path of ranges, parameters)."""
        sid, name = tree
        if self.symbols.get(sid, ('',))[0] != name:
            raise ValueError(f'symbol {sid} is not {name}')
        out = []

        def walk(node, path):
            for rng, count, first, leaf in self.records(node):
                if leaf == 1 and count == 0:
                    out.append((path + [rng], self.floats(first + 1)))
                else:
                    walk(first, path + [rng])

        walk(sid, [])
        return out


def black_level(tuning):
    regions = tuning.regions(BLACK_LEVEL_TREE)
    levels = {v for _, f in regions for v in f}
    if len(regions) != 1 or len(levels) != 1:
        raise ValueError(f'expected one black level, found {sorted(levels)}')
    return int(levels.pop()) * 4  # 14-bit to the 16-bit scale libcamera uses


def ccms(tuning):
    out = []
    for path, f in tuning.regions(CCM_TREE):
        if path[3] == CCM_LUX:
            ct = int(round(sum(path[4]) / 2 / 50) * 50)
            out.append((ct, f[:9]))
    if len(out) != 4:
        raise ValueError(f'expected 4 colour matrices, found {len(out)}')
    return out


def resample(tab):
    """Windows' 17 x 13 grid to libcamera's 17 x 17, linear in y."""
    res = []
    for yi in range(GRID):
        y = yi * (LSC_H - 1) / (GRID - 1)
        y0 = int(y)
        y1 = min(y0 + 1, LSC_H - 1)
        fy = y - y0
        for x in range(LSC_W):
            res.append(tab[y0 * LSC_W + x] * (1 - fy) + tab[y1 * LSC_W + x] * fy)
    return res


def lsc_sets(tuning):
    out = []
    n = LSC_W * LSC_H
    for path, f in tuning.regions(LSC_TREE):
        if path[1] != (1.0, 2.0) or path[4] != LSC_LUX:
            continue
        if len(f) != 4 * n + 8:
            raise ValueError(f'unexpected lens shading table of {len(f)} values')
        r, gr, gb, b = (f[c * n:(c + 1) * n] for c in range(4))
        tabs = {'r': resample(r), 'g': resample([(x + y) / 2 for x, y in zip(gr, gb)]), 'b': resample(b)}
        # The soft ISP measures white balance before lens shading, so give red
        # and blue the same mean gain as green, or the image takes a cast.
        mg = sum(tabs['g']) / len(tabs['g'])
        for k in ('r', 'b'):
            m = sum(tabs[k]) / len(tabs[k])
            tabs[k] = [v * mg / m for v in tabs[k]]
        # UQ2.6, as the soft ISP reads them: 64 is a gain of 1.0.
        out.append((LSC_CT[path[5]], {k: [min(255, round(v * 64)) for v in t] for k, t in tabs.items()}))
    if len(out) != 3:
        raise ValueError(f'expected 3 lens shading tables, found {len(out)}')
    return out


def render(blc, matrices, shading):
    what = 'Black level, lens shading and' if shading else 'Black level and'
    lines = [
        '# Surface Laptop 8 front camera (OV02C10).',
        f"# {what} colour correction from Microsoft's Windows tuning",
        '# (com.surface.tuned.ffc_MSHW0770.bin), built by extract-camera-tuning.py.',
        '%YAML 1.1',
        '---',
        'version: 1',
        'algorithms:',
        '  - BlackLevel:',
        f'      blackLevel: {blc}',
        '  - Awb:',
    ]
    if shading:
        lines += ['  - Lsc:', '      sets:']
        for ct, tabs in shading:
            lines.append(f'        - ct: {ct}')
            for k in ('r', 'g', 'b'):
                lines.append(f'          {k}: [ ' + ', '.join(map(str, tabs[k])) + ' ]')
    lines += ['  - Ccm:', '      ccms:']
    for ct, m in matrices:
        lines.append(f'        - ct: {ct}')
        lines.append('          ccm: [ ' + ', '.join(f'{v:.4f}' for v in m) + ' ]')
    lines += ['  - Adjust:', '  - Agc:', '...', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('tuning', help='com.surface.tuned.ffc_MSHW0770.bin')
    parser.add_argument('out', help='directory to write simple/ and softisp/ into')
    args = parser.parse_args(argv)
    with open(args.tuning, 'rb') as f:
        data = f.read()
    try:
        tuning = Chromatix(data)
        blc, matrices, shading = black_level(tuning), ccms(tuning), lsc_sets(tuning)
    except (KeyError, ValueError, struct.error) as e:
        print(f'{args.tuning}: {e}', file=sys.stderr)
        return 1
    for ipa, lsc in (('simple', None), ('softisp', shading)):
        os.makedirs(os.path.join(args.out, ipa), exist_ok=True)
        with open(os.path.join(args.out, ipa, 'ov02c10.yaml'), 'w') as f:
            f.write(render(blc, matrices, lsc))
    return 0


if __name__ == '__main__':
    sys.exit(main())
