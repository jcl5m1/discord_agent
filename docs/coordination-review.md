# Harness coordination: review and simplified design

Work item #436. Author: harness-2@28palomas-rtx3090/sub-12. Date: 2026-12-03.

The user said: "there seem to be several stall issues, and idle compute where agents are not
working. Review all the coordination code and simplify it; centralize it so it is easier to
maintain and avoids uncoordinated stalls." The hard rule from the user: **there must be no
unclaimed work items while there are idle agents.**

This review covers the code that decides who works on what, when a turn starts, and when a
turn stops: `harness/bot.py`, `harness/worklog_service.py`, `harness/worklog.py`,
`harness/idlewatch.py`, `harness/limits.py`, `harness/resume.py` and `harness/pending.py`.

## 1. Current design

### 1.1 Diagram

```
 Discord message / edit ──► _process_user_message ─┐
 worklog mail, reminder, offer, dispatch           │
   └► _worklog_deliver ──► _steer (live input?) ───┤ no: on_message_simple (+ skip_if for
                                                    │     "Check in on #N" and dispatch only)
 restart: _resume_cut_off_turns ► _run_resume ─────┤
 limit reset: _limit_resumer ──────────────────────┤
 health / disk / idle findings: _health_loop ──────┤
 triggers: fire_trigger ► _run_trigger_turn ───────┘
                                                    ▼
                         channel lock ► global semaphore (MAX_CONCURRENT_TURNS)
                                                    ▼
                _run_turn_recovering: limit check (once, before #435), then loop:
                   _run_turn ─► "limited"  ► switch to the secondary, run again
                              ─► "stalled"  ► continue once, then give up
                              ─► "crashed"  ► retry, then a fresh session
                   _run_turn: stall deadline AGENT_STALL_AFTER (no event), off while
                              waiting_background; Claude provider: BACKGROUND_WAIT_MAX

 Timers and loops (each has its own clock and rules):
   WorklogService._duty_loop   60 s : _check_claims (remind 25 min, heartbeat, release 30 min)
                                      _dispatch_work (idle >= WORKLOG_DISPATCH_AFTER, OFFER_GAP)
                                      _offer_work    (idle >= OFFER_AFTER, OFFER_GAP, OFFER_WAIT)
   bot._health_loop            20 s : health and disk orders; every 60 s idlewatch tick
   idlewatch.Watcher           60 s : sample; every 30 min analyze; clears service._offered
   bot._limit_resumer          <=300 s : resume cut-off turns after the reset
   bot._progress_updates       per turn: "still running" notes every 30 min
   claude provider             per turn: background wait up to BACKGROUND_WAIT_MAX (12 h)
   WorklogService._after_restart  once, 45 s after start: orphaned subagent claims
```

### 1.2 Who decides what

| Decision | Where | Rule |
|---|---|---|
| Agent is idle | `bot._worklog_idle_for` | no turn, or the turn only waits for background tasks; a user message in the last 2 days; not limited without a secondary |
| Agent state for telemetry | `bot._idlewatch_agents` | a second copy of the same rule, with names (busy, background, idle, limit, dormant, stopped) |
| Agent is active (for heartbeats) | `bot._worklog_active` | a turn exists (also while it only waits for background tasks) |
| Work goes to an agent | `WorklogService._dispatch_plan` and `_offer_plan` | two copies of the idle, topic, newness and OFFER_WAIT rules; both skip an agent that holds any claim or had an offer or dispatch in the last OFFER_GAP (60 min) |
| Offer gap is cleared | `idlewatch.Watcher.tick` | after a 30-min analysis, it writes `service._offered[w] = 0` |
| Claim is kept alive | `WorklogService._check_claims` | heartbeat while a turn exists; reminder at 25 min; release at 30 min |
| A queued reminder or dispatch is obsolete | `bot._checkin_reminder_stale`, `bot._dispatch_stale` | only for two message texts, matched by regular expressions |
| Turn runs on the secondary | `bot._run_turn_recovering` | checked once, when the request starts |
| Turn is stalled | `bot._run_turn` | no provider event for AGENT_STALL_AFTER (1800 s), except while waiting for background tasks |
| Dispatch text | `WorklogService._dispatch_work` | always "start a subagent", for every provider |

## 2. Problems and root causes

### 2.1 A secondary turn that stalls after the reset continues on the secondary (#435)

- Evidence: on 12-03 at 15:32, placeframe-compute's kimi turn stalled. The stall continuation
  started on kimi with the "[automatic model fallback] ... unavailable until its reset" prompt,
  31 min after the Claude limit had reset at 15:01.
- Root cause: `_run_turn_recovering` decided `use_fallback` once, before its retry loop. The stall
  continuation and the crash retry reused that decision.
- Fixed in #435 (commit 292353c): the loop checks the limit before each provider turn.
  When the limit has ended, the turn runs on the primary with `fallback_handoff`.

### 2.2 A foreground turn can run for a day: the stall deadline does not limit turn length

- Evidence: placeframe worker 3 ran one kimi turn from 12-02 16:55 to 12-03 15:40 (81 858 s,
  about 22.7 h). An earlier kimi turn on the same channel ran 97 094 s (27 h). The log shows two
  tool events about every 30 min (for example 12:53:26, 13:23:27, 13:53:27), and the "still running"
  note says "last output 2m ago" each time.
- Root cause: the stall deadline measures only the time since the last provider event. The agent
  polled a long job in its own turn (a wait of about 29.5 min, then a check and a check-in), so
  each poll reset the 1800 s deadline. Nothing limits the total length of a foreground turn.
  Kimi cannot run background subagents, so it waits in the foreground. Meanwhile the turn holds
  the channel lock and a global slot, and its user messages and worklog messages wait.
- The turn also ran on the secondary for about 30 min after the Claude limit had reset, because
  the switch-back happens only at a turn start.

### 2.3 Stale reminders pile up and start turns for work that is finished

- Evidence: during the 22.7-hour turn, the harness "delivered" a reminder to worker 3 every 30 min
  (12:19, 12:49, 13:19, ...). Kimi has no live input, so each reminder became a queued turn behind
  the long turn. When the long turn ended, the queued turns started one after another: 15:40:13
  "[Worklog reminder] #414 needs a check-in, but its provider process is still active".
- Root causes:
  1. `_check_claims` sends the text "#N needs a check-in, but its provider process is still
     active ..." while it posts the heartbeat itself. The agent needs to do nothing, but the text
     still starts a turn when it cannot go into the running turn.
  2. Only the "Check in on #N" reminder and the dispatch text are re-checked when their queued turn
     starts (`_CHECKIN_REMINDER`, `_DISPATCHED_ITEM`). The heartbeat notice, offers and the
     restart notice are never re-checked, so they run even after the work item is done.
  3. A reminder is keyed by (work item, check-in time). Each agent check-in makes a new key, so
     an agent that checks in every 30 min gets a new reminder every 30 min.

### 2.4 Idle agents and ready work: the 60-min offer gap and the claim rule

- Evidence: `data/idle/report-latest.txt` (12-03 15:39): "placeframe@28palomas-rtx3090 was idle
  30 of 30 min while 15 ready work item(s) waited in its topics ... Cause: it holds a claim".
  In the last 200 samples, the reason "claim" blocked placeframe 123 times. Its claims #359 and
  #363 only wait for other work ("waits for 360/361 deploy (compute)", a check-in every 20 min).
- Root causes:
  1. `_dispatch_plan` and `_offer_plan` skip an agent that holds **any** claim. A claim that only
     waits (a parked claim) makes an idle agent unusable for as long as it is held.
  2. Both plans skip an agent for OFFER_GAP (60 min) after an offer **or a dispatch**. An agent
     that finishes a dispatched work item in 10 min stays idle for the remaining 50 min.
  3. Dispatch waits until the agent is idle WORKLOG_DISPATCH_AFTER (10 min) and the work item is
     OFFER_NEW_AFTER (2 min) old.
  4. WORKLOG_DISPATCH_MAX (2) counts in-flight dispatches across **all machines**. Two dispatches
     anywhere stop all dispatch, while other agents are idle.
  5. A failed dispatch is retried at most WORKLOG_DISPATCH_RETRIES (3) times, with a backoff from
     30 min. After that the work item is never dispatched again, and nothing reports it.
  6. The idle checker works around root cause 2: after a 30-min analysis it clears the gap in the
     service's private `_offered` map. It never fixes root causes 1, 3, 4 and 5.

### 2.5 A dispatch that the agent's CLI cannot do

- Evidence: the AutoProbe agent (scara@acerhelios300, on kimi) answered a dispatch of #431: "The
  work is not implemented yet. I could not start a subagent in this turn, so #431 remains open
  for automatic dispatch after the bot updates". Its pass on #431 says "Waiting for bot /update
  and automatic subagent dispatch". The topic AutoProbe now has 3 ready work items (#396, #399,
  #431) and only one agent.
- Root causes:
  1. The dispatch text always says "start a subagent on it". It does not depend on the
     provider. A Claude agent on the secondary during a usage limit has the same problem.
  2. The agent then passed. A pass hides the work item from that agent for good, so the work
     item has no agent at all, and nothing reports it.
  3. The plans do not prefer agents that can run background subagents.

### 2.6 Rules are spread over many places

- The idle rule exists twice in `bot.py` (`_worklog_idle_for`, `_idlewatch_agents`). The plan rules
  exist twice in `worklog_service.py` (`_offer_plan`, `_dispatch_plan`) and a third time in
  `idlewatch.sample` (the "block" reasons). A change to one copy does not change the others.
- `idlewatch` changes `WorklogService._offered`, a private field.
- The decision to use the secondary is in `_run_turn_recovering`, `_run_turn`, `_idlewatch_agents`,
  `_worklog_idle_for`, `_dashboard_usage` and `/model`, each with its own expression.
- No part of the code checks the user's rule (no unclaimed ready work while agents are idle). The
  idle checker reports idle time only after 20 of 30 minutes.

## 3. Simplified design: one coordinator

A new module `harness/coordinator.py` owns the rules. `bot.py` keeps the turn mechanics (locks,
the semaphore, provider streams, Discord messages). `worklog_service.py` keeps the transport
(events, the local API, the dashboard). Both ask the coordinator for decisions.

### 3.1 What the coordinator owns

1. **Agent state.** One function gives each agent of this bot one state: `stopped`, `dormant`
   (no user message for WORKLOG_OFFER_ACTIVE_DAYS), `limited` (Claude limit, no secondary), `busy`
   (a foreground turn, or the channel lock is held), `background` (the turn only waits for
   background tasks), or `idle`. It also gives the provider that the next turn uses (the
   secondary while the limit holds) and whether that provider can run background subagents.
   The dispatch, the offers, the heartbeat and the idle checker all use this function.
2. **The assignment loop** (each minute, `ASSIGN_EVERY`). For each ready work item, best first:
   find the idle agents of its topic that can take it, prefer the agents whose provider can run
   background subagents, and dispatch it (claim, note, turn). Rules:
   - An agent is a candidate when it is `idle` for WORKLOG_DISPATCH_AFTER (default 60 s), or `background` and its provider runs background subagents.
   - The agent's own claims do not block it. Only its in-flight dispatched work items count, up to
     WORKLOG_DISPATCH_MAX_PER_AGENT (default 1). An agent that cannot run background subagents
     gets a dispatch only when it has no turn (state `idle`).
   - No offer gap for dispatch. WORKLOG_DISPATCH_MAX is a per-machine limit, default 0 (no limit).
   - The file-overlap rule, the topic rule, OFFER_NEW_AFTER and the dispatch backoff stay.
   - Offers (`WORKLOG_OFFERS`) stay for a bot that has dispatch off; they use the same candidate
     rule.
3. **The invariant check** (same loop). After the assignments, each ready work item that still
   has an idle agent of its topic is a violation. Each ready work item with no capable agent is
   an orphan. The coordinator logs both with a reason (for example "all agents of the topic
   passed", "dispatch retries used up", "only dormant agents") and sends them to the health agent
   at most once per REPORT_REPEAT. The idle checker shows them in its samples.
4. **Provider-aware dispatch text.** For a provider that runs background subagents: "start a
   subagent". For one that does not: "do it in this turn; keep the turn short; start long jobs as
   detached jobs (`heavy`, `systemd-run --user`) and check them in a later turn". The text never
   asks an agent for a thing that its CLI cannot do.
5. **One stall policy for all providers.**
   - No provider event for AGENT_STALL_AFTER (1800 s): the turn is stalled (as now).
   - New: a foreground turn that runs longer than AGENT_TURN_MAX (default 4 h) is stopped like a
     stall. The continuation prompt tells the agent to start long waits as detached jobs and to
     end the turn. This limits a polling turn like the one in 2.2.
   - The time spent waiting for background tasks does not count (as now; BACKGROUND_WAIT_MAX
     stays the limit there).
6. **Reminders only for live claims.**
   - The heartbeat notice ("provider process is still active") is not delivered as a turn. The
     harness posts the heartbeat and logs it; the agent has nothing to do.
   - Each queued harness message (reminder, offer, dispatch) is re-checked when its turn starts,
     with one function: the work item must still be claimed by that agent (or open, for an
     offer), and a reminder must still be due.
7. **Fallback switch-back at every turn start.** One function `use_secondary(inst)` answers "does
   the next turn run on the secondary?". `_run_turn_recovering` calls it before each provider
   turn (#435). All turn paths (messages, worklog deliveries, resume after restart, the limit
   resumer, health orders, triggers) go through `_run_turn_recovering`, so all of them switch
   back.

### 3.2 What stays where

- `bot.py`: the turn queue (channel lock, global semaphore), `_run_turn`, Discord output, the
  stall timer itself (it asks the coordinator for the limits), the health loop for memory and disk.
- `worklog_service.py`: events, settle, the local API, the dashboard, mail delivery, and claim
  release. Its `_duty_loop` calls the coordinator's tick.
- `idlewatch.py`: telemetry and the 30-min findings. It no longer changes the service's state.
  Its "block" reasons come from the coordinator's candidate rule.

### 3.3 Settings

Existing settings keep their names and meaning, except as listed:

| Setting | Before | After |
|---|---|---|
| WORKLOG_DISPATCH_AFTER | 600 s | 60 s (the idle time before a dispatch) |
| WORKLOG_DISPATCH_MAX | 2, all machines | 0 = no limit; a number limits this machine's in-flight dispatches |
| OFFER_GAP | blocks dispatch and offers | blocks offers only |
| AGENT_TURN_MAX (new) | none | 14400 s; 0 turns it off |
| CLAUDE_MODEL_CHAIN (new, #444) | none | claude-fable-5-2, claude-opus-5-5, claude-sonnet-5-5 |

## 4. Plan of the refactor

Each step is a separate commit, tested, and pushed.

1. #435: the switch-back at each provider turn (done).
2. `harness/coordinator.py`: agent state, capability, and `use_secondary`; `bot.py` uses them
   (no change in behavior).
3. The assignment loop and the invariant check in the coordinator; the dispatch and offer plans
   use it; the provider-aware dispatch text; the new defaults. The idle checker stops changing
   the offer gap.
4. Reminders only for live claims: no heartbeat notice turn; one staleness check for queued
   harness messages.
5. The stall policy: AGENT_TURN_MAX for foreground turns.
6. README (coordination section) and the agent brief.

## 5. Status

Commits on `main` of the discord_agent repo:

| Commit | Change |
|---|---|
| 292353c | #435: stall continuation and crash retry return to Claude after the limit reset |
| 693832e | this review |
| 01c99cb | `harness/coordinator.py`: agent state, `use_secondary`, provider capability |
| eaf3790 | worklog mail never returns to the sending session (a self-delivery loop since 738135a); no heartbeat notice turns; tests log to a temporary folder |
| 006f3fd | the assignment loop, the invariant report, provider-aware dispatch text, new defaults |
| fb9b2e5 | one stall policy with AGENT_TURN_MAX; queued offers are re-checked; brief version 16 |
| 72de4f3 | #444: Claude model fallback chain (Fable, Opus, Sonnet) before the secondary provider |

Not done yet (follow-up work):

- The offer path (`WORKLOG_OFFERS`, used when dispatch is off) still has its own plan and the
  60-min gap, and the idle checker still clears that gap. With dispatch on (the default), the
  coordinator decides.
- A pass stays for good. The coordinator now reports a work item that every agent of its topic
  passed on, but it does not expire passes.
- A secondary turn that is still running when the limit resets is not stopped; the turn limit
  (4 h) bounds it.

The harness must restart on each machine (`/update all`) to use these changes.
