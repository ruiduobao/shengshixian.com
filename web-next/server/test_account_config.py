#!/usr/bin/env python3
"""Offline tests for server/account_config.py using temporary fake config."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import account_config as ac

EXPECTED_KEYS = {
    "RESEND_API_KEY",
    "AUTH_EMAIL_FROM",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "AUTH_ORIGIN",
}


class AccountConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "auth.env"

    def assert_generic_config_error(self, path: Path, secret: str = ""):
        with self.assertRaises(ac.AccountConfigError) as ctx:
            ac.auth_config(env_file=path, environ={})
        text = str(ctx.exception) + repr(ctx.exception)
        self.assertEqual(str(ctx.exception), ac.CONFIG_ERROR_MESSAGE)
        self.assertNotIn(str(path), text)
        self.assertNotIn(str(path.parent), text)
        if secret:
            self.assertNotIn(secret, text)
        self.assertIsNone(ctx.exception.__cause__)
        return ctx.exception

    def test_missing_file_returns_five_empty_keys(self):
        result = ac.auth_config(env_file=self.path, environ={})
        self.assertEqual(set(result), EXPECTED_KEYS)
        self.assertTrue(all(value == "" for value in result.values()))

    def test_reads_only_known_keys_from_fake_temp_file(self):
        self.path.write_text(
            "# fake comment UNKNOWN=IGNORE\n"
            "OTHER_SECRET=must-not-return\n"
            "export RESEND_API_KEY='re_fake_key'\n"
            'AUTH_EMAIL_FROM="Fake <fake@example.test>"\n'
            "GITHUB_CLIENT_ID=fake-id\n"
            "GITHUB_CLIENT_SECRET=fake-secret\n"
            "AUTH_ORIGIN=https://fake.example.test\n",
            encoding="utf-8",
        )
        result = ac.auth_config(env_file=self.path, environ={})
        self.assertEqual(result, {
            "RESEND_API_KEY": "re_fake_key",
            "AUTH_EMAIL_FROM": "Fake <fake@example.test>",
            "GITHUB_CLIENT_ID": "fake-id",
            "GITHUB_CLIENT_SECRET": "fake-secret",
            "AUTH_ORIGIN": "https://fake.example.test",
        })

    def test_environment_overrides_file_per_key(self):
        self.path.write_text(
            "RESEND_API_KEY=file-key\n"
            "AUTH_EMAIL_FROM=file@example.test\n"
            "GITHUB_CLIENT_ID=file-id\n"
            "GITHUB_CLIENT_SECRET=file-secret\n"
            "AUTH_ORIGIN=https://file.example.test\n",
            encoding="utf-8",
        )
        env = {
            "RESEND_API_KEY": "env-key",
            "GITHUB_CLIENT_SECRET": "env-secret",
            "GITHUB_CLIENT_ID": "",
        }
        result = ac.auth_config(env_file=self.path, environ=env)
        self.assertEqual(result["RESEND_API_KEY"], "env-key")
        self.assertEqual(result["GITHUB_CLIENT_SECRET"], "env-secret")
        # Empty environment values do not erase file values.
        self.assertEqual(result["GITHUB_CLIENT_ID"], "file-id")
        self.assertEqual(result["AUTH_EMAIL_FROM"], "file@example.test")
        self.assertEqual(result["AUTH_ORIGIN"], "https://file.example.test")

    def test_no_values_printed_or_logged(self):
        secrets = {
            "RESEND_API_KEY": "fake-secret-key",
            "AUTH_EMAIL_FROM": "fake-from@example.test",
            "GITHUB_CLIENT_ID": "fake-client-id",
            "GITHUB_CLIENT_SECRET": "fake-client-secret",
            "AUTH_ORIGIN": "https://fake-auth.example.test",
        }
        self.path.write_text(
            "".join(f"{key}={value}\n" for key, value in secrets.items()),
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = ac.auth_config(env_file=self.path, environ={})
        text = out.getvalue() + err.getvalue()
        for value in secrets.values():
            self.assertNotIn(value, text)
        self.assertEqual(result, secrets)

    def test_symlink_is_fail_closed(self):
        target = Path(self.tmp.name) / "real.env"
        secret = "symlink-fake-secret"
        target.write_text(f"RESEND_API_KEY={secret}\n", encoding="utf-8")
        link = Path(self.tmp.name) / "link.env"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not available")
        self.assert_generic_config_error(link, secret)

    def test_directory_is_fail_closed(self):
        directory = Path(self.tmp.name) / "auth-dir"
        directory.mkdir()
        self.assert_generic_config_error(directory)

    def test_unreadable_file_is_fail_closed_without_leaking(self):
        secret = "unreadable-fake-secret"
        self.path.write_text(f"RESEND_API_KEY={secret}\n", encoding="utf-8")
        error = PermissionError(f"denied {self.path} {secret}")
        with mock.patch.object(Path, "read_bytes", side_effect=error):
            self.assert_generic_config_error(self.path, secret)

    def test_invalid_utf8_is_fail_closed(self):
        self.path.write_bytes(b"RESEND_API_KEY=\xff\xfe\n")
        self.assert_generic_config_error(self.path)

    def test_bad_syntax_or_key_or_quote_is_fail_closed(self):
        cases = {
            "missing equals": "RESEND_API_KEY fake-secret\n",
            "bad key": "BAD KEY=fake-secret\n",
            "duplicate key": "RESEND_API_KEY=a\nRESEND_API_KEY=b\n",
            "unmatched quote": "RESEND_API_KEY='fake-secret\n",
        }
        for label, content in cases.items():
            with self.subTest(label=label):
                self.path.write_text(content, encoding="utf-8")
                self.assert_generic_config_error(self.path, "fake-secret")

    def test_default_env_file_is_runtime_auth_env(self):
        self.assertEqual(ac.DEFAULT_ENV_FILE, ac.ROOT / "runtime" / "auth.env")


if __name__ == "__main__":
    unittest.main()
