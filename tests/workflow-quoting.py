#!/usr/bin/env python3
"""Guard workflow package quoting, Basecamp curl flags, and jactionlint labels."""
import json, os, re, subprocess, sys, tempfile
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
            (root / "stubs/docker", py + "if sys.argv[1:2] == ['run']:\n    " + rec),
        ):
            path.write_text(body)
            path.chmod(0o755)
        env = {"PATH": f"{root / 'stubs'}:{os.environ.get('PATH', '/usr/bin:/bin')}", "LOG": str(log), "RUNNER_TEMP": str(root / "runner-tmp"), "GITHUB_OUTPUT": str(root / "gh-out"), "GITHUB_ENV": str(gh_env)}
        calls = lambda: [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

        p_in = step_run("promote.yml", lambda s: s.get("id") == "inputs")
        for pkgs, want in (("foo\nbar", "::error::Packages must be a single space-separated line\n"), ("b*  ??", "::error::Not a package name: b*\n")):
            r = run_step(p_in, repo, {**env, "DIRECTION": "edge -> rc", "PACKAGES": pkgs})
            check(r.returncode != 0 and r.stdout == want, f"promote inputs ({pkgs!r}): {r.stdout!r}")
        r = run_step(step_run("promote.yml", lambda s: s.get("id") == "promote"), repo, {**env, "FROM": "edge", "TO": "rc", "DRY_RUN": "true", "PACKAGES": "b*  ??"})
        check(r.returncode == 0 and len(calls()) == 2 and all(c[-3:] == ["--dry-run", "b*", "??"] for c in calls()), f"promote argv: {r.stderr} {calls()!r}")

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

if __name__ == "__main__":
    check_runner_labels()
    check_basecamp_curls()
    check_workflow_argv_boundaries()
    print("PASS: workflow quoting, Basecamp curl flags, and jactionlint runner labels")
