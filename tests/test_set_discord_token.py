"""scripts/set-discord-token.sh with a fake curl, a fake systemctl and a fake .env (#2761).
All tokens here are made up."""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "set-discord-token.sh"


def made_up(bot_id: str, rest: str) -> str:
    return base64.urlsafe_b64encode(bot_id.encode()).decode().rstrip("=") + "." + rest


ID, OTHER_ID = "111111111111111111", "222222222222222222"
OLD, NEW, OTHER = made_up(ID, "old.OLDPART"), made_up(ID, "new.NEWPART"), made_up(OTHER_ID, "new.OTHERPART")
ENV = f"# settings\nA=1\nDISCORD_BOT_TOKEN={OLD}\nB=\"two words\"\n\n# end\nC=3"

# curl: logs its arguments, reads the header from stdin, and knows two good tokens.
CURL = f"""#!/bin/sh
echo "curl $*" >> "$FAKE_LOG"
[ -z "$FAKE_CURL_FAIL" ] || exit 6
case "$(cat)" in
  "Authorization: Bot {NEW}") printf '%s\\n200' '{json.dumps({"id": ID, "username": "testbot"})}' ;;
  "Authorization: Bot {OTHER}") printf '%s\\n200' '{json.dumps({"id": OTHER_ID, "username": "otherbot"})}' ;;
  *) printf '%s\\n401' '{{"message": "401: Unauthorized"}}' ;;
esac
"""
SYSTEMCTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
[ "$2" != is-active ] || { echo "$FAKE_STATE"; [ "$FAKE_STATE" = active ]; }
"""
UNITS = "discord-agent.service discord-agent-watchdog.service"


@unittest.skipIf(os.name == "nt", "bash script")
class SetDiscordTokenTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.repo, bin_dir = self.dir / "repo", self.dir / "bin"
        (self.repo / "scripts").mkdir(parents=True)
        bin_dir.mkdir()
        self.script = self.repo / "scripts" / SCRIPT.name
        shutil.copy(SCRIPT, self.script)
        for name, text in (("curl", CURL), ("systemctl", SYSTEMCTL), ("sleep", "#!/bin/sh\n")):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        self.log = self.dir / "log"
        self.log.write_text("")
        self.env_file = self.repo / ".env"
        self.env_file.write_text(ENV)
        self.env_file.chmod(0o644)
        self.env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                    "FAKE_STATE": "active", "FAKE_CURL_FAIL": ""}

    def run_script(self, token, *args, **env):
        r = subprocess.run(["bash", str(self.script), *args], input=token + "\n", text=True, capture_output=True,
                           cwd="/", env={**self.env, **env}, timeout=30)
        self.calls = self.log.read_text()
        for secret in (OLD, NEW, OTHER, "OLDPART", "NEWPART", "OTHERPART"):
            self.assertNotIn(secret, r.stdout + r.stderr + self.calls)  # not printed, not in an argument
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()),
                         [".env", "scripts"] if self.env_file.exists() else ["scripts"])  # no backup, no temp file
        return r

    def assert_unchanged(self, r):
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Nothing changed", r.stderr)
        self.assertEqual(self.env_file.read_text(), ENV)
        self.assertNotIn("systemctl", self.calls)

    def test_good_token(self):
        r = self.run_script(NEW)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Bot: testbot", r.stdout)
        self.assertEqual(self.env_file.read_text(), ENV.replace(OLD, NEW))
        self.assertEqual(self.env_file.stat().st_mode & 0o777, 0o600)
        self.assertIn(f"systemctl --user restart {UNITS}\n", self.calls)
        self.assertIn("discord-agent.service: active", r.stdout)

    def test_no_restart(self):
        r = self.run_script(NEW, "--no-restart")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.env_file.read_text(), ENV.replace(OLD, NEW))
        self.assertNotIn("systemctl", self.calls)

    def test_bot_not_active_is_an_error(self):
        r = self.run_script(NEW, FAKE_STATE="failed")
        self.assertEqual(r.returncode, 1)
        self.assertIn("discord-agent.service: failed", r.stdout)

    def test_refused_tokens_change_nothing(self):
        self.assert_unchanged(self.run_script(made_up(ID, "wrong.token")))
        self.assertIn("curl", self.calls)
        self.assert_unchanged(self.run_script(NEW, FAKE_CURL_FAIL="1"))
        r = self.run_script(OTHER)
        self.assert_unchanged(r)
        self.assertIn("another bot", r.stderr)

    def test_text_that_is_no_token_is_not_sent(self):
        for text in ("", "no token", 'a.b.c"'):
            self.assert_unchanged(self.run_script(text))
        self.assertEqual(self.calls, "")

    def test_token_as_argument_is_refused_and_not_repeated(self):
        r = self.run_script("", NEW)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(self.env_file.read_text(), ENV)

    def test_missing_or_double_line(self):
        self.env_file.write_text("A=1")
        r = self.run_script(NEW, "--no-restart")
        self.assertIn("did not check", r.stdout)
        self.assertEqual(self.env_file.read_text(), f"A=1\nDISCORD_BOT_TOKEN={NEW}\n")
        self.env_file.write_text(f"DISCORD_BOT_TOKEN={OLD}\r\nA=1\r\nDISCORD_BOT_TOKEN={OLD}\r\n")
        self.run_script(NEW, "--no-restart")
        self.assertEqual(self.env_file.read_bytes().decode(), f"DISCORD_BOT_TOKEN={NEW}\r\nA=1\r\n")


if __name__ == "__main__":
    unittest.main()
