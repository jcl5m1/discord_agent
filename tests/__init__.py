"""Tests. Importing the bot sets up logging to data/logs/bot.log: point it at a temporary
folder first, so test turns never appear in the real bot log. The update queue also goes to the
temporary folder: a live harness update (data/update_queue.json) must not hold test mail."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path


def _isolate_from_dotenv() -> None:
    """The tests use the code defaults, not the settings of the live host (#1274).

    harness.config must not load .env, so HARNESS_NO_DOTENV is set before the first harness
    import. A shell that the harness started (an agent's shell) already has some .env values in
    its environment, so the settings named in .env and .env.example are removed too. Tests that
    need a setting patch it."""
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


_isolate_from_dotenv()

from harness import logfile, update_queue  # noqa: E402

_LOG_DIR = tempfile.mkdtemp(prefix="harness-test-logs-")
logfile.LOG_DIR = Path(_LOG_DIR)
atexit.register(shutil.rmtree, _LOG_DIR, True)
update_queue.PATH = Path(_LOG_DIR) / "update_queue.json"
