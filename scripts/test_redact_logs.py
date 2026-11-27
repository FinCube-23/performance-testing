#!/usr/bin/env python3
"""Tests for scripts/redact_logs.py on synthetic data (no real secrets, no Docker needed).

    python3 -I scripts/test_redact_logs.py
"""
import os
import subprocess
import sys
import tempfile
import unittest

REDACT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "redact_logs.py")
PW = "acme"                                # a short, common-word secret: the original false positive
TOKEN = "s3cr3tT0kenValue99"
HEX = "ab12" * 16                          # 64 hex characters, like a private key without the 0x prefix


class RedactorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.env_file = os.path.join(self.dir, "synthetic.env")
        with open(self.env_file, "w") as fh:
            fh.write(f"DB_PASSWORD={PW}\nAPI_TOKEN={TOKEN}\nSIGNING_PRIVATE_KEY={HEX}\nPLAIN_NAME=visible\n")

    def tearDown(self):
        self.tmp.cleanup()

    def run_redact(self, text, extra_env=None):
        env = {"PATH": os.environ.get("PATH", ""), "SECRET_ENV_FILES": self.env_file}
        env.update(extra_env or {})
        res = subprocess.run([sys.executable, "-I", REDACT, "redact", os.path.join(self.dir, "counts.json")],
                             input=text.encode(), capture_output=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr.decode())
        return res.stdout.decode()

    def run_check(self, *dirs, extra_env=None):
        env = {"PATH": os.environ.get("PATH", ""), "SECRET_ENV_FILES": self.env_file}
        env.update(extra_env or {})
        return subprocess.run([sys.executable, "-I", REDACT, "check", *dirs], capture_output=True, env=env, text=True)

    def write(self, name, text, sub="logs"):
        d = os.path.join(self.dir, sub)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as fh:
            fh.write(text)
        return d

    # ---- redaction -------------------------------------------------------
    def test_secret_inside_a_longer_word_is_not_redacted(self):
        for line in ("container acme_gateway started", "xacme", "acmex", "acme9", "9acme", "acme_", "_acme",
                     "acme_postgres and acme_gateway"):
            self.assertEqual(self.run_redact(line + "\n"), line + "\n", line)

    def test_standalone_token_is_redacted(self):
        for line, expect in ((f"the password is {PW} now", "the password is <redacted> now"),
                             (PW, "<redacted>"), (f"({PW})", "(<redacted>)"), (f"a,{PW},b", "a,<redacted>,b")):
            self.assertEqual(self.run_redact(line + "\n"), expect + "\n", line)

    def test_secret_after_equals_is_redacted(self):
        out = self.run_redact(f"PGPASSWORD={PW} psql\n")
        self.assertNotIn(PW, out)
        self.assertIn("PGPASSWORD=<redacted>", out)

    def test_secret_in_url_credentials_is_redacted(self):
        for line in (f"postgres://app:{PW}@db:5432/x", f"postgres://{PW}:{PW}@db:5432/x"):
            out = self.run_redact(line + "\n")
            self.assertNotIn(PW, out, line)
            self.assertIn("@db:5432/x", out)

    def test_longer_secret_and_word_boundary_mix(self):
        out = self.run_redact(f"acme_gateway sent {TOKEN} to {PW}\n")
        self.assertEqual(out, "acme_gateway sent <redacted> to <redacted>\n")

    def test_hex_secret_with_and_without_0x_prefix(self):
        for form in (HEX, "0x" + HEX):
            out = self.run_redact(f"signer key {form} loaded\n")
            self.assertNotIn(HEX, out, form)

    # ---- extra names -----------------------------------------------------
    def test_extra_names_cover_variables_without_a_trigger_word(self):
        with open(self.env_file, "a") as fh:
            fh.write("ALCHEMY_ENDPOINT=rpc-node-0123456789abcdef\n")
        line = "using rpc-node-0123456789abcdef now\n"
        self.assertEqual(self.run_redact(line), line)                       # name has no trigger word: not a secret
        out = self.run_redact(line, {"SECRET_EXTRA_NAMES": "ALCHEMY_API ALCHEMY_ENDPOINT"})
        self.assertEqual(out, "using <redacted> now\n")

    def test_extra_names_are_checked_too(self):
        with open(self.env_file, "a") as fh:
            fh.write("ALCHEMY_ENDPOINT=rpc-node-0123456789abcdef\n")
        d = self.write("a.log", "leak rpc-node-0123456789abcdef\n")
        self.assertEqual(self.run_check(d).returncode, 0)                   # not listed: not known to the check
        res = self.run_check(d, extra_env={"SECRET_EXTRA_NAMES": "ALCHEMY_ENDPOINT"})
        self.assertEqual(res.returncode, 1, res.stdout)

    # ---- check -----------------------------------------------------------
    def test_check_passes_on_clean_logs(self):
        d = self.write("a.log", "acme_gateway ok\n<redacted>\n")
        res = self.run_check(d)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS", res.stdout)

    def test_check_negative_control_standalone_secret_fails(self):
        d = self.write("a.log", f"leaked password {PW}\n")
        res = self.run_check(d)
        self.assertEqual(res.returncode, 1, res.stdout)
        failed = [l for l in res.stdout.splitlines() if l.startswith("FAIL ")]
        self.assertEqual(len(failed), 1, res.stdout)
        self.assertTrue(failed[0].endswith("/DB_PASSWORD"), failed)

    def test_check_negative_control_other_secret_fails(self):
        d = self.write("b.log", f"x {TOKEN} y\n")
        self.assertEqual(self.run_check(d).returncode, 1)

    def test_check_ignores_secret_inside_a_longer_word(self):
        d = self.write("a.log", "acme_gateway acme_postgres\n")
        self.assertEqual(self.run_check(d).returncode, 0)

    def test_check_scans_only_log_files(self):
        d = self.write("a.log", "clean\n")
        self.write("redaction_report.txt", f"acme_gateway\nstandalone {PW}\n")   # not a .log file: ignored
        self.assertEqual(self.run_check(d).returncode, 0)
        self.write("c.log", f"standalone {PW}\n")                                  # same content in a .log: found
        self.assertEqual(self.run_check(d).returncode, 1)

    def test_check_missing_directory_fails(self):
        self.assertEqual(self.run_check(os.path.join(self.dir, "nope")).returncode, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
