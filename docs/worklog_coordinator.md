# Worklog coordinator: audit of stalls, and one deterministic owner of assignment

Work item #1115 (user 12-09). Author: placeframe@28palomas-rtx3090/sub-1115. Date: 2026-12-09 (UTC).
Code: discord_agent branch `wl-coordinator-1115` (`harness/wlcoord/`, `tools/wl_audit.py`), placeframe-insta360 branch
`wl-coordinator-1115` (the `[worklog] coordinator` switch). Shadow mode runs now (user timer `wlcoord.timer`).

## Decisions for you

All decided by the user on 2026-12-09: D1-D9 as recommended; D6 with the user's own rule.

| # | Decision | Options | Decided 2026-12-09 |
|---|---|---|---|
| D1 | Where the coordinator runs | (a) its own systemd user timer, each minute, outside `discord-agent.service`; (b) inside the harness duty loop | **(a)** |
| D2 | What keeps a claim alive | (a) progress only: a note, a new check-in line, a commit that names #N, a linked job that changes, a working subagent; never a heartbeat; (b) as now: heartbeats renew the claims of a running agent | **(a)**: prompt at 20/45/90 min (p1/p2/p3), release and re-dispatch at 40/90/180 min |
| D3 | Who assigns intake items (app/web reports, dashboard problems, waste, GitHub) | (a) the coordinator: the scripts only file the item; (b) as now: each script assigns with `--owner` and its own "is yours" message and resends | **(a)**: `[worklog] coordinator = 1` with act mode |
| D4 | WAKE_LIMIT (12 deliveries per agent per hour) | (a) coordinator messages pass it; (b) as now | **(a)** |
| D5 | Agent capacity | (a) one machine cap of 20 busy subagents, shared; the least busy agent first; (b) as now: 1 dispatch in flight per agent | **(a)** |
| D6 | Dormant agents and other projects | (a) dormant agents get dispatches; (b) no dispatch | **User rule**: every agent and subagent whose name starts with "placeframe" (placeframe@, placeframe-worker-*, placeframe-compute, and their /sub-*) takes Placeframe items, also when dormant. A dormant agent's items may go to an active placeframe* agent. Other agents keep their own items and get no new Placeframe work. |
| D7 | Duplicates | (a) same source key, or titles 80% alike in one topic with both unclaimed: drop the newer item with a note on the older one; 60-80%: a note only; (b) a note only | **(a)** |
| D8 | Blocks without a user ask | (a) the coordinator changes them (`wl defer`, `wl depends`, `wl link`, or open again); (b) a note only | **(a)** |
| D9 | When to switch from shadow to act mode | (a) after the shadow logs, after the 12-09 demo, at a time that main picks (one harness restart); (b) at once | **(a)**: after 14:15 PST on 12-09 |

## Summary

- Status 2026-12-17 (step 6, #1811): the code for the other machines is on main. One coordinator on 28palomas covers
  the machines in `COORD_MACHINES`, first in shadow mode, then in act mode. The rollout waits for the harness update.
  See [section 10](#10-step-6-the-other-machines-1811).
- Status 2026-12-17: one week of act mode with no regression. Step 4 (dashboard card) and the agent brief of step 5
  are done. The code removal of step 5 waits for step 6: the other machines still use the old code. See
  [section 9](#9-one-week-check-of-12-17-and-step-5).
- Status 2026-12-10: act mode is live on 28palomas since 04:41 PST. The first 4.4 h: 13 items dispatched and all
  acked in under 30 s, 0 misses, 1 false alarm (fixed). See [section 8](#8-act-mode-check-of-12-10).
- The audit covers 4 days (12-04 23:00 to 12-08 23:00 PST). It counts 15 failure patterns from the worklog
  history, the harness log, the idle-monitor samples and the report and incident logs. The script is
  `tools/wl_audit.py`; it reproduces each number.
- The largest losses: claims kept alive with no progress (808 item-hours on 160 items), items waiting on a
  finished dependency (686 item-hours), report and problem items with no agent for more than 15 min (146 items,
  488 h), duplicates (77 items), and idle agents while ready work waited (194 agent-hours; 73.7 of 96 wall-clock
  hours had at least one).
- Six components decide parts of assignment today, with different clocks and rules. They disagree on when a claim
  is dead, when an agent is idle, and who sends work to whom.
- The new coordinator is one library (`harness/wlcoord/`) and one timer. It owns intake dedupe, dependencies,
  assignment with an ack and retries, progress rules, release and escalation, capacity, and the metrics. It does not
  need an LLM.
- A replay of the coordinator's rules over the same 4 days: it would have dispatched 166 items before the first
  real agent work came, by a median of 17.6 min (92 items more than 15 min earlier).

## 1. Audit

Window: 12-04 23:00 to 12-08 23:00 PST (96 h). Sources: `data/worklog.db` (20 202 events), `data/logs/bot.log*`,
`data/idle/2026-12.jsonl` (5 697 idle-monitor samples), `~/pf_watchdog/report_watch.log`, `incidents.jsonl`,
`attention_tasks.json`, `report_tasks.json`.

Hours are item-hours or agent-hours. Patterns overlap (one parked claim can count in three rows), so do not add the
rows.

| Pattern | Count | Items | Hours lost | Examples |
|---|---|---|---|---|
| Report or problem with no agent work for more than 15 min | 146 | 146 | 488.5 | #596-#619 (27 "new camera" problems on 12-07, first agent work after up to 17 h); #1098 (58 min, see 1.2) |
| Claim kept alive with no progress (heartbeats, or the same check-in line again) | 402 stretches | 160 | 808.6 | #359 (76 h), #485 and #486 (51 h), #492 ("tiles selected; compute runs final proof at home" every 20 min for 22 h) |
| Claim released, claimed again, released again (2 or more harness releases) | 19 | 19 | 51.0 | #1021 (4 releases on 12-08 while its rented VLM job ran), #1094 (3), #551 (11.9 h) |
| Lost dispatch message (left in the inbox by WAKE_LIMIT) | 566 | - | - | 459 to placeframe main, 428 of them on 12-08; #1098 and #1100 "is yours" messages |
| Dispatch passed on at once (wrong agent) | 17 | 17 | - | #518, #494, #483: dispatched to worker-3, which passed ("placeframe-compute owns it") |
| Harness dispatch with no agent activity before release | 0 | 0 | 0 | every harness dispatch got an answer (often a pass) |
| Duplicate items | 80 | 77 | 240.4 | #597-#619 closed as duplicates of #596 (17 h each) |
| Item waiting on a finished or missing dependency | 49 | 38 | 686.1 | #359 blocked on #360-#363, done 12-05 15:02; #521 on #499; #44 on #63 (done 11-18) |
| Blocked with no user action | 21 | 19 | 217.0 | #629 "waits for date" (needs `wl defer`), #551, #776, #638 "waits for run" (need `wl link`) |
| Subagent claim lapsed while its job ran (same subagent back within 60 min) | 110 | 84 | 8.6 (plus the re-claims) | #749, #1046, #518; #1021 and #1094 tonight |
| Linked job did not count as progress (harness release with a `wl link`) | 17 | 11 | (in the row above) | #1021 (pf-fp1021-vlm), #1094 (sub1094-rent3/4.service), #683 |
| Deploy collision (reported in notes) | 4 | 4 | not measured | #56 (blur build failed the same minute as the #697 reconstructor recreate); #1081 added the deploy lock |
| Main checkout behind origin (reported in notes) | 4 | 4 | not measured | #793 ("ACTION for main: one more pull"), #869 |
| Wait loop that never ended (check-ins only say "waits" for more than 2 h) | 25 | 23 | 265.7 | #359 (163 h of "waits for 362 install and 364 board test"), #485, #486, #525 |
| Agent idle while ready work waited in its topics | - | - | 194.5 agent-h | placeframe main 69.2 h; placeframe-compute 64.6 h (longest 12.9 h from 12-06 17:10); worker-3 56.2 h |

Time to the first agent work, per source (items filed in the window):

| Source | Items | Median | 90th percentile | Over 15 min |
|---|---|---|---|---|
| Web report | 59 | 61 min | 488 min | 44 |
| App report | 23 | 12 min | 47 min | 11 |
| Dashboard problem | 82 | 80 min | 834 min | 65 |
| Waste item | 30 | 22 min | 69 min | 25 |

Why idle agents did not get ready work (idle-monitor block reason, agent-hours): WORKLOG_DISPATCH_MAX_PER_AGENT
(1 dispatch in flight per agent) 121.0 h; no reason recorded 58.6 h; an offer to another agent 7.4 h; not idle long
enough in one stretch 6.5 h.

### 1.1 Three examples in full

- **#1098 (web report, p1), 58 min with no agent.** report_watch filed it at 20:58 with `--owner placeframe` and
  sent "is yours". The harness left the message in the inbox: main had used its 12 deliveries of the hour (bot.log
  20:58:22). The claim then lived on two automatic heartbeats (21:23, 21:53). The idle monitor counted main's work on
  other items as progress on this claim. At 21:56 main released it and sub-1098 fixed it in 6 min.
- **#1021 (p1), 4 releases in 4 h while the work ran.** sub-1021 ran a rented VLM job (`wl link` unit
  pf-fp1021-vlm). Subagent claims get no heartbeat, and the 30-min check-in rule does not read linked jobs, so the
  harness released the claim at 18:56, 19:30, 20:15 and 22:26. Each time the subagent claimed it again.
- **#596-#619 (dashboard problems), 27 items, up to 17 h with no agent.** Each new recording of an unknown camera
  made a new incident key (the file path was in the key). attention_watch filed 27 items overnight with no owner. No
  agent of the topic was free (dispatch limit 1 per agent). On 12-07 19:24 one agent closed 26 as duplicates of #596
  and fixed the key.

### 1.2 Who owns which part of the logic today

| Logic | Owner today | Rule |
|---|---|---|
| Claim alive or dead (1) | `worklog_service._check_claims` | release at 30 min with no check-in; a heartbeat renews the claims of a top-level agent while its provider process runs |
| Claim alive or dead (2) | `idlemon` | no progress for 20 min: prompt; 10 min later: release; linked jobs count; the holder's own activity counts when it has one claim |
| Claim alive or dead (3) | `worklog_service._check_stalls` | no progress for 3 h: prompt; 60 min later: release; linked jobs count |
| Agent idle | `coordinator.agent_state` (dispatch) and `idlemon` (prompts, `wl agents`) | dormant after 2 days with no user message (no dispatch) against idle by activity |
| Dispatch | `coordinator.plan` | 1 dispatch in flight per agent; claims the item in the agent's name; retries 3 times with backoff |
| "Start a subagent" prompts | `idlemon` | unclaimed for 5/15/60 min (p1/p2/p3); subagent cap 20 |
| Offers | `worklog_service._offer_work` | 60-min gap per agent |
| Delivery | `worklog_service._side_effects` | WAKE_LIMIT 12 per hour; the rest stays in the inbox, with no signal |
| Report intake | placeframe `ops/report_watch.py` | `--owner` the area agent, "is yours" message, resend after 10 min (3 times), incident |
| Problem intake | placeframe `ops/attention_watch.py` | one item per incident key, no owner |
| Waste intake | placeframe `ops/waste_monitor.py` | one item per `[waste:pattern]` tag, no owner |
| GitHub intake | placeframe `ops/gh_watch.py` | message to placeframe main plus an item with no owner |
| Stale blocks | `idlemon` (#885) and the dashboard To-do (`user_ask`) | blocked 24 h with no ask: message, then open again |
| Dependencies | `Worklog.ready` | `wl depends` only; a missing dependency is ignored; "waits for #N" in a block text is not read |

Where two components disagree:

1. **Three clocks for one claim.** A top-level agent's claim never dies (heartbeats), and a subagent's claim dies at
   30 min even while its linked job runs. The idle monitor and `_check_stalls` read linked jobs; `_check_claims` does
   not. Result: 160 items held with no progress, and 110 lapses of working subagents.
2. **Two meanings of idle.** The dispatcher calls placeframe-compute "dormant" (no user message for 2 days), so it
   gets no dispatch. The idle monitor calls it idle and counts the ready work it could do (64.6 h).
3. **Four assignment paths.** The dispatcher, the idle monitor prompts, the offers and the intake scripts' own
   messages each pick an agent, with their own limits (1 per agent, 20 subagents, a 60-min gap, none). The intake
   scripts also bypass the dispatcher with `--owner`, which looks like a claim to every other rule.
4. **Delivery drops messages that other parts count on.** The dispatcher, report_watch and the idle monitor send
   messages and assume they arrive. WAKE_LIMIT drops them silently (566 times).
5. **Dedupe exists only per source.** report_watch clusters reports, attention_watch groups incidents, waste_monitor
   keys by tag, gh_watch checks titles. Items that agents add have none, and no rule compares two sources.

## 2. Design

### 2.1 Overview

One deterministic coordinator: the library `harness/wlcoord/` and one systemd user timer (`wlcoord.timer`, each
60 s). Each tick:

1. **Snapshot.** Replay the worklog events (0.15 s for 20 000 events) and read the idle monitor's agent view
   (`data/idle/idlemon.json`: agent states, working subagents), the linked-job state (`data/idle/linkjobs.json`) and
   the commits of the last 24 h that name an item (`git log --all` of placeframe-insta360, placeframe and
   discord_agent).
2. **Rules** (`rules.decide`, pure functions, no files, no network). The same code runs the live tick, the replay over
   history and the tests.
3. **Effects.** Shadow mode: write the actions to `data/wlcoord/shadow.jsonl`, next to what the current logic did with
   the same item. Act mode: post them through the local worklog API as `coordinator@<machine>`.
4. **Metrics.** One line per tick in `data/wlcoord/metrics.jsonl` and `data/wlcoord/capacity.json`.

It has no LLM and no model calls. All limits are in `harness/wlcoord/settings.py` (one place, each with an
environment override).

### 2.2 Intake from all sources

Sources: app and web reports (report_watch), dashboard problems (attention_watch), waste (waste_monitor), GitHub
(gh_watch), and agents and the user (`wl add`, the dashboard). In act mode the source scripts only file the item. They
do not pick an owner, send a message or resend (`[worklog] coordinator = 1`). The coordinator sees each new item in
the next tick (at most 60 s) and treats all sources the same way.

Each item gets a **source key** (`rules.source_key`): `report:<report ids>`, `problem:<kind>:<summary without
numbers>` (the attention_watch key), `waste:<pattern>`, `idlemon:<pattern>`, `github:<repo>#<n>`.

### 2.3 Dedupe

- Same source key as an open item: the newer item is a duplicate.
- Title words 80% alike (Jaccard), same topic, both unclaimed: a duplicate. 60-80%: a note on the newer item, no drop.
- Act mode: a note on the older item, and `wl drop` of the newer one with "duplicate of #N". The newer item gets no
  dispatch.

### 2.4 Dependencies and dates

- `after` on an item that does not exist: a note (the dependency is ignored today with no signal).
- A blocked item whose block text names #N, where #N is done, and the text says it waits: open again.
- A block with no ask to the user (the dashboard's `user_ask` rule): a date in the text becomes `wl defer --until`;
  an open #N becomes `wl depends --on`; a wait for a job becomes `wl link`; else open again.
- `wl defer` items become ready at their time and go into the next tick's assignment.

### 2.5 Assignment and dispatch, with an ack and a retry

- Ready items (open, no open dependency, not deferred, not for a person), best first (priority, then number).
- Candidates: the agents of the item's topic that are not stopped, not at their limit, whose CLI runs background
  subagents, and that did not pass on it. D6: an item whose topic path starts with "placeframe" goes only to agents
  whose name starts with "placeframe", also when they are dormant (`COORD_PROJECT_PREFIXES`,
  `COORD_WAKE_DORMANT_PREFIXES`). Other dormant agents get no dispatch.
- Pick the candidate with the fewest busy subagents plus dispatches in flight; on a tie, an active agent before a
  dormant one. A reassign prefers an active agent. One message per agent per tick lists
  up to 4 items: "start one subagent per item". The file-overlap rule stays: an item whose files a claimed item edits
  waits.
- **Ack**: real activity on the item by the agent or its subagent (a claim, a note, a real check-in, done or block),
  or a working subagent on it. Ack window: 10/20/30 min (p1/p2/p3).
- **Retry**: no ack in the window: send again once. No ack again: give it to the next candidate. No candidate left:
  escalate to main once, and hold the item for 6 h (no new dispatch loop).
- A p1 item that a top-level agent holds with no work on it for 10 min (the `--owner` case of #1098) is dispatched to
  that agent as "start a subagent".
- Coordinator messages pass WAKE_LIMIT (D4, a one-line harness change on the branch, with a test).

### 2.6 Progress rules

`rules.progress_at` gives the time of the last progress on a claim, from:

- the claim itself;
- a note, done or block by the owner's agent or subagent;
- a check-in whose line is new and does not say it waits;
- a commit whose subject names `#N` or `work item N`, after the claim: any branch, the HEAD of each worktree and the
  reflogs (`git log --all --reflog`; a commit that a rebase replaced counts at its time), in `COORD_REPOS` and in the
  repositories of all local worktrees;
- a file change in a local worktree of the item (`<root>/<repo>-wt-<N>`, also with a suffix; roots
  `COORD_WORKTREE_ROOTS`, default `~/github`), after the claim: the newest mtime of the files that `git status` shows
  (ignored build output does not count), only for claims of this machine;
- a linked job (`wl link`: unit, job or file): an active job (not ended, not missing, not a stalled watch) is progress
  now, also when it is quiet (a deploy that waits for the deploy lock); an ended job counts at its end;
- a working subagent on the item (the idle monitor's task-file writes). The coordinator keeps the last time it saw
  one (`state.json` `working_seen`), so the clock runs from then and not from the claim when the subagent stops
  writing.

The item-reference pattern (`#N`, `work item N`), the worktree names and the active-job rule are in one module,
`harness/progress.py` (#2328); the idle monitor and the worklog stall check use the same module.

Never progress: an automatic heartbeat, a check-in that only says it waits, the same check-in line again, a message
(`wl send`), the harness's or the coordinator's own events.

### 2.7 Escalation and release

| Priority | Prompt (one per stretch) | Release and dispatch again |
|---|---|---|
| p1 | 20 min | 40 min |
| p2 | 45 min | 90 min |
| p3 | 90 min | 180 min |

- **Warning before a release** (#2313): at the release time the claimant gets one message (`wl send`, kind `warn`):
  "the coordinator releases it in 15 min" (`COORD_WARN_MIN`, 0 = release at once). New progress in that time starts a
  new clock; with no progress the release follows `COORD_WARN_MIN` after the warning.

- **Parked claim**: check-ins only say it waits for 60 min: one message, "use `wl depends`, `wl defer` or
  `wl link`, or release it". A parked claim hides the item and holds a slot.
- **Release loop**: the second release of one item in 24 h also escalates to main with the evidence, once per 6 h.
- **Orphan**: a ready item with no candidate agent (no agent of its topic, all passed, all dormant or stopped)
  shows on the dashboard and escalates at most once per 24 h (`COORD_ORPHAN_REPEAT_MIN`). When every agent of its
  topic here passed, but an agent of its topic on another machine did not pass, it is that machine's item (no orphan
  here).
- An escalation of an item goes only to an agent whose topics take the item and that did not pass on it (#2093,
  user 12-24: "Placeframe should not be handling autopilot requests"): placeframe main (`COORD_ESCALATE_TO`) when
  its topics take the item, else an agent of the topic on this machine (a running one first), else one on another
  machine. With no such agent, no message is sent: the item shows on the dashboard only.

### 2.8 Agent capacity and scaling

- The machine cap is 20 busy subagents (user 12-07), shared by all agents on the machine (`COORD_SUBAGENT_CAP`).
  A subagent is busy when the idle monitor says it works, or when it had real worklog activity in the last 30 min.
- Per agent: busy, in flight, **target** = busy + in flight + ready items in its topics that no other agent took
  (at most 20), and a **signal**: "up" (target over busy: the dispatch message asks for more subagents), "down" (no
  ready work: start no new subagents; subagents end when their item is done), "hold".
- `data/wlcoord/capacity.json` holds the per-agent view each tick; the dashboard reads it (migration step 4).
- There is no per-agent limit of 1 dispatch (today's main cause of idle agents). Back-pressure is the machine cap.

### 2.9 Metrics on the dashboard

Each tick (`metrics.jsonl`): open, claimed, blocked, ready, ready and unassigned, oldest ready item (min), dispatches
not acked, busy subagents, agents idle with ready work, **stall hours** (the time over the prompt limit, summed over all
claims), **time to first agent** (median of the last 24 h), **ack time** (median of the last 50 acks).
The dashboard gets one card with the open-count trend (24 h and 7 days), time to first agent, idle agents with ready
work, and stall hours, plus a table of the agents' capacity (migration step 4).

### 2.10 What it replaces

| Existing logic | After the migration |
|---|---|
| `worklog_service._check_claims`: heartbeat, check-in reminder, 30-min release | off; one progress clock (2.7). The heartbeat stays only as a "process alive" signal for the dashboard |
| `worklog_service._check_stalls` (3 h + 60 min) | off (2.7) |
| `worklog_service._dispatch_work`, `_offer_work`, `coordinator.plan` | off; `coordinator.py` keeps agent state and the model fallback |
| `idlemon` actions 1 (claim idle), 2 ("start a subagent"), 5 (stale blocks) | off; idlemon keeps measuring (`idlemon.json` is the coordinator's agent input) and actions 3 and 4 |
| `idlewatch` offer-gap reset | removed |
| report_watch `--owner`, "is yours", resends, report-dispatch incident | off with `[worklog] coordinator = 1` |
| gh_watch message to main | off with `[worklog] coordinator = 1` (the item stays) |
| attention_watch, waste_monitor | no change (they file items with no owner already) |
| WAKE_LIMIT for coordinator messages | passed |

### 2.11 Limits of this design

- The coordinator sees agents only on the machine whose idle monitor it reads (28palomas). Other machines' agents
  stay with today's logic until their idle monitors publish the same file (a later step). Step 6 (#1811, section 10):
  the bots of the covered machines post their agent view as an "agents" worklog event.
- It cannot start a subagent itself. It asks the agent's main session, and checks the ack. An agent that does not
  answer is the retry and escalation path, not a silent stall.
- The replay has no linked-job, commit or task-file data for the past, so its release count is an upper bound.
  `replay --sources` adds commits (commit times), worktree file changes (today's mtimes) and linked jobs (link event
  to the end in `linkjobs.json`; a job run again under the same name shows only its last run). Working subagents of
  the past stay unknown.

## 3. Build and shadow mode

Done on the branches (not merged; the harness was not restarted):

- `harness/wlcoord/`: `settings.py`, `snapshot.py` (the event feed, agent views, linked jobs, commits), `rules.py`
  (all decisions and metrics), `run.py` (`tick`, `replay`, `compare`). 19 tests in `tests/test_wlcoord.py` and
  `tests/test_worklog_service.py` (WAKE_LIMIT bypass).
- `tools/wl_audit.py`: the audit of section 1.
- `tools/systemd/wlcoord.service` and `wlcoord.timer`. Installed now as a user timer in shadow mode, from the branch
  worktree (drop-in `shadow-branch.conf`). It reads the worklog database read-only and posts nothing.
- placeframe-insta360: `[worklog] coordinator = 0` in `config/placeframe.toml`; report_watch and gh_watch file only
  when it is 1 (test added). Default 0: no change.

Commands:

    .venv/bin/python -m harness.wlcoord tick --mode shadow   # one tick (the timer runs this)
    .venv/bin/python -m harness.wlcoord compare --hours 24   # shadow actions next to what the current logic did
    .venv/bin/python -m harness.wlcoord replay --days 4      # the rules over the history
    python3 tools/wl_audit.py --days 4                       # the audit

Replay over the audit window (a tick each 5 min, agents from the idle samples; no effects):

| Action | Count |
|---|---|
| Dispatches (items) | 274 (236) |
| Items dispatched before their first real agent work | 166; median 17.6 min earlier; 92 more than 15 min earlier |
| Prompts on claims with no progress | 254 |
| Releases (upper bound, see 2.11) | 133 |
| Parked claims | 46 |
| Blocks on finished work opened again | 41 |
| Blocks with no user ask | 22 |
| Duplicates dropped / flagged | 33 / 15 |
| Orphans / escalations | 17 / 13 |

## 4. Migration steps

1. **Shadow (running since 12-08 22:55 PST).** The timer logs each tick. Before the switch:
   `.venv/bin/python -m harness.wlcoord compare --hours 12` in the branch worktree.
2. **Switch to act mode: one harness restart, after 14:15 PST on 12-09 (main runs it).** The branch
   `wl-coordinator-1115` already holds origin/main (add26ad) and the #1114 branch `p1-report-dispatch-1114` (merged,
   conflict resolved: coordinator messages and p1 messages both pass WAKE_LIMIT), so one merge and one restart
   cover both. Steps:

   ```
   # a. harness code (discord_agent)
   cd ~/github/jcl5m1/discord_agent
   git pull --ff-only
   git merge --no-ff origin/wl-coordinator-1115 -m "Merge wl-coordinator-1115 (#1115, #1114)"
   .venv/bin/python -m unittest tests.test_wlcoord tests.test_coordinator tests.test_idlemon   # ~5 s
   git push
   # b. act-mode settings: append to ~/github/jcl5m1/discord_agent/.env (the harness reads it at start)
   cat >> .env <<'X'
   # #1115 act mode: the worklog coordinator owns dispatch, claim progress, release and blocks
   WORKLOG_DISPATCH=0
   WORKLOG_OFFERS=0
   WORKLOG_CLAIM_CLOCK=0
   WORKLOG_STALL_HOURS=0
   IDLEMON_CLAIM_IDLE_MIN=0
   IDLEMON_P1_UNCLAIMED_MIN=0
   IDLEMON_P2_UNCLAIMED_MIN=0
   IDLEMON_P3_UNCLAIMED_MIN=0
   WORKLOG_BLOCK_DRY=1
   X
   # c. the coordinator unit: run from the harness checkout, in act mode
   rm ~/.config/systemd/user/wlcoord.service.d/shadow-branch.conf
   mkdir -p ~/.config/systemd/user/wlcoord.service.d
   printf '[Service]\nEnvironment=COORD_MODE=act\nEnvironment=COORD_ACT=1\n' \
     > ~/.config/systemd/user/wlcoord.service.d/act.conf
   rm -f ~/github/jcl5m1/discord_agent/data/wlcoord/state.json   # shadow memory: no resends of shadow dispatches
   systemctl --user daemon-reload
   # d. intake scripts (placeframe-insta360): merge the switch and turn it on
   cd ~/github/placeframe-insta360
   git pull --ff-only
   git merge --no-ff origin/wl-coordinator-1115 -m "Merge wl-coordinator-1115 (#1115)"
   sed -i 's/^coordinator = 0 /coordinator = 1 /' config/placeframe.toml
   .venv/bin/python -m unittest tests.test_report_watch tests.test_pf_config_central
   git commit -qam "#1115 [worklog] coordinator = 1: the worklog coordinator assigns intake items" && git push
   # e. the one restart (main picks the minute; this is the `wl update` of #1115 and #1005)
   wl update
   # f. after the restart: watch the first ticks
   journalctl --user -u wlcoord.service -n 40 --no-pager
   tail -5 ~/github/jcl5m1/discord_agent/data/wlcoord/shadow.jsonl
   ```

   The restart must also reach arcade-rtx5070: it did not answer the 12-08 update and runs old code. Check
   `wl update --status`; until it runs the new rule, its bot can again release claims from an old view (section 6).
   Roll back: `rm ~/.config/systemd/user/wlcoord.service.d/act.conf`, `systemctl --user daemon-reload` (the
   coordinator is back in shadow mode), delete the 9 lines in `.env`, set `coordinator = 0`, restart the harness.
   The gdoc registry key of this Doc is the worktree path: after the merge, move the entry to
   `~/github/jcl5m1/discord_agent/docs/worklog_coordinator.md` so that a new publish updates this Doc.
3. **Watch for 24 h**: `compare`, `metrics.jsonl` (ready and unassigned, ack time, stall hours), false releases.
4. **Dashboard card** for the metrics and the capacity table (2.9). Done 12-17 (#1321): one line under the status
   counts (section 9). The capacity table is not in it yet.
5. **Remove** the replaced code (2.10) after a week with no regression, and update the agent brief (claims live on
   progress; `wl link` long jobs; a block is for the user only). Brief: done 12-17 (BRIEF_VERSION 31). Removal: waits
   for step 6 (section 9).
6. **Other machines**: each machine's idle monitor publishes its agent file; the coordinator reads them all, and one
   lease (`wlcoord`) keeps one coordinator active. Code done 12-17 (#1811, section 10). Rollout: shadow, then act per
   machine (10.4).

## 5. Cleanup done on 12-09 (no restart)

The live worklog on 12-09 07:30 UTC had no missing dependencies and no duplicates (title likeness 45% or more, or
the same source key). Most of the audit's dependency and block cases had been closed or answered since 12-08. Six
blocked items had no user action; each went back to open with a note, and a dependency or a `wl defer` keeps it out
of the ready pool:

| Item | Before | After |
|---|---|---|
| #26 | blocked: waits for a large map | open, depends on #492 |
| #31 | blocked: waits for user data, revisit later | open, deferred to 2027-01-14 |
| #44 | blocked: waits for a large venue map | open, depends on #492 |
| #82 | blocked: waits for #80 (done) | open for its human owner |
| #279 | blocked: tabled by the user | open, deferred to 2027-01-14 |
| #1005 | blocked: waits for the harness restart | open, deferred to 2026-12-09 22:15 UTC |

The demo items (#1117, #1119, #1121, #1124, #1125, #1127) were not touched.

## 6. Bug of 12-09: a release reopened done items

At 02:37-02:39 PST on 12-09, harness@arcade-rtx5070 released 16 claims ("no check-in from .../sub-N for 30 min"). 13
of the items were done (#636, #830, #871, #883, #909, #924, #965, #1006, #1007, #1052, #1061, #1067, #1073) and one
was blocked (#971); all became open.

Cause:

1. The arcade bot's last event before was on 12-07 20:27; it re-registered its agent at 02:36:42 on 12-09. The
   machine slept, and its process kept a 30-hour-old view. Its duty loop ran 60 s after the wake, before the
   resync had read the missed events. In that old view the subagents' claims of 12-08 had no check-in for 30 h. The
   claims named subagents that no bot runs, so any bot may release them after 60 min (`_orphans`). The release text
   names sub-636, whose claim had been replaced by sub-636b 16 h before: the view was stale.
2. The worklog rule accepted a release of a done item and set it open. Each bot applies the events in the same
   order, so the stale bot's releases reopened the items on every machine.

The "done" itself was correct: done keeps the owner name for the record, but a done item is not a claim
(`owned_by` and `lapsed` read only claimed items). The stale claim existed only in the old view.

Fix (discord_agent 8509820, on this branch):

- A release of a done or dropped item is refused (events from 2026-12-09 16:00 UTC on; older events replay with the
  old rule, so the history does not change). Only `wl reopen` reopens. The coordinator's act-mode releases use the
  same rule.
- Each harness release (claim clock, stall check, idle monitor) names the claim it releases: the owner and the status
  that the bot sees. When the item has another owner or status, every bot refuses the release as stale.
- The duty loop detects a sleep (a gap of more than 5 min between its 60-s turns) and resyncs before any duty. No
  release while a resync runs.
- Tests: `tests/test_worklog.py` ReleaseDoneTests (4), `tests/test_worklog_service.py`
  test_no_release_while_the_view_is_stale.

State repair: the agents and main closed #830, #871, #909, #924, #965, #1006, #1007, #1052, #1061, #1067 again;
sub-1115 closed #883 and #1073 again; #971 is blocked again; #636 stays open and deferred to 12-15 (main).

## 7. Shadow review of 12-09 and the fixes before act mode

Reviewer: placeframe@28palomas-rtx3090/sub-1115b. Data: `data/wlcoord/shadow.jsonl` from 12-08 22:55 to 12-09 15:25
PST (3 328 lines), with the worklog events of the same items. Command: `python -m harness.wlcoord compare --hours 2`.

In shadow mode no agent gets the messages, so a "no ack" resend or reassign is expected when nobody else worked on the
item. The list below has only the faults where the rules were wrong against what the agents did.

| # | Fault | Examples | Fix |
|---|---|---|---|
| F1 | A dispatch stayed in flight after the item left the pool. The resend and the reassign went out for a deferred item. | #1238: harness-2 deferred it to 14:45 at 13:40; resend 13:45, reassign 14:05 | `follow_up` drops the dispatch when the open item is deferred, waits for open work, or is for a person |
| F2 | When a deferral ended, the item went to the least busy agent, not to the agent that did the work. That makes a duplicate. | #1053 (sub-1053 of main resumed 14:35; shadow sent it to worker-3 at 14:20); #1115 (to harness-2, which passed); #1005 | Affinity: the agent whose subagent last worked on the item (72 h, `COORD_AFFINITY_H`) gets it first, also outside its topics. Not after a pass; a Placeframe item only to a placeframe* agent |
| F3 | A new item that an agent filed for its own subagent went to another agent in the next tick. | #1244: shadow dispatch to worker-3 12 s before main's sub-1244 claimed it | Items with no source key wait 3 min (`COORD_NEW_GRACE_MIN`). Report, problem and waste items have no wait |
| F4 | The p1 rule (an agent holds a p1 item with no work) sent the holder a new dispatch each 21 min, also when the holder had started it (its own "sub-1133 started" check-in, a linked job). The reassign did not free the claim, and the old claim counted as "another agent took it". | #1130-#1142, #1195-#1200, #1203 (3-4 dispatches each to worker-3) | The p1 dispatch goes only when the claim had no work at all, and once per claim. A claim older than the dispatch is not an ack. A reassign away from the holder first releases its claim |
| F5 | After an ack with no claim yet (a note), the next tick can dispatch the item again. Found in the code while F4 was fixed. | - | No new dispatch for one ack window after an ack |
| F6 | One "orphan" line each tick for each item with no agent: 2 944 of 3 328 lines. No message (an orphan posts nothing), only log noise. | #1122, #1123, #1175 | The orphan line comes only with its escalation (once per 6 h) |
| F7 | Found while act mode was prepared: the `.env` switches act only on 28palomas. The bots of the other machines still release a subagent claim with no check-in for 60 min (`worklog_service._orphans`), with no view of linked jobs or commits. That is the 30-min clock again, and the section 6 path | the 12-09 02:37 releases by arcade-rtx5070 | A bot releases a subagent claim only when it runs the subagent's parent agent (or the parent is unknown). On 28palomas the coordinator decides |

Correct in the shadow log: the duplicates (#1148-#1156 and #1205-#1211, same source key as #1147 and #1202), the
releases of claims with no progress (#1195-#1200, 40 min), the escalations of items with no agent of their topic
(#1122, #1123, #1175: they have no topic), and the release loop of #1028.

Not fixed (a limit): #1245 is a duplicate of #1184 with different words (title likeness under 60 %). The dedupe
cannot see it.

Replay over the last 24 h (a tick each 60 s, no follow-ups): dispatches 189 before the fixes, 161 after.
Tests: `tests/test_wlcoord.py` ShadowReviewTests (8 new; 28 in all); `tests/test_worklog_service.py`
test_subagent_claim_of_another_bots_agent_is_not_released_here.

## 8. Act mode check of 12-10

Reviewer: placeframe@28palomas-rtx3090/sub-1115. Window: 12-10 04:41 to 09:05 PST (4 h 24 min), the first hours in
act mode. Data: `data/wlcoord/switch.log`, `shadow.jsonl` (act lines), `metrics.jsonl`, the worklog events, and
`data/logs/bot.log` since the restart at 04:40.

### 8.1 Result

Act mode is live and correct. The coordinator (`coordinator@28palomas-rtx3090`) is the only part that dispatches on
28palomas. No item got two dispatches, and no agent got a double message from an old watcher.

- The switch ran at 04:41 (`switch.log` ends in `done` and `publish`): `act.conf` written, shadow `state.json`
  deleted, placeframe-insta360 `coordinator = 1` pushed (b19019f). The harness restarted at 04:40 with the 9 `.env`
  lines.

| Action | Count | Result |
|---|---|---|
| Dispatch messages | 11 (13 items: #1122+#1123 and #1308+#1309 in one message each) | All 13 acked: the claim came 3 to 25 s after the message. 0 resends, 0 reassigns |
| Intake items (dashboard problems #1311 #1312, waste #1310) | 3 | Dispatched 1 to 3 s after the add, with no `--owner` and no "is yours" message |
| Agent-filed items (#1308 #1309 #1313 #1315 #1316 #1317) | 6 | Dispatched 3 to 4 min after the add (the 3-min grace of F3), then claimed at once |
| Deferral end (#1115) and dependency end (#26 after #1301) | 2 | Dispatched to the agent that did the work before (affinity, F2) |
| Escalations "no agent takes its topic" | 3 (#1122, #1123, #1175) | #1122 and #1123 correct: no topic. Main set the topic, the next tick dispatched them, both done by 05:01. #1175 was a false alarm (8.2) |
| Prompts on claims with no progress (nudge) | 1 (#1316, 46 min after its last real check-in) | Correct by the p2 rule (45 min). The item was done 47 s later |
| Releases, parks, block changes, duplicate drops | 0 | No claim reached its release time. No duplicates were filed |

- Misses: 0. Each ready item in this machine's topics was dispatched in the next tick, or after the 3-min grace.
  `stall_hours` stayed at 0.00 to 0.01. `ack_median_min` is 1.0.
- False alarms: 1 (#1175, 8.2). The 1 nudge was correct.

### 8.2 Defect found and fixed: an item of another machine was an orphan

#1175 is a simlauncher item. Its agent `simlauncher@arcade-rtx5070` runs on another machine. The coordinator sees only
the agents of 28palomas, so it called #1175 an orphan and escalated it to main at 04:42. Main passed it. The
escalation repeats each 6 h, and the item stayed in the metrics: `ready_unassigned` was 1 and `oldest_ready_min`
was 1 815 min (30 h) all morning, from this one item.

Fix (discord_agent, branch `coord-remote-1115`): the snapshot also reads the agents that registered on other
machines and were seen in the last 14 days (`COORD_REMOTE_SEEN_H`). An item that only such an agent takes is not
dispatched here, not an orphan, and not in `ready_unassigned` or `oldest_ready_min`. The new metric
`ready_elsewhere` counts it. When no agent anywhere takes the topic, it escalates as before. A test covers both
cases. A shadow tick on the live data gives `ready_elsewhere` 1, `ready_unassigned` 0.

The coordinator runs from its own timer, not in the harness process, so the fix is live at the next tick after the
merge. It needs no harness restart.

### 8.3 Old watchers: off and still on

Off on 28palomas (the `.env` switches; checked in the worklog events and `bot.log` since 04:40: no event or message
from them):

- `worklog_service`: `_dispatch_work`, `_offer_work`, the 30-min claim clock and its check-in reminder, `_check_stalls`.
- `idlemon` action 1 (claims with no progress) and action 2 ("start a subagent"). Action 5 (stale blocks) runs dry: it
  only logs.
- `report_watch` and `gh_watch` assignment (`[worklog] coordinator = 1`): they file the item only.

Still on, by the design (2.10); they do not dispatch:

- `idlemon` action 4 (linked jobs): 2 "stalled" notes (#1298, #1301 at 05:10) and about 20 "linked job ended"
  messages to placeframe-worker-3 (its #1301 and #1315 units). Action 3 (pending update, held mail) had nothing to do.
- `idlewatch` 30-min report: log only. At 08:11 it wrote "#1316 no real check-in for 59 min (lapsed)" in the log; it
  was 46 min. It sends nothing, so it is only a wrong log line.
- `pf-attention-watch`, `pf-waste-monitor`, `pf-gh-watch`, `pf-report-watch` timers: they file items with no owner.
- The restart message about cut-off subagent claims, and the wake message after a harness update.

Other machines:

- acerhelios300 and gx10-645d run df2605e without the act `.env` lines. Their old dispatch logic is on for their own
  agents only. They posted no worklog event in the window.
- arcade-rtx5070 still runs code from before 153e515 (its update was dropped on 12-09 00:01 by the 60-min drain
  limit). Until it updates, its bot can release 28palomas subagent claims after 60 min with no check-in (F7). It
  posted no event in the window (last seen 01:08). Its update stays queued for a quiet time; it must not be forced
  (simlauncher turns).

### 8.4 Still open (not part of #1115)

- Remove the replaced code (2.10, step 5) after one week with no regression: earliest 2026-12-16. Waits for step 6
  (section 9).
- Dashboard card for the metrics (step 4): done 12-17 (section 9).
- The other machines' agents (step 6, 2.11).

## 9. One-week check of 12-17, and step 5

Work item #1321. Author: harness-2@28palomas-rtx3090/sub-15. Date: 2026-12-17 (PST).

### 9.1 Result

- No regression in the week of act mode (12-10 04:41 to 12-17 04:41 PST). There is no open coordinator bug item. The
  two fixes of 12-11 (#1371, #1463) hold.
- `metrics.jsonl` on 12-17 16:00 PST: `ready_unassigned` 0, `stall_hours` 0.0 (24-h max 0.01), time to first agent
  0.4 min, ack 1.0 min, open items 24 (26 a day ago, 25 seven days ago).
- Idle agents with ready work: almost all spells last 1 min (a dispatch and its ack in the next tick). The longer ones
  (21 to 52 min: 12-13 23:55, 12-15 21:31 and 23:00, 12-16 04:40, 05:14 and 10:20) had the items dispatched and
  waiting for the agent's ack (1 to 10 not acked). On 12-15 21:31 the machine had 17 busy subagents (cap 20) and 17
  ready items for a while. The resend rule covers this; no item was lost.
- Step 4 and the brief of step 5 are done (9.2, 9.3). The code removal of step 5 is **not** done (9.4).

### 9.2 Dashboard card (step 4)

`harness/worklog_dashboard.py`: the state has a `coordinator` key (`coordinator_metrics`), and the page shows one line
under the status counts: last tick (red with "not running" after 5 min with no tick), open items now, 24 h ago and
7 days ago, ready items with no agent, idle agents with ready work (now, and minutes in 24 h), stall hours (now and
24-h max), time to first agent, ack time, busy subagents. It reads only the last 6 MB of the file (about 7 days), once
per file change. With no file there is no line. The capacity table of 2.9 is not in it.

### 9.3 Agent brief (step 5)

`harness/bot.py`, BRIEF_VERSION 31: a claim lives on progress (a real check-in, a note, a commit that names the item,
a linked job that changes); a running process, a heartbeat or a "waits" check-in is not progress; one prompt, then
release at 40/90/180 min (p1/p2/p3). Idle agents get the coordinator's message and start one subagent per item; the
claim is the ack. The brief also names the old rule (30 min with no check-in) for machines with no coordinator.

### 9.4 Why the code removal waits

The coordinator only dispatches and releases for the agents of 28palomas (2.11; `ready_elsewhere` items it leaves to
their machine). The other machines still run the old code for their own agents. In the worklog events since the
switch: `harness@acerhelios300` dispatched to scara (5) and released scara subagent claims (3);
`harness@arcade-rtx5070` dispatched to autopilot and simlauncher (8) and released their claims (10), the last on
12-13. Removing `_dispatch_work`, `_offer_work`, `_check_claims`, `_check_stalls` and idlemon actions 1, 2 and 5
would stop all dispatch and all release of dead claims on those machines.

Options:

1. **Do step 6 first** (recommended): the coordinator reads every machine's idle-monitor file and one lease keeps one
   coordinator active; then set the act `.env` lines on every machine, and then remove the code.
2. Remove the code now: the agents of acerhelios300, arcade-rtx5070 and gx10-645d get no dispatch and no claim
   release; their items wait for a person.
3. Remove only what is off everywhere. Nothing in the list is off everywhere today.

## 10. Step 6: the other machines (#1811)

Work item #1811. Author: harness-2@28palomas-rtx3090/sub-16. Date: 2026-12-17 (PST).

### 10.1 Decision: one central coordinator

One coordinator on 28palomas covers all machines, as step 6 says. Not one coordinator per machine. Reasons:

- The worklog is shared. A dispatch is a `wl send`, and a release is a worklog event. The bot of the agent's machine
  delivers the message. So the coordinator can reach every agent from one machine.
- One coordinator has one memory (`state.json`): no double dispatch between two coordinators, one ack clock, one
  machine-wide view for dedupe and escalation.
- The coordinator already applied its claim clock to all claims since 12-10. It only lacked the other machines'
  agents (state, busy subagents) and their progress facts (linked jobs, working subagents).

### 10.2 How it works

- **Lease.** In act mode the coordinator holds the worklog lease `wlcoord` (TTL 30 min, renewed when 20 min are
  left: about 6 events per hour). Its text names the covered machines: `act on 28palomas-rtx3090,acerhelios300;
  shadow on gx10-645d`. A second coordinator that finds the lease of another one posts nothing (`passive` rows).
- **Agent view.** The bot of each machine that the lease names (not the coordinator's own machine) posts an
  `agents` event from its idle monitor: per agent the state (stopped, limit, login, dormant, else idle), no background
  subagents, the working subagents; the items of working subagents; the last progress of each linked job; `hold`
  while a harness update waits. At most one event per 3 min, and one each 10 min with no change
  (`WORKLOG_AGENTS_MIN_S`, `WORKLOG_AGENTS_EVERY_S`). A bot with older code refuses the event (unknown op).
- **Coordinator input.** `run.live_snapshot` adds the agents of each covered machine with a view newer than 20 min
  (`COORD_REMOTE_FRESH_MIN`), and merges their linked jobs and working items into the progress facts. The subagent cap
  (20) is now per machine.
- **Stand-down.** On a machine that the live lease covers in act mode, `WorklogService.coordinated()` is true. Then
  `_dispatch_work`, `_offer_work`, `_check_claims` (heartbeat, reminder, 30-min release), `_check_stalls` and idle
  monitor actions 1, 2 and 5 do not run. This needs no `.env` change on that machine. When the lease ends (the
  coordinator stopped for 30 min), the old code runs again by itself.
- **Shadow per machine.** For a machine in shadow mode, the coordinator writes its actions for that machine's agents
  to `shadow.jsonl` with `"mode":"shadow"` and posts nothing for them. The machine's own bot still dispatches and
  releases.

### 10.3 Claim clock per machine (matches the agent brief)

| Owner's machine | Who releases a claim with no progress | When |
|---|---|---|
| 28palomas, or a machine in act mode | the coordinator | p1 40 min, p2 90, p3 180 (prompt at 20/45/90) |
| A machine in shadow mode | its own bot (the coordinator logs what it would do) | 30 min with no check-in |
| A machine that is not covered, online | its own bot (the coordinator does nothing) | 30 min with no check-in |
| Any machine with no worklog event for 2 h (offline) | the coordinator (the machine's bot runs no clock) | p1 40 / p2 90 / p3 180 |

This matches the brief of BRIEF_VERSION 31 ("p1 after 40 min, p2 after 90, p3 after 180; on a machine with no worklog
coordinator, after 30 min with no check-in"). The brief did not change. Before #1811 the coordinator also released
the claims of acerhelios300 and arcade-rtx5070 while their bots ran the 30-min clock (two clocks on one claim).

Offline machines: a covered machine with no fresh view gets no dispatch. Its items count as `ready_elsewhere`, not as
orphans, and do not escalate. A covered machine that is online (its workers post events) but posts no view for 15 min
(old code) escalates to main once per 6 h. `metrics.jsonl` has `machines` (mode and view, no view or offline) and
`passive`.

### 10.4 Rollout

All steps run on 28palomas, except the harness update (all machines). No `.env` change on the other machines.

1. Harness update (`wl update`) on 28palomas, acerhelios300 and gx10-645d. arcade-rtx5070 is offline since 12-13; it
   gets the update when it is back.
2. Shadow: add a drop-in to `wlcoord.service` and reload:
   `printf '[Service]\nEnvironment=COORD_MACHINES=acerhelios300=shadow,gx10-645d=shadow\n' >
   ~/.config/systemd/user/wlcoord.service.d/machines.conf; systemctl --user daemon-reload`.
   The next tick renews the lease with the new text. Check after a few minutes: `metrics.jsonl` `machines` shows
   `view` for both; `grep '"mode":"shadow"' data/wlcoord/shadow.jsonl`.
3. After 24 h of shadow: compare the shadow rows with what the bots did (`python -m harness.wlcoord compare --hours
   24`). Then set `=act` per machine in `machines.conf` and reload. The bots of those machines log "the worklog
   coordinator covers this machine" and stand down.
4. arcade-rtx5070: after its update, add `arcade-rtx5070=shadow`, then `=act`.
5. When all machines are in act mode for one week: #1321 removes the old code.

Roll back: remove `machines.conf` and reload. The next lease renewal names only 28palomas; the other bots run their
old code again. A stopped coordinator also gives the machines back after 30 min (the lease TTL).

### 10.5 Tests

`tests/test_wlcoord.py` MachinesTests (9): dispatch to an agent on another machine and no second dispatch; a shadow
machine is logged only; an uncovered machine is left to its bot; an offline machine gets no dispatch and no
escalation; an online machine with no view escalates once; the claim clock per machine (with a linked job on the
other machine as progress); the subagent cap per machine; the act tick takes the lease, posts, and stays passive when
another coordinator holds the lease. `tests/test_worklog_service.py`: the lease covers another machine (the view is
posted and rate-limited; dispatch, offers and the claim clock stand down and come back when the lease ends); an
`agents` event only from the bot of its machine. `tests/test_idlemon.py` CoordinatedTests (3): stand-down of actions
1 and 2 and the view; the old logic without a coordinator; the view's content and size.


## 11. Claims released while the subagents worked (#2313, 12-27)

On 12-27 the coordinator released five claims for "no progress" (#2302, #2304 at 02:08, #2272 at 03:04, #2280 at 03:08,
#2307 at 03:25 PST), 94-142 min after the claim, and dispatched the items again. All five subagents worked: each had
commits that name the item, and #2302, #2304, #2272 wrote notes soon after.

Causes:

1. The commit rule read only `#N`. The agents write `(work item N)` in the subject (a subject must not start with
   `#`). `placeframe-nav-app` and `placeframe-insta360` were not in `COORD_REPOS`; a rebased commit was lost.
2. A working subagent was progress only while the idle monitor showed it. No release came at 40 or 90 min, and no
   nudge came before the release: the subagent showed as working at each tick, then it stopped writing (it waited
   for a deploy). Then the age went from 0 to the age of the claim in one tick, and the release came at once.
3. A local linked job counted at its last change, not as active. A deploy that waits for the deploy lock writes
   nothing (12-27: about 20 deploys in the queue), so it did not stop a release. The views of other machines already
   used `linkjobs.claim_progress`.

Fix (rules, no LLM, in the one coordinator): section 2.6 (commits `#N` or `work item N` with `--reflog` in all
repositories with a local worktree; worktree file changes; an active linked job is progress now; the last working
time is kept) and section 2.7 (one warning, then 15 min).

Shadow run over 12-26 20:00 to 12-27 03:35 (`replay --sources`, step 60 s; counts from 12-27 00:00). The working
subagents of the five items come from the live record: a release long after the release time means that the
subagent showed as working at each tick before it.

| 12-27 00:00-03:35 | Live (old rules) | Shadow: new rules | New rules, `COORD_WARN_MIN=0` | New rules, no working data |
|---|---|---|---|---|
| Releases of the five items at the live times | 5 | 0 | 0 | 0 |
| All releases for no progress | 5 | 4 | 6 | 7 |
| Warnings | - | 6 | - | 9 |
| Warnings followed by progress (claim kept) | - | 3 (#2267, #2303, #2293) | - | 3 |

- The shadow releases (#2242, #2287, #2293, #2304) are claims with only "waits" check-ins and no source that the
  replay can see for 55-106 min. Live, their subagents showed as working (the idle monitor at 03:34 shows sub-2242
  and sub-2304 as working; #2287 and #2293 were done at 03:01 and 02:59), so the live coordinator did not release
  them. The replay cannot see past working subagents: its release count is an upper bound.
- With no working data, the new rules release 4 of the five items, each 15 min after a warning. This shows that a
  claim with no progress source is still released.
- No claim on 12-27 was really idle: all five live releases were wrong.

Tests: `tests/test_wlcoord.py` WorktreeProgressTests (10).

Refactor (#2328): the progress definition was in three places (the coordinator snapshot, `linkjobs.claim_progress`
for the idle monitor and the agent views, and the worklog stall check with `linkjobs.progress`), each with its own
item-reference pattern and linked-job rule. Now one module, `harness/progress.py`: `item_refs` (`#N` or `work item
N`, also for the block reasons of section 2.4), `worktree_item`, `job_active` / `job_time` / `claim_progress` /
`load_job_progress`, and the link history (`Worklog.link_history`, `linked_at`, `wl links`). The replay `--sources`
uses `job_active` too. One rule change for the idle monitor and the stall check: a quiet (stalled) unit or job is
active, as in the coordinator since #2313; a stalled watch is not active anywhere. Shadow replay 12-27 00:00-04:52
(`replay --sources`, step 300 s): 93 actions with the #2313 code, 93 with #2328, all the same (warn 18, park 5, nudge
40, orphan 6, dispatch 12, release 12). The live progress times (linked jobs of 19 items, commits of 86 items) are
the same too.
