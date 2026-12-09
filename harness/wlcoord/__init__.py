"""Worklog coordinator (#1115): one deterministic owner of work assignment, with no LLM.

Each tick (one systemd user timer, every 60 s) it reads one snapshot of the worklog and the agents,
applies the rules in rules.py and gives a list of actions:

- intake and dedupe: one work item per source key (report id, incident group, waste tag, GitHub thread);
- dependencies and dates: dependencies on missing items, blocks on finished items, blocks without a user ask;
- assignment: ready items go to agents with free subagent capacity, with an ack window and retries;
- progress: notes, real check-ins, commits that name the item, linked-job changes and working subagents
  are progress; a heartbeat or a "waits" check-in is never progress;
- escalation and release: one clock per priority (nudge, then release and re-dispatch, then escalate);
- capacity: a target number of busy subagents per agent (cap COORD_SUBAGENT_CAP for the machine), sent to
  the agents as scale-up and scale-down signals;
- metrics: open count, time to first agent, idle capacity with ready work, stall hours.

Modes: "shadow" logs the actions to data/wlcoord/shadow.jsonl and changes nothing; "act" posts them
through the local worklog API. Design: docs/worklog_coordinator.md.
"""
