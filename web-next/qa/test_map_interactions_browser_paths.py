#!/usr/bin/env python3
"""Lightweight path/discovery regression for qa/map_interactions.py.

No browser, server, network, credential, real profile, or project data is
touched. Fake executable files live in a disposable temporary directory.
Run from web-next/:
    python -B qa/test_map_interactions_browser_paths.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import map_interactions  # noqa: E402

ENV_KEYS = (
    "PLAYWRIGHT_CHROMIUM_EXECUTABLE",
    "LOCALAPPDATA",
    "PROGRAMFILES(X86)",
    "PROGRAMFILES",
)


class BrowserCandidatesPathsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="map-interactions-paths-", dir=str(HERE)
        )
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def touch(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stub")
        return str(path)

    def call(self, env):
        cleaned = {
            key: value
            for key, value in os.environ.items()
            if key.upper() not in {name.upper() for name in ENV_KEYS}
        }
        cleaned.update(env)
        with mock.patch.dict(os.environ, cleaned, clear=True):
            return map_interactions.browser_candidates()

    def test_programfiles_env_order_and_existing_filter(self):
        x86_edge = self.touch("pf86/Microsoft/Edge/Application/msedge.exe")
        pf_edge = self.touch("pf/Microsoft/Edge/Application/msedge.exe")
        pf_chrome = self.touch("pf/Google/Chrome/Application/chrome.exe")
        result = self.call(
            {
                "PROGRAMFILES(X86)": str(self.root / "pf86"),
                "PROGRAMFILES": str(self.root / "pf"),
            }
        )
        self.assertEqual(result, [x86_edge, pf_edge, pf_chrome])

    def test_duplicates_deduped_and_nonexistent_skipped(self):
        shared = self.touch("shared/Microsoft/Edge/Application/msedge.exe")
        result = self.call(
            {
                "PROGRAMFILES(X86)": str(self.root / "shared"),
                "PROGRAMFILES": str(self.root / "shared"),
            }
        )
        self.assertEqual(result, [shared])

    def test_playwright_env_and_localappdata_precedence(self):
        env_exe = self.touch("custom/chrome.exe")
        shell_old = self.touch(
            "local/ms-playwright/chromium_headless_shell-100/"
            "chrome-headless-shell-win64/chrome-headless-shell.exe"
        )
        shell_new = self.touch(
            "local/ms-playwright/chromium_headless_shell-200/"
            "chrome-headless-shell-win64/chrome-headless-shell.exe"
        )
        chromium_old = self.touch(
            "local/ms-playwright/chromium-100/chrome-win64/chrome.exe"
        )
        chromium_new = self.touch(
            "local/ms-playwright/chromium-200/chrome-win64/chrome.exe"
        )
        pf_chrome = self.touch("pf/Google/Chrome/Application/chrome.exe")
        result = self.call(
            {
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE": env_exe,
                "LOCALAPPDATA": str(self.root / "local"),
                "PROGRAMFILES": str(self.root / "pf"),
            }
        )
        self.assertEqual(
            result,
            [env_exe, shell_new, shell_old, chromium_new, chromium_old, pf_chrome],
        )

    def test_no_legacy_hardcoded_program_files(self):
        pf_chrome = self.touch("pf/Google/Chrome/Application/chrome.exe")
        result = self.call({"PROGRAMFILES": str(self.root / "pf")})
        self.assertEqual(result, [pf_chrome])


if __name__ == "__main__":
    unittest.main(verbosity=2)
