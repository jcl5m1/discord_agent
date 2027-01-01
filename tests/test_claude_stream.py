"""Claude provider's stream-json turn: live messages, graceful interrupt, closing.

Runs against a fake `claude` that speaks the same stdin/stdout protocol.

    .venv/bin/python -m unittest tests.test_claude_stream
"""

import asyncio
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from harness import config
from harness.providers.base import TurnControl
from harness.providers import claude as claude_module
from harness.providers.claude import ClaudeProvider

FAKE_CLAUDE = r'''
import json, select, sys
def out(ev): print(json.dumps(ev), flush=True)
def read(timeout):
    r, _, _ = select.select([sys.stdin], [], [], timeout)
    return sys.stdin.readline() if r else None
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-1"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"], "session_id": "sess-1"})
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}, "session_id": "sess-1"})
mode = first["message"]["content"]
while True:
    line = read(2.5)
    if line is None:  # tool finished, nothing more to read: end the turn
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "turn done"}]}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "turn done"})
        break
    if not line:
        sys.exit(0)
    ev = json.loads(line)
    if ev["type"] == "control_request":
        out({"type": "control_response", "response": {"subtype": "success", "request_id": ev["request_id"]}})
        out({"type": "result", "subtype": "error_during_execution", "is_error": True})
        break
    if ev["type"] == "user":
        out({"type": "user", "isReplay": True, "uuid": ev["uuid"], "message": ev["message"]})
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "read: " + ev["message"]["content"]}]}})
# after the result, answer any message sent near the end in a further turn
while True:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    ev = json.loads(line)
    if ev["type"] == "user":
        out({"type": "user", "isReplay": True, "uuid": ev["uuid"], "message": ev["message"]})
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "late: " + ev["message"]["content"]}]}})
        out({"type": "result", "subtype": "success", "is_error": False})
'''


class ClaudeStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / "claude"
        fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(FAKE_CLAUDE))
        fake.chmod(0o755)
        for attr, value in (("CLAUDE_BIN", str(fake)), ("STEER_HOLD", 0)):
            patcher = mock.patch.object(config, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def run_turn(self, control=None, during=None):
        events = []
        async for ev in ClaudeProvider().run_turn(self.tmp.name, "go", None, "haiku", control=control):
            events.append(ev)
            if ev.kind == "status" and during:
                during()
        return events

    def kinds(self, events):
        return [e.kind for e in events]

    async def test_plain_turn_ends_on_result(self):
        events = await asyncio.wait_for(self.run_turn(), 10)
        self.assertEqual(self.kinds(events), ["session", "status", "text", "done"])
        self.assertEqual(events[-1].session_id, "sess-1")

    async def test_message_sent_mid_turn_is_read_in_the_same_turn(self):
        control = TurnControl()
        sent = []
        events = await asyncio.wait_for(
            self.run_turn(control, during=lambda: sent.append(control.send("also this"))), 10
        )
        self.assertIn("delivered", self.kinds(events))
        self.assertEqual(next(e.text for e in events if e.kind == "delivered"), sent[0])
        self.assertIn("read: also this", events[-1].text)
        self.assertEqual(events[-1].kind, "done")

    async def test_graceful_interrupt(self):
        control = TurnControl()
        events = await asyncio.wait_for(self.run_turn(control, during=control.interrupt), 10)
        self.assertEqual(events[-1].kind, "interrupted")
        self.assertEqual(events[-1].session_id, "sess-1")

    async def test_message_unread_at_the_end_gets_a_further_turn(self):
        control = TurnControl()
        events = []
        async for ev in ClaudeProvider().run_turn(self.tmp.name, "go", None, "haiku", control=control):
            events.append(ev)
            if ev.kind == "text" and ev.text == "turn done":
                control.send("one more")  # arrives as the turn ends
        self.assertIn("late: one more", events[-1].text)
        self.assertEqual(events[-1].kind, "done")


class HoldTests(unittest.TestCase):
    """TurnControl keeps sent messages editable until they're handed over."""

    def test_edit_and_withdraw_while_held(self):
        c = TurnControl()
        kept, dropped = c.send("helo"), c.send("never mind")
        self.assertTrue(c.edit(kept, "hello"))
        self.assertTrue(c.withdraw(dropped))
        self.assertEqual(c.take_held(), [(kept, "hello")])
        self.assertEqual(c.unread, {kept})

    def test_too_late_once_handed_over(self):
        c = TurnControl()
        m = c.send("x")
        c.take_held()
        self.assertFalse(c.edit(m, "y"))
        self.assertFalse(c.withdraw(m))

    def test_only_messages_past_their_window_are_due(self):
        import time

        c = TurnControl()
        old = c.send("old")
        c.held[old][1] -= 30
        new = c.send("new")
        self.assertEqual(c.take_held(time.monotonic() - 10), [(old, "old")])
        self.assertEqual([m for m, _ in c.take_held()], [new])


# A fake CLI with one background task, as the real CLI reports it. If its input closes while the task runs, it
# gives up on the task after a short time (the real CLI after about 10 minutes) and exits: the task dies.
FAKE_BACKGROUND = r'''
import json, select, sys, time
def out(ev): print(json.dumps(ev), flush=True)
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-bg"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"]})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "started"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
deadline = time.time() + 1.5
while time.time() < deadline:
    r, _, _ = select.select([sys.stdin], [], [], 0.1)
    if r and not sys.stdin.readline():
        time.sleep(0.5)
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | task killed"}]}})
        sys.exit(0)
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | task finished"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
sys.stdin.readline()
'''


class ClaudeBackgroundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / "claude"
        fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(FAKE_BACKGROUND))
        fake.chmod(0o755)
        patcher = mock.patch.object(config, "CLAUDE_BIN", str(fake))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_input_stays_open_until_background_tasks_end(self):
        events = [ev async for ev in ClaudeProvider().run_turn(self.tmp.name, "go", None, "haiku")]
        self.assertEqual([ev.text for ev in events if ev.kind == "background"], ["1", "0"])
        # The CLI reports the task before its reply; the turn hears of it only after the reply (slot accounting).
        first_bg = next(i for i, ev in enumerate(events) if ev.kind == "background")
        reply = next(i for i, ev in enumerate(events) if ev.kind == "text" and "started" in ev.text)
        self.assertGreater(first_bg, reply)
        done = next(ev for ev in events if ev.kind == "done")
        self.assertIn("task finished", done.text)
        self.assertNotIn("task killed", done.text)

    async def test_idle_comes_after_the_reply_and_ends_when_the_agent_works_again(self):
        # #2705: a queued harness update may cut a turn only while its main agent is idle.
        events = [ev async for ev in ClaudeProvider().run_turn(self.tmp.name, "go", None, "haiku")]
        kinds = [ev.kind for ev in events]
        self.assertEqual(kinds.count("idle"), 1)
        idle = kinds.index("idle")
        self.assertEqual(kinds[idle - 1], "background")  # right after the result's background event
        self.assertIn("text", kinds[idle + 1:])  # the agent works again on the finished task


# After the reply, one background task runs; a message sent then is read and answered in the same process,
# and the task still finishes.
FAKE_BACKGROUND_STEER = r'''
import json, select, sys, time
def out(ev): print(json.dumps(ev), flush=True)
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-bg"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"]})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "started"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
deadline = time.time() + 2.0
while time.time() < deadline:
    r, _, _ = select.select([sys.stdin], [], [], 0.1)
    if r:
        line = sys.stdin.readline()
        if not line:
            out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | task killed"}]}})
            sys.exit(0)
        ev = json.loads(line)
        out({"type": "user", "isReplay": True, "uuid": ev["uuid"], "message": ev["message"]})
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | late: " + ev["message"]["content"]}]}})
        out({"type": "result", "subtype": "success", "is_error": False})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | task finished"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
sys.stdin.readline()
'''


class ClaudeBackgroundSteerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / "claude"
        fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(FAKE_BACKGROUND_STEER))
        fake.chmod(0o755)
        for attr, value in (("CLAUDE_BIN", str(fake)), ("STEER_HOLD", 0)):
            patcher = mock.patch.object(config, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_message_after_reply_goes_into_the_held_session(self):
        control = TurnControl()
        events, sent = [], None
        async for ev in ClaudeProvider().run_turn(self.tmp.name, "go", None, "haiku", control=control):
            events.append(ev)
            if ev.kind == "background" and ev.text == "1" and sent is None:
                sent = control.send("hello")  # the user writes after the reply, while the task runs
        kinds = [(ev.kind, ev.text) for ev in events if ev.kind in ("background", "delivered")]
        self.assertEqual(kinds[0], ("background", "1"))  # nothing before the reply
        self.assertIn(("delivered", sent), kinds)
        self.assertEqual(kinds[-1], ("background", "0"))
        done = next(ev for ev in events if ev.kind == "done")
        self.assertIn("late: hello", done.text)
        self.assertIn("task finished", done.text)


# The placeframe sequence of 12-05 (#520), in one process: the reply leaves subagent t1 running; t1 ends, and the
# CLI starts a turn for its task notification that starts subagent t2; a message sent while t2 runs must go into
# this session. If the input closes while t2 runs, the CLI gives up on t2 and exits (the real CLI after 10 minutes).
FAKE_NOTIFICATION_TURN = r'''
import json, select, sys, time
def out(ev): print(json.dumps(ev), flush=True)
def read(timeout):
    r, _, _ = select.select([sys.stdin], [], [], timeout)
    return sys.stdin.readline() if r else None
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-n"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"]})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "started t1"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
time.sleep(0.5)
# t1 ends: the level goes to zero, then the CLI runs a turn for the task notification.
out({"type": "system", "subtype": "task_notification", "task_id": "t1", "status": "completed"})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
time.sleep(0.5)
out({"type": "system", "subtype": "init", "session_id": "sess-n"})
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Agent", "input": {}}]}})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t2"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | started t2"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
deadline = time.time() + 2.5
while time.time() < deadline:
    line = read(0.1)
    if line is None:
        continue
    if not line:
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | t2 killed"}]}})
        sys.exit(0)
    ev = json.loads(line)
    out({"type": "user", "isReplay": True, "uuid": ev["uuid"], "message": ev["message"]})
    out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | late: " + ev["message"]["content"]}]}})
    out({"type": "result", "subtype": "success", "is_error": False})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
out({"type": "system", "subtype": "init", "session_id": "sess-n"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | t2 finished"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
sys.stdin.readline()
'''

# A resumed session whose previous process stopped a subagent: the CLI reports the stopped task and ends an empty
# turn for it before it reads the prompt. The prompt's turn then starts subagent t1 (SendMessage resumes it).
FAKE_RESUMED_STOPPED = r'''
import json, select, sys, time
def out(ev): print(json.dumps(ev), flush=True)
out({"type": "system", "subtype": "task_notification", "task_id": "t1", "status": "stopped", "session_id": "sess-r"})
out({"type": "system", "subtype": "init", "session_id": "sess-r"})
out({"type": "result", "subtype": "success", "is_error": False})
time.sleep(0.3)
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-r"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"]})
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "SendMessage", "input": {}}]}})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "resumed t1"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
deadline = time.time() + 1.5
while time.time() < deadline:
    r, _, _ = select.select([sys.stdin], [], [], 0.1)
    if r and not sys.stdin.readline():
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | t1 killed"}]}})
        sys.exit(0)
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
out({"type": "system", "subtype": "init", "session_id": "sess-r"})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": " | t1 finished"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
sys.stdin.readline()
'''

# A background task ends and the CLI starts no turn for it: the input closes after a short grace.
FAKE_SILENT_END = r'''
import json, sys, time
def out(ev): print(json.dumps(ev), flush=True)
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-s"})
out({"type": "user", "isReplay": True, "uuid": first["uuid"], "message": first["message"]})
out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": "t1"}]})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "started"}]}})
out({"type": "result", "subtype": "success", "is_error": False})
time.sleep(0.3)
out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
sys.stdin.readline()
'''


class ClaudeBackgroundSequenceTests(unittest.IsolatedAsyncioTestCase):
    """#520: the turn's input stays open while any background task runs, also ones started after the reply."""

    def fake(self, script):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = Path(tmp.name) / "claude"
        fake.write_text("#!" + sys.executable + "\n" + textwrap.dedent(script))
        fake.chmod(0o755)
        for target, attr, value in ((config, "CLAUDE_BIN", str(fake)), (config, "STEER_HOLD", 0),
                                    (claude_module, "_UNREAD_GRACE", 1)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return tmp.name

    async def test_subagent_started_in_a_notification_turn_keeps_the_input_open(self):
        workdir = self.fake(FAKE_NOTIFICATION_TURN)
        control = TurnControl()
        events, sent = [], None
        async for ev in ClaudeProvider().run_turn(workdir, "go", None, "haiku", control=control):
            events.append(ev)
            if ev.kind == "text" and "started t2" in ev.text and sent is None:
                sent = control.send("worklog message")  # steered while t2 runs
        done = next(ev for ev in events if ev.kind == "done")
        self.assertNotIn("t2 killed", done.text)
        self.assertIn("late: worklog message", done.text)
        self.assertIn("t2 finished", done.text)
        self.assertIn(("delivered", sent), [(ev.kind, ev.text) for ev in events])
        self.assertFalse(control.unread)  # nothing is queued again as a new turn

    async def test_early_result_before_the_prompt_is_read_does_not_end_the_turn(self):
        workdir = self.fake(FAKE_RESUMED_STOPPED)
        events = await asyncio.wait_for(
            self._collect(ClaudeProvider().run_turn(workdir, "go", "sess-r", "haiku", control=TurnControl())), 15)
        done = next(ev for ev in events if ev.kind == "done")
        self.assertNotIn("t1 killed", done.text)
        self.assertIn("t1 finished", done.text)

    async def test_input_closes_when_background_ends_without_a_further_turn(self):
        workdir = self.fake(FAKE_SILENT_END)
        events = await asyncio.wait_for(self._collect(ClaudeProvider().run_turn(workdir, "go", None, "haiku")), 10)
        self.assertEqual(events[-1].kind, "done")
        self.assertEqual([ev.text for ev in events if ev.kind == "background"], ["1", "0"])

    @staticmethod
    async def _collect(stream):
        return [ev async for ev in stream]


# #2955. The prompt names the scenario. With its input closed, the real CLI lives on while its background tasks run.
FAKE_CLOSED_INPUT = r'''
import json, select, sys, time
def out(ev): print(json.dumps(ev), flush=True)
def say(text): out({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
def result(): out({"type": "result", "subtype": "success", "is_error": False})
def tasks(*ids): out({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": i} for i in ids]})
def replay(ev): out({"type": "user", "isReplay": True, "uuid": ev["uuid"], "message": ev["message"]})
first = json.loads(sys.stdin.readline())
out({"type": "system", "subtype": "init", "session_id": "sess-c"})
replay(first)
mode = first["message"]["content"].split()[-1]
if mode == "busy":  # a coordinator: one task always runs, and short turns go on past the limit
    tasks("t1"); say("started"); result()
    for n in range(10):
        if select.select([sys.stdin], [], [], 0.3)[0]:
            line = sys.stdin.readline()
            if not line:
                say(" | input closed"); sys.exit(0)
            ev = json.loads(line); replay(ev); say(" | read: " + ev["message"]["content"]); result()
        else:
            say(" | turn %d" % n); result()
    tasks(); say(" | all done"); result()
    sys.stdin.readline()
elif mode == "hang":  # the main agent is idle, the task hangs, and the CLI never looks at its input again
    tasks("t1"); say("started"); result()
    while True:
        out({"type": "keep_alive"}); time.sleep(0.1)
elif mode == "linger":  # input closes after the result, but the process works on without it
    say("reply"); result()
    while True:
        time.sleep(0.1); out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
elif mode == "tool":  # a long foreground tool call; the message is read after it
    tasks("t1"); say("started"); result()
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
    time.sleep(1.5)
    ev = json.loads(sys.stdin.readline()); replay(ev); say(" | read: " + ev["message"]["content"])
    tasks(); result()
    sys.stdin.readline()
'''


def closed_input_fake(case, limit=3600.0, unread_max=3600.0):
    """Install FAKE_CLOSED_INPUT with short times for a test case; returns its workdir."""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    fake = Path(tmp.name) / "claude"
    fake.write_text("#!" + sys.executable + "\n" + FAKE_CLOSED_INPUT)
    fake.chmod(0o755)
    for target, attr, value in ((config, "CLAUDE_BIN", str(fake)), (config, "STEER_HOLD", 0),
                                (config, "BACKGROUND_WAIT_MAX", limit), (config, "STEER_UNREAD_MAX", unread_max),
                                (claude_module, "_UNREAD_GRACE", 0.5), (claude_module, "_STALL_WARN_INTERVAL", 0.5)):
        patcher = mock.patch.object(target, attr, value)
        patcher.start()
        case.addCleanup(patcher.stop)
    return tmp.name


class ClosedInputTests(unittest.IsolatedAsyncioTestCase):
    """#2955: a busy agent keeps its input; a process that takes no input ends, and its messages stay unread."""

    async def play(self, workdir, mode, send_on=None, person=True, timeout=15):
        """Run the scenario; send one message at the first event of kind send_on. Returns (events, control, id)."""
        control, events, sent = TurnControl(), [], None

        async def run():
            nonlocal sent
            async for ev in ClaudeProvider().run_turn(workdir, mode, None, "haiku", control=control):
                events.append(ev)
                if ev.kind == send_on and sent is None:
                    sent = control.send("hello", person=person)
        await asyncio.wait_for(run(), timeout)
        return events, control, sent

    async def test_busy_agent_past_the_limit_keeps_its_input(self):
        workdir = closed_input_fake(self, limit=1.5)
        events, control, _ = await self.play(workdir, "busy")
        self.assertEqual(events[-1].kind, "done")
        self.assertIn("turn 9", events[-1].text)  # 3 s after the first reply
        self.assertIn("all done", events[-1].text)
        self.assertNotIn("input closed", events[-1].text)

    async def test_hung_tasks_end_the_process_at_the_limit(self):
        workdir = closed_input_fake(self, limit=0.5)
        with self.assertLogs("discord_agent.claude", "WARNING") as logs:
            events, _, _ = await self.play(workdir, "hang")
        self.assertEqual(events[-1].kind, "done")  # not an error: the reply was complete
        self.assertEqual(events[-1].session_id, "sess-c")
        self.assertIn("no activity", "\n".join(logs.output))

    async def test_message_sent_after_the_input_closed_ends_the_process(self):
        workdir = closed_input_fake(self)
        events, control, sent = await self.play(workdir, "linger", send_on="status")
        self.assertEqual(events[-1].kind, "done")
        self.assertEqual(control.unread, {sent})  # the bot queues it again

    async def test_person_message_unread_by_an_idle_agent_ends_the_process(self):
        workdir = closed_input_fake(self, unread_max=0.5)
        with self.assertLogs("discord_agent.claude", "WARNING") as logs:
            events, control, sent = await self.play(workdir, "hang", send_on="idle")
        self.assertEqual(events[-1].kind, "done")
        self.assertEqual(control.unread, {sent})
        self.assertIn("although the agent is idle", "\n".join(logs.output))

    async def test_automated_message_does_not_end_a_process_with_background_tasks(self):
        workdir = closed_input_fake(self, unread_max=0.5)
        with self.assertRaises(asyncio.TimeoutError):
            await self.play(workdir, "hang", send_on="idle", person=False, timeout=3)

    async def test_long_tool_call_only_logs_an_unread_message(self):
        workdir = closed_input_fake(self, unread_max=0.5)
        with self.assertLogs("discord_agent.claude", "WARNING") as logs:
            events, control, _ = await self.play(workdir, "tool", send_on="status")
        self.assertIn("read: hello", events[-1].text)
        self.assertFalse(control.unread)
        self.assertEqual(sum("still works" in line for line in logs.output), 1)
        self.assertNotIn("closing input", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
