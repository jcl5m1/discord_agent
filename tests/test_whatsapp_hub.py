"""WhatsApp Agents hub (#1588): command parsing, agent names, help text, reply routing.

No network: neonize's client and the worklog are fakes. Never sends a real WhatsApp message.

    .venv/bin/python -m unittest tests.test_whatsapp_hub
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from harness import bot, config, whatsapp, whatsapp_hub as hub
from harness.worklog import Task, Worker, Worklog
from tests.test_whatsapp import FakeClient, FakeInteraction
from tests.test_worklog_service import TwoBotBase

NOW = 1_800_000_000.0


def state_with(names, tasks=()):
    st = Worklog()
    for i, name in enumerate(names):
        st.workers[name] = Worker(name, seen=NOW - 60 * (i + 1))
    for t in tasks:
        st.tasks[t.num] = t
    return st


AGENTS = ["placeframe@28palomas-rtx3090", "placeframe-worker-3@28palomas-rtx3090",
          "harness@gx10-645d", "harness@acerhelios300", "harness-2@28palomas-rtx3090",
          "scara@acerhelios300"]


class ParseTest(unittest.TestCase):
    def test_help_words(self):
        for text in ("help", "HELP", " ? ", "/help"):
            self.assertEqual(hub.parse(text), ("help", ()))

    def test_send(self):
        self.assertEqual(hub.parse("@placeframe is the build green?"),
                         ("send", ("placeframe", "is the build green?")))
        self.assertEqual(hub.parse("@scara: hi\nline 2"), ("send", ("scara", "hi\nline 2")))
        self.assertEqual(hub.parse("@scara")[0], "unknown")  # no text

    def test_add(self):
        self.assertEqual(hub.parse("add: fix the login page #placeframe/app"),
                         ("add", ("fix the login page", "placeframe/app")))
        self.assertEqual(hub.parse("Add:  fix #12 crash"), ("add", ("fix #12 crash", "")))
        self.assertEqual(hub.parse("add: #placeframe")[0], "unknown")

    def test_lists_status_reply(self):
        self.assertEqual(hub.parse("Agents"), ("agents", ()))
        self.assertEqual(hub.parse("items"), ("items", ()))
        self.assertEqual(hub.parse("todo"), ("todo", ()))
        self.assertEqual(hub.parse("status #1588"), ("status", (1588,)))
        self.assertEqual(hub.parse("#1588 yes, go ahead"), ("reply", (1588, "yes, go ahead")))
        self.assertEqual(hub.parse("hello there"), ("unknown", ()))


class MatchTest(unittest.TestCase):
    def test_rules(self):
        self.assertEqual(hub.match_agent("placeframe", AGENTS), ("placeframe@28palomas-rtx3090", []))
        self.assertEqual(hub.match_agent("scara", AGENTS), ("scara@acerhelios300", []))
        self.assertEqual(hub.match_agent("harness@gx", AGENTS), ("harness@gx10-645d", []))
        self.assertEqual(hub.match_agent("Harness-2", AGENTS), ("harness-2@28palomas-rtx3090", []))
        self.assertEqual(hub.match_agent("placeframe-w", AGENTS),
                         ("placeframe-worker-3@28palomas-rtx3090", []))

    def test_ambiguous_and_unknown(self):
        name, cands = hub.match_agent("harness", AGENTS)
        self.assertIsNone(name)
        self.assertEqual(set(cands), {"harness@gx10-645d", "harness@acerhelios300"})
        self.assertEqual(hub.match_agent("nobody", AGENTS), (None, []))

    def test_agent_names_skip_people_subagents_and_gone(self):
        st = state_with(AGENTS[:2] + ["johnny@lgitech.net", "harness-2@28palomas-rtx3090/sub-8",
                                      "human:dashboard", hub.HUB_WORKER])
        st.workers["old@m"] = Worker("old@m", seen=NOW - 10 * 86400)
        self.assertEqual(hub.agent_names(st, NOW), AGENTS[:2])


class HelpTest(unittest.TestCase):
    def test_help_lists_every_command_with_example(self):
        for part in ("@agent", "@placeframe", "add:", "#placeframe", "agents", "items", "todo",
                     "status N", "status 1588", "#N text", "#1588", "help"):
            self.assertIn(part, hub.HELP_TEXT)
        self.assertLess(len(hub.HELP_TEXT.splitlines()), 16)  # one phone screen
        # Every command that the help names parses to itself.
        for example, cmd in (("@placeframe is the build green?", "send"),
                             ("add: fix the login page #placeframe", "add"), ("agents", "agents"),
                             ("items", "items"), ("todo", "todo"), ("status 1588", "status"),
                             ("#1588 yes, go ahead", "reply"), ("help", "help")):
            self.assertEqual(hub.parse(example)[0], cmd)
            self.assertIn(example, hub.HELP_TEXT)

    def test_group_help_points_to_hub(self):
        text = hub.group_help("scara", "scara@acerhelios300")
        self.assertIn("scara@acerhelios300", text)
        self.assertIn(hub.HUB_NAME, text)
        self.assertIn("stop", text)


class HandleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.st = state_with(AGENTS, [
            Task(7, "Fix login", status="claimed", owner="scara@acerhelios300", prio=1,
                 notes=[(NOW, "scara@acerhelios300", "half done")]),
            Task(8, "Pick a color", status="blocked", owner="placeframe@28palomas-rtx3090",
                 result="Which color, red or blue?"),
            Task(9, "Open thing"),
        ])
        self.calls = []

        async def run_wl(argv, worker):
            self.calls.append((argv, worker))
            if argv[0] == "add":
                return True, f"added #42 {argv[1]}"
            return True, "ok"
        self.run_wl = run_wl

    async def ask(self, text):
        return await hub.handle(text, self.st, self.run_wl, now=NOW)

    async def test_send_marks_reply_route(self):
        out = await self.ask("@scara are you done?")
        self.assertEqual(out, "✉️ sent to scara@acerhelios300")
        argv, worker = self.calls[0]
        self.assertEqual(worker, hub.HUB_WORKER)
        self.assertEqual(argv[:2], ["send", "scara@acerhelios300"])
        self.assertIn("are you done?", argv[2])
        self.assertIn(f'wl send {hub.HUB_WORKER} "..."', argv[2])

    async def test_send_ambiguous_lists_candidates(self):
        out = await self.ask("@harness hi")
        self.assertIn("@harness@gx10-645d", out)
        self.assertIn("@harness@acerhelios300", out)
        out = await self.ask("@nobody hi")
        self.assertIn("No agent 'nobody'", out)
        self.assertEqual(self.calls, [])

    async def test_add(self):
        out = await self.ask("add: fix the login page #placeframe")
        self.assertEqual(out, "➕ added #42 [placeframe]")
        self.assertEqual(self.calls[0], (["add", "fix the login page", "--topic", "placeframe"], hub.HUB_WORKER))

    async def test_reply_to_item_owner(self):
        out = await self.ask("#8 blue")
        self.assertEqual(out, "✉️ sent to placeframe@28palomas-rtx3090 (re #8)")
        argv, _ = self.calls[0]
        self.assertEqual(argv[:2], ["send", "placeframe@28palomas-rtx3090"])
        self.assertEqual(argv[-2:], ["--task", "8"])
        self.assertEqual(await self.ask("#99 x"), "No item #99.")
        await self.ask("#9 note this")
        self.assertEqual(self.calls[-1][0][:2], ["note", "9"])

    async def test_lists(self):
        self.assertIn("scara@acerhelios300 #7", await self.ask("agents"))
        items = await self.ask("items")
        self.assertIn("#7 p1", items)
        self.assertIn("#9", items)
        self.assertNotIn("#8", items)  # blocked: in todo
        todo = await self.ask("todo")
        self.assertIn("#8 Pick a color", todo)
        self.assertIn("red or blue", todo)
        status = await self.ask("status 7")
        self.assertIn("#7 claimed by scara@acerhelios300", status)
        self.assertIn("Last: half done", status)

    async def test_unknown_and_help(self):
        self.assertIn("help", await self.ask("hello"))
        self.assertEqual(await self.ask("?"), hub.HELP_TEXT)


def owner_ev(chat, sender="15551112222", text="help", msg_id="m1"):
    src = NS(IsFromMe=False, IsGroup=True, Chat=NS(User=chat), Sender=NS(User=sender, Server="s.whatsapp.net"),
             SenderAlt=NS(User=""))
    return NS(Info=NS(MessageSource=src, ID=msg_id, Pushname="me"), Message=text)


class BridgeHubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in [mock.patch.object(whatsapp, "NewAClient", FakeClient),
                  mock.patch.object(config, "DATA_DIR", Path(self.tmp.name)),
                  mock.patch.object(config, "WHATSAPP_OWNER", "+1 555 111 2222"),
                  mock.patch.object(whatsapp, "extract_text", lambda m: m)]:
            p.start()
            self.addCleanup(p.stop)
        self.store = mock.Mock()
        self.store.all.return_value = []
        self.wa = whatsapp.WhatsAppBridge(self.store, mock.AsyncMock())
        self.wa.ready.set()
        c = self.wa.client
        c.send_message = mock.AsyncMock()
        c.create_group = mock.AsyncMock(return_value=NS(
            JID=NS(User="120363999"), Participants=[NS(Error=0, PhoneNumber=NS(User="15551112222"), JID=NS(User="x"))]))
        c.get_group_invite_link = mock.AsyncMock(return_value="https://chat.whatsapp.com/x")

    def sent(self):
        return [(call.args[0].User, call.args[1]) for call in self.wa.client.send_message.await_args_list]

    async def test_ensure_hub_creates_once_saves_and_posts_help(self):
        self.assertTrue(await self.wa.ensure_hub())
        self.assertFalse(await self.wa.ensure_hub())
        self.wa.client.create_group.assert_awaited_once()
        self.assertEqual(self.wa.client.create_group.await_args.args[0], hub.HUB_NAME)
        self.assertEqual(hub.load_jid(Path(self.tmp.name)), "120363999")
        self.assertEqual(self.sent(), [("120363999", whatsapp.to_whatsapp_markdown(hub.HELP_TEXT))])
        # A new bridge (after a restart) knows the hub.
        self.assertEqual(whatsapp.WhatsAppBridge(self.store, mock.AsyncMock()).hub_jid, "120363999")

    async def test_hub_message_runs_command_owner_only(self):
        await self.wa.ensure_hub()
        self.wa.client.send_message.reset_mock()
        self.wa.on_hub = mock.AsyncMock(return_value="✉️ sent to scara@acerhelios300")
        await self.wa._on_message_event(None, owner_ev("120363999", sender="19998887777", text="@scara hi"))
        await asyncio.sleep(0)
        self.wa.on_hub.assert_not_called()  # not the owner
        await self.wa._on_message_event(None, owner_ev("120363999", text="@scara hi", msg_id="m2"))
        await asyncio.sleep(0.01)
        self.wa.on_hub.assert_awaited_once_with("@scara hi")
        self.assertEqual(self.sent(), [("120363999", "✉️ sent to scara@acerhelios300")])
        self.wa.on_message.assert_not_called()

    async def test_forward_to_hub(self):
        await self.wa.ensure_hub()
        self.wa.client.send_message.reset_mock()
        await self.wa.forward_to_hub("scara@acerhelios300", "all done", 7)
        self.assertEqual(self.sent(), [("120363999", "*scara@acerhelios300* (re #7):\nall done")])


class DiscordTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.wa = mock.Mock(linked=True, hub_jid=None)

        async def ensure_hub():
            self.wa.hub_jid = "120363999"
            return True
        self.wa.ensure_hub = ensure_hub
        self.wa.hub_invite_link = mock.AsyncMock(return_value="https://chat.whatsapp.com/x")
        self.wa.send_text = mock.AsyncMock()
        for p in [mock.patch.object(bot, "wa", self.wa), mock.patch.object(config, "WHATSAPP_ENABLED", True)]:
            p.start()
            self.addCleanup(p.stop)

    async def test_whatsapp_hub_option(self):
        inter = FakeInteraction()
        await bot.cmd_whatsapp.callback(inter, hub=True)
        self.assertIn("Agents hub** created", inter.sent[-1][0])
        self.assertIn("https://chat.whatsapp.com/x", inter.sent[-1][0])

    async def test_help_in_channel_group(self):
        inst = NS(name="scara", stopped=False, channel_id=1)
        with mock.patch.object(bot.client, "wait_until_ready", mock.AsyncMock()), \
                mock.patch.object(bot, "worklog", None):
            await bot._process_whatsapp_message(inst, "help", "me")
        text = self.wa.send_text.await_args.args[1]
        self.assertIn("*scara-bot* talks to one agent", text)
        self.assertIn(hub.HUB_NAME, text)


class HubRoutingTest(TwoBotBase):
    """An agent's `wl send whatsapp-hub` reaches only the bot with the hub, not an agent."""

    async def test_reply_goes_to_hub(self):
        got = []

        async def on_hub(sender, text, task):
            got.append((sender, text, task))
        self.a.hub_worker, self.a.on_hub_message = hub.HUB_WORKER, on_hub
        ok, out = await self.a.run(["send", "bob@m2", hub.agent_message("status?")], hub.HUB_WORKER)
        self.assertTrue(ok, out)
        await asyncio.sleep(0.3)  # a send does not wait (#2706): bot b delivers it when it hears it
        self.assertTrue(any(w == "bob@m2" and s == hub.HUB_WORKER for _, w, s, _ in self.delivered))
        ok, out = await self.b.run(["send", hub.HUB_WORKER, "all green"], "bob@m2")
        self.assertTrue(ok, out)
        await asyncio.sleep(0.3)
        self.assertEqual(got, [("bob@m2", "all green", None)])
        self.assertFalse(any(w == hub.HUB_WORKER for _, w, _, _ in self.delivered))


if __name__ == "__main__":
    unittest.main()
