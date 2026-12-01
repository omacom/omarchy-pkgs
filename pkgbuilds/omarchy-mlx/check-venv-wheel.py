#!/usr/bin/env python3
"""Check that an installed omarchy-mlx venv carries the wheel the recipe names.

The omarchy-mlx package is built from a hash-locked bundle of wheels, and
install.sh --system installs what the bundle holds. If the bundle's mlx is
still there when the recipe names a different wheel, the package ships the
bundle's library while claiming the wheel under test's version - which is
what this script detects.

Usage:
  python3 check-venv-wheel.py <wheel>         # against the installed package
  python3 check-venv-wheel.py <wheel>         # against a wheel file
  python3 check-venv-wheel.py <wheel> <venv> # against a venv's python

It prints the venv's mlx version, the size and sha256 of its libmlx.so, and
the sha256 of the wheel's own libmlx.so, and exits non-zero when they differ.
"""
import hashlib
import os
import subprocess
import sys
import zipfile


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sha256_in_zip(wheel, member):
    h = hashlib.sha256()
    with zipfile.ZipFile(wheel) as z:
        with z.open(member) as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
    return h.hexdigest()


def main(argv):
    wheel = argv[1] if len(argv) > 1 else None
    python = argv[2] if len(argv) > 2 else "/usr/lib/omarchy-mlx/venv/bin/python3"
    if not wheel:
        print("usage: check-venv-wheel.py <wheel> [venv python]", file=sys.stderr)
        return 2

    code = (
        "import mlx.core, importlib.metadata as m, os;"
        "print(m.version('mlx'));"
        "print(os.path.join(os.path.dirname(mlx.core.__file__), 'lib', 'libmlx.so'));"
        "print(os.path.getsize(os.path.join(os.path.dirname(mlx.core.__file__),"
        " 'lib', 'libmlx.so')))"
    )
    out = subprocess.run([python, "-c", code], capture_output=True, text=True,
                         timeout=180)
    if out.returncode != 0:
        print("the venv does not import mlx:", (out.stderr or "")[-300:],
              file=sys.stderr)
        return 2
    version, lib_path, size = out.stdout.split("\n")[:3]

    venv_sha = sha256_file(lib_path)
    wheel_sha = sha256_in_zip(wheel, "mlx/lib/libmlx.so")

    print("venv mlx version :", version)
    print("venv libmlx.so   :", lib_path, size, "bytes")
    print("venv sha256      :", venv_sha)
    print("wheel sha256     :", wheel_sha, "(from", os.path.basename(wheel) + ")")
    if venv_sha == wheel_sha:
        print("MATCH: the venv carries the wheel the recipe names")
        return 0
    print("MISMATCH: the venv does not carry the wheel the recipe names")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
