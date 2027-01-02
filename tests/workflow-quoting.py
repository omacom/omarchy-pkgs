#!/usr/bin/env python3
"""Guard workflow package quoting, Basecamp curls, rclone pins, and lint labels."""
import hashlib, json, os, re, subprocess, sys, tempfile, zipfile
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent.parent

def check(cond, msg):
    if not cond:
        raise AssertionError(msg)

def step_run(wf_name, match):
    wf = yaml.safe_load((ROOT / ".github/workflows" / wf_name).read_text())
    runs = [s["run"] for j in wf["jobs"].values() for s in j.get("steps", []) if s.get("run") and match(s)]
    check(len(runs) == 1, f"{wf_name}: expected 1 matching step, got {len(runs)}")
    return runs[0]

def run_step(script, cwd, env):
    return subprocess.run(["bash", "--noprofile", "--norc", "-e", "-c", script], cwd=cwd, env=env, text=True, capture_output=True)

def check_runner_labels():
    declared = set(yaml.safe_load((ROOT / ".github/jactionlint.yaml").read_text())["self-hosted-runner"]["labels"])
    script = 'set -euo pipefail; shopt -s nullglob; source helpers/package-metadata.sh; for d in pkgbuilds/*/; do p=${d#pkgbuilds/}; p=${p%/}; package_runner "$p" x86_64; package_runner "$p" aarch64; done'
    lines = subprocess.run(["bash", "-c", script], cwd=ROOT, text=True, capture_output=True, check=True).stdout.splitlines()
    check(bool(lines), "no recipes probed under pkgbuilds/")
    for label in (l for line in lines for l in json.loads(line)):
        if label != "self-hosted" and not label.startswith("ubuntu-"):
            check(label in declared, f".github/jactionlint.yaml missing runner label {label!r}")

def check_basecamp_curls():
    steps = [
        (wf.name, s)
        for wf in sorted((ROOT / ".github/workflows").glob("*.yml"))
        for j in ((yaml.safe_load(wf.read_text()) or {}).get("jobs") or {}).values()
        for s in j.get("steps") or []
        if "BASECAMP_CHATBOT_URL" in (s.get("env") or {}) or "BASECAMP_CHATBOT_URL" in (s.get("run") or "")
    ]
    check(len(steps) >= 3, f"expected >=3 Basecamp webhook steps, found {len(steps)}")
    for name, step in steps:
        check(not step.get("continue-on-error"), f"{name}: Basecamp step sets continue-on-error")
        text = "\n".join(re.sub(r"(?:^|\s)#.*$", "", l) for l in (step.get("run") or "").splitlines())
        cmds = [c for c in re.sub(r"\\\n", " ", text).splitlines() if re.search(r"(?:^|\s)curl(?=\s)", c)]
        check(len(cmds) == 1 and len(re.findall(r"(?:^|\s)curl(?=\s)", cmds[0])) == 1, f"{name}: expected 1 curl command")
        cmd = cmds[0]
        check(re.search(r"(?:^|\s)(?:--fail(?:-with-body)?|-[A-Za-z]*f[A-Za-z]*)(?=\s|$)", cmd), f"{name}: curl missing fail flag")
        check(re.search(r"(?:^|\s)(?:--show-error|-[A-Za-z]*S[A-Za-z]*)(?=\s|$)", cmd), f"{name}: curl missing -S/--show-error")
        for flag in ("--connect-timeout", "--max-time"):
            m = re.search(rf"(?:^|\s){flag}(?:=|\s+)(\d+(?:\.\d+)?)(?=\s|$)", cmd)
            check(m and float(m.group(1)) > 0, f"{name}: curl missing positive {flag}")

def check_artifact_curls():
    cmds = []
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for j in ((yaml.safe_load(wf.read_text()) or {}).get("jobs") or {}).values():
            for s in j.get("steps") or []:
                text = "\n".join(re.sub(r"(?:^|\s)#.*$", "", l) for l in (s.get("run") or "").splitlines())
                for line in re.sub(r"\\\n", " ", text).splitlines():
                    if re.search(r"(?:^|[\s(`])curl(?=\s)", line) and ("/actions/artifacts" in line or "artifact.zip" in line):
                        cmds.append((wf.name, line))
    check(len(cmds) >= 4, f"expected >=4 artifact curl commands, found {len(cmds)}")
    for name, cmd in cmds:
        check(len(re.findall(r"(?:^|[\s(`])curl(?=\s)", cmd)) == 1, f"{name}: expected 1 curl per line")
        check(not re.search(r"(?:^|\s)--retry-all-errors(?=\s|$)", cmd), f"{name}: artifact curl must not use --retry-all-errors")
        m = re.search(r"(?:^|\s)--retry(?:=|\s+)(\d+)(?=\s|$)", cmd)
        check(m and int(m.group(1)) > 0, f"{name}: artifact curl missing positive integer --retry")
        m = re.search(r"(?:^|\s)--connect-timeout(?:=|\s+)(\d+(?:\.\d+)?)(?=\s|$)", cmd)
        check(m and float(m.group(1)) > 0, f"{name}: artifact curl missing positive --connect-timeout")

def check_publish_proof_scope():
    path = ROOT / ".github/workflows/publish.yml"
    text = path.read_text()
    workflow = yaml.safe_load(text)
    triggers = workflow.get("on") or workflow.get(True) or {}
    proof = ((triggers.get("workflow_dispatch") or {}).get("inputs") or {}).get("proof_run") or {}
    check(proof.get("type") == "boolean" and proof.get("default") is False,
          "publish.yml: proof_run must be an opt-in boolean dispatch input")

    publish = workflow["jobs"]["publish"]
    expected = "${{ github.event_name == 'workflow_dispatch' && inputs.proof_run && 'ci-proof' || '' }}"
    check((publish.get("env") or {}).get("OMARCHY_PUBLISH_PREFIX") == expected,
          "publish.yml: publish job must derive its prefix only from the manual proof_run input")
    check("vars.OMARCHY_PUBLISH_PREFIX" not in text,
          "publish.yml: a persistent repository variable must not override the scoped proof target")
    overrides = [step.get("name", "<unnamed>") for step in publish.get("steps", [])
                 if "OMARCHY_PUBLISH_PREFIX" in (step.get("env") or {})]
    check(not overrides, f"publish.yml: steps override the job-scoped proof target: {overrides}")

    readme = (ROOT / "README.md").read_text()
    check("`proof_run`" in readme and "`ci-proof/`" in readme,
          "README.md: manual proof publication instructions are missing")
    check(all(f"`{name}`" in readme for name in
              ("OMARCHY_PUBLISH_PREFIX", "promote.yml", "release-rc.yml", "unpublish.yml")),
          "README.md: document workflows that still use the environment prefix")

def check_workflow_argv_boundaries():
    with tempfile.TemporaryDirectory() as td:
        root, repo, log, gh_env = Path(td), Path(td) / "repo", Path(td) / "calls.jsonl", Path(td) / "gh-env"
        for d in (root / "runner-tmp", root / "stubs", repo / "bin", repo / "build", repo / "ci"):
            d.mkdir(parents=True, exist_ok=True)
        py = f"#!{sys.executable}\nimport json, os, sys\n"
        rec = "with open(os.environ['LOG'], 'a') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        for path, body in (
            (repo / "bin/builder-image", "#!/bin/sh\necho stub\n"),
            (repo / "bin/unpublish-plan", py + rec + "print('RETIRE_STABLE_X86_64=b*  ??\\nRETIRE_STABLE_AARCH64=\\nRETIRE_EDGE_X86_64=foo\\nRETIRE_EDGE_AARCH64=')\n"),
            (root / "stubs/docker", py + "if sys.argv[1:2] == ['run']:\n    if 'bin/promote-channel' in sys.argv or 'bin/unpublish-packages' in sys.argv:\n        " + rec + "    if 'rclone cat' in ' '.join(sys.argv):\n        print(os.environ.get('STUB_DB_HASH', 'deadbeef'))\n"),
        ):
            path.write_text(body)
            path.chmod(0o755)
        env = {"PATH": f"{root / 'stubs'}:{os.environ.get('PATH', '/usr/bin:/bin')}", "LOG": str(log), "RUNNER_TEMP": str(root / "runner-tmp"), "GITHUB_OUTPUT": str(root / "gh-out"), "GITHUB_ENV": str(gh_env)}
        calls = lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

        p_in = step_run("promote.yml", lambda s: s.get("id") == "inputs")
        for pkgs, want in (("foo\nbar", "::error::Packages must be a single space-separated line\n"), ("b*  ??", "::error::Not a package name: b*\n")):
            r = run_step(p_in, repo, {**env, "DIRECTION": "edge -> rc", "PACKAGES": pkgs, "RETIRE": ""})
            check(r.returncode != 0 and r.stdout == want, f"promote inputs ({pkgs!r}): {r.stdout!r}")
        for ret, want in (("foo\nbar", "::error::Retire list must be a single space-separated line\n"), ("-bad", "::error::Not a package name: -bad\n"), ("b*  ??", "::error::Not a package name: b*\n")):
            r = run_step(p_in, repo, {**env, "DIRECTION": "edge -> rc", "PACKAGES": "", "RETIRE": ret})
            check(r.returncode != 0 and r.stdout == want, f"promote retire inputs ({ret!r}): {r.stdout!r}")
        r = run_step(step_run("promote.yml", lambda s: s.get("id") == "plan"), repo, {**env, "FROM": "edge", "TO": "rc", "PACKAGES": "b*  ??", "RETIRE_RC_X86_64": "b*  ??"})
        plan_calls = calls()
        check(r.returncode == 0 and len(plan_calls) == 2 and plan_calls[0][-7:] == ["--dry-run", "--retire", "b*", "--retire", "??", "b*", "??"] and plan_calls[1][-3:] == ["--dry-run", "b*", "??"], f"promote plan argv: {r.stderr} {plan_calls!r}")
        log.write_text("")
        p_run = step_run("promote.yml", lambda s: s.get("id") == "promote")
        for label, extra in (
            ("failed check", {"PLAN_RESULT": "success", "CHECK_RESULT": "failure", "PROOF_RUN": "false"}),
            ("skipped check", {"PLAN_RESULT": "success", "CHECK_RESULT": "skipped", "PROOF_RUN": "false"}),
            ("failed plan", {"PLAN_RESULT": "failure", "CHECK_RESULT": "skipped", "PROOF_RUN": "false"}),
        ):
            r = run_step(p_run, repo, {**env, "FROM": "edge", "TO": "rc", "DRY_RUN": "false", "PACKAGES": "b*  ??", **extra})
            check(r.returncode != 0 and not calls(), f"promote {label} must not publish: rc={r.returncode} {calls()!r}")
        (root / "runner-tmp/promote/plan.jsonl").write_text('{"type":"plan","arch":"x86_64","action":"promote"}\n')
        r = run_step(p_run, repo, {**env, "FROM": "edge", "TO": "rc", "DRY_RUN": "false", "PLAN_RESULT": "success", "CHECK_RESULT": "success", "PROOF_RUN": "false", "STUB_DB_HASH": "changed", "PACKAGES": "b*  ??"})
        rec_text = (root / "runner-tmp/promote/record.jsonl").read_text()
        check(r.returncode != 0 and not calls() and '"type":"plan"' in rec_text, f"promote dest db drift must refuse and keep plan: rc={r.returncode} calls={calls()!r} rec={rec_text!r}")
        r = run_step(p_run, repo, {**env, "FROM": "edge", "TO": "rc", "DRY_RUN": "false", "PLAN_RESULT": "success", "CHECK_RESULT": "success", "PROOF_RUN": "false", "PACKAGES": "b*  ??"})
        pub_calls = calls()
        check(r.returncode == 0 and len(pub_calls) == 4 and all(c[-2:] == ["b*", "??"] for c in pub_calls) and "--retire" in pub_calls[0] and "b*" in pub_calls[0] and "??" in pub_calls[0] and "--retire" not in pub_calls[1], f"promote publish argv: {r.stderr} {pub_calls!r}")

        log.write_text("")
        u_plan = step_run("unpublish.yml", lambda s: "bin/unpublish-plan" in s["run"])
        r = run_step(u_plan, repo, {**env, "CHANNELS": "stable", "PACKAGES": "foo\nbar"})
        check(r.returncode != 0 and r.stdout == "::error::Packages must be a single space-separated line\n" and not calls(), f"unpublish newline: {r.stdout!r}")
        r = run_step(u_plan, repo, {**env, "CHANNELS": "stable  edge", "PACKAGES": "b*  ??"})
        check(r.returncode == 0 and calls() == [["--channels", "stable  edge", "b*", "??"]], f"unpublish plan: {r.stderr} {calls()!r}")
        emitted = dict(l.split("=", 1) for l in gh_env.read_text().splitlines() if l)
        log.write_text("")
        r = run_step(step_run("unpublish.yml", lambda s: "bin/unpublish-packages" in s["run"]), repo, {**env, "CHANNELS": "stable  edge", **emitted})
        got = calls()
        check(r.returncode == 0 and len(got) == 2 and got[0][-6:] == ["--mirror", "stable", "--arch", "x86_64", "b*", "??"] and got[1][-5:] == ["--mirror", "edge", "--arch", "x86_64", "foo"], f"unpublish argv: {r.stderr} {got!r}")

def check_rclone_pins():
    steps = []
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        doc = yaml.safe_load(wf.read_text()) or {}
        wf_env = doc.get("env") or {}
        for job in (doc.get("jobs") or {}).values():
            job_env = {**wf_env, **(job.get("env") or {})}
            for s in job.get("steps") or []:
                run = s.get("run") or ""
                code = "\n".join(re.sub(r"(?:^|\s)#.*$", "", l) for l in run.splitlines())
                joined = re.sub(r"\\\n", " ", code)
                check("rclone-current" not in joined, f"{wf.name}: unpinned rclone-current reference")
                if "downloads.rclone.org" in joined:
                    steps.append((wf.name, s, {**job_env, **(s.get("env") or {})}, joined))
    check({n for n, _, _, _ in steps} >= {"publish.yml", "promote.yml", "release-rc.yml"}, f"missing rclone download steps: {[n for n, _, _, _ in steps]}")
    pins = set()
    for name, _, env, joined in steps:
        bad_env = [k for k in env if k.startswith("RCLONE_") and not k.startswith("RCLONE_CONFIG_")]
        check(not bad_env, f"{name}: non-config RCLONE_* env vars collide with rclone flag parsing: {bad_env}")
        ver, sha = str(env.get("PINNED_RCLONE_VERSION") or ""), str(env.get("PINNED_RCLONE_SHA256") or "")
        check(re.fullmatch(r"\d+\.\d+\.\d+", ver), f"{name}: invalid PINNED_RCLONE_VERSION {ver!r}")
        check(re.fullmatch(r"[0-9a-f]{64}", sha), f"{name}: invalid PINNED_RCLONE_SHA256 {sha!r}")
        pins.add((ver, sha))
        curls = [l for l in joined.splitlines() if re.search(r"(?:^|\s)curl(?=\s)", l)]
        check(len(curls) == 1, f"{name}: expected 1 curl command, found {len(curls)}")
        for flag in ("--connect-timeout", "--max-time", "--retry", "--retry-max-time"):
            m = re.search(rf"(?:^|\s){flag}(?:=|\s+)(\d+(?:\.\d+)?)(?=\s|$)", curls[0])
            check(m and float(m.group(1)) > 0, f"{name}: curl missing positive {flag}")
    check(len(pins) == 1, f"inconsistent rclone pins across workflows: {sorted(pins)}")

    ver, _ = next(iter(pins))
    with tempfile.TemporaryDirectory() as td:
        root, repo, rtmp, log = Path(td), Path(td) / "repo", Path(td) / "runner-tmp", Path(td) / "calls.jsonl"
        for d in (rtmp, root / "stubs", repo / "bin"):
            d.mkdir(parents=True, exist_ok=True)
        zip_path = root / "fixture.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(f"rclone-v{ver}-linux-amd64/rclone", "#!/bin/sh\nexit 0\n")
        zip_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        want_url = f"https://downloads.rclone.org/v{ver}/rclone-v{ver}-linux-amd64.zip"
        py = f"#!{sys.executable}\n"
        (root / "stubs/curl").write_text(
            py + "import os, shutil, sys\n"
            "args = sys.argv[1:]\n"
            "assert os.environ['WANT_URL'] in args, f'unexpected url: {args}'\n"
            "out = next((a.split('=', 1)[1] for a in args if a.startswith('--output=')), None)\n"
            "if out is None:\n"
            "    i = next(i for i, a in enumerate(args) if a in ('-o', '--output'))\n"
            "    out = args[i + 1]\n"
            "shutil.copyfile(os.environ['FIXTURE_ZIP'], out)\n"
        )
        (root / "stubs/unzip").write_text(
            py + "import json, os, pathlib, sys, zipfile\n"
            "args = sys.argv[1:]\n"
            "flags = ''.join(a[1:] for a in args if a.startswith('-') and not a.startswith('--') and a != '-d')\n"
            "assert 'j' in flags and 'o' in flags, f'unzip missing -j/-o: {args}'\n"
            "dst = pathlib.Path(args[args.index('-d') + 1])\n"
            "pos = [a for i, a in enumerate(args) if not a.startswith('-') and (i == 0 or args[i - 1] != '-d')]\n"
            "with zipfile.ZipFile(pos[0]) as zf:\n"
            "    (dst / pathlib.Path(pos[1]).name).write_bytes(zf.read(pos[1]))\n"
            "with open(os.environ['LOG'], 'a') as f: print(json.dumps(['unzip', pos[1]]), file=f)\n"
        )
        (repo / "bin/append-publish-log").write_text(
            py + "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[-1] == '-': json.load(sys.stdin)\n"
            "rclone = args[args.index('--rclone') + 1]\n"
            "assert os.access(rclone, os.X_OK), f'not executable: {rclone}'\n"
            "assert rclone.startswith(os.environ['RUNNER_TEMP'] + os.sep), f'not in RUNNER_TEMP: {rclone}'\n"
            "with open(os.environ['LOG'], 'a') as f: print(json.dumps(['append'] + args), file=f)\n"
        )
        for stub in (root / "stubs/curl", root / "stubs/unzip", repo / "bin/append-publish-log"):
            stub.chmod(0o755)
        (repo / "publish-record.json").write_text("{}\n")
        (repo / "promote-record.json").write_text('{"plan":[]}\n')
        (repo / "release-record.json").write_text('{"slots":[{}]}\n')
        base_env = {"PATH": f"{root / 'stubs'}:{os.environ.get('PATH', '/usr/bin:/bin')}", "RUNNER_TEMP": str(rtmp), "LOG": str(log), "FIXTURE_ZIP": str(zip_path), "WANT_URL": want_url, "PINNED_RCLONE_VERSION": ver}
        for name, step, _, _ in steps:
            if name not in ("publish.yml", "promote.yml", "release-rc.yml"):
                continue
            log.write_text("")
            r = run_step(step["run"], repo, {**base_env, "PINNED_RCLONE_SHA256": zip_sha})
            events = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
            check(r.returncode == 0 and [e[0] for e in events] == ["unzip", "append"], f"{name}: pinned rclone step failed: rc={r.returncode} stderr={r.stderr!r} events={events!r}")
            check(not list(rtmp.iterdir()), f"{name}: leaked temp files in RUNNER_TEMP: {list(rtmp.iterdir())}")
            check(not (repo / "rclone").exists() and not (repo / "rclone.zip").exists(), f"{name}: wrote rclone files into repo root")
            log.write_text("")
            bad = run_step(step["run"], repo, {**base_env, "PINNED_RCLONE_SHA256": "0" * 64})
            events = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
            check(bad.returncode != 0 and not events, f"{name}: checksum mismatch did not fail closed before unzip: rc={bad.returncode} events={events!r}")
            check(not list(rtmp.iterdir()), f"{name}: leaked temp files after checksum failure: {list(rtmp.iterdir())}")


def check_local_action_lockfile():
    bp = yaml.safe_load((ROOT / ".github/workflows/build-pr.yml").read_text())
    bp_uses = [s["uses"] for j in bp["jobs"].values() for s in j.get("steps", []) if s.get("uses")]
    check("./.github/actions/upload-packages" in bp_uses, "build-pr.yml must invoke ./.github/actions/upload-packages from base checkout")
    check("$/.github/actions/upload-packages" not in bp_uses, "build-pr.yml must not use $/.github/actions/upload-packages (runs PR merge commit)")
    action = yaml.safe_load((ROOT / ".github/actions/upload-packages/action.yml").read_text())
    action_uses = {s["uses"] for s in action["runs"]["steps"] if s.get("uses")}
    check(bool(action_uses), "upload-packages/action.yml has no uses: steps")
    lock = yaml.safe_load((ROOT / ".github/workflows/actions.lock").read_text())
    locked_for_bp = set(lock["workflows"][".github/workflows/build-pr.yml"])
    missing = action_uses - locked_for_bp
    check(not missing, f"upload-packages uses not locked for build-pr.yml: {sorted(missing)}")
    for ref in action_uses:
        check(ref in lock["dependencies"], f"upload-packages ref {ref!r} missing from actions.lock dependencies")

def check_upload_packages_action():
    action = yaml.safe_load((ROOT / ".github/actions/upload-packages/action.yml").read_text())
    steps = action["runs"]["steps"]
    prep = next(s for s in steps if s.get("id") == "prep")
    slot_steps = [s for s in steps if str(s.get("if", "")).startswith("steps.prep.outputs.f")]
    owners = json.loads((ROOT / "release/owners.json").read_text())["dirs"]
    max_owned = max(len(d["names"]) + 1 for d in owners)
    check(len(slot_steps) >= max_owned, f"upload-packages has {len(slot_steps)} slots, need >= {max_owned}")
    check(len(slot_steps) == 256, f"upload-packages slot count changed: {len(slot_steps)}")
    index_step = steps[-1]
    check(str(index_step["uses"]).startswith("actions/upload-artifact@"), "upload-packages last step must upload index")
    for idx, step in enumerate(slot_steps, 1):
        check(step["if"] == f"steps.prep.outputs.f{idx} != ''", f"slot {idx} bad if")
        check(step["uses"] == index_step["uses"], f"slot {idx} upload-artifact ref mismatch")
        check(step["with"]["path"] == f"${{{{ steps.prep.outputs.f{idx} }}}}", f"slot {idx} bad path")
        check(step["with"]["archive"] is False, f"slot {idx} must set archive: false")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src_dir, rtmp, gh_out = root / "pkgs", root / "rtmp", root / "out"
        src_dir.mkdir()
        rtmp.mkdir()
        gh_out.write_text("")
        for i in range(255):
            (src_dir / f"firefox-i18n-lang{i:03d}-161.0.1-2-any.pkg.tar.zst").write_bytes(b"PKG")
        tilde_name = "firefox-i18n-beta-161.0~rc1-1-any.pkg.tar.zst"
        (src_dir / tilde_name).write_bytes(b"PKG")
        env = {
            **os.environ,
            "DIR": "firefox-i18n",
            "ARCH": "x86_64",
            "TREE": "a" * 40,
            "SRC": str(src_dir),
            "RUNNER_TEMP": str(rtmp),
            "GITHUB_OUTPUT": str(gh_out),
        }
        proc = subprocess.run(["bash", "-c", prep["run"]], env=env, capture_output=True, text=True, check=False)
        check(proc.returncode == 0, f"upload-packages prep failed at 256: {proc.stderr}")
        out_lines = dict(line.split("=", 1) for line in gh_out.read_text().splitlines() if "=" in line)
        check("f256" in out_lines and "f257" not in out_lines, "upload-packages prep output mismatch at 256")
        idx_data = json.loads(Path(out_lines["index"]).read_text())
        check(len(idx_data["packages"]) == 256, f"expected 256 indexed packages, got {len(idx_data['packages'])}")
        check(tilde_name in [e["file"] for e in idx_data["packages"]], "tilde pkgver missing from upload-packages index")

        (src_dir / "firefox-i18n-overflow-161.0.1-2-any.pkg.tar.zst").write_bytes(b"PKG")
        gh_out.write_text("")
        bad = subprocess.run(["bash", "-c", prep["run"]], env=env, capture_output=True, text=True, check=False)
        check(bad.returncode != 0 and "more than 256 package files" in (bad.stdout + bad.stderr), "upload-packages must fail closed at 257")


if __name__ == "__main__":
    check_runner_labels()
    check_basecamp_curls()
    check_artifact_curls()
    check_publish_proof_scope()
    check_rclone_pins()
    check_workflow_argv_boundaries()
    check_local_action_lockfile()
    check_upload_packages_action()
    print("PASS: workflow quoting, Basecamp curls, rclone pins, and jactionlint runner labels")
