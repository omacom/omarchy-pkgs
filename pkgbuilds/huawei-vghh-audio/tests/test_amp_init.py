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


def fake_sysfs(root, product="VGHH-XX", board="VGHH-XX-PCB", amps=("00", "01")):
    dmi = Path(root, "class/dmi/id")
    dmi.mkdir(parents=True)
    (dmi / "product_name").write_text(product + "\n")
    (dmi / "board_name").write_text(board + "\n")
    devices = Path(root, "bus/i2c/devices")
    devices.mkdir(parents=True)
    for amp in amps:
        (devices / f"i2c-HWSP0001:{amp}").mkdir()
    return root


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

    def test_rejects_missing_amp(self):
        self.assertFalse(self.amp.hardware_matches(fake_sysfs(self.tmp.name, amps=("00",))))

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


if __name__ == "__main__":
    unittest.main()
