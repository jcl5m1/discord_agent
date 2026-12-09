"""Watchdog: a frozen harness unit is thawed (#1068).

    .venv/bin/python -m unittest tests.test_watchdog
"""

import unittest
from unittest import mock

from harness import service, watchdog


class FrozenTests(unittest.TestCase):
    def test_running_unit_is_left_alone(self):
        with mock.patch.object(service, "freezer_state", return_value="running"), \
                mock.patch.object(service, "thaw") as thaw, mock.patch.object(watchdog, "_post_all") as post:
            self.assertFalse(watchdog._check_frozen([1]))
        thaw.assert_not_called()
        post.assert_not_called()

    def test_frozen_unit_is_thawed_and_reported(self):
        for state in ("frozen", "freezing"):
            with mock.patch.object(service, "freezer_state", return_value=state), \
                    mock.patch.object(service, "thaw", return_value=True) as thaw, \
                    mock.patch.object(watchdog, "_post_all") as post:
                self.assertTrue(watchdog._check_frozen([1]))
            thaw.assert_called_once_with(service.BOT_UNIT)
            self.assertEqual(post.call_args.args[0], [1])
            self.assertIn("The watchdog thawed it.", post.call_args.args[1])

    def test_failed_thaw_says_how(self):
        with mock.patch.object(service, "freezer_state", return_value="frozen"), \
                mock.patch.object(service, "thaw", return_value=False), \
                mock.patch.object(watchdog, "_post_all") as post:
            self.assertTrue(watchdog._check_frozen([]))
        self.assertIn("systemctl --user thaw discord-agent.service", post.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
