"""happy_eyeballs (#1627): a dead address costs DELAY_S, not its connect timeout; the first family wins when it works.

No network: local listeners. A "dead" address is a listener with a full accept queue (Linux drops the SYN, so the
connect gets no answer, as on a dead IPv6 path).

    .venv/bin/python -m unittest tests.test_happy_eyeballs
"""

import socket
import time
import unittest
from unittest import mock

from harness import gmail, happy_eyeballs as he

V6, V4 = socket.AF_INET6, socket.AF_INET


def info(port: int, fam: int = V4, host: str = "127.0.0.1"):
    sa = (host, port) if fam == V4 else (host, port, 0, 0)
    return (fam, socket.SOCK_STREAM, 6, "", sa)


class HappyEyeballsTest(unittest.TestCase):
    def setUp(self):
        self.socks = []
        self.live = self._listen(8)
        self.dead = self._listen(0)
        for _ in range(4):  # fill the accept queue: later SYNs get no answer
            c = socket.socket()
            c.setblocking(False)
            c.connect_ex(("127.0.0.1", self.dead))
            self.socks.append(c)
        time.sleep(0.05)

    def _listen(self, backlog: int) -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(backlog)
        self.socks.append(s)
        return s.getsockname()[1]

    def tearDown(self):
        for s in self.socks:
            s.close()

    def _closed_port(self) -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def test_dead_address_costs_the_delay_only(self):
        t = time.monotonic()
        s = he.race([info(self.dead), info(self.live)], timeout=60, delay=0.2)
        took = time.monotonic() - t
        self.assertEqual(s.getpeername()[1], self.live)
        self.assertEqual(s.gettimeout(), 60)  # the caller's timeout on the connected socket
        s.close()
        self.assertLess(took, 2)
        self.assertGreaterEqual(took, 0.15)

    def test_first_address_wins_when_it_works(self):
        s = he.race([info(self.live), info(self.dead)], timeout=10, delay=5)
        self.assertEqual(s.getpeername()[1], self.live)
        s.close()

    def test_refused_starts_the_next_at_once(self):
        t = time.monotonic()
        s = he.race([info(self._closed_port()), info(self.live)], timeout=10, delay=5)
        self.assertEqual(s.getpeername()[1], self.live)
        s.close()
        self.assertLess(time.monotonic() - t, 1)

    def test_all_refused_raises(self):
        with self.assertRaises(ConnectionRefusedError):
            he.race([info(self._closed_port()), info(self._closed_port())], timeout=10, delay=5)

    def test_timeout_limits_the_whole_race(self):
        t = time.monotonic()
        with self.assertRaises(TimeoutError):
            he.race([info(self.dead), info(self.dead)], timeout=0.5, delay=0.1)
        self.assertLess(time.monotonic() - t, 2)

    def test_families_take_turns(self):
        infos = [info(1, V6, "::1"), info(2, V6, "::1"), info(3, V6, "::1"), info(4), info(5)]
        self.assertEqual([i[4][1] for i in he.interleave(infos)], [1, 4, 2, 5, 3])

    @unittest.skipUnless(socket.has_ipv6, "no IPv6 socket support")
    def test_dual_stack_dead_ipv6_uses_ipv4(self):
        # a dead IPv6 address first (as Google's on 28palomas since 12-14) and a live IPv4 one
        s6 = socket.socket(V6)
        try:
            s6.bind(("::1", 0))
        except OSError:
            self.skipTest("no ::1")
        s6.listen(0)
        self.socks.append(s6)
        port6 = s6.getsockname()[1]
        for _ in range(4):
            c = socket.socket(V6)
            c.setblocking(False)
            c.connect_ex(("::1", port6))
            self.socks.append(c)
        time.sleep(0.05)
        fake = [info(port6, V6, "::1"), info(self.live)]
        t = time.monotonic()
        with mock.patch.object(he.socket, "getaddrinfo", return_value=fake):
            s = he.create_connection(("dual.example", 443), timeout=30)
        self.assertEqual((s.family, s.getpeername()[1]), (V4, self.live))
        s.close()
        self.assertLess(time.monotonic() - t, 2)

    def test_one_family_as_before(self):
        with mock.patch.object(he.socket, "getaddrinfo", return_value=[info(self.live)]), \
                mock.patch.object(he, "_original", return_value="orig") as orig, \
                mock.patch.object(he, "race") as race:
            self.assertEqual(he.create_connection(("v4only.example", 443), timeout=5), "orig")
        orig.assert_called_once()
        race.assert_not_called()

    def test_installed_by_gmail(self):
        self.assertIs(socket.create_connection, he.create_connection)
        self.assertTrue(gmail.happy_eyeballs)


if __name__ == "__main__":
    unittest.main()
