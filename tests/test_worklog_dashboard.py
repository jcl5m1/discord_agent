"""Worklog dashboard snapshots and standalone page.

    .venv/bin/python -m unittest tests.test_worklog_dashboard
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from harness import focus, update_queue, worklog_dashboard
from harness.worklog import TEXT_MAX, Lease, Message, Task, Worker, Worklog
from harness.worklog_dashboard import HISTORY_LIMIT, coordinator_metrics, page, snapshot, todo, user_ask

TASK_FIELDS = {
    "num", "title", "desc", "topic", "topic_path", "files", "prio", "status", "owner", "created_by",
    "created", "updated", "checkin_at", "progress", "result", "after", "notes", "thread", "focus_agent",
    "until", "deferred", "waiting",
}


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.state = Worklog()
        self.state.tasks[9] = Task(
            9, "Publish release", desc="Ship the release.", topic="project-z", files="release.py",
            prio=3, status="done", owner="zeta@b", created_by="alpha@a", created=10.0,
            updated=40.0, checkin_at=25.0, progress="Built artifacts", result="Release published",
            after=[3, 1], notes=[(10.0, "alpha@a", "Started planning"), (40.0, "zeta@b", "Published")],
            via=999, passes={"alpha@a": "Other work"},
        )
        self.state.tasks[2] = Task(
            2, "Build <unsafe> view", desc="Render <script> as text.", topic="project-a",
            files="view.py, view.css", prio=1, status="claimed", owner="alpha@a",
            created_by="zeta@b", created=5.0, updated=20.0, checkin_at=20.0,
            progress="Half complete", notes=[(20.0, "alpha@a", "[check-in] Half complete")],
        )
        self.state.tasks[5] = Task(
            5, "Write guide", desc="Document the API.", topic="project-a", files="README.md",
            created_by="alpha@a", created=7.0, updated=7.0,
        )
        self.state.workers["zeta@b"] = Worker(
            "zeta@b", machine="b", bot=222, channel=333, desc="Release worker",
            session="secret-z", seen=40.0, topics=["zeta", "alpha"],
        )
        self.state.workers["alpha@a"] = Worker(
            "alpha@a", machine="a", bot=111, channel=444, desc="Build worker",
            session="secret-a", seen=20.0, topics=["build"],
        )
        self.state.leases["gpu"] = Lease("gpu", "zeta@b", "Benchmark", 30.0, 90.0)
        self.state.leases["cache"] = Lease("cache", "alpha@a", "Rebuild", 10.0, 70.0)
        self.state.history = [(float(i), "alpha@a", f"event-{i}") for i in range(HISTORY_LIMIT + 5)]
        self.state.messages = [
            Message(101, "human:dashboard", "alpha@a", 2, 30.0, "Is this <blocked>?"),
            Message(102, "alpha@a", "human:dashboard", 2, 31.0, "Still waiting for review."),
            Message(103, "alpha@a", "zeta@b", None, 32.0, "Unrelated mail"),
        ]

    def test_snapshot_contains_every_task_and_all_public_fields(self):
        data = snapshot(self.state, "machine-a", now=1234.5)
        self.assertEqual(data["generated_at"], 1234.5)
        self.assertEqual(data["machine"], "machine-a")
        self.assertEqual([task["num"] for task in data["tasks"]], [2, 5, 9])
        for task in data["tasks"]:
            self.assertEqual(set(task), TASK_FIELDS)
        build = data["tasks"][0]
        self.assertEqual(build["title"], "Build <unsafe> view")
        self.assertEqual(build["desc"], "Render <script> as text.")
        self.assertEqual(build["files"], "view.py, view.css")
        self.assertEqual(build["progress"], "Half complete")
        release = data["tasks"][2]
        self.assertEqual(release["result"], "Release published")
        self.assertEqual(release["after"], [1, 3])
        self.assertNotIn("via", release)
        self.assertNotIn("passes", release)

    def test_snapshot_shows_a_deferred_item_short_until_its_time(self):
        self.state.tasks[5].until = 1800057600.0  # 2027-01-16 00:00 UTC
        self.state.tasks[9].until = 1800057600.0  # done: not shown
        tasks = {t["num"]: t for t in snapshot(self.state, "a", now=1800057599.0)["tasks"]}
        self.assertEqual((tasks[5]["deferred"], tasks[9]["deferred"], tasks[2]["deferred"]),
                         ("2027-01-16 UTC", "", ""))
        tasks = {t["num"]: t for t in snapshot(self.state, "a", now=1800057600.0)["tasks"]}
        self.assertEqual(tasks[5]["deferred"], "")
        self.assertIn("'deferred until ' + task.deferred", page())  # a blocked item; an open one: "waiting"

    def test_open_items_show_why_they_wait(self):
        """#1554: an open item is ready, or waiting with the cause (the rule of Worklog.waits)."""
        st = self.state
        st.tasks[1] = Task(1, "Base", topic="project-a", status="open")
        st.tasks[3] = Task(3, "Base 2", topic="project-a", status="done")
        st.tasks[6] = Task(6, "Later", topic="project-a", status="open", after=[1, 3], until=1800057600.0)
        st.tasks[7] = Task(7, "Review migration (owner: arnab, human)", topic="project-a", status="open")
        st.tasks[8] = Task(8, "Nobody takes it", topic="build", status="open", passes={"alpha@a": "no GPU"})
        st.tasks[10] = Task(10, "Some passed", topic="alpha", status="open", passes={"alpha@a": "no"})
        tasks = {t["num"]: t["waiting"] for t in snapshot(st, "a", now=1800000000.0)["tasks"]}
        self.assertEqual(tasks, {1: "", 2: "", 3: "", 5: "", 6: "until 2027-01-16 UTC; after #1",
                                 7: "for arnab", 8: "passed", 9: "", 10: ""})
        # The dashboard and Worklog.ready agree on what is ready.
        ready = {t.num for t in st.ready(now=1800000000.0)}
        self.assertEqual(ready, {1, 5, 8, 10})  # 8: the coordinator may give it to its last worker
        open_ready = {n for n, w in tasks.items() if st.tasks[n].status == "open" and not w}
        self.assertEqual(open_ready, ready - {8})
        st.tasks[1].status = "dropped"
        tasks = {t["num"]: t["waiting"] for t in snapshot(st, "a", now=1800057600.0)["tasks"]}
        self.assertEqual(tasks[6], "")
        html = page()
        self.assertIn("' ready, ' + waiting + ' waiting'", html)
        self.assertIn("'waiting: ' + task.waiting", html)

    def test_snapshot_preserves_all_notes_as_json_objects(self):
        data = snapshot(self.state, "a", now=50.0)
        release = data["tasks"][2]
        self.assertEqual(release["notes"], [
            {"at": 10.0, "by": "alpha@a", "text": "Started planning"},
            {"at": 40.0, "by": "zeta@b", "text": "Published"},
        ])
        build = data["tasks"][0]
        self.assertEqual(build["notes"], [
            {"at": 20.0, "by": "alpha@a", "text": "[check-in] Half complete"},
        ])

    def test_snapshot_groups_only_task_messages_into_threads(self):
        data = snapshot(self.state, "a", now=50.0)
        self.assertEqual(data["tasks"][0]["thread"], [
            {"id": 101, "sender": "human:dashboard", "to": "alpha@a", "at": 30.0,
             "text": "Is this <blocked>?"},
            {"id": 102, "sender": "alpha@a", "to": "human:dashboard", "at": 31.0,
             "text": "Still waiting for review."},
        ])
        self.assertEqual(data["tasks"][1]["thread"], [])
        self.assertEqual(data["tasks"][2]["thread"], [])

    def test_workers_and_leases_are_sorted_and_allowlisted(self):
        data = snapshot(self.state, "a", now=50.0)
        self.assertEqual([worker["name"] for worker in data["workers"]], ["alpha@a", "zeta@b"])
        for worker in data["workers"]:
            self.assertEqual(set(worker), {"name", "machine", "desc", "seen", "topics"})
            for private in ("session", "bot", "channel"):
                self.assertNotIn(private, worker)
        self.assertEqual(data["workers"][1]["topics"], ["alpha", "zeta"])
        encoded = json.dumps(data["workers"])
        self.assertNotIn("secret-a", encoded)
        self.assertNotIn("secret-z", encoded)
        self.assertEqual([lease["resource"] for lease in data["leases"]], ["cache", "gpu"])
        for lease in data["leases"]:
            self.assertEqual(set(lease), {"resource", "owner", "why", "since", "expires"})
        self.assertEqual(data["leases"][1]["why"], "Benchmark")

    def test_recent_history_is_bounded_chronological_and_json_safe(self):
        data = snapshot(self.state, "a", now=50.0)
        self.assertEqual(len(data["history"]), HISTORY_LIMIT)
        self.assertEqual(data["history"][0], {"at": 5.0, "by": "alpha@a", "text": "event-5"})
        self.assertEqual(data["history"][-1]["text"], f"event-{HISTORY_LIMIT + 4}")
        self.assertEqual(json.loads(json.dumps(data, allow_nan=False)), data)

    def test_default_time_and_snapshot_list_copies(self):
        with patch("harness.worklog_dashboard.time.time", return_value=777.0):
            data = snapshot(self.state, "a")
        self.assertEqual(data["generated_at"], 777.0)
        data["tasks"][2]["after"].append(99)
        data["workers"][0]["topics"].append("new")
        self.assertEqual(self.state.tasks[9].after, [3, 1])
        self.assertEqual(self.state.workers["alpha@a"].topics, ["build"])

    def test_empty_state_is_json_safe(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(update_queue, "PATH", Path(tmp) / "queue.json"), \
                mock.patch.object(focus, "ACTIVITY_PATH", Path(tmp) / "activity.json"), \
                mock.patch.object(worklog_dashboard, "COORD_METRICS", Path(tmp) / "metrics.jsonl"):
            self.assertEqual(snapshot(Worklog(), "none", now=0.0), {
                "generated_at": 0.0, "machine": "none", "tasks": [], "todo": [], "topics": {}, "topic_parents": {},
                "workers": [], "leases": [], "history": [], "update": "", "focus": {}, "activity": {},
                "coordinator": {},
            })

    def test_coordinator_card_reads_the_last_tick_and_the_trend(self):
        """#1321: the card of data/wlcoord/metrics.jsonl (docs/worklog_coordinator.md 2.9)."""
        now = 10 * 86400.0
        rows = [{"t": now - 7 * 86400 - 30, "open": 40, "agents_idle_with_ready": 0, "stall_hours": 0.0},
                {"t": now - 86400 - 30, "open": 30, "agents_idle_with_ready": 1, "stall_hours": 0.5}]
        rows += [{"t": now - 600 + 60 * i, "open": 27, "ready_unassigned": 0, "agents_idle_with_ready": int(i < 3),
                  "assigned_unacked": 1, "stall_hours": 0.25 * (i == 2), "ttfa_median_min_24h": 0.4,
                  "ack_median_min": 1.0} for i in range(10)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "metrics.jsonl"
            self.assertEqual(coordinator_metrics(now, path), {})  # no file: no card
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
            m = coordinator_metrics(now, path)
            self.assertEqual((m["open"], m["open_24h_ago"], m["open_7d_ago"]), (27, 30, 40))
            self.assertEqual(m["idle_with_ready_min_24h"], 3)  # the 24-h-old line is out of the window
            self.assertEqual(m["stall_hours_max_24h"], 0.25)
            self.assertEqual((m["ttfa_median_min_24h"], m["ack_median_min"]), (0.4, 1.0))
            self.assertFalse(m["stale"])
            self.assertTrue(coordinator_metrics(now + 3600, path)["stale"])  # no tick for an hour
            self.assertIsNone(coordinator_metrics(now + 3 * 86400, path)["open_24h_ago"])  # no line near that time

    def test_a_pending_update_shows_what_it_waits_for(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(update_queue, "PATH", Path(tmp) / "queue.json"):
            rec, _ = update_queue.queue("human:me")
            rec["waiting"] = ["alpha (subagents)"]
            update_queue.save(rec)
            line = snapshot(Worklog(), "none", now=0.0)["update"]
        self.assertRegex(line, r"^update pending since \d\d:\d\d, waiting for: alpha \(subagents\)$")


class PageTests(unittest.TestCase):
    def setUp(self):
        self.html = page()

    def test_page_is_self_contained_and_responsive(self):
        self.assertTrue(self.html.startswith("<!doctype html>"))
        self.assertIn('<meta name="viewport"', self.html)
        self.assertIn("<style>", self.html)
        self.assertIn("<script>", self.html)
        self.assertIn("@media (max-width: 560px)", self.html)
        self.assertNotIn("<link", self.html)
        self.assertNotIn("<img", self.html)
        self.assertNotRegex(self.html, r"<script[^>]+src=")

    def test_page_has_filters_counts_and_live_updates(self):
        for element_id in (
            "search", "stats", "live-status", "topic-list", "trends", "chart-agents", "chart-items",
            "leases", "history", "error", "no-matches",
        ):
            self.assertIn(f'id="{element_id}"', self.html)
        # No Refresh button: the page updates live, and the user can reload it.
        self.assertNotIn('id="chart-workers"', self.html)
        self.assertIn("Agents and subagents on this machine", self.html)
        self.assertIn("function agentTotals", self.html)
        self.assertIn('id="coord"', self.html)
        self.assertIn("renderCoord(data.coordinator || null);", self.html)
        self.assertNotIn('id="refresh"', self.html)
        self.assertNotIn(">Refresh<", self.html)
        self.assertNotIn("refreshButton", self.html)
        self.assertIn('type="search"', self.html)
        # Status chips, not a status select: the only selects are the new work item's priority
        # and the terminal's host (#1574).
        self.assertEqual(self.html.count("<select"), 2)
        self.assertIn('<select id="term-host" aria-label="Host"', self.html)
        self.assertIn('id="terminal-toggle" class="new-toggle term-toggle" type="button" aria-expanded="false" '
                      'aria-controls="terminal-box" hidden>', self.html)
        self.assertIn('<select id="new-prio">', self.html)
        self.assertIn("const DEFAULT_STATUSES = ['open', 'blocked'];", self.html)
        self.assertIn("node('button', 'stat'", self.html)
        self.assertIn("card.setAttribute('aria-pressed'", self.html)
        self.assertNotIn("Auto-refresh", self.html)
        self.assertIn("new EventSource('events' + window.location.search)", self.html)
        self.assertIn("window.setInterval(saveDrafts, DRAFT_EVERY)", self.html)
        self.assertIn("const DRAFT_EVERY = 5000;", self.html)
        self.assertIn("'Draft saved at ' + stamp(saved.at)", self.html)
        self.assertIn("if (saved ? saved.text === text : !text) return;", self.html)
        self.assertIn("function reconcile(parent, list)", self.html)
        self.assertIn("fetch(stateUrl(), {headers: {'Accept': 'application/json'}})", self.html)
        self.assertIn("if (!response.ok)", self.html)
        self.assertIn('role="alert"', self.html)

    def test_page_has_safe_threaded_replies_with_pending_and_feedback_states(self):
        self.assertIn("function threadFor(task)", self.html)
        self.assertIn("node('form', 'reply-form')", self.html)
        self.assertIn("fetch('reply' + window.location.search", self.html)
        self.assertIn("method: 'POST'", self.html)
        self.assertIn("JSON.stringify({task: num, text: text})", self.html)
        self.assertIn("replyPending.add(num)", self.html)
        self.assertIn("replyFeedback.set(num, {kind: 'success'", self.html)
        self.assertIn("replyFeedback.set(num, {kind: 'error'", self.html)
        self.assertIn("over || replyPending.has(task.num)", self.html)
        self.assertNotIn("innerHTML", self.html)

    def test_page_comments_on_open_items_are_saved_on_the_item(self):
        # No owner: the reply form is a comment form, enabled, and the text goes on the
        # work item (as a "[comment]" note) instead of to an agent.
        self.assertIn("task = findTask(task.num) || task;", self.html)
        self.assertIn("(task.owner ? 'Send reply' : 'Add comment')", self.html)
        self.assertIn("task.owner ? 'Write a reply for ' + task.owner + '…' :\n      'Comment on this work item",
                      self.html)
        self.assertIn("isFinished(task) ? 'Reopen with a reply' : (task.owner ? 'Reply' : 'Comment') + ' or drop'",
                      self.html)
        self.assertIn("'The comment is saved on the work item; no agent is notified.'", self.html)
        self.assertIn("'Comment saved on #' + num + '.'", self.html)
        self.assertIn("'released': 'Released', 'comment': 'Comment'", self.html)
        self.assertNotIn("No agent is assigned to this work item.", self.html)

    def test_page_reply_on_a_done_or_dropped_item_reopens_it(self):
        # #447: a done or dropped work item has a reply form that reopens it.
        self.assertIn("function isFinished(task) { return ['done', 'dropped'].includes(task.status); }", self.html)
        self.assertIn("'Reopen with a reply'", self.html)
        self.assertIn("finished ? (pending ? 'Reopening…' : 'Reopen and send')", self.html)
        self.assertIn("'The work item goes back to open; its agent gets your reply.'", self.html)
        self.assertIn("if (data.reopened) {", self.html)
        self.assertIn("task.status = data.status || 'open';", self.html)
        self.assertIn("if (!finished) buttons.push(dropButton(task, status));", self.html)
        self.assertIn("'reopened': 'Reopened'", self.html)

    def test_page_builds_collapsible_safe_task_views_and_empty_states(self):
        self.assertIn("node('details', topic.depth ? 'topic subtopic' : 'topic')", self.html)
        self.assertIn("node('details', 'task')", self.html)
        self.assertIn("latestStatus", self.html)
        self.assertIn("'Activity · '", self.html)
        self.assertIn("'Status report'", self.html)
        self.assertIn("richText(task.result, 'description', task.num, (todoItem(task.num) || {}).commands)", self.html)
        self.assertIn("'Log · ' + kind", self.html)
        self.assertIn(".sort((a, b) => (Number(b.at) || 0) - (Number(a.at) || 0))", self.html)
        self.assertIn("section(task, 'information', 'Information', false, fields)", self.html)
        self.assertIn("node('details', 'section')", self.html)
        self.assertIn("Depends on", self.html)
        self.assertIn("No work items in this worklog.", self.html)
        # The Workers panel is gone; charts over time are in its place.
        self.assertNotIn('id="side-workers"', self.html)
        self.assertNotIn("renderWorkers", self.html)
        self.assertIn("No recent activity.", self.html)
        self.assertIn("element.textContent = String(text)", self.html)
        self.assertNotIn("innerHTML", self.html)


class PartialTaskPageTests(unittest.TestCase):
    """#2403: the page loads the full text of a finished ("partial") work item when the user opens it, and
    the server searches the text that the light state leaves out."""

    def setUp(self):
        self.html = page()

    def test_opened_partial_item_loads_its_detail(self):
        self.assertIn("const response = await fetch('task?' + query.toString()", self.html)
        self.assertIn("if (open && full(findTask(task.num) || {}).partial) void loadDetail(task.num);", self.html)
        self.assertIn("if (t.el.open || task.num === previewNum) void loadDetail(task.num);", self.html)
        self.assertIn("return d && d.key === detailKey(task) ? Object.assign({}, task, d.task, {partial: false}) : task;",
                      self.html)
        # taskNode and the search use the loaded detail.
        self.assertIn("function taskNode(task) {\n    task = full(task);", self.html)
        self.assertIn("function searchText(task) {\n    task = full(task);", self.html)

    def test_search_asks_the_server_for_partial_items(self):
        self.assertIn("const response = await fetch('search?' + params.toString()", self.html)
        self.assertIn("(!!task.partial && serverHits.q === query && serverHits.nums.has(task.num))", self.html)
        self.assertIn("(statusShown(task) && matches(task, query))", self.html)
        self.assertIn("search.addEventListener('input', () => { keepView(renderTasks); searchServer(); });", self.html)


class StatusLoadPageTests(unittest.TestCase):
    """#2406: the page asks only for the work items of the chips the user selected last (kept in the browser),
    and for the items of a chip when the user selects it; the chips show the counts of the server."""

    def setUp(self):
        self.html = page()

    def test_selected_chips_are_kept_and_sent(self):
        self.assertIn("const STATUS_KEY = 'worklog-statuses';", self.html)
        self.assertIn("JSON.parse(localStorage.getItem(STATUS_KEY) || 'null')", self.html)
        self.assertIn("return DEFAULT_STATUSES;", self.html)
        self.assertIn("localStorage.setItem(STATUS_KEY, JSON.stringify([...shownStatuses].sort()))", self.html)
        self.assertIn("params.set('statuses', [...shownStatuses].sort().join(','));\n    if (showOlder) params.set('older', '1');\n"
                      "    return 'state?' + params.toString();", self.html)
        self.assertIn("loadedStatuses = new Set(Array.isArray(data.statuses) ? data.statuses : STATUSES);", self.html)

    def test_older_finished_items_on_request(self):
        # #2697: the state has the finished items of the last 48 h; "Show older" asks for all (older=1).
        self.assertIn('<button id="show-older" class="bulk-button" type="button">Show older</button>', self.html)
        self.assertIn("document.getElementById('show-older').addEventListener('click', () => void loadOlder());", self.html)
        self.assertIn("box.hidden = showOlder || !left || (!!query && !hits);", self.html)
        self.assertIn("older: Number(data.older) || 0};", self.html)
        self.assertIn("if (!stateTask(num) && !showOlder && isFinished(task)) { loadOlder()", self.html)

    def test_terminal_page_is_prefetched(self):
        # #2697: ttyd's page comes into the browser cache before the user opens the terminal.
        self.assertIn("    if (isOpen('terminal')) showTerminal(true, false, true);\n    else prefetchTerm();", self.html)
        self.assertIn("if (!termFrame.getAttribute('src')) fetch(termSrc()).catch(() => {});", self.html)

    def test_terminal_host_select_opens_it(self):
        # #2697: no "Open" button and no window chips; the drop-down opens the host's window at once, and the
        # first open of the panel shows the last host (else local).
        self.assertNotIn('id="term-open"', self.html)
        self.assertNotIn('id="term-windows"', self.html)
        self.assertNotIn("terminal-select", self.html)
        self.assertIn("termHost.addEventListener('change', () => { renderTermBacklog(); void openTermHost(termHost.value); });", self.html)
        self.assertIn("termToggle.addEventListener('click', () => showTerminal(termBox.hidden, true, true));", self.html)
        self.assertIn("return termHostList.some(h => h.name === host) ? host : 'local';", self.html)
        self.assertIn("if (!(response.status === 409 && /does not run/.test(data.text || '')))", self.html)
        for keep in ('id="term-keys"', 'id="term-full"', 'id="term-font-toggle"'):
            self.assertIn(keep, self.html)

    def test_a_new_chip_loads_its_items(self):
        toggle = self.html[self.html.index("function toggleStatus(key)"):self.html.index("function missingAny()")]
        self.assertIn("saveStatuses();", toggle)
        self.assertIn("if (missingStatuses().length) void refresh();", toggle)
        self.assertIn("' · loading ' + missing.join(', ')", self.html)

    def test_counts_come_from_the_server(self):
        self.assertIn("const c = currentState && currentState.counts;", self.html)
        self.assertIn("const count = Number(counts[key]) || 0;", self.html)
        self.assertIn("const waiting = Number(counts.waiting) || 0;", self.html)
        self.assertIn("const total = Number(statusCounts(tasks).total) || tasks.length;", self.html)

    def test_items_of_statuses_not_loaded(self):
        # A link or a stored preview to such an item gets it alone; the search tells of hits in hidden statuses.
        self.assertIn("const response = await fetch('task?' + params.toString()", self.html)
        self.assertIn("return stateTask(num) || extraTasks.get(num) || null;", self.html)
        self.assertIn("if (!task && missingAny()) {", self.html)
        self.assertIn("params.set('statuses', [...shownStatuses].sort().join(','));\n        const response = await fetch('search?'",
                      self.html)
        self.assertIn("' match: select the chip to show them'", self.html)
        self.assertIn("(Array.isArray(data.topic_names) ? data.topic_names : [])", self.html)


class TodoTests(unittest.TestCase):
    def setUp(self):
        self.state = Worklog()

    def add(self, num, result, status="blocked", prio=2, after=()):
        self.state.tasks[num] = Task(num, f"Task {num}", status=status, prio=prio, owner="a@b",
                                     result=result, after=list(after))

    def groups(self):
        return {group["key"]: group for group in todo(self.state)}

    def test_groups_blocked_tasks_by_action(self):
        self.add(1, "Code done; device test on the Pixel 10a needs the user")
        self.add(2, "Need SSH (key rejected). On host-a, in PowerShell run as Administrator, run this one line: Add-Content $f $k")
        self.add(3, "Needs Google client credentials from the user")
        self.add(4, "needs user review: options in desc")
        self.add(5, "waits for the user's explicit go-ahead before any PS5 input")
        self.add(6, "Need console awake and network-connected")
        self.add(7, "waits for a map large enough to need tiles (user: revisit then)")
        self.add(8, "Stopped the repair; no live input")
        self.add(9, "Done earlier", status="done")
        self.add(10, "Needs user review", status="open")
        groups = self.groups()
        self.assertEqual([g["key"] for g in todo(self.state)],
                         ["approve", "run", "device", "hardware", "accounts", "decide", "later", "other"])
        found = {key: [item["num"] for item in group["items"]] for key, group in groups.items()}
        self.assertEqual(found, {"approve": [5], "run": [2], "device": [1], "hardware": [6],
                                 "accounts": [3], "decide": [4], "later": [7], "other": [8]})

    def test_sudo_commands_only_from_the_latest_block(self):
        """#2650: "Approve with passkey" reads the commands of the latest block only. A block without a text
        does not reuse the result of an earlier block (an old note), and the notes are never read."""
        from harness.web_terminal import find_command
        from harness.worklog import run_command
        from harness.worklog_dashboard import block_reason, command_backlog
        st = Worklog()
        base = (int(1.8e12) - 1420070400000) << 22
        steps = [(["add", "Disk tune"], "a@b"), (["claim", "1", "tuning"], "a@b"),
                 (["note", "1", "Earlier idea: run: sudo bash /home/u/old_note.sh"], "a@b"),
                 (["block", "1", "Run: sudo bash /home/u/first.sh"], "a@b"),
                 (["claim", "1", "applied first.sh; checking"], "a@b"),
                 (["checkin", "1", "measuring the disk again"], "a@b")]
        for i, (argv, who) in enumerate(steps):
            self.assertTrue(st.apply(base + (i << 22), run_command(st, argv, who, set())[1])[0], argv)

        def commands(text_block):
            self.assertTrue(st.apply(base + (len(steps) << 22), run_command(st, text_block, "a@b", set())[1])[0])
            steps.append(None)
            items = [item for group in todo(st) for item in group["items"]]
            rows = command_backlog(st, [], "local")
            return items[0]["commands"], items[0]["reason"], [r["command"] for r in rows]

        # The first block: its own command.
        self.assertEqual(block_reason(st.tasks[1]), "Run: sudo bash /home/u/first.sh")
        # A new block without a text: the old block's command is gone; the latest check-in is the reason.
        cmds, reason, backlog = commands(["block", "1"])
        self.assertEqual((cmds, reason, backlog), ([], "measuring the disk again", []))
        self.assertNotIn("sudo", reason)
        self.assertIsNone(find_command(st, 1, 0))  # the passkey-request route: no command index 0
        # A new block with a text: only its command; never the note's or the first block's.
        self.assertTrue(st.apply(base + (len(steps) << 22), run_command(st, ["claim", "1", "again"], "a@b", set())[1])[0])
        steps.append(None)
        cmds, reason, backlog = commands(["block", "1", "Run: sudo bash /home/u/second.sh"])
        self.assertEqual((cmds, backlog), (["sudo bash /home/u/second.sh"], ["sudo bash /home/u/second.sh"]))
        self.assertNotIn("old_note", reason + "".join(cmds))
        # A done then a reopen and a block without a text: the done text is not a block reason either.
        st.tasks[2] = Task(2, "Old", status="blocked", owner="a@b", result="Run: sudo reboot",
                           result_at=10.0, blocked_at=20.0)
        self.assertEqual(block_reason(st.tasks[2]), "")

    def test_run_items_split_command_from_action(self):
        self.add(2, "Need SSH to host-a (key rejected). On host-a, as Administrator, run this one line: Add-Content $f $k")
        self.add(3, "Kernel module missing. Run: sudo bash /home/u/fix.sh")
        items = {item["num"]: item for item in self.groups()["run"]["items"]}
        self.assertEqual(items[2]["command"], "Add-Content $f $k")
        self.assertEqual(items[2]["action"], "Need SSH to host-a (key rejected)")
        self.assertEqual(items[3]["command"], "sudo bash /home/u/fix.sh")
        self.assertIn("run this one line", items[2]["reason"])

    def test_action_is_the_clause_that_says_what_is_needed(self):
        self.add(1, "Wiring done (c0af2ab); needs Apple credentials from the user. Steps in README")
        self.assertEqual(self.groups()["accounts"]["items"][0]["action"], "Needs Apple credentials from the user")

    def test_long_action_is_cut_to_one_line(self):
        self.add(1, "Needs user review of " + "x" * 300)
        action = self.groups()["decide"]["items"][0]["action"]
        self.assertLessEqual(len(action), 140)
        self.assertTrue(action.endswith("…"))

    def test_skips_tasks_that_wait_for_unfinished_tasks(self):
        self.add(1, "Code in progress", status="claimed")
        self.add(2, "human task: waits for #1 tests to pass; needs the user on the phone", after=[1])
        self.add(3, "needs user review", after=[4])
        self.add(4, "done", status="done")
        groups = self.groups()
        self.assertNotIn("device", groups)
        self.assertEqual([item["num"] for item in groups["decide"]["items"]], [3])

    def test_items_sort_by_priority_then_number_and_snapshot_has_todo(self):
        self.add(7, "needs user review", prio=3)
        self.add(9, "needs user review", prio=1)
        self.add(4, "needs user review", prio=3)
        self.assertEqual([i["num"] for i in self.groups()["decide"]["items"]], [9, 4, 7])
        self.assertEqual(snapshot(self.state, "m", now=1.0)["todo"], todo(self.state))

    def test_page_has_todo_section_with_task_links(self):
        html = page()
        self.assertIn('id="todo"', html)
        self.assertIn("Work items for you", html)
        self.assertIn("link.href = '#task-' + item.num", html)
        self.assertIn("details.id = 'task-' + task.num", html)
        self.assertIn("if (item.command) li.append(copyBlock(item.command, item.num));", html)
        self.assertIn("if (item.topic) line.append(document.createTextNode(' '), node('span', 'todo-topic', item.topic_path || item.topic));", html)
        self.assertIn("function packTodo()", html)
        self.assertIn("todoPanels.slice().sort((a, b) => heights.get(b) - heights.get(a))", html)
        self.assertIn("() => keepView(packTodo));  // its height changed", html)
        self.assertIn("hashchange", html)

    def test_page_has_drop_button_next_to_reply(self):
        html = page()
        self.assertIn("if (!finished) buttons.push(dropButton(task, status));", html)
        self.assertIn("fetch('drop' + window.location.search", html)
        self.assertIn("window.prompt(", html)
        self.assertIn("if (reason === null) return;", html)



class OptimisticAnswerTests(unittest.TestCase):
    """#2704: Done, Reply, "Copy error" and the bar buttons hide the row (and the bar) before the POST; a
    failure shows them again."""

    def test_hide_comes_before_the_post_and_a_failure_restores(self):
        html = page()
        for start, post in (("const send = async (button, kind, label) => {", "await fetch('terminal-answer'"),
                            ("const post = async (path, body, button, ok) => {", "await fetch(path + window.location.search")):
            body = html[html.index(start):]
            body = body[:body.index("};")]
            self.assertLess(body.index("answerHide(num, hidden, true);"), body.index(post))
            self.assertIn("answerHide(num, hidden, false);", body[body.index("catch (error)"):])
            self.assertIn("showToast('error'", body)
        self.assertIn("if (answerIsHidden(item.num, null)) return;", html)
        self.assertIn("!answerIsHidden(entry.num, entry.command)", html)


class PasskeyRanTests(unittest.TestCase):
    """#2696: a block command that ran OK with passkey leaves the To-do and the terminal backlog."""

    def state(self, notes):
        st = Worklog()
        st.tasks[5] = Task(5, "Two", status="blocked", owner="w@h", blocked_at=100.0, result_at=100.0,
                           result="Run: `sudo apt-get update` and run: `sudo reboot -- it restarts the box`",
                           notes=notes)
        return st

    @staticmethod
    def ok(at, command):
        return (at, "o", f"[passkey ok] Ran with passkey on h at now: exit 0. Approved by o. Command: `{command}`.\nOutput end (h):\n```\nx\n```")

    def test_ran_commands_leave_the_todo_and_backlog(self):
        st = self.state([self.ok(50.0, "sudo reboot"), self.ok(150.0, "sudo apt-get update"),
                         (160.0, "o", "[passkey failed] Passkey sudo at now: h: exit code 1. Command: `sudo reboot`.")])
        item = todo(st)[0]["items"][0]
        self.assertEqual(item["ran"], [0])  # the run of sudo reboot was before the block
        self.assertEqual(item["ran_commands"], ["sudo apt-get update"])
        rows = worklog_dashboard.command_backlog(st, [], "h")
        self.assertEqual([r["index"] for r in rows], [1])
        self.assertEqual(worklog_dashboard.passkey_left(st.tasks[5]), (["sudo apt-get update", "sudo reboot"], ["sudo reboot"]))
        self.assertEqual(worklog_dashboard.passkey_left(st.tasks[5], "sudo reboot")[1], [])

    def test_passkey_note_command(self):
        self.assertEqual(worklog_dashboard.passkey_note_command(self.ok(1.0, "sudo a `b` c")[2]), "sudo a `b` c")
        self.assertIsNone(worklog_dashboard.passkey_note_command("[passkey ok] no command"))
        self.assertEqual(worklog_dashboard.passkey_form("`sudo x -- it sets y`"), "sudo x")


class UserAnswerTests(unittest.TestCase):
    """#2701: "Done", replies and the terminal bar of a block command."""

    def test_user_done_counts_as_ran(self):
        st = PasskeyRanTests().state([(150.0, "me", "[user done] Done on the dashboard: the user ran it. "
                                                     "Command: `sudo reboot`.\nReply: fine")])
        self.assertEqual(todo(st)[0]["items"][0]["ran"], [1])
        self.assertEqual(worklog_dashboard.passkey_left(st.tasks[5])[1], ["sudo apt-get update"])
        self.assertEqual(worklog_dashboard.block_command(st.tasks[5], "`sudo reboot -- it restarts the box`"),
                         "sudo reboot")
        self.assertIsNone(worklog_dashboard.block_command(st.tasks[5], "sudo rm -rf /"))

    def test_hand_back_target(self):
        st = Worklog()
        now = 1e9
        st.workers["a@m"] = Worker("a@m", seen=now - 60)
        st.workers["a@m/sub-1"] = Worker("a@m/sub-1", seen=now - 20 * 60)
        st.workers["a@m/sub-2"] = Worker("a@m/sub-2", seen=now - 60)
        st.workers["b@m"] = Worker("b@m", seen=now - 2 * 86400)
        target = worklog_dashboard.hand_back_target
        self.assertEqual(target(st, "a@m", now), ("a@m", True, ""))
        self.assertEqual(target(st, "a@m/sub-2", now), ("a@m/sub-2", True, ""))
        self.assertEqual(target(st, "a@m/sub-1", now), ("a@m", True, "a@m/sub-1"))  # ended: the parent
        self.assertEqual(target(st, "b@m/sub-9", now), ("b@m", False, "b@m/sub-9"))
        self.assertEqual(target(st, "b@m", now), ("b@m", False, ""))
        self.assertEqual(target(st, "", now), ("", False, ""))

    def dead_owner(self, creator="p@m/waste-monitor"):
        """#1747: blocked by x-compute@m/sub-9; neither it nor x-compute@m runs."""
        now = __import__("time").time()
        st = Worklog()
        for name, seen, bot in (("x-compute@m", now - 9 * 86400, 1), ("x-compute@m/sub-9", now - 9 * 86400, 0),
                                ("p@m", now - 60, 1), ("compute@z", now - 30, 1), ("daemon@m", now - 5, 0)):
            st.workers[name] = Worker(name, seen=seen, bot=bot)
        st.topic_parents["compute"] = "p"
        text = "Run: `sudo a` and run: `sudo b`"
        st.tasks[1] = Task(1, "T", topic="p/compute", status="blocked", owner="x-compute@m/sub-9", created_by=creator,
                           blocked_at=now - 100, result_at=now - 100, result=text,
                           notes=[(now - 100, "x-compute@m/sub-9", f"[blocked] {text}")])
        return st, st.tasks[1], now

    def test_a_live_agent_stands_in_for_a_dead_owner(self):
        st, task, now = self.dead_owner()
        target = lambda: worklog_dashboard.hand_back_target(st, task.owner, now, task)
        self.assertEqual(target(), ("p@m", True, "x-compute@m/sub-9"))  # the creator's main agent
        task.created_by = "gone@m"
        self.assertEqual(target()[0], "compute@z")  # an agent of the topic
        del st.workers["compute@z"]
        self.assertEqual(target()[0], "p@m")  # an agent of the parent topic
        st.workers["p@m"].bot = 0  # no harness runs it: a message would wake nobody
        self.assertEqual(target(), ("x-compute@m", False, "x-compute@m/sub-9"))
        st.workers["x-compute@m"].seen = now  # a live parent keeps the item
        st.workers["p@m"].bot = 1
        self.assertEqual(target(), ("x-compute@m", True, "x-compute@m/sub-9"))

    def test_tell_owner_hands_the_block_to_the_stand_in(self):
        st, task, now = self.dead_owner()
        calls = []
        told = worklog_dashboard.tell_owner(lambda who, argv: calls.append((who, argv)) or True, st, 1, "me@x.y", "It failed.")
        self.assertEqual(told, "p@m")
        self.assertEqual([(who, argv[0]) for who, argv in calls],
                         [("me@x.y", "note"), ("p@m", "claim"), ("p@m", "block"), ("me@x.y", "send")])
        self.assertEqual(calls[2][1], ["block", "1", "--", task.result])
        self.assertIn("#1 is yours now and still blocked", calls[3][1][2])
        # A live owner keeps its claim: only the message.
        st.workers[task.owner].seen = now
        calls.clear()
        worklog_dashboard.tell_owner(lambda who, argv: calls.append((who, argv)) or True, st, 1, "me@x.y", "It failed.")
        self.assertEqual([argv[:2] for _, argv in calls], [["send", task.owner]])
        # Another agent took the item meanwhile: no block in its place.
        st.workers[task.owner].seen = 0
        calls.clear()
        worklog_dashboard.tell_owner(lambda who, argv: calls.append((who, argv)) or argv[0] != "claim", st, 1, "me@x.y", "F.")
        self.assertEqual([argv[0] for _, argv in calls], ["note", "claim", "send"])
        self.assertNotIn("is yours now", calls[-1][1][2])

    def test_a_handed_over_block_through_the_worklog(self):
        """The real wl commands: the new owner holds the same block; what ran and failed since its start counts."""
        from harness.worklog import run_command
        st, task, now = self.dead_owner()
        clock = [now - 50]

        def run(who, argv):
            clock[0] += 1
            _, ev, _ = run_command(st, argv, who, set())
            return st.apply(int((clock[0] - 1420070400) * 1000) << 22, ev)[0]

        run("me@x.y", ["note", "1", "[passkey ok] Ran with passkey on h at now: exit 0. Approved by me@x.y. Command: `sudo a`."])
        note = ("[passkey failed] Passkey sudo at 2026-12-30 11:14 UTC: h: exit code 1. The block stays. "
                "Approved by me@x.y. Command: `sudo b`.\nOutput end (h):\n```\nfatal: no login\n```")
        run("me@x.y", ["note", "1", note])
        self.assertEqual(todo(st)[0]["items"][0]["failures"]["sudo b"]["to"], "")
        self.assertEqual(worklog_dashboard.tell_owner(run, st, 1, "me@x.y", "It failed. " + note), "p@m")
        self.assertEqual((task.status, task.owner), ("blocked", "p@m"))
        (group,) = todo(st)
        (item,) = group["items"]
        self.assertNotEqual(group["key"], "answered")  # the error is no answer of the user
        self.assertEqual((item["ran"], item["agent"]), ([0], "p@m"))
        failure = item["failures"]["sudo b"]
        self.assertEqual((failure["what"], failure["tail"], failure["to"], failure["live"], failure["kind"]),
                         ("h: exit code 1", "fatal: no login", "p@m", True, "passkey"))
        # The new owner corrects the block: a new block, no old results.
        self.assertTrue(run("p@m", ["block", "1", "Run: `sudo a` and run: `sudo b2`"]))
        item = todo(st)[0]["items"][0]
        self.assertEqual((item["ran"], item["failures"]), ([], {}))

    def test_hand_back_falls_back_to_open(self):
        st = Worklog()
        st.workers["a@m"] = Worker("a@m", seen=__import__("time").time())
        st.tasks[3] = Task(3, "T", status="blocked", owner="a@m")
        calls = []
        did = worklog_dashboard.hand_back(lambda who, argv: calls.append((who, argv)) and False, st, 3, "me",
                                          "msg.", "why.")
        self.assertEqual(did, "open")  # the claim failed
        self.assertEqual([argv[0] for _, argv in calls], ["claim", "release", "send"])
        self.assertTrue(calls[2][1][2].startswith("msg. #3 is open again"))

    def test_block_buttons(self):
        buttons = worklog_dashboard.block_buttons
        self.assertEqual(buttons("Run: `x`.\n- buttons: Worked | Still slow | `Skip` | Worked"),
                         ["Worked", "Still slow", "Skip"])
        self.assertEqual(buttons("buttons: " + " | ".join(str(i) for i in range(9))), [str(i) for i in range(6)])
        self.assertEqual(buttons("Then reply 'installed'."), ["installed"])  # the replies it asks for
        self.assertEqual(buttons("Run: `x`."), [])
        self.assertEqual(todo(PasskeyRanTests().state([]))[0]["items"][0]["buttons"], [])

    def test_page_has_the_answers_and_parses(self):
        import re
        import shutil
        import subprocess
        html = page()
        for text in ('id="term-answer"', "'command-done'", "'terminal-answer'", "'Copy error'", "function commandAnswer("):
            self.assertIn(text, html)
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.js"
            path.write_text("\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)))
            out = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_safe_tail(self):
        text = "\n".join(f"line {i}" for i in range(30)) + "\nGITHUB_TOKEN=abc\npassword: x\nAuthorization: Bearer " \
               + "a" * 20 + "\npassed: 3\n```"
        tail = worklog_dashboard.safe_tail(text)
        self.assertEqual(len(tail.split("\n")), 20)
        self.assertIn("GITHUB_TOKEN=***", tail)
        self.assertIn("password: ***", tail)
        self.assertIn("Bearer ***", tail)
        self.assertIn("passed: 3", tail)
        self.assertNotIn("```", tail)


TERM_TARGET_HARNESS = r"""
const passkeyRuns = new Map();
const fake = () => ({hidden: true, textContent: '', children: [], append(...c) { this.children.push(...c); },
  replaceChildren(...c) { this.children = c; }, addEventListener(n, f) { this.click = f; }, setAttribute() {},
  querySelectorAll() { return []; }});
const els = {};
const document = {getElementById: id => els[id] || (els[id] = fake())};
const node = (tag, cls, text) => Object.assign(fake(), {textContent: text || ''});
let items = {1713: {num: 1713, commands: ['sudo a', 'sudo b'], ran: [], failures: {}}, 1747: {num: 1747, commands: ['sudo c'], ran: [], failures: {}}};
const todoItem = num => items[num] || null;
const findTask = num => ({num: num});
let previewNum = null, currentState = null, termEnabled = true, termBacklog = [];
const termBox = {hidden: false}, termHost = {value: 'h'};
const backlogEntry = () => null, renderTermBacklog = () => {}, setTermStatus = () => {}, showToast = () => {};
const failureOf = () => null, commandForm = t => t;
let fetchOk = true;
const fetch = async () => ({ok: fetchOk});
const readJson = async () => ({ok: fetchOk, text: 'x'});
const refresh = async () => {};
const out = [];
const bar = () => termAnswer.hidden ? null : termAnswer.children[0].children[0];
const see = () => out.push([termReply.hidden, termReply.textContent, bar()]);
"""

TERM_TARGET_RUN = r"""
(async () => {
  showTermReplyTarget(); see();
  commandActed(1713); see();                       // Approve with passkey, or the start of Copy to terminal
  showTermAnswer(1713, 0, 'h'); see();             // typed: the bar shows, the button is hidden
  commandCopied(1747, 'sudo c'); see();            // Copy of another item's command: the bar goes to it
  commandActed(1713); see();                       // passkey of the first item: the bar goes away
  delete items[1713]; syncTermTarget(); see();     // it is done: no old number
  commandActed(1747); answerHide(1747, null, true); showTermReplyTarget(); see();   // answered
  answerHide(1747, null, false); showTermReplyTarget(); see();                      // the answer failed
  passkeyRuns.set('x', {num: 1747, sending: 'Sending'});
  const item = items[1747]; delete items[1747]; syncTermTarget(); see();  // the block goes to another agent
  items[1747] = item; syncTermTarget(); see();
  showTermAnswer(1747, 0, 'h'); item.ran = [0]; syncTermTarget(); see();  // the command of the bar is done
  item.ran = []; showTermAnswer(1747, 0, 'h'); fetchOk = false;
  await termAnswer.children[1].click({preventDefault() {}}); await new Promise(r => setTimeout(r, 5)); see();  // it failed: the bar is back
  hideTermAnswer(); see();                         // the user closed the bar: the command still waits
  items[1713] = {num: 1713, commands: ['sudo a', 'sudo b'], ran: [0], failures: {}};
  commandActed(1713); see();                       // one of two commands is left
  items[1713].ran = [0, 1]; syncTermTarget(); see();  // each command ran (#2714)
  items[1713] = {num: 1713, commands: [], ran: []}; commandActed(1713); syncTermTarget(); see();  // no command in the block
  termItem = null; previewNum = 1747; showTermReplyTarget(); see();  // an open work item is no target
  console.log(JSON.stringify(out));
})();
"""


class TermTargetTest(unittest.TestCase):
    """#2709: "Copy to reply" and the answer bar follow the last command that the user acted on, by any path."""

    def test_target_follows_the_last_command(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        html = page()
        cut = lambda a, b: html[html.index(a):html.index(b, html.index(a))]
        code = (cut("  let termItem = null;", "  function backlogEntry(") + cut("  const answerHidden = new Map();", "  function showToast(")
                + cut("  const termAnswer = document", "  // The text the user selected in the terminal"))
        code = code.replace("if (currentState) render(currentState);", "")
        out = subprocess.run([node, "-e", TERM_TARGET_HARNESS + code + TERM_TARGET_RUN], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        first, second = [False, "Copy to #1713 reply", None], [False, "Copy to #1747 reply", None]
        none, hidden = [True, "", None], lambda bar: [True, "", bar]  # no command waits, or the bar shows
        self.assertEqual(json.loads(out.stdout), [
            none, first, hidden("#1713 on h: "), hidden("#1747 on h: "),
            first, none, none, second, none, second, none, hidden("#1747 on h: "), second, first, none, none, none])

    def test_each_path_sets_the_target(self):
        html = page()
        for text in ("if (num) commandCopied(num, text); });", "if (run.num) commandActed(run.num);",
                     "    commandActed(num);\n    const act = termActs;", "    passkeyConfirm();\n    syncTermTarget();"):
            self.assertIn(text, html)
        # The item view has its own status line: it does not take the one of the To-do row.
        self.assertEqual(html.count("commandBlock(commands[index], task, index, 'item')"), 1)


class BlockCommandTests(unittest.TestCase):
    """block_commands(): the one parser of user-run commands (To-do, item view, terminal backlog, #1576)."""

    def test_forms(self):
        from harness.worklog_dashboard import block_commands
        cases = {
            "Kernel module missing. Run: sudo bash /home/u/fix.sh": ["sudo bash /home/u/fix.sh"],
            "On host-a run this one line: Add-Content $f $k": ["Add-Content $f $k"],
            "Run on gx10-645d: ~/sdk/gcloud auth login — then I check logs.": ["~/sdk/gcloud auth login"],
            "on 28palomas run: sudo bash /x/setup.sh  (add --dry-run first). Then reply 'done'.":
                ["sudo bash /x/setup.sh"],
            "run: winget install Rclone.Rclone ; then 'rclone config'": ["winget install Rclone.Rclone"],
            "Please run `sudo apt install ttyd` on msi-gt72s, see `~/.ssh/config`.": ["sudo apt install ttyd"],
            "run: `ls -la` now": ["ls -la"],
            "Steps:\n$ cd /srv\n$ make install\n": ["cd /srv", "make install"],
            "Run it:\n```\nsystemctl --user restart x\n```": ["systemctl --user restart x"],
            "Run this:\n```\nline one\nline two\n```": [],  # more than one line: a newline would run it
            "Q4 rollout gate after the practice run: A enable it / B more data": [],  # "run" as a noun
            "Needs a decision: A or B.": [],
            # #1772: "run once:", words and a "(...)" before the colon, a quoted command, prose after it.
            "on 28palomas run once: cd ~/pf && sudo sh ops/x.sh (installs the root timer for logs). Reply 'done'.":
                ["cd ~/pf && sudo sh ops/x.sh"],
            "run the root install again (the fix; your shell does not wait): ssh -t me@h 'sudo sh x.sh'  -- it enables":
                ["ssh -t me@h 'sudo sh x.sh'"],
            "SSH keys only: run 'echo no | sudo tee /etc/x.conf && sudo systemctl reload ssh' (check first).":
                ["echo no | sudo tee /etc/x.conf && sudo systemctl reload ssh"],
            "UAC prompt (Steam first-run script for TMNF 11020: regsvr32 x.dll). Please click Yes.": [],
            "Run (cd /srv && make) now": [],
            "Run: echo a\x1b[2J": [],
        }
        for reason, expected in cases.items():
            self.assertEqual(block_commands(reason), expected, reason)

    LOG_1713 = "sudo sh /home/jcl5m1/github/placeframe-nav/ops/log_retention_root_install.sh"
    BLOCK_1713 = ("ACTION for you: approve with passkey: " + LOG_1713 +
                  " -- installs the fixed log trim (skips vanished container logs)")
    DEPLOY_2674 = "bash /home/jcl5m1/github/jcl5m1/discord_agent/scripts/passkey-sudo/deploy-all.sh"
    BLOCK_2674 = ("Needs user OK: after the live tree has commit c95ed5d, on 28palomas, run: " + DEPLOY_2674 +
                  " -- it probes the hosts and installs the helper on 28palomas (update), zbox, msi-gt72s and gx10-645d "
                  "(gx10 is shared with Arnab's team: skip it with an explicit host list if you do not want it there: "
                  "deploy-all.sh zbox msi-gt72s). It asks the sudo password once for each of these 4 machines.")

    def test_exact_commands(self):
        """#2714: the explanation is not part of a command; a sudo command without a clear end gets no button."""
        from harness.worklog_dashboard import block_commands
        cases = {
            self.BLOCK_1713: [self.LOG_1713],
            self.BLOCK_2674: [self.DEPLOY_2674],
            "Approve as root: `sudo sh /x/y.sh` (it installs a timer)": ["sudo sh /x/y.sh"],
            "Approve with passkey: the timer install": [],
            "command: sudo sh /x/y.sh -- updates the timer": ["sudo sh /x/y.sh"],
            # " -- " before arguments stays; a plain word after it can be both.
            "run: sudo foo -- --flag": ["sudo foo -- --flag"],
            "run: sudo foo -- /usr/bin/x -v -- it starts the job": ["sudo foo -- /usr/bin/x -v"],
            "run: sudo foo -- systemctl restart nginx": [],
            "run: `sudo foo -- systemctl restart nginx` now": ["sudo foo -- systemctl restart nginx"],
            "run: `sudo foo -- updates logs`": ["sudo foo -- updates logs"],
            "run: `sudo sh y.sh -- installs the timer`": ["sudo sh y.sh"],
            "run: sudo sh -c 'echo a -- it is b' -- it writes a file": ["sudo sh -c 'echo a -- it is b'"],
            # No clear end.
            "run: sudo sh /x/y.sh on the VPS": [],
            "run: sudo sh /x/y.sh, which installs it": [],
            "run: sudo sh /x/y.sh (about 1 min)": [],
            "run: sudo cp /x . It copies x": [],
            "run: sudo tar xf - -C /x": [],
            "run: sudo sh /x/<name>.sh": [],
            "run: sudo sh /x/y.sh and paste the output": ["sudo sh /x/y.sh"],
            "(or run: sudo sh /x/y.sh)": ["sudo sh /x/y.sh"],
        }
        for reason, expected in cases.items():
            self.assertEqual(block_commands(reason), expected, reason)
        self.assertEqual(worklog_dashboard.passkey_form("sudo foo -- systemctl restart nginx"),
                         "sudo foo -- systemctl restart nginx")

    def test_the_server_types_the_exact_command(self):
        from harness import web_terminal
        state = Worklog()
        state.tasks[1713] = Task(1713, "Log", status="blocked", owner="w@m", result=self.BLOCK_1713)
        self.assertEqual(web_terminal.find_command(state, 1713, 0), self.LOG_1713)
        self.assertEqual(worklog_dashboard.block_command(state.tasks[1713], self.LOG_1713), self.LOG_1713)
        item = todo(state)[0]["items"][0]
        self.assertEqual((item["commands"], item["sudo_more"]), ([self.LOG_1713], []))

    def test_block_warning(self):
        warning = worklog_dashboard.block_warning
        for text in (self.BLOCK_1713, self.BLOCK_2674, "Reply 'ok'", "", "run: `sudo ufw allow from 10.0.0.1 to any`",
                     "Run it:\n```\nsudo x the\n```", "Steps:\n$ x it y"):
            self.assertEqual(warning(text), "", text)
        self.assertIn("no command was found", warning("The user must do the sudo step of /x/y.sh"))
        self.assertIn("is not clear", warning("run: sudo sh /x/y.sh on the VPS"))
        self.assertIn("seems to hold words", warning("run: bash /x/y.sh (about 1 min)"))

    def test_machine_and_why(self):
        from harness.worklog_dashboard import command_details, machine_named
        machines = ["28palomas-rtx3090", "acerhelios300", "arcade-rtx5070"]
        self.assertEqual(machine_named("on 28palomas", machines), "28palomas-rtx3090")
        self.assertEqual(machine_named("on acerhelios300-linux", machines), "acerhelios300")
        self.assertEqual(machine_named("on arcade", machines), "arcade-rtx5070")
        self.assertEqual(machine_named("on arc or rtx5070", machines), "")
        reason = ("The VM host refuses SSH from arcade-rtx5070. A (recommended): on acerhelios300-linux run: "
                  "echo 'key arcade-rtx5070' >> ~/.ssh/authorized_keys  - then a subagent here runs the tests.")
        (item,) = command_details(reason, "Tests", machines)
        self.assertEqual(item["machine"], "acerhelios300")  # near the command, not in it or before it
        self.assertEqual(item["why"], "A subagent here runs the tests")
        (item,) = command_details("Run: ls", "Check the disk of the NAS box now", machines)
        self.assertEqual((item["machine"], item["why"]), ("", "Check the disk of the NAS box now"))
        long = command_details("Run: ls", " ".join(["word"] * 40), [])[0]["why"]
        self.assertEqual(len(long.split()), 25)
        self.assertTrue(long.endswith("…"))

    def test_backlog_machine_choice_and_open_items_only(self):
        from harness.worklog_dashboard import command_backlog
        state = Worklog()
        state.workers["w@gx10-645d"] = Worker("w@gx10-645d", machine="gx10-645d")
        state.tasks[1] = Task(1, "One", status="blocked", owner="w@gx10-645d", result="Run on msi-gt72s: ls")
        state.tasks[2] = Task(2, "Two", status="blocked", owner="w@gx10-645d/sub-1", result="Run: df -h")
        state.tasks[3] = Task(3, "Three", status="blocked", owner="", result="Run: uptime")
        state.tasks[4] = Task(4, "Four", status="done", owner="w@gx10-645d", result="Run: whoami")
        state.tasks[5] = Task(5, "Five", status="open", owner="", result="Run: whoami")
        state.tasks[6] = Task(6, "Six", status="blocked", owner="w@gx10-645d", result="Run: id", after=[5])
        rows = command_backlog(state, ["msi-gt72s"], "28palomas-rtx3090")
        self.assertEqual([(r["num"], r["index"], r["command"], r["machine"]) for r in rows],
                         [(1, 0, "ls", "msi-gt72s"), (2, 0, "df -h", "gx10-645d"), (3, 0, "uptime", "28palomas-rtx3090")])
        items = {item["num"]: item for group in todo(state) for item in group["items"]}
        self.assertEqual((items[1]["commands"], items[1]["command"]), (["ls"], "ls"))

    def test_page_has_run_buttons(self):
        html = page()
        self.assertIn("item.commands.forEach((text, i) => { if ((!ran.includes(i) || passkeyKeep(item.num, text)) && !answerIsHidden(item.num, text)) li.append(commandBlock(text, item.num, i)); })", html)
        self.assertIn("fetch('terminal-run'", html)
        self.assertIn("body: JSON.stringify({num: num, index: index, host: host})", html)
        self.assertIn('id="term-backlog"', html)

    def test_page_has_copy_to_reply(self):
        # #1590: the terminal text goes into the reply box of the work item; it adds and never sends.
        html = page()
        self.assertIn('<button id="term-reply"', html)
        self.assertIn("termReply.addEventListener('click', () => void copyTermToReply())", html)
        self.assertIn("fetch('terminal-capture'", html)
        self.assertIn("win.term.getSelection()", html)  # a selection in the terminal comes first
        self.assertIn("f.textarea.value = replyWithOutput(f.textarea.value, output);", html)  # adds to the old text
        body = html.split("async function copyTermToReply()", 1)[1].split("async function termPost(", 1)[0]
        self.assertNotIn("sendReply", body)
        self.assertNotIn("submit", body)

    def test_terminal_key_bar(self):
        # #2648: a phone keyboard has no Ctrl, Esc, Tab or arrows. The key bar types them with term.input().
        html = page()
        keys = html.split('<div id="term-keys"', 1)[1].split("</div>", 1)[0]
        for key in ("ctrl", "esc", "tab", "up", "down", "left", "right", "ctrl-c", "ctrl-x", "ctrl-o"):
            self.assertIn(f'data-key="{key}"', keys)
        self.assertIn(r"esc: '\x1b', tab: '\t', up: '\x1b[A', down: '\x1b[B', right: '\x1b[C', left: '\x1b[D'", html)
        self.assertIn(r"'ctrl-c': '\x03', 'ctrl-x': '\x18', 'ctrl-o': '\x0f'", html)
        self.assertIn("term.input(data, true);", html)
        # The button keeps the focus in the terminal, so the phone keyboard stays open.
        self.assertIn("button.addEventListener('pointerdown', event => {\n        event.preventDefault();", html)
        self.assertIn("term.focus();", html)
        self.assertIn(".term-keys button { flex: 0 0 auto; min-width: 44px; min-height: 44px;", html)
        self.assertIn("overflow-x: auto", html.split(".term-keys {", 1)[1].split("}", 1)[0])
        # Sticky Ctrl changes the first typed character, then turns off.
        hook = html.split("function hookTermCtrl(term) {", 1)[1].split("function termKey(", 1)[0]
        self.assertIn("setTermCtrl(false);", hook)
        self.assertIn("ch.charCodeAt(0) & 0x1f", html)
        # Help, Copy to reply, Full page and the backlog are in the collapsed "More"; the terminal fills a phone.
        more = html.split('<details id="term-more" class="term-more">', 1)[1].split("</details>", 1)[0]
        for part in ('id="term-reply"', 'href="terminal/?disableResizeOverlay=true"', 'id="term-backlog"', 'class="term-help"'):
            self.assertIn(part, more)
        phone = html.split("@media (max-width: 560px) {", 1)[1].split("}\n}", 1)[0]
        self.assertIn(".term-frame { height: calc(100vh - 140px); height: calc(100svh - 140px);", phone)
        self.assertIn("interactive-widget=resizes-content", html)

    def test_terminal_on_a_phone(self):
        # #2657: no white flash, the prompt line in view above the phone keyboard, full screen with the key bar.
        html = page()
        # ttyd's light resize box flashed at each resize: off. The frame is dark before ttyd draws.
        self.assertIn("'terminal/?disableResizeOverlay=true'", html)
        self.assertIn("termFrame.setAttribute('src', termSrc())", html)
        self.assertIn("background: #2b2b2b; color-scheme: dark; }", html.split(".term-frame {", 1)[1].split("\n", 1)[0])
        # The height comes from the visible viewport, never from the frame itself; a fit waits for the next frame.
        fit = html.split("function fitTermBox(force = true) {", 1)[1].split("function queueFitTermBox()", 1)[0]
        self.assertIn("view.height - around", fit)
        self.assertIn("Math.abs(height - frame.height) >= 2", fit)
        self.assertIn("window.visualViewport ? window.visualViewport.height : window.innerHeight", html)
        self.assertIn("(window.visualViewport || window).addEventListener('resize', onViewportResize);", html)
        self.assertIn("window.requestAnimationFrame(() => { termFitQueued = false; fitTermBox(true); });", html)
        self.assertIn("term.scrollToBottom()", html)
        # Full screen keeps the key bar: the box fills the screen; the frame takes the rest.
        keys = html.split('<div id="term-keys"', 1)[1].split("</div>", 1)[0]
        self.assertIn('<button id="term-full"', keys)  # in the key bar: it stays in full screen
        self.assertIn('id="term-font-toggle"', keys)
        self.assertIn("document.querySelectorAll('#term-keys button[data-key]')", html)  # they type no bytes
        full = html.split(".terminal-box.term-full {", 1)[1].split("}", 1)[0]
        self.assertIn("position: fixed;", full)
        self.assertIn("flex-direction: column;", full)
        self.assertIn(".term-full .term-frame { flex: 1 1 auto;", html)
        self.assertNotIn(".term-full .term-keys { display: none", html)
        self.assertIn("termBox.requestFullscreen({navigationUI: 'hide'})", html)
        self.assertIn("if (!document.fullscreenElement && termFull) setTermFull(false);", html)
        # Font size: normal up to 2 times, kept in localStorage, the terminal fits again after a change.
        self.assertIn("const TERM_FONT_SIZES = [1, 1.25, 1.5, 1.75, 2].map(f => Math.round(TERM_FONT_BASE * f));", html)
        font = html.split('<div id="term-font"', 1)[1].split("</div>", 1)[0]
        for part in ('id="term-font-down"', 'id="term-font-up"', 'id="term-font-reset"'):
            self.assertIn(part, font)
        self.assertIn(".term-font button { min-width: 44px; min-height: 44px;", html)
        self.assertIn("localStorage.setItem(TERM_FONT_KEY, String(size));", html)
        self.assertIn("term.options.fontSize = size;", html)
        self.assertIn("termFrame.contentWindow.dispatchEvent(new Event('resize'));", html)

    def test_terminal_does_not_refit_on_a_page_scroll(self):
        # #2663: on a phone a page scroll shows or hides the address bar. The terminal must not fit again (flicker).
        html = page()
        # The height uses the small viewport (100svh: the address bar shown); the address bar does not change it.
        self.assertIn('<div id="term-svh" class="term-svh" aria-hidden="true"></div>', html)
        self.assertIn("height: 100vh; height: 100svh; visibility: hidden;", html.split(".term-svh {", 1)[1].split("}", 1)[0])
        self.assertIn("Math.min(visible, small)", html)
        self.assertNotIn("100dvh", html)
        # A viewport resize fits once after the changes stop; a small change (the address bar) does not fit.
        self.assertIn("const TERM_FIT_DELAY = 200;", html)
        self.assertIn("const TERM_FIT_STEP = 100;", html)
        resize = html.split("function onViewportResize() {", 1)[1].split("}", 1)[0]
        self.assertIn("window.clearTimeout(termFitTimer);", resize)
        self.assertIn("window.setTimeout(() => fitTermBox(false), TERM_FIT_DELAY);", resize)
        fit = html.split("function fitTermBox(force = true) {", 1)[1].split("function queueFitTermBox()", 1)[0]
        self.assertIn("Math.abs(view.height - last.height) < TERM_FIT_STEP) return;", fit)
        # visualViewport 'scroll' events never fit; the page scrolls to the box only when the keyboard opens or closes.
        self.assertNotIn("addEventListener('scroll', queueFitTermBox", html)
        self.assertNotIn("addEventListener('scroll', onViewportResize", html)
        self.assertIn("if (!force && last && document.activeElement === termFrame) {", fit)

    def test_command_layout_on_a_phone(self):
        # #1590: on a narrow screen a command takes the full width; Copy, host and Run go on a row below it.
        html = page()
        self.assertIn(".copy-block { display: flex; flex-wrap: wrap;", html)
        phone = html.split("@media (max-width: 560px) {", 1)[1].split("}\n}", 1)[0]
        self.assertIn(".copy-block code { flex-basis: 100%; }", phone)


class AnswerTests(unittest.TestCase):
    def test_one_tap_answers(self):
        from harness.worklog_dashboard import _answer
        self.assertEqual(_answer("run", "On host-a, run: sudo x"), "done")
        self.assertEqual(_answer("approve", "waits for the user's explicit go-ahead"), "ok")
        self.assertEqual(_answer("decide", "Needs user OK: push 15266e0 to GitHub"), "ok")
        self.assertEqual(_answer("decide", "needs user review: options in desc"), "")
        self.assertEqual(_answer("decide", "Waiting for you to pick dev or dev_hh"), "")
        self.assertEqual(_answer("device", "device test on the Pixel needs the user"), "")

    def test_todo_items_carry_the_answer(self):
        st = Worklog()
        st.tasks[1] = Task(1, "Push", status="blocked", owner="a@b", result="Needs user OK: push to main")
        st.tasks[2] = Task(2, "Key", status="blocked", owner="a@b", result="On host-a, run: echo k")
        answers = {i["num"]: i["answer"] for g in todo(st) for i in g["items"]}
        self.assertEqual(answers, {1: "ok", 2: "done"})

    def test_expected_replies_are_parsed_from_the_block_text(self):
        from harness.worklog_dashboard import expected_replies as r
        self.assertEqual(r("on 28palomas, run: `sudo x` (fixes 'Permission denied'). Then reply 'nonraw done'."),
                         ["nonraw done"])
        self.assertEqual(r("2) run: install x  (no URL in chat). 3) Reply 'webhook done'. Next: I test."),
                         ["webhook done"])
        self.assertEqual(r('Then reply "Key Done" here'), ["Key Done"])
        self.assertEqual(r("Reply 'done'."), ["done"])
        self.assertEqual(r("ACTION for you: run x. Reply '1697 done'."), ["1697 done"])
        self.assertEqual(r("Run it, then reply 'S10 done'"), ["S10 done"])
        self.assertEqual(r("Reply 'cloudflare done' or '1164 done'. Next: agents test the key."),
                         ["cloudflare done", "1164 done"])
        self.assertEqual(r("Then reply 'installed'. After that I end it."), ["installed"])
        self.assertEqual(r("Then reply 'phone on'. Rule B is in the app."), ["phone on"])
        self.assertEqual(r("Reply \u2018terms done\u2019."), ["terms done"])
        self.assertEqual(r("Reply 'testers' (they are invited: keep it off) or 'public' (set it on)."),
                         ["testers", "public"])
        self.assertEqual(r("REPLY 'tested'. I then check the logs for 'tile route'."), ["tested"])  # next sentence: no
        self.assertEqual(r("Reply 'pass' or 'fail: ...'."), ["pass"])  # a placeholder is not a reply
        self.assertEqual(r("Reply 'zoom ok' or 'zoom bad: <what you saw>'"), ["zoom ok"])
        self.assertEqual(r("Reply 'cloudflare done' or the step names (for example 'S15 done')."), ["cloudflare done"])
        self.assertEqual(r("The user's reply was 'no' last time. Run x."), ["no"])
        self.assertEqual(r("Reply ok or what you heard."), [])  # not quoted
        self.assertEqual(r("run: x. Then tell me 'done'"), [])
        self.assertEqual(r("Reply 'a', 'b', 'c' or 'd'"), ["a", "b", "c"])  # at most REPLIES_MAX
        self.assertEqual(r(""), [])

    def test_todo_items_carry_the_replies(self):
        st = Worklog()
        st.tasks[1] = Task(1, "Key", status="blocked", owner="a@b", result="On host-a, run: echo k. Then reply 'key done'.")
        st.tasks[2] = Task(2, "Key", status="blocked", owner="a@b", result="On host-a, run: echo k")
        st.tasks[3] = Task(3, "Phone", status="blocked", owner="a@b", result="Turn the phone on. Reply 'phone on'.")
        replies = {i["num"]: i["replies"] for g in todo(st) for i in g["items"]}
        self.assertEqual(replies, {1: ["key done"], 2: [], 3: ["phone on"]})
        from harness.worklog_dashboard import command_backlog
        rows = command_backlog(st, [], "host-a")
        self.assertEqual([(row["num"], row["replies"]) for row in rows], [(1, ["key done"]), (2, [])])

    def test_page_has_reply_buttons_and_copy_to_terminal(self):
        html = page()
        self.assertIn("function replyButtons(num, onStatus) {", html)
        self.assertNotIn("doneReplyButton", html)
        self.assertIn("\"Reply '\" + text + \"'\"", html)
        self.assertIn("body: JSON.stringify({task: num, text: text})", html)
        self.assertIn("'Copy to terminal'", html)
        self.assertNotIn("'Run in terminal'", html)
        # With the terminal on, a command row has Copy to terminal, for a sudo command "Approve with passkey"
        # (#2649), then the reply buttons.
        start = html.index("function commandBlock(")
        body = html[start:html.index("function richText(", start)]
        self.assertIn("if (!termEnabled) {", body)
        self.assertIn("row.append(node('code', '', text), select, runButton(num, index, () => select.value));\n"
                      "    const sudo = sudoCommandOf(text);\n"
                      "    if (sudo) row.append(...passkeyControls(sudo, num, () => select.value, origin));\n"
                      "    row.append(...replies);", body)
        self.assertNotIn("copyBlock", body[body.index("const row = node('div', 'copy-block');"):])
        # The terminal backlog: the replies after the last command of an item.
        start = html.index("function renderTermBacklog(")
        body = html[start:html.index("async function runInTerminal(", start)]
        self.assertIn("if (lastOfItem) code.append(...replyButtons(entry.num,", body)
        # A to-do item without a command gets its reply buttons in its row, and no general Done then.
        self.assertIn("if (!(item.replies || []).length && QUICK[item.answer]) {", html)
        # The host list shows the count of work items per host.
        self.assertIn("function hostItemCount(name) {", html)
        self.assertIn("termHost.replaceChildren(...termHostList.map(hostOption));", html)

    def test_page_offers_send_ok_and_done(self):
        html = page()
        self.assertIn("label: 'OK', text: 'OK, go ahead.'", html)
        self.assertIn("label: 'Done', text: 'Done: I ran the command.", html)
        self.assertIn("} else if (quick && QUICK[quick.answer]) {\n      buttons.push(quickButton(", html)
        self.assertIn("if (!(item.replies || []).length && QUICK[item.answer]) {", html)

    def test_todo_rows_have_short_reply_ok_done_buttons(self):
        html = page()
        # Each to-do row: a short "Reply" (opens the reply box), then OK / Done if asked; no long focus button.
        self.assertIn("const reply = node('button', 'reply-submit', 'Reply');", html)
        start = html.index("function renderTodo(")
        body = html[start:html.index("function packTodo(", start)]
        self.assertNotIn("Talk to", body.replace("\"Talk to <agent> now\"", ""))
        self.assertIn("showTask(item.num);", body)
        # Focus stays in the work item's reply box.
        self.assertIn("'Talk to ' + agent + ' now'", html)

    def test_quick_answers_take_their_note_from_the_reply_box(self):
        html = page()
        # No separate note input next to Send OK / Done anywhere.
        self.assertNotIn("quickInput", html)
        self.assertNotIn("quick-extra", html)
        self.assertNotIn("optional note, sent along", html)
        # The note is the text in the work item's one reply box (or its draft).
        self.assertIn("return f ? f.textarea.value : (drafts.get('task:' + num) || '');", html)
        self.assertIn("const note = replyText(num).trim();", html)
        # Empty: the canned text goes unchanged (one tap as before).
        self.assertIn("const text = note ? quick.text + ' ' + note : quick.text;", html)
        self.assertIn("if (overLimit(text)) {  // the note is too long: keep it, send nothing", html)
        # After a send the reply box and its draft are cleared, as Send reply does.
        self.assertIn("if (note) clearReply(num);", html)
        self.assertIn("if (f) f.textarea.value = '';\n    clearDraft('task:' + num);", html)
        # Both places use the same button: the reply form and the to-do row.
        self.assertIn("buttons.push(quickButton(task.num, task.owner, quick.answer, null));", html)
        self.assertIn("row.append(quickButton(item.num, item.owner, item.answer, result => {", html)
        # Old 'quick:N' drafts are removed.
        self.assertIn("name.startsWith(DRAFT_PREFIX + 'quick:')", html)

    def test_no_bold_text_outside_headings(self):
        import re
        html = page()
        css = html[html.index("<style>"):html.index("</style>")]
        bold = [line.split("{")[0].strip() for line in css.splitlines() if re.search(r"font-weight: *(bold|[6-9]\d\d)", line)]
        # Only section titles may be bold (and h1/h2/h3 by browser default).
        self.assertEqual(bold, [".todo-group > summary", ".section > summary"])
        self.assertIn("button, input, select, textarea { font: inherit; font-weight: normal; }", css)
        for rule in (".task-title {", ".control-label {", ".topic-name {", ".todo-topic {", ".topic-link {",
                     ".status {", ".reply-submit {", ".field-value {", ".description {", ".priority {"):
            line = next(l for l in css.splitlines() if l.startswith(rule))
            self.assertNotIn("font-weight", line, rule)
        self.assertNotIn("<strong", html)
        self.assertNotIn("<b>", html)


class AnsweredTests(unittest.TestCase):
    def test_user_answer_moves_item_and_agent_reply_is_its_ack(self):
        from harness.worklog_dashboard import is_person
        st = Worklog()
        st.tasks[1] = Task(1, "Key", status="blocked", owner="a@m1/sub-1", result="On host, run: echo k",
                           notes=[(100.0, "a@m1/sub-1", "[blocked] On host, run: echo k")])
        st.tasks[2] = Task(2, "Push", status="blocked", owner="b@m2", result="Needs user OK: push",
                           notes=[(100.0, "b@m2", "[blocked] Needs user OK: push")])
        st.messages = [
            Message(1, "jo@example.com", "a@m1/sub-1", 1, 50.0, "old answer, before the block"),
            Message(2, "c@m3", "b@m2", 2, 150.0, "an agent's message is not the user's answer"),
            Message(3, "jo@example.com", "a@m1/sub-1", 1, 200.0, "Done: I ran the command."),
            Message(4, "a@m1", "jo@example.com", 1, 300.0, "Thanks, SSH works now."),
        ]
        groups = {g["key"]: g for g in todo(st)}
        item = groups["answered"]["items"][0]
        self.assertEqual(item["num"], 1)
        self.assertEqual(item["answered"]["text"], "Done: I ran the command.")
        self.assertEqual(item["ack"]["text"], "Thanks, SSH works now.")
        self.assertNotIn("run", groups)
        self.assertEqual([i["num"] for i in groups["approve"]["items"]], [2])
        self.assertIsNone(groups["approve"]["items"][0]["answered"])
        self.assertEqual([g["key"] for g in todo(st)][-1], "answered")
        self.assertTrue(is_person("human:dashboard") and is_person("jo@example.com"))
        self.assertFalse(is_person("harness-2@28palomas-rtx3090") or is_person("a@m1/sub-1"))

    def test_page_shows_answers_instead_of_buttons(self):
        html = page()
        self.assertIn("'✔ You answered '", html)
        self.assertIn("'Waiting for ' + (item.owner || 'the agent') + ' to answer.'", html)
        self.assertIn("li.append(done);\n        } else {\n          // Short buttons: Reply", html)


class FileLinkTests(unittest.TestCase):
    def setUp(self):
        import json as _json
        import tempfile
        from harness import config
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        repo = self.root / "repo"
        (repo / "docs").mkdir(parents=True)
        (repo / "docs" / "plan.md").write_text("# Plan")
        (repo / "docs" / "shot.png").write_bytes(b"png")
        (repo / "notes.md").write_text("notes")
        (repo / ".hidden").mkdir()
        (repo / ".hidden" / "x.md").write_text("no")
        (repo / "api_token.json").write_text("{}")
        (repo / "code.py").write_text("print()")
        registry = self.root / "gdocs.json"
        registry.write_text(_json.dumps({str(repo / "docs" / "plan.md"): {
            "url": "https://docs.google.com/document/d/abc/edit"}}))
        for name, value in (("DASHBOARD_FILE_ROOTS", [self.root]), ("DASHBOARD_GDOC_REGISTRIES", [registry])):
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.state = Worklog()
        self.state.workers["a@m1"] = Worker("a@m1", machine="m1", desc=f"claude in {repo}")
        self.state.tasks[1] = Task(1, "T", owner="a@m1")
        self.repo = repo

    def test_resolve(self):
        from harness.worklog_dashboard import resolve_file
        self.assertEqual(resolve_file(self.state, "m1", "docs/plan.md", 1),
                         (self.repo / "docs" / "plan.md", "https://docs.google.com/document/d/abc/edit"))
        self.assertEqual(resolve_file(self.state, "m1", "`notes.md`", 1), (self.repo / "notes.md", None))
        self.assertEqual(resolve_file(self.state, "m1", str(self.repo / "docs" / "shot.png")),
                         (self.repo / "docs" / "shot.png", None))
        for ref in (".hidden/x.md", "api_token.json", "code.py", "docs/../../etc/passwd", "missing.md",
                    "/etc/hostname"):
            self.assertEqual(resolve_file(self.state, "m1", ref, 1), (None, None), ref)
        self.assertEqual(resolve_file(self.state, "other-machine", "notes.md", 1), (None, None))

    def test_file_response(self):
        from harness.worklog_dashboard import file_response
        status, headers, body = file_response(self.state, "m1", {"path": "docs/plan.md", "task": "1"})
        self.assertEqual((status, headers["Location"]), (302, "https://docs.google.com/document/d/abc/edit"))
        status, headers, body = file_response(self.state, "m1", {"path": "docs/plan.md", "task": "1", "raw": "1"})
        self.assertEqual((status, body), (200, self.repo / "docs" / "plan.md"))
        self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(headers["Content-Security-Policy"], "sandbox")
        self.assertEqual(file_response(self.state, "m1", {"path": "code.py", "task": "x"})[0], 404)

    def test_page_links_urls_and_files(self):
        html = page()
        self.assertIn("function linkify(parent, text, task)", html)
        self.assertIn("link.rel = 'noopener noreferrer';", html)
        self.assertIn("return 'file?' + query.toString();", html)
        self.assertIn("richText(task.result, 'description', task.num, (todoItem(task.num) || {}).commands)", html)


class TopicTests(unittest.TestCase):
    def test_snapshot_carries_the_topic_hierarchy(self):
        from harness.worklog import run_command
        st = Worklog()
        base = (int(1.8e12) - 1420070400000) << 22
        for i, argv in enumerate((["add", "App work", "--topic", "placeframe/app"],
                                  ["topic-parent", "ui", "app"], ["add", "UI work", "--topic", "ui"],
                                  ["add", "Other", "--topic", "harness"])):
            self.assertTrue(st.apply(base + (i << 22), run_command(st, argv, "a@b", set())[1])[0])
        data = snapshot(st, "m", now=1.0)
        self.assertEqual(data["topic_parents"], {"app": "placeframe", "ui": "app"})
        self.assertEqual([(t["topic"], t["topic_path"]) for t in data["tasks"]],
                         [("app", "placeframe/app"), ("ui", "placeframe/app/ui"), ("harness", "harness")])

    def test_page_sections_are_collapsed_and_remembered(self):
        html = page()
        # Panels in the page HTML are details elements, closed in the HTML.
        for piece in ('<details id="todo" class="todo"', '<details id="topics" class="topics">',
                      '<details id="side-leases" class="side-section">',
                      '<details id="side-history" class="side-section">', 'id="collapse-all"', 'id="expand-all"',
                      ">Collapse all<", ">Expand all<"):
            self.assertIn(piece, html)
        self.assertNotIn("<details open", html)
        self.assertNotIn('class="side-section">\n      <div class="section-head">', html)
        # The open state is kept in localStorage; anything not stored is closed.
        for piece in ("const OPEN_KEY = 'worklog-open';", "localStorage.setItem(OPEN_KEY, JSON.stringify(stored))",
                      "function remember(details, id, dflt = false, onToggle)",
                      "remember(details, 'task:' + task.num, false,", "remember(details, 'task:' + id, openByDefault);",
                      "remember(details, 'topic:' + topic.key);", "remember(el, 'topicdetails:' + topic);",
                      "remember(details, 'todo:' + group.key, false,", "remember(document.getElementById('todo'), 'todo'",
                      "'side:' + name", "setOpen('new', open);"):
            self.assertIn(piece, html)
        for piece in ("'Description', false,", "'Status report', false,", "'Activity · ' + count, false,",
                      "!!drafts.get('task:' + task.num), replyForm(task)"):
            self.assertIn(piece, html)
        # A #task-N link opens and stores the work item, its topics and its reply.
        self.assertIn("const ids = ['topics', 'task:' + num, 'task:' + num + ':reply']", html)
        for old in ("openTasks", "openAreas", "openSections", "openTodoGroups", "group.key !== 'later'"):
            self.assertNotIn(old, html)

    def test_page_previews_a_work_item_in_the_todo_panel(self):
        html = page()
        # The panel is in "Work items for you", below its groups: it collapses with the section.
        todo = html.index('<details id="todo"')
        self.assertLess(todo, html.index('id="todo-groups"'))
        self.assertLess(html.index('id="todo-groups"'), html.index('<section id="preview"'))
        self.assertLess(html.index('<section id="preview"'), html.index('</details>', todo))
        self.assertLess(html.index('</details>', todo), html.index('<section id="stats"'))
        # The section shows while the preview has a work item, also when nothing waits for the user.
        self.assertIn("document.getElementById('todo').hidden = !todoTotal && previewNum === null;", html)
        # A user action opens the section; a stored preview at page load does not.
        self.assertIn("if (reveal) document.getElementById('todo').open = true;", html)
        self.assertIn("showTask(num, true, hashTask() !== null)", html)
        for piece in ('id="preview-next"', 'id="preview-close"', 'id="preview-list"', 'id="preview-body"',
                      ">Next waiting", ">Close", ">Show in list<"):
            self.assertIn(piece, html)
        # One element and one reply form per work item: it moves into the panel; the list shows a line.
        for piece in ("const PREVIEW_KEY = 'worklog-preview';", "function listNode(task)",
                      "' is open in the preview above.'", ".map(listNode))", "reconcile(previewBody, [el]);",
                      "function releasePreview(num)", "function closePreview()", "function showInList(num)",
                      "localStorage.removeItem(PREVIEW_KEY)", "localStorage.setItem(PREVIEW_KEY, String(num))",
                      "setHash(null);", "setHash(num);", "renderPreview();",
                      "keepView(() => showTask(next, false))"):
            self.assertIn(piece, html)
        # Next waiting: the to-do order without the answered group, with wrap-around.
        self.assertIn("filter(group => group.key !== 'answered')", html)
        self.assertIn("return nums[(at + 1) % nums.length];", html)
        self.assertIn("' of ' + nums.length + ' waiting'", html)
        self.assertIn("previewNext.disabled = next === null;", html)
        # Sections in the panel open (not Information); the change is not stored.
        self.assertIn("!id.endsWith(':information')) setQuiet(el, true);", html)
        self.assertIn("const quiet = details.closest('#preview') ||", html)
        # The work item stays in the panel when it goes from the state.
        self.assertIn("const task = findTask(previewNum) || previewTask;", html)
        # #task-N links in text open the preview.
        self.assertIn("const own = /^#task-(\\d+)$/.exec(target);", html)

    def test_page_groups_work_items_by_top_topic(self):
        html = page()
        for piece in ("function topicTree(tasks)", "node('details', topic.depth ? 'topic subtopic' : 'topic')",
                      "Work items by topic", '<label class="control-label">Topic'):
            self.assertIn(piece, html)


class TopicDetailTests(unittest.TestCase):
    def test_topic_links_and_notes_in_snapshot_and_wl(self):
        from harness.worklog import run_command
        st = Worklog()
        base = (int(1.8e12) - 1420070400000) << 22

        def apply(i, argv, who="a@b"):
            return st.apply(base + (i << 22), run_command(st, argv, who, set())[1])

        self.assertTrue(apply(1, ["topic", "Placeframe", "--link", "https://x.ts.net/m", "--label", "Mapper"])[0])
        self.assertTrue(apply(2, ["topic", "placeframe", "--note", "Restart with `mapper/restart.sh`"], "jo@x")[0])
        self.assertFalse(apply(3, ["topic", "placeframe", "--link", "javascript:alert(1)"])[0])
        self.assertFalse(apply(4, ["topic", "placeframe", "--unlink", "Nope"])[0])
        self.assertTrue(apply(5, ["area", "placeframe", "--link", "https://x.ts.net/v", "--label", "Viewer"])[0])  # old name
        self.assertTrue(apply(6, ["topic", "placeframe", "--unlink", "Viewer"])[0])
        data = snapshot(st, "m", now=1.0)["topics"]
        self.assertEqual(list(data), ["placeframe"])
        self.assertEqual(data["placeframe"]["links"], {"Mapper": "https://x.ts.net/m"})
        self.assertEqual(data["placeframe"]["notes"][0]["by"], "jo@x")
        shown = run_command(st, ["topic", "placeframe"], "a@b", set())[0]
        self.assertIn("Mapper: https://x.ts.net/m", shown)
        self.assertIn("Restart with", shown)

    def test_page_has_topic_details_with_safe_links(self):
        html = page()
        self.assertIn("const children = (topic.name ? [topicDetails(topic.name, info)] : [])", html)
        self.assertIn("'Topic details · '", html)
        self.assertNotIn("Area details", html)
        self.assertIn("return /^https?:\\/\\//i.test(String(url || ''))", html)
        self.assertIn("link.rel = 'noopener noreferrer';", html)
        self.assertIn("fetch('topic' + window.location.search", html)

    def test_page_has_persistent_new_work_item_form(self):
        html = page()
        for piece in ('id="new-item-toggle"', '<section id="new-item" class="new-item"', 'id="new-title"',
                      'maxlength="200" required', f'id="new-desc" maxlength="{TEXT_MAX}"', 'list="new-topic-list"',
                      '<datalist id="new-topic-list"></datalist>', '<option value="2" selected>',
                      'id="new-submit" class="reply-submit" type="submit">Create<', '>Cancel</button>',
                      'id="new-status" class="reply-status"'):
            self.assertIn(piece, html)
        self.assertIn("fetch('add' + window.location.search", html)
        self.assertIn("JSON.stringify({title: title, desc: desc, topic: topic, prio: Number(newPrio.value)})", html)
        self.assertIn("draftBox('new:item', newDesc)", html)
        self.assertIn("showTask(created);", html)
        self.assertIn("renderTopicList(data);", html)
        # The form is static HTML, outside the containers that live updates rebuild.
        form = html.index('<section id="new-item"')
        self.assertLess(form, html.index('id="todo-groups"'))
        self.assertLess(form, html.index('<div id="topic-list">'))

    def test_page_puts_new_item_top_right_and_search_above_topic_list(self):
        html = page()
        # Header (with the New item toggle at the right), then the form, then "Work items for you",
        # then the counts and the "Over time" charts, then search directly above the topic list.
        header = html.index('<header class="topbar">')
        header_end = html.index('</header>')
        toggle = html.index('id="new-item-toggle"')
        form = html.index('<section id="new-item"')
        todo = html.index('<details id="todo"')
        todo_end = html.index('</details>', todo)
        search = html.index('<input id="search" type="search"')
        self.assertLess(html.index('<div class="live-meta">'), toggle)
        self.assertLess(header, toggle)
        self.assertLess(toggle, header_end)
        self.assertLess(header_end, form)
        self.assertLess(form, todo)
        self.assertLess(todo, html.index('<section id="preview"'))
        self.assertLess(todo_end, html.index('<section id="stats"'))
        self.assertLess(html.index('<section id="stats"'), html.index('<details id="trends"'))
        main = html.index('<main>')
        self.assertLess(html.index('</details>', html.index('<details id="trends"')), main)
        controls = html.index('<section class="controls"')
        self.assertLess(main, controls)
        self.assertLess(controls, search)
        self.assertLess(search, html.index('id="live-status"'))
        # Nothing but the search section sits between <main> and the topic list.
        topics = html.index('<details id="topics"')
        self.assertEqual(html[main:topics].count('<section'), 1)
        self.assertEqual(html.index('</section>', controls), html.rindex('</section>', 0, topics))
        self.assertLess(search, html.index('<div id="topic-list">'))
        # The form stays collapsed by default; its open state is remembered.
        self.assertIn('<section id="new-item" class="new-item" aria-label="New work item" hidden>', html)
        self.assertIn("setOpen('new', open);", html)
        self.assertIn("if (isOpen('new') || newTitle.value || newDesc.value) showNewForm(true, false);", html)


class UserAskTests(unittest.TestCase):
    """#885: the one rule (dashboard To-do and idle monitor) for a block text that asks the user."""

    def test_clear_asks(self):
        for text in ["Needs user OK", "ACTION for you: reply 'ok'", "Decision for you", "Decisions for you: D1",
                     "Reply A or B", "run: sudo reboot", "user must sign in", "Needs you at 28palomas",
                     "5 decisions for the user, Doc ...", "Run on gx10: gcloud auth login"]:
            self.assertEqual(user_ask(text), "ask", text)

    def test_unsure_and_none(self):
        self.assertEqual(user_ask("needs Apple developer credentials"), "unsure")
        self.assertEqual(user_ask("waits for real user behaviour data (user: low priority, revisit then)"), "")
        self.assertEqual(user_ask("waits for #80 tests"), "")
        self.assertEqual(user_ask(""), "")

    def test_todo_items_carry_it(self):
        state = Worklog()
        state.tasks[1] = Task(1, "One", status="blocked", owner="a@m", result="ACTION for you: reply 'ok'")
        state.tasks[2] = Task(2, "Two", status="blocked", owner="a@m", result="waits for the GPU")
        asks = {item["num"]: item["asks"] for group in todo(state) for item in group["items"]}
        self.assertEqual(asks, {1: "ask", 2: ""})



class SudoDetectionTest(unittest.TestCase):
    """The page finds sudo commands that a passkey can approve (#2674): sudoCommandOf() for a command text,
    in node. sudo_mentions() of the server finds the sudo commands inside sentences."""

    def detect(self, texts):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        html = page()
        code = html[html.index("  const COMMENT_RE = "):html.index("  const passkeyRuns = ")]
        script = code + "\nconst texts = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n" \
                        "console.log(JSON.stringify(texts.map(t => [sudoCommandOf(t), commandForm(t)])));\n"
        out = subprocess.run([node, "-e", script], input=json.dumps(texts), capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_command_texts(self):
        cases = {
            "cd ~/github/placeframe-nav && sudo sh ops/log_retention_root_install.sh":
                "cd ~/github/placeframe-nav && sudo sh ops/log_retention_root_install.sh",
            "echo PasswordAuthentication no | sudo tee /etc/x.conf && sudo systemctl reload ssh":
                "echo PasswordAuthentication no | sudo tee /etc/x.conf && sudo systemctl reload ssh",
            "sudo ~/x/tune.sh swap-size 8 -- makes /swap.img 8 GiB": "sudo ~/x/tune.sh swap-size 8",
            "`sudo smartctl -a /dev/nvme0`": "sudo smartctl -a /dev/nvme0",
            "sudo ip netns exec x -- systemctl restart y": "sudo ip netns exec x -- systemctl restart y",
            "sudo env 'a -- it is' x": "sudo env 'a -- it is' x",
            "ssh -t h 'cd ~/x && sudo sh ops/a.sh'": None,
            "echo sudo is here": None,
            "pseudo sudoers": None,
        }
        got = self.detect(list(cases))
        self.assertEqual([g[0] for g in got], list(cases.values()))
        self.assertEqual([g[1] for g in got], [worklog_dashboard.passkey_form(t) for t in cases])  # one rule

    def test_commands_in_sentences(self):
        texts = [
            "(1) sudo ~/x/tune.sh swappiness 10 -- sets vm.swappiness 20 -> 10 now. (2) Later: sudo ~/x/tune.sh "
            "swap-size 8 -- makes it 8 GiB. Undo of both: sudo .../tune.sh undo.",
            "D4 NVMe wear: A run sudo smartctl -a /dev/nvme0 and paste / B skip; rec A.",
            "Run `sudo gpasswd -d arnab sudo` on 28palomas.",
            "Reply 'done' after: sudo systemctl restart foo. Then wait.",
            "Uses pseudo sudoers file.",
            "Use ssh host sudo reboot, or ssh host 'sudo reboot'.",
            "Later: sudo sh /x/y.sh with the new option.",
            "Later: `sudo reboot`. Now run: `sudo sh /x/y.sh`.",
        ]
        got = [worklog_dashboard.sudo_mentions(t) for t in texts]
        self.assertEqual(got, [["sudo ~/x/tune.sh swappiness 10", "sudo ~/x/tune.sh swap-size 8"],
                               ["sudo smartctl -a /dev/nvme0"], [],  # the gpasswd command is in block_commands()
                               ["sudo systemctl restart foo"], [], [], [], ["sudo reboot"]])

    def test_page_has_the_run_as_root_form(self):
        html = page()
        for needle in ('id="passkey-hosts"', 'id="passkey-command"', 'id="passkey-cwd"', "'All hosts'",
                       "passkey-multi-request", "passkey-multi-approve", 'id="passkey-run"'):
            self.assertIn(needle, html)
        self.assertNotIn("'passkey-request'", html)  # the page uses the batch flow, also for one host


ONE_TAP_HARNESS = r"""
const scenario = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const events = [];
const els = {};
function fake(id) {
  return {id: id, hidden: false, disabled: false, value: '', className: '', textContent: '', checked: false, open: false,
    dataset: {}, children: [], classList: {toggle() {}, contains() { return false; }}, append(...c) { this.children.push(...c); },
    replaceChildren(...c) { this.children = c; }, addEventListener() {}, focus() {},
    showModal() { this.open = true; events.push('dialog'); }, close() { this.open = false; }};
}
const document = {
  getElementById(id) { return els[id] || (els[id] = fake(id)); },
  querySelectorAll() { return []; },
  createTextNode(text) { return {textContent: text}; },
};
['passkey-approve', 'passkey-edit', 'passkey-toast'].forEach(id => { document.getElementById(id).hidden = true; });
function node(tag, className, text) { const el = fake(tag); el.className = className || ''; el.textContent = text || ''; return el; }
async function readJson(response) { return response.json(); }
let termHostList = scenario.hosts || [];
async function loadTermHosts() { events.push('hosts'); }
let termEnabled = true;
function commandActed(num) { events.push('acted:' + num); }
let item = scenario.item === undefined ? {num: 7, agent: 'a@m', failures: {}} : scenario.item;
function todoItem(num) { return item && item.num === num ? item : null; }
function formatTime(at) { return 'T' + at; }
async function refresh() { events.push('refresh'); }
async function copyText() {}
const window = {PublicKeyCredential: function () {}, setTimeout: f => f()};
const replies = {'passkey-multi-request': scenario.request,
  'passkey-multi-approve': scenario.approve || {ok: true, results: [{ok: true, id: 'r1', host: 'h1', helper_host: 'h1'}]},
  'passkey-result': scenario.result || {ok: true, state: 'done', exit_code: 0, output_tail: 'fine'},
  'passkey-report': {ok: true}};
async function fetch(path, init) {
  events.push('fetch:' + path);
  if (path === 'passkey-multi-request') events.push('body:' + init.body);
  if (path === 'passkey-report') events.push('report:' + init.body);
  const data = replies[path];
  return {ok: !!data.ok, status: data.ok ? 200 : 409, json: async () => data};
}
const navigator = {credentials: {get: async opts => {
  events.push('get:' + opts.publicKey.rpId);
  if (scenario.get === 'cancel') { const e = new Error('The operation either timed out or was not allowed.'); e.name = 'NotAllowedError'; throw e; }
  const b = new Uint8Array([1, 2]).buffer;
  return {rawId: b, response: {clientDataJSON: b, authenticatorData: b, signature: b}};
}}};
"""

ONE_TAP_RUN = r"""
(async () => {
  const origin = scenario.origin || 'todo';
  const host = scenario.host === undefined ? 'h1' : scenario.host;
  const controls = passkeyControls('sudo systemctl restart foo', 7, () => host, origin);
  const run = passkeyRunOf('sudo systemctl restart foo', 7, origin);
  const text = el => [el.textContent || '', ...(el.children || []).map(text)].join('|');
  await passkeyInlineRun(run);
  const first = {phase: run.phase, button: run.button.textContent};
  if (scenario.retap) { scenario.get = scenario.retapGet || 'ok'; await passkeyInlineRun(run); }
  if (scenario.again) await passkeyInlineRun(run);
  if (scenario.failure) {  // the new state has the failure and who got it
    item.failures[run.command] = scenario.failure;
    run.el.querySelector = () => run.el.children[0];
    passkeyConfirm();
  }
  const g = id => document.getElementById(id);
  console.log(JSON.stringify({events: events, phase: run.phase, first: first, button: run.button.textContent,
    disabled: run.button.disabled, row: text(run.el), rowClass: run.el.className, controls: controls.length,
    inRow: controls.includes(run.el), term: text(g('term-passkey')), termHidden: g('term-passkey').hidden,
    dialog: g('passkey-dialog').open, keep: passkeyKeep(7, 'sudo systemctl restart foo'), epoch: passkeyEpoch,
    open: (run.el.children.find(c => (c.className || '').startsWith('passkey-out')) || {}).open || false}));
})();
"""

GOOD_REQUEST = {"ok": True, "group": "g1", "challenge": "AAAA", "rp_id": "x.ts.net", "allow_credentials": ["AQI"],
                "command": "sudo systemctl restart foo", "num": 7, "cwd_guess": None,
                "requests": [{"ok": True, "host": "h1", "helper_host": "h1", "hash": "abcdef0123456789abcdef", "id": "r1",
                              "expires_in": 300, "timeout": 600, "allow_credentials": ["AQI"], "warnings": []}]}


class PasskeyOneTapTest(unittest.TestCase):
    """#2704: the row's "Approve with passkey" runs inline: no dialog. One tap gets the request and calls the
    passkey prompt; the row shows the state and the output. The test runs the page's passkey code in node with a
    fake DOM, fetch and navigator.credentials."""

    def run_tap(self, request, get="ok", **more):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        html = page()
        code = html[html.index("  const passkeyDialog = "):html.index("  async function loadPasskeyInfo(")]
        script = ONE_TAP_HARNESS + code + ONE_TAP_RUN
        out = subprocess.run([node, "-e", script], input=json.dumps({"request": request, "get": get, **more}),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_one_tap_asks_the_row_host_then_the_passkey_without_a_dialog(self):
        got = self.run_tap(GOOD_REQUEST)
        ev = got["events"]
        self.assertEqual([e for e in ev if not e.startswith(("body:", "acted:"))][:3],
                         ["fetch:passkey-multi-request", "get:x.ts.net", "fetch:passkey-multi-approve"])
        self.assertNotIn("dialog", ev)
        self.assertFalse(got["dialog"])
        body = json.loads(next(e for e in ev if e.startswith("body:"))[5:])
        self.assertEqual(body["hosts"], ["h1"])
        self.assertEqual(body["num"], 7)
        self.assertTrue(got["inRow"])
        self.assertIn("h1 · SHA-256 abcdef0123456789…", got["row"])  # host and hash in small text

    def test_success_shows_done_and_collapsed_output_then_the_row_goes(self):
        got = self.run_tap(GOOD_REQUEST)
        self.assertEqual(got["phase"], "done")
        self.assertIn("Done ✓ on h1 (exit 0).", got["row"])
        self.assertIn("Output|fine", got["row"])
        self.assertFalse(got["open"])
        self.assertIn("success", got["rowClass"])
        # After the flash: the To-do draws again (the server hid the ran command) and the terminal bar too.
        self.assertIn("refresh", got["events"])
        self.assertIn("hosts", got["events"])
        self.assertEqual(got["epoch"], 1)
        self.assertFalse(got["keep"])

    def test_failure_shows_the_error_tail_expanded(self):
        got = self.run_tap(GOOD_REQUEST, result={"ok": True, "state": "done", "exit_code": 2, "output_tail": "boom"})
        self.assertEqual(got["phase"], "failed")
        self.assertIn("h1: exit code 2. Sending the error to a…", got["row"])
        self.assertIn("boom", got["row"])
        self.assertIn("Copy error", got["row"])
        self.assertTrue(got["open"])
        self.assertIn("error", got["rowClass"])
        self.assertNotIn("refresh", got["events"])
        self.assertEqual(got["button"], "Approve with passkey")

    def test_refused_approval_shows_in_the_row(self):
        got = self.run_tap(GOOD_REQUEST, approve={"ok": False, "text": "h1: bad signature", "results": [
            {"ok": False, "id": "r1", "host": "h1", "helper_host": "h1", "text": "bad signature"}]})
        self.assertEqual(got["phase"], "error")
        self.assertIn("Refused: h1: bad signature", got["row"])

    def test_cancel_gives_tap_to_approve_then_one_tap_runs_it(self):
        got = self.run_tap(GOOD_REQUEST, get="cancel")
        self.assertNotIn("fetch:passkey-multi-approve", got["events"])
        self.assertEqual(got["phase"], "tap")
        self.assertEqual(got["button"], "Tap to approve")
        self.assertIn("Tap to approve", got["row"])
        got = self.run_tap(GOOD_REQUEST, get="cancel", retap=True)
        self.assertEqual(got["first"], {"phase": "tap", "button": "Tap to approve"})
        self.assertEqual(got["events"].count("fetch:passkey-multi-request"), 1)  # the same request again
        self.assertIn("fetch:passkey-multi-approve", got["events"])
        self.assertEqual(got["phase"], "done")

    def test_no_enrolled_passkey_stops_before_the_prompt(self):
        got = self.run_tap({**GOOD_REQUEST, "allow_credentials": []})
        self.assertFalse(any(e.startswith("get:") for e in got["events"]))
        self.assertIn("No passkey is enrolled on h1", got["row"])

    def test_need_cwd_with_choices_shows_the_inline_picker(self):
        got = self.run_tap({"ok": False, "text": "no host gave a request", "requests": [
            {"ok": False, "host": "h1", "need_cwd": "ops/x.sh", "choices": ["/a", "/b"]}]},
            hosts=[{"name": "h1", "label": "H1"}, {"name": "h2", "label": "H2"}])
        self.assertFalse(any(e.startswith("get:") for e in got["events"]))
        self.assertFalse(got["dialog"])
        self.assertEqual(got["phase"], "pick")
        self.assertIn("pick the working folder", got["row"])
        self.assertIn("/a|", got["row"])
        self.assertIn("H2", got["row"])

    def test_no_host_shows_the_inline_picker(self):
        got = self.run_tap(GOOD_REQUEST, host="")
        self.assertNotIn("fetch:passkey-multi-request", got["events"])
        self.assertEqual(got["phase"], "pick")
        self.assertIn("Pick the host", got["row"])

    def test_fetch_failure_shows_in_the_row(self):
        got = self.run_tap({"ok": False, "text": "helper down", "requests": []})
        self.assertFalse(any(e.startswith("get:") for e in got["events"]))
        self.assertEqual(got["phase"], "error")
        self.assertIn("helper down", got["row"])

    def test_terminal_bar_shows_the_output_under_the_terminal(self):
        got = self.run_tap(GOOD_REQUEST, origin="term", result={"ok": True, "state": "done", "exit_code": 1,
                                                                 "output_tail": "nope"})
        self.assertEqual(got["controls"], 1)  # only the button in the bar row
        self.assertFalse(got["termHidden"])
        self.assertIn("nope", got["term"])
        self.assertIn("Sending the error to a…", got["term"])

    @staticmethod
    def reports(got):
        return [json.loads(e[7:]) for e in got["events"] if e.startswith("report:")]

    def test_browser_failures_go_to_the_work_item_once(self):
        """#2704: a failure in the browser posts passkey-report once for each attempt."""
        got = self.run_tap({**GOOD_REQUEST, "allow_credentials": []})
        (report,) = self.reports(got)
        self.assertEqual((report["num"], report["command"], report["hosts"]), (7, "sudo systemctl restart foo", ["h1"]))
        self.assertIn("No passkey is enrolled on h1", report["reason"])
        self.assertIn("Sending the error to a…", got["row"])
        # The first cancel gives "Tap to approve" and no note; a second cancel is a failure; a third tap adds none.
        self.assertEqual(self.reports(self.run_tap(GOOD_REQUEST, get="cancel")), [])
        got = self.run_tap(GOOD_REQUEST, get="cancel", retap=True, retapGet="cancel", again=True)
        (report,) = self.reports(got)
        self.assertIn("NotAllowedError", report["reason"])
        # An unknown group (the server did not note it) is reported; refusals that the server noted are not.
        got = self.run_tap(GOOD_REQUEST, approve={"ok": False, "text": "unknown group: ask again"})
        self.assertIn("unknown group", self.reports(got)[0]["reason"])
        got = self.run_tap(GOOD_REQUEST, approve={"ok": False, "noted": True, "text": "h1: bad", "results": [
            {"ok": False, "id": "r1", "host": "h1", "helper_host": "h1", "text": "bad"}]})
        self.assertEqual(self.reports(got), [])
        self.assertIn("Sending the error to a…", got["row"])
        got = self.run_tap({"ok": False, "noted": True, "text": "no host gave a request: h1: down", "requests": []})
        self.assertEqual(self.reports(got), [])
        got = self.run_tap({"ok": False, "text": "no host gave a request: h1: down", "requests": []})
        self.assertEqual(len(self.reports(got)), 1)

    def test_the_row_names_the_agent_that_got_the_error(self):
        """#2709: "Error sent to placeframe" when the state shows the message; again after a reload."""
        failure = {"at": 5, "kind": "passkey", "what": "h1: exit code 1", "tail": "fatal: x", "to": "placeframe@h1", "live": True}
        failed = {"ok": True, "state": "done", "exit_code": 1, "output_tail": "fatal: x"}
        got = self.run_tap(GOOD_REQUEST, result=failed, failure=failure)
        self.assertIn("acted:7", got["events"])
        self.assertIn("h1: exit code 1. Error sent to placeframe.", got["row"])
        got = self.run_tap(GOOD_REQUEST, result=failed, failure={**failure, "to": ""})
        self.assertIn("Sending the error to a…", got["row"])  # not yet
        # The failure of an earlier run is not the answer of this one.
        got = self.run_tap(GOOD_REQUEST, result=failed, failure=failure,
                           item={"num": 7, "agent": "a@m", "failures": {"sudo systemctl restart foo": failure}})
        self.assertIn("Sending the error to a…", got["row"])

    def page_functions(self, expr, **scenario):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        html = page()
        code = html[html.index("  const passkeyDialog = "):html.index("  async function loadPasskeyInfo(")]
        script = ONE_TAP_HARNESS + code + "\nconst text = el => [el.textContent || '', ...(el.children || []).map(text)].join('|');" \
            f"\nconsole.log(JSON.stringify({expr}));"
        out = subprocess.run([node, "-e", script], input=json.dumps(scenario), capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_failure_line_after_a_reload(self):
        failure = {"at": 5, "kind": "terminal", "what": "exit 1", "tail": "boom", "to": "a@m/sub-2", "live": False}
        item = {"num": 7, "agent": "a@m", "failures": {"sudo x": failure}}
        got = self.page_functions("[text(failureLine(7, '`sudo x -- it sets y`', 'todo')), failureLine(7, 'sudo z', 'todo'), "
                                  "failureLine(8, 'sudo x', 'todo')]", item=item)
        self.assertIn("Failed T5: exit 1. Error sent to a/sub-2 (it does not run now).", got[0])
        self.assertIn("boom", got[0])
        self.assertEqual(got[1:], [None, None])

    def test_root_login_warning(self):
        cases = {"cd ~/g/x && git pull --ff-only && sudo sh ops/x.sh": "git pull", "sudo git -C /srv/x fetch origin": "git fetch",
                 "cd /x; git push": "git push", "sudo ssh pf-linux true": "ssh", "ssh h 'sudo reboot'": "ssh",
                 "sudo -u jcl5m1 git pull": "", "sudo systemctl restart ssh": "", "sudo apt-get install ssh": "",
                 "sudo git status": "", "sudo sh ops/git_pull.sh": "", "echo a | sudo tee /etc/ssh/x": ""}
        got = self.page_functions("scenario.texts.map(rootLoginWarning)", texts=list(cases))
        for (command, what), warning in zip(cases.items(), got):
            self.assertEqual(f'"{what}"' in warning if what else warning == "", True, (command, warning))

    def test_page_has_the_inline_flow(self):
        html = page()
        self.assertIn('id="term-passkey"', html)
        self.assertNotIn("passkeyOneTap", html)


ENROLL_EXTRA = r"""
const termFrame = fake('term-frame');
termFrame.getAttribute = () => 'src';
const termBox = fake('terminal-box');
termBox.scrollIntoView = () => {};
const termHost = fake('term-host');
function showTerminal(open) { events.push('terminal:' + open); }
function setTermStatus(kind, text) { events.push('termstatus:' + text); }
function copyBlock(text) { return node('pre', '', text); }
const FP = 'aaaa-bbbb-cccc-dddd';
const INSTALL = 'sudo bash /x/install.sh --enroll ' + FP;
replies['passkey-enroll'] = {ok: true, fingerprint: FP, install: INSTALL, deploy: 'bash deploy.sh <host> ' + FP};
replies['passkey-info'] = {ok: true, keys: [], local: scenario.local};
replies['passkey-enroll-terminal'] = scenario.terminal || {ok: true, host: 'local', install: INSTALL, windows: []};
replies['passkey-multi-request'] = {...scenario.request, command: INSTALL};
navigator.credentials.create = async () => {
  events.push('create');
  const b = new Uint8Array([1, 2]).buffer;
  return {rawId: b, response: {clientDataJSON: b, getPublicKey: () => b, getAuthenticatorData: () => b}};
};
navigator.platform = 'Linux';
window.location = {hostname: 'x.ts.net'};
const origFetch = fetch;
fetch = async (path, init) => {
  if (path === 'passkey-multi-request') events.push('command:' + JSON.parse(init.body).command);
  return origFetch(path, init);
};
"""

ENROLL_RUN = r"""
(async () => {
  await passkeyEnroll();
  const g = id => document.getElementById(id);
  console.log(JSON.stringify({events: events, status: g('passkey-status').textContent,
    open: g('passkey-dialog').open, next: JSON.stringify(g('passkey-next').children.map(c => c.children.map(x => x.textContent)))}));
})();
"""


class PasskeyEnrollConfirmTest(unittest.TestCase):
    """#2696: after a new passkey, root confirms it: an enrolled passkey approves install.sh --enroll FP, or (the
    first passkey) the command runs in the web terminal. The page's code runs in node with a fake DOM."""

    def run_enroll(self, local, terminal=None):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        html = page()
        code = html[html.index("  const passkeyDialog = "):html.index("  function initPasskey(")]
        script = (ONE_TAP_HARNESS.replace("async function fetch(", "let fetch = async function (")
                  + ENROLL_EXTRA + code + ENROLL_RUN)
        out = subprocess.run([node, "-e", script], input=json.dumps(
            {"request": GOOD_REQUEST, "get": "ok", "local": local, "terminal": terminal}),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_enrolled_passkey_approves_the_enroll_command(self):
        got = self.run_enroll({"ok": True, "host": "box", "credentials": [{"fingerprint": "1111-2222-3333-4444"}]})
        ev = got["events"]
        self.assertIn("command:sudo bash /x/install.sh --enroll aaaa-bbbb-cccc-dddd", ev)
        self.assertIn("get:x.ts.net", ev)
        self.assertIn("fetch:passkey-multi-approve", ev)
        self.assertNotIn("fetch:passkey-enroll-terminal", ev)
        self.assertNotIn("dialog", ev)
        self.assertFalse(got["open"])
        self.assertIn("aaaa-bbbb-cccc-dddd", got["status"])
        self.assertIn("Approve with passkey", got["next"])  # the enroll command row with its inline state

    def test_first_passkey_runs_the_command_in_the_terminal(self):
        for local in ({"ok": True, "host": "box", "credentials": []}, {"ok": False, "text": "not running"}):
            got = self.run_enroll(local)
            ev = got["events"]
            self.assertIn("terminal:true", ev)
            self.assertIn("fetch:passkey-enroll-terminal", ev)
            self.assertFalse(any(e.startswith("get:") for e in ev))
            self.assertIn("type your sudo password there", got["status"])
            self.assertIn("aaaa-bbbb-cccc-dddd", got["status"])

    def test_terminal_failure_keeps_the_command_to_copy(self):
        got = self.run_enroll({"ok": False}, terminal={"ok": False, "text": "no empty shell prompt"})
        self.assertIn("no empty shell prompt", got["status"])
        self.assertIn("aaaa-bbbb-cccc-dddd", got["status"])

if __name__ == "__main__":
    unittest.main()
