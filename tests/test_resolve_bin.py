"""resolve_bin: the configured agent CLI, else PATH, else an error that names the setting."""

import os
import shutil
import unittest
from unittest import mock

from harness import config
from harness.providers.base import BinaryNotFound, resolve_bin

POSIX = "/home/u/.local/bin/muse"
WINDOWS = "C:\\Users\\u\\.local\\bin\\muse"
WIN_ON_PATH = "C:\\Users\\u\\AppData\\Local\\Programs\\muse\\muse.cmd"


def _which(found: dict[str, str]):
    return lambda cmd, *a, **k: found.get(cmd)


class ResolveBinTests(unittest.TestCase):
    def run_with(self, configured, exists, on_path, name="muse"):
        with mock.patch.object(config, f"{name.upper()}_BIN", configured), \
                mock.patch.object(os.path, "isfile", lambda p: p in exists), \
                mock.patch.object(shutil, "which", _which(on_path)):
            return resolve_bin(name)

    def test_configured_file_exists(self):
        for path in (POSIX, WINDOWS):
            with self.subTest(path=path):
                self.assertEqual(self.run_with(path, {path}, {"muse": "/elsewhere/muse"}), path)

    def test_missing_falls_back_to_path(self):
        self.assertEqual(self.run_with(POSIX, set(), {"muse": "/usr/bin/muse"}), "/usr/bin/muse")
        self.assertEqual(self.run_with(WINDOWS, set(), {"muse": WIN_ON_PATH}), WIN_ON_PATH)

    def test_configured_without_extension_found_by_which(self):
        # On Windows, which() adds .cmd/.exe from PATHEXT to a configured path too.
        self.assertEqual(self.run_with(WINDOWS, set(), {WINDOWS: WINDOWS + ".cmd"}), WINDOWS + ".cmd")

    def test_bare_name_uses_path(self):
        self.assertEqual(self.run_with("claude", set(), {"claude": "/usr/bin/claude"}, "claude"),
                         "/usr/bin/claude")

    def test_bare_name_ignores_a_file_in_the_working_directory(self):
        with self.assertRaises(BinaryNotFound):
            self.run_with("claude", {"claude"}, {}, "claude")

    def test_missing_and_not_on_path(self):
        for path in (POSIX, WINDOWS):
            with self.subTest(path=path):
                with self.assertRaises(BinaryNotFound) as e:
                    self.run_with(path, set(), {})
                self.assertEqual(
                    str(e.exception),
                    f"muse not found: {path} does not exist and 'muse' is not on PATH. "
                    "Set MUSE_BIN in .env to the full path.")
                self.assertIsInstance(e.exception, FileNotFoundError)

    def test_each_provider_names_its_setting(self):
        for name in ("claude", "kimi", "muse"):
            with self.subTest(name=name), self.assertRaises(BinaryNotFound) as e:
                self.run_with(f"/nope/{name}", set(), {}, name)
            self.assertIn(f"Set {name.upper()}_BIN in .env", str(e.exception))

    def test_providers_use_the_resolver(self):
        from harness.providers.claude import ClaudeProvider
        from harness.providers.kimi import KimiProvider
        from harness.providers.muse import MuseProvider

        with mock.patch.object(config, "KIMI_BIN", "/nope/kimi"), \
                mock.patch.object(config, "MUSE_BIN", "/nope/muse"), \
                mock.patch.object(config, "CLAUDE_BIN", "/nope/claude"), \
                mock.patch.object(os.path, "isfile", lambda p: False), \
                mock.patch.object(shutil, "which", lambda cmd, *a, **k: f"/path/{os.path.basename(cmd)}"):
            self.assertEqual(ClaudeProvider()._build_cmd(None, None)[0], "/path/claude")
            self.assertEqual(KimiProvider()._build_cmd("hi", None, None)[0], "/path/kimi")
            self.assertEqual(MuseProvider()._build_cmd("hi", None, None)[0], "/path/muse")


if __name__ == "__main__":
    unittest.main()
