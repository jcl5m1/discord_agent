"""The raw recordings hook: it passes a refusal on, and a fault of the check allows the call (#2746).

    .venv/bin/python -m unittest tests.test_rawguard
"""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import rawguard
from harness.providers import claude

EVENT = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/synthetic/raw/a.insv"}})
# A fake check with the contract of raw_watch.py: a refusal for /synthetic/raw, and bad JSON allows.
CHECK = """
import json, sys
assert sys.argv[1:] == ["hook"]
try:
    event = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
if "/synthetic/raw" in json.dumps(event):
    print("Refused: synthetic reason", file=sys.stderr)
    sys.exit(2)
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.script = Path(tmp.name) / "fake check.py"  # a space: the hook command must quote it

    def fake(self, code):
        self.script.write_text(code)


class HookTests(Base):
    def run_hook(self, event=EVENT, args=None):
        args = [str(self.script)] if args is None else args
        return subprocess.run([sys.executable, "-I", rawguard.__file__, *args], input=event,
                              capture_output=True, text=True, timeout=30)

    def assertAllows(self, r):
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_refusal_passes_through(self):
        self.fake(CHECK)
        r = self.run_hook()
        self.assertEqual((r.returncode, r.stderr), (2, "Refused: synthetic reason\n"))

    def test_other_call_allows(self):
        self.fake(CHECK)
        self.assertAllows(self.run_hook('{"tool_name": "Bash", "tool_input": {"command": "ls"}}'))

    def test_bad_json_allows(self):
        self.fake(CHECK)
        self.assertAllows(self.run_hook("not json"))

    def test_missing_script_allows(self):
        self.assertAllows(self.run_hook())
        self.assertAllows(self.run_hook(args=[]))

    def test_faults_allow(self):
        for name, code in {
            "exit 2, no text": "import sys; sys.exit(2)",
            "argparse error": "import argparse; argparse.ArgumentParser().parse_args()",
            "Refused: not at the start": "import sys; sys.stderr.write('x Refused: y'); sys.exit(2)",
            "Refused: with exit 1": "import sys; sys.stderr.write('Refused: y'); sys.exit(1)",
            "Refused: on stdout": "import sys; print('Refused: y'); sys.exit(2)",
            "syntax error": "def (",
            "crash": "raise RuntimeError('x')",
            "signal": "import os; os.kill(os.getpid(), 9)",
        }.items():
            with self.subTest(name):
                self.fake(code)
                self.assertAllows(self.run_hook())

    def test_timeout_allows(self):
        self.fake("import sys, time\nprint('Refused: late', file=sys.stderr, flush=True)\ntime.sleep(20)\nsys.exit(2)")
        start = time.monotonic()
        with mock.patch.object(rawguard, "TIMEOUT", 0.5):
            self.assertEqual(rawguard.main([str(self.script)]), 0)
        self.assertLess(time.monotonic() - start, 10)

    def test_no_python_allows(self):
        self.fake(CHECK)
        with mock.patch.object(rawguard, "PYTHON", "/nonexistent/python3"):
            self.assertEqual(rawguard.main([str(self.script)]), 0)


class SettingsTests(Base):
    def settings(self, unit, raw):
        with mock.patch.object(claude.sys, "platform", "linux"), \
                mock.patch.multiple(claude.config, UNIT_GUARD=unit, RAW_GUARD=raw, RAW_GUARD_SCRIPT=str(self.script)):
            return claude.guard_settings()

    def hooks(self, unit, raw):
        entries = json.loads(self.settings(unit, raw))["hooks"]["PreToolUse"]
        return [(e["matcher"], os.path.basename(shlex.split(e["hooks"][0]["command"])[2])) for e in entries]

    def test_four_combinations(self):
        self.fake(CHECK)
        unit, raw = ("Bash", "unitguard.py"), ("Bash|Read", "rawguard.py")
        self.assertEqual(self.hooks(True, True), [unit, raw])
        self.assertEqual(self.hooks(True, False), [unit])
        self.assertEqual(self.hooks(False, True), [raw])
        self.assertIsNone(self.settings(False, False))

    def test_no_script_no_hook(self):
        self.assertEqual(self.hooks(True, True), [("Bash", "unitguard.py")])
        self.assertIsNone(self.settings(False, True))

    def test_command_runs_in_a_shell(self):
        self.fake(CHECK)
        hook = json.loads(self.settings(False, True))["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertGreater(hook["timeout"], rawguard.TIMEOUT)
        r = subprocess.run(hook["command"], shell=True, input=EVENT, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (2, "Refused: synthetic reason\n"))


if __name__ == "__main__":
    unittest.main()
