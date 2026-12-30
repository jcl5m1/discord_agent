"""Agent sessions do not get the harness's secrets (#2761). All tokens here are made up."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import config
from harness.providers import base

ROOT = Path(__file__).resolve().parent.parent
FAKE = "made-up.discord.token"
# A fake agent CLI: it prints which of the two names it sees.
CLI = "import os, json; print(json.dumps([n for n in ('DISCORD_BOT_TOKEN', 'WORKLOG_TOKEN') if n in os.environ]))"


class SpawnTests(unittest.TestCase):
    def spawn(self, env):
        async def run():
            proc = await base.spawn_agent([sys.executable, "-c", CLI], label="t", env=env,
                                          stdout=asyncio.subprocess.PIPE)
            return json.loads((await proc.communicate())[0])

        with mock.patch.object(base, "scopes_available", return_value=False):
            return asyncio.run(run())

    def test_cli_does_not_see_the_bot_token(self):
        secrets = {"DISCORD_BOT_TOKEN": FAKE, "WORKLOG_TOKEN": "wl"}
        self.assertEqual(self.spawn({**os.environ, **secrets}), ["WORKLOG_TOKEN"])
        with mock.patch.dict(os.environ, secrets):
            self.assertEqual(self.spawn(None), ["WORKLOG_TOKEN"])
            self.assertEqual(os.environ["DISCORD_BOT_TOKEN"], FAKE)  # only the copy changes

    def test_worklog_token_stays(self):
        self.assertIn("DISCORD_BOT_TOKEN", config.AGENT_ENV_DROP)
        self.assertNotIn("WORKLOG_TOKEN", config.AGENT_ENV_DROP)


class ConfigTests(unittest.TestCase):
    """config.py in a folder of its own, with a made-up .env."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        (self.repo / "harness").mkdir()
        (self.repo / "harness" / "__init__.py").write_text("")
        shutil.copyfile(ROOT / "harness" / "config.py", self.repo / "harness" / "config.py")
        self.env = {k: v for k, v in os.environ.items() if k not in ("HARNESS_NO_DOTENV", "DISCORD_BOT_TOKEN")}

    def load(self, **env):
        code = ("import json, subprocess, sys; from harness import config as c; "
                f"child = subprocess.run([sys.executable, '-c', {CLI!r}], capture_output=True, text=True).stdout; "
                "print(json.dumps([c.BOT_TOKEN, json.loads(child), c.DROPPED_REAL_ENV]))")
        r = subprocess.run([sys.executable, "-c", code], cwd=self.repo, env={**self.env, **env},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_harness_has_the_token_and_its_children_do_not(self):
        (self.repo / ".env").write_text(f"DISCORD_BOT_TOKEN={FAKE}\n")
        self.assertEqual(self.load(WORKLOG_TOKEN="wl"), [FAKE, ["WORKLOG_TOKEN"], {}])

    def test_token_from_the_real_environment_is_kept_for_a_reexec(self):
        token, child, real = self.load(DISCORD_BOT_TOKEN=FAKE, WORKLOG_TOKEN="wl")
        self.assertEqual((token, child, real), (FAKE, ["WORKLOG_TOKEN"], {"DISCORD_BOT_TOKEN": FAKE}))

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_loader_sets_mode_600(self):
        path = self.repo / ".env"
        path.write_text(f"DISCORD_BOT_TOKEN={FAKE}\n")
        path.chmod(0o644)
        self.assertEqual(self.load()[0], FAKE)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


@unittest.skipIf(os.name == "nt", "setup.sh")
class SetupShTests(unittest.TestCase):
    def test_env_file_is_owner_only(self):
        code = re.search(r"<<'EOF'\n(import os, re\n.*?)\nEOF\n", (ROOT / "setup.sh").read_text(), re.S)[1]
        for before in (None, 0o644):
            with self.subTest(before=before), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp, ".env")
                Path(tmp, ".env.example").write_text("DISCORD_BOT_TOKEN=\nA=\n")
                if before:
                    path.write_text("A=kept\n")
                    path.chmod(before)
                subprocess.run([sys.executable, "-c", code], cwd=tmp, check=True,
                               env={**os.environ, "ANSWERS": f"DISCORD_BOT_TOKEN={FAKE}"})
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertIn(f"DISCORD_BOT_TOKEN={FAKE}\n", path.read_text())


if __name__ == "__main__":
    unittest.main()
