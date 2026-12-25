#!/bin/bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
python3 -IB - "$dir/omarchy-googlebook-fw-update" <<'PY'
import fcntl, importlib.machinery, importlib.util, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
from contextlib import redirect_stdout, redirect_stderr
import io, json, shlex

spec = importlib.util.spec_from_loader('upd', importlib.machinery.SourceFileLoader('upd', sys.argv[1]))
upd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upd)

def make_img(fwid_a, fwid_b):
    img = bytearray(b'\xff' * upd.AP_BYTES)
    img[upd.FMAP_OFF:upd.FMAP_OFF + 8] = b'__FMAP__'
    for off, fwid in ((upd.BANK_A_OFF, fwid_a), (upd.BANK_B_OFF, fwid_b)):
        img[off:off + 8] = b'CHROMEOS'
        img[off + upd.VBLOCK_LEN:off + upd.VBLOCK_LEN + 16] = fwid.encode()[:16]
        img[off + upd.FWID_OFF:off + upd.FWID_OFF + len(fwid) + 1] = fwid.encode() + b'\x00'
    return bytes(img)

def make_nv(slot='A', result=0, tries=0, used=4):
    nv = bytearray(b'\xff' * upd.NVRAM_LEN)
    rec = bytearray(16)
    rec[0] = 0x40; rec[1] = tries & 0x0f; rec[4] = 0x01
    s = 1 if slot == 'B' else 0
    rec[7] = (s << 3) | (s << 2) | (result & 3)
    rec[15] = upd.crc8(rec[:15])
    for i in range(used):
        nv[i*16:(i+1)*16] = rec
    return nv

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    dev, dt, ec = root/'dev', root/'dt', root/'ec'
    lock = root/'fw.lock'
    for d in (dev, dt, ec): d.mkdir()
    img1 = root/'ap1.bin'; img1.write_bytes(make_img('Google_Mica.16702.164.0', 'Google_Mica.16702.164.0'))
    img2 = root/'ap2.bin'; img2.write_bytes(make_img('Google_Mica.16702.200.0', 'Google_Mica.16702.200.0'))
    (dt/'readonly-firmware-version').write_bytes(b'Google_Mica.16702.59.0\x00')
    (ec/'version').write_text('RW version: mica-16700.2.129\n')

    # A -> B
    (dev/'active_slot').write_text('A\n')
    (dt/'firmware-version').write_bytes(b'Google_Mica.16702.59.0\x00')
    (dev/'inactive_bank').write_bytes(b'\xff' * upd.BANK_LEN)
    (dev/'nvram').write_bytes(make_nv('A', 0, 0, 4))
    driver = root/'mica-fw-flash'
    driver.mkdir()
    def reject(fn, msg):
        try:
            fn()
        except ValueError as exc:
            assert msg in str(exc), exc
        else:
            raise AssertionError(msg)
    reject(lambda: upd.flash_device(driver), 'found 0')
    (driver/'spi7.0').symlink_to(dev)
    assert upd.flash_device(driver).samefile(dev)
    (driver/'spi2.0').symlink_to(dev)
    reject(lambda: upd.flash_device(driver), 'found 2')
    (driver/'spi2.0').unlink()
    wrong = root/'wrong.bin'
    wrong.write_bytes(make_img('Google_Mica.16702.164.0', 'Google_Other.16702.164.0'))
    reject(lambda: upd.cmd_stage(dev, dt, wrong, force=True, lock_path=lock), 'Google_Mica')
    (dt/'firmware-version').unlink()
    reject(lambda: upd.cmd_stage(dev, dt, img1, force=True, lock_path=lock), 'Google_Mica')
    (dt/'firmware-version').write_bytes(b'Google_Mica.16702.59.0\x00')
    assert (dev/'inactive_bank').read_bytes() == b'\xff' * upd.BANK_LEN
    assert (dev/'nvram').read_bytes() == make_nv('A', 0, 0, 4)
    st = upd.cmd_status(dev, dt, ec)
    assert st['active_slot'] == 'A' and st['nvram_used'] == 4

    # Concurrency guard: held lock blocks both stage and confirm before mutating flash/nvram
    nv_before = (dev/'nvram').read_bytes()
    bank_before = (dev/'inactive_bank').read_bytes()
    lfd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for fn in (lambda: upd.cmd_stage(dev, dt, img1, lock_path=lock),
                   lambda: upd.cmd_confirm(dev, lock_path=lock)):
            try:
                fn()
                raise SystemExit('expected lock contention error')
            except RuntimeError as e:
                assert 'already running' in str(e)
        assert (dev/'nvram').read_bytes() == nv_before
        assert (dev/'inactive_bank').read_bytes() == bank_before
    finally:
        fcntl.flock(lfd, fcntl.LOCK_UN)
        os.close(lfd)

    r1 = upd.cmd_stage(dev, dt, img1, lock_path=lock)
    assert r1['staged_slot'] == 'B' and r1['target_fwid'] == 'Google_Mica.16702.164.0'

    # Simulate boot into B (result=TRYING=1, tries=5) and confirm
    nv = bytearray((dev/'nvram').read_bytes())
    rec = bytearray(nv[4*16:5*16])
    rec[1] = (rec[1] & 0xf0) | 5
    rec[7] = (1 << 3) | (1 << 2) | 1
    rec[15] = upd.crc8(rec[:15])
    nv[5*16:6*16] = rec
    (dev/'nvram').write_bytes(nv)
    (dev/'active_slot').write_text('B\n')
    (dt/'firmware-version').write_bytes(b'Google_Mica.16702.164.0\x00')
    assert upd.cmd_confirm(dev, lock_path=lock)['status'] == 'confirmed'
    assert upd.cmd_confirm(dev, lock_path=lock)['status'] == 'already_confirmed'

    # B -> A
    (dev/'inactive_bank').write_bytes(b'\xff' * upd.BANK_LEN)
    r2 = upd.cmd_stage(dev, dt, img2, lock_path=lock)
    assert r2['staged_slot'] == 'A' and r2['target_fwid'] == 'Google_Mica.16702.200.0'

    # Duplicate FWID rejected without --force
    try:
        upd.cmd_stage(dev, dt, img1, lock_path=lock)
        raise SystemExit('expected duplicate FWID error')
    except ValueError as e:
        assert 'already running' in str(e)

    # Never accept a different lock or running firmware ID for a write.
    for override in (['--lock', str(root/'other.lock')], ['--dt', str(dt)]):
        with redirect_stderr(io.StringIO()), patch.object(upd, 'flash_device') as discover:
            try:
                upd.main([*override, 'stage', str(img2)])
            except SystemExit as exc:
                assert exc.code == 2
            else:
                raise AssertionError('accepted a staging override')
            discover.assert_not_called()

    # Run the service's actual arguments against fake sysfs files and a private lock.
    unit = Path(sys.argv[1]).with_name('omarchy-googlebook-fw-confirm.service')
    command, = [ln.split('=', 1)[1] for ln in unit.read_text().splitlines() if ln.startswith('ExecStart=')]
    def service():
        out = io.StringIO()
        with patch.object(upd, 'flash_device', return_value=dev), patch.object(upd, 'DEFAULT_LOCK', lock), redirect_stdout(out):
            assert upd.main(shlex.split(command)[1:]) == 0
        return json.loads(out.getvalue())

    for slot in ('A', 'B'):
        (dev/'active_slot').write_text(slot + '\n')
        normal = make_nv(slot, result=0, tries=0, used=1)
        (dev/'nvram').write_bytes(normal)
        assert service()['status'] == 'no_trial'
        reject(lambda: upd.cmd_confirm(dev, lock_path=lock), 'unexpected trial')
        assert (dev/'nvram').read_bytes() == normal
        for state in (make_nv(slot, result=3), make_nv(slot, result=0, tries=1)):
            (dev/'nvram').write_bytes(state)
            reject(service, 'unexpected trial')
            assert (dev/'nvram').read_bytes() == state
        for bit in (2, 3):
            state = normal.copy()
            state[7] ^= 1 << bit
            state[15] = upd.crc8(state[:15])
            (dev/'nvram').write_bytes(state)
            reject(service, 'slot mismatch')
            assert (dev/'nvram').read_bytes() == state

        # vboot decrements the counter before Linux runs, including on the last try.
        trial = make_nv(slot, result=1, tries=0, used=1)
        (dev/'nvram').write_bytes(trial)
        bank = (dev/'inactive_bank').read_bytes()
        reject(lambda: upd.cmd_stage(dev, dt, img1, force=True, lock_path=lock), 'not settled')
        assert (dev/'inactive_bank').read_bytes() == bank
        assert (dev/'nvram').read_bytes() == trial

        assert service()['status'] == 'confirmed'
        confirmed = (dev/'nvram').read_bytes()
        used, latest = upd.parse_nvram(confirmed)
        assert used == 2 and confirmed[:16] == trial[:16]
        assert latest == make_nv(slot, result=2, tries=0)[:16]
        assert service()['status'] == 'already_confirmed'
        assert (dev/'nvram').read_bytes() == confirmed

        for result in (0, 3):
            reject(lambda: upd.confirm_record(make_nv(slot, result)[:16], slot), 'unexpected trial')
        reject(lambda: upd.arm_record(make_nv(slot, result=3)[:16], slot,
                                      'B' if slot == 'A' else 'A'), 'not settled')
        for bit in (2, 3):
            mismatch = trial[:16]
            mismatch[7] ^= 1 << bit
            mismatch[15] = upd.crc8(mismatch[:15])
            reject(lambda: upd.confirm_record(mismatch, slot), 'slot mismatch')

print('PASS: omarchy-googlebook-firmware offline tests (including exclusive lock guard)')
PY
