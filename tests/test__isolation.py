"""Run the test isolation first, also in `python -m unittest discover -s tests` (#2362).

That command imports each test file as a top-level module, so tests/__init__.py (the isolation from
the host's settings) does not run by itself. Discovery imports the files in name order, and this file
sorts first, so the import below isolates the environment before any test file imports the harness."""

import tests  # noqa: F401
