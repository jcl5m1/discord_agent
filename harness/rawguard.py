"""PreToolUse hook: agents must not open raw (unblurred) recordings (#2746, request of #2740).

The check is in another repo: placeframe-nav/ops/raw_watch.py, command `hook`. It reads the hook JSON on stdin.
It refuses with exit 2 and "Refused: ..." on stderr. This wrapper makes a fault of that script harmless:
`python3 missing.py` and an argparse error also end with exit 2, and Claude Code
would then refuse every Read and Bash call of every agent.

So the wrapper gives exit 2 only when the script gives exit 2 and its stderr starts with "Refused:". It allows the
call (exit 0) in all other cases: no script, crash, wrong output, timeout.

The Claude provider adds this hook to each session (guard_settings in harness/providers/claude.py, `RAW_GUARD`).
Standalone (standard library only), so it runs with `python -I`.

    python -I harness/rawguard.py /path/to/raw_watch.py
"""

from __future__ import annotations

import os
import subprocess
import sys

PYTHON = "/usr/bin/python3"
TIMEOUT = 10.0  # seconds; below the timeout of the hook itself (15 s)


def main(argv: list[str]) -> int:
    try:
        script = argv[0]
        if not os.path.isfile(script):
            return 0
        # The script reads the hook JSON from this process's stdin.
        r = subprocess.run([PYTHON, "-I", script, "hook"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=TIMEOUT)
        if r.returncode != 2 or not r.stderr.startswith(b"Refused:"):
            return 0
        sys.stderr.write(r.stderr.decode("utf-8", "replace"))
    except Exception:  # never block the tool calls because of a fault here
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
