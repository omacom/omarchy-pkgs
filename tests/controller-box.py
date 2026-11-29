#!/usr/bin/env python3
"""Self-test for ci/controller-box/create.sh, cloud-init.yaml, and units."""
import configparser
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CREATE_SCRIPT = ROOT / "ci/controller-box/create.sh"
TEST_SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey"
SECOND_SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISecondKey"
VALID_FINGERPRINT = "3b:16:bf:e4:8b:00:8b:b8:59:8c:a9:d3:f0:19:45:fa"
DROPLET_IP = "203.0.113.42"

CURL_STUB = f"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

method = "GET"
data = ""
url = ""
config_text = ""
args = iter(sys.argv[1:])
for arg in args:
    if arg == "-X":
        method = next(args)
    elif arg in ("-d", "--data", "--data-binary"):
        val = next(args)
        data = sys.stdin.read() if val == "@-" else val
    elif arg in ("--config", "-K"):
        config_text = Path(next(args)).read_text()
    elif arg in ("-H", "--connect-timeout", "--max-time"):
        next(args)
    elif not arg.startswith("-"):
        url = arg

with Path(os.environ["CURL_LOG"]).open("a") as log:
    log.write(f"{{method}} {{url}}\\n")
with Path(os.environ["CURL_ARGV_LOG"]).open("a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "config": config_text}}) + "\\n")

if url == "https://github.com/missing.keys":
    sys.exit(22)
elif url == "https://github.com/blank.keys":
    print("   \\n")
elif url == "https://github.com/seconduser.keys":
    print({SECOND_SSH_KEY!r}, end="")
elif url.startswith("https://github.com/") and url.endswith(".keys"):
    print({TEST_SSH_KEY!r}, end="")
elif url == "https://api.digitalocean.com/v2/droplets?tag_name=omarchy-controller":
    print('{{"droplets":[]}}')
elif url == "https://api.digitalocean.com/v2/droplets":
    if method != "POST":
        sys.exit(f"unexpected method {{method}}")
    Path(os.environ["POST_BODY"]).write_text(data)
    print('{{"droplet":{{"name":"omarchy-controller","id":42}}}}')
elif url == "https://api.digitalocean.com/v2/droplets/42":
    counter = Path(os.environ["IPV4_POLL_STATE"])
    remaining = int(counter.read_text()) if counter.exists() else 0
    if remaining > 0:
        counter.write_text(str(remaining - 1))
        if remaining == 2:
            sys.exit(22)
        print('{{"droplet":{{"name":"omarchy-controller","id":42,"networks":{{"v4":[]}}}}}}')
    else:
        print('{{"droplet":{{"name":"omarchy-controller","id":42,"networks":{{"v4":[{{"ip_address":"{DROPLET_IP}","type":"public"}}]}}}}}}')
else:
    sys.exit(f"unexpected curl url: {{url}}")
"""

SSH_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

argv = sys.argv[1:]
if "-G" in argv:
    sys.exit(0)
with Path(os.environ["SSH_LOG"]).open("a") as log:
    log.write(json.dumps(argv) + "\\n")

if os.environ.get("SSH_HOST_KEY_FAIL") == "1":
    sys.stderr.write("Host key verification failed.\\n")
    sys.exit(255)
if os.environ.get("SSH_CLOUD_INIT_FAIL") == "1":
    sys.stderr.write("cloud-init failed (status: error, exit 1)\\n")
    sys.exit(1)

remote_cmd = argv[-1]
if "getent group controller" in remote_cmd:
    counter = Path(os.environ["SSH_PROBE_STATE"])
    remaining = int(counter.read_text()) if counter.exists() else 0
    if remaining > 0:
        counter.write_text(str(remaining - 1))
        sys.stderr.write("ssh: connect to host port 22: Connection refused\\n")
        sys.exit(255)
    sys.exit(0)

if "/etc/omarchy-controller.env" in remote_cmd:
    Path(os.environ["INSTALLED_ENV"]).write_text(sys.stdin.read())
    sys.exit(0)

sys.exit(f"unexpected ssh command: {remote_cmd}")
"""


class ControllerBoxTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="controller-box-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (
            ("curl", CURL_STUB),
            ("ssh", SSH_STUB),
            ("sleep", "#!/bin/sh\nexit 0\n"),
        ):
            stub = bin_dir / name
            stub.write_text(body)
            stub.chmod(0o755)
        self.post_body = root / "post-body.json"
        self.curl_log = root / "curl.log"
        self.curl_argv_log = root / "curl-argv.log"
        self.ssh_log = root / "ssh.log"
        self.installed_env = root / "installed.env"
        self.ipv4_poll_state = root / "ipv4-polls"
        self.ssh_probe_state = root / "ssh-probes"
        self.base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("DO_SSH_KEYS", "SSH_KEYS", "REPO", "REGION", "NAME")
        }
        self.base_env.update(
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            POST_BODY=str(self.post_body),
            CURL_LOG=str(self.curl_log),
            CURL_ARGV_LOG=str(self.curl_argv_log),
            SSH_LOG=str(self.ssh_log),
            INSTALLED_ENV=str(self.installed_env),
            IPV4_POLL_STATE=str(self.ipv4_poll_state),
            SSH_PROBE_STATE=str(self.ssh_probe_state),
            DIGITALOCEAN_TOKEN="do-test-token",
            GITHUB_TOKEN="gh-test-token",
            ADMIN_GITHUB_USERS="testuser",
        )

    def run_create(self, *args, script=CREATE_SCRIPT, **extra_env):
        for path in (
            self.post_body,
            self.curl_log,
            self.curl_argv_log,
            self.ssh_log,
            self.installed_env,
            self.ipv4_poll_state,
            self.ssh_probe_state,
        ):
            path.unlink(missing_ok=True)
        return subprocess.run(
            [str(script), *args],
            env=self.base_env | extra_env,
            capture_output=True,
            text=True,
        )

    def env_map(self):
        self.assertTrue(self.installed_env.is_file())
        result = {}
        for line in self.installed_env.read_text().splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            result[key] = value
        return result

    def curl_invocations(self):
        return [json.loads(line) for line in self.curl_argv_log.read_text().splitlines()]

    def ssh_invocations(self):
        return [json.loads(line) for line in self.ssh_log.read_text().splitlines()]

    def test_rejects_invalid_keys(self):
        invalid_cases = [
            ("unset", {}),
            ("empty DO_SSH_KEYS overrides fallback", {"DO_SSH_KEYS": "", "SSH_KEYS": "[123]"}),
            ("empty SSH_KEYS alongside DO_SSH_KEYS", {"DO_SSH_KEYS": "[123]", "SSH_KEYS": ""}),
            ("empty array", {"DO_SSH_KEYS": "[]"}),
            ("non-json", {"DO_SSH_KEYS": "not-json"}),
            ("non-positive id", {"DO_SSH_KEYS": "[0]"}),
            ("short fingerprint", {"DO_SSH_KEYS": '["aa:bb:cc"]'}),
            ("trailing data", {"DO_SSH_KEYS": "[123] [456]"}),
        ]
        for label, extra_env in invalid_cases:
            with self.subTest(case=label):
                proc = self.run_create(**extra_env)
                self.assertNotEqual(proc.returncode, 0, f"expected failure: {label}")
                self.assertFalse(self.curl_log.exists(), f"unexpected network call: {label}")
                self.assertFalse(self.post_body.exists(), f"unexpected request body: {label}")

    def test_rejects_invalid_branch(self):
        for bad in ("-bad", "HEAD", "@{-1}", "bad branch"):
            with self.subTest(branch=bad):
                proc = self.run_create(bad, DO_SSH_KEYS="[123]")
                self.assertNotEqual(proc.returncode, 0, f"expected failure for branch {bad!r}")
                self.assertFalse(self.curl_log.exists(), f"unexpected network call for branch {bad!r}")
                self.assertFalse(self.post_body.exists(), f"unexpected request body for branch {bad!r}")

    def test_rejects_unsupported_token_characters(self):
        for env_key in ("DIGITALOCEAN_TOKEN", "GITHUB_TOKEN"):
            for bad in ("bad\ntok", "bad\rtok", 'bad"tok', "bad\\tok"):
                with self.subTest(env_key=env_key, token=bad):
                    proc = self.run_create(DO_SSH_KEYS="[123]", **{env_key: bad})
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertFalse(self.post_body.exists())

    def test_renders_defaults(self):
        branch = "feature/foo+__CI__"
        proc = self.run_create(
            branch,
            DO_SSH_KEYS=json.dumps([123, VALID_FINGERPRINT]),
            ADMIN_GITHUB_USERS="testuser seconduser",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.post_body.is_file())

        body = json.loads(self.post_body.read_text())
        self.assertEqual(body["ssh_keys"], [123, VALID_FINGERPRINT])

        user_data = body["user_data"]
        self.assertTrue(user_data.startswith("#cloud-config\n"))
        self.assertNotIn("do-test-token", user_data)
        self.assertNotIn("gh-test-token", user_data)
        self.assertNotIn("/etc/omarchy-controller.env", user_data)
        cfg = yaml.safe_load(user_data)
        self.assertIs(cfg.get("disable_root"), False)
        self.assertIs(cfg.get("ssh_pwauth"), False)
        self.assertNotIn("chpasswd", cfg)
        self.assertNotIn("write_files", cfg)
        self.assertEqual(
            cfg.get("ssh_authorized_keys"),
            [TEST_SSH_KEY, SECOND_SSH_KEY],
        )

        env = self.env_map()
        self.assertEqual(env.get("DIGITALOCEAN_TOKEN"), "do-test-token")
        self.assertEqual(env.get("GITHUB_TOKEN"), "gh-test-token")
        self.assertEqual(env.get("DO_SSH_KEYS"), f'[123,"{VALID_FINGERPRINT}"]')
        self.assertEqual(
            json.loads(env["SSH_KEYS_JSON"]),
            [TEST_SSH_KEY, SECOND_SSH_KEY],
        )

        runcmd = cfg.get("runcmd", [])
        self.assertTrue(runcmd and runcmd[0] == "set -e")
        self.assertLess(
            runcmd.index('chage -d "$(date +%F)" -M -1 root'),
            runcmd.index("passwd -l root"),
        )
        self.assertNotIn("chown root:controller /etc/omarchy-controller.env", runcmd)
        self.assertNotIn("chmod 0640 /etc/omarchy-controller.env", runcmd)
        self.assertIn("mkdir -p /run/omarchy-controller", runcmd)
        self.assertIn("chown controller:controller /run/omarchy-controller", runcmd)
        self.assertIn(
            [
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                branch,
                "https://github.com/omacom/omarchy-pkgs.git",
                "/opt/omarchy-pkgs",
            ],
            runcmd,
        )

        # DigitalOcean requests read their header from curl --config.
        do_calls = [
            call
            for call in self.curl_invocations()
            if any("api.digitalocean.com" in arg for arg in call["argv"])
        ]
        self.assertEqual(len(do_calls), 3)
        for call in do_calls:
            self.assertFalse(any("do-test-token" in arg for arg in call["argv"]), call["argv"])
            self.assertEqual(
                call["config"].strip(),
                'header = "Authorization: Bearer do-test-token"',
            )

        # Env file is installed atomically over SSH once cloud-init finishes.
        ssh_calls = self.ssh_invocations()
        self.assertEqual(len(ssh_calls), 2)
        for argv in ssh_calls:
            self.assertIn("-a", argv)
            self.assertIn("-S", argv)
            self.assertEqual(argv[argv.index("-S") + 1], "none")
            self.assertIn("-T", argv)
            self.assertIn("BatchMode=no", argv)
            self.assertIn("ServerAliveInterval=5", argv)
            self.assertIn("ServerAliveCountMax=3", argv)
            self.assertIn("LogLevel=INFO", argv)
            self.assertIn("PasswordAuthentication=no", argv)
            self.assertIn("KbdInteractiveAuthentication=no", argv)
            self.assertIn("GlobalKnownHostsFile=/dev/null", argv)
            self.assertIn("KnownHostsCommand=none", argv)
            self.assertTrue(any(arg.startswith("UserKnownHostsFile=") for arg in argv), argv)
            self.assertIn("--", argv)
            self.assertEqual(argv[argv.index("--") + 1], f"root@{DROPLET_IP}")
        self.assertIn("StrictHostKeyChecking=ask", ssh_calls[0])
        self.assertIn("StrictHostKeyChecking=yes", ssh_calls[1])
        self.assertIn("cloud-init status", ssh_calls[0][-1])
        self.assertIn("/var/lib/cloud/instance/omarchy-controller-ready", ssh_calls[0][-1])
        self.assertEqual(runcmd[-1], "touch /var/lib/cloud/instance/omarchy-controller-ready")
        self.assertFalse(any(isinstance(cmd, str) and "systemctl enable" in cmd for cmd in runcmd))
        install_cmd = ssh_calls[1][-1]
        expected_bytes = len(self.installed_env.read_bytes())
        self.assertIn("mktemp /etc/.omarchy-controller.env.XXXXXX", install_cmd)
        self.assertIn(f"-eq {expected_bytes}", install_cmd)
        self.assertIn("chown root:controller", install_cmd)
        self.assertIn("chmod 0640", install_cmd)
        self.assertIn("mv -f", install_cmd)
        self.assertIn("systemctl enable --now", install_cmd)

    def test_separate_controller_and_builder_keys(self):
        proc = self.run_create(DO_SSH_KEYS="[123]", SSH_KEYS="[456]")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(self.post_body.read_text())
        self.assertEqual(body["ssh_keys"], [456])
        self.assertEqual(self.env_map().get("DO_SSH_KEYS"), "[123]")

    def test_legacy_fallback(self):
        proc = self.run_create(SSH_KEYS="[456]")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(self.post_body.read_text())
        self.assertEqual(body["ssh_keys"], [456])
        example_default = next(
            line.split("=", 1)[1]
            for line in (ROOT / "ci/controller-box/controller.env.example").read_text().splitlines()
            if line.startswith("DO_SSH_KEYS=")
        )
        self.assertEqual(self.env_map().get("DO_SSH_KEYS"), example_default)

    def test_polls_until_ipv4_and_ssh_ready(self):
        self.ipv4_poll_state.write_text("2")
        self.ssh_probe_state.write_text("2")
        proc = subprocess.run(
            [str(CREATE_SCRIPT)],
            env=self.base_env | {"DO_SSH_KEYS": "[123]"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.curl_log.read_text().splitlines().count(
                "GET https://api.digitalocean.com/v2/droplets/42"
            ),
            3,
        )
        self.assertEqual(len(self.ssh_invocations()), 4)
        self.assertEqual(self.env_map().get("DIGITALOCEAN_TOKEN"), "do-test-token")

    def test_host_key_mismatch_fails_immediately(self):
        proc = self.run_create(DO_SSH_KEYS="[123]", SSH_HOST_KEY_FAIL="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Host key verification failed", proc.stderr)
        self.assertIn("doctl compute droplet delete 42", proc.stderr)
        self.assertEqual(len(self.ssh_invocations()), 1)
        self.assertFalse(self.installed_env.exists())

    def test_cloud_init_failure_aborts_immediately(self):
        proc = self.run_create(DO_SSH_KEYS="[123]", SSH_CLOUD_INIT_FAIL="1")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("cloud-init failed", proc.stderr)
        self.assertIn("doctl compute droplet delete 42", proc.stderr)
        self.assertEqual(len(self.ssh_invocations()), 1)
        self.assertFalse(self.installed_env.exists())

    def test_readiness_probe_handles_cloud_init_exit_codes(self):
        proc = self.run_create(DO_SSH_KEYS="[123]")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        probe_cmd = self.ssh_invocations()[0][-1]

        probe_dir = Path(self.temp.name) / "probe"
        probe_bin = probe_dir / "bin"
        probe_bin.mkdir(parents=True)
        stamp = probe_dir / "cloud-init-ready"
        result_json = probe_dir / "result.json"
        patched_probe = probe_cmd.replace(
            "/var/lib/cloud/instance/omarchy-controller-ready", str(stamp)
        ).replace("/run/cloud-init/result.json", str(result_json))

        (probe_bin / "getent").write_text("#!/bin/sh\nexit 0\n")
        (probe_bin / "getent").chmod(0o755)
        ci_stub = probe_bin / "cloud-init"

        cases = [
            ("running without stamp retries quietly", "status: running", 0, False, False, 1, ""),
            ("error while still running retries quietly", "status: error", 1, False, False, 1, ""),
            ("clean done with stamp succeeds", "status: done", 0, True, True, 0, ""),
            ("degraded done (exit 2) with stamp succeeds", "status: done", 2, True, True, 0, ""),
            ("degraded done (exit 2) without stamp fails loudly", "status: done", 2, False, True, 1, "cloud-init failed"),
            ("finished error (exit 1) without stamp fails loudly", "status: error", 1, False, True, 1, "cloud-init failed"),
        ]
        for label, status_out, exit_code, has_stamp, has_result, want_rc, want_err in cases:
            with self.subTest(case=label):
                stamp.unlink(missing_ok=True)
                result_json.unlink(missing_ok=True)
                if has_stamp:
                    stamp.write_text("")
                if has_result:
                    result_json.write_text("{}")
                ci_stub.write_text(f"#!/bin/sh\nprintf '%s\\n' '{status_out}'\nexit {exit_code}\n")
                ci_stub.chmod(0o755)
                res = subprocess.run(
                    ["/bin/sh", "-c", patched_probe],
                    env={"PATH": f"{probe_bin}:{os.environ['PATH']}"},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, want_rc, res.stderr)
                if want_err:
                    self.assertIn(want_err, res.stderr)
                else:
                    self.assertEqual(res.stderr, "")

    def test_service_units_require_env_file(self):
        for unit in (
            "omarchy-controller.service",
            "omarchy-dispatch@.service",
            "omarchy-rebuilds-on-mirror-sync.service",
        ):
            with self.subTest(unit=unit):
                parser = configparser.ConfigParser(interpolation=None)
                parser.read(ROOT / "ci/controller-box" / unit)
                self.assertEqual(
                    parser.get("Unit", "ConditionPathExists", fallback=None),
                    "/etc/omarchy-controller.env",
                )

    def test_stops_on_fetch_error(self):
        proc = self.run_create(
            DO_SSH_KEYS="[123]",
            ADMIN_GITHUB_USERS="testuser missing seconduser",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(
            self.curl_log.read_text().splitlines(),
            [
                "GET https://github.com/testuser.keys",
                "GET https://github.com/missing.keys",
            ],
        )
        self.assertFalse(self.post_body.exists())

    def test_rejects_blank_key_list(self):
        for label, users, expected_calls in (
            (
                "mixed valid and blank user",
                "testuser blank seconduser",
                [
                    "GET https://github.com/testuser.keys",
                    "GET https://github.com/blank.keys",
                ],
            ),
            ("whitespace-only user list", "   ", []),
        ):
            with self.subTest(case=label):
                proc = self.run_create(DO_SSH_KEYS="[123]", ADMIN_GITHUB_USERS=users)
                self.assertNotEqual(proc.returncode, 0, f"expected failure: {label}")
                self.assertFalse(self.post_body.exists(), f"unexpected request body: {label}")
                actual_calls = self.curl_log.read_text().splitlines() if self.curl_log.exists() else []
                self.assertEqual(actual_calls, expected_calls)

    def test_rejects_unsubstituted_placeholder(self):
        for label, mutate in (
            ("extra placeholder", lambda text: text + "  - echo __UNSUBSTITUTED_TOKEN__\n"),
            ("unmatched template line", lambda text: text.replace("--depth 1 ", "--depth 2 ")),
        ):
            with self.subTest(case=label):
                box_dir = Path(self.temp.name) / label.replace(" ", "-")
                box_dir.mkdir()
                for name in ("create.sh", "controller.env.example", "cloud-init.yaml"):
                    shutil.copy2(ROOT / "ci/controller-box" / name, box_dir / name)
                cloud_init = box_dir / "cloud-init.yaml"
                cloud_init.write_text(mutate(cloud_init.read_text()))

                proc = self.run_create(script=box_dir / "create.sh", DO_SSH_KEYS="[123]")
                self.assertNotEqual(proc.returncode, 0, f"expected failure: {label}")
                self.assertIn("placeholder", proc.stderr.lower())
                self.assertFalse(self.curl_log.exists(), f"unexpected network call: {label}")
                self.assertFalse(self.post_body.exists(), f"unexpected request body: {label}")


if __name__ == "__main__":
    unittest.main()
