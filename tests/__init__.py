"""Tests. Importing the bot sets up logging to data/logs/bot.log: point it at a temporary
folder first, so test turns never appear in the real bot log. The update queue also goes to the
temporary folder: a live harness update (data/update_queue.json) must not hold test mail."""

import atexit
import shutil
import tempfile
from pathlib import Path

from harness import logfile, update_queue

_LOG_DIR = tempfile.mkdtemp(prefix="harness-test-logs-")
logfile.LOG_DIR = Path(_LOG_DIR)
atexit.register(shutil.rmtree, _LOG_DIR, True)
update_queue.PATH = Path(_LOG_DIR) / "update_queue.json"
