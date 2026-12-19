import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

AMP_INIT = Path(__file__).resolve().parent.parent / "amp-init"


def load_amp_init():
    loader = importlib.machinery.SourceFileLoader("amp_init", str(AMP_INIT))
    spec = importlib.util.spec_from_loader("amp_init", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


BUSES = {"00": 7, "01": 8}


def add_amp(root, amp):
    """Like sysfs: bus/i2c/devices/i2c-<ACPI id> links into its adapter's directory."""
    real = Path(root, f"devices/i2c-{BUSES[amp]}/i2c-HWSP0001:{amp}")
    real.mkdir(parents=True, exist_ok=True)
    Path(root, f"bus/i2c/devices/i2c-HWSP0001:{amp}").symlink_to(real)


def fake_sysfs(root, product="VGHH-XX", board="VGHH-XX-PCB", amps=("00", "01")):
    dmi = Path(root, "class/dmi/id")
    dmi.mkdir(parents=True)
    (dmi / "product_name").write_text(product + "\n")
    (dmi / "board_name").write_text(board + "\n")
    Path(root, "bus/i2c/devices").mkdir(parents=True)
    for amp in amps:
        add_amp(root, amp)
    return root


def fake_dev(root, buses=(7, 8)):
    dev = Path(root, "dev")
    dev.mkdir(exist_ok=True)
    for bus in buses:
        (dev / f"i2c-{bus}").touch()
    return str(dev)


class FakeChip:
    """An FS2119 at its running state that records writes and fails chosen ones."""
    writes = []
    fail_on = set()

    def __init__(self, fd, addr):
        self.addr, self.regs = addr, {}

    def rd(self, reg):
        amp = FakeChip.amp
        return {0x03: amp.CHIP_ID, 0x30: amp.RUN_30, 0x11: amp.RUN_11}.get(reg, self.regs.get(reg, 0))

    def wr(self, reg, val):
        FakeChip.writes.append((self.addr, reg, val))
        if (reg, val) in FakeChip.fail_on:
            raise OSError(f"I2C write {reg:#04x} failed")
        self.regs[reg] = val


class HardwareMatchesTest(unittest.TestCase):
    def setUp(self):
        self.amp = load_amp_init()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_matches_real_identity(self):
        self.assertTrue(self.amp.hardware_matches(fake_sysfs(self.tmp.name)))

    def test_rejects_other_product(self):
        self.assertFalse(self.amp.hardware_matches(fake_sysfs(self.tmp.name, product="MateBook D 15")))

    def test_rejects_other_board(self):
        self.assertFalse(self.amp.hardware_matches(fake_sysfs(self.tmp.name, board="VGHH-XX-PCB2")))

    def test_board_matches_without_amps(self):
        root = fake_sysfs(self.tmp.name, amps=("00",))
        self.assertTrue(self.amp.hardware_matches(root))
        self.assertFalse(self.amp.amps_present(root))

    def test_cli_fails_when_amps_have_not_appeared(self):
        # The right board with its I2C amplifiers not probed yet must fail the
        # service, not report "nothing to do".
        root = fake_sysfs(self.tmp.name, amps=())
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HUAWEI_VGHH_SYSFS": root}), \
             mock.patch.object(self.amp, "AMP_WAIT_SECONDS", 0), \
             mock.patch.object(sys, "argv", ["amp-init"]), \
             mock.patch.object(self.amp.os, "open", side_effect=AssertionError("opened an I2C device")), \
             redirect_stdout(out):
            with self.assertRaises(SystemExit) as exit_:
                self.amp.main()
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("amplifiers not found", out.getvalue())

    def test_cli_writes_nothing_on_other_hardware(self):
        root = fake_sysfs(self.tmp.name, product="MateBook D 15")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HUAWEI_VGHH_SYSFS": root}), \
             mock.patch.object(sys, "argv", ["amp-init"]), \
             mock.patch.object(self.amp.os, "open", side_effect=AssertionError("opened an I2C device")), \
             redirect_stdout(out):
            with self.assertRaises(SystemExit) as exit_:
                self.amp.main()
        self.assertEqual(exit_.exception.code, 0)
        self.assertIn("not a Huawei VGHH-XX; nothing written", out.getvalue())


class WaitForAmpsTest(unittest.TestCase):
    """The amplifiers are separate ACPI devices and can appear after the sound card."""

    def setUp(self):
        self.amp = load_amp_init()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 0.0

    def clock(self):
        return self.now

    def test_waits_for_amps_and_device_nodes_that_appear_late(self):
        root = fake_sysfs(self.tmp.name, amps=())
        dev = str(Path(self.tmp.name, "dev"))
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            self.now += seconds
            if len(sleeps) == 2:
                add_amp(root, "00"); add_amp(root, "01")
            if len(sleeps) == 4:
                fake_dev(self.tmp.name)

        self.assertTrue(self.amp.wait_for_amps(root, dev, timeout=10, sleep=sleep, clock=self.clock))
        self.assertEqual(len(sleeps), 4)

    def test_gives_up_after_the_timeout(self):
        root = fake_sysfs(self.tmp.name, amps=("00",))
        dev = fake_dev(self.tmp.name)

        def sleep(seconds):
            self.now += seconds

        self.assertFalse(self.amp.wait_for_amps(root, dev, timeout=2, sleep=sleep, clock=self.clock))
        self.assertGreaterEqual(self.now, 2)
        self.assertLess(self.now, 3)

    def test_needs_the_device_nodes_too(self):
        root = fake_sysfs(self.tmp.name)
        dev = str(Path(self.tmp.name, "dev"))

        def sleep(seconds):
            self.now += seconds

        self.assertFalse(self.amp.wait_for_amps(root, dev, timeout=1, sleep=sleep, clock=self.clock))


class FailedWriteTest(unittest.TestCase):
    """A failed write must never leave a chip muted or in high impedance."""

    def setUp(self):
        self.amp = load_amp_init()
        FakeChip.amp, FakeChip.writes, FakeChip.fail_on = self.amp, [], set()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self):
        root = fake_sysfs(self.tmp.name)
        dev = fake_dev(self.tmp.name)
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"HUAWEI_VGHH_SYSFS": root, "HUAWEI_VGHH_DEV": dev}), \
             mock.patch.object(sys, "argv", ["amp-init"]), \
             mock.patch.object(self.amp, "Chip", FakeChip), \
             mock.patch.object(self.amp.os, "open", return_value=3), \
             mock.patch.object(self.amp.time, "sleep"), \
             mock.patch.object(sys, "stderr", err), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_:
                self.amp.main()
        return exit_.exception.code, err.getvalue()

    def last_write(self, addr, reg):
        return [v for a, r, v in FakeChip.writes if (a, r) == (addr, reg)][-1]

    def assert_running_state(self):
        for addr in (0x69, 0x6B):
            self.assertEqual(self.last_write(addr, 0x30), self.amp.RUN_30, f"{addr:#04x} left muted")
            self.assertEqual(self.last_write(addr, 0x11), self.amp.RUN_11, f"{addr:#04x} left in high impedance")
            self.assertEqual(self.last_write(addr, 0x0B), 0x0000, f"{addr:#04x} left unlocked")

    def test_all_chips_configured(self):
        code, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assert_running_state()

    def test_failure_right_after_mute_restores_the_chip(self):
        FakeChip.fail_on = {(0x11, 0x0100)}
        code, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("NOT configured", err)
        self.assert_running_state()

    def test_a_failed_restore_step_does_not_skip_the_others(self):
        FakeChip.fail_on = {(0x0B, 0x0000)}
        code, _ = self.run_cli()
        self.assertEqual(code, 1)
        for addr in (0x69, 0x6B):
            self.assertEqual(self.last_write(addr, 0x30), self.amp.RUN_30)
            self.assertEqual(self.last_write(addr, 0x11), self.amp.RUN_11)


if __name__ == "__main__":
    unittest.main()
