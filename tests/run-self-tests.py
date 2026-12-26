#!/usr/bin/env python3
"""Run every repository self-test in parallel across available CPUs.

Preserves every check that .github/workflows/test.yml runs sequentially:
  - prepares the fast libmakepkg overlay (helpers/fast-makepkg.sh) and a
    single-thread zstd makepkg.conf for tiny fixture packages
  - pre-creates the unprivileged `fixture` user once so concurrent makepkg
    tests never race on /etc/passwd
  - overlaps sleep/timeout-bound tests (low CPU) with CPU-bound tests and
    schedules the longest CPU-bound tests first to minimise tail latency
  - buffers each test's output and prints it atomically on completion,
    failing non-zero if any test fails
"""
import concurrent.futures
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cpu_limit():
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    try:
        parts = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if len(parts) == 2 and parts[0] != "max":
            quota, period = int(parts[0]), int(parts[1])
            if period > 0:
                n = min(n, max(1, (quota + period - 1) // period))
    except OSError:
        pass
    return n


def build_test_list():
    base = os.environ.get("BASE", "")
    owners_check_cmd = ["bin/release-owners", "--check"]
    if base:
        owners_check_cmd.extend(["--base", base])

    # Off-CPU / timer-bound tests (<15% CPU): run alongside CPU-bound tests
    # without consuming a CPU worker slot, overlapping their waits for free.
    off_cpu = [
        ("published-build-plan", ["./tests/published-build-plan.sh"], {}),
        ("aurora-edge/review", ["python", "tests/aurora-edge/review.py"], {}),
        ("neovim-clipboard-tmux", ["python", "tests/neovim-clipboard-tmux.py"], {}),
    ]

    # CPU-bound tests ordered longest-first (LPT) to avoid a late straggler.
    cpu_bound = [
        ("promote-channel", ["./tests/promote-channel.sh"], {}),
        ("splice-repo-db", ["python", "tests/splice-repo-db.py"], {}),
        ("release-owners --check", owners_check_cmd, {}),
        ("publish-artifact", ["./tests/publish-artifact.sh"], {}),
        ("append-publish-log", ["./tests/append-publish-log.sh"], {}),
        ("fast-makepkg", ["runuser", "-u", "nobody", "--", "python", "tests/fast-makepkg.py"], {}),
        ("sync-upstream", ["python", "tests/sync-upstream.py"], {}),
        ("pinned-sources", ["./tests/pinned-sources.sh"], {}),
        ("recipe-hygiene", ["python", "tests/recipe-hygiene.py"], {}),
        ("upstream-watch", ["python", "tests/upstream-watch.py"], {}),
        ("sync-pr-body", ["python", "tests/sync-pr-body.py"], {}),
        ("package-metadata", ["./tests/package-metadata.sh"], {}),
        ("settings-boot-config", ["./tests/settings-boot-config.sh"], {}),
        ("controller", ["./tests/controller.sh"], {}),
        ("controller-box", ["python", "tests/controller-box.py"], {}),
        ("dispatch-on-mirror-sync", ["./tests/dispatch-on-mirror-sync.sh"], {}),
        ("pkgname-unique", ["./tests/pkgname-unique.sh"], {}),
        ("limine-mkinitcpio-hook", ["./tests/limine-mkinitcpio-hook.sh"], {}),
        ("sync-rebuilds", ["python", "tests/sync-rebuilds.py"], {}),
        ("in-pr-rebuilds", ["python", "tests/in-pr-rebuilds.py"], {}),
        ("pr-build-groups", ["python", "tests/pr-build-groups.py"], {}),
        ("pgp-keys-vendored", ["./tests/pgp-keys-vendored.sh"], {}),
        ("passwordless-package-files", ["./tests/passwordless-package-files.sh"], {}),
        ("settings-runtime-profile", ["./tests/settings-runtime-profile.sh"], {}),
        ("refresh-pgp-keys", ["./tests/refresh-pgp-keys.sh"], {}),
        ("oma-service-removal", ["python", "tests/oma-service-removal.py"], {}),
        ("superwhisper-bin-install", ["./tests/superwhisper-bin-install.sh"], {}),
        ("aurora-edge/metadata", ["runuser", "-u", "nobody", "--", "python", "tests/aurora-edge/metadata.py"], {}),
        ("package-owners", ["./tests/package-owners.sh"], {}),
        ("mac-installer-dispatch", ["./tests/mac-installer-dispatch.sh"], {}),
        ("mac-installer-release-dispatch", ["./tests/mac-installer-release-dispatch.sh"], {}),
        ("ipu7-install", ["bash", "tests/ipu7-install.sh"], {}),
        ("settings-etc-overrides", ["./tests/settings-etc-overrides.sh"], {}),
        ("unpublish-plan", ["./tests/unpublish-plan.sh"], {}),
        ("unpublish-packages", ["./tests/unpublish-packages.sh"], {}),
        ("build-matrix", ["./tests/build-matrix.sh"], {}),
        ("build-omarchy-src", ["./tests/build-omarchy-src.sh"], {}),
        ("neovim-remote-clipboard", ["./tests/neovim-remote-clipboard.sh"], {}),
        ("passwordless-package-lifecycle", ["python", "tests/passwordless-package-lifecycle.py"], {}),
        ("package-dir-modes", ["./tests/package-dir-modes.sh"], {}),
        ("omarchy-release self-test", ["./bin/omarchy-release", "self-test"], {}),
        ("fast-ring-check", ["./tests/fast-ring-check.sh"], {}),
        ("check-shadowed", ["./tests/check-shadowed.sh"], {}),
        ("check-repo-deps", ["./tests/check-repo-deps.sh"], {}),
        ("world-sim", ["python", "tests/world-sim.py"], {}),
        ("workflow-helpers-sourced", ["python", "tests/workflow-helpers-sourced.py"], {}),
        ("workflow-quoting", ["python", "tests/workflow-quoting.py"], {}),
        ("shadow-release", ["python", "tests/shadow-release.py"], {}),
        ("promote-workflow", ["python", "tests/promote-workflow.py"], {}),
        ("efi-sign-pkg", ["python", "tests/efi-sign-pkg.py"], {}),
        ("module-sign-pkg", ["python", "tests/module-sign-pkg.py"], {}),
        ("signing-targets", ["python", "tests/signing-targets.py"], {}),
        ("owe-package-restart", ["python", "tests/owe-package-restart.py"], {}),
        ("nvidia-open-lockstep", ["./tests/nvidia-open-lockstep.sh"], {}),
        ("nvidia-580xx-lockstep", ["./tests/nvidia-580xx-lockstep.sh"], {}),
        ("bump-nvidia", ["./tests/bump-nvidia.sh"], {}),
        ("ipu7-headers", ["bash", "tests/ipu7-headers.sh"], {}),
        ("artifact-helpers", ["./tests/artifact-helpers.sh"], {}),
        ("voxtype-bin-install", ["./tests/voxtype-bin-install.sh"], {}),
        ("aurora-edge/firmware", ["python", "tests/aurora-edge/firmware.py"], {}),
        ("ipu7-lockstep", ["./tests/ipu7-lockstep.sh"], {}),
        ("openrazer-lockstep", ["./tests/openrazer-lockstep.sh"], {}),
        ("xpadneo-lockstep", ["./tests/xpadneo-lockstep.sh"], {}),
        ("v4l2loopback-lockstep", ["./tests/v4l2loopback-lockstep.sh"], {}),
        ("module-cert-lockstep", ["./tests/module-cert-lockstep.sh"], {}),
        ("kernel-modules-lockstep", ["./tests/kernel-modules-lockstep.sh"], {}),
        ("release-owners --self-test", ["bin/release-owners", "--self-test"], {}),
        ("1password-polkit-owners", ["./tests/1password-polkit-owners.sh"], {}),
        ("omarchy-pkgs self-test", ["./bin/omarchy-pkgs", "self-test"], {}),
        ("dell-xps-touchpad-haptics-install", ["bash", "tests/dell-xps-touchpad-haptics-install.sh"], {}),
        ("run-self-tests-output", ["python", "tests/run-self-tests-output.py"], {}),
    ]

    # Package-local tests (pkgbuilds/*/test.sh); schedule known slower ones early.
    pkg_tests = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "pkgbuilds").glob("*/test.sh"))
    slow_pkg = {"pkgbuilds/microsoft-surface-pro-11-support/test.sh", "pkgbuilds/qcom-firmware-extract/test.sh"}
    early_pkg = [(p, ["bash", p], {}) for p in pkg_tests if p in slow_pkg]
    other_pkg = [(p, ["bash", p], {}) for p in pkg_tests if p not in slow_pkg]
    # Insert slower package tests right after publish-artifact
    cpu_bound[5:5] = early_pkg
    cpu_bound.extend(other_pkg)
    return off_cpu, cpu_bound


TEST_SUFFIXES = {".sh", ".bash", ".py", ".cjs", ".mjs", ".js", ".lua"}

# Tests under tests/ invoked outside build_test_list() and pkgbuilds/*/test.sh,
# mapped to the file that calls them so stale entries fail if either moves.
EXPLICITLY_INVOKED = {
    "tests/aurora-edge/configure.py": ".github/workflows/aurora-config.yml",
    "tests/build-isolation.sh": ".github/workflows/test.yml",
    "tests/builder-image.cjs": ".github/workflows/test.yml",
    "tests/check-stalled-prs.cjs": ".github/workflows/test.yml",
    "tests/neovim-remote-clipboard.lua": "tests/neovim-remote-clipboard.sh",
    "tests/pr-workflow-approval.cjs": ".github/workflows/test.yml",
    "tests/runner-tarball-sha256.py": "tests/controller.sh",
    "tests/sync-upstream-summary.cjs": ".github/workflows/test.yml",
}


def _caller_references(caller, test_path):
    if not caller.is_file():
        return False
    pattern = re.compile(rf"""(?:^|[\s"'(;&|])(?:\./|\$\{{?\w+\}}?/)?{re.escape(test_path)}(?:$|[\s"';&|)<>])""")
    return any(
        pattern.search(re.sub(r"(?:^|\s)#.*", "", line))
        for line in caller.read_text(encoding="utf-8").splitlines()
        if not re.match(r"\s*- (?!run:)", line)
    )


def check_registered_tests(off_cpu, cpu_bound):
    """Fail if any script under tests/ is not wired into CI, or an entry is stale."""
    registered = set(EXPLICITLY_INVOKED)
    pkg_wrappers = []
    for _, cmd, _ in off_cpu + cpu_bound:
        for arg in cmd:
            norm = arg.removeprefix("./")
            if norm.startswith("tests/"):
                registered.add(norm)
            elif norm.startswith("pkgbuilds/") and norm.endswith("/test.sh"):
                pkg_wrappers.append(ROOT / norm)

    errors = []
    for test_path, caller_path in sorted(EXPLICITLY_INVOKED.items()):
        if not (ROOT / test_path).is_file():
            errors.append(f"{test_path}: listed in EXPLICITLY_INVOKED but missing")
        elif not _caller_references(ROOT / caller_path, test_path):
            errors.append(f"{test_path}: no longer referenced by {caller_path}")

    for path in sorted((ROOT / "tests").rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in {"fixtures", "__pycache__"} for part in rel.parts[1:-1]):
            continue
        rel_str = rel.as_posix()
        if rel_str == "tests/run-self-tests.py" or path.name == "__init__.py":
            continue
        if path.suffix not in TEST_SUFFIXES and not (path.stat().st_mode & 0o111):
            with path.open("rb") as f:
                if f.read(2) != b"#!":
                    continue
        if rel_str not in registered and not any(_caller_references(w, rel_str) for w in pkg_wrappers):
            errors.append(f"{rel_str}: unregistered test script (wire into build_test_list(), EXPLICITLY_INVOKED, or pkgbuilds/*/test.sh)")
    return errors


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
SKIP_RE = re.compile(r"(?:^|\s)#\s*SKIP\b|^\s*SKIP:")
GHA_ERROR_RE = re.compile(r"^\s*::error(?:\s+[^:]*)?::")
FAIL_LINE_RE = re.compile(r"^\s*(?:FAIL\b|ERROR\b|AssertionError\b|[✖✗])")


def use_color(env, isatty):
    if env.get("NO_COLOR"):
        return False
    return bool(env.get("FORCE_COLOR") or env.get("GITHUB_ACTIONS") == "true" or isatty)


def _c(code, text, color):
    return f"\033[{code}m{text}\033[0m" if color else text


def count_skips(output):
    return sum(1 for line in output.splitlines() if SKIP_RE.search(line))


def _gha_escape_data(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _gha_escape_prop(text):
    return _gha_escape_data(text).replace(":", "%3A").replace(",", "%2C")


def first_failure_line(output):
    lines = [ANSI_RE.sub("", line).strip() for line in output.splitlines()]
    lines = [line for line in lines if line]
    for line in lines:
        if GHA_ERROR_RE.match(line):
            return GHA_ERROR_RE.sub("", line, count=1).strip() or line
        if FAIL_LINE_RE.match(line):
            return line
    return lines[0] if lines else "exited non-zero"


def format_result(name, rc, dt, output, *, color, gha):
    skips = count_skips(output)
    timing = _c("2", f"{dt:.2f}s", color)
    body = output if (not output or output.endswith("\n")) else f"{output}\n"
    if rc == 0:
        parts = [_c("32", "PASS", color)]
        if skips:
            parts.append(_c("33", f"{skips} skipped", color))
        parts.append(timing)
        mark = _c("32", "✓", color)
        header = f"{mark} {name} [{', '.join(parts)}]"
        if gha and body:
            return f"::group::{_gha_escape_data(header)}\n{body}::endgroup::\n"
        return f"{header}\n{body}"

    mark = _c("1;31", "✗", color)
    parts = [_c("1;31", f"FAIL (rc={rc})", color)]
    if skips:
        parts.append(_c("33", f"{skips} skipped", color))
    parts.append(timing)
    header = f"{mark} {name} [{', '.join(parts)}]"
    out = f"{header}\n{body}"
    if gha and not any(GHA_ERROR_RE.match(line) for line in output.splitlines()):
        out += f"::error title={_gha_escape_prop(name)}::{_gha_escape_data(first_failure_line(output))}\n"
    return out


def format_summary(results, total_wall, workers, *, color, gha=False):
    failures = [r for r in results if r[1] != 0]
    total_skips = sum(r[4] for r in results)
    passed = len(results) - len(failures)
    lines = []

    if failures:
        lines.append("")
        lines.append(_c("1;31", f"Failed tests ({len(failures)}):", color))
        stop_token = f"stop-recap-{secrets.token_hex(8)}" if gha else None
        if stop_token:
            lines.append(f"::stop-commands::{stop_token}")
        for name, rc, dt, output, _ in failures:
            lines.append(f"  {_c('1;31', '✗', color)} {_c('1', name, color)} (rc={rc}, {dt:.2f}s)")
            for line in output.splitlines():
                lines.append(f"  | {line}")
        if stop_token:
            lines.append(f"::{stop_token}::")

    counts = [
        _c("32" if not failures else "1", f"{passed}/{len(results)} passed", color),
    ]
    if failures:
        counts.append(_c("1;31", f"{len(failures)} failed", color))
    if total_skips:
        counts.append(_c("33", f"{total_skips} skipped", color))
    lines.append("")
    lines.append(
        f"{_c('1', 'Self-test summary:', color)} {', '.join(counts)} "
        f"in {total_wall:.2f}s (workers={workers})"
    )
    lines.append(_c("2", "Slowest 10:", color))
    for name, rc, dt, _, skips in sorted(results, key=lambda r: -r[2])[:10]:
        if rc != 0:
            mark = _c("1;31", f"FAIL({rc})".ljust(8), color)
        elif skips:
            mark = _c("33", f"SKIP({skips})".ljust(8), color)
        else:
            mark = _c("32", "OK".ljust(8), color)
        lines.append(f"  {_c('2', f'{dt:6.2f}s', color)}  {mark}  {name}")
    return "\n".join(lines) + "\n"


def main():
    t_start = time.monotonic()
    workers = cpu_limit()
    color = use_color(os.environ, sys.stdout.isatty())
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    off_cpu, cpu_bound = build_test_list()
    # The retirement test transacts against the container's package database.
    serial = [("settings-docker-retirement", ["./tests/settings-docker-retirement.sh"], {})]

    t_check = time.monotonic()
    orphan_errors = check_registered_tests(off_cpu, cpu_bound + serial)
    dt_check = time.monotonic() - t_check
    if orphan_errors:
        sys.stdout.write(
            format_result("registered-tests", 1, dt_check, "\n".join(orphan_errors) + "\n", color=color, gha=gha)
        )
        sys.stdout.flush()
        return 1
    sys.stdout.write(format_result("registered-tests", 0, dt_check, "", color=color, gha=gha))
    sys.stdout.flush()

    # Pre-create `fixture` user once when running as root so concurrent makepkg
    # tests never race on useradd / /etc/passwd.
    if os.geteuid() == 0:
        if subprocess.run(["id", "-u", "fixture"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            subprocess.run(["useradd", "-m", "fixture"], check=True)

    with tempfile.TemporaryDirectory(prefix="omarchy-selftests-") as work:
        os.chmod(work, 0o755)
        base_env = dict(os.environ)

        # Prepare fast libmakepkg overlay and single-threaded zstd config for test fixtures.
        fast_helper = ROOT / "helpers/fast-makepkg.sh"
        if fast_helper.is_file() and "MAKEPKG_LIBRARY" not in base_env:
            fast_lib = subprocess.check_output(
                ["bash", str(fast_helper), os.path.join(work, "libmakepkg")], text=True
            ).strip()
            base_env["MAKEPKG_LIBRARY"] = fast_lib

        makepkg_conf = Path("/etc/makepkg.conf")
        if makepkg_conf.is_file() and "MAKEPKG_CONF" not in base_env:
            conf_text = makepkg_conf.read_text().replace("zstd -c -T0", "zstd -c -T1 -1")
            conf_path = Path(work) / "makepkg.conf"
            conf_path.write_text(conf_text)
            conf_path.chmod(0o644)
            base_env["MAKEPKG_CONF"] = str(conf_path)

        print_lock = threading.Lock()
        results = []

        def run_one(item):
            name, cmd, extra_env = item
            env = {**base_env, **extra_env}
            t0 = time.monotonic()
            proc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            dt = time.monotonic() - t0
            output = proc.stdout or ""
            skips = count_skips(output)
            rendered = format_result(name, proc.returncode, dt, output, color=color, gha=gha)
            with print_lock:
                sys.stdout.write(rendered)
                sys.stdout.flush()
            return (name, proc.returncode, dt, output, skips)

        # Launch off-CPU tests in their own pool alongside the CPU-bound worker pool.
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(off_cpu) or 1) as io_pool, \
             concurrent.futures.ThreadPoolExecutor(max_workers=workers) as cpu_pool:
            futs = [io_pool.submit(run_one, item) for item in off_cpu]
            futs.extend(cpu_pool.submit(run_one, item) for item in cpu_bound)
            for fut in concurrent.futures.as_completed(futs):
                results.append(fut.result())
        results.extend(run_one(item) for item in serial)

    total_wall = time.monotonic() - t_start
    sys.stdout.write(format_summary(results, total_wall, workers, color=color, gha=gha))
    sys.stdout.flush()
    return 1 if any(r[1] != 0 for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
