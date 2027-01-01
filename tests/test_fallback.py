"""Automatic Claude-to-secondary failover and session handoff.

    .venv/bin/python -m unittest tests.test_fallback
"""

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import bot, config, limits, login_offer, resume
from harness.instances import Instance, InstanceManager
from harness.providers.base import StreamEvent, TurnControl

_REAL_HARNESS_BRIEF = bot._harness_brief  # setUp patches bot._harness_brief


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.topics = []
        self.messages = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        self.messages.append(FakeStatus(self))
        return self.messages[-1]

    async def edit(self, **kwargs):
        self.topics.append(kwargs)


class FakeStatus:
    def __init__(self, channel=None):
        self.channel = channel or FakeChannel()
        self.edits = []
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)

    async def delete(self):
        self.deleted = True


class ScriptedProvider:
    supports_graceful_interrupt = False
    supports_live_input = False

    def __init__(self, *turns, on_turn=None):
        self.turns = [list(turn) for turn in turns]
        self.calls = []
        self.on_turn = on_turn

    def resolve_model(self, model):
        return model

    async def run_turn(self, workdir, prompt, session_id=None, model=None, **extra):
        self.calls.append({
            "workdir": workdir,
            "prompt": prompt,
            "session_id": session_id,
            "model": model,
            "extra": extra,
        })
        if self.on_turn:
            self.on_turn(self.calls[-1], extra)
        if not self.turns:
            raise AssertionError("unexpected provider turn")
        for event in self.turns.pop(0):
            yield event


def done(text, session_id):
    return [StreamEvent("done", text=text, session_id=session_id)]


def limited(reset_at, session_id="claude-session"):
    return [
        StreamEvent("session", session_id=session_id),
        StreamEvent("limit", text="usage limit reached", session_id=session_id, reset_at=reset_at),
    ]


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patches = [
            mock.patch.object(bot, "store", InstanceManager(self.root / "instances.json")),
            mock.patch.object(limits, "PATH", self.root / "usage_limit.json"),
            mock.patch.object(resume, "PATH", self.root / "interrupted_turns.json"),
            mock.patch.object(config, "AUTO_FALLBACK", True),
            mock.patch.object(config, "SECONDARY_PROVIDER", "kimi"),
            mock.patch.object(config, "SECONDARY_MODEL", "kimi-test"),
            # The Claude model chain (#444) has its own tests; here a limit goes to the secondary.
            mock.patch.object(config, "CLAUDE_MODEL_CHAIN", []),
            mock.patch.object(config, "PUBLIC_BASE_URL", None),
            # The sign-in offer before the fallback (#1779) has its own tests: here a limit falls back at once.
            mock.patch.object(config, "LOGIN_BEFORE_FALLBACK_S", 0),
            mock.patch.dict(login_offer._open, {}, clear=True),
            mock.patch.object(bot, "worklog", None),
            mock.patch.object(bot, "wa", None),
            mock.patch.object(bot, "_harness_brief", return_value="[test brief]\n"),
            mock.patch.object(bot, "_listening_ports", return_value=set()),
            mock.patch.object(bot, "_start_limit_resumer"),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        for target in (bot._active_turns, bot._turn_ended, bot._running_message,
                       bot._disregard_notes, bot._resume_counts):
            patch = mock.patch.dict(target, {}, clear=True)
            patch.start()
            self.addCleanup(patch.stop)

    def instance(self, **kwargs):
        inst = Instance(
            channel_id=17,
            name="fallback-agent",
            provider="claude",
            workdir=str(self.root),
            **kwargs,
        )
        bot.store.put(inst)
        return inst

    async def recover(self, inst, providers, prompt="build the feature"):
        status = FakeStatus()
        with mock.patch.object(bot, "get_provider", side_effect=providers.__getitem__):
            await bot._run_turn_recovering(inst, prompt, status)
        return status

    async def test_limit_event_immediately_fails_over_without_cutoff_record(self):
        reset_at = time.time() + 3600
        inst = self.instance()
        claude = ScriptedProvider(limited(reset_at))
        kimi = ScriptedProvider(done("secondary reply", "kimi-session"))

        await self.recover(inst, {"claude": claude, "kimi": kimi})

        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(len(kimi.calls), 1)
        self.assertIn("[automatic model fallback]", kimi.calls[0]["prompt"])
        self.assertIn("build the feature", kimi.calls[0]["prompt"])
        self.assertEqual(kimi.calls[0]["model"], "kimi-test")
        self.assertIsNotNone(limits.resume_at())
        self.assertFalse(limits.pending())
        self.assertIn("Secondary request:\nbuild the feature", inst.fallback_handoff)
        self.assertIn("Secondary reply:\nsecondary reply", inst.fallback_handoff)

    async def test_primary_and_secondary_sessions_are_captured_distinctly(self):
        inst = self.instance(session_id="claude-original")
        claude = ScriptedProvider(done("primary reply", "claude-new"))
        kimi = ScriptedProvider(done("secondary reply", "kimi-new"))
        status = FakeStatus()
        with mock.patch.object(bot, "get_provider", side_effect={"claude": claude, "kimi": kimi}.__getitem__):
            await bot._run_turn(inst, "primary request", status)
            await bot._run_turn(inst, "secondary request", status, use_fallback=True)

        self.assertEqual(inst.session_id, "claude-new")
        self.assertEqual(inst.secondary_session_id, "kimi-new")
        self.assertEqual(claude.calls[0]["session_id"], "claude-original")
        self.assertIsNone(kimi.calls[0]["session_id"])

    async def test_active_limit_routes_to_existing_secondary_session(self):
        now = time.time()
        reset_at = now + 3600
        inst = self.instance(session_id="claude-session", secondary_session_id="kimi-existing")
        expected_resume = limits.hit(reset_at, inst.channel_id, inst.name, "old", now=now, record=False)
        claude = ScriptedProvider()
        kimi = ScriptedProvider(done("continued", "kimi-existing"))

        await self.recover(inst, {"claude": claude, "kimi": kimi}, "next request")

        self.assertEqual(claude.calls, [])
        self.assertEqual(kimi.calls[0]["session_id"], "kimi-existing")
        self.assertIn("next request", kimi.calls[0]["prompt"])
        self.assertEqual(limits.resume_at(), expected_resume)

    async def test_primary_receives_handoff_after_reset_and_clears_it(self):
        now = time.time()
        limits.hit(now - 120, 17, "fallback-agent", "old", now=now, record=False)
        inst = self.instance(
            session_id="claude-session",
            secondary_session_id="kimi-session",
            fallback_handoff="Secondary request:\nold\n\nSecondary reply:\nfinished old work",
        )
        claude = ScriptedProvider(done("primary resumed", "claude-session"))
        kimi = ScriptedProvider()

        await self.recover(inst, {"claude": claude, "kimi": kimi}, "current request")

        self.assertEqual(kimi.calls, [])
        self.assertEqual(len(claude.calls), 1)
        self.assertIn("[model fallback]", claude.calls[0]["prompt"])
        self.assertIn("finished old work", claude.calls[0]["prompt"])
        self.assertIn("The user's current request:\ncurrent request", claude.calls[0]["prompt"])
        self.assertIsNone(inst.fallback_handoff)
        self.assertEqual(inst.session_id, "claude-session")
        self.assertEqual(inst.secondary_session_id, "kimi-session")

    def chain(self):
        patch = mock.patch.object(config, "CLAUDE_MODEL_CHAIN",
                                  ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"])
        patch.start()
        self.addCleanup(patch.stop)

    async def test_fable_limit_continues_on_opus_in_the_same_turn_and_session(self):
        self.chain()
        inst = self.instance(model="fable", session_id="claude-session")
        reset_at = time.time() + 3600
        claude = ScriptedProvider(limited(reset_at), done("opus finished", "claude-session"))
        kimi = ScriptedProvider()

        status = await self.recover(inst, {"claude": claude, "kimi": kimi})

        self.assertEqual([c["model"] for c in claude.calls], ["fable", "claude-opus-5-5"])
        self.assertEqual(claude.calls[1]["session_id"], "claude-session")
        self.assertIn("[usage limit] The Fable 5.2 usage limit stopped", claude.calls[1]["prompt"])
        self.assertIn("build the feature", claude.calls[1]["prompt"])
        self.assertEqual(kimi.calls, [])
        self.assertIsNone(limits.resume_at())  # no account gate: Claude still runs
        self.assertEqual(limits.model_resume_at("claude-fable-5-2"), reset_at + limits.RESUME_AFTER)
        notes = [e.get("content", "") for e in status.edits]
        self.assertTrue(any("Fable 5.2 limit reached: using Opus 5.5 until" in n for n in notes), notes)

    async def test_whole_chain_limited_goes_down_to_the_secondary(self):
        self.chain()
        inst = self.instance(model="fable", session_id="claude-session")
        now = time.time()
        claude = ScriptedProvider(limited(now + 3600), limited(now + 1800), limited(now + 7200))
        kimi = ScriptedProvider(done("kimi finished", "kimi-session"))

        await self.recover(inst, {"claude": claude, "kimi": kimi})

        self.assertEqual([c["model"] for c in claude.calls],
                         ["fable", "claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual(len(kimi.calls), 1)
        self.assertIn("build the feature", kimi.calls[0]["prompt"])
        # The account gate ends when the first model of the chain resets (opus here).
        self.assertEqual(limits.resume_at(), now + 1800 + limits.RESUME_AFTER)

    async def test_account_wide_limit_reaches_the_secondary_quickly(self):
        self.chain()
        inst = self.instance(model="fable")
        reset_at = time.time() + 3600
        claude = ScriptedProvider(limited(reset_at), limited(reset_at), limited(reset_at))
        kimi = ScriptedProvider(done("kimi finished", "kimi-session"))
        started = time.monotonic()

        await self.recover(inst, {"claude": claude, "kimi": kimi})

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(claude.calls), 3)
        self.assertEqual(len(kimi.calls), 1)
        # The next request goes straight to the secondary.
        claude2 = ScriptedProvider()
        kimi2 = ScriptedProvider(done("again", "kimi-session"))
        await self.recover(inst, {"claude": claude2, "kimi": kimi2}, "next request")
        self.assertEqual(claude2.calls, [])
        self.assertEqual(len(kimi2.calls), 1)

    async def test_own_model_returns_after_its_reset(self):
        self.chain()
        inst = self.instance(model="fable", session_id="claude-session")
        limits.hit_model("claude-fable-5-2", time.time() + 3600)
        claude = ScriptedProvider(done("on opus", "claude-session"))
        status = await self.recover(inst, {"claude": claude}, "first")
        self.assertEqual(claude.calls[0]["model"], "claude-opus-5-5")
        self.assertIn("Fable 5.2 limit: using Opus 5.5 until", status.edits[0]["content"])

        limits.hit_model("claude-fable-5-2", time.time() - 120)  # the reset has passed
        claude = ScriptedProvider(done("on fable", "claude-session"))
        await self.recover(inst, {"claude": claude}, "second")
        self.assertEqual(claude.calls[0]["model"], "fable")

    async def test_a_warm_big_session_stays_on_the_lower_model_after_the_reset(self):
        # #577: a switch back writes the whole context into the own model's cache.
        self.chain()
        inst = self.instance(model="fable", session_id="claude-session")
        now = time.time()
        limits.hit_model("claude-fable-5-2", now - 1200)  # reset 20 min ago
        state = {inst.channel_id: ("claude-session", "claude-opus-5-5", now - 600)}
        sizes = {inst.channel_id: ("claude-session", 300_000)}
        with mock.patch.dict(bot._session_model, state, clear=True), \
                mock.patch.dict(bot._context_size, sizes, clear=True):
            claude = ScriptedProvider(done("on opus", "claude-session"))
            status = await self.recover(inst, {"claude": claude}, "first")
            self.assertEqual(claude.calls[0]["model"], "claude-opus-5-5")
            self.assertIn("stays on Opus 5.5 while its cache is warm", status.edits[0]["content"])
            chain = bot.coordinator.claude_chain(inst)
            held = bot._held_model
            self.assertEqual(held(inst, "claude-fable-5-2", chain, now), "claude-opus-5-5")
            # Each of these ends the hold: an expired cache, a small (compacted) context, the time cap,
            # another session.
            self.assertIsNone(held(inst, "claude-fable-5-2", chain, now + config.CACHE_WARM_S))
            self.assertIsNone(held(inst, "claude-fable-5-2", chain, limits.model_reset_at("claude-fable-5-2") + config.MODEL_SWITCH_MAX_S))
            bot._context_size[inst.channel_id] = ("claude-session", 30_000)
            self.assertIsNone(held(inst, "claude-fable-5-2", chain, now))
            bot._context_size[inst.channel_id] = ("claude-session", 300_000)
            bot._session_model[inst.channel_id] = ("other-session", "claude-opus-5-5", now - 600)
            self.assertIsNone(held(inst, "claude-fable-5-2", chain, now))
            # The own model is not held back when the session was already on it.
            bot._session_model[inst.channel_id] = ("claude-session", "claude-fable-5-2", now - 600)
            self.assertIsNone(held(inst, "claude-fable-5-2", chain, now))

    async def test_secondary_off_disables_immediate_fallback(self):
        inst = self.instance(secondary_provider="")
        claude = ScriptedProvider(limited(time.time() + 3600))
        kimi = ScriptedProvider(done("must not run", "kimi-session"))

        await self.recover(inst, {"claude": claude, "kimi": kimi})

        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(kimi.calls, [])
        self.assertIsNone(inst.secondary_session_id)
        self.assertIsNone(inst.fallback_handoff)
        self.assertTrue(limits.pending())
        self.assertIn("build the feature", limits.take(inst.channel_id, clear_gate=False)[17]["prompt"])

    def test_secondary_model_selection_can_change_provider(self):
        self.assertEqual(
            bot._parse_secondary("claude", "kimi", "muse:spark-1.3"),
            ("muse", "spark-1.3"),
        )
        self.assertEqual(bot._parse_secondary("claude", "kimi", "k3"), ("kimi", "k3"))
        self.assertEqual(bot._parse_secondary("claude", "kimi", "off"), ("", None))
        with self.assertRaises(ValueError):
            bot._parse_secondary("claude", "kimi", "claude:opus")

    def test_secondary_provider_change_resets_only_secondary_session(self):
        inst = self.instance(
            session_id="claude-session",
            brief_version=6,
            worklog_briefed=True,
            secondary_session_id="kimi-session",
            secondary_brief_version=6,
            secondary_worklog_briefed=True,
            fallback_handoff="keep this handoff",
        )

        bot._set_secondary(inst, ("kimi", "another-kimi-model"))
        self.assertEqual(inst.secondary_session_id, "kimi-session")
        self.assertEqual(inst.secondary_brief_version, 6)
        self.assertTrue(inst.secondary_worklog_briefed)

        bot._set_secondary(inst, ("codex", "codex-model"))
        self.assertIsNone(inst.secondary_session_id)
        self.assertEqual(inst.secondary_brief_version, 0)
        self.assertFalse(inst.secondary_worklog_briefed)
        self.assertEqual(inst.session_id, "claude-session")
        self.assertEqual(inst.brief_version, 6)
        self.assertTrue(inst.worklog_briefed)
        self.assertEqual(inst.fallback_handoff, "keep this handoff")

    def test_brief_asks_for_decisions_for_you_block(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 17)
        self.assertIn('"Decisions for you" block', bot._HARNESS_BRIEF)
        worklog_brief = bot._WORKLOG_BRIEF.format(worker="w")
        self.assertIn('"Decisions for you" block', worklog_brief)
        self.assertIn("repeats\n  the same list", worklog_brief)

    def test_brief_says_no_block_when_nothing_is_needed(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 21)
        brief = " ".join(bot._WORKLOG_BRIEF.format(worker="w").split())
        self.assertIn("If nothing is needed from the user, do not use `wl block`; "
                      "use `wl note` (or `wl release`).", brief)

    def test_brief_says_waiting_items_get_a_date_or_dependency(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 23)
        brief = " ".join(bot._WORKLOG_BRIEF.format(worker="w").split())
        self.assertIn("must not start before a date or an event, do not leave it "
                      "open and ready", brief)
        self.assertIn("`wl defer <id> --until DATE`", brief)
        self.assertIn("If that event has no work item, add one.", brief)

    def test_brief_says_name_a_commit_only_after_git_show(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 25)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("names a commit only after `git show --stat <hash>` "
                      "lists its files", brief)

    def test_brief_text_change_raises_brief_version(self):
        # #1479: 7e21ea5 changed the onboarding without a new BRIEF_VERSION, so running sessions did not get
        # the pause rule. Each version pins its text: when you change the brief, raise BRIEF_VERSION and add
        # its hash here (do not change an old entry).
        import hashlib
        pins = {27: "aa578166be72adf6", 28: "8211a426201e69c2", 29: "74bd265b3eb2dbf6", 30: "d06b547b1b2e1f71",
                31: "8c9623a6c9757c1c", 32: "70fc824a4d4fab5f", 33: "d050172d05041ff5", 34: "65a52cec3cb3895e",
                35: "7e03e2a759482a7d", 36: "b6121fb5f9ecc7c1", 37: "7a7ecf3e834b8ae8", 38: "fbbfc41612631f45",
                39: "3537de313065227f",
                40: "2a1cbceb8e358b1f", 41: "66e5979482d88374", 42: "8c4896a08313cd12", 43: "d6ffe9ee8863e8b3",
                44: "bef637a7ab73ce23", 45: "eae68a862f8f6de5", 46: "7873d28b8f79447c",
                47: "0a741eea17d0ef50", 48: "e472fe639d7e26f9",
                49: "24254c20137609b4", 50: "ab4f1e9f5b2b45cd"}
        text = bot._HARNESS_BRIEF + "\0" + bot._WORKLOG_BRIEF
        if bot.BRIEF_VERSION >= 39:  # #2583: the remote-node paragraph is part of the onboarding text too
            text += "\0" + "".join(bot._REMOTE_NODE_TEXT.values()) + bot._REMOTE_NODES_RULES
        self.assertEqual(pins.get(bot.BRIEF_VERSION), hashlib.sha256(text.encode()).hexdigest()[:16],
                         "the onboarding text changed: raise bot.BRIEF_VERSION and pin the new text here")

    def test_brief_says_internal_reports_are_html_and_docs_are_external(self):
        # #2407 (user 12-28): HTML pages for internal reports, Google Docs for external sharing.
        self.assertGreaterEqual(bot.BRIEF_VERSION, 35)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("an internal report (for the user and agents) is an HTML page", brief)
        self.assertIn("Use a Google Doc only for a report that people outside the team must read", brief)
        self.assertIn("A report that waits for the user's decisions (HTML or Doc)", brief)
        self.assertNotIn("Reports are Google Docs", brief)
        self.assertIn("https://h/agents/a/t/files/reports/<topic>.html", bot._report_link("https://h/agents/a/t/files/"))
        self.assertIn("no stable link here yet", bot._report_link(None))

    def test_remote_nodes_show_only_where_the_ssh_config_has_them(self):
        # #2583: msi-gp66 and zbox are reachable only from the host whose ssh config has their Host entries.
        self.assertGreaterEqual(bot.BRIEF_VERSION, 39)
        self.assertIn("{remote_nodes}", bot._HARNESS_BRIEF)
        if "HARNESS_REMOTE_NODES" not in os.environ:  # #2587: the default names pf-mac too
            self.assertEqual(config.REMOTE_NODES, ["msi-gp66", "arcade-rtx5070", "zbox", "pf-mac"])
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config"
            with mock.patch.object(config, "REMOTE_NODES_SSH_CONFIG", cfg), \
                    mock.patch.object(config, "REMOTE_NODES", ["msi-gp66", "zbox"]):
                self.assertEqual(bot._remote_nodes(), "")  # no ssh config: no paragraph
                cfg.write_text("Host pf-mac\n  HostName 1.2.3.4\nHost *\n  User x\n")
                self.assertEqual(bot._remote_nodes(), "")  # no node entry (a pattern does not count)
                cfg.write_text("Host pf-mac\nHost zbox zbox-en5105\n  User johnny\n")
                text = " ".join(bot._remote_nodes().split())
                self.assertIn("`ssh zbox`", text)
                self.assertNotIn("msi-gp66", text)
                self.assertIn("wl lease node-<name>", text)
                cfg.write_text("Host msi-gp66\n  User AcradeProfile\nhost=zbox\n")
                text = " ".join(bot._remote_nodes().split())
                self.assertIn("`ssh msi-gp66`", text)
                self.assertIn("2. arcade-rtx5070 (if the job fits 10 GB and Windows); 3. msi-gp66 (if the job fits 8 GB "
                              "and Windows); 4. Colab; 5. Vast.ai", text)
                self.assertNotIn("`ssh arcade-rtx5070`", text)
                self.assertIn("`ssh zbox`", text)
                self.assertIn("ask the coordinator (harness-2)", text)
                with mock.patch.object(config, "REMOTE_NODES", []):  # HARNESS_REMOTE_NODES=""
                    self.assertEqual(bot._remote_nodes(), "")
                with mock.patch.object(config, "REMOTE_NODES", ["zbox"]):
                    self.assertNotIn("msi-gp66", bot._remote_nodes())
                # #2769: the user's arcade PC, with the noderun guard.
                with mock.patch.object(config, "REMOTE_NODES", ["msi-gp66", "arcade-rtx5070"]):
                    cfg.write_text("Host arcade-rtx5070\n  User ArcadeProfile\n")
                    text = " ".join(bot._remote_nodes().split())
                    self.assertIn("`ssh arcade-rtx5070 'python agent-work\\bin\\noderun.py check'` must print", text)
                    self.assertIn("Lease `node-arcade-rtx5070`", text)
                    cfg.write_text("Host msi-gp66\n  User AcradeProfile\nhost=zbox\n")
                # #2587: pf-mac (the user's MacBook) shows only with its Host entry, with the macnode guard.
                self.assertNotIn("pf-mac", bot._remote_nodes())
                with mock.patch.object(config, "REMOTE_NODES", ["msi-gp66", "zbox", "pf-mac"]):
                    self.assertNotIn("`ssh pf-mac`", bot._remote_nodes())
                    cfg.write_text("Host zbox\nHost pf-mac\n  HostName 100.94.211.72\n")
                    text = " ".join(bot._remote_nodes().split())
                    self.assertIn("`ssh pf-mac`", text)
                    self.assertIn("`~/agent-work/bin/macnode run --mem-mb <estimated MB> -- <command>`", text)
                    self.assertIn("If `~/agent-work/bin/macnode check` fails, do not use the Mac", text)
                    self.assertIn("not on the user's phone hotspot (johnnyFi)", text)
                    self.assertIn("at least 1 GB of physical RAM available", text)
                    self.assertIn("Lease `node-pf-mac`", text)
                    self.assertIn("`ssh zbox`", text)
                    self.assertIn("CUDA works", text)
                    self.assertNotIn("msi-gp66", text)
                    cfg.write_text("Host msi-gp66\n  User AcradeProfile\nhost=zbox\n")
                with mock.patch.object(bot.files, "files_dir", return_value=mock.MagicMock()), \
                        mock.patch.object(bot.files, "link_base", return_value=(None, False)), \
                        mock.patch.object(bot.store, "put"):
                    inst = mock.MagicMock()
                    inst.name = "x"
                    inst.ensure_web_token.return_value = "t"
                    self.assertIn("destroy each host when its job ends.\nRemote compute nodes",
                                  _REAL_HARNESS_BRIEF(inst))
                    cfg.unlink()
                    brief = _REAL_HARNESS_BRIEF(inst)
                    self.assertNotIn("Remote compute nodes", brief)
                    self.assertIn("destroy each host when its job ends.\nScratch space:", brief)

    def test_report_link_falls_back_to_the_tailnet_files_link(self):
        # #2408: where PUBLIC_BASE_URL is unset (28palomas), the dashboard server serves the folder on the tailnet.
        url = "https://m.ts.net:8100/f/<ftok>/a/"
        text = " ".join(bot._report_link(url, tailnet=True).split())
        self.assertIn(f"Give the user the link {url}reports/<topic>.html", text)
        self.assertIn("tailnet devices", text)
        self.assertIn("stable", text)
        self.assertIn("sandbox", text)
        served = bot._files_served(url, tailnet=True)
        self.assertIn(f"{url}<path>", served)
        self.assertIn("tailnet", served)
        self.assertNotIn("display inline in Discord", served)
        self.assertIn("display inline in Discord", bot._files_served("https://h/agents/a/t/files/"))
        self.assertIn("give the user file paths", bot._files_served(None))
        with mock.patch.object(bot.files, "files_dir", return_value=mock.MagicMock()), \
                mock.patch.object(bot.store, "put"), \
                mock.patch.object(bot.files, "link_base", return_value=(url, True)) as link_base:
            inst = mock.MagicMock()
            inst.name = "A"
            inst.ensure_web_token.return_value = "t"
            brief = " ".join(_REAL_HARNESS_BRIEF(inst).split())
        link_base.assert_called_once_with("a", "t")
        self.assertIn(f"{url}reports/<topic>.html", brief)
        self.assertIn(f"served read-only at {url}<path>", brief)
        self.assertNotIn("not served", brief)

    def test_link_base_public_then_tailnet_then_none(self):
        from harness import files
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "dashboard_files_token"
            with mock.patch.object(config, "DASHBOARD_FILES_TOKEN_FILE", token_file), \
                    mock.patch.object(config, "DASHBOARD_PORT", 8100), \
                    mock.patch.object(files, "tailnet_name", return_value="m.ts.net"):
                with mock.patch.object(config, "PUBLIC_BASE_URL", "https://h"):
                    self.assertEqual(files.link_base("a", "t"), ("https://h/agents/a/t/files/", False))
                self.assertFalse(token_file.exists())  # the public link needs no files token
                with mock.patch.object(config, "DASHBOARD_ENABLED", True):
                    url, tailnet = files.link_base("a", "t")
                    ftok = token_file.read_text().strip()
                    self.assertTrue(tailnet)
                    self.assertEqual(url, f"https://m.ts.net:8100/f/{ftok}/a/")
                    self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
                    self.assertGreaterEqual(len(ftok), 20)
                    self.assertEqual(files.link_base("a", "t"), (url, True))  # stable: the same token again
                    with mock.patch.object(files, "tailnet_name", return_value=None):
                        self.assertEqual(files.link_base("a", "t"), (None, False))
                with mock.patch.object(config, "DASHBOARD_ENABLED", False):
                    self.assertEqual(files.link_base("a", "t"), (None, False))

    def test_tailnet_name_is_kept_and_a_failure_waits(self):
        from harness import files
        ok = mock.Mock(stdout='{"Self": {"DNSName": "m.tail.ts.net."}}')
        with mock.patch.object(files, "_tailnet", [None, 0.0]), \
                mock.patch.object(files.subprocess, "run", side_effect=[OSError("no tailscale"), ok]) as run, \
                mock.patch.object(files.time, "time", side_effect=[1000.0, 1000.0, 1100.0, 2000.0, 2000.0]):
            self.assertIsNone(files.tailnet_name())
            self.assertIsNone(files.tailnet_name())  # 100 s later: no new try
            self.assertEqual(files.tailnet_name(), "m.tail.ts.net")
            self.assertEqual(files.tailnet_name(), "m.tail.ts.net")  # kept
        self.assertEqual(run.call_count, 2)

    def test_brief_says_bind_servers_to_localhost(self):
        # #1839: http.server binds all addresses by default, which opens agent pages to the LAN.
        self.assertGreaterEqual(bot.BRIEF_VERSION, 32)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("Bind every server to 127.0.0.1 (or the tailnet address), never 0.0.0.0", brief)
        with mock.patch.object(bot.files, "files_dir", return_value=mock.MagicMock()), \
                mock.patch.object(bot.files, "link_base", return_value=(None, False)), \
                mock.patch.object(bot.store, "put"):
            inst = mock.MagicMock(name="inst")
            inst.name = "x"
            inst.ensure_web_token.return_value = "t"
            self.assertRegex(_REAL_HARNESS_BRIEF(inst), r"http\.server[^\n]*--bind[^\n]*127\.0\.0\.1")  # Linux and Windows

    def test_port_detector_sees_localhost_and_warns_once_on_all_addresses(self):
        # #1839: a server bound only to 127.0.0.1 still gets its URL; one bound to all addresses gets one warning.
        ss = ("LISTEN 0 5 127.0.0.1:8123 0.0.0.0:*\n"
              "LISTEN 0 5 0.0.0.0:8124 0.0.0.0:*\n"
              "LISTEN 0 5 [::]:8125 [::]:*\n"
              "LISTEN 0 5 100.87.240.10%tailscale0:8126 0.0.0.0:*\n"
              "LISTEN 0 5 0.0.0.0:22 0.0.0.0:*\n")
        listening = bot._parse_listening(ss, windows=False)
        self.assertEqual(listening[8123], {"127.0.0.1"})
        self.assertEqual(listening[8126], {"100.87.240.10"})
        self.assertNotIn(22, listening)
        netstat = ("  TCP    127.0.0.1:8130         0.0.0.0:0              LISTENING       1234\n"
                   "  TCP    0.0.0.0:8131           0.0.0.0:0              LISTENING       1235\n")
        self.assertEqual(set(bot._parse_listening(netstat, windows=True)), {8130, 8131})
        with mock.patch.object(bot, "_warned_wide_ports", set()), \
                mock.patch.object(bot.config, "AGENT_PORT_START", 8100), \
                mock.patch.object(bot.config, "AGENT_PORT_END", 8999), \
                mock.patch.object(bot.config, "PUBLIC_BASE_URL", "https://h"), \
                mock.patch.object(bot, "_announced_ports", {}), mock.patch.object(bot.store, "put"):
            self.assertEqual(bot._warn_wide_open(listening), [8124, 8125])
            self.assertEqual(bot._warn_wide_open(listening), [])
            inst = mock.MagicMock()
            inst.name = "x"
            inst.ensure_port_token.return_value = "t"
            urls = bot._new_server_urls(inst, set(), set(listening))
            self.assertIn("https://h/agents/x/t/8123/", urls)

    def test_brief_says_a_user_pause_is_not_a_pass(self):
        brief = " ".join(bot._WORKLOG_BRIEF.format(worker="w").split())
        self.assertIn("do not only release it or pass on it (`wl pass` refuses that)", brief)

    def test_brief_says_heavy_stop_for_big_jobs(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 26)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("To pause big jobs (e.g. for a demo), use `heavy stop <job>|--class C|--all-nonprod`; "
                      "never freeze or stop a systemd unit found by a pid lookup.", brief)

    def test_brief_says_colab_class_local_gpu_first(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 28)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("Use the local GPU first.", brief)
        self.assertIn("`heavy --class colab --gpu T4|L4", brief)

    def test_brief_says_claims_live_on_progress(self):
        """#1321: the brief matches the worklog coordinator (docs/worklog_coordinator.md 2.6, 2.7)."""
        self.assertGreaterEqual(bot.BRIEF_VERSION, 31)
        brief = " ".join(bot._WORKLOG_BRIEF.split())
        self.assertIn("A claim lives on progress: a real check-in, a `wl note`, a commit that names #<id>, "
                      "or a linked job that changes.", brief)
        self.assertIn("(p1 after 40 min, p2 after 90, p3 after 180;", brief)
        self.assertIn('"[Coordinator: N work item(s) for you]"', brief)
        self.assertNotIn("it can claim one for you", brief)

    def test_brief_gives_the_gpu_order_with_the_colab_relay(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 30)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("GPU order: 1. the local GPU; 2. Google Colab; 3. Vast.ai.", brief)
        self.assertIn("through the DO-VPS relay, `HEAVY_COLAB_RELAY`; placeframe jobs use it the same way", brief)

    def test_brief_says_vast_after_colab(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 29)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("rent on Vast.ai with `vastio` only", brief)
        self.assertIn("Colab compute units cost the user real money", brief)

    def test_brief_says_link_long_jobs_instead_of_blocking(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 24)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("Tell it to link each long job it waits on (`wl link <id> --unit|--job|--watch`) "
                      "instead of blocking the item.", brief)
        wl = " ".join(bot._WORKLOG_BRIEF.format(worker="w").split())
        self.assertIn("link the job instead of blocking the item: `wl link <id> --unit UNIT`", wl)

    def test_brief_style_rule_covers_subagents_and_short_output(self):
        self.assertGreaterEqual(bot.BRIEF_VERSION, 20)
        brief = " ".join(bot._HARNESS_BRIEF.split())
        self.assertIn("and the writing-style rule below", brief)
        self.assertIn("The subagent writes its report in that style.", brief)
        self.assertIn("Writing style (all output:", brief)
        self.assertIn("subagent reports): follow ASD-STE100", brief)
        self.assertIn("worklog messages to other agents (`wl send`)", brief)
        self.assertIn("Write full sentences in messages too, not fragments or semicolon chains.", brief)
        self.assertIn("Write each message in ASD-STE100 (see Writing style).", " ".join(bot._WORKLOG_BRIEF.split()))
        self.assertIn("Keep it short: give the result first.", brief)
        self.assertIn("Do not repeat the question or the brief.", brief)

    async def test_sticky_fallback_consumes_cutoff_prompt_once_and_keeps_gate(self):
        now = time.time()
        inst = self.instance(secondary_session_id="kimi-session")
        expected_resume = limits.hit(
            now + 3600, inst.channel_id, inst.name, "original cutoff work", now=now
        )
        claude = ScriptedProvider()
        kimi = ScriptedProvider(
            done("first continuation", "kimi-session"),
            done("second continuation", "kimi-session"),
        )

        await self.recover(inst, {"claude": claude, "kimi": kimi}, "new request")
        await self.recover(inst, {"claude": claude, "kimi": kimi}, "later request")

        self.assertEqual(claude.calls, [])
        self.assertIn("original cutoff work", kimi.calls[0]["prompt"])
        self.assertIn("new request", kimi.calls[0]["prompt"])
        self.assertNotIn("original cutoff work", kimi.calls[1]["prompt"])
        self.assertNotIn("An earlier Claude turn was cut off", kimi.calls[1]["prompt"])
        self.assertIn("later request", kimi.calls[1]["prompt"])
        self.assertFalse(limits.pending())
        self.assertEqual(limits.resume_at(), expected_resume)

    async def test_failover_preserves_disregard_note_and_ordered_live_input(self):
        inst = self.instance()
        bot._disregard_notes[inst.channel_id] = "The deleted draft asked for something else"

        def send_live_input(call, extra):
            control = extra["control"]
            delivered = control.send("first correction")
            control.take_held()
            edited = control.send("rough correction")
            self.assertTrue(control.edit(edited, "edited correction"))
            withdrawn = control.send("withdrawn correction")
            self.assertTrue(control.withdraw(withdrawn))
            unread = control.send("final correction")
            turn = bot._active_turns[inst.channel_id]
            turn["steered"][edited] = mock.MagicMock()
            turn["steered"][unread] = mock.MagicMock()

        claude = ScriptedProvider(limited(time.time() + 3600), on_turn=send_live_input)
        claude.supports_graceful_interrupt = True
        claude.supports_live_input = True
        kimi = ScriptedProvider(done("secondary reply", "kimi-session"))
        queued = mock.AsyncMock()
        with mock.patch.object(bot, "_process_user_message", new=queued):
            await self.recover(inst, {"claude": claude, "kimi": kimi})

        prompt = kimi.calls[0]["prompt"]
        ordered = [
            "The deleted draft asked for something else",
            "build the feature",
            "Additional user messages sent during the primary turn, in order:",
            "first correction",
            "edited correction",
            "final correction",
        ]
        positions = [prompt.index(text) for text in ordered]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("rough correction", prompt)
        self.assertNotIn("withdrawn correction", prompt)
        queued.assert_not_awaited()

    async def test_secondary_error_handoff_replaces_pending_with_partial_work(self):
        inst = self.instance()
        observed = []
        kimi = ScriptedProvider(
            [
                StreamEvent("text", text="partial reply"),
                StreamEvent("status", text="ran a tool"),
                StreamEvent("error", text="provider failed"),
            ],
            on_turn=lambda call, extra: observed.append(inst.fallback_handoff),
        )
        status = FakeStatus()
        with mock.patch.object(bot, "get_provider", return_value=kimi):
            result = await bot._run_turn(inst, "secondary work", status, use_fallback=True)

        self.assertEqual(result, "error")
        self.assertIn("Secondary outcome: started", observed[0])
        self.assertIn("Secondary reply:\n(pending)", observed[0])
        self.assertNotIn("Secondary outcome: started", inst.fallback_handoff)
        self.assertIn("Secondary outcome: error; 1 tool events", inst.fallback_handoff)
        self.assertIn("Secondary reply:\npartial reply", inst.fallback_handoff)

    async def test_interrupted_secondary_handoff_preserves_partial_work(self):
        inst = self.instance()
        kimi = ScriptedProvider([
            StreamEvent("text", text="unfinished reply"),
            StreamEvent("status", text="ran a tool"),
            StreamEvent("interrupted", session_id="kimi-session"),
        ])
        status = FakeStatus()
        with mock.patch.object(bot, "get_provider", return_value=kimi):
            result = await bot._run_turn(inst, "secondary work", status, use_fallback=True)

        self.assertEqual(result, "interrupted")
        self.assertIn("Secondary outcome: interrupted; 1 tool events", inst.fallback_handoff)
        self.assertIn("Secondary reply:\nunfinished reply", inst.fallback_handoff)

    async def test_cancelled_secondary_handoff_preserves_partial_work(self):
        inst = self.instance()
        kimi = ScriptedProvider([
            StreamEvent("status", text="ran a tool"),
            StreamEvent("text", text="partial before restart"),
            StreamEvent("done", text="too late", session_id="kimi-session"),
        ])
        status = FakeStatus()
        editing = asyncio.Event()
        original_edit = status.edit

        async def block_partial_edit(**kwargs):
            if kwargs.get("content") == "partial before restart":
                editing.set()
                await asyncio.Event().wait()
            await original_edit(**kwargs)

        status.edit = block_partial_edit
        with mock.patch.object(bot, "get_provider", return_value=kimi):
            task = asyncio.create_task(
                bot._run_turn(inst, "secondary work", status, use_fallback=True)
            )
            await asyncio.wait_for(editing.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertIn(
            "Secondary outcome: interrupted by harness restart; 1 tool events",
            inst.fallback_handoff,
        )
        self.assertIn("Secondary reply:\npartial before restart", inst.fallback_handoff)

    async def test_fresh_reopen_clears_sessions_and_fallback_handoff(self):
        inst = self.instance(
            session_id="claude-session",
            secondary_session_id="kimi-session",
            fallback_handoff="unfinished secondary work",
        )
        channel = mock.MagicMock(id=99, name="fallback-agent", mention="#fallback-agent")
        guild = mock.MagicMock()
        guild.create_text_channel = mock.AsyncMock(return_value=channel)

        reopened, message = await bot._reopen_instance(guild, inst, fresh=True)

        self.assertIs(reopened, channel)
        self.assertIn("fresh `claude` session", message)
        self.assertIsNone(inst.session_id)
        self.assertIsNone(inst.secondary_session_id)
        self.assertIsNone(inst.fallback_handoff)
        self.assertIs(bot.store.get(99), inst)

    def test_secondary_on_rejects_empty_or_same_primary_config(self):
        with mock.patch.object(config, "SECONDARY_PROVIDER", ""):
            with self.assertRaisesRegex(ValueError, "not configured"):
                bot._parse_secondary("claude", None, "on")
        with mock.patch.object(config, "SECONDARY_PROVIDER", "claude"):
            with self.assertRaisesRegex(ValueError, "must differ"):
                bot._parse_secondary("claude", None, "on")
        with mock.patch.object(config, "SECONDARY_PROVIDER", "kimi"), \
             mock.patch.object(config, "SECONDARY_MODEL", "configured-model"):
            self.assertEqual(
                bot._parse_secondary("claude", None, "on"),
                ("kimi", "configured-model"),
            )

    def test_turn_control_history_tracks_edits_and_withdrawals_in_order(self):
        control = TurnControl()
        delivered = control.send("delivered original")
        control.take_held()
        edited = control.send("held typo")
        withdrawn = control.send("held retraction")
        unread = control.send("held final")

        self.assertFalse(control.edit(delivered, "too late"))
        self.assertFalse(control.withdraw(delivered))
        self.assertTrue(control.edit(edited, "held correction"))
        self.assertTrue(control.withdraw(withdrawn))
        self.assertEqual(
            list(control.messages.values()),
            ["delivered original", "held correction", "held final"],
        )


class LoginBeforeFallbackTests(unittest.IsolatedAsyncioTestCase):
    """#1779: before the fallback, Discord offers a sign-in once and the turn waits for it."""
    instance = FallbackTests.instance

    def setUp(self):
        FallbackTests.setUp(self)
        for patch in (mock.patch.object(config, "LOGIN_BEFORE_FALLBACK_S", 0.3),
                      mock.patch.object(bot, "_machine", return_value="test-host")):
            patch.start()
            self.addCleanup(patch.stop)

    async def recover(self, inst, providers, status, prompt="build the feature"):
        with mock.patch.object(bot, "get_provider", side_effect=providers.__getitem__):
            await asyncio.wait_for(bot._run_turn_recovering(inst, prompt, status), 5)

    async def sign_in_when_offered(self, provider="claude"):
        while login_offer.open_offer(provider) is None:
            await asyncio.sleep(0.01)
        await bot._after_sign_in(provider)

    async def test_limit_offers_sign_in_once_then_falls_back_after_the_grace(self):
        claude = ScriptedProvider(limited(time.time() + 3600))
        kimi = ScriptedProvider(done("secondary reply", "kimi-session"))
        status = FakeStatus()

        await self.recover(self.instance(), {"claude": claude, "kimi": kimi}, status)

        offers = status.channel.sent
        self.assertEqual(len(offers), 1)
        self.assertIn("Claude Code", offers[0][0])
        self.assertIn("usage limit", offers[0][0])
        self.assertIn("/login provider:claude", offers[0][0])
        self.assertIsInstance(offers[0][1]["view"], bot.LoginOfferView)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(len(kimi.calls), 1, "no sign-in in time: the secondary runs the request")
        self.assertIn("build the feature", kimi.calls[0]["prompt"])
        self.assertTrue(any("Waiting until" in e.get("content", "") for e in status.edits))
        self.assertTrue(any("No Claude sign-in" in e.get("content", "") for e in status.edits))
        self.assertIsNotNone(limits.resume_at())
        self.assertIn("no sign-in in time", status.channel.messages[0].edits[-1]["content"])

    async def test_one_offer_for_turns_of_several_channels(self):
        reset_at = time.time() + 3600
        first, second = self.instance(), Instance(channel_id=18, name="other", provider="claude",
                                                  workdir=str(self.root))
        bot.store.put(second)
        claude = ScriptedProvider(limited(reset_at), limited(reset_at))
        kimi = ScriptedProvider(done("a", "k1"), done("b", "k2"))
        channel = FakeChannel()
        s1, s2 = FakeStatus(channel), FakeStatus(channel)

        await asyncio.gather(self.recover(first, {"claude": claude, "kimi": kimi}, s1),
                             self.recover(second, {"claude": claude, "kimi": kimi}, s2))

        self.assertEqual(len(channel.sent), 1, "one offer per provider and event")
        self.assertEqual(len(kimi.calls), 2)
        # The same event later (another turn hits the same gate): no new offer, no wait.
        third = ScriptedProvider(limited(reset_at))
        await self.recover(first, {"claude": third, "kimi": ScriptedProvider(done("c", "k3"))}, FakeStatus(channel))
        self.assertEqual(len(channel.sent), 1)

    async def test_sign_in_during_the_wait_clears_the_gate_and_stays_on_the_primary(self):
        config.LOGIN_BEFORE_FALLBACK_S = 5
        claude = ScriptedProvider(limited(time.time() + 3600), done("primary reply", "claude-session"))
        kimi = ScriptedProvider()
        status = FakeStatus()
        signer = asyncio.get_running_loop().create_task(self.sign_in_when_offered())

        await self.recover(self.instance(), {"claude": claude, "kimi": kimi}, status)
        await signer

        self.assertEqual(len(claude.calls), 2)
        self.assertEqual(kimi.calls, [])
        self.assertIn("[sign-in]", claude.calls[1]["prompt"])
        self.assertIn("build the feature", claude.calls[1]["prompt"])
        self.assertIsNone(limits.resume_at(), "the sign-in cleared the account gate")
        offer = status.channel.messages[0]
        self.assertIn("signed in again", offer.edits[-1]["content"])
        self.assertIsNone(offer.edits[-1]["view"], "the buttons go when the sign-in worked")

    async def test_grace_zero_keeps_the_old_immediate_fallback(self):
        config.LOGIN_BEFORE_FALLBACK_S = 0
        claude = ScriptedProvider(limited(time.time() + 3600))
        kimi = ScriptedProvider(done("secondary reply", "kimi-session"))
        status = FakeStatus()

        await self.recover(self.instance(), {"claude": claude, "kimi": kimi}, status)

        self.assertEqual(status.channel.sent, [])
        self.assertEqual(len(kimi.calls), 1)
        self.assertTrue(any("Switching to" in e.get("content", "") for e in status.edits))
        self.assertFalse(any("Waiting until" in e.get("content", "") for e in status.edits))

    async def test_signed_out_provider_waits_for_a_sign_in_then_runs_the_request(self):
        config.LOGIN_BEFORE_FALLBACK_S = 5
        error = "Failed to authenticate: this login reached its time limit and cannot be renewed."
        kimi_p = ScriptedProvider([StreamEvent("error", text=error)], done("signed in reply", "kimi-session"))
        status = FakeStatus()
        signer = asyncio.get_running_loop().create_task(self.sign_in_when_offered("kimi"))

        inst = Instance(channel_id=17, name="kimi-agent", provider="kimi", workdir=str(self.root))
        bot.store.put(inst)
        await self.recover(inst, {"kimi": kimi_p}, status)
        await signer

        self.assertEqual(len(kimi_p.calls), 2, "the same request runs again after the sign-in")
        self.assertIn("Kimi Code", status.channel.sent[0][0])
        self.assertIn("signed out", status.channel.sent[0][0])
        self.assertIsNone(limits.signed_out("kimi"))

    async def test_login_clears_a_stale_gate(self):
        """12-15: the usage was reset, but the stale gate kept the agents on the secondary."""
        limits.hit(time.time() + 3600, 17, "fallback-agent", "x", record=False)
        limits.hit_model("claude-opus", time.time() + 3600)
        st = bot.logins.Status(True, True, True, "subscription")

        text = await bot._login_result("claude", st, True, mock.Mock())

        self.assertIn("signed in", text)
        self.assertIsNone(limits.resume_at())
        self.assertIsNone(limits.model_resume_at("claude-opus"))


if __name__ == "__main__":
    unittest.main()
