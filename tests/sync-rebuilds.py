#!/usr/bin/env python3
"""Regression suite for bin/sync-rebuilds."""

from __future__ import annotations

import importlib.machinery, importlib.util, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin" / "sync-rebuilds"

_loader = importlib.machinery.SourceFileLoader("sync_rebuilds_mod", str(SCRIPT))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
assert _spec is not None
MOD = importlib.util.module_from_spec(_spec)
sys.modules[_loader.name] = MOD
_loader.exec_module(MOD)


class SyncRebuildsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sync-rebuilds-test-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make_root(self, name: str) -> Path:
        root = self.tmp / name
        for sub in ("bin", "pkgbuilds", "stub"):
            (root / sub).mkdir(parents=True)
        shutil.copy2(SCRIPT, root / "bin" / "sync-rebuilds")
        return root

    def add_pkg(self, root: Path, name: str, pkgrel: str, metadata: dict | str | bytes, *, pkgver: str = "1.0", arches: str = "x86_64", extra: str = "") -> Path:
        pkgdir = root / "pkgbuilds" / name
        (pkgdir / ".omarchy").mkdir(parents=True, exist_ok=True)
        (pkgdir / "PKGBUILD").write_text(f"pkgname={name}\npkgver={pkgver}\npkgrel={pkgrel}\narch=({arches})\n{extra}", encoding="utf-8")
        meta_path = pkgdir / ".omarchy" / "package.json"
        if isinstance(metadata, bytes):
            meta_path.write_bytes(metadata)
        else:
            text = metadata if isinstance(metadata, str) else json.dumps(metadata, indent=2, ensure_ascii=False) + "\n"
            meta_path.write_text(text, encoding="utf-8")
        return pkgdir

    def stub_pacman(self, root: Path, versions: dict[str, str]) -> None:
        (root / "stub" / "versions").write_text("".join(f"{k}={v}\n" for k, v in versions.items()), encoding="utf-8")
        stub = root / "stub" / "pacman"
        stub.write_text(
            "#!/bin/bash\n"
            '[[ "$1" == "-Si" ]] || exit 1\n'
            'v=$(awk -F= -v p="$2" \'$1 == p { print $2; exit }\' "$(dirname "$0")/versions")\n'
            '[[ -n "$v" ]] || exit 1\n'
            'printf "Repository : extra\\nName : %s\\nVersion : %s\\n\\n" "$2" "$v"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    def _build_db(self, out: Path, entries: dict[str, str], *, zstd: bool) -> None:
        staging = out.with_suffix(".d")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        for name, ver in entries.items():
            d = staging / f"{name}-{ver}"
            d.mkdir(parents=True)
            (d / "desc").write_text(
                f"%FILENAME%\n{name}-{ver}-any.pkg.tar.zst\n\n%NAME%\n{name}\n\n%BASE%\n{name}\n\n%VERSION%\n{ver}\n",
                encoding="utf-8",
            )
        subprocess.run(["tar", "--zstd" if zstd else "-z", "-cf", str(out), "-C", str(staging), "."], check=True, timeout=30)

    def stub_curl(
        self, root: Path, *, published: dict[str, str] | None = None,
        channels: dict[tuple[str, str], dict[str, str]] | None = None, alarm: dict[str, str] | None = None,
    ) -> None:
        self._build_db(root / "stub" / "omarchy.db.tar.zst", published or {}, zstd=True)
        for (chan, arch), entries in (channels or {}).items():
            self._build_db(root / "stub" / f"omarchy-{chan}-{arch}.db.tar.zst", entries, zstd=True)
        if alarm is not None:
            self._build_db(root / "stub" / "alarm-core.db", {"unrelated": "1-1"}, zstd=False)
            self._build_db(root / "stub" / "alarm-extra.db", alarm, zstd=False)
            self._build_db(root / "stub" / "alarm-alarm.db", {}, zstd=False)
            self._build_db(root / "stub" / "alarm-aur.db", {}, zstd=False)
        stub = root / "stub" / "curl"
        stub.write_text(
            "#!/bin/bash\n"
            'out="" url=""\n'
            'while [[ $# -gt 0 ]]; do case "$1" in -o) out="$2"; shift 2 ;; *) url="$1"; shift ;; esac; done\n'
            'case "$url" in\n'
            '  */omarchy.db.tar.zst) c="${url%/omarchy.db.tar.zst}"; a="${c##*/}"; c="${c%/*}"; '
            'db="$(dirname "$0")/omarchy-${c##*/}-$a.db.tar.zst"; [[ -f "$db" ]] || db="$(dirname "$0")/omarchy.db.tar.zst" ;;\n'
            '  */aarch64/*) r="${url%/*}"; db="$(dirname "$0")/alarm-${r##*/}.db" ;;\n'
            '  *) db="" ;;\n'
            "esac\n"
            '[[ -f "$db" && -n "$out" ]] || exit 22\n'
            'cp "$db" "$out"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

    def run_sync(self, root: Path, *args: str, arches: str | None = "x86_64", extra_env: dict[str, str] | None = None):
        env = {**os.environ, "PKGBUILDS_DIR": "", "PATH": f"{root / 'stub'}:{os.environ.get('PATH', '')}", **(extra_env or {})}
        if arches is None:
            env.pop("CI_ARCHES", None)
        else:
            env["CI_ARCHES"] = arches
        return subprocess.run([str(root / "bin" / "sync-rebuilds"), *args], env=env, capture_output=True, text=True, timeout=60, check=False)

    def pkgrel_of(self, pkgdir: Path) -> str:
        for line in (pkgdir / "PKGBUILD").read_text(encoding="utf-8").splitlines():
            if line.startswith("pkgrel="):
                return line.split("=", 1)[1]
        raise AssertionError("pkgrel not found")

    def meta_of(self, pkgdir: Path) -> dict:
        return json.loads((pkgdir / ".omarchy" / "package.json").read_text(encoding="utf-8"))

    def test_partial_fresh_unchanged_and_utf8_metadata(self) -> None:
        root = self.make_root("basic")
        p_part = self.add_pkg(root, "t-partial", "1", {"source": "local", "note": "café — ok", "rebuild_on": ["dep-a", "dep-b"], "rebuilt_against": {"dep-a": "1-1"}})
        p_fresh = self.add_pkg(root, "t-fresh", "1", {"source": "local", "rebuild_on": ["dep-a"]})
        p_curr = self.add_pkg(root, "t-current", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "1-1"}})
        self.stub_pacman(root, {"dep-a": "1-1", "dep-b": "2-2"})
        self.stub_curl(root)
        res = self.run_sync(root, extra_env={"OMARCHY_PUBLISHED_BASE_URL": "", "OMARCHY_ALARM_BASE_URL": ""})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.pkgrel_of(p_part), "2")
        self.assertIn("café — ok", (p_part / ".omarchy" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(self.meta_of(p_part)["rebuilt_against"]["x86_64"]["dep-b"], "2-2")
        self.assertEqual(self.pkgrel_of(p_fresh), "2")
        self.assertEqual(self.pkgrel_of(p_curr), "1")

    def test_pin_rewriting_special_names_epochs_and_scoping(self) -> None:
        root = self.make_root("pins")
        extra = (
            "pkgdesc=\"$(printf '%s' Example)\"{depends=ignored} # ${pkgver}; depends=(\"demo\")\n"
            "# example \\\n# depends=('old-dep')\n_v=path\\\\\n# depends=('old-dep')\n_v=path\\\\ \\\n# depends=('old-dep')\npkgdesc=\"$(printf '%s' 'Use case')\" # depends=('demo')\npkgdesc=\"Example \\\\`printf '%s' Example`\" # depends=('demo')\npkgdesc=\"Example\" # previously depends=(\"dep-a=1.0\")\npkgdesc='Example of [[';# depends=('demo')\ndepends=('dep-a>=1.0' 'python-foo=1.0' 'libva.so=2' 'prefix-''dep-a=1.0')\n"
            "depends_x86_64=(\n"
            "  'dep-a=1.0' # keep comment with ) inside\n"
            '  "libstdc++=15.1.1-1"\n'
            "  gtkmm-4.0=4.16.0\n"
            "  'ffmpeg=1:8.0'\n"
            "  'zero-ep=0.9~rc1'\n"
            "  'dep-b'\n"
            ")\n"
            "depends_x86_64+=('dep-a=1.0-1') # note; depends=('ignored') \\\n"
            "depends_aarch64=('dep-a=1.0')\nbuild() {\n  printf '%s' '(('; cat <<$'EOF'; ((\n    (_x = ((1 + 2))) +\n    EOF\n  ))\ndepends_x86_64=('dep-a=1.0')\nEOF\n  printf '%s' \"lit <<FAKE \\\"\nend\"\n}\npackage() {\n  [[ $pkgver =~ ^((0|1)\\.[0-9]+)$ ]]; (( _b = ((1 + 2)) << 1 )); read -r _v <<< \"$pkgver\"\n  depends_x86_64+=('dep-a=1.0')\n  depends+=(\"$pkgbase=$pkgver-$pkgrel\" \"${pkgbase}-sub=${pkgver}-${pkgrel}\")\n}\n"
        )
        pkg = self.add_pkg(root, "t-pins", "1", {"source": "local", "rebuild_on": ["dep-a", "libstdc++", "gtkmm-4.0", "ffmpeg", "zero-ep"]}, arches="x86_64 aarch64", extra=extra)
        self.stub_pacman(root, {"dep-a": "2.0-3", "libstdc++": "16.2.1+r23-2", "gtkmm-4.0": "4.18.0-1", "ffmpeg": "2:9.1-2", "zero-ep": "0:1.0~rc2-1"})
        self.stub_curl(root)
        res = self.run_sync(root, arches="x86_64")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        pb = (pkg / "PKGBUILD").read_text(encoding="utf-8")
        for expected in (
            "'dep-a>=1.0' 'python-foo=1.0' 'libva.so=2' 'prefix-''dep-a=1.0'",
            "'dep-a=2.0' # keep comment with ) inside",
            '"libstdc++=16.2.1+r23-2"',
            "gtkmm-4.0=4.18.0",
            "'ffmpeg=2:9.1'",
            "'zero-ep=1.0~rc2'",
            "depends_x86_64+=('dep-a=2.0-3') # note; depends=('ignored') \\",
            "depends_aarch64=('dep-a=1.0')",
            "  ))\ndepends_x86_64=('dep-a=1.0')\nEOF",
            "depends_x86_64+=('dep-a=2.0')",
            'depends+=("$pkgbase=$pkgver-$pkgrel" "${pkgbase}-sub=${pkgver}-${pkgrel}")',
        ):
            self.assertIn(expected, pb)

    def test_shared_depends_agreement_and_conflict(self) -> None:
        root = self.make_root("shared-pins")
        p_ok = self.add_pkg(root, "t-agree", "1", {"source": "local", "rebuild_on": ["dep-a"]}, arches="x86_64 aarch64", extra="depends=('dep-a=1.0')\n")
        p_bad = self.add_pkg(root, "t-conflict", "1", {"source": "local", "rebuild_on": ["dep-a"]}, arches="x86_64 aarch64", extra="depends=('dep-a=1.0-1')\n")
        self.stub_pacman(root, {"dep-a": "2.0-1"})
        self.stub_curl(root, alarm={"dep-a": "2.0-2"})
        self.assertEqual(self.run_sync(root, arches="x86_64 aarch64").returncode, 1)
        self.assertEqual(self.pkgrel_of(p_ok), "2")
        self.assertIn("depends=('dep-a=2.0')", (p_ok / "PKGBUILD").read_text(encoding="utf-8"))
        self.assertEqual(self.pkgrel_of(p_bad), "1")
        self.assertNotIn("rebuilt_against", self.meta_of(p_bad))
        self.assertEqual(self.run_sync(root, "t-conflict", arches="x86_64").returncode, 1)

    def test_fail_closed_broken_pkgbuild_floor_dynamic_and_metadata(self) -> None:
        root = self.make_root("fail-closed")
        self.add_pkg(root, "t-bad-json", "1", '{"source":"local","rebuild_on":["dep-a"')
        self.add_pkg(root, "t-bad-utf8", "1", b'\xff\xfe{"source":"local"}\n')
        p_good = self.add_pkg(root, "t-good", "1", {"source": "local", "rebuild_on": ["dep-a"]})
        p_floor = self.add_pkg(root, "t-floor", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "0-0"}})
        p_dyn = self.add_pkg(root, "t-dyn", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra='_pin="dep-a=1.0"\ndepends=("$_pin")\n')
        p_inline = self.add_pkg(root, "t-inline", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra='package() {\n  [[ $_l == *([[:space:]])#* ]] && depends+=("dep-a=1.0")\n}\n')
        p_syntax = self.add_pkg(root, "t-syntax", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="package() { (\n")
        p_fn_dyn = self.add_pkg(root, "t-fn-dyn", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra='package() {\n  local _pin="dep-a=1.0"\n  depends+=("${_pin:-${_dep}>=1.0}")\n}\n')
        p_semi_rel = self.add_pkg(root, "t-semi", "1; depends=('dep-a=1.0')", {"source": "local", "rebuild_on": ["dep-a"]})
        p_brace = self.add_pkg(root, "t-brace", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="package() { depends+=('dep-a=1.0'); }\n")
        p_idx = self.add_pkg(root, "t-idx", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="depends=('other')\npackage() {\n  depends[${#depends[@]}]='dep-a=1.0'\n}\n")
        p_cat = self.add_pkg(root, "t-cat", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra='package() {\n  depends+=(dep-a="1.0")\n}\n')
        p_qdyn = self.add_pkg(root, "t-qdyn", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="""package() {\n  depends+=("other=$(printf " dep-a=1.0 ")" 'dep-a=1.0')\n}\n""")
        p_sub = self.add_pkg(root, "t-sub", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="package() {\n  depends+=(foo=$(echo 1) 'dep-a=1.0')\n}\n")
        p_elem = self.add_pkg(root, "t-elem", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="package() {\n  depends+=([5]='dep-a=1.0')\n}\n")
        p_esc = self.add_pkg(root, "t-esc", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="depends=('other')\npackage() {\n  printf %s it\\ isn\\'t; depends[0]='dep-a=1.0'\n}\n")
        p_esc2 = self.add_pkg(root, "t-esc2", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="depends=('other')\npackage() {\n  printf %s foo\\ \\ #lit; depends[0]='dep-a=1.0'\n}\n")
        p_hash = self.add_pkg(root, "t-hash", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="depends=(dep-a=1.0#lit${_s})\n")
        p_qsub = self.add_pkg(root, "t-qsub", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="""package() {\n  _v="$(printf '%s' sample | tr -d ')"')"\n  cat <<EOF\nit's\ndepends_x86_64=(dep-a=1.0)\nEOF\n}\n""")
        p_arith_d = self.add_pkg(root, "t-arith-d", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra='package() {\n  [[ ${pkgver// #/_} == 1.0 ]] && depends+=("dep-a=1.0")\n}\n')
        p_ml = self.add_pkg(root, "t-ml", "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra="build() {\n  printf '%s' $'it\\'s\ndepends_x86_64=(dep-a=1.0)\n'\n  # don't\n}\n")
        extra_bad = [self.add_pkg(root, n, "1", {"source": "local", "rebuild_on": ["dep-a"]}, extra=e) for n, e in (
            ("t-qhash", 'package() {\n  _v="(v1) $(printf \'%s)\' "issue #1")"; depends+=("dep-a=1.0")\n}\n'), ("t-rehash", 'package() {\n  [[ $_l =~ ^(#|$) ]] || depends+=("dep-a=1.0")\n}\n'),
            ("t-pexp", "package() {\n  _v=${_u:-\n#lit}; depends+=('dep-a=1.0')\n}\n"), ("t-paramq", 'package() {\n  _v="${_x:-"issue #1"}"; depends+=("dep-a=1.0")\n}\n'),
            ("t-caseq", 'package() {\n  _v="$(case $x in a) echo "issue #1";; esac)"; depends+=("dep-a=1.0")\n}\n'), ("t-hamb", 'package() {\n  _v="$(printf \'%s\' "issue #1")"; cat <<EOF\ndepends_x86_64=(dep-a=1.0)\nEOF\n}\n'),
            ("t-qcont", "package() {\n  _v=\"path\"\\\n#lit; depends+=('dep-a=1.0')\n}\n"), ("t-casehd", 'package() {\n  _v="$(case $x in a) echo "issue #1";; esac)"; cat <<EOF\ndepends_x86_64=(dep-a=1.0)\nEOF\n}\n'),
            ("t-selfpin", 'package() {\n  local pkgbase_dep="dep-a"\n  depends+=("$pkgbase_dep=$pkgver-$pkgrel")\n}\n'),
        )]
        p_bad_aur = self.add_pkg(root, "t-bad-aur", "1", {"source": "aur", "pkgrel": 2, "rebuild_on": ["dep-a"]})
        self.stub_pacman(root, {"dep-a": "2.0-1"})
        self.stub_curl(root, published={"t-floor": "2.0-1"})
        self.assertEqual(self.run_sync(root).returncode, 1)
        self.assertEqual(self.pkgrel_of(p_good), "2")
        self.assertEqual(self.pkgrel_of(p_floor), "1")
        self.assertEqual(self.meta_of(p_floor)["rebuilt_against"]["dep-a"], "0-0")
        for p in (p_dyn, p_inline, p_syntax, p_fn_dyn, p_bad_aur, p_brace, p_idx, p_cat, p_qdyn, p_sub, p_elem, p_esc, p_esc2, p_hash, p_qsub, p_arith_d, p_ml, *extra_bad):
            self.assertEqual(self.pkgrel_of(p), "1")
            self.assertNotIn("rebuilt_against", self.meta_of(p))
        self.assertEqual(self.pkgrel_of(p_semi_rel), "1; depends=('dep-a=1.0')")
        self.assertNotIn("rebuilt_against", self.meta_of(p_semi_rel))
        # Broken single target and broken carried trigger must fail closed (never exit 0).
        self.assertEqual(self.run_sync(root, "t-syntax").returncode, 1)
        root_c = self.make_root("broken-carried")
        self.add_pkg(root_c, "t-carried", "1", {"source": "local"}, extra="package() { (\n")
        p_dep = self.add_pkg(root_c, "t-dep", "1", {"source": "local", "rebuild_on": ["t-carried"]})
        self.stub_pacman(root_c, {"t-carried": "2.0-1"})
        self.stub_curl(root_c)
        self.assertEqual(self.run_sync(root_c).returncode, 1)
        self.assertEqual(self.pkgrel_of(p_dep), "1")

    def test_atomic_rollback_with_prestaged_backup(self) -> None:
        root = self.make_root("rollback")
        pkg = self.add_pkg(root, "t-roll", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"x86_64": {"dep-a": "1.0-1"}}}, extra="depends_x86_64=('dep-a=1.0')\n")
        orig_pb = (pkg / "PKGBUILD").read_text(encoding="utf-8")
        orig_meta = (pkg / ".omarchy" / "package.json").read_text(encoding="utf-8")
        real_replace, calls = os.replace, {"n": 0}

        def fail_second(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated disk error")
            return real_replace(src, dst)

        with mock.patch.object(MOD.os, "replace", side_effect=fail_second), \
             mock.patch.object(MOD, "_write_staged", wraps=MOD._write_staged) as write_spy, \
             self.assertRaises(OSError):
            MOD.apply_package_update(pkg, "2", {"x86_64": {"dep-a": "2.0-1"}}, ["x86_64"], self.meta_of(pkg), None)
        # Backup was staged before either rename (4 staged writes: pb, baseline, backup, meta; none during rollback).
        self.assertEqual(write_spy.call_count, 4)
        self.assertEqual((pkg / "PKGBUILD").read_text(encoding="utf-8"), orig_pb)
        self.assertEqual((pkg / ".omarchy" / "package.json").read_text(encoding="utf-8"), orig_meta)
        self.assertEqual([p.name for p in (*pkg.iterdir(), *(pkg / ".omarchy").iterdir()) if "sync-rebuilds" in p.name], [])

    def test_aur_suffix_and_multiarch(self) -> None:
        root = self.make_root("aur-multi")
        p_aur = self.add_pkg(root, "t-aur", "3", {"source": "aur", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "0-0"}})
        p_multi = self.add_pkg(root, "t-multi", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "1-1"}}, arches="x86_64 aarch64")
        p_x86 = self.add_pkg(root, "t-x86", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"dep-a": "1-1"}}, arches="x86_64")
        p_arm = self.add_pkg(root, "t-arm", "1", {"source": "local", "rebuild_on": ["dep-a"], "rebuilt_against": {"aarch64": {"dep-a": "1-1"}}}, arches="aarch64")
        self.stub_pacman(root, {"dep-a": "1-1"})
        self.stub_curl(root, alarm={"dep-a": "2-1"})
        res = self.run_sync(root, arches="")  # Empty CI_ARCHES falls back to default arches.
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.pkgrel_of(p_aur), "3.1")
        self.assertEqual(self.meta_of(p_aur)["pkgrel"]["suffix"], 1)
        self.assertEqual(self.pkgrel_of(p_multi), "2")
        self.assertEqual(self.meta_of(p_multi)["rebuilt_against"], {"x86_64": {"dep-a": "1-1"}, "aarch64": {"dep-a": "2-1"}})
        self.assertEqual(self.pkgrel_of(p_x86), "1")
        self.assertEqual(self.pkgrel_of(p_arm), "2")

        root2 = self.make_root("arm-only")
        p_arm_only = self.add_pkg(root2, "t-arm-only", "1", {"source": "local", "rebuild_on": ["dep-a"]}, arches="x86_64 aarch64")
        self.stub_pacman(root2, {})
        self.stub_curl(root2, alarm={"dep-a": "2-1"})
        self.assertEqual(self.run_sync(root2, arches="aarch64").returncode, 0)
        self.assertNotIn("x86_64", self.meta_of(p_arm_only)["rebuilt_against"])
        self.assertEqual(self.meta_of(p_arm_only)["rebuilt_against"]["aarch64"]["dep-a"], "2-1")
        # Second-arch published floor mismatch must refuse the bump even if first arch clears.
        root3 = self.make_root("arch-floor")
        p_af = self.add_pkg(root3, "t-af", "1", {"source": "local", "rebuild_on": ["dep-a"]}, arches="x86_64 aarch64", extra='[[ $CARCH == x86_64 ]] && pkgver=2.0 || pkgver=1.0\n')
        self.stub_pacman(root3, {"dep-a": "2-1"})
        self.stub_curl(root3, channels={("edge", "x86_64"): {"t-af": "2.0-1"}, ("edge", "aarch64"): {"t-af": "1.0-5"}}, alarm={"dep-a": "2-1"})
        r3 = self.run_sync(root3, arches="x86_64 aarch64")
        self.assertEqual(r3.returncode, 1)
        self.assertIn("published aarch64 1.0-5", r3.stdout)
        self.assertEqual(self.pkgrel_of(p_af), "1")

    def test_carried_triggers_and_epochs(self) -> None:
        root = self.make_root("carried")
        self.add_pkg(root, "t-carried", "1.1", {"source": "local"}, pkgver="0.15.1", arches="aarch64")
        p_linked = self.add_pkg(
            root, "t-linked", "3",
            {"source": "local", "rebuild_on": ["t-carried"], "rebuilt_against": {"x86_64": {"t-carried": "0.15.1-1"}, "aarch64": {"t-carried": "0.15.0-2"}}},
            arches="x86_64 aarch64",
        )
        self.stub_pacman(root, {"t-carried": "0.15.1-1"})
        self.stub_curl(root, channels={("edge", "aarch64"): {"t-carried": "0.15.1-1.1"}}, alarm={"t-carried": "0.15.1-1"})
        self.assertEqual(self.run_sync(root, arches=None).returncode, 0)
        self.assertEqual(self.pkgrel_of(p_linked), "4")
        self.assertEqual(self.meta_of(p_linked)["rebuilt_against"], {"x86_64": {"t-carried": "0.15.1-1"}, "aarch64": {"t-carried": "0.15.1-1.1"}})
        self.assertEqual(self.run_sync(root, arches=None).returncode, 0)
        self.assertEqual(self.pkgrel_of(p_linked), "4")

        (root / "pkgbuilds" / "t-carried" / "PKGBUILD").write_text("pkgname=t-carried\npkgver=0.15.1\npkgrel=1.2\narch=(aarch64)\n", encoding="utf-8")
        self.assertEqual(self.run_sync(root, arches="aarch64").returncode, 0)
        self.assertEqual(self.pkgrel_of(p_linked), "4")

        (root / "stub" / "omarchy-edge-aarch64.db.tar.zst").write_text("corrupt\n", encoding="utf-8")
        self.assertEqual(self.run_sync(root, arches="aarch64").returncode, 1)
        self.assertEqual(self.pkgrel_of(p_linked), "4")

        self.assertEqual(MOD.format_carried_version(MOD.RecipeFields("", "0.15.1", "1.1", ("aarch64",))), "0.15.1-1.1")
        self.assertEqual(MOD.format_carried_version(MOD.RecipeFields("0", "0.15.1", "1.1", ("aarch64",))), "0.15.1-1.1")
        self.assertEqual(MOD.format_carried_version(MOD.RecipeFields("2", "0.15.1", "1.1", ("aarch64",))), "2:0.15.1-1.1")

    def test_aurora_module_rebuild(self) -> None:
        root = self.make_root("aurora")
        name = "omvm-uid1-provider"
        module = root / "pkgbuilds" / name
        shutil.copytree(ROOT / "pkgbuilds" / name, module)
        rel = MOD.bump_pkgrel(self.pkgrel_of(module))
        self.add_pkg(root, "linux-aurora", "3", {"source": "local"}, pkgver="99.0", arches="aarch64")
        versions = {"linux-aurora": "99.0-3"}
        self.stub_curl(root, channels={("edge", "aarch64"): versions}, alarm={})
        result = self.run_sync(root, name, arches="aarch64")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.pkgrel_of(module), rel)
        self.assertEqual(self.meta_of(module)["rebuilt_against"], {"aarch64": versions})
        lines = MOD._srcinfo_lines(module, module / "PKGBUILD", "aarch64")
        self.assertIn("depends = linux-aurora=99.0-3", lines)
        self.assertIn("makedepends = linux-aurora-headers=99.0-3", lines)
        self.assertEqual(self.run_sync(root, name, arches="aarch64").returncode, 0)
        self.assertEqual(self.pkgrel_of(module), rel)

    def test_reject_unpaired_headers_and_other_build_dependencies(self) -> None:
        current = {"aarch64": {"linux-aurora": "2-1"}}
        for dep, before, after, runtime in (
            ("linux-aurora-headers", "1-1", "2-1", "1-1"),
            ("linux-aurora-headers", "1-1", "3-1", "2-1"),
            ("linux-aurora-headers", "0-1", "2-1", "2-1"),
            ("clang", "1-1", "2-1", "2-1"),
        ):
            old = ["depends = linux-aurora=1-1", f"makedepends = {dep}={before}"]
            new = [f"depends = linux-aurora={runtime}", f"makedepends = {dep}={after}"]
            with self.subTest(dep=dep, before=before, after=after, runtime=runtime):
                with self.assertRaises(MOD.SyncError) as error:
                    MOD._check_srcinfo_diff("aarch64", old, new, current)
                self.assertEqual(
                    str(error.exception),
                    f"Rewritten PKGBUILD unexpectedly changed aarch64 metadata: {old[1]!r} -> {new[1]!r}",
                )

    def test_real_pkgbuilds_rewrite_and_validate(self) -> None:
        checked = 0
        for name in ("omarchy-hyprland-titlebars", "omarchy-mlx", "linux-omarchy-dtbs", "linux-omarchy-efi-signed", "hyprland", "sunshine"):
            src = ROOT / "pkgbuilds" / name
            if not (src / "PKGBUILD").is_file():
                continue
            dst = self.tmp / "real" / name
            shutil.copytree(src, dst)
            meta = self.meta_of(dst)
            arches = [a for a in MOD.VALID_ARCHES if MOD.package_supports_arch(dst, a)]
            fields = MOD.read_pkgbuild_fields(dst, arches[0])
            assert fields is not None
            next_rel = MOD.bump_pkgrel(fields.pkgrel)
            assert next_rel is not None
            MOD.apply_package_update(dst, next_rel, {a: {t: "99.0.0-1" for t in meta["rebuild_on"]} for a in arches}, arches, meta, None)
            self.assertEqual(self.pkgrel_of(dst), next_rel)
            if name == "omarchy-hyprland-titlebars":
                pb = (dst / "PKGBUILD").read_text(encoding="utf-8")
                self.assertIn("depends_x86_64=('hyprland=99.0.0')", pb)
                self.assertIn("depends_aarch64=('hyprland=99.0.0')", pb)
            checked += 1
        self.assertGreater(checked, 0)

    def test_cli_help_and_unknown_option(self) -> None:
        self.assertEqual(subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30, check=False).returncode, 0)
        self.assertEqual(subprocess.run([str(SCRIPT), "--bogus"], capture_output=True, text=True, timeout=30, check=False).returncode, 1)



    def test_rebuild_in_pr_skipped_by_default_and_bumped_with_in_pr(self) -> None:
        root = self.make_root("in-pr-mode")
        self.add_pkg(root, "linux-omarchy-aarch64", "19", {"source": "local"}, pkgver="7.3.8", arches="aarch64",
                     extra="pkgbase=linux-omarchy-aarch64\npkgname=(linux-omarchy linux-omarchy-headers)\n")
        self.add_pkg(root, "linux-omarchy-dtbs", "176",
                     {"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": True, "rebuilt_against": {"aarch64": {"linux-omarchy-aarch64": "7.3.8-18"}}},
                     pkgver="7.3", arches="aarch64")
        self.add_pkg(root, "linux-omarchy-efi-signed", "24",
                     {"source": "local", "rebuild_on": ["linux-omarchy-aarch64", "linux-omarchy-dtbs"], "rebuild_in_pr": True,
                      "rebuilt_against": {"aarch64": {"linux-omarchy-aarch64": "7.3.8-18", "linux-omarchy-dtbs": "7.3-176"}}},
                     pkgver="7.3", arches="aarch64")
        self.stub_pacman(root, {})
        self.stub_curl(root, channels={
            ("edge", "aarch64"): {"linux-omarchy-aarch64": "7.3.8-19", "linux-omarchy-dtbs": "7.3-176", "linux-omarchy-efi-signed": "7.3-24"},
            ("stable", "aarch64"): {"linux-omarchy-aarch64": "7.3.8-18", "linux-omarchy-dtbs": "7.3-175", "linux-omarchy-efi-signed": "7.3-23"},
        })
        self.assertEqual(self.run_sync(root, arches="aarch64").returncode, 0)
        self.assertEqual((self.pkgrel_of(root / "pkgbuilds/linux-omarchy-dtbs"), self.pkgrel_of(root / "pkgbuilds/linux-omarchy-efi-signed")), ("176", "24"))
        r_exp = self.run_sync(root, "linux-omarchy-efi-signed", arches="aarch64")
        self.assertNotEqual(r_exp.returncode, 0)
        self.assertIn("--in-pr", r_exp.stdout + r_exp.stderr)

        curl_stub = root / "bin/curl"
        curl_stub.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        curl_stub.chmod(0o755)
        r_inpr = self.run_sync(root, "--in-pr", arches="aarch64")
        self.assertEqual(r_inpr.returncode, 0, r_inpr.stdout + r_inpr.stderr)
        self.assertEqual((self.pkgrel_of(root / "pkgbuilds/linux-omarchy-dtbs"), self.pkgrel_of(root / "pkgbuilds/linux-omarchy-efi-signed")), ("177", "25"))
        self.assertEqual(self.meta_of(root / "pkgbuilds/linux-omarchy-efi-signed")["rebuilt_against"],
                         {"aarch64": {"linux-omarchy-aarch64": "7.3.8-19", "linux-omarchy-dtbs": "7.3-177"}})
        r_noop = self.run_sync(root, "--in-pr", "linux-omarchy-dtbs", "linux-omarchy-dtbs", arches="aarch64")
        self.assertEqual(r_noop.returncode, 0, r_noop.stdout + r_noop.stderr)
        self.assertEqual((self.pkgrel_of(root / "pkgbuilds/linux-omarchy-dtbs"), self.pkgrel_of(root / "pkgbuilds/linux-omarchy-efi-signed")), ("177", "25"))

    def test_shadowed_package_lifts_pkgrel_and_rejects_stale_pkgver(self) -> None:
        root = self.make_root("shadowed")
        # Fractional pkgrel behind official pkgrel at same pkgver (e.g. aquamarine 0.16.0-1.7 vs extra 0.16.0-2):
        p_aq = self.add_pkg(
            root, "aquamarine", "1.7",
            {"source": "local", "rebuild_on": ["libdisplay-info"], "rebuilt_against": {"x86_64": {"libdisplay-info": "0.3.0-1"}, "aarch64": {"libdisplay-info": "0.3.0-1"}}},
            pkgver="0.16.0", arches="x86_64 aarch64",
        )
        # Integer pkgrel equal to official pkgrel at same pkgver -> lifts strictly above (1 -> 3).
        p_int = self.add_pkg(
            root, "t-shadow-int", "1",
            {"source": "local", "rebuild_on": ["libdisplay-info"], "rebuilt_against": {"x86_64": {"libdisplay-info": "0.3.0-1"}}},
            pkgver="1.0", arches="x86_64",
        )
        # Shadowed package behind official pkgver (e.g. wlroots0.20 0.20.2-1.3 vs extra 0.20.3-2):
        # fails cleanly instead of bumping to a doomed 0.20.2-1.4, without blocking healthy siblings.
        p_wlr = self.add_pkg(
            root, "wlroots0.20", "1.3",
            {"source": "local", "rebuild_on": ["libdisplay-info"], "rebuilt_against": {"x86_64": {"libdisplay-info": "0.3.0-1"}, "aarch64": {"libdisplay-info": "0.3.0-1"}}},
            pkgver="0.20.2", arches="x86_64 aarch64",
        )
        self.stub_pacman(root, {
            "libdisplay-info": "0.4.0-1",
            "aquamarine": "0.16.0-2",
            "t-shadow-int": "1.0-2",
            "wlroots0.20": "0.20.3-2",
        })
        self.stub_curl(
            root,
            channels={
                ("edge", "x86_64"): {"aquamarine": "0.16.0-1.7", "t-shadow-int": "1.0-1", "wlroots0.20": "0.20.2-1.3"},
                ("edge", "aarch64"): {"aquamarine": "0.16.0-1.7", "wlroots0.20": "0.20.2-1.3"},
            },
            alarm={"libdisplay-info": "0.3.0-1", "aquamarine": "0.16.0-1", "wlroots0.20": "0.20.3-1"},
        )
        res = self.run_sync(root, arches="x86_64 aarch64")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual(self.pkgrel_of(p_aq), "2.1")
        self.assertEqual(self.meta_of(p_aq)["rebuilt_against"]["x86_64"]["libdisplay-info"], "0.4.0-1")
        self.assertEqual(self.pkgrel_of(p_int), "3")
        self.assertEqual(self.pkgrel_of(p_wlr), "1.3")
        self.assertIn("behind official 0.20.3-2", res.stdout)
        self.assertIn("Updated: 2", res.stdout)
        self.assertIn("Failed: 1", res.stdout)

        # Official ARM split package whose %BASE% matches our pkgname (but %NAME% does not)
        # must not be treated as shadowing our package.
        root2 = self.make_root("shadowed-arm-pkgbase")
        p_split = self.add_pkg(
            root2, "foo", "1.1",
            {"source": "local", "rebuild_on": ["libdisplay-info"], "rebuilt_against": {"aarch64": {"libdisplay-info": "0.3.0-1"}}},
            pkgver="1.0", arches="aarch64",
        )
        self.stub_pacman(root2, {})
        self.stub_curl(root2, alarm={"libdisplay-info": "0.4.0-1"})
        # Add a split package entry in alarm-extra.db with %NAME%=foo-docs, %BASE%=foo, %VERSION%=9.9-1.
        extra_d = root2 / "stub" / "alarm-extra.d" / "foo-docs-9.9-1"
        extra_d.mkdir(parents=True)
        (extra_d / "desc").write_text(
            "%FILENAME%\nfoo-docs-9.9-1-any.pkg.tar.zst\n\n%NAME%\nfoo-docs\n\n%BASE%\nfoo\n\n%VERSION%\n9.9-1\n",
            encoding="utf-8",
        )
        subprocess.run(["tar", "-z", "-cf", str(root2 / "stub" / "alarm-extra.db"), "-C", str(root2 / "stub" / "alarm-extra.d"), "."], check=True, timeout=30)
        res2 = self.run_sync(root2, arches="aarch64")
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(self.pkgrel_of(p_split), "1.2")

        # Tracked AUR package lifted across an integer pkgrel boundary preserves base via pkgrel.offset.
        root3 = self.make_root("shadowed-aur-offset")
        p_aur_lift = self.add_pkg(
            root3, "t-aur-shadow", "2.7",
            {"source": "aur", "pkgrel": {"suffix": 7, "offset": 1}, "rebuild_on": ["libdisplay-info"], "rebuilt_against": {"x86_64": {"libdisplay-info": "0.3.0-1"}}},
            pkgver="1.0", arches="x86_64",
        )
        self.stub_pacman(root3, {"libdisplay-info": "0.4.0-1", "t-aur-shadow": "1.0-4"})
        self.stub_curl(root3, channels={("edge", "x86_64"): {"t-aur-shadow": "1.0-2.7"}})
        res3 = self.run_sync(root3, arches="x86_64")
        self.assertEqual(res3.returncode, 0, res3.stdout + res3.stderr)
        self.assertEqual(self.pkgrel_of(p_aur_lift), "4.1")
        self.assertEqual(self.meta_of(p_aur_lift)["pkgrel"], {"suffix": 1, "offset": 3})

    def test_split_depends_clear_still_bumps_and_rewrites_pins(self) -> None:
        root = self.make_root("split-clear")
        pinned = self.add_pkg(
            root, "t-split", "1",
            {"source": "local", "rebuild_on": ["libtsm"], "rebuilt_against": {"x86_64": {"libtsm": "4.8.0-1"}}},
        )
        (pinned / "PKGBUILD").write_text(
            "pkgbase=t-split\n"
            "pkgname=(t-split t-split-data)\n"
            "pkgver=1.0\n"
            "pkgrel=1\n"
            "arch=(x86_64)\n"
            "depends=('libtsm=4.8.0-1')\n"
            "package_t-split() {\n"
            "  depends+=(t-split-data)\n"
            "}\n"
            "package_t-split-data() {\n"
            "  depends=()\n"
            "}\n",
            encoding="utf-8",
        )
        arch_clear = self.add_pkg(
            root, "t-arch", "1",
            {"source": "local", "rebuild_on": ["libtsm"], "rebuilt_against": {"x86_64": {"libtsm": "4.8.0-1"}}},
        )
        (arch_clear / "PKGBUILD").write_text(
            "pkgbase=t-arch\n"
            "pkgname=(t-arch t-arch-data)\n"
            "pkgver=1.0\n"
            "pkgrel=1\n"
            "arch=(x86_64)\n"
            "depends=(libtsm)\n"
            "package_t-arch() {\n"
            "  depends_x86_64=('libtsm=4.8.0-1')\n"
            "}\n"
            "package_t-arch-data() {\n"
            "  depends_x86_64=()\n"
            "}\n",
            encoding="utf-8",
        )
        self.stub_pacman(root, {"libtsm": "4.8.1-1"})
        self.stub_curl(root)
        res = self.run_sync(root)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        pinned_text = (pinned / "PKGBUILD").read_text(encoding="utf-8")
        self.assertEqual(self.pkgrel_of(pinned), "2")
        self.assertIn("depends=('libtsm=4.8.1-1')", pinned_text)
        self.assertIn("depends=()", pinned_text)
        self.assertEqual(self.meta_of(pinned)["rebuilt_against"]["x86_64"]["libtsm"], "4.8.1-1")
        arch_text = (arch_clear / "PKGBUILD").read_text(encoding="utf-8")
        self.assertEqual(self.pkgrel_of(arch_clear), "2")
        self.assertIn("depends_x86_64=('libtsm=4.8.1-1')", arch_text)
        self.assertIn("depends_x86_64=()", arch_text)
        self.assertEqual(self.meta_of(arch_clear)["rebuilt_against"]["x86_64"]["libtsm"], "4.8.1-1")

    def test_blank_depends_beside_a_real_entry_still_fails(self) -> None:
        root = self.make_root("empty-dep")
        pkgbase_blank = self.add_pkg(root, "t-base-blank", "1", {"source": "local", "rebuild_on": ["libtsm"]})
        (pkgbase_blank / "PKGBUILD").write_text(
            "pkgname=t-base-blank\npkgver=1.0\npkgrel=1\narch=(x86_64)\ndepends=('libtsm' '')\n",
            encoding="utf-8",
        )
        split_blank = self.add_pkg(root, "t-split-blank", "1", {"source": "local", "rebuild_on": ["libtsm"]})
        (split_blank / "PKGBUILD").write_text(
            "pkgbase=t-split-blank\n"
            "pkgname=(t-split-blank t-split-blank-data)\n"
            "pkgver=1.0\n"
            "pkgrel=1\n"
            "arch=(x86_64)\n"
            "depends=(libtsm)\n"
            "package_t-split-blank-data() {\n"
            "  depends=('foo' '')\n"
            "}\n",
            encoding="utf-8",
        )
        self.stub_pacman(root, {"libtsm": "4.8.1-1"})
        self.stub_curl(root)
        res = self.run_sync(root)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("Empty dependency entry in depends", res.stdout + res.stderr)
        for pkg in (pkgbase_blank, split_blank):
            self.assertEqual(self.pkgrel_of(pkg), "1")
            self.assertNotIn("rebuilt_against", self.meta_of(pkg))

    def test_split_lone_empty_depends_string_fails(self) -> None:
        root = self.make_root("split-empty-str")
        split_empty = self.add_pkg(root, "t-split-empty", "1", {"source": "local", "rebuild_on": ["libtsm"]})
        (split_empty / "PKGBUILD").write_text(
            "pkgbase=t-split-empty\n"
            "pkgname=(t-split-empty t-split-empty-data)\n"
            "pkgver=1.0\n"
            "pkgrel=1\n"
            "arch=(x86_64)\n"
            "depends=(libtsm)\n"
            "package_t-split-empty-data() {\n"
            "  depends=('')\n"
            "}\n",
            encoding="utf-8",
        )
        arch_empty = self.add_pkg(root, "t-arch-empty", "1", {"source": "local", "rebuild_on": ["libtsm"]})
        (arch_empty / "PKGBUILD").write_text(
            "pkgbase=t-arch-empty\n"
            "pkgname=(t-arch-empty t-arch-empty-data)\n"
            "pkgver=1.0\n"
            "pkgrel=1\n"
            "arch=(x86_64)\n"
            "depends=(libtsm)\n"
            "package_t-arch-empty-data() {\n"
            "  depends_x86_64=('')\n"
            "}\n",
            encoding="utf-8",
        )
        self.stub_pacman(root, {"libtsm": "4.8.1-1"})
        self.stub_curl(root)
        res = self.run_sync(root)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("Empty dependency entry in depends", res.stdout + res.stderr)
        self.assertIn("Empty dependency entry in depends_x86_64", res.stdout + res.stderr)
        for pkg in (split_empty, arch_empty):
            self.assertEqual(self.pkgrel_of(pkg), "1")
            self.assertNotIn("rebuilt_against", self.meta_of(pkg))


    def test_retired_shadow_still_on_edge_waits_for_unpublish(self) -> None:
        root = self.make_root("retired-shadow-edge")
        cua = self.add_pkg(
            root,
            "t-cua",
            "48",
            {
                "source": "local",
                "rebuild_on": ["glibc"],
                "rebuilt_against": {"x86_64": {"glibc": "2.44+r95-1.1"}},
            },
        )
        # glibc recipe was removed from pkgbuilds/, official repo already moved to r118,
        # but edge/x86_64 omarchy.db still carries the retired shadow 2.44+r95-1.1.
        self.stub_pacman(root, {"glibc": "2.44+r118-1"})
        self.stub_curl(root, channels={("edge", "x86_64"): {"glibc": "2.44+r95-1.1"}})
        res = self.run_sync(root)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("still published on edge/x86_64", res.stdout + res.stderr)
        self.assertEqual(self.pkgrel_of(cua), "48")
        self.assertEqual(self.meta_of(cua)["rebuilt_against"]["x86_64"]["glibc"], "2.44+r95-1.1")

        # Unreadable edge DB fails closed instead of falling through to official repos.
        (root / "stub" / "omarchy-edge-x86_64.db.tar.zst").write_text("corrupt\n", encoding="utf-8")
        res_corrupt = self.run_sync(root)
        self.assertEqual(res_corrupt.returncode, 1, res_corrupt.stdout + res_corrupt.stderr)
        self.assertIn("Could not read the published edge/x86_64 database", res_corrupt.stdout + res_corrupt.stderr)
        self.assertEqual(self.pkgrel_of(cua), "48")

        # Once unpublish removes glibc from edge/x86_64, the rebuild proceeds against r118
        # even while stable/x86_64 still keeps the retired shadow.
        self.stub_curl(root, channels={("edge", "x86_64"): {}, ("stable", "x86_64"): {"glibc": "2.44+r95-1.1"}})
        res2 = self.run_sync(root)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertEqual(self.pkgrel_of(cua), "49")
        self.assertEqual(self.meta_of(cua)["rebuilt_against"]["x86_64"]["glibc"], "2.44+r118-1")

if __name__ == "__main__":
    unittest.main()
