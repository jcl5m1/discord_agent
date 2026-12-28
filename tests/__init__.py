"""Tests. Importing the bot sets up logging to data/logs/bot.log: point it at a temporary
folder first, so test turns never appear in the real bot log. The update queue also goes to the
temporary folder: a live harness update (data/update_queue.json) must not hold test mail."""

import atexit
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path


def _isolate_from_dotenv() -> None:
    """The tests use the code defaults, not the settings of the live host (#1274).

    harness.config must not load .env, so HARNESS_NO_DOTENV is set before the first harness
    import. A shell that the harness started (an agent's shell) already has some .env values in
    its environment, so the settings named in .env and .env.example are removed too. A git
    worktree has no .env, and .env.example does not name every setting, so the settings that the
    harness code reads (os.environ.get / getenv / os.environ[...]) are removed too (#1373).
    Tests that need a setting patch it."""
    os.environ["HARNESS_NO_DOTENV"] = "1"
    root = Path(__file__).resolve().parent.parent
    for name in (".env", ".env.example"):
        path = root / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("#"):
                line = line.lstrip("#").strip()  # commented-out settings of .env.example too
            key, sep, _ = line.partition("=")
            key = key.strip()
            if sep and key.isidentifier() and key.isupper():
                os.environ.pop(key, None)
    read = re.compile(r'(?:environ\.get|getenv)\(\s*"([A-Z][A-Z0-9_]*)"|environ\["([A-Z][A-Z0-9_]*)"\]')
    for path in (root / "harness").rglob("*.py"):
        for m in read.finditer(path.read_text()):
            key = m.group(1) or m.group(2)
            if key not in _KEEP:
                os.environ.pop(key, None)


# System variables that the harness reads but that are not harness settings.
_KEEP = {"PATH", "HOME", "USER", "XDG_CONFIG_HOME", "INVOCATION_ID", "HARNESS_NO_DOTENV"}

_isolate_from_dotenv()


def _drop_early_harness_imports() -> None:
    """Import the harness again after the isolation (#2362).

    A bare `python -m unittest` discovers from the repo root: it imports harness.providers (a package)
    before this package, so harness.config already read the shell's settings. No test holds those
    modules yet, so they are removed and the next import reads the isolated environment."""
    for name in [n for n in sys.modules if n == "harness" or n.startswith("harness.")]:
        del sys.modules[name]


_drop_early_harness_imports()

from harness import delivered, logfile, update_queue  # noqa: E402

_LOG_DIR = tempfile.mkdtemp(prefix="harness-test-logs-")
logfile.LOG_DIR = Path(_LOG_DIR)
atexit.register(shutil.rmtree, _LOG_DIR, True)
update_queue.PATH = Path(_LOG_DIR) / "update_queue.json"
delivered.PATH = Path(_LOG_DIR) / "delivered_messages.json"
