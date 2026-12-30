"""The bot starts on Windows, which has no pwd, fcntl and other Unix modules (#2775).

From 12-13 to 12-30 the bot of arcade-rtx5070 did not start: harness/nonraw.py imported pwd at the top."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNIX_ONLY = ("pwd", "grp", "fcntl", "resource", "termios", "pty", "tty", "syslog")
CODE = f"""
import sys
from pathlib import Path
for name in {UNIX_ONLY!r}:
    sys.modules[name] = None  # import raises ModuleNotFoundError, as on Windows
from harness import config
config.DATA_DIR = Path(sys.argv[1])
import harness.bot, harness.watchdog, harness.uptime
from harness import nonraw
config.NONRAW_USER = "pf-nonraw"
print(nonraw.check())
try:
    nonraw.require("kimi")
except nonraw.NonrawRefused:
    print("refused")
"""


class WindowsImportTests(unittest.TestCase):
    def test_processes_import_without_unix_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HARNESS_NO_DOTENV": "1", "PYTHONPATH": str(ROOT)}
            out = subprocess.run([sys.executable, "-c", CODE, tmp], cwd=ROOT, env=env, capture_output=True,
                                 text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertIn("(False, ", out.stdout)  # the wall for non-raw providers stays closed
        self.assertIn("refused", out.stdout)

    def test_run_ps1_starts_the_bot_again(self):
        text = (ROOT / "run.ps1").read_text(encoding="utf-8")
        self.assertRegex(text, r"while \(\$true\)")
        self.assertNotRegex(text, re.compile(r"^\s*exit\b", re.M))


if __name__ == "__main__":
    unittest.main()
