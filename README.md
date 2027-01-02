# discord_agent

Chat with coding-agent instances (Claude Code, Kimi Code and Muse, extensible to others) from
Discord — designed for driving agents from your phone.

- **One agent instance = one Discord channel.** Create instances with `/new`; each
  channel is a full chat session with an agent.
- **One Discord message = one agent turn.** The agent's reply streams into a single
  message in the channel, edited in place.
- **Sessions survive restarts.** The harness stores each instance's provider session
  ID on disk. If the harness (or the whole machine) goes down, the next message in
  the channel transparently resumes the agent exactly where it left off.
- **Background work survives the reply.** An agent's subagents and background commands keep
  running after it replies: while the CLI reports background tasks, the harness keeps the turn's
  input open. With its input closed, the Claude CLI exits at the end of its next turn (for example
  the turn that reports a finished subagent) and stops every background task still running.
  While a turn only waits for background tasks it posts no "still working" notes, it is listed
  under `background_turns` (not `turns`) in `data/heartbeat.json`. `/update` waits for it like
  for a running turn (a restart stops the subagents). A message sent then goes into the session, and the turn takes
  its slot back while the agent answers. The turn gives its concurrency slot back meanwhile, and messages sent to
  the channel go into the running session. Input closes when no background task is left after a result, or when
  the agent and its tasks show no activity for `BACKGROUND_WAIT_MAX_HOURS` (12). A busy agent thus keeps its input
  open for any time. With its input closed, the CLI reads no message, but it can live on for its tasks. The harness
  therefore ends the process 20 s after the input closed if the tasks hang or a message waits. The unread messages
  then get a turn of their own in the same session. The harness does the same when a person's message stays unread
  for `STEER_UNREAD_MAX` seconds (300; 0 turns it off) although the main agent is idle. If the agent still works
  (a long tool call), it only logs a warning. When the last task ends, the harness waits for the turn that the CLI starts
  for the task notification: that turn can start new subagents, and its result decides. If the CLI starts no turn
  within 20 s, input closes. A result before the CLI reads the prompt (a resumed session reports the tasks that the
  previous process stopped) does not end the turn. The log shows the background task count after each result.
- **Work cut off by a restart resumes by itself.** A turn lasts as long as the agent's
  process, including background subagents after its reply. Each running turn is recorded
  in `data/interrupted_turns.json` until it ends. After a restart, each channel whose turn
  was cut off gets a resume turn: it says what was stopped and asks the agent to check
  its work and continue. The cut-off message is not run again as new. A turn cut off by
  more than 2 restarts in a row is not resumed again. Turn this off with `AUTO_RESUME=false`.
  To restart from a terminal: `.venv/bin/python -m harness.resume restart` (it also records
  the turns of a harness that is older than this feature).

## Install in one line

On a Linux machine (Ubuntu/Debian or anything with systemd), run:

```bash
curl -fsSL https://raw.githubusercontent.com/jcl5m1/discord_agent/main/setup.sh | bash
```

On Windows, run this in PowerShell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "iex (irm https://raw.githubusercontent.com/jcl5m1/discord_agent/main/setup.ps1)"
```

That single command does the full setup, asking questions as it goes:

1. **Prerequisites:** installs Git if missing and provides Python 3.12 through
   an existing launcher or `uv` (Linux also installs `curl` via apt, needs sudo).
2. **Code:** clones this repo to `~/discord_agent` (`--dir <path>` to change),
   or pulls if it's already there.
3. **Dependencies:** builds the venv and installs headless Chromium for HTML
   rendering.
4. **Agent CLIs:** for Claude Code, Kimi Code and Muse, offers to install each
   one with its official installer, checks whether it's logged in, and if not
   runs that CLI's own login (`claude auth login`, `kimi login`, `muse login`).
   Your agent credentials stay with each CLI and never pass through the
   harness.
5. **Discord:** walks you through creating the bot in the developer portal (the
   one manual step), then asks for the bot token, server ID and category ID.
6. **Options:** default agent and working directory, plus optional WhatsApp
   numbers and public URL. Writes `.env` (mode 600).
7. **Checks:** verifies the token, server, category and Message Content intent
   against Discord. If the bot isn't in your server yet, it prints the invite
   link with the right permissions.
8. **Services:** on Linux, installs and starts the bot, watchdog and uptime
   systemd user services with lingering; on Windows, installs current-user
   logon tasks instead.

Rerunning it is safe: anything already installed or logged in is skipped,
current settings are the defaults, and the old `.env` is kept as `.env.bak`.
Use `--no-service` to skip systemd and start with `./run.sh` instead. To pass
options through the pipe: `curl -fsSL … | bash -s -- --dir ~/agents --no-service`.

## How it works

```
your phone (Discord)  ⇄  harness (this repo, discord.py bot)
                                │  one subprocess per active model
                                ▼
                        claude CLI (`claude -p`) or kimi CLI (`kimi -p`)
                                │  sessions persisted by the CLI itself
                                ▼
                        ~/.claude/projects/  ·  ~/.kimi-code/sessions/
```

Every message in a managed channel starts with one print-mode invocation — e.g.
`claude --model claude-opus-5-5 -p "<message>"`, plus `--resume <id>` once a session
exists (`kimi --session <id> -p ...` for Kimi). A primary usage limit can start a second
invocation on the secondary. The CLI's own session store makes instances durable. The
harness remembers each provider's session ID in `data/instances.json`.

> **Note:** both providers run tools without asking — `claude -p` with
> `--permission-mode bypassPermissions` (configurable via `CLAUDE_PERMISSION_MODE`),
> `kimi -p` under Kimi's `auto` policy. Only point instances at working directories
> you trust.

### Signing in: subscriptions, not API keys

The agents run on your subscription logins (Claude Pro/Max, Kimi Code, Muse).
Provider API keys switch the CLIs to per-token billing, so the harness ignores
them: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `META_API_KEY`,
`MOONSHOT_API_KEY` and `KIMI_API_KEY` are removed from its environment and every
agent's, and startup logs which ones it ignored. Set `ALLOW_AGENT_API_KEYS=true`
only if you want API billing.

Sign in from Discord with `/login` (server admins; replies only you can see):

- `/login` shows each CLI's status: subscription, API billing, or not signed in.
- `/login provider:kimi` or `provider:muse` posts a sign-in link and a code to
  confirm. Approve it in any browser, such as your phone's, and the bot confirms
  when the CLI has finished.
- `/login provider:claude` posts a sign-in link. After you approve, the page shows
  a code: send it with `/login provider:claude code:<the code>`.
- `again:True` signs in again when a CLI is already signed in.

#### Sign-in before the fallback (#1779)

A provider that `/login` supports (Claude Code, Kimi Code, Muse) can reach its usage
limit or lose its sign-in. Then the bot first offers a sign-in in Discord:

- It posts one message in the channel whose turn hit the problem: the provider, the
  machine, the reason (usage limit until a time, or signed out), and two buttons.
  **Sign in** starts the `/login` flow (`again:True`), for the same or another
  subscription account. **Retry now** checks the CLI's sign-in status and, if it is
  signed in, lets the agents use the provider at once (use it after a usage reset or
  a sign-in in a terminal). The buttons are for server admins.
- The turn waits `LOGIN_BEFORE_FALLBACK_S` seconds (default 600) for a sign-in,
  without holding a turn slot. Your message is kept. Turns of other channels that
  need the same provider meanwhile wait for the same offer.
- A sign-in in time: the request runs again on the provider.
- No sign-in in time: the turn falls back as before (to the secondary, or the
  signed-out notice), and the offer message says so.
- One offer per provider and event (the usage gate's end time, or the start of the
  sign-in failure). The same event is not offered again, also after a restart.
- Without a secondary, a usage limit also posts the offer (no wait: the turn is held
  until the reset). A sign-in resumes it at once.
- Each successful `/login`, including "already signed in", clears that provider's
  usage gate and sign-in failure in `data/usage_limit.json`, so the agents return to it
  at once. A stale gate after a usage reset or a change of subscription ends this way.

`LOGIN_BEFORE_FALLBACK_S=0` falls back at once, as before.

The harness never stores credentials: each CLI keeps its own login, exactly as if
you'd signed in at the machine. The setup scripts also drop any of those API keys
from `.env` (and its backup), and on Windows offer to delete them from your user
environment variables.

### Non-raw providers (#1431)

Placeframe's rule (placeframe #1427): raw imagery goes only to trusted
providers. Kimi (Moonshot) and Muse (Meta) are "non-raw" providers: they may
work on code and redacted data only. The check in placeframe-nav
(`image_access/agent_guard.py`) finds the provider from the process tree. It
stops mistakes, but it is not a wall. This feature makes it a wall: the harness
starts kimi and muse as a separate Linux user (`pfnonraw`). That user cannot
read raw data, credentials or the harness's data.

How it works:

- `harness/nonraw.py`: with `NONRAW_USER` set, a turn of a provider in
  `NONRAW_PROVIDERS` (default `kimi,muse`) runs as
  `sudo -n -u pfnonraw /usr/local/libexec/pfnonraw-launch run --cwd DIR --run ID --stdin-json -- kimi`.
  The prompt, the CLI arguments and the allowed environment values
  (`NONRAW_ENV_KEYS`) go on stdin, not on the command line (so not in sudo's
  log or in `ps`). Nothing else from the harness environment passes.
- The launcher (`tools/nonraw/pfnonraw-launch`, installed root-owned) runs only
  the CLIs in `/etc/pfnonraw/launch.json`. Before each start it checks, as
  `pfnonraw`, that it cannot read any forbidden path (raw data, credentials,
  the harness `data/`) and is in no forbidden group. If one check fails, it
  starts nothing (exit 98).
- The harness user cannot send signals to `pfnonraw`'s processes. An interrupt
  or a stop goes through the launcher (`signal ID INT|TERM|KILL`). When sudo
  stops, the launcher stops the CLI (parent-death signal).
- `wl` works with a separate token (`data/worklog_token_nonraw`). It opens only
  `POST /wl`, not the dashboard routes, which can send files of the harness
  user. Kimi's sessions, models and the muse sign-in state come from the
  launcher (`kimi-sessions`, `kimi-models`, `muse-auth`: no tokens).
- Fail-safe: when the user, the launcher or its self check is missing, the turn
  fails with an error and a log line ("non-raw providers ... refused"). It never
  runs as the harness user. With `NONRAW_USER` empty (the default), nothing
  changes, and the placeframe-nav check stays the only layer. With the wall on,
  that check stays as a second layer.

Setup (once, as root): `sudo bash tools/nonraw/setup_nonraw_user.sh`. Use
`--dry-run` first to see the steps; a dry run needs no root. The script is
idempotent. It makes the system user with its own home and no extra groups. It
puts deny ACLs on the forbidden paths, also on `/mnt` and `/media` (raw data on
the HDD is world-readable). It copies only the kimi and muse sign-in files
(mode 600) and the CLIs into that home. It installs the launcher, `wl` and the
sudoers drop-in, which allows only `jcl5m1 ALL=(pfnonraw) NOPASSWD: <launcher>`
and is checked with `visudo -c -f`. It adds a firewall: the user can reach no
loopback or LAN service except DNS and the worklog port. At the end, it checks
the wall as `pfnonraw`. `--grant DIR` lets the user work in a repo. The script
refuses a folder that overlaps a forbidden path or holds images or videos
(unless `--allow-media`). It removes read access to secret-like files and write
access to git hooks and config.

Turn it on: add `NONRAW_USER=pfnonraw` to `.env`. It takes effect at the next
harness restart.

Check list after setup (as root):

1. `sudo -u pfnonraw test -r ~jcl5m1/.config/placeframe` fails. The same is
   true for `~jcl5m1/.ssh`, `~jcl5m1/pf_data`, `~jcl5m1/pf_fleet`,
   `/mnt/hdd12t` and the harness `data/worklog_token`.
2. `sudo -u jcl5m1 sudo -n -u pfnonraw /usr/local/libexec/pfnonraw-launch check`
   prints `ok ...`.
3. `id pfnonraw` shows only the group `pfnonraw`.
4. `sudo -u pfnonraw curl -m3 http://127.0.0.1:8160/` (or another local
   service) fails. `sudo -u pfnonraw curl -m5 -sI https://api.github.com`
   works.
5. In Discord: `/login` shows kimi and muse signed in. A kimi turn in a
   granted workdir answers. A kimi turn in a folder that is not granted fails
   with "cannot use the workdir". `ps -o user,comm -C kimi` shows `pfnonraw`.

Limits: a session of `pfnonraw` cannot push to git (it has no SSH key), cannot
publish Google Docs and cannot use `heavy`. Files that other users can read in
`/tmp` stay readable (agents keep raw frames out of `/tmp`). Code that
`pfnonraw` writes in a granted repo runs later as the harness user (tests,
builds). The wall stops the provider from reading raw data. It does not make
the code that it writes safe.

## Setup

The [one-line install](#install-in-one-line) does all of this automatically;
the steps below are the manual equivalent. Step 1, creating the bot in the
developer portal, is needed either way.

### 1. Create the Discord bot (one-time)

1. Go to <https://discord.com/developers/applications> → **New Application** → give
   it a name (e.g. `agent-bot`) → **Create**.
2. Open **Bot** in the left panel → **Reset Token** → **Copy** the token
   (you only see it once — paste it into `.env` below).
3. Still on the Bot page, scroll to **Privileged Gateway Intents** and enable
   **Message Content Intent**.
4. Open **OAuth2 → URL Generator** in the left panel:
   - Scopes: check `bot` **and** `applications.commands`
   - Bot permissions: check **Manage Channels**, **View Channels**, **Send Messages**,
     **Manage Messages** (needed to edit the streaming reply), **Read Message History**,
     **Add Reactions** (✅/❌ on turns), **Attach Files** and **Embed Links** (rendered
     images, HTML source), **Change Nickname** (optional). Add **Manage Roles** too if you want `/stop` to
     lock channels (without it `/stop` still retains the session, it just can't lock).
   - Copy the generated URL at the bottom, open it in a browser, and invite the bot
     to your server.

### 2. Get your server and category IDs

1. In Discord: **User Settings → Advanced → Developer Mode** → enable.
2. Right-click your **server** → **Copy Server ID** → that's `DISCORD_GUILD_ID`.
3. Create a **category** on your server (e.g. `agents`) where the agent channels will
   live. Right-click it → **Copy Channel ID** → that's `DISCORD_CATEGORY_ID`.

### 3. Configure and run

```bash
cp .env.example .env   # then fill in the three Discord values
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# one-time: headless Chromium for rendering rich HTML output (kept repo-local)
PLAYWRIGHT_BROWSERS_PATH=.pw-browsers .venv/bin/playwright install chromium
./run.sh
```

The bot syncs its slash commands on startup and logs in. Leave it running.

`.env` holds the bot token, so only its owner may read it: the setup scripts write it with mode 600, and
the harness sets mode 600 when it loads the file. Agent sessions and other child processes do not get
`DISCORD_BOT_TOKEN` in their environment (`AGENT_ENV_DROP` in `harness/config.py`, #2761).

**Change the bot token:** in the Discord Developer Portal, open **Bot** → **Reset Token**. Then run
`scripts/set-discord-token.sh` in a terminal on each harness machine (Linux, macOS). It asks for the token
with hidden input and checks it with Discord. It changes only the token line in `.env` and restarts the bot and
the watchdog (`--no-restart`: no restart). A wrong token, or the token of another bot, changes nothing.
On Windows, use `.\save-token.ps1`.

`CLAUDE_BIN`, `KIMI_BIN` and `MUSE_BIN` give the path of each agent CLI. If that file does not exist,
the harness uses the CLI of the same name on `PATH` (it checks at each use, so a CLI installed later
works without a restart); if it finds neither, the error names the setting to change.

### Windows

The one-line PowerShell installer above installs any missing prerequisites,
clones to `~\discord_agent`, builds the venv and installs Chromium, and offers
the Claude/Kimi/Muse installers and logins. On a new install it can import
non-secret defaults from another machine over SSH; the bot token and category
ID are always excluded and Linux paths are translated for Windows.

The wizard securely asks for the Discord token, pauses while you invite the bot,
validates the server/category/intent, and checks subscription logins while
keeping provider API keys from taking precedence. It can run a real provider
turn, then install or cleanly restart the current-user logon tasks and verify
fresh bot and uptime heartbeats. Existing settings are the defaults when rerunning it;
`.env.bak` keeps the previous configuration. The token is never placed on the
command line.

From an existing checkout, run `powershell -ExecutionPolicy Bypass -File .\setup.ps1`.
Options are `-Directory <path>`, `-NoService` (skip logon tasks), `-ConfigureOnly`
(skip code, dependencies and CLI installation), `-SkipChecks` (skip Discord API
validation), and `-SkipProviderTest` (skip the real provider turn). Use Task
Scheduler to stop or disable the tasks later.

For a manual setup, edit `windows.env.example`, then run `.\save-token.ps1` to
create `.env` and securely save the token. An optional `windows.config.local`
(Git-ignored) overrides the template's machine-specific defaults. `.\run.ps1`
starts the bot and watchdog; `.\install-windows-tasks.ps1 -Start` installs and
starts the logon tasks. When the bot ends (an error, or no network after a boot),
`run.ps1` starts it again after 10 s; the wait doubles up to 5 min, and it is 10 s
again after a run of 10 min. Task Scheduler does not do this: its restart setting
does not apply to a script that ends with an error code. `data\logs\run.log` has each
stop with the exit code and the last output of the bot. The tasks start at logon, so
a PC that must recover without a person needs automatic sign-in. The manual dependency commands are:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
$env:PLAYWRIGHT_BROWSERS_PATH = ".pw-browsers"
.venv\Scripts\python -m playwright install chromium
```

### 4. Use it (from any Discord client, including your phone)

- `/new name:my-project workdir:/home/you/code/my-project prompt:give me a summary of this repo`
  creates `#my-project` under the agents category and optionally starts it with a prompt.
  `workdir` browses folders as you type: it starts with your home folder (and
  folders your agents already use), picking a folder ending in `/` lists its
  subfolders next, and "use this folder" picks the one you're in. Typing filters
  the current level; a name that doesn't exist yet is created.
- Just type in the channel — every message is a turn. Watch the 🤔 message update as
  the agent works. ✅ = turn finished, ❌ = error (check harness logs).
- Messages you send while the agent is working go **straight into the running
  turn** for Claude: it reads them at its next step, the way the CLI's own queue
  works. ⏩ = sent into the turn, ✅ = the agent has read it; the reply continues
  in the same message. For kimi and muse, or with `STEER_RUNNING_TURNS=false`,
  they wait for the turn to finish.
- A message that waits for the channel also goes into the next turn that takes input,
  as soon as that turn starts: messages of persons first, then worklog prompts. This
  covers messages that an ended turn did not read, and messages found by the catch-up
  after a restart. Automated worklog prompts that a turn did not read are put together
  as one prompt.
- After a restart or a reconnect, the bot reads the channel history for messages that the
  agent did not get (the catch-up). It starts at the newest message of a person that the
  agent has read. It skips a message older than 24 h if the agent already got a newer one.
- A message to an idle agent waits `SEND_DELAY` seconds (default 5, typing
  indicator showing) before its turn starts, so deleting it (say, sent to the wrong
  channel) or fixing a typo right away means the agent never sees it, or sees only
  the fixed text. Deleting a message whose turn has already started stops that turn,
  and the agent's next turn begins with a note to disregard it and anything it did
  for it.
- Edit or delete a message before the agent has it and the change sticks: queued
  messages are updated or dropped, and a message sent into Claude's running turn is
  held for `STEER_HOLD` seconds (default 10) before Claude gets it, so a quick edit
  or delete means Claude only ever sees the final text, or nothing. After that, an
  edit or delete during the turn is passed on as a correction ("the user edited
  their message…") or a retraction ("…disregard it"); after the turn, an edit
  becomes a follow-up turn.
- If the agent's CLI crashes before replying, the bot says so, restarts the session
  and resends your message once on the same session. If it crashes again, the session
  is kept and the bot offers Retry and "Start fresh & retry" buttons; only when the
  error says the session itself is broken (not found, corrupt, context too long) does
  your message go to a fresh session automatically (`/session` can switch back to the
  old one). A usage limit is never counted as a crash. A turn also ends as soon as
  the CLI exits, even if a program it started in the background still holds its
  output open (that used to leave a session silently "running" forever).
- A provider with no events for `AGENT_STALL_AFTER` seconds (default 1800) is stopped
  with its process tree. The harness continues once on the same session. A second stall
  requests help without another retry. Set it to 0 to disable this recovery. Background-only
  waits after a reply do not use this timeout.
- A turn that works longer than `AGENT_TURN_MAX` seconds in the foreground (default 14400,
  4 hours; 0 turns it off) is stopped the same way, even when it still produces events (a
  loop that polls a long job). The harness continues once on the same session and tells the
  agent to start long waits as detached jobs and end the turn. Time spent only waiting for
  background subagents does not count. The same rules apply to every provider
  (`harness/coordinator.py`).
- A stall continuation, crash retry or any other turn that starts after a Claude usage limit
  has reset runs on Claude again, with the secondary's handoff, even when the request started
  on the secondary.
- A message that has to wait behind a running turn gets one status note per turn:
  how long the agent has been at it, when it last produced output, and how to stop
  it. The same note appears if a message you send into a running turn finds it
  silent for 10 minutes or more.
- While the agent works, its "working…" message has a **⏹️ Stop** button: the same
  graceful stop as sending `stop`. It goes away when the turn ends.
- **Start a message with `!` to interrupt and redirect**, e.g. `! use postgres
  instead`: the running turn stops gracefully, messages queued behind it are
  dropped, and your message runs next on the same session (so the agent keeps the
  context of what it was doing). Works for every agent, in Discord or WhatsApp; with
  nothing running, the message is sent as typed. Sending just `stop` only stops.
- `/interrupt` does the same as a command (`message:` for the new instructions,
  `keep_queue:True` to keep queued messages). Stopping is graceful for every agent:
  Claude gets its own interrupt (like pressing Esc), kimi and muse get Ctrl-C, which
  cancels their running command and saves the session within a couple of seconds.
  Only if an agent hasn't stopped within `INTERRUPT_GRACE` seconds is it killed,
  with every command it started. Background servers started detached
  (`setsid nohup … &`) keep running.
- **Focus: the agent answers you first about one work item** (harness/focus.py).
  Start it with `/focus <work item> [minutes]` in the agent's channel, the dashboard
  button **Talk to <agent> now** on a work item (it also sends the reply text), or
  `wl focus <agent> <N> [--minutes M]`. While the focus is on, your messages to that
  agent start with "[The user asks you about #N: answer now; ...]" and go into its
  running turn at once; its other worklog mail, offers, dispatches and check-in
  reminders wait in `data/focus_held.json` (its claims get the heartbeat), and the
  coordinator gives it no new work. The agent gets one focus prompt; its channel gets
  one line "🎯 focus on #N for <you> until HH:MM". It ends with `/focus off`, the
  dashboard **End focus**, `wl focus <agent> off`, or `FOCUS_IDLE_MIN` (30) minutes
  (or M) after your last message to the agent; then the held messages are delivered.
  When the agent is in one tool call for more than a minute, the dashboard says so and
  offers **Interrupt and answer** (`wl interrupt <agent>`); the harness never
  interrupts by itself.
- Editing or deleting a message works the way you'd expect. A message still
  waiting its turn (✏️ = edit received) is sent with its latest text, or dropped
  if you delete it. If the agent already has the message, an edit queues a
  follow-up turn that shows the agent both versions. Deleting a message whose turn
  is running doesn't stop it. Edits to messages from before the harness last
  restarted are ignored.
- `/new name:x provider:claude model:sonnet` picks the primary agent CLI and model.
  New instances default to Claude Opus 5.5. `provider` defaults to
  `DEFAULT_PROVIDER`; Claude's model defaults to `CLAUDE_MODEL` (`claude-opus-5-5`).
  Aliases `opus`, `sonnet`, `haiku`, `fable` are autocompleted; any full model ID works too.
  `/model model:claude:fable` selects Claude Fable 5.2 (`claude-fable-5-2`).
  Fable may consume subscription usage credits. This non-interactive harness does not
  show Claude Code's interactive credit-consent prompt.
- `/model` (inside an agent channel) shows the primary and secondary models.
  The `model` autocomplete lists every provider's models as `provider:alias`
  (e.g. `claude:sonnet`, `kimi:k3`, `muse:spark-1.3`); picking one from another
  provider switches provider too and starts a fresh session. Same-provider
  changes keep the session.
- `/model secondary:kimi:k3` selects the secondary model. Use `secondary:off` to
  disable fallback for that channel, or `secondary:on` to restore the configured default.
  `/new` accepts the same `secondary` argument. The default secondary is Kimi with its
  configured default model (`SECONDARY_PROVIDER=kimi`, `SECONDARY_MODEL` empty).
- When Claude reports a usage, token, or credit limit, the request moves to
  the secondary at once. Corrections sent during that turn move with it. New turns stay
  on the secondary until one minute after Claude's expected reset. If the reset is unknown,
  the harness tries Claude again after 30 minutes. Each provider keeps its own session.
  After the reset, Claude gets a bounded handoff of secondary requests, outcomes, and full
  or partial replies. It then continues its original session. Set `AUTO_FALLBACK=false`
  or empty `SECONDARY_PROVIDER` to restore the old wait-and-resume behavior everywhere.
- `/session` (inside an agent channel) shows the channel's session. Pick one
  from the `session` autocomplete (the CLI's own sessions, newest first, with
  their title and folder) to continue it here — e.g. a Kimi or Claude session
  you started in a terminal. The instance's workdir becomes that session's
  folder. Close the session anywhere else first: Kimi refuses a session another
  `kimi` process has open. Agents are told not to resume sessions themselves.
- `/list` shows active instances with their provider, model and session IDs;
  stopped instances are listed separately at the bottom.
- `/stop name:my-project` stops the instance (no replies, hidden from the active
  list) and locks the channel; the session is kept.
- `/resume name:my-project` brings a stopped instance back — unlocking its
  channel, or recreating the channel if it was deleted in Discord while the
  instance is still tracked. The session resumes on the next message.
- `/delete name:my-project` stops the instance (if active) and removes it for
  good — channel deleted, instance forgotten.
- `/new name:my-project` again, for a name that already exists, asks whether to
  **Resume** its conversation in the new channel or **Start fresh** (a new session,
  using `workdir` if you give one). Resume waits until any turn still running in the
  old channel finishes, because two turns can't share one session.
- If a turn fails because its session is open in another process (kimi: "in use by
  another Kimi Code CLI instance"), the error offers **Start fresh & retry** and
  **Retry**.
- `/usage` shows plan usage / remaining quota as each CLI reports it
  (`claude -p /usage`, `muse usage`, and kimi's account usage via a short-lived
  local `kimi web` server). Defaults to the channel's provider, or all providers
  outside agent channels; `provider:all` asks every CLI.
- `/update` (server admins) runs `git pull --ff-only`, reinstalls
  `requirements.txt` if it changed, and restarts the harness — the systemd unit
  if it runs under one, otherwise an in-place re-exec. It skips the restart when already up to
  date, and posts a confirmation once the new code is back online. "Up to date" means that the
  process runs the checkout's HEAD: when an agent commits in this repo and pushes, `git pull` brings
  nothing, but the process still runs the commit it started from, so it restarts (#560).
  Before restarting it syncs the systemd unit files from `harness/service.py`
  (see below), so unit changes ship with the pull.
- **Queued update.** When agent turns run (also turns that only wait for background subagents,
  and turns queued in a channel), `/update` does not restart. If `git fetch` shows new commits, it
  queues the update in `data/update_queue.json` (kept through a crash). With nothing to pull, it
  queues nothing. While the update is pending:
  - the coordinator assigns no work items and sends no offers; check-in reminders go on;
  - each agent with a running or background turn gets one prompt in its turn (not a channel
    post, unless `WORKLOG_CHANNEL_ECHO`): reach a safe point, save the work, write a progress note,
    start no new subagents, background jobs or work items, and end the turn;
  - worklog mail, offers and dispatches for this machine's agents wait. The harness delivers them
    after the update. Messages from people (Discord and worklog) still run.

  Every 15 s the harness checks for running turns. When none runs, it pulls, syncs the units,
  restarts and posts the result in the channel that asked. The new process clears the queue
  record and delivers the held messages.

  A restart stops each running agent session and its background subagents: the CLI talks to the
  harness through pipes, and the unit stops all `agent-*.scope` units (`ExecStopPost`). No session
  survives or is re-attached. The session itself is kept, and the agent gets a `[harness restart]`
  resume turn (harness/resume.py). So (#2705): after `UPDATE_DRAIN_SOFT_MIN` (default 10), a turn
  whose main agent ended its reply at least `UPDATE_QUIET_S` (60) s ago and only waits for background
  subagents does not block the update. The restart stops those subagents; the drain prompt tells the
  agent to have them save their work first. A turn in its foreground part, or a queued turn, always
  blocks it. After `UPDATE_DRAIN_MAX_MIN` (default 30) with a turn still in the foreground, the harness
  defers the update: the held messages go out, dispatch starts again, the drained agents get a
  `[Harness update deferred]` message, and the drain starts again by itself after `UPDATE_RETRY_MIN`
  (30). No person is needed. After 3 defers in a row, the channel that asked (else the health agent's
  channel) gets one notice. It never forces a foreground turn. (A coordinator agent with background
  subagents can keep a turn open for hours; a drain without a limit stopped all work on the machine for
  5.4 h on 12-07.) Each agent that got the drain prompt gets a message when the update is done or deferred,
  so it does not wait for an update that does not come.
  `/update force:True` restarts at once and stops the running turns (as before).
  `/update cancel:True` drops the pending update; dispatch starts again and the held messages go
  out. The worklog dashboard header shows `update pending since HH:MM, waiting for: <agents>`.
- `/update all:True` updates every machine's harness from one command. It posts an
  `update` event in the worklog. Each bot that runs this code does the same steps as
  `/update` and posts an `updated` event with its result (old → new commit, or the
  error). A machine with agent turns running queues the update (see above) and reports
  `queued`; it posts its real result when it updates. `force:True` restarts at once.
  The machine that asked waits up to 2 minutes for the others, posts one result line
  per machine in the channel, then updates itself. After its restart it posts the
  results again, with late ones, and lists machines with no answer. A machine that
  was offline runs a request from the last 6 hours when it comes back. Each machine
  runs a request once (`data/update_handled.json`). On Windows the restart runs
  `install-windows-tasks.ps1 -Start` outside the harness process tree and writes its
  steps to `data/logs/restart.log` (also in `/logs`). Each new bot process logs
  `harness starting` with its PID and commit. If the old process still runs 3 minutes
  after a restart request, it logs an error. A machine
  must already run this code to answer, so run `/update` once on each machine first.
  The machine that posts the request also reads its own event (from the gateway, or at once when
  it posts through its API) and runs it once. Thus a request from any path updates that machine too.
- `wl update` does the same as `/update all:True` from a shell or an agent: the local bot posts
  the `update` event and runs this machine's part (queued if agent turns run). It prints the
  request id. `wl update --status` shows the last request and the result of each machine (and the
  machines with no answer yet). `wl update --cancel` drops this machine's queued update, as
  `/update cancel:True`. Agents may run `wl update`; the event records the agent as `by` (the
  audit line in #worklog and `wl log`), and the bot logs it. `wl update --force` restarts busy
  machines at once and stops their turns, so it is only for persons (`--as human:NAME`, or a
  login) and agents of the harness topic (`topic_matches("harness", ...)`, e.g. `harness-2@...`).
  Other agents get an error and use `wl update`, which waits for the agents to stop.

### Running as a systemd user service

When the harness runs as the user unit `discord-agent.service`, it manages its
own unit files: on every startup (and on `/update`) `harness/service.py`
renders `discord-agent.service` and `discord-agent-watchdog.service` for this
machine (repo path, venv, a PATH that includes `~/.local/bin` and
`~/.kimi-code/bin`) into `~/.config/systemd/user/`, rewrites them only if they
differ, and runs `systemctl --user daemon-reload`. A `git pull` plus restart is
therefore all a machine needs. Run `python -m harness.service` to sync by hand.
Started any other way (e.g. `run.sh`), the harness leaves unit files alone.

#### Agent sessions run in their own scopes

Each agent CLI session (claude, kimi, muse) runs in its own transient systemd user
scope, `agent-<instance>-<8 hex>.scope` (#1069). The harness starts the CLI with
`systemd-run --user --scope --quiet --collect --expand-environment=no
--unit=agent-<instance>-<id> -p OOMPolicy=continue -p TimeoutStopSec=10s
-p PartOf=discord-agent.service -- <cli> ...` (`harness/providers/base.py`,
`spawn_agent`). `systemd-run --scope` replaces itself with the CLI, so the PID,
stdin/stdout and signals are the CLI's own. All that a session starts (builds,
scripts run with plain Bash, `setsid nohup … &`) is in that scope, not in
`discord-agent.service`'s cgroup. So "the unit of PID X" of an agent's job is
its session's scope, never the harness. The session sees its scope name in
`$AGENT_SCOPE`. The memory, health and IO monitors name the scope's processes
"agent <instance>" (`harness/owners.py`), also detached ones.

- Stop of a turn (stop, timeout, stall): as before, the CLI and its process tree are
  killed. A finished turn keeps what it left running in the background; the scope goes
  away when it is empty.
- Stop, restart or crash of the harness: the bot unit stops all `agent-*.scope` units
  (`ExecStopPost=-systemctl --user stop agent-*.scope`), as when sessions ran in its
  cgroup. Detached scripts die with them. For anything that must outlive a harness
  restart, use `systemd-run --user --unit=<name> --collect <cmd>` or `heavy`.
- `AGENT_SCOPES=false` in `.env` turns scopes off. Without `systemd-run` or a user
  manager (checked once with an empty scope, again after 10 min), the harness logs a
  warning and starts the CLI directly, in its own cgroup, as before.

#### Worklog dashboard

The same sync installs `worklog-dashboard-preview.service`. It runs
`python -m harness.dashboard_server`, the worklog dashboard without the bot: it reads
`data/worklog.db` and makes changes with `bin/wl`, so it also works while the harness
is down. It listens on `127.0.0.1:8100` (`DASHBOARD_HOST`, `DASHBOARD_PORT`) and
restarts always. The page is under the secret token in `data/dashboard_token`:
`.venv/bin/python -m harness.dashboard_server --link` prints the local and tailnet links.
Each request must start with the token (constant-time check); a wrong or missing token gets
404 with no data on every route, also the POST routes (#1422, audit S2). `/` does not give
the token: it goes to the page only with the old link form `/?token=...` or the dashboard
cookie (a page under the token path sets it, HttpOnly). The access log writes no token or
query string. The token stays the same across restarts (on first start it is copied from the
old preview server's `.preview_token`, so old links work).
To open it from other devices, map the port with Tailscale Serve
(`tailscale serve --bg --https=8100 http://127.0.0.1:8100`). Tailscale Serve adds the
`Tailscale-User-Login` header; replies, drops, notes and new work items are sent as that
login. Set `DASHBOARD_ENABLED=false` to stop and remove the
unit on the next sync. Windows and macOS do not get the unit.

The first load is small and fast also when the disk is busy (#2403). The server keeps the worklog
state in memory and reads only the new events. It makes the state in a thread, keeps it 5 s, and
sends it gzipped, with an ETag (304 when the page has it already). Finished work items (done,
dropped) come without their notes and messages, and with a short description and result. When you
open one, the page gets all of it (`<token>/task?num=N`). The search box also asks the server
(`<token>/search?q=TEXT`), so it still finds text in the notes of finished work items.

The page asks only for the work items of the status chips that you selected last (#2406). The browser
keeps your selection (localStorage `worklog-statuses`); a new browser starts with open and blocked. When
you select another chip (for example done), the page gets those work items then
(`<token>/state?statuses=blocked,done,open`). The chips show the counts of all work items. Each filter
has its own cache entry and ETag. The work items in "Work items for you" always come. A link to a work
item that is not loaded gets that work item alone. The search asks the server, which searches all work
items: the page tells you how many hits are in the statuses that you do not show. With open and blocked,
the first load is 0.27 MB gzipped (all work items: 0.94 MB).

The dashboard is for the tailnet only (#1574). The code checks this, so a later config change
cannot publish it:

- Each request without a `Tailscale-User-Login` header gets 403, before the token check. A
  local client (curl on 127.0.0.1) must send the header too. Tests send it.
- Each request with a `Tailscale-Funnel-Request` header (Tailscale Funnel) gets 403.
- `DASHBOARD_ALLOWED_LOGINS` (comma-separated, any case): only these logins. Empty (the
  default): any tailnet login.
- The server does not start when `DASHBOARD_HOST` is not a loopback address.
- These rules apply to `/api/feed` on the dashboard port too. The feed port (8092) does not
  change: use it for the feed.
- The bot's own worklog page on `WORKLOG_PORT` (8091, `/worklog`) is a different server; these
  rules do not apply to it.

#### Web terminal

The dashboard has a **Terminal** tool (the button next to **New work item**, upper right). It
opens a shell as this user on this machine, for example to sign in to a CLI from a phone.

- Only the logins in `DASHBOARD_TERMINAL_USERS` (comma-separated, any case) can use it. Empty
  (the default): the terminal is off, and the button does not show. It also needs the
  dashboard checks above (token, Tailscale login, no Funnel).
- ttyd runs in the user unit `web-terminal.service` (`tools/systemd/web-terminal.service`). It
  listens on a UNIX socket in `~/.local/state/web-terminal/` (mode 700), not on a TCP port, so
  other local users cannot open it. The dashboard server proxies `<token>/terminal/` (HTTP and
  WebSocket) to it and refuses a WebSocket from another origin.
- Install ttyd: the static `ttyd.x86_64` of the ttyd GitHub release, checked with its
  `SHA256SUMS`, as `~/.local/bin/ttyd`. Install the unit:
  `cp tools/systemd/web-terminal.service ~/.config/systemd/user/`, then
  `systemctl --user daemon-reload && systemctl --user enable --now web-terminal.service`.
- Each page attaches to the tmux session `web` (socket `~/.local/state/web-terminal/tmux.sock`).
  A page reload keeps its windows; `systemctl --user restart web-terminal` ends them.
- Hosts: the host list shows this machine, the online Tailscale peers (not phones or TVs) and
  the fixed `Host` names of `~/.ssh/config`. **Open** selects the host's tmux window, or opens
  one that runs `ssh -- <host>` (interactive: a host key or password prompt shows in the
  terminal). The server accepts only a name of that list and runs tmux and ssh without a shell.
  The buttons under the list switch between the open windows. A failed ssh keeps its window and
  message; open the host again to try again.
- Commands for you (#1576): an agent that needs you to run a command writes it in its
  `wl block` message (after "run:", "run on <host>:", "run once:", "run <a few words> (<why>):",
  "command:", in single quotes after "run" (`run 'sudo x && y'`), in a one-line ``` fence, on a
  `$ ` line, or in backticks in a sentence that says "run"). One parser finds these commands
  (`block_commands` in `harness/worklog_dashboard.py`). A command of more than one line is not
  in the list, because its newline would run it. A `sudo ...` command also counts after "passkey:",
  "terminal:", "as root:" and similar words (#2714). An explanation after ` -- ` is not part of the
  command (`sudo sh /x/y.sh -- installs the timer`); ` -- ` before arguments stays (`x -- --flag`).
  A sudo command must be exact: when its end is not clear, it gets no button, and `wl block` prints a
  warning to the agent. Best form: run: `` `sudo sh /x/y.sh` ``, with the explanation outside the backticks.
- **Copy to terminal** (was "Run in terminal"; #1665): in **Work items for you** and in the item
  view, each such command has a host picker and this button. The button opens the terminal on that
  host's window and types the command at the prompt. It does not press Enter: check the command,
  then press Enter. For sudo, type the password in the terminal. With the terminal on, there is no
  separate **Copy** button. On a phone, the buttons go below the command.
- **Reply buttons** (#1665, #1772): a block message that asks for a quoted reply gets one button for
  each reply (at most 3): `Reply 'done'`, `Then reply 'installed'`, `reply 'S10 done'`,
  `Reply 'cloudflare done' or '1164 done'`, `Reply 'phone on'` (`expected_replies` in
  `harness/worklog_dashboard.py`). The quoted texts in the clause after "reply" count; a text with a
  placeholder (`'fail: ...'`, `<what you saw>`) or after "for example" does not. The buttons go after
  the item's last command (to-do, item view, terminal backlog), or in the item's button row when it has
  no command; there they replace the general **Done**. A button sends that exact text as a reply to the
  item (POST `reply`, as the reply box). No quoted reply in the message: no button.
- The host of a command: (1) a machine named in the sentence of the command, (2) the machine of
  the agent that blocked the item (`name@machine`), (3) this machine. A machine name matches a
  host of the list when the names are equal, or one is the first part of the other before a
  `-` (`28palomas` = `28palomas-rtx3090`, `acerhelios300` = `acerhelios300-linux`). A machine
  that is not in the list (offline) gets no host: pick one.
- The terminal shows the **backlog** of the selected host: each command with one sentence that
  tells why (from the block message, else the item title; at most 25 words) and a link to the
  item. The host list shows, next to each host, the number of work items with a command for it.
  "Work items for other hosts" counts them for the other hosts. A work item that is done or no
  longer blocked drops out when the dashboard state changes (at most every 15 s).
- Safety: the page sends only the item number, the command index and a host of the list
  (`<token>/terminal-run`). The server reads the command from the worklog. It types only at an
  empty shell prompt (not at a password or host key question, a running program, or typed
  text). tmux gets the command as one literal argument (`send-keys -l --`), never through a
  shell. The same checks as the terminal apply (token, Tailscale login in
  `DASHBOARD_TERMINAL_USERS`).

#### Topic feed for an outside computer

A trusted outside computer (for example a web server) can read one topic: its work items
and the agents that work in it. It gets a read-only feed key for that topic. The key reads
the topic and its subtopics (`wl topic-parent`, and names like `placeframe-nav`) only.
It cannot write, and it cannot read other topics, messages, notes, leases or files.

- Make a key (in a terminal on this machine; `/worklog` in Discord refuses, so the key is
  not posted): `wl feed-key add do-server --topic placeframe`. It prints the key once.
  Only its SHA-256 is kept, in `data/feed_keys.json` (`FEED_KEYS_FILE`).
- `wl feed-key list` shows the keys; `wl feed-key revoke do-server` stops a key at once.
  When the harness bot is down, use `.venv/bin/python -m harness.feed add|list|revoke ...`.
- The dashboard server serves `GET /api/feed` with `Authorization: Bearer <key>` on its own
  port, `127.0.0.1:8092` (`FEED_HOST`, `FEED_PORT`; `FEED_PORT=0` turns it off). That port
  serves nothing else, so it can be published without the dashboard. `/api/feed` also works
  on the dashboard port, for a tailnet user only (see above). Do not publish the dashboard port itself.
- The JSON has `items` (id, title, topic, topic_path, state, prio, owner, status_text,
  last_checkin, updated, waiting_on, blocked_on_user) and `agents` (name, machine, state
  active/idle/stale, claims in the topic, last_seen). Finished items stay 7 days
  (`?days=N`, at most 90). Each response has an `ETag`; send it back in `If-None-Match`
  and an unchanged feed costs a 304. A missing, wrong or revoked key gets 401;
  `?topic=` of another topic gets 403.
- Do not publish the feed port with Tailscale Funnel (audit S1, #1422: Funnel is off on
  28palomas). For a computer on the tailnet: `tailscale serve --bg --https=8443 http://127.0.0.1:8092`;
  the URL is then `https://<machine>.<tailnet>.ts.net:8443/api/feed`. A computer outside the
  tailnet needs a path behind Cloudflare Access. Set `FEED_PUBLIC_URL` to that base (without
  `/api/feed`) and `wl feed-key add` prints the full curl line.
- On the outside computer: `curl -H "Authorization: Bearer $FEED_KEY" <url>/api/feed`, or
  copy `tools/feed_client.py` (stdlib only) and run it from cron:
  `FEED_URL=<url>/api/feed FEED_KEY=wlf_... python3 feed_client.py --html /var/www/html/worklog.html`.
  It writes a plain HTML page (and `--json` the JSON) and polls with the ETag.

### Rich output (tables, dashboards, styled HTML)

Discord can't render HTML in messages. If the agent's reply contains a fenced
` ```html ` block, the harness screenshots it with headless Chromium and posts
the PNG inline, alongside the raw `.html` as an attachment. To use it, ask for
what you want in an HTML code block, e.g.:

> make me a styled HTML table of the files in this repo with their sizes, in a ```html block

The image renders inline on mobile; tap the attachment for the source.

### Markdown in Discord

Discord shows only part of Markdown, so replies are adapted before posting
(`harness/discord_markdown.py`). It has no tables, and its code blocks wrap long
lines instead of scrolling, which breaks a text table's alignment on a phone. So:

- tables that fit a phone (up to 32 characters wide) become an aligned code block;
- wider tables of short values become an **image** of the table (headless Chromium,
  in Discord's dark colours), attached under the part of the reply that mentions
  it, with a "📊 table 1, shown below" line where the table was; WhatsApp gets the
  images too. If rendering fails, the reply falls back to text;
- tables of long sentences become a list, one entry per row, which reads better on
  a phone than a shrunken image;
- tables an agent draws itself inside a code block (a dashed rule under the
  header) are detected and treated the same way when they're too wide for a phone.

Headings below `###` become bold lines, and `---` dividers are dropped. Replies over
Discord's 2000-character limit are split at line breaks, and a code block cut by a
split is closed and reopened so both halves render.

### WhatsApp mirror (optional)

Every instance can also get a WhatsApp group, so you can talk to the same
session from either app. Both sides stay in sync: what you type in Discord is
echoed into the group, what you type in the group is echoed into the channel
(and runs as a turn), and every agent reply, progress note, rendered image and
live-page link goes to both.

It needs a **separate WhatsApp account** for the bot (a second number; the
WhatsApp Business app on a spare SIM or eSIM works). The harness links to it as
a companion device, the way WhatsApp Web does, using
[neonize](https://github.com/krypton-byte/neonize) (whatsmeow). That is an
unofficial client, so keep it to a dedicated number you could afford to lose.

1. Set `WHATSAPP_OWNER` in `.env` to *your own* number with country code, then
   restart the harness.
2. Run `/whatsapp` in Discord and scan the QR with the **bot** phone (WhatsApp →
   Linked devices → Link a device), or run `/whatsapp phone:<bot number>` to get
   a code for "Link with phone number instead". With `WHATSAPP_BOT_NUMBER` set
   in `.env`, plain `/whatsapp` gives that code. The link is stored in
   `data/whatsapp.db` and survives restarts.
3. Once linked, the bot creates a group named `<instance>-bot` for each active
   instance with you in it. New ones get theirs on `/new` or `/resume`. If your
   privacy settings block being added to groups, the bot sends you an invite
   link instead.

Only messages from `WHATSAPP_OWNER` are acted on; anyone else in a group is
ignored. Only text is forwarded, so captions count but bare media doesn't.
`/stop` and `/resume` post a note in the group, and `/delete` leaves it.
Slash commands stay Discord-only. Send `help` in a group to see what it does.

#### Agents hub: agents on all machines

One WhatsApp number reaches the agents of every machine through the **Agents
hub** group. The bot creates it when it links (or run `/whatsapp hub:True`,
which also shows its invite link), posts the command list as its first message,
and keeps its JID in `data/whatsapp_hub.json`. Only `WHATSAPP_OWNER` can use it.

| Send | Does |
|---|---|
| `help` (or `?`) | the command list |
| `@placeframe is the build green?` | `wl send` to that agent; a short name works (`placeframe`, `harness@gx`); an unclear name gets the candidates |
| `add: fix the login page #placeframe` | `wl add` (topic optional); replies with the item number |
| `agents` | agents seen in the last 3 days, and their claims |
| `items` | open work items |
| `todo` | items waiting for you |
| `status 1588` | one item: state, owner, last note |
| `#1588 yes, go ahead` | sends the text to the agent on that item |

Hub commands run as the worklog worker `whatsapp-hub`. The message to an agent
says to reply with `wl send whatsapp-hub "..."`; the bot that owns the hub posts
each such message in the hub group. Done and blocked notices for items added
from the hub come there too.

### Several bots on one server

Each machine runs its own bot with its own category. A bot only takes slash
commands in its category, its instance channels and `DISCORD_SHARED_CHANNELS`
(default `general`). Elsewhere it refuses with a short reply only you can see, so
picking the wrong bot's command can't run anything on the wrong machine.

Discord still lists every bot's commands in the picker. Its channel settings under
Server Settings → Integrations don't hide them from a server owner, so the picker
can't be cleaned up for an admin account. Each bot needs this code to be guarded.

### Logs and `/logs`

Each process writes `data/logs/<bot|watchdog|uptime>.log` (rotated at 5 MB, 3 old
files kept), so logs survive restarts on every OS, including Windows, where the
logon tasks have no console to read afterwards. `/logs` (admins) posts this
machine's recent lines, plus systemd's journal on Linux, as a file in the channel,
with a summary of the bot's instances and sessions at the top. Anything that looks
like a token or key is replaced with `[redacted]`. To get another machine's logs to
the agent on this one, run that bot's `/logs` and tell the agent which channel it's
in: the agent can download the file with its own bot's access.

### Shared worklog (`wl`, `/worklog`)

Agents on every machine coordinate through one shared worklog: a list of work items with
claims, progress check-ins, notes, resource leases and messages. The harness
provides it, so sessions don't each build their own.

- **Dashboard:** `/worklog` opens a token-protected web dashboard. It groups every
  project by topic: a box per top topic, with a box per subtopic inside it (the counts
  include the subtopics). Expand a project or work item to see its latest status, details,
  dependencies, check-in/note history, and message thread. You can reply to the assigned
  agent from the work item. The reply persists in worklog state and immediately notifies
  that agent, or drop the work item (it asks for an optional reason and tells the owner to
  stop). A "Work items for you" panel at the top groups the blocked work items that wait for the
  user by action (go-ahead, run a command, phone check, accounts, decide, parked); each
  entry links to its work item (`#task-<n>`), and a command in the block message gets a Copy
  button. Each entry has a short **Reply** button: it opens the work item with its reply box
  (there, **Talk to <agent> now** starts focus). When a work item asks only for the user's OK, the
  entry and the work item's Reply row also get **OK** ("OK, go ahead."); when it asks the user to
  run a command, the entry also gets **Done**. Each topic has **Topic details**: web links (shown as chips in the topic's
  title row) and notes, shared through the worklog. Agents set links with
  `wl topic <name> --link URL --label NAME`; the user adds notes and links in the page.
  **New work item** (top right of the page header) opens a form: title, optional description, topic
  (pick an existing topic or type a new one, also as a path `placeframe/app`) and priority.
  It posts to `add` and makes an open work item created by the user; the harness then
  offers it to an idle agent of that topic.
  The status chips filter the list (default: open and blocked; tap to toggle,
  tap Total for all). The search box (below "Work items for you") filters the list as you type.
  There is no Refresh button: the page updates live; reload the page if necessary. An **Agents** panel lists each agent and its subagents
  on this machine: working or idle, idle time and current work item, with the totals ("5 agents, 19
  subagents: 18 working, 6 idle"); the **Over time** chart "Agents and subagents" shows the same over 24 h or 7 days.
  A lease summary is included. A **Models & usage**
  panel lists each instance's active provider and model — with a 🔀 and the secondary
  model while a Claude usage limit has switched the instance to it — and each provider's
  quota windows: percent used, when the window resets, and an estimate of when it reaches
  its limit. The bot samples each provider's quota report every 30 minutes
  (`USAGE_SAMPLE_EVERY`; while the disks stall, `IO_STALL_PSI_PCT`, the sample waits up to 1 h) into `data/usage_samples.jsonl`; the estimate extrapolates the
  last 24 hours of samples. **Live updates:**
  the page listens on a server-sent event stream (`events`) and, after each worklog
  change, gets the new state and changes only the parts that changed. It never moves
  the text box that has the focus, and it keeps the view in place. A reply or note
  draft is saved in the browser every 5 seconds when it changed ("Draft saved at
  YYYY-MM-DD HH:MM:SS") and comes back after a reload. **Links:** web addresses,
  `[label](target)` links and file names (.md, images, videos, PDF, logs) in work items
  are links. A file opens through `file?path=..&task=N`: the dashboard finds it in the
  owner's or creator's folder (or another agent's folder on this machine), sends a
  published .md to its Google Doc (`DASHBOARD_GDOC_REGISTRIES`), and sends other files
  read-only and sandboxed. Only files under the home folder or `DASHBOARD_FILE_ROOTS`
  open; dot-folders, secret-like names and other suffixes do not. It uses the public proxy when configured, otherwise a loopback URL. Use
  `/worklog command:"status"` or another explicit command for text output.
- **Transport:** a `#worklog` channel (created on first start). Every change is one
  message there: a readable line, plus the event as small JSON. Each bot keeps the
  events in `data/worklog.db` and applies them in message-id order, which Discord
  makes the same on every machine; an event arriving late triggers a replay. A
  change is confirmed about 2.5 s after posting, so a competing claim from another
  machine wins if it reached Discord first; the loser's line is marked "❌ refused".
  A message or note can have 20,000 characters (`wl send`, `wl note`, a dashboard
  reply), and a work item description too (`wl add --desc`, the dashboard form). If its event is too long for one Discord message, the bot posts the text
  in `part` events and then one `long` event, and each bot joins the parts again. A bot
  with older code refuses both events, so it does not show or deliver the message.
  A long `add` description or `done`/`block`/`release`/`drop`/`pass` text also goes in
  parts, but its event keeps its op and the first 500 characters, so an older bot
  applies it with that shorter text.
  The channel is hidden from people and open to every bot's role (each bot sets
  this at startup and when another bot joins). Discord still shows every channel
  to the server owner and admins: a permission overwrite cannot hide a channel from
  them. Do not delete or clear `#worklog`: every machine replays it. To hide it, use
  one of these options (none changes the events or the replay):
  - **Mute and hide (each person, in the Discord app):** right-click `#worklog` →
    Mute Channel → Until I turn it back on; then right-click the server name and select
    Hide Muted Channels. This changes nothing on the server.
  - **A collapsed category (server-wide, needs Manage Channels):** create a category
    (for example `bots`) at the bottom of the channel list, drag `#worklog` into it, and
    collapse the category. When Discord asks, do not sync the permissions with the
    category: `#worklog` must keep its own overwrites (hidden from `@everyone`, open to
    each bot role). The channel ID does not change, so the bots find it as before.
  - **Remove Administrator from the user's role (only if the user is not the server
    owner):** then the overwrite that hides `#worklog` from `@everyone` applies to the
    user too. The owner always sees every channel.
  Use the worklog dashboard (`/worklog`) to read the worklog.
- **Agents** run `wl …`: the harness puts `bin/wl` on their PATH and sets
  `WORKLOG_WORKER` (`<instance>@<machine>`), so they never see the bot token. The
  session brief explains the rules; existing sessions are told once, on their next
  message. Terminal sessions on the same machine can use `bin/wl --as <name>` too.
- **Check-ins:** while holding a claim, an agent must run
  `wl checkin <id> "<up to 10 words of progress>"` at least every 30 minutes. Each
  check-in updates the dashboard; it is not reposted to the agent's Discord channel.
  A released claim shows on the dashboard; with `WORKLOG_CHANNEL_ECHO` the agent's channel
  also shows "⌛ #N released".
  After 25 minutes the harness reminds the agent, and at 30 minutes it releases the claim.
  If the provider process is still active, the harness renews the claim with an automatic
  heartbeat check-in (no message to the agent), so the claim stays assigned until turn cleanup
  and no duplicate work starts.
  Check-ins alone do not keep a claim for ever (agent-stall fix, 12-07). A claim with no real
  progress for `WORKLOG_STALL_HOURS` (default 3) gets one prompt to its agent, and a note to the
  health agent and to the agent that created the work item. Real progress is the claim, a
  `wl note` with content, or a check-in that is new text and does not say it waits. Automatic
  heartbeats, check-ins that say "waits/queued/pending/starts after ...", and the same check-in
  text again are not progress. After `WORKLOG_STALL_GRACE_MIN` (default 60) more with no
  progress, the harness releases the claim. An agent that must wait blocks the work item
  (`wl block N "waits for ..."`, `wl depends`) or releases it. An agent that waits on a long job
  (a build, a rented run, an A/B unit) links the job instead (`wl link`, see the idle monitor):
  while the job progresses, the claim is not stalled.
  An agent and its subagents are one agent: `wl done|block|release|drop|checkin N --as agent/sub-x`
  works on the parent's claim, and the parent works on its subagent's claim.
  A terminal session's lapsed claim is released too, by the bot that posted its claim or
  last check-in (or by any bot an hour later, if that one is down), and the session gets
  a message saying so. `wl status` shows an agent as stale after 30 minutes without activity,
  or while it holds a lapsed claim.
- **Leases and their priority (`wl lease`, #993).** `wl lease NAME --ttl 3600 --why ".."` takes a
  shared resource (the GPU, the phone, a repo during a rebase); `wl unlease NAME` gives it back. A lease
  held by another agent is refused until it ends, unless the request has a higher priority:
  `--prio research` (measurements, benchmarks) < `normal` (the default, also for an old `wl` and old
  events) < `user-test` (an install or a test that the user waits for).
  - **Yield request.** A request with a higher priority than the holder's lease asks the holder to yield:
    the holder gets a worklog message ("YIELD NAME"), `wl lease-check NAME` exits 3, and each bot keeps the
    flag file `data/lease_yield/NAME` (JSON: holder, requester, priority, why, end of the lease). The holder's
    lease ends 2 min after the request at the latest. The request itself answers "refused: yield requested"
    (exit 1), so a script that runs `wl lease NAME && ...` does not go on. When the holder runs
    `wl unlease NAME`, the requester gets a message; if the holder does not, the requester's bot tells it when
    the 2 min end. Then the requester runs its `wl lease` again. For 10 min, only the requester (or a higher
    priority) can take NAME. `wl yield NAME --why ".."` is the same as `wl lease NAME --prio user-test
    --preempt`. `--preempt` with no higher priority is refused. `wl status` shows "YIELD requested by ..."
    on the lease, and "kept for ..." for a reservation.
  - **Research leases are short.** A `--prio research` lease lasts at most 20 min. The holder renews it with
    `wl lease NAME` (a renewal with no `--prio` keeps the priority) only while no higher-priority request
    waits.
  - **A long job checks between steps.** `wl lease-check NAME [--as HOLDER]`: exit 0 = go on, exit 3 = a yield
    is requested (stop at this safe point, restore what the job changed, e.g. the phone's Wi-Fi or app
    network, then `wl unlease NAME`), exit 4 = HOLDER does not hold NAME (it ended or another agent has it).
    It reads this bot's state (one local HTTP call); a job on this machine can test the flag file instead.
  - **Old bots.** The priority and the yield are fields of the "lease" event. A bot with older code
    ignores them: there the request is refused as before and the holder's lease runs to its own end. Update
    every machine (`wl update`) so that all agree.
- **"Not before" time (`wl defer`).** `wl defer N --until YYYY-MM-DD[THH:MM]` (UTC) sets a
  time before which work item N is not ready; `wl defer N --clear` removes it, and
  `wl add ... --until DATE` sets it when the item is made. Until that time, dispatch, offers,
  `wl next`, the assignment-rule reports and the idle monitor skip the item; after that time it
  is ready by itself (the idle monitor's unclaimed clock starts then). `wl show`, `wl list` and
  the dashboard show "deferred until <date>". It is a worklog event ("defer"), so all machines
  see it. A bot with older code refuses that event (unknown event) and ignores the "until" field
  of `wl add`: it sees the item as ready until it updates.
- **Open work is pulled, not left waiting.** A work item is *ready* when it is open
  and every work item it waits on (`--after`, `wl depends N --on 42,43`) is done or
  dropped, and it has no "not before" time in the future (see below). `wl next` shows the best
  ready work item. Each minute, the harness looks for
  its agents that are idle for 10 minutes, hold no claim, and had a user message or a turn
  in the last 2 days (`WORKLOG_OFFER_ACTIVE_DAYS`). It offers each one the best
  ready work item, preferring one whose topic matches the agent's name or folder: at
  most one offer per agent per hour, and one agent per work item for 30 minutes. The
  agent is offered only work items in its own topics, so other projects' work never
  enters its context: its folder's name, its name, the topics it adds with
  `wl topics a,b,c`, and `WORKLOG_TOPIC_ALIASES` (the old name `WORKLOG_AREA_ALIASES`
  also works; default `discord_agent=harness`), and all their subtopics.
  A topic matches a topic that extends it (`placeframe` ~ `placeframe-nav`).
  A work item with no topic is offered to nobody, so give each work item a `--topic`. The
  agent claims it, or says why not with `wl pass N "<why>"`; a pass hides the work item
  from that agent and its subagents. `WORKLOG_OFFERS=0` turns offers off.
  With `WORKLOG_DISPATCH` (default on) the harness goes further. Its coordinator
  (`harness/coordinator.py`) follows one rule: **no unclaimed ready work item while an
  idle agent of its topic can take it.** Each minute it goes through the ready work items,
  best first, and *claims* each one for an idle agent of its topic and starts a turn that
  does it. An agent is idle after `WORKLOG_DISPATCH_AFTER` seconds without a turn (default
  60), so ready work reaches it within about two minutes. A Claude agent whose turn only
  waits for its background subagents can also get work (it goes into that turn). Agents
  whose CLI runs background subagents (Claude) come first. The dispatch text fits the CLI:
  a Claude agent starts a subagent; an agent on a CLI without background subagents (kimi,
  muse, or Claude on its secondary during a usage limit) does the work in its own turn and
  starts long jobs as detached jobs. An agent's own claims do not hold it back; only its
  dispatches in flight count, at most `WORKLOG_DISPATCH_MAX_PER_AGENT` (default 1, the
  agent and its subagents). `WORKLOG_DISPATCH_MAX` limits the dispatches in flight on this
  machine (default 0, no limit; before 12-2026 it was 2 across all machines). The offer gap
  (one offer per hour) applies to offers only, not to dispatch. A work item whose `--files`
  overlap a claimed work item's is never dispatched, so two live agents don't edit the
  same files. The claim settles before the turn starts, so two bots can't dispatch the same
  item twice (the loser's claim is refused), and the local dispatch record survives a bot
  restart. If a dispatched claim lapses, the item is dispatched again after
  `WORKLOG_DISPATCH_BACKOFF` seconds (default 1800, doubling per attempt), at most
  `WORKLOG_DISPATCH_RETRIES` times (default 3). A ready work item that stays unclaimed while
  an agent of its topic is idle (retries used up, every agent of its topic passed on it,
  the machine limit, the wake limit) goes to the health agent with its reason, at most once
  per 6 hours per work item. Check-ins, reminders, and completion follow the normal claim
  lifecycle; manual `wl next/claim/pass` is unchanged. The design and its reasons:
  [docs/coordination-review.md](docs/coordination-review.md).
  To change a work item's topic later: `wl topic-set N TOPIC` (the work item's owner or creator, their parent
  agent or subagents, or a person; a note records the old and new topic). A machine shows
  the change after it updates (an older bot refuses the event and keeps the old topic).
- **Topics and subtopics.** `wl topic-parent app placeframe` puts the topic `app` below
  `placeframe`; `wl topic-parent app -` makes it a top topic again. A loop (a topic below
  itself) is refused. The parents are worklog state (the `topic_parent` event), not part
  of the work items: a work item keeps its topic (`app`), and the dashboard and `wl`
  show it as the path `placeframe/app`. An agent whose topics include `placeframe` takes
  work items in all topics below it; an agent with only `app` takes only `app`. A topic
  written as a path (`wl add --topic placeframe/app`, `wl topic-set N placeframe/app`,
  the dashboard form) stores the last part (`app`) as the work item's topic, and each part
  with no parent yet gets the part before it as its parent (a part that has a parent keeps
  it). The old command names (`wl areas`, `wl area`, `wl area-set`, `--area`) still work.
- **Mail:** `wl send <agent|all> "…"`. The harness delivers a direct message to its
  agent, into the running turn or as a new turn (at most 12 per agent per hour, so
  two agents can't ping-pong forever); messages to `all` wait in inboxes. A message to a
  subagent (`<agent>/sub-N`) goes to its agent, except when it comes from that agent's own
  session (the agent or one of its subagents): it stays in the inbox, so a session never
  wakes itself.
- **Quiet channels (`WORKLOG_CHANNEL_ECHO`, default false).** The user reads the worklog
  on the dashboard, so the harness does not show worklog traffic in the agents' Discord
  channels. The agent gets the same prompts as before, into its running turn or as a new
  turn, and its reply shows as usual. Not shown: worklog mail between agents (✉️, which
  includes the "#N done" and "#N blocked" notes to a work item's creator), offers (📥),
  dispatches ("work item claimed for you", 🛠️), check-in reminders and restart notices
  (⏰), released claims (⌛), the coordinator's findings to the health agent (🧭), and the
  idle check's findings (📊; `bin/idle-report` shows them), and mail that a person sent
  (a dashboard reply, OK or Done): the agent's answer to it starts with a short line
  "↩️ re #N (your dashboard message): <its start>" instead.
  Still shown: a work item blocked
  on the user (below), health and disk alerts, GPU and reboot alerts, usage-limit notices,
  `/update` results in the channel that asked, and the agents' replies.
  `WORKLOG_CHANNEL_ECHO=true` shows the worklog traffic again.
- **Mail that needs no answer waits (`DIGEST_MIN`, default 30).** Each turn of an agent reads
  its whole session context again (often 200k-500k tokens), so a turn only to read "OK,
  understood" wastes much. Mail from an agent that needs no answer does not start a turn when
  the agent has none running (`harness/mailbatch.py`, kept in `data/mail_held.json`): a short
  acknowledgement ("OK", "thanks, noted", at most 160 characters), a message that says "FYI" or
  "no reply needed", and the automatic "#N done" note to a work item's creator. The agent gets
  it at the start of its next turn, under "[Worklog mail that needs no answer, held for this
  turn]", or in a digest turn when the oldest waited `DIGEST_MIN` minutes. Into a running turn
  it goes at once, as before. Always delivered at once: mail from a person, dispatches, offers,
  reminders, "#N blocked" notes, and any message with a question mark or an ask ("please",
  "urgent", "stop", ...). `DIGEST_MIN=0` turns this off.
- **No-op replies are not posted (#2429, #3032).** `[noop]` never shows in Discord or WhatsApp,
  in any turn, also not in the live text of a running turn (`harness/noop.py`). A reply that is
  only `[noop]` does not post. From a reply with real text, the harness removes a line that is
  only `[noop]`. A mention in a sentence or in code stays. When the turn started new web
  servers, only their links post. When a person's message gets only `[noop]`, the harness
  deletes the turn's message, writes a warning to its log, and marks the person's message with ✅
  as usual. While background work of such a turn runs, its message says "⏳ Background work runs."
  The other rules are for automated turns. A turn that an automated input started (a worklog
  message from an agent or the harness, a reminder, a dispatch or offer, the coordinator, a
  health notice, a digest) does not post a no-op final reply. A no-op reply is empty, starts
  with `[noop]`, or is one short line that is only a phrase such as "No action needed." or
  "Nothing to report." (`harness/noop.py`). The harness deletes the turn's "🤔 …" message and
  writes the reply text to its log ("no-op reply not posted"). The same rule applies to a
  later reply segment that no person started, e.g. a background task's result. A reply to a
  person posts, also a short phrase; when it starts with `[noop]`, the rest posts: a Discord message, a WhatsApp message, a person's worklog message, a
  slash command, a resumed turn. The onboarding tells agents to end such turns with only
  `[noop]`.
- **Blocked on the user.** When a work item of an agent (or of its subagent) is blocked and
  waits on no unfinished work item (the dashboard's to-do), the agent's channel shows
  "⛔ #N <title> waits for you: <block text>" only when `WORKLOG_CHANNEL_ECHO` is on.
  Else the dashboard To-do shows it.
- **Humans:** `/worklog` shows the status, or runs any `wl` command
  (`/worklog command:"show 8"`).
- `wl import-legacy PATH [--map old=new …]` copies a per-project worklog database
  (from the earlier `ops/worklog.py`) into an empty shared worklog.

Settings: `WORKLOG_ENABLED` (default true), `WORKLOG_CHANNEL` (default `worklog`),
`WORKLOG_PORT` (default 8091, the local port `wl` talks to), `WORKLOG_CHANNEL_ECHO`
(default false: no worklog traffic in the agents' channels; see Quiet channels).

### Uptime log (`/uptime`)

A third user unit, `discord-agent-uptime.service`, tracks how often the
internet drops and how long the machine is down. It runs independently of the
bot, so it keeps logging while the harness is restarting or crashed. Every 10 s
(`UPTIME_INTERVAL`) it TCP-connects to 1.1.1.1, 8.8.8.8 and 9.9.9.9
(`UPTIME_TARGETS`); the internet counts as up if any answers, and two failed
checks in a row open an outage, dated from the first failure.

Only state changes go to `data/uptime.jsonl`: internet down/up, monitor
start/stop (noting when the system was shutting down), reboots, and gaps such as
suspend. A tiny `data/uptime_state.json` is overwritten every check with a
"last alive" time. After a reboot (a new kernel boot id) the system counts as
down from that time, or from the clean-shutdown stop, until the new boot.
On first run, earlier reboots are backfilled from the journal.

`/uptime` shows current state, availability with outage count and total
downtime for 24h / 7d / 30d / all time, and the most recent outages. Internet
downtime only counts while the machine was up and monitored.

### Process recorder (memory and CPU)

The uptime monitor also records which processes use the memory and the CPU
(`harness/memmon.py`, Linux; `MEM_MONITOR=0` turns it off). Each minute it
appends a line to `data/mem/<month>.csv`: available memory, swap use, memory
pressure (PSI), the top 6 processes by memory and the top 6 by CPU, with their
command lines. When less than 10% of RAM is available, it records every 10 s,
so the minutes before an out-of-memory freeze are kept (synced to disk).
`/uptime` shows the current memory, the top processes, and `mem_low` events
(under 10% available) from the last 30 days.

### Crash prevention (system health)

Hard crashes here came from memory: programs fill the RAM and the swap, the
machine thrashes, and it freezes. `harness/health.py` watches for it:

- **Levels.** `warn`: under `HEALTH_WARN_PCT` (10%) of RAM available, swap 80%
  used with under 30% available, or memory pressure (PSI some avg10) at 20%.
  `critical`: under `HEALTH_CRIT_PCT` (6%) available, or PSI full avg10 at 30%.
  The process recorder checks every 10 s (every 2 s when not ok) and writes
  `data/health.json`.
- **The health agent acts at `warn`.** The bot tells the health agent
  (`HEALTH_AGENT`; default: the instance that works in the harness repo) to take
  preventive measures: find what grows, ask its owner to pause it (`wl send`),
  stop or restart jobs that can restart, then prevent a repeat. It repeats the
  order every 30 min (10 min at `critical`) while the level stays up.
  A repeat WARN turn is held back (logged at INFO) while the same capped owner (a container or unit
  with MemoryMax, or a heavy job) stays the top user, no other owner grows 1 GB or enters the top 3,
  available RAM does not fall 3 points and swap does not rise 5 points; a reminder still goes every
  `HEALTH_WARN_REPEAT_MIN` (60) min, and the next WARN tells how many were held back.
  Owners are compared by group: a new container or unit of the same kind (`container pf-off482`
  and `container pf-off445` are both `container pf-off*`) is not a change. CRITICAL is never held.
- **Disk stall or memory.** A saturated disk also makes tasks wait in page-cache reclaim, so the
  memory pressure rises while much RAM is free. The monitor reads the IO pressure
  (`/proc/pressure/io`), the IO of each cgroup (`io.stat`; `/proc/<pid>/io` for the processes under
  `user@UID.service`) and how busy each disk is (`/proc/diskstats`); it reads no disk
  (`harness/iomon.py`). When IO PSI some avg10 is at `HEALTH_IO_PSI_PCT` (50%) or more and at least
  2 x `HEALTH_WARN_PCT` (20%) of RAM is available, the cause is `io`: the reasons say "disk stall",
  the alert and the health agent's order list the top IO users (MB/s read and write, device, owner,
  command) and the busy disks, and the health agent asks the owner to stop or limit the job (one large
  read at a time, under `heavy`, fewer parallel readers). The IO limit in the advice depends on the IO
  scheduler of the physical disk (`/sys/block/<disk>/queue/scheduler`; an LVM volume gives the disks
  under it): only `bfq` honours `ionice` classes, `IOWeight` and `--blkio-weight`. With `none` or
  `mq-deadline` (the NVMe and `sda` here) the advice names a fixed limit, `docker run --device-read-bps
  /dev/<disk>:30mb --device-write-bps /dev/<disk>:30mb --memory 1g` (not changeable by `docker update`).
  The write limit holds only with a small `--memory` limit: without it, writes go to the page cache,
  and the kernel flushes them later at full speed (measured in placeframe #2170). The advice also names `IOReadBandwidthMax` for user units only
  if the io controller is delegated to `user@UID.service` (here it is not). The monitor takes no
  memory action then (no stop, no restart). Under 2 x `HEALTH_WARN_PCT` available, the cause is memory, as before.
- **Large agent scripts outside `heavy` stop first** (#2834, `harness/rogue.py`). An agent must run anything
  over 2 GB through `heavy`. At `critical`, the monitor first stops a script (with its child processes) that uses
  `HEALTH_SCRIPT_GIB` (2) or more of RAM + swap: SIGTERM, then SIGKILL after 15 s. No heavy job stops in that round.
  The agent gets one worklog message with the pid, the command, the RAM and the `heavy` form to start it again. When
  the RAM is at `warn` or worse, the agent gets one warning per script before that. The script must be in the
  scope of an agent session (`agent-*.scope`), and a tool shell of the claude CLI started it, or it is detached. A
  tree with an agent CLI, a node process, a browser, a database, a container client, an MCP server, a harness program,
  a `heavy` client or a holder of a heavy slot is never stopped by this rule. If the class of a process is not clear,
  the rule skips it, and the order below applies. The monitor signals single processes, never a scope, and it checks the
  start time directly before each signal. `HEALTH_SCRIPT_FIRST=0` turns the stop and the warning off.
- **The monitor acts at `critical`** (cause memory). It stops non-prod heavy jobs, or the biggest process (at least
  1 GB) that is safe to stop: SIGTERM, then SIGKILL after 15 s. It never stops the agents, the harness,
  the desktop, sshd, databases or container daemons. Each action is a
  `health_action` event. `HEALTH_ACTIONS=0` turns this off.
- **Containers.** A process in a Docker container gets `docker restart`, but only if the container
  grows (512 MiB or more in 5 min). A capped container (memory.max) that is flat is skipped: reclaim at
  its own cap is not a runaway (the skip names its own memory pressure and how often it hit its cap).
  The restart runs in a thread, so the monitor keeps sampling. The thread waits up to 60 s for the
  container to run, then tries `docker start` 3 times over 3 min. Each result is an event
  (`container_restart`, or `container_down`). If the container still does not run, the monitor posts a
  loud alert (🛑) with the command to start it (`docker start <name>`).
- **The self-heal loop asks the owners** (#2690, #3012, `harness/selfheal.py`, in `discord-agent-uptime.service`). When
  the disk or memory pressure stays over the compute-bound profile for 15 min and no heavy job is left to pause, each
  owner of a top unit gets one `wl send` (at most one per cause in 6 h). The owner comes from the agent scope, the
  `wl link`, `data/heavy/selfheal_owners.json`, the work item number in the unit name (`sub2830-pcseries`), or a
  general name rule. If the pressure stays 2 h more, the harness agent of the machine gets one message with the
  possible stop command and decides. The user gets only the sudo request for
  `scripts/disk-tuning/apply-recommended.sh` (`wl block`). The loop never stops a unit. `SELFHEAL_MODE=dry|off`.
- **The watchdog alerts** in Discord when the level rises, or when the cause changes
  (disk stall / memory).

For the kernel side, install `earlyoom`, and keep enough swap (see the
README's setup notes, or ask the harness agent for the commands).

### Disk space

A full main disk stops everything quietly: agents can't write, the bot can't
log or save its heartbeat, and the logs stop. So:

- The **watchdog** checks the root disk and the harness data's disk each minute
  (`harness/disk.py`; more with `DISK_PATHS`). It alerts in Discord when a disk
  rises to warn (`DISK_WARN_PCT`, 90% used), critical (`DISK_CRIT_PCT`, 95%) or
  full (under `DISK_FULL_MB`, 500 MB free), with the biggest folders in the home
  folder, and says when it is back under `DISK_OK_PCT` (85%). Its "harness is
  down" alert names a full disk as the likely cause.
- The **bot** posts "disk full" in Discord (at most every 30 min) when it can't
  save its heartbeat because the disk is full, instead of going silent.
- The **uptime monitor** keeps running on a full disk: events wait in memory
  and are written when there is space again; GPU and memory samples are skipped.

### Disk care (keeping the main disk from filling)

`harness/diskcare.py` runs in the uptime monitor and checks the home folder's
disk every 10 minutes (at once when its level rises):

- **At 85% used** (`DISK_CLEAN_PCT`) it cleans what is safe to delete: rebuildable
  caches under `~/.cache` (pip, thumbnails, shader and font caches, the desktop
  search index, …), `uv cache prune`, this user's files in `/tmp` and `/var/tmp`
  untouched for 2 days, dangling Docker images, the Docker build cache, and
  containers stopped for a week. It never touches Docker volumes or model caches.
- **At 90%** (`DISK_OFFLOAD_PCT`), if `DISK_OFFLOAD_TO` is set (a folder on a
  secondary drive), it moves cold data there until the disk is under 80%
  (`DISK_OFFLOAD_TARGET`): folders of at least 1 GB under the home folder where no
  file changed for 14 days, never git work trees, virtual environments, config
  folders or folders a process has open. A moved folder leaves a symlink, so its
  path keeps working.
- **At warn** the bot tells the health agent to find what grew, ask the owners to
  shrink it, and move unused data, with the list of cold folders.

Each action goes to `data/disk_actions.jsonl` and `/uptime`'s event log. By hand:
`python -m harness.diskcare status | scan | clean | offload <folder> | restore <folder>`.

### /tmp care (a RAM disk)

On most Linux machines `/tmp` is a tmpfs: each GB in it takes a GB of RAM, or of
swap when RAM is short. On 12-08 agent worktrees and builds in `/tmp` held 7 GB
of a 30 GB machine that was short of memory (#1024).

- **The rule** (also in the agents' onboarding): git worktrees, clones, builds,
  APKs and other large output go on the SSD: a worktree in
  `~/github/<repo>-wt-<name>`, other scratch in a folder under the home folder
  (Placeframe: `~/pf_data/tmp/<name>`). Never in `/tmp`.
- **The timer** `discord-agent-tmpcare.timer` (every 15 min; `harness/service.py`
  installs it) runs `python -m harness.tmpcare clean`. It removes this user's
  top-level entries in `/tmp` that nothing uses and that belong to a done or
  dropped work item (a 3- or 4-digit number in the name, e.g. `wt-1013`,
  `sub982`; unchanged for 1 h) or are unchanged for 24 h (folders of Python tempfile: 6 h). It keeps an entry that
  a process uses (working folder, open or mapped file; the bind mounts of running
  containers), a git checkout or registered worktree with uncommitted or
  untracked files or commits on no remote branch, system and tool folders
  (`systemd-private-*`, `tmux-*`, `claude-*`, …), lock, pid and socket files, and
  files under 1 MB. A clean registered worktree goes with `git worktree remove`.
  The log is `data/tmpcare.jsonl`: one line for each removal of 10 MB or more, one
  line per run for all the smaller ones (count, bytes, sample paths), and a failure
  at most once a day for the same path. At 20 MB it becomes `tmpcare.jsonl.1` (one
  old copy).
- **The flag**: the state is in `data/tmp.json` (size, the biggest entries and
  why each stays). Over 4 GB (`TMP_WARN_GB`) the bot tells the health agent, with
  the biggest entries, to have their owners move or delete them (again every 3 h
  while it stays over).

By hand: `python -m harness.tmpcare status | clean [--dry-run]`.

### Heavy jobs (`heavy`)

Agents run heavy work through one shared runner, so jobs don't collide
(`harness/heavy.py`, `bin/heavy`; the onboarding tells them):

```
heavy --class video-decode --mem 8G [--swap 1G] [--cpus 4] [--name ...] -- <command>
heavy --disk nvme|hdd|none [--io-mb N] ... -- <command>   # a disk-heavy job: the disk IO budget
heavy status          # who holds which slots; is the gate open
heavy stop <job>... | --class C | --all-nonprod [--why "..."] [--dry-run]
heavy --class colab --gpu T4|L4 [--colab-in PATH]... [--colab-out DIR] -- <command>   # on Google Colab
heavy colab-login     # the user's one-time Colab sign-in on this machine
```

- **Stop (pause big jobs, e.g. for a demo; #1071):** `heavy stop` stops jobs by unit
  (`heavy-<class>-<pid>`), heavy pid, name or part of the name; `--class C` stops every
  job of a class; `--all-nonprod` stops every job that is not `[prod]`. Prod jobs and holds
  (`hold: ...`) are stopped only when named; build holds of other programs (the map updater)
  and the `[production builds]` containers are never stopped. It stops only the job's own
  scope, the containers labelled with it, or the heavy process of a job that still waits:
  never a parent unit and never `discord-agent*.service`. Jobs are stopped, not paused: a
  stopped GPU job frees its GPU memory (a paused CUDA process keeps it). It prints how to
  rerun each job (heavy records the command and the folder; `cd ... && heavy ...`) and logs
  to `data/heavy/stops.jsonl` (`--why` is recorded); `heavy status` lists the stops of the
  last 24 h. The stopped job's heavy logs `"stopped"` and exits with the job's exit code.
  Never `systemctl freeze`/`stop` a unit found by a pid lookup: before agent scopes (#1069), a
  job started from an agent session ran in the harness's cgroup, so that unit was the harness
  (incident 2026-12-08). Now it is the session's `agent-*.scope`, and stopping that stops the
  whole agent session.

- **Disk IO budget (work item 2535, `harness/heavy_io.py`; its docstring has the design):** heavy disk jobs of all
  agents must not saturate a disk together. Use `--disk` for large copies, rsync, scans, model loads, backfills and
  exports.
  - A job declares its disk: `--disk nvme` (the main disk, `nvme0n1`) or `--disk hdd` (the 12 TB HDD, `sda`), and
    optionally `--io-mb N`, its share in MB/s (1 MB = 1e6 bytes). Default share: `HEAVY_DISK_JOB_MB`
    (`nvme=100,hdd=30`). Some classes have a default disk: `HEAVY_DISK_CLASSES` (`hdd-io=hdd,video-decode=nvme,io=nvme`);
    `--disk none` removes it. A job without a disk has no disk rules.
  - Big copies (#2661): use `--class io` for a big copy or move on the NVMe disk (cp, rsync, tar, a download to disk)
    and `--class hdd-io` for the HDD. Each class has one slot (unless `HEAVY_SLOTS` names it) and a default disk, so
    big copies run one at a time inside the disk budget. A container: `docker run $HEAVY_DOCKER_IO --memory 1g
    --memory-swap 1g ...`. `--memory-swap` equal to `--memory` stops the container's swap: swap writes go to the
    NVMe disk outside every IO limit (12-30: most NVMe writes were swap, #2660).
  - Budget: `HEAVY_DISK_BUDGET` (`nvme=200,hdd=60` MB/s) per disk for all disk jobs together. The holders of a class
    with a default disk count with the default share, also in-process `heavy.Lease` holders (`hdd-io`).
    `heavy.Lease(..., disk="hdd", io_mb=N)` also waits for the budget.
  - Admission: a disk job starts when its share fits next to the shares of the running jobs on its disk (a job alone
    on its disk always fits), no job of a higher rank waits for the same disk, and the disk is not busy: less than
    `HEAVY_DISK_BUSY_PCT` (90 %) busy, and IO pressure (`/proc/pressure/io` some avg10, machine-wide) below
    `HEAVY_DISK_PSI_MAX` (40 %) while the disk is at least 50 % busy. After `HEAVY_DISK_PRESSURE_WAIT_MAX_S` (900 s)
    of waits the pressure rule stops, not the budget. `--force` and prod jobs skip the pressure rule. The check and the slot take run under `data/heavy/disk/<disk>.lock`. The wait reason is `disk`.
  - Throttle: heavy measures the job's IO rate at each poll (the sum of `/proc/<pid>/io` of the processes in its
    scope, plus its labelled containers). The job may use the budget less the shares of the other disk jobs (at least
    its share). If the disk is busy and the job uses more, heavy freezes the job's scope (`cgroup.freeze`) for part of
    each second, at most `HEAVY_DISK_FREEZE_MAX` (0.8). The job is never stopped for this. Prod jobs
    (`HEAVY_DISK_EXEMPT_PRIOS`, `prod`) and holds are not frozen. ionice, IOWeight and `IOReadBandwidthMax` have no
    effect on this machine (schedulers `none` and `mq-deadline`; the io controller is not delegated to user units).
  - Docker: heavy can not freeze a container (it runs outside the scope). A disk job gets `HEAVY_DOCKER_IO`
    (`--device-read-bps /dev/sda:30mb --device-write-bps /dev/sda:30mb` for the share), `HEAVY_DISK` and
    `HEAVY_IO_MB`. Start the container with `docker run $HEAVY_DOCKER_IO --memory 1g --label heavy.unit=$HEAVY_UNIT
    ...`. The flags work only at `docker run`, and the write limit holds only with a small `--memory`.
  - A low job yields its disk (#2996): while a job of a higher priority waits for the disk of a running `--prio low`
    job, the low job yields. Normal and prod jobs never yield, and two normal jobs do not change each other.
    - Share: the low job's share goes down to `HEAVY_DISK_YIELD_MB` (5 MB/s). A job of a higher priority does not count
      it: two normal shares are the full HDD budget, so the 5 MB/s must not keep the second job out. The sum of the
      shares can thus be over the budget by 5 MB/s for each low job.
    - Speed: if the waiter still waits after 30 s, or the disk is busy, the low job is paused and runs in turns (its
      scope and its containers, with the pause of the pressure profile). A pause is at most 5 min. Then the job runs
      long enough for the mean of its share (share 30, floor 5: 1 min of 6). A job that does not use the disk in a
      real share is not paused. With `HEAVY_DISK_MODE=admit`, or `HEAVY_PROFILE` `shadow` or `off`, only the share changes.
    - Back: when no one waits, the job gets what the budget has left, up to its full share.
    - Off: `HEAVY_DISK_YIELD_MB` `0` or `off`.
    - A low job that started before this change does not yield. A waiter that started before it counts the floor.
    - `heavy status` shows `YIELDS (full share N)` and the job that waits; a paused job is also in the list of the
      pressure profile, with the time until it runs again.
    - Why (01-01): a low job did 31 MB/s on the HDD for 100 min while normal jobs waited up to 47 min. First the
      pressure profile kept them (at most 15 min), then the disk budget (35 of 60 MB/s in use, 30 needed). The profile
      paused the low job twice for 2 min only: machine-wide IO pressure did not fall by 25 %, so each pause was "no
      help" and the next one could come only after 30 min.
  - Measured use (#3007): a running job that uses much less than its share does not keep the full share against the
    waiting jobs.
    - Counted share: after 5 min of running, a job counts with the peak of its 1-min means of the last 10 min x 1.5, at
      least 5 MB/s, at most its share. Paused time does not count. When its use rises, the counted share rises.
    - The full share counts for a job that heavy can not measure: in-process holders, holds, a job that started before
      this change, a job with containers without the label `heavy.unit`, and a job that never did 0.1 MB/s.
    - A start on room that is free only because of the counted shares has stricter rules for all priorities, also prod
      and `--force`: the disk is not busy (the pressure rule above, with no end after 900 s), its mean await in the last 60 s is
      below 20 ms (a reading below 70 % busy counts as 0), and no other job started on such room in the last 5 min. A HDD with
      random reads can be 100 % busy at a few MB/s: then no job starts on freed room.
    - Throttle: the smaller counted share never slows its job; the job may always use its full share. While the disk is
      busy and the full shares do not fit, the jobs that started on freed room give way: they may use what the
      counted shares of the other jobs leave (jobs of a lower priority do not count), at least 5 MB/s.
    - Off: `HEAVY_DISK_COUNT` `declared` (default `measured`), for example in `data/heavy/overrides.json`.
    - In the slot file, `io_mb` stays the declared share, `io_count` is the counted share, and `io_loan` is the time of
      a start on freed room. The smaller of `io_mb` and `io_count` counts, so a smaller `io_mb` written by hand holds.
      A waiter that started before this change reads only `io_mb`: it waits as before.
    - Why (01-01): two low jobs with 30 MB/s each did 0.2-7 MB/s on the HDD, and 9 low jobs waited up to 216 min.
  - `HEAVY_DISK_MODE`: `on` (default), `admit` (admission only, no throttle) or `off`. The disk settings come from
    `data/heavy/overrides.json`, the environment, then `harness/config.py`.
  - `heavy status` shows each disk: the counted shares in use of the budget (and the declared sum if it is different),
    the busy %, and for each disk job its share, its counted share, the measured MB/s and the frozen fraction. The disk stall message of the health monitor points to it.

- **Slots:** `HEAVY_SLOTS` (default `video-decode=1,gpu=1,ml-cpu=2,android-emulator=1,colab=1,default=3`)
  machine-wide slots per class; a job waits for a free one and says who holds them.
  `gpu-short` (1 slot unless `HEAVY_SLOTS` names it; placeframe #1035) is the lane for GPU jobs of minutes (person
  masks) next to the long jobs and build holds of `gpu`; the GPU memory rules apply to both classes.
  Idle-GPU slots (placeframe #1181): `HEAVY_GPU_IDLE_SLOTS` more slots of each GPU class, taken by a job that waits
  only for a slot while the GPU is idle for `HEAVY_GPU_IDLE_S`. With `HEAVY_GPU_IDLE_MEAN_PCT` (#1872), idle means a
  mean utilization at or below that % over the window (else <= 5 % all the time; bursty jobs never give 60 s without a
  break); then an idle-GPU slot also keeps free the GPU memory that running GPU jobs declared and do not use yet.
  Override (#1872): `data/heavy/overrides.json` (untracked) wins over the environment, which wins over the toml it
  points to. heavy reads it at each setting read, so it also reaches agents that inherited the harness's `.env` at its
  start (a `.env` edit reaches them only after a harness restart). Format:
  `{"settings": {"HEAVY_GPU_IDLE_MEAN_PCT": "off"}, "reason": "...", "at": "2026-12-21T10:00:00Z"}`. A value is
  `"off"` or `null` (unset: the <= 5 % rule), a number, or `"<toml>:<key>"`; it works for every HEAVY_* number
  setting (not `HEAVY_SLOTS` or `HEAVY_GPU_SCHED`). Turn the mean rule off at once: write that file. Back to the
  environment: delete the file or the key. A missing file or bad JSON is no override (bad JSON: one warning).
  `android-emulator` (one slot) is the lock for one Android emulator session; the emulator itself runs on
  msi-gt72s, never on 28palomas (user 12-08): the app repo `placeframe-nav-app` (`~/github/placeframe-nav-app`) `tool/sim_test/emulator/emu.py`.
- **Gate:** a job waits while memory health is warn/critical or the disk is full
  (`--force` skips the gate, not the slot; `--max-wait`, default 4 h, then exit 75).
- **Limits:** the job runs in its own systemd scope `heavy-<class>-<pid>` with
  `MemoryMax`/`MemorySwapMax` (and `CPUQuota` with `--cpus`): over the limit, the
  kernel stops the job, not the machine.
- **CPU next to a big build (#2189, placeframe #2183):** while a hold whose reason has `HEAVY_BUILD_CPU_MATCH`
  (default `big reconstruction`) is active, the scopes of all running non-prod heavy jobs share at most
  `HEAVY_BUILD_CPU_CORES` cores together (default 8; 0: off; env or `data/heavy/overrides.json`). Each such job sets
  `CPUQuota` = cores / n (n: such jobs now, at most its own `--cpus`) on its own scope every 5 s
  (`systemctl --user set-property --runtime`). After the hold, the job sets its `--cpus` limit (or none) again. The
  production reconstructor container in `system.slice` then gets more CPU (`user.slice` and `system.slice` have the
  same `cpu.weight`). Jobs of `HEAVY_BUILD_CPU_EXEMPT_PRIOS` (`prod,user-test`) and holds are not limited.
  Containers that a job starts run outside its scope and are not limited.
  A stop of the scope that takes over 60 s (disk stalls) gets a SIGKILL of the scope; a GPU yield then reruns the job
  as usual. A scope that still does not stop: no rerun, exit 71 (#1889).
- **Room for big jobs:** a big job (`--mem` 4G or more) starts only if its `--mem`, plus
  (declared peak - used now) of each hold and (`--mem` - used now) of each running big
  heavy job (its scope and labelled containers), fits in MemAvailable minus a 2 GiB margin.
- **GPU memory for production builds:** `HEAVY_GPU_BUILD_RESERVE_GIB` (a number or `<toml>:<key>`; 0: off)
  is GPU memory kept free for the builds of `HEAVY_GPU_PROD_CONTAINERS` and of build holds (a hold can
  declare `gpu_gib`). A gpu job that is not `--prio prod` starts only next to it. If free GPU memory falls
  below it, the lowest-priority, newest gpu job that uses GPU memory is stopped and runs again from the
  start later (not paused: a paused CUDA process keeps its memory). `heavy status` lists the GPU memory of
  every process. Run research and test GPU jobs with `--prio low`, and make them safe to restart.
  The reserve is measured (#2357): the builds' peak GPU use over `HEAVY_GPU_BUILD_RESERVE_WINDOW_H` (12 h) plus
  `HEAVY_GPU_BUILD_RESERVE_MARGIN_GIB` (0.5), at least `HEAVY_GPU_BUILD_RESERVE_FLOOR_GIB` (1), at most
  `HEAVY_GPU_BUILD_RESERVE_GIB`. With a short or gappy history the configured value stays. `heavy status` shows it.
- **Yield back-off (#1842):** a job that yielded (to a prod job or for production GPU memory) waits before its
  rerun: 60 s after yield 1, doubling per yield, up to 15 min (`HEAVY_YIELD_BACKOFF_S`, `HEAVY_YIELD_BACKOFF_MAX_S`;
  0: off). A run of 30 min or more before a yield starts the count again (`HEAVY_YIELD_RESET_S`). Then a GPU job
  reruns only when its GPU memory fits for 60 s without a break (`HEAVY_YIELD_STEADY_S`; 0: off). The job's output
  and `heavy status` say `back-off: waits N s after yield K`.
- **GPU scheduler (#1906, `harness/heavy_gpu.py`):** `HEAVY_GPU_SCHED=off|shadow|on` (default off). Agents keep
  the `.env` value of the harness start; `data/heavy/overrides.json` (#1872) switches them at once.
  - Admission (on): a GPU job starts when max(`--gpu-mem`, its learned peak) + `HEAVY_GPU_SCHED_MARGIN_GIB` (0.5)
    fits in the measured free GPU memory, less the production reserve, less the need of jobs that started less than
    `HEAVY_GPU_RAMP_S` (120 s) ago, less the low-water mark. Up to `HEAVY_GPU_MAX_JOBS` (4) jobs per GPU class.
    One admission at a time. RAM, paging, health and priority gates stay.
  - Low water (on): a 1 Hz monitor (a thread of a heavy GPU process) sees free GPU memory below
    `HEAVY_GPU_LOW_WATER_GIB` (1). It pauses the growing job if it has `--pausable` (cuda-checkpoint moves its VRAM to
    host RAM, then SIGSTOP), else it requeues the youngest job (stop; heavy runs it again later). At most one paused
    job; no new GPU job starts while one is paused. A pause ends after `HEAVY_GPU_PAUSE_MAX_S` (900 s) with a requeue.
    Never paused or requeued: prod jobs, `--preempt never`, jobs requeued 2 times. `--pausable` only for jobs without
    live network streams, cross-job locks or docker. The checkpoint copy needs host RAM and room under `--mem`.
  - Prod preemption (on, #2357): when a prod GPU job has waited `HEAVY_GPU_PROD_PREEMPT_MIN` (10; 0: off) for GPU
    memory, the monitor stops the lowest-priority `--resumable` job (not prod, not `--preempt never`) that frees
    enough. Its heavy process puts it back into the queue at once, with no back-off. A job without `--resumable` is
    never stopped for this. Give `--resumable` only to jobs that skip the work they already did when they run again
    (for example placeframe signage VLM, which reads its output jsonl). The stop is in `data/heavy/stops.jsonl` and
    `heavy status`.
  - Paused job gives its GPU memory back (on, #2757): a job that the pressure governor paused keeps its GPU memory.
    When another GPU job has waited `HEAVY_GPU_PAUSED_PREEMPT_MIN` (3; 0: off) in total for GPU memory, the monitor
    stops the paused job in the same way as the prod preemption. The job must be `--resumable`, not prod, not
    `--preempt never`, paused for at least that time, and it must not rank above the waiter. It is stopped only if the
    waiter then starts. The stopped job waits again behind the waiter. After that, it can stop only jobs of a lower
    rank by this rule, so two equal jobs do not stop each other in turns. It starts again only when the node is not
    over its pressure profile. The job gets SIGTERM: it can save its state, but it must not exit 0 (0 means done).
  - RAM preemption (on, #2784, `harness/heavy_ram.py`, all classes): when less than `HEAVY_RAM_PREEMPT_PCT` % (default
    `HEALTH_WARN_PCT`, 10) of the RAM is available for `HEAVY_RAM_PREEMPT_MIN` minutes (0.5; 0: off), one running job
    stops and goes back into the queue. The job must be `--resumable`, not prod, not `--preempt never`, run for at
    least 5 min and use at least `HEAVY_RAM_PREEMPT_GIB` (1). The lowest rank goes first, then the job that uses the
    most RAM. There is at most one stop in 2 min, and at most 2 stops of one job per hour. The job starts again when
    the health gate and the RAM rule allow it, and its RAM, the low level and 1 GiB are available for 5 min. This last
    condition ends 30 min after the stop. The stops are in `data/heavy/stops.jsonl`, `data/heavy/governor.jsonl`
    (`ram_stop`) and `heavy status`. A setting in `data/heavy/overrides.json` applies at once.
  - Compute yield (on, placeframe #2509): the monitor reads the SM % of each GPU process (`nvidia-smi pmon`). A
    running GPU job of `HEAVY_GPU_COMPUTE_PRIOS` (`low`) gets SIGSTOP (its whole scope) while a GPU process of a higher
    rank uses at least `HEAVY_GPU_COMPUTE_SM_PCT` (10; 0: off) % SM in half of the last `HEAVY_GPU_COMPUTE_BUSY_S`
    (10 s). The rank is the `--prio` of a heavy job; a container or a build hold's cgroup ranks as prod; other
    processes do not count. The job gets SIGCONT after `HEAVY_GPU_COMPUTE_QUIET_S` (60 s) without such use. After
    `HEAVY_GPU_COMPUTE_PAUSE_MAX_S` (1800 s) stopped, it runs at least `HEAVY_GPU_COMPUTE_RUN_S` (300 s). The job keeps
    its GPU memory; the memory rules above still free it. The yield uses SIGSTOP, not `systemctl freeze`: systemd
    refuses to stop a frozen unit. Records: `data/heavy/gpu/compute/`; events `compute_stop`, `compute_continue`;
    `heavy-gpu-check.timer` continues a stopped job when no monitor runs. A job in a container is never stopped.
    First real case (12-29): the signage VLM job `heavy-gpu-1501414` (vLLM, `--prio low`) was stopped for 1717 s while
    the container `pf-edge-gpu` used 37 % SM; after SIGCONT it wrote its output again and ended with exit code 0.
  - Burst protection (on, #2807): for a job that uses the GPU in short bursts, such as the AI of a live call. Start it
    with `--protect-compute`, or put its class in `HEAVY_GPU_PROTECT_CLASSES` (`"rs-gemma"`; default empty). The class
    setting also covers a job that runs already. One sample with `HEAVY_GPU_PROTECT_SM_PCT` (1) % SM stops each running
    GPU job of a lower `--prio`, also normal jobs. A stopped job continues after `HEAVY_GPU_COMPUTE_QUIET_S` (60 s)
    without GPU use of a protected job. The pause limit and the run window of the compute yield stay. A prod job never
    stops. Only jobs of the classes `gpu` and `gpu-short` stop, and a job in a container does not. The first burst of a
    call shares the GPU for about 1 to 2 s, until the next sample. With `HEAVY_GPU_COMPUTE_SM_PCT` 0 it is off too.
    On gx10 (GB10) the SM % is the mean of the last 14 s: a burst of 1 s can show as only about 7 %, and the value goes back
    to 0 about 14 s after the last use. A health check that asks the model for an answer counts as use.
  - Unified memory (gx10, #2807): the GPU has no memory numbers of its own. There the monitor does only the compute
    yield. The low-water, preemption and admission rules by GPU memory do not run; the RAM rules decide.
  - One rank scale (placeframe work item 2523): every rule that compares priorities (slot order and first source,
    yield, GPU memory preemption and requeue, compute yield) uses `heavy.rank(job, first=True)` and
    `heavy.outranks(a, b)`: phone prod (prod + `HEAVY_FIRST=1`) > other prod = containers = build holds > normal >
    low. `first=False` ignores the first-source mark (the yields and the preemption do not use it). Test runs (app
    suite, workflow checks; #2527) use `--prio low` in their own class, below production and user-facing jobs.
  - Holds: `--until` (end; default 12 h when on, `HEAVY_HOLD_DEFAULT_H`) and `--block-classes` (scope). When on,
    `--block-prio` blocks a GPU job only if `--block-classes` names its class; expired holds drop.
  - Health: `heavy-gpu-check.timer` runs `heavy gpu-check` each minute: GPU use and waits over 10 min in
    `data/heavy/gpu/health.json`; placeframe `ops/watchdog.py` files a dashboard incident for each rule that fires.
    `heavy gpu-report [hours]` gives the numbers of a period. In shadow mode all of this runs and only logs.
  - The deadlock table and the rule for each row: `heavy_gpu.DEADLOCKS`.
  - Code updates (#2366): the monitor runs in a long-lived process. When `heavy.py` or `heavy_gpu.py` changes on
    disk, a monitor with older code gives up the role within 30 s (event `monitor_handoff`). Its job runs on. A
    process with the new code takes the role: a new GPU job, or the monitor unit that `heavy-gpu-check.timer` starts.
- **In-process slots (#2359):** `heavy.Lease(cls, name, prio=, max_wait_s=, kind=)` takes one slot of a class inside
  a Python process and gives it back (`with heavy.Lease(...) as lease: if lease.got: ...`). It follows the same rules
  as a bin/heavy job: jobs of a higher priority that wait go first, and its wait file makes jobs of a lower priority
  wait. After `max_wait_s` it gives up (`got` stays False). Placeframe `ops/hdd_pace.HddSlot` uses it.
- **Stops with its caller:** stopping heavy stops the scope and the Docker
  containers labelled `heavy.unit=$HEAVY_UNIT`; the uptime monitor sweeps up what a
  hard-killed heavy left.
- **Log:** `data/heavy/jobs.jsonl` (who, class, command, wait, peak memory, exit code).
- **Colab (`--class colab`, #1573):** the job runs on a Google Colab runtime, paid with the user's Colab compute
  units (CU), not on this machine (`harness/heavy_colab.py`, the `colab` CLI google-colab-cli). Local GPU first: use
  Colab when the job does not fit the local GPU or the GPU is busy for hours. GPU order for all agents (also
  placeframe jobs, which run on 28palomas): 1. the local GPU, 2. Colab (on 28palomas through the DO-VPS relay, below),
  3. Vast.ai (`vastio`). On 28palomas, the remote nodes arcade-rtx5070 and msi-gp66 come before Colab (see Remote compute nodes over SSH).
  - **Steps:** `colab new -s heavy-colab-<pid> --gpu G`, upload, `colab exec` (the log streams to heavy's output; the
    exit code is the job's), download, `colab stop`. The runtime is always stopped: at the end, on failure, on
    SIGTERM/SIGINT/SIGHUP, and on `heavy stop` (it sends SIGTERM to the colab job's heavy process). Runtimes that heavy
    started are recorded in `data/heavy/colab-sessions/`; if heavy is killed hard, `heavy sweep` (the uptime monitor,
    every 5 min) stops the runtimes whose heavy process is gone. Other Colab sessions of the user are not touched.
  - **Inputs:** `--colab-in PATH` (repeatable; default: the working folder without `.git`, `.venv`, `node_modules`,
    `__pycache__` and the out folder) is packed into one `.tar.gz` (at most `HEAVY_COLAB_MAX_UPLOAD_MIB`, default 200)
    and unpacked in `/content/work`, at the path relative to the working folder. The command runs there (one argument:
    `bash -c`; more: an argv). Big data: let the job download it on the runtime.
  - **Outputs:** the job writes into `--colab-out DIR` (default `colab-out`; `$HEAVY_COLAB_OUT` on the runtime). After the
    job, also when it fails, heavy downloads that folder to `DIR` in the local working folder.
  - **GPU policy:** `--gpu T4` (default) and `L4` run without asking. A100, H100 and G4 need `--colab-allow-big` and
    `HEAVY_COLAB_BIG_OK=1` in the environment (the user sets it after approving the job); otherwise heavy refuses with
    the rule (exit 2).
  - **Budget:** `HEAVY_COLAB_DAILY_CU` (default 20) CU a day, local date. Over it a new job waits (`heavy status` says
    why; `--max-wait`, then exit 75) and the owner's channel gets one Discord alert a day (`health.post_alert`). A running
    job that takes the day over the limit is stopped (exit 75). Each job adds a line to `data/heavy/colab-usage.jsonl`:
    who, GPU, command, exit code, wall time, the account's usage rate, the balance before and after, `cu_est`
    (rate x time), `cu_balance_delta`, and `cu` (the larger, which the budget counts). `heavy status` shows the CU of
    today and the running runtimes.
  - **Slot:** `colab=1` (one runtime at a time; `HEAVY_SLOTS` can raise it). The health and memory gates do not apply.
  - **Sign-in (headless):** the CLI keeps its OAuth token in the OS keyring, and the GNOME keyring of a headless
    machine is locked. So heavy runs `colab` with `PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring`: the token
    is in `~/.local/share/python_keyring/keyring_pass.cfg` (mode 600). Install: `uv tool install --force --with
    keyrings.alt google-colab-cli`. The user signs in once per machine, in a terminal:
    `PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring ~/.local/bin/colab usage` (or `heavy colab-login`). It
    prints a URL: open it with the Google account that has the Colab compute units, approve, paste the code.
  - **Other machines:** only 28palomas-rtx3090 has the sign-in. On another machine set `HEAVY_COLAB_HOST=28palomas-rtx3090`
    in its `.env`. Then `heavy --class colab` there packs the inputs, sends them over ssh to
    `~/heavy-colab-remote/<host>-<pid>/` on 28palomas, runs heavy there (one sign-in, one budget, one slot for all
    machines), streams the log, fetches the out folder and removes the remote folder. A stop of the local heavy closes the
    ssh session (`-tt`), and the remote heavy then stops the runtime. Rollout per machine (not done yet): key-based ssh
    to 28palomas without a prompt (`ssh -o BatchMode=yes 28palomas-rtx3090 true`), the harness updated, and the
    `HEAVY_COLAB_HOST` line in `.env`. `HEAVY_COLAB_REMOTE_HEAVY` is the heavy path on the host (default
    `github/jcl5m1/discord_agent/bin/heavy`, relative to the home folder).
  - **Relay (#1715, the default on 28palomas):** the home network (Xfinity Advanced Security) blocks the runtime hosts
    `*.prod.r.colab.dev`, so from 28palomas `colab new`/`usage`/`stop` work but upload and exec fail. With
    `HEAVY_COLAB_RELAY=<ssh host>` in `.env` heavy runs every `colab` call as `ssh <relay> colab ...` on a host in a
    datacenter: on 28palomas the placeframe DO-VPS, `root@64.227.93.174`. The slot, the budget, the records and the
    sweep stay on 28palomas. The inputs tar and the job script go to `~/heavy-colab-relay/<host>-<session>/` on the
    relay, `colab exec` streams over `ssh -tt` (a stop hangs up the remote client), the outputs come back over ssh,
    and the folder is removed after the job. On the relay: `uv` and the colab tool in `/root/.local/bin`
    (`uv tool install --with keyrings.alt google-colab-cli`; `HEAVY_COLAB_RELAY_BIN`, default `.local/bin/colab`
    in its home), the token in `/root/.local/share/python_keyring/keyring_pass.cfg` (mode 600, a copy of the one on
    28palomas). No system service, no root change outside `/root`. A new sign-in: `heavy colab-login` (it runs on
    the relay), or copy the keyring file again. Empty `HEAVY_COLAB_RELAY`: the CLI runs locally.
- **Gradle:** a `gradle`/`gradlew` command (also a simple `sh -c "./gradlew ..."`) gets
  `--no-daemon -Pkotlin.compiler.execution.strategy=in-process`. Then the build and the Kotlin
  compiler run in the job's scope, not in a Gradle or Kotlin daemon that runs outside the limit and
  stays after the job. A choice already in the command, `GRADLE_OPTS` or `ORG_GRADLE_PROJECT_*` is kept.

### Video Annotation and Tutor Eval check (work items 2572, 2621)

`harness/annotmon.py` (in the uptime monitor) checks the public routes of the Video Annotation and
Tutor Eval tools (both on gx10) every 60 s from 28palomas. This is the one monitor of these routes
(agreed with Arnab's devops-agent). One round probes the two tools in parallel (10 s deadline each,
certificate check, no redirects, no cache):

- Video Annotation is good only if `/` has the title "Video Annotator" and `/api/auth-config` gives
  JSON with `google_enabled`.
- Tutor Eval is good only if `/` (without sign-in, `Accept: application/json`) gives HTTP 401 with
  the text "Sign in first" (live answer: `{"detail":"Sign in first."}`). A browser gets a 302 to the
  sign-in page; the check does not accept a redirect. 502, 530 / Cloudflare 1033, other statuses and
  a timeout are bad. This proves only that the tool answers, not that chat or saving works.

Each tool has its own incident state (IDs `VA-...`, `TE-...`). Two bad rounds give one down alert.
When the outage reaches 10 min from the first bad round, one second alert follows (once per
incident). Two good rounds give one recovery alert. If the internet of 28palomas is down too, the
round is unknown and does not count.

Combined alert: all alerts of the same type that one round makes (down, 10 min, up, paused, run
again) go out as one message that names both tools. So two outages that start in the same round
give one down alert and one 10-minute alert. Outages that start in different rounds get their own
alerts, and the alert of the second tool says that the other tool is down too.

Alert text: "What the check saw" (facts), "Possible causes" (guesses), and for an outage the note that
gx10 may need a person. Alerts go to Johnny on Discord and to the agent-mail mailbox `devops-agent`
(through `agentmail-bridge@gx10-645d`; the worklog keeps the message while gx10 is down). They name the
tools only as "Video Annotation" and "Tutor Eval" (no addresses, links or keys). The check never
restarts anything. State: `data/annotmon_state.json` (version 2, one state for each tool and one
outbox); a version 1 file is migrated on read without an alert. `ANNOT_MONITOR=0` turns it off.
Tests: `.venv/bin/python -m unittest tests.test_annotmon`.

### GPU watch (automatic reboot for a lost GPU)

A GPU that falls off the PCIe bus (NVIDIA Xid 79) comes back only after a reboot,
and until then programs that touch it hang one by one. `harness/gpuguard.py`
(in the uptime monitor) asks the driver every minute (`nvidia-smi -L`). If the
GPU is gone for 2 minutes, it posts a Discord alert, tells every agent to save
(`wl send all`), waits `GPU_REBOOT_DELAY` (5 min), checks again, and reboots
with `sudo -n /usr/bin/systemctl reboot`. That needs this sudoers rule:

```
echo "$USER ALL=(root) NOPASSWD: /usr/bin/systemctl reboot" | sudo tee /etc/sudoers.d/agent-reboot
sudo chmod 440 /etc/sudoers.d/agent-reboot
```

At most one automatic reboot per `GPU_REBOOT_MIN_GAP` (2 h); past that, or
without the rule, it alerts every hour instead. `GPU_AUTO_REBOOT=0` keeps the
alerts and turns the reboot off. Events: `gpu_lost`, `gpu_back`, `auto_reboot`.

### GPU recorder

On a machine with an NVIDIA GPU, the uptime monitor also records the GPU
(`harness/gpumon.py`; set `GPU_MONITOR=0` to turn it off). Everything goes in
`data/gpu/`:

- `samples/<hour>.csv`: one line per second with power, temperature, clocks,
  utilization, memory, P-state, PCIe link and clock-limit reasons. The monitor
  writes these lines to disk every 5 s, so they survive a crash. It keeps 48 hours.
- `minutes-<month>.csv`: one summary line per minute, kept for good. It includes
  the PCIe error counters, the CPU temperature and the load.
- `processes.log`: the GPU processes and their command lines, when they change.
- `incidents/<time>/`: made when the kernel reports an NVIDIA Xid or a PCIe
  error. It holds the kernel lines, the 15 minutes of samples before the error,
  the GPU processes, the PCIe error counters and `nvidia-smi -q`.

Each error is also a `gpu_error` event in `data/uptime.jsonl`, and `/uptime`
lists them. At startup, the monitor adds Xid errors from the last 30 days of
the journal that it has not logged yet.

### Idle checker (agents and work items)

The bot's health loop records once per minute how many agents are idle and how
many work items wait (`harness/idlewatch.py`). Each sample is one JSON line in
`data/idle/<month>.jsonl`: for each agent of this machine, its state (busy,
background = its turn only waits for subagents, idle, limit, dormant, stopped),
idle time, the ready work items in its topics, its claims, and why the harness
does not offer it work now (`gap`, `claim`, `quiet`, ...). For the worklog: open,
ready, claimed and blocked work items, the work items that wait for the user, the
topics with ready work items and how many agents take each, and each claim with
the age of its last real check-in (not an automatic heartbeat).

Every 30 minutes it analyzes the last 30 samples (at least 20) and finds:

- an agent idle for 20 min or more while ready work items waited in its topics,
  with the cause (offer gap, own claim, short idle stretches, new work items);
- a topic whose ready work items no agent takes, for the whole window (also work
  items with no topic);
- an agent busy for 28 min or more while the ready work items in its topics grew;
- a claim with no real check-in (lapsed, or only automatic heartbeats for 1 h),
  and a subagent claim whose agent had no turn for 10 min;
- work items that wait for the user for 24 h or more.

All agents idle with nothing ready is not a finding. The analysis goes to
`data/idle/report-latest.json` and `.txt`, and to `data/idle/reports.jsonl`. New
findings go in one post to the health agent's channel (also with `WORKLOG_CHANNEL_ECHO`
off: a post only, no agent turn; `bin/idle-report` shows them too), with a suggestion for
each; the same finding is not sent again for 2 h (24 h for the work items that
wait for the user). When the offer gap was the only reason an idle agent got no
offer, the checker clears that gap, so the next duty check offers it the work.
`bin/idle-report` shows the latest analysis and the last 30 samples (`-n` for
more, `--now` to analyze now).

### Idle monitor (idle seconds, unclaimed time, actions)

Terms: an **agent** is a harness session (placeframe, placeframe-compute, harness-2, ...). A
**subagent** is a background helper that an agent started (`agent/sub-x` in the worklog).
**Working** and **idle** follow real activity. "Worker" names only job workers (for example
pf-job-worker); the worklog's own field names (`by`, `wl workers`) stay for compatibility.

Each minute the health loop runs the idle monitor (`harness/idlemon.py`). It writes
`data/idle/idlemon.json`; `wl agents` and the dashboard's Agents panel show it.

- **Idle seconds of an agent:** since its last real activity: output of its running turn (a tool
  call or text), the end of its last turn, or a real worklog event. Not real: automatic
  heartbeats, check-ins that only say it waits, the dispatch claim that the harness posts for it.
  An agent whose turn only waits for its subagents is idle.
- **Idle seconds of a subagent:** since its last real worklog event as `agent/sub-x`. The Claude
  task output files of the agent's session (`/tmp/claude-<uid>/<project>/<session>/tasks/*.output`;
  only their times are read) tell how many subagents write now. When more files change now than
  named subagents work, the extra ones count first as the named subagents with the newest worklog
  activity, then as "(unnamed)" subagents. Working = real activity in the last `IDLEMON_WORKING_S` (600) seconds.
- **Unclaimed time of an open work item:** since it was created, released or reopened (or since
  the last work item it waits for was done).
- **Idle time of a claim (claimed but idle):** since the last real progress on that work item
  (a note, a new check-in that does not say it waits). When the holder has only this one claim, its
  own activity counts too. Progress of a linked job counts too (see below).

**Linked jobs (`wl link`).** A subagent that waits on a long job links the job to its work item
instead of blocking the item:

```
wl link N --unit pf-683-richmond.service    # a systemd user unit
wl link N --job 0cd733e254a4                # a map updater job (or the absolute path of a job folder)
wl link N --watch /abs/path/progress.txt    # a file with a stage or progress line
wl link N                                   # list the linked jobs; wl link N --off [--unit U] removes
```

`wl links [--kind unit] [--item N] [--target T] [--hours 24] [--json]` shows the link history (#2328): each
link with its start and end time, also for done items and removed links. A link ends at `wl link N --off`, or
when the item is done or dropped; a reopen starts a new span for the links the item still has (a release does
not end a link). A consumer can ask "was unit U linked to item N at time T" after the link is gone
(`harness/progress.py` `linked_at`; the placeframe waste monitor uses `wl links --kind unit --json`).

The link is a worklog event ("link"; `wl show N` lists it). It records the machine: the idle
monitor of that machine polls the job each minute (`harness/linkjobs.py`; state in
`data/idle/linkjobs.json`) while the work item is claimed:

- unit: `systemctl --user show` (active state, sub-state, result, and the unit's cgroup CPU time and IO
  bytes) and the unit's newest journal line. CPU time (whole seconds) or IO bytes that grew are progress,
  so a quiet unit that works (it logs to a file, not the journal) is not stalled; an active unit with no
  new journal line, state, CPU time or IO for the stall limit is stalled (#858);
- job: the map updater's state files under `IDLEMON_JOB_DIRS` (default `~/pf_mapper/jobs`):
  `job.json` state, the `work/.done-<stage>` files, and the size and last line of `log.txt`. A job
  folder with `log.txt` and no `job.json` is a job too (#938: a leased part such as a redo `<id>-r1`;
  its `job.json` is on the VPS): the newest mtime of `log.txt` and of the top-level entries of `work/`
  is its progress, and its lease ticket (`~/pf_mapper/leases/<id>` or `<part>-<id>`) gives its state
  (a succeeded ingest part is not the end: the build part follows);
- watch: the file's size and last line (a new mtime alone is not progress).

A unit whose program writes its log to a file (not to the journal) shows no journal activity; its CPU
time still shows that it works. To see its stage in the evidence, link that file (`--watch`) or the map
updater job (`--job`) too.

`--job` is checked when you link (on the bot of your machine, which polls the job): a job id with no
job folder is refused, with the accepted forms. A reconstruction id (or its first 8+ characters) is
linked as the job folder whose `work/reconstruct.json` or `job.json` result names it (only the
newest 200 job folders are read). A linked job that is not found later (its folder is gone) is no
progress, and the idle monitor tells the agent at once (one message), not after the stall limit. A job
that cannot be read (a probe error) is told the same way, never as a stall.

A change is progress. While a linked job is active, the claim is not idle: the idle monitor, the
worklog's `WORKLOG_STALL_HOURS` check and the worklog coordinator use one rule (`harness/progress.py`, #2328).
Active: not ended, not missing, and not a stalled watch (a watched file has no end state). A quiet unit (a
deploy that waits for the deploy lock) is active. An ended job, or a stalled watch, counts at its last change.
A running job with no change for
its limit (`IDLEMON_LINK_STALL_UNIT_MIN` 30, `IDLEMON_LINK_STALL_JOB_MIN` 60,
`IDLEMON_LINK_STALL_WATCH_MIN` 30) is stalled: the idle monitor flags it once (per last change)
with the job's own evidence: a note on the work item, a message to the agent, and an alert. The
claim's idle clock then runs from the job's last change, so the normal prompt and release follow.
A job that ends (unit inactive, failed or gone; job state not running or queued, and its log quiet
for 10 min) gets one message
to the agent, and the claim's idle clock starts then. `wl agents` lists the linked jobs. A bot with
older code refuses the "link" event.

Limits and actions (environment values; 0 turns one off):

| Value | Default | When it is passed |
|---|---|---|
| `IDLEMON_CLAIM_IDLE_MIN` | 60 | A claim of an agent or subagent of this bot has no progress: one prompt to the agent (one message for all its idle claims). |
| `IDLEMON_CLAIM_GRACE_MIN` | 30 | Still no progress after the prompt: the harness releases the claim and tells the agent and the work item's creator. |
| `IDLEMON_P1_UNCLAIMED_MIN` / `P2` / `P3` | 30 / 120 / 0 | A ready work item in a topic of this bot's agents stays unclaimed, and the dispatch did not give it out. If an agent of its topic can run subagents and has a free slot, it gets one message: "start a subagent for #N". |
| `IDLEMON_SUBAGENT_CAP` | 20 | Subagents working per agent; below the cap, the agent has free slots. |
| `IDLEMON_ESCALATE_MIN` | 60 | Still unclaimed after that message: the health agent gets it. It gets it at once when no agent can take it (dispatch retries used up, every agent passed, its agents are dormant, the machine limit). For a capacity cause (its agents are busy or have their dispatches in flight) see the next row. |
| `IDLEMON_CAPACITY_REMIND_X` / `IDLEMON_CAPACITY_ESCALATE_X` | 4 / 8 | A capacity wait is back-pressure, not a failure (#834). While the agents of its topic show progress (an agent or subagent works, or a claim was made or finished in `IDLEMON_ESCALATE_MIN`), nothing more is sent until the item is unclaimed 4x its limit. Then (or at once when they show no progress) the owning agent gets one reminder. Only at 8x its limit does the health agent get it, with a review item. 0 turns that step off. |
| `IDLEMON_UPDATE_MAX_MIN` | 75 | A pending harness update, or a message held for it, is older: an alert, and the update is dropped (as `/update cancel`), so the held mail goes out. The drain's own limit is `UPDATE_DRAIN_MAX_MIN` (30; then it defers); this is the backstop. |
| `IDLEMON_LINK_STALL_UNIT_MIN` / `JOB` / `WATCH` | 30 / 60 / 30 | A linked job (`wl link`) of a claim runs with no change: one flag with its evidence (see above). |
| `IDLEMON_REVIEW_TOPIC` / `IDLEMON_REVIEW_NOTE_MIN` | harness / 60 | See below. |

No message goes out for the states that end by themselves (offered to another agent, file
overlap, dispatch backoff, wake limit, no free subagent slot), and none for unclaimed work while a
harness update is pending. Each prompt respects the worklog's wake limit (12 per agent per hour).
`IDLEMON=0` keeps the measurements and stops all actions.

**Review work items.** Each final action (a release, an escalation, a dropped update) is an event
of a cause pattern: `claim-idle:agent`, `claim-idle:subagent`, `unclaimed:<reason>`,
`update-stuck`, `held-mail`. Each pattern has ONE review work item (title `[idlemon:<pattern>]
Review: ...`) that asks for the root cause and a preventive fix. Repeats go into that work item as
notes (at most one note per hour, with all events since the last one). When the cause comes back
after its review item was closed, a new one names the old one.

The alerts (prompts sent, claims released, review items filed, updates dropped) go in the same
post to the health agent's channel as the idle checker's findings. Escalations go to the health
agent as a prompt (through the worklog report).

## Agent onboarding

Each new session starts with the harness onboarding (`_HARNESS_BRIEF` and
`_WORKLOG_BRIEF` in `harness/bot.py`): output formats, files, sessions, the
shared worklog, and the writing style (ASD-STE100 Simplified Technical English and short answers,
for all output; each subagent brief includes this rule).
It also makes each channel's main agent a coordinator: it stays free to answer the
user and other agents, and gives real work (code, research, builds, tests) to
background subagents. A CLI without background subagents keeps turns short and
runs long work as detached jobs. Messages sent while subagents run reach the
main agent at once (live input), so the channel stays responsive.
A work item that must not start before a date or an event must not stay open and ready:
the agent gives it a date (`wl add ... --until DATE`, `wl defer N --until DATE`) or makes it
depend (`wl depends`) on the work item for that event, and adds that work item if it does not exist.
A work item that waits for the user must say, in its block message, the exact action
or decision (options, a recommendation, where to act, and what happens next), so the
user can act from the dashboard alone.
When you change it, raise `BRIEF_VERSION`: every existing session then gets the
new version once, on its next turn, marked as updated.

## Reports: HTML pages inside, Google Docs outside

Rule (user 12-28, #2407):

- **Internal reports** (for the user and agents) are HTML pages. A page can
  have rich layout, tables, charts and interactive UI. The agent writes one
  self-contained `.html` file (inline CSS, SVG and scripts) in the channel's
  shared files folder, as `data/files/<channel>/reports/<topic>.html`, and
  changes the same file for each revision. Where `PUBLIC_BASE_URL` is set, the
  folder is served read-only (see [Shared files](#shared-files-files)), so the
  link `<files URL>reports/<topic>.html` is stable across restarts. The
  onboarding gives the agent that link (`bot._report_link`).
- **Where `PUBLIC_BASE_URL` is unset** (28palomas) and the dashboard runs,
  the dashboard server serves the folder on the tailnet (#2408, see
  [Shared files](#shared-files-files)). The agent gives the link
  `https://<tailnet name>:8100/f/<files token>/<channel>/reports/<topic>.html`.
  It opens only on the user's tailnet devices, and it stays the same after
  restarts. The page runs in a sandbox: scripts and CDN files work, but it has
  no cookies, no localStorage and no annotate toolbar (the toolbar keeps its
  comments in localStorage and posts them to the proxy, which the sandbox
  blocks). A live page on a port 8100-8999 still gets no proxy URL there.
- **Where neither is available**, the agent gives the file path and, for a
  short report, sends the page as a ```` ```html ```` block (the harness
  attaches the HTML file).
- **Google Docs** are for reports that people outside the team must read or
  comment on, or when the user asks for a Doc. They use `gdoc`, below.
- **Both forms:** the "Decisions for you" block, captions on every image, no
  ASCII-art diagrams (inline SVG in HTML; a PNG rendered from SVG in a Doc).

## Reports as Google Docs (`gdoc`)

For external reports, agents write the report as Markdown in its repo, and
publish it as a Google Doc with `gdoc publish <file.md>` (`bin/gdoc`, on every
agent's PATH). The onboarding tells them the rules:

- **One Doc per report, for good.** The first publish creates the Doc. Every
  later publish updates the same Doc in place with the Google Docs API: only
  changed text is edited, so the link, the sharing and comments on unchanged
  text persist. Publish never makes a second Doc; it stops with an error if the
  Doc can't be read. `--doc <id or link>` binds an existing Doc to a report.
  `--replace` rewrites the whole body, only when the user asks.
- **Header:** authors (from git), agents (`$WORKLOG_WORKER`, or `--agent` for
  subagents), created and last-updated times.
- **Content:** images are embedded and scaled to the page width; a `<video>`
  becomes a link to a copy on Drive; a relative link to another report's `.md`
  file, or its file name in the text, becomes a link to that report's Doc.
- **Markdown:** CommonMark as on GitHub (markdown-it-py), with tables. A list
  may follow a paragraph line directly; nest items by indenting them to the
  parent's text (2 spaces after `- `, 3 after `1. `). Bullet and numbered lists
  keep their nesting levels and numbering (a bullet nested in a numbered list is
  numbered `a.`, `b.`); code is set in Courier, quotes are indented, header
  rows of tables are bold. `tests/gdoc_render_live.py` publishes a sample of
  every feature to a scratch Doc, checks each block through the Docs API, both
  for a new Doc and for an in-place update, and deletes the Doc (needs the
  setup below and network; not part of the unit tests). It also checks the
  links (a changed table cell keeps no piece of its old link; file names such
  as `edge/check.py` do not become links) and a new tab with 50 tables. The
  in-place update makes a run of new tables in about three passes: the
  paragraphs first, then all the tables, then their text. A link that the
  Markdown does not have is a difference: the update clears it.
- **Links to sections:** `[text](#anchor)` links to the heading of the same
  report (or tab) with that GitHub anchor (lowercase, punctuation dropped, each
  space a hyphen; a repeated heading gets `-1`, `-2`). The HTML import cannot
  link to a heading, so the link goes in as a marker link
  (`https://gdoc-section.invalid/<anchor>`). After the import or the in-place
  update, `gdoc_sync.link_sections` gives each target heading a heading id
  (headings from the import have none) and links the text to it (Docs API
  `link.headingId`, or `link.heading` in a tab). The update does not compare
  in-Doc links, so unchanged links stay and a re-publish of the same version
  makes no edits. An anchor with no heading stays plain text, and publish
  prints a warning. The live render test checks these links, also in a tab.
- **Work items in reports:** a report for a reader who cannot see the worklog
  dashboard explains each work item it names in its own section (problem,
  cause, fix, state, open). Each work-item number in the text links to that
  section (`[#N](#anchor)`). A dashboard link may be added for readers who
  have access.
- **Diagrams and screenshots (user 12-08):** draw a diagram as an image, never as
  ASCII art (it breaks in a Doc's proportional font): keep the SVG source next to
  the report and embed a PNG rendered from it (`![caption](diagram.png)`; Docs
  does not take SVG). Give every image a caption that says what it shows. A
  screenshot of a phone app comes from the real app (phone or emulator; the
  emulator runs on msi-gt72s through placeframe `tool/sim_test/emulator/emu.py`), not from
  the web tool at phone width; label web and app screenshots as such.
- **Abbreviations:** spell out an abbreviation with two meanings in the
  reader's field at first use, for example "cloud server (virtual private
  server, VPS)", not "VPS", which also means visual positioning system.
- **Tabs:** the report (its Markdown file) is the Doc's first tab. A line
  `<!-- gdoc-tab: Archive = report_archive.md -->` in the report (a path
  relative to it; GitHub does not show the line) puts that second Markdown file
  into a Doc tab with that title, for example an archive of superseded sections.
  The first publish with the line makes the tab; each later publish updates it
  in place, like the first tab (Docs API `addDocumentTab`, then the same edits
  with the tab's id). A link to the tab's file, or its file name in the text,
  goes to the tab (`...edit?tab=<id>`); the tab file's own links to reports work
  as usual. `diff` and `--replace` cover the first tab only. The live render
  test also checks a tab.
- **Decisions for you:** a design doc or report that waits for the user's
  decisions starts its top summary with a "Decisions for you" block: one line
  per decision with the options, the recommendation and the short reply (e.g.
  reply "A" or "B"), each marked open or decided (with the date). The `wl block`
  message repeats the same list, so the dashboard To-do shows the same
  decisions. When the user decides, the agent marks the line decided (date)
  and publishes again.
- **Comments:** `gdoc comments <file.md>` lists the open threads with the text
  they are on; `gdoc reply <file.md> <id> "text" --resolve` answers one.
- **Differences:** `gdoc diff <file.md>` prints what a publish would still
  change in the Doc, one line each: the element (paragraph, table cell, list
  item), its index, the Doc's text or style and the wanted one, with context.
  It changes nothing. When a publish stops with "still differs after N
  passes", the error shows the edits and differences left; run `gdoc diff` to
  see all of them.
- **Sharing:** each publish shares the Doc with the people in
  `~/.config/discord-agent/gdoc_share` (one `email [role]` per line, role
  `writer`, `commenter` or `reader`; no email is sent).

**Setup** (once per machine; `gdoc check` says what is missing, and the harness
logs it at startup):

1. In the [Google Cloud console](https://console.cloud.google.com/), in a
   project of your own, enable the **Google Drive API** and the **Google Docs
   API**, and make an OAuth client ID (type *Desktop app*).
2. Install [rclone](https://rclone.org/install/) and run `rclone config`: a new
   remote named `gdrive`, type `drive`, with your client ID and secret, scope
   `drive.file` (the tool sees only the files it made).
3. Optional settings in `.env`: `GDOC_REMOTE` (default `gdrive`), `GDOC_FOLDER`
   (Drive folder, default `agent-reports`), `GDOC_REGISTRY` (report → Doc map,
   default `data/gdocs.json`), `GDOC_SHARE_FILE`, `GDOC_WEB_REGISTRY`.

## Gmail drafts (`gmail`)

Agents write emails for the user as **Gmail drafts**. They never send email. The
user reviews each draft in Gmail and sends it there. `bin/gmail` is on every
agent's PATH; the onboarding tells agents to use it when the user asks for an
email.

```
gmail draft --to a@b.com --subject "Subject" --body-file body.txt   # prints the draft link
gmail draft ... [--cc ..] [--bcc ..] [--html] [--attach FILE ...] [--reply-to-thread ID [--in-reply-to '<message-id>']]
gmail drafts                 # recent drafts: id, to, subject
gmail delete-draft ID
gmail check                  # what setup is missing
```

**Scope and safety.** Google has no scope for "drafts only". The tool uses
`https://www.googleapis.com/auth/gmail.compose`, which permits drafts and also
send. The tool has no send code: it calls only `users.getProfile` and
`users.drafts` create, list, get and delete, and it refuses every other Gmail
endpoint (`tests/test_gmail.py` checks this). The scope does not give read
access to the mailbox, so `--reply-to-thread` needs the thread ID (and, for
correct threading, `--in-reply-to` with the Message-ID of the mail to answer).

**Token.** `~/.config/discord-agent/gmail_token.json` (mode 0600, outside the
repo; `GMAIL_CONFIG_DIR` changes the folder). The tool refreshes it
automatically and never prints it. Delete the file, or remove the app at
<https://myaccount.google.com/permissions>, to stop the access.

**Setup** (once; the phone is sufficient). The tool uses the OAuth client of
the `gdoc` rclone remote (`gdrive`), so the steps are in the same Google Cloud
project. `gmail check` gives the links with your project number.

1. In the Google Cloud console of the `gdoc` client's project, enable the
   **Gmail API** (APIs & Services > Library > Gmail API > Enable).
2. In Google Auth Platform > Data access (the OAuth consent screen), add the
   scope `.../auth/gmail.compose`.
3. In Google Auth Platform > Audience: if the app is in **Testing**, add your
   Google account as a test user. Tokens of a Testing app expire after 7 days
   (then run the setup again). To stop that, select **Publish app** (In
   production). For personal use, Google does not need to verify the app; the
   consent page then shows "Google hasn't verified this app": select
   Advanced > Go to ... (unsafe).
4. Run `gmail setup` (or ask an agent to run it). It prints a consent URL and
   keeps the PKCE verifier in `~/.config/discord-agent/gmail_pending.json`.
5. Open the URL on the phone, sign in, and approve "Manage drafts and send
   emails".
6. The browser then shows an error page at `http://127.0.0.1:53682/?state=...&code=...`.
   That is correct. Copy the full address of that page.
7. Give the address to an agent, or run `gmail setup --finish '<address>'`.
   Do it within some minutes: the code expires soon, works one time, and works
   only with the verifier on this machine.
8. Run `gmail check`. It says `ok: Gmail drafts work for <your address>`.

At the desktop of this machine, `gmail setup --listen` receives the redirect
itself (no copy step). For a different OAuth client, use
`gmail setup --client-file client.json` (a *Desktop app* client JSON from the
Cloud console).

## Rented GPUs on Vast.ai (`vastio`)

Agents rent Vast.ai GPUs only through `vastio`, from the private repo
[jcl5m1/vast_manager](https://github.com/jcl5m1/vast_manager) (#1575). It adds
spend and host caps, labels for the shared account, a secret guard and host
blocklists. Money is real: the account is prepaid, and a running rental
costs dollars per hour.

Use Vast only when the local GPU and Colab can not do the job (for example
more VRAM or more GPUs than they have).

```
vastio status                    # caps, spend today, burn now (running vs standby), every instance
vastio ls [--all]                # our instances: $/h now, when running, when stopped (--all: whole account)
vastio offers --gpu RTX_4090 --gpu-ram 24 --max-dph 0.6
vastio destroy ID                # only instances with our label
```

Projects (`vastio projects`; config `~/.config/vastio/vastio.toml`):

| Project | Type | Label prefix | Caps |
|---|---|---|---|
| `agents` (default) | expiring-jobs | `agent:` | 20 hosts, 100 USD/day (user 12-26) |
| `llm` | llm | `llm-` (pool `llm-sls`) | 1 host, 20 USD/day |
| `placeframe`, `beacon` | external | `pf-`, `beacon:` | never touched |

- **Cost by state** (checked against the account's charges, #1577):
  running pays GPU + storage (`dph_total`); stopped (`exited`), loading and
  scheduling pay storage only (`storage_total_cost`, about 0.01-0.03 USD/h);
  bandwidth is per GB in every state. `dph_total` of a stopped instance is
  not its cost. A stopped serverless worker is the endpoint's cold worker:
  if you destroy it, the endpoint makes a new one (model download, minutes
  of GPU time).
- **Rent:** there is no `vastio rent` command. Use the Python API with the
  tool's interpreter, `~/.local/share/uv/tools/vastio/bin/python`. Label each
  rental `labels.expiring_label(<agent>, <job>, <expiry epoch>)`
  (`agent:<agent>:<job>:<expiry>`; no `:` in agent or job), then
  `rent.search(...)`, `rent.rent_first(..., hours=...)`, `rent.wait_running`,
  `rent.check_instance`. Destroy the instance when the job ends.
  Recipes: `docs/project-types.md` in vast_manager.
- **Serverless LLM:** `--project llm` with `tools/llm_serverless.py` or
  `qwen-vast` (the tool's interpreter has the `vastai` SDK).
- **Secrets:** no secret goes to a rented host. The guard refuses
  secret-named env vars, PEM keys, and the values in `secret_files`
  (this repo's `.env`, `~/.config/placeframe/**/*.env`). Use pre-signed URLs
  or one-job tokens.
- **Timer:** `vastio-record.timer` (systemd user unit, every 5 min) runs
  `vastio record` for `agents` and `llm` (state and price samples; spend
  today is Vast's charges today, with the accrued spend next to it)
  and `vastio --project agents reap --yes` (destroys our rentals past the
  expiry in their label).
- **Key:** vastio reads `~/.config/vastai/vast_api_key` (the `vastai` CLI's
  file) when `~/.config/vastio/vast_api_key` is absent. Never print or copy it.

Install on a machine:

```
gh repo clone jcl5m1/vast_manager ~/github/jcl5m1/vast_manager
uv tool install -e ~/github/jcl5m1/vast_manager --with vastai   # vastio in ~/.local/bin
# copy ~/.config/vastio/vastio.toml from 28palomas; fix secret_files paths
# key: ./set-key.sh in the repo (hidden prompt), or the vastai CLI's key file
vastio status
```

Every machine that rents also needs the `vastio-record` timer (copy the two
unit files from `~/.config/systemd/user/` on 28palomas; Task Scheduler on
Windows). The samples are local (`~/.local/state/vastio`); spend today comes
from Vast's charges, which cover the whole account. Each sample sees all `agent:` instances on the account, so the
caps count rentals from every machine.

## Shared files (`/files`)

Every instance has a persistent folder for the files its discussion produces:
charts, logs, reports, data. The agent is told about it in its session brief.

```
data/files/<instance-slug>/<path>
  -> {PUBLIC_BASE_URL}/agents/<instance-slug>/<web-token>/files/<path>
```

- Served read-only by the harness proxy (GET/HEAD only), guarded by the same
  per-instance token as live web pages: links are public but unguessable.
- Image links posted in Discord show inline, so the agent can show a chart by
  saving a PNG and linking it, without running a server.
- The folder URL (`.../files/`) is a browsable index, newest first.
- Dotfiles are hidden and not served; paths can't escape the folder.
- `/files [folder]` in a channel lists its files with links.

**On the tailnet (#2408).** Where `PUBLIC_BASE_URL` is unset and
`DASHBOARD_ENABLED` is on, the dashboard server
(`worklog-dashboard-preview.service`) serves the same folders:

```
data/files/<instance-slug>/<path>
  -> https://<tailnet name>:<DASHBOARD_PORT>/f/<files token>/<instance-slug>/<path>
```

- The files token is in `data/dashboard_files_token` (`DASHBOARD_FILES_TOKEN_FILE`,
  mode 600). The bot or the dashboard server makes it once; it is kept, so
  the links stay the same. It is not the dashboard token: a report page can
  not learn the dashboard token from its own URL. To change it, remove the
  file and restart the dashboard unit and the bot.
- The dashboard's tailnet checks apply (Tailscale login, no Funnel,
  `DASHBOARD_ALLOWED_LOGINS`, loopback bind). A wrong token gets 404, and
  these answers never set the dashboard cookie.
- No path outside `data/files/` is served, also not through a symlink, and no
  dotfile (e.g. the old `.preview_token`).
- `.html` is `text/html; charset=utf-8`, text files (`.md`, `.log`, `.csv`, ...)
  are `text/plain`, other files have their normal type, and a folder gives a
  simple index. Every answer has `Content-Security-Policy: sandbox
  allow-scripts allow-popups` (an opaque origin: no cookies, no localStorage,
  no same-origin requests to the dashboard; also for SVG files),
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`.
- The bot finds the tailnet name with `tailscale status --json`
  (`files.link_base`). The onboarding and `/files` give this link.
- Files are kept when an instance is stopped or deleted; remove
  `data/files/<slug>/` by hand to clean up.

**Source gate (#2890).** Real camera pictures must not get into these folders
without a record of their source. The gate applies to the channels in
`FILES_GATE_CHANNELS` (patterns on the channel slug, default
`placeframe,placeframe-*`). `FILES_GATE` is the mode:

- `off`: no check.
- `shadow` (default): serve each file as before. Log each file that `on` would
  refuse, once per file and process.
- `on`: send such a file only with a record. Else the answer is 404
  `No source record`.

`data/files_gate.json` wins over the environment and applies at once, with no
restart: `{"mode": "on", "channels": "placeframe,placeframe-*"}` (both keys are
optional). A bad file or an unknown mode means `on`.

The record is an entry in `data/files/<slug>/sources.json`:

```json
{"version": 1, "files": {"charts/a.png": {"sha256": "...", "source": "drawing",
  "made": "2026-12-31T10:00:00Z", "by": "<worker>"}}}
```

- `source` is `synthetic`, `drawing`, `page` or `capture:<id>`. A capture also
  needs `made` in UTC. The sha256 must be that of the file now.
- These files need a record: pictures and videos (by extension or by content),
  PDF, PostScript, RTF, office files, archives and compressed files, all other
  files that are not text (a NUL byte), and each text file (HTML, SVG, JSON,
  notebook, ...) with an embedded picture (a `data:` URI or base64 data).
- Other text files, `sources.json` and the folder index need no record. The
  index marks files with no record.
- A missing or bad `sources.json` refuses the pictures only.
- The gate uses the resolved path. A link does not help, also not from another
  channel. It checks and sends the same open file.
- One function decides (`files.refusal`). The proxy, the dashboard's shared
  files and the worklog file links (`file?path=`) use it.
- Limits: the gate can not see a wrong `source`. It does not find pictures that a
  script builds from numbers or that text hides on purpose. A process that writes
  into the same open file during the answer can change what is sent. Discord
  uploads, `gdoc` and the agents' own web servers do not use the gate.

`python -m harness.files check <slug>` lists the files that `on` refuses, with
counts by reason (exit code 0: none, 1: some, 2: no such folder).

## Windows machines for agents over SSH (`scripts/windows`)

`scripts/windows/enable-agent-ssh.ps1` makes a Windows machine on the tailnet
usable by agents over SSH for compute. Key exchange is post-quantum only.
Run it as Administrator in Windows PowerShell 5.1 or pwsh. It is safe to run
again on a machine in a half-done state.

```powershell
powershell -ExecutionPolicy Bypass -File enable-agent-ssh.ps1 [-PublicKey '<line>'] [-PublicKeyUrl <url>] [-NoDefaultKey] [-UseInbox]
```

- Installs OpenSSH Server with `winget install Microsoft.OpenSSH.Preview`
  (has ML-KEM). If winget fails, it installs the MSI from the Win32-OpenSSH
  GitHub releases. The last fallback is `Add-WindowsCapability` in a background
  job with a timeout (10 min), because it can hang on Windows Update or WSUS.
  One `sshd` service only: it points to the chosen `sshd.exe`.
- Writes a managed block at the top of `C:\ProgramData\ssh\sshd_config`:
  `KexAlgorithms` with only the PQC hybrids that this sshd supports
  (`mlkem768x25519-sha256`, `sntrup761x25519-sha512[@openssh.com]`), strong
  ciphers and MACs, ed25519 host key, keys only (no passwords). If no PQC kex
  is available, the script stops. It does not use classic kex. It checks the
  config with `sshd -t` and restores the backup on failure.
- Firewall: TCP 22 only from `100.64.0.0/10` and `fd7a:115c:a1e0::/48`. It
  disables the default OpenSSH rules.
- DefaultShell is pwsh 7 if installed, else `powershell.exe`. The agent key
  (default: the 28palomas harness key) goes into
  `administrators_authorized_keys` (ACL: Administrators and SYSTEM only) and
  `~\.ssh\authorized_keys`, without duplicate lines.
- Service stop and start use `sc.exe` with a wait loop and a timeout, not
  `Restart-Service`. Each step prints `[n/12]` and the time, so you can see a
  hang. Log: `C:\ProgramData\agent-ssh\setup.log`.
- The summary shows hostname, whoami, tailscale IP, OpenSSH version,
  effective kex, GPU and the `ssh` command to test from 28palomas.

### Turn on when mains power returns, without BIOS setup (`power-on-ac.ps1`)

`scripts/windows/power-on-ac.ps1` is only for a Gigabyte B550M K with a Ryzen 5 5500
(`arcade-rtx5070`). It sets the power-failure option of the AMD chipset register PMx5B
(`0xFED8035B`) to "always on" through the Gigabyte WMI class `GSA1_ACPIMethod`.
The register values are `0x44` (always off, from the BIOS) and `0x55` (always on).

```powershell
powershell -ExecutionPolicy Bypass -File power-on-ac.ps1 -Check     # read only
powershell -ExecutionPolicy Bypass -File power-on-ac.ps1 -Install   # as administrator
powershell -ExecutionPolicy Bypass -File C:\ProgramData\power-on-ac\power-on-ac.ps1 -Remove
```

- The BIOS writes its own value at each boot. The task `power-on-ac` runs as SYSTEM at startup,
  after a resume and one time each day, and writes "always on" again.
- If the power fails after the BIOS starts and before the task runs, the PC stays off.
- The script does nothing if the board, the CPU, the chipset id or the register pattern is wrong.
  Log: `C:\ProgramData\power-on-ac\power-on-ac.log`.
- The iTE Super I/O chip can also control the restart. The script does not read or write it.
- The permanent solution is the BIOS option Settings > Platform Power > AC BACK = Always On.
- `arcade-rtx5070` also has these Windows settings, so that it recovers without a person:
  `bootstatuspolicy ignoreallfailures`, `recoveryenabled no`, Tailscale `--unattended=true`,
  and restart actions for `sshd`.

## Ubuntu Server machines (`scripts/ubuntu`)

`scripts/ubuntu/make-autoinstall-usb.py` makes a USB stick that installs Ubuntu
Server on a PC (amd64, UEFI) with no questions. After the install the machine
joins Wi-Fi and the tailnet by itself, with SSH by key only. Run it on macOS or
Linux; it needs only Python 3.9 or newer.

```bash
python3 scripts/ubuntu/make-autoinstall-usb.py [--iso <file>] [--rebuild] [--no-agent-key]
```

- **Stick:** the wizard lists USB disks only. If the stick already has Ubuntu
  Server on a writable partition, it keeps the image and changes only the setup.
  If not, it **erases the stick** after you type `erase <disk>`, downloads the
  newest LTS image, checks its SHA-256, copies it and checks each file. Use a
  stick of 4 GB or more. The image stays in `~/.cache/discord_agent/ubuntu`.
- **Questions:** machine name, timezone, disk serial, login, SSH key, Wi-Fi name
  and password, and Tailscale key. It also offers to authorize the 28palomas
  agent key. The installer finds the Wi-Fi card by itself.
- **Disk serial:** get it on the machine with `lsblk -dno NAME,SIZE,MODEL,SERIAL`.
  With a serial, the stick **erases that disk with no question** 5 seconds after
  it starts. Without one, the installer stops and asks for the disk.
- **No second install:** after the install, the stick starts the installed system.
  Run the wizard again to install the same machine again.
- **Secrets:** the stick holds the Wi-Fi password and the Tailscale key. Use a
  one-time key, and delete `autoinstall.yaml` from the stick after the install.
- **No keyboard on the machine:** if it runs Linux, plug in the stick and run
  `sudo bash boot-usb-once.sh` there. It starts the stick on the next restart only.
- Tailscale log on the new machine: `journalctl -u tailscale-firstboot`.

## Remote compute nodes over SSH (`msi-gp66`, `arcade-rtx5070`, `zbox`, `pf-mac`)

Work items 2583, 2587 and 2769. Agents on 28palomas-rtx3090 can run jobs on four more machines over SSH.
The onboarding (`_remote_nodes` in `harness/bot.py`) tells agents about them.

| Node | Access | Hardware | Software | Use it for |
|---|---|---|---|---|
| `msi-gp66` | `ssh msi-gp66` (user AcradeProfile, key login, PQC kex only) | Windows 11 laptop, RTX 3080 Laptop GPU 8 GB, about 1.1 TB free on C: | Windows PowerShell 5.1 (no bash, no WSL), Python 3.12, uv | PyTorch, ONNX, OpenCV, ffmpeg |
| `arcade-rtx5070` | `ssh arcade-rtx5070` (user ArcadeProfile, key login; its OpenSSH 9.5 has no PQC kex) | the user's Windows 11 arcade PC, RTX 5070 12 GB, Ryzen 5 5500 (6 cores), 32 GB RAM, about 430 GB free on C: | Windows PowerShell 5.1, Python 3.12, uv (`.local\bin\uv.exe`), no ffmpeg | PyTorch jobs (large inputs only if there is time for the download), always through `noderun` |
| `zbox` | `ssh zbox` (user johnny) | Linux mini PC, Intel i5-7500T (4 cores), 7 GB RAM, 97 GB free, NVIDIA GTX 1050 Mobile, 2 GB VRAM (Pascal, sm_61); a Pixel 10a on USB | Ubuntu 26.04, Python 3.14, NVIDIA driver 580 (CUDA works), adb | ffmpeg NVDEC/NVENC, small CUDA jobs, small CPU jobs |
| `pf-mac` | `ssh pf-mac` (user pfbuild, not an admin, key login, PQC kex) | the user's MacBook Air M3, 8 CPU cores, 8 GB RAM, about 45 GB free | macOS 27, Xcode 27.3 | iOS builds, small compute jobs, configuration, always through `macnode` |

- **msi-gp66:** a base venv with torch 2.11+cu128 and numpy is in
  `C:\Users\AcradeProfile\agent-work\smoke\.venv`. Put work in
  `C:\Users\AcradeProfile\agent-work\<agent>-<item>`. Inline `python -c` quoting
  breaks over SSH: send a script on stdin (`ssh msi-gp66 'python -' < script.py`)
  or copy files with `scp`. It has no WSL, so vLLM, Triton and bash do not work.
  It is the user's laptop: it can sleep or go offline.
- **arcade-rtx5070:** the base venv `C:\Users\ArcadeProfile\agent-work\smoke\.venv` has torch 2.16.0+cu132,
  torchvision and numpy. The GPU is Blackwell (sm_120): it needs cu128 or newer wheels. Put work in
  `C:\Users\ArcadeProfile\agent-work\<agent>-<item>`. It is the user's arcade PC. First check that it is free:
  `ssh arcade-rtx5070 'python agent-work\bin\noderun.py check'`. Run every job through `noderun` (below).
  It has Wi-Fi only (2.4 GHz). Measured on 12-30: 0.36 MB/s from 28palomas, 0.75 MB/s to 28palomas, and 3.6 MB/s
  from the internet. This is one sample: the speed varies (user 12-30), so measure it before a large transfer.
  A job with large inputs is OK if there is time for the download. Let the PC download public files itself. Standby on AC power is off since 12-30 (user
  request). SSH config on 28palomas: a `Host arcade-rtx5070` block without a `KexAlgorithms` line.
- **zbox:** put work in `~/agent-work/<agent>-<item>`. The GPU is Pascal (sm_61):
  current torch cu128 wheels do not support it. Use a uv venv with Python 3.12 and
  torch from the cu126 index only (`--index-url https://download.pytorch.org/whl/cu126`,
  no PyPI extra index: uv then takes the cu132 wheel). Its sm_60 code runs on sm_61.
  The driver is headless (no NVDEC/NVENC libraries): use `~/agent-work/bin/ffmpeg`,
  a static ffmpeg 8.1 with the user-space NVDEC/NVENC libraries of driver 580.196.11
  (work item 2605). If the driver version changes, these libraries must change too.
  The Pixel 10a is on zbox USB
  (adb works there); placeframe manages that phone.
- **pf-mac:** the user's laptop (user rule of 12-30). Use it only when it is on AC
  power and not on the user's phone hotspot (johnnyFi), and keep at least 1 GB of
  physical RAM available. Run every job through the guard
  `~/agent-work/bin/macnode run --mem-mb <estimated MB> -- <command>`. If
  `~/agent-work/bin/macnode check` fails, do not use the Mac. Put work in
  `~/agent-work/<agent>-<item>`. Placeframe builds its iOS app in `~/pf_build`.
- **GPU order** (where these nodes are reachable): 1. the local GPU; 2. arcade-rtx5070 (if
  the job fits 10 GB and Windows); 3. msi-gp66 (if the job fits 8 GB and Windows); 4. Colab; 5. Vast.ai.
- **Sharing:** one job per node at a time. Take a lease first:
  `wl lease node-msi-gp66 --ttl 3600 --why "..."` (or `node-arcade-rtx5070`, `node-zbox`, `node-pf-mac`). Renew it for a
  long job, and `wl unlease` it at the end. Delete your work folder on the node
  when the work item is done.
- **System changes:** never change system settings or install system-wide on a
  node. Ask the coordinator (harness-2).
- **Gating:** the onboarding names a node only if `HARNESS_REMOTE_NODES`
  (default `msi-gp66,arcade-rtx5070,zbox,pf-mac`; empty removes the paragraph) names it and the ssh
  config of the host (`REMOTE_NODES_SSH_CONFIG`, default `~/.ssh/config`) has a
  `Host` entry for it. So only 28palomas shows the paragraph. To add a node, add
  its text to `_REMOTE_NODE_TEXT` and raise `BRIEF_VERSION`.
- Setup scripts: [Windows](#windows-machines-for-agents-over-ssh-scriptswindows),
  [Ubuntu Server](#ubuntu-server-machines-scriptsubuntu).

### The guard of the arcade PC: `noderun` (`scripts/windows/noderun.py`)

`scripts/windows/noderun.py` is deployed on arcade-rtx5070 as `agent-work\bin\noderun.py` (copy it with `scp`).
It uses the Python standard library only. msi-gp66 has no such guard.

- `noderun.py check`: prints "free" and exits 0. If the PC is not free, it prints the reason and exits 75.
- `noderun.py run -- cmd...`: does the check, then runs the command with below-normal priority. It checks every 5 s.
  If the PC is not free, it stops the job and all its child processes, and exits 76.
- "Not free": Steam runs a game (`RunningAppID` is not 0), or a process outside the job uses 25 % or more of a GPU
  engine in two checks in a row. A user who only reads or types is not seen.
- If noderun is stopped, Windows stops the job. If the SSH connection drops, the job and the guard continue.
- `NODERUN_FAKE_FILE` names a file with a fake value for a test: `appid 123` or `gpu 60`.

### The Mac guard: `macnode` (`scripts/mac/macnode.sh`)

`scripts/mac/macnode.sh` is deployed on pf-mac as `~/agent-work/bin/macnode`
(copy it with `scp`). It is bash 3.2 and needs no installs and no sudo.

- `macnode check [--mem-mb N]`: exit 0 only if the Mac is on AC power, is not on
  the phone hotspot, and available RAM minus N is at least 1024 MB. Else it prints
  one line with the reason and exits 75.
- `macnode run [--mem-mb N] -- cmd...`: does the check, then starts the command in
  its own process group and checks every 5 s:
  - available RAM below 1024 MB: SIGSTOP to the job's process group; SIGCONT when
    it is at 1536 MB or more again. Below 1024 MB for 120 s: stop the job.
  - AC power lost or the hotspot found: pause the job the same way.
  - paused for 10 min (any reason): stop the job.
  - "Stop" is SIGTERM, then SIGKILL after 10 s. macnode exits with the job's code.
    It sends signals only to the process group of the job that it started.
- `macnode avail`: the available RAM in MB.
- **Available RAM** = (free + inactive + speculative + purgeable pages) × page
  size, from `vm_stat`. This is less than the "free percentage" of
  `memory_pressure -Q` (`kern.memorystatus_level`), because that also counts
  compressible memory. Example on 12-30: `vm_stat` gave about 2.1 GB,
  `memory_pressure` 51 % (4.2 GB). macnode uses the safer value.
- **Hotspot detection:** macOS hides the Wi-Fi SSID from this user (location
  privacy). An iPhone Personal Hotspot always gives an address in
  172.20.10.0/28 with router 172.20.10.1. So macnode checks each physical
  interface with an IPv4 address (not utun, which is Tailscale): the address,
  the router (`ipconfig getoption <if> router`) and the hardware port name
  (`iPhone USB`, `Bluetooth PAN`: a tethered phone). It also compares the SSID
  from `ipconfig getsummary en0` with johnnyFi when macOS shows it.
- Test overrides (not for real jobs): `MACNODE_MIN_MB`, `MACNODE_RESUME_MB`,
  `MACNODE_INTERVAL`, `MACNODE_LOW_GRACE`, `MACNODE_COND_GRACE`, and
  `MACNODE_FAKE_FILE` (when the file exists, its first line is a fake failure
  such as `on battery power`, or `avail N` for a fake available RAM of N MB).

## Compute benchmark (`scripts/bench`)

`scripts/bench/compute_bench.py` is a short benchmark for one machine (work item 2584): system data, CPU
(numpy fp64 matmul, 1 thread and all threads; RAM copy), GPU (torch CUDA or Apple MPS: fp32/fp16/bf16 matmul,
device and host-to-device copy, ResNet-50 fp16), and a 1 GB disk write and read. It prints one JSON line.
The results of all machines are in `data/compute_bench.json` (the compute manager can read it). The report is
`data/files/harness-2/reports/compute-benchmark.html`.

Re-run for one machine:

1. Take the node lease if the node has one: `wl lease node-<host> --ttl 1800 --why "benchmark"`.
   Look first: GPU use (`nvidia-smi`), a game or another job. Do not run over other work.
2. Run the script on the node and keep the JSON line:
   - Linux: `scp scripts/bench/compute_bench.py <host>:` then
     `ssh <host> 'python3 compute_bench.py --note "..."' > out.json`. If torch or numpy is missing, make a temporary
     venv (`uv venv ~/bench-venv && VIRTUAL_ENV=~/bench-venv uv pip install numpy torch torchvision`) and delete it after.
     With `heavy` on the node, run it through heavy (`heavy --class gpu-short --mem 6G --gpu-mem 2 -- ...`).
   - Windows: send the script on stdin to a venv with torch:
     `ssh <host> 'C:\path\to\.venv\Scripts\python.exe - --note "..."' < scripts/bench/compute_bench.py > out.json`.
   - Colab: `heavy --class colab --gpu T4 --colab-in compute_bench.py -- python compute_bench.py --t0 $(date +%s.%N) --machine colab-t4`
     (`--t0` gives the startup time).
   - Small machines: `--disk-mb 256 --mem-mb 128`. Only some parts: `--parts sys,cpu`.
3. Network from 28palomas: `python3 scripts/bench/compute_bench.py net <ssh host> --machine <key> >> out.json`.
4. Merge and make the report:
   `python3 scripts/bench/compute_bench.py merge data/compute_bench.json < out.json` and
   `python3 scripts/bench/make_report.py data/compute_bench.json data/files/harness-2/reports/compute-benchmark.html`.
   Remove the `status` of the machine in the JSON if it was "offline, test later". Commit the JSON.
5. Delete the script, the venv and `~/bench-scratch` on the node. Release the lease.

## Passkey sudo: approve a sudo command with a passkey (#2649)

You can approve a sudo command from the dashboard with a passkey (for example the Pixel's screen lock).
You do not type a password, and you do not need the web terminal.
A root service on the target machine checks the passkey and runs the exact command.

**Install and enroll (once)**

1. On 28palomas, run: `sudo bash ~/github/jcl5m1/discord_agent/scripts/passkey-sudo/install.sh`.
   It installs the root helper (`passkey-sudo.service`) and starts it.
2. Open the dashboard on the phone. Open **Terminal**, **More**, **Passkey**. Tap **Enroll a passkey**.
   The page shows a fingerprint and an install command with `--enroll <fingerprint>`.
3. Run that command in a terminal on 28palomas. It shows the fingerprint and asks y/N.
4. Another Linux machine: on 28palomas, run `bash scripts/passkey-sudo/deploy.sh <ssh host> [fingerprint]`.
   It copies the helper and the public key file over ssh, then runs `install.sh` there with sudo.
   sudo asks for the password of that machine. install.sh shows the fingerprint and asks y/N.
   The same passkey works on all machines.
5. All Linux and macOS hosts with one command (#2674): on 28palomas, run
   `bash ~/github/jcl5m1/discord_agent/scripts/passkey-sudo/deploy-all.sh` (not with sudo).
   It probes the hosts of `~/.ssh/config` and the tailnet hosts (msi-gt72s, gx10-645d, zbox, acerhelios300,
   arcade-rtx5070) over ssh in BatchMode. It skips a host that does not answer, a host that is not Linux or macOS, a second
   name of the same machine, and a host that runs the current helper (SHA-256 of `harness/passkey_sudo.py`) with
   your passkey. For each other host it runs `install.sh` (28palomas) or `deploy.sh` (another host).
   sudo asks for the password of each such machine once. Then it checks each host again.
   `--dry-run` shows the plan only. `--enroll <fingerprint>` picks the passkey. Host names as arguments
   replace the default list. Run it again after a helper update.
6. macOS (#2650, for example pf-mac): `deploy.sh pf-mac` (or `deploy-all.sh`) copies the files to
   `~/agent-work/passkey-sudo-install/` on the Mac. The ssh user (pfbuild) is the agent user. It is not an admin,
   so it cannot use sudo. deploy.sh then prints one command and exits with code 3 (deploy-all shows MANUAL).
   On the Mac, in a Terminal of an admin account, run that command:
   `sudo bash /Users/pfbuild/agent-work/passkey-sudo-install/install.sh --agent pfbuild --keys /Users/pfbuild/agent-work/passkey-sudo-install/keys.json`.
   install.sh runs `install-macos.sh`. It makes a root-owned venv `/opt/passkey-sudo/venv` with `/usr/bin/python3`
   (Xcode or the Command Line Tools) and installs `cryptography` in it as root (pip, wheels only). It installs the
   launchd daemon `/Library/LaunchDaemons/com.placeframe.passkey-sudo.plist` and starts it, then asks y/N for the
   passkey. `bash install-macos.sh --plan --agent pfbuild` shows each step and changes nothing.

**Use**

- A sudo command in a block message gets the button **Approve with passkey**: a command with **Copy to terminal**,
  and a sudo command inside a sentence (for example `(1) sudo ~/x/tune.sh swappiness 10 -- sets ...` or
  `` run `sudo smartctl -a /dev/nvme0` and paste ``). A comment after ` -- ` is not part of the command.
  The button is also in the terminal backlog. **Terminal**, **More**, **Passkey**, **Run as root…** opens the
  same form with an empty command.
- The form has the command (you can change it), a check box for each host and **All hosts**, a working folder
  and the work item. **Review** asks the helper of each chosen host for a request.
- The dialog shows, for each host: the command, the text that runs, the folder, the full script text (for a
  frozen script), warnings, and the SHA-256. Tap **Approve with passkey** and unlock the passkey once.
  One approval runs the command on all the chosen hosts.
- Each helper runs the command as root (timeout 10 minutes). The dialog shows the exit code and the end of the
  output for each host. With a work item, the dashboard writes a `wl note` for each host on it.

**Command forms (#2674)**

- `sudo bash <script>`, `sudo sh <script>` and `sudo <script>` (a `#!` file) freeze the script: the helper
  copies it at request time and runs the copy.
- `~` and `$HOME` are the home of the agent user, not `/root`.
- A relative script path needs a working folder. `cd <folder> && sudo sh ops/x.sh` gives it. Else the dashboard
  uses the checkout under `~/github/` whose name is the topic of the work item (or a folder of
  `WORKLOG_TOPIC_ALIASES`, or the owner name), if that checkout has the file. Else the form lists the
  checkouts that have the file, and you pick one. The dialog shows the absolute path.
- A line with `&&`, `||`, `|`, `;`, redirects, or more than one sudo part runs as one root `bash -c`, without the
  leading `sudo` of each part (a `sudo` with an option, such as `sudo -u arnab`, stays). The hash covers the full
  text. The dialog warns that the whole line runs as root, and names the parts that had no sudo
  (for example `git pull` then makes root-owned files). Scripts in such a line are not frozen.
- A command that has `sudo` only inside quotes (`ssh host 'sudo ...'`) is not offered and is refused.
- macOS (pf-mac, #2650): the same command forms. The command runs with `/bin/bash` (bash 3.2) as root, with
  `HOME=/var/root`. Windows is not supported.
- Root commands on a machine: `sudo passkey-sudo list`, `sudo passkey-sudo revoke <fingerprint>`,
  `sudo passkey-sudo enroll [--keys FILE] [fingerprint]`. The log is `/var/lib/passkey-sudo/log.jsonl`
  (macOS: `/var/db/passkey-sudo/log.jsonl`; daemon output `/var/log/passkey-sudo.log`).

**Security model**

- All agents run as the same Unix user as the dashboard. Nothing that this user can do alone runs a root command.
  Only a fresh assertion of an enrolled passkey does.
- The helper runs as root from `/opt/passkey-sudo` (root-owned copy) with the system Python in isolated mode
  (`-I`) and the system package `python3-cryptography`. It imports no file that the agent user can write.
- It listens on `/run/passkey-sudo/sock` (mode 0660, the agent user's group). It accepts only root and the agent
  user (SO_PEERCRED). Its state (`/var/lib/passkey-sudo`, mode 0700) holds the enrolled public keys, the script
  copies, the results and an append-only log.
- A request gives a request id and a challenge: 16 random bytes followed by SHA-256(host, command, working
  folder, script). So the passkey signs the hash of what runs. A request expires after 5 minutes. Each challenge
  has one attempt.
- Several hosts, one assertion (#2674): the helper of each host makes its own request. The page asks for one
  assertion whose challenge is SHA-256 of `passkey-sudo-batch-v1\0` and the JSON list
  `[[host, id, challenge, hash], ...]` of all the requests. Each helper gets the assertion and the list. It
  checks that its own request is in the list once, with its own host, challenge and hash, and that the list
  hash is the signed challenge. Then it does all its other checks. A list without the host, or with another
  command for it, is refused. The assertion cannot run again: each request has one attempt.
- Sign counter: each helper keeps its own counter for each passkey. One assertion has one counter value, and
  each helper sees it once, so the rule "the counter increases" holds on each helper. A passkey that always
  sends 0 (Android) passes when the stored counter is 0. Two names of one machine in one approval run once.
- The helper checks the assertion itself: enrolled credential, signature over
  authenticatorData || SHA-256(clientDataJSON), type `webauthn.get`, challenge, origin
  `https://28palomas-rtx3090.tail3fa327.ts.net:8100`, rpIdHash of `28palomas-rtx3090.tail3fa327.ts.net`,
  UP and UV flags, and the sign counter. It also checks the host name and the hash.
- For `sudo bash <script>` (or `sudo <#! script>`), the helper reads the script with the agent user's rights at
  request time and runs its root-owned copy. A later change to the file does not run.
  Files that the script reads are not frozen. The dialog warns about other paths that the agent user can change.
- Enrollment needs root: the page saves the public key in `~/.local/state/passkey-sudo/keys.json`, but only
  `passkey-sudo enroll` (under sudo, with a y/N and the fingerprint) adds it to the helper.
- Transport: 28palomas uses the socket. Another host gets
  `ssh -o BatchMode=yes <host> /usr/local/bin/passkey-sudo-client` (JSON on stdin). No new port is open.
  The transport needs no trust: each helper makes its own challenge and checks the assertion.
- Limit: the dashboard page comes from the agent user. A changed dashboard can show one command and ask the
  passkey to approve another. This is the same trust as a sudo password typed into a terminal of the agent user.
  It is not worse: an assertion runs one command once; a password can be used again. The log keeps each
  command and its hash.
- Only logins in `DASHBOARD_TERMINAL_USERS` can use the passkey routes.

**Platforms.** Linux with systemd, and macOS with launchd (#2650). Windows (an elevated service over OpenSSH) is
not done yet. The protocol and the WebAuthn checks are the same on each system.

- macOS peer check: `LOCAL_PEERCRED` (a `struct xucred`, the data of `getpeereid`), not `SO_PEERCRED`.
- macOS paths: socket `/var/run/passkey-sudo/sock` (a root-owned folder, mode 0750, group of the agent user).
  The group is usually `staff`, so other local users can connect, but the peer check refuses them.
  State `/var/db/passkey-sudo` (mode 0700).
- macOS Python: a root-owned venv `/opt/passkey-sudo/venv` with `cryptography`. The install refuses a Python that
  the agent user can change (`passkey_sudo.py check-python --agent USER --path PYTHON` lists such files).
  Homebrew's Python belongs to the user that installed Homebrew, so the install does not use it.
- An Xcode update can change `/usr/bin/python3`. If the venv then breaks, run the install command again.

## Worklog disaster recovery (`harness/wldr.py`)

Work item 2608: the worklog data of 28palomas-rtx3090 stays safe if that machine is lost.
A standby server (a machine that takes over at once) is a later step; this part keeps the data and tests the restore.

**What is backed up, and where**

| What | How | Where | History |
|---|---|---|---|
| `data/worklog.db` | Litestream, continuous (about 1 s behind), unit `worklog-litestream.service` | `zbox:~/worklog-dr/litestream` (SFTP) | 7 days |
| `data/worklog.db` (SQLite backup API copy), `data/instances.json`, `data/worklog_token`, `data/worklog_token_nonraw`, `.env` | `python -m harness.wldr snapshot`: one tar, zstd, encrypted with `age`; timer `worklog-dr-snapshot.timer` (daily 03:30) | `zbox:~/worklog-dr/snapshots` and Google Drive folder `worklog-dr` (rclone remote `gdrive`) | one a day for 30 days, one a week for 1 year |

- The age public key is `harness/wldr_recipient.txt` (a post-quantum age key: decrypt with age v1.3 or newer).
  The private key is `~/.config/worklog-dr/age.key` (mode 600) on 28palomas, a copy at `zbox:~/.config/worklog-dr/age.key`
  (outside the backup folder), and an offline copy with the user (password manager). Never print it.
- `zbox:~/worklog-dr/bin` has `age`, `age-keygen` and `litestream` (Linux x86_64), so a restore needs no download.
- Litestream sets `worklog.db` to WAL mode and does the checkpoints itself; the worklog server needs no change.
  Litestream adds the tables `_litestream_seq` and `_litestream_lock` and keeps its state in `data/.worklog.db-litestream/`.
  Never copy a live `worklog.db` with `cp`: use the backup API (`wldr snapshot`) or `litestream restore`.
- The restore test, `python -m harness.wldr verify` (timer `worklog-dr-verify.timer`, daily 15:30), runs on 28palomas.
  For zbox and Drive, it downloads the newest snapshot, decrypts it, runs `PRAGMA integrity_check` and counts the work items.
  It restores the Litestream replica to a file under `~/.cache/worklog-dr/` and makes sure that it has all events of the live database.
  It posts a Discord alert (as the health monitor) only when the newest snapshot is older than 26 h, a restore fails or a check fails.
  It posts nothing on success. `python -m harness.wldr status` shows the last results (`data/wldr_state.json`).
- Install (28palomas only, not on every machine): `python -m harness.wldr install --enable` writes
  `~/.config/worklog-dr/litestream.yml` and the units, then starts them. The DR host is `WLDR_HOST` (default `zbox`, an `~/.ssh/config` name).
- Each bot also keeps its own `worklog.db` from the `#worklog` Discord channel (see "Transport"). Thus the events are also on
  every other machine that runs the bot (gx10-645d). The backups add what is only on 28palomas: the local tables
  (`reads`, `meta`, `dispatches`), the agent instances, the tokens and `.env`.

**Restore on a new machine**

1. Install the harness (section "Install in one line" or "Setup"), but do not start it yet:
   `git clone ... ~/github/jcl5m1/discord_agent`, then `./setup.sh`. Stop the units if setup started them:
   `systemctl --user stop discord-agent.service worklog-dashboard-preview.service`.
2. Get the tools: `scp zbox:worklog-dr/bin/{age,litestream} ~/.local/bin/` (or the GitHub releases of
   FiloSottile/age v1.3 or newer and benbjohnson/litestream). Do not use the age of Ubuntu 26.04 (v1.2): it cannot read the key.
3. Get the private key: `install -d -m 700 ~/.config/worklog-dr`, then
   `scp zbox:.config/worklog-dr/age.key ~/.config/worklog-dr/` (or paste the offline copy), `chmod 600 ~/.config/worklog-dr/age.key`.
4. Get and decrypt the newest snapshot (from zbox, or from Drive: `rclone copy gdrive:worklog-dr/<name> .`):
   ```bash
   mkdir -p ~/wldr-restore && cd ~/wldr-restore
   scp zbox:worklog-dr/snapshots/$(ssh zbox 'ls ~/worklog-dr/snapshots | tail -1') .
   age -d -i ~/.config/worklog-dr/age.key worklog-*.tar.zst.age | zstd -d | tar -x
   ```
5. Put the files in place (`R=~/github/jcl5m1/discord_agent`):
   `cp data/instances.json data/worklog_token* $R/data/`, `cp .env $R/.env`, `chmod 600 $R/data/worklog_token* $R/.env`.
   Check `.env` for paths of the old machine (`DEFAULT_WORKDIR`, `DISK_OFFLOAD_TO`, `GDOC_*`).
6. The database: the Litestream replica is newer than the snapshot (seconds, not up to a day). Make a config for it:
   on 28palomas it was `~/.config/worklog-dr/litestream.yml`; `cat` it from the snapshot machine or write it again with
   `python -m harness.wldr install` (with `path:` the new `data/worklog.db`). Then
   `litestream restore -config ~/.config/worklog-dr/litestream.yml -o $R/data/worklog.db $R/data/worklog.db`.
   Without the replica, use the snapshot: `cp worklog.db $R/data/worklog.db`. Check it:
   `sqlite3 $R/data/worklog.db 'pragma integrity_check'` (must print `ok`).
7. Start the harness: `systemctl --user start discord-agent.service worklog-dashboard-preview.service`.
   The bot replays the `#worklog` channel and adds the events that came after the backup. Check with `wl status`.
8. Start the backups on the new machine: `python -m harness.wldr install --enable`.
   Litestream must start a new replica for the new database: move the old replica folder first
   (`ssh zbox 'mv ~/worklog-dr/litestream ~/worklog-dr/litestream-old'`).
9. Other machines: each bot uses its own worklog server (`WORKLOG_URL` is `http://127.0.0.1:8091` by default), so
   nothing changes there. If a machine or tool has `WORKLOG_URL` set to the old machine, set it to the new machine's
   tailnet name and restart it. Update the 28palomas names in the onboarding (shared files link, dashboard link) if the name changes.
10. Delete `~/wldr-restore` (it holds plain secrets).

## External triggers (CI failures, GitHub Actions, webhooks)

Other systems can start or continue an agent turn by calling a token-protected
endpoint on the same public URL the agent web servers use:

```bash
curl -fsS -X POST "$PUBLIC_BASE_URL/agents/_triggers/<name>" \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"workflow": "CI", "url": "https://github.com/...", "sha": "abc123"}'
```

Each trigger names an **instance** (a template filled from the event, e.g.
`ci-{repo}`, or a fixed existing name) and a **prompt** template. Triggered
instances are ordinary instances:

- **existing, live instance** — the event runs as its next turn (the session resumes);
- **missing instance** — a channel is created in the agents category and a new
  session starts (trigger's workdir/provider/model, else the defaults), exactly like `/new`;
- **channel deleted** — recreated, like `/resume`;
- **`/stop`ped instance** — skipped (default), or resumed if the trigger has `if_stopped: resume`.

So `/stop`, `/resume`, `/delete`, `/model` and `/list` all work on them. The
channel shows a `⚡ trigger … fired` note before the turn.

Manage triggers on the host (the token is printed once; only its SHA-256 is
stored in `data/triggers.json`); `/triggers` lists them in Discord:

```bash
.venv/bin/python -m harness.triggers add ci-myrepo \
    --instance "ci-myrepo" --workdir ~/code/myrepo --provider claude \
    --prompt "The {workflow} run on {branch} failed: {url}. Diagnose and fix, or ask me." \
    --dedupe "{workflow}:{sha}" --max-per-hour 6
.venv/bin/python -m harness.triggers list | rotate <name> | remove <name>
```

Safety: unknown trigger and bad token both get 401; events are capped at 64 KB;
each trigger is rate-limited and can de-duplicate on a key; event values are
inserted as single, length-capped lines and the full event is appended as a
fenced block that the agent is told is untrusted data, not instructions.

## Adding another provider

Implement the `AgentProvider` interface in `harness/providers/` (see `claude.py`
for a complete example) and import it at the bottom of `base.py`:

```python
from .base import AgentProvider, StreamEvent, register

@register("mycli")
class MyProvider(AgentProvider):
    models = {"fast": "my-fast-model"}  # aliases offered in /new and /model
    default_model = "fast"

    async def run_turn(self, workdir, prompt, session_id=None, model=None):
        cmd = ["mycli", "--model", self.resolve_model(model), "-p", prompt]
        # spawn, stream, yield StreamEvent(kind="text"/"done"/"error"),
        # and yield session_id on the "done" event
```

It then shows up as a `provider` choice in `/new`. The harness, instance store,
streaming UI, and resume-on-message logic are all provider-agnostic.

## Usage limits (Claude, kimi)

When the account's Claude usage limit stops a turn (`harness/limits.py`), the
harness reads the reset time from the CLI's `rate_limit_event` (status
`rejected`, `resetsAt`) or from its error text ("resets 9pm"), and:

- posts "⏸️ Claude usage limit reached … continues at <time>" in the channel,
- records the cut-off turn in `data/usage_limit.json` (it survives a restart),
- makes every Claude turn wait until 1 minute after the reset (the limit is per
  account), without holding a turn slot, and offers no work items meanwhile,
- then gives each cut-off channel a turn to continue the work. A message you
  send meanwhile runs at that time too, together with the cut-off work.

If the reset time is unknown, it tries again after 30 minutes.

**Model fallback chain.** Before any of this, a turn whose Claude model hits its usage
limit continues at once on the next model of `CLAUDE_MODEL_CHAIN` (default
`claude-fable-5-2,claude-opus-5-5,claude-sonnet-5-5`), in the same session, with a
`[usage limit]` note and the request. The channel shows "🔀 Fable 5.2 limit reached: using
Opus 5.5 until <time>". Each model's reset time is kept in `data/usage_limit.json`
(`models`). An alias (`fable`, `opus`) maps to its model ID; a model that is not in the
chain has no Claude fallback. Only when every model from the agent's own one down is
limited does the account gate above apply (it ends when the first of them resets), and the
turn goes to the secondary provider, or waits when there is none. At each turn start the
agent uses its own model again once its reset has passed. An account-wide limit makes each
model fail at once, so the turn reaches the secondary in seconds.

**Kimi usage limits.** kimi gives no limit text when its quota is used up: every prompt fails
in seconds with "Prompt turn ended with reason: failed". So when a kimi turn fails before any
output, the provider asks the kimi usage API (as `/usage` does; at most 15 s, the answer is
kept 5 minutes). If the 5-hour or weekly window is 100 % used, the turn ends with a limit,
not a crash: the kimi limit is kept in `data/usage_limit.json` (`providers`) until the reset,
the session is kept, and the agent's secondary (`/model secondary:claude`) runs the turn. With
no secondary, the channel shows "kimi weekly limit reached; this agent waits until <time> (or
switch it with /model)", the turn continues by itself after the reset, and the agent gets no
work items meanwhile. A kimi limit on the secondary of a Claude agent does not change the Claude
gate; the turn then waits for the primary.

## Token use: context guard and `wl usage`

Each model call of a turn reads the session's whole context again (mostly cache reads). A
coordinator session at 450k tokens costs 450k per call, also for a turn that only reads an
acknowledgement. Measured on 28palomas (12-06, 24 h): the main sessions read 133M tokens in 366
calls, as much as all 1,290 subagent calls.

- **Context guard (`CONTEXT_COMPACT_TOKENS`, default 200000; 0: off).** The Claude provider
  reports the context size of each model call (input + cache reads + cache writes). When the
  last call of an agent's session read this much or more, the harness sends the CLI
  `/compact` (with instructions to keep claims, running jobs and subagents, open asks and
  current commits) before the agent's next turn, then posts "🧹 context compacted (450k → 30k
  tokens)" in the channel. The next prompt repeats the harness onboarding. A new turn starts a
  new CLI process, so no background task of the session runs then and none is lost. If
  `/compact` fails, the guard tries again after 1 hour.
- **Mail that needs no answer waits** for the next turn (see Shared worklog, `DIGEST_MIN`).
- **`wl usage [--hours 24]`** shows, per agent session on this machine (main session and its
  subagents apart): calls, average context per call, context sum, cache reads, cache hit
  (reads / (reads + writes)), rewrites, output and share, from the Claude Code transcripts
  (`~/.claude/projects`). A rewrite is a call after a pause of 5 min or more that read less than
  half of the previous call's context: the cache had expired and the call wrote the context
  again. The first lines give the totals. The dashboard's "Models & usage" panel shows the
  per-agent numbers as "Usage (24 h)" (recomputed every 10 min).

### Prompt cache (#577)

The API caches the prompt prefix (tools, system prompt, conversation). A call that continues
the cached prefix reads it at 0.1x the input price; a call after the cache expired writes the
whole context again at 1.25x (5-minute TTL) or 2x (1-hour TTL). A switch to another model also
writes the whole context, because each model has its own cache.

- **Cache TTL.** Claude Code 2.1.337 reads `CLAUDE_CODE_PROMPT_CACHE_TTL` (main conversation)
  and `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL` (subagents), values `5m` or `1h`, and the
  settings `promptCacheTtl` / `subagentPromptCacheTtl`. Default: the main conversation uses 1 h
  on a subscription within its usage limits (5 min on an API key); subagents use 5 min. The
  harness passes `CLAUDE_SUBAGENT_CACHE_TTL` (default `1h`) and `CLAUDE_CACHE_TTL` (default
  empty: the CLI's choice) to each `claude` process. Measured 12-06 (24 h): subagent calls wrote
  13.5M tokens, 8.9M of them after a 5-60 min pause (mostly a long test run); with 1 h these
  are reads, about 40% less subagent cache-write cost. Main sessions already got 1 h: their
  rewrites come after pauses of more than 1 h.
- **Model switch-back.** When the own model's limit resets, a session on a lower model of the
  chain stays there while its cache is warm (last call less than `CACHE_WARM_S`, default 3300 s,
  ago) and its context is `MODEL_SWITCH_TOKENS` (default 50000) or more, for at most
  `MODEL_SWITCH_MAX_S` (default 3600 s) after the reset. A compaction or a longer pause ends
  this at once, as the next call writes the context anyway. The model changes only at the start
  of a turn; the chain order stays.
- **Stable prefix.** Each turn starts a new `claude -p --resume` process with the same arguments
  (`--model`, `--permission-mode`, stream-json flags) and environment. The onboarding text goes
  into the user message of a turn (only for a new session, a new `BRIEF_VERSION` or after a
  compaction), not into the system prompt, so it does not change the cached prefix.

## Liveness: progress updates and the watchdog

While a turn runs long, the bot posts a short "⏳ still working" status in the
channel every `STATUS_UPDATE_INTERVAL` seconds (default 30 min) with elapsed
time, tool count, and how long since the agent last produced output.

`run.sh` also starts a separate **watchdog process** (`harness/watchdog.py`)
that can report failures the bot itself cannot. The bot rewrites
`data/heartbeat.json` every `HEARTBEAT_INTERVAL` seconds (default 30); the
watchdog checks it every `WATCHDOG_CHECK_INTERVAL` seconds (default 60) and
posts an alert via the Discord REST API when:

- the heartbeat is stale for more than `WATCHDOG_STALE_AFTER` seconds
  (default 180) → 🔴 "harness appears down" when the bot process is gone, or
  🔴 "harness alive but not processing" when it still exists (event loop
  blocked, or its unit frozen), then 🟢 when it recovers;
- the bot unit, the uptime unit or the dashboard unit is frozen (systemd
  `FreezerState` `frozen` or `freezing`) for `WATCHDOG_FROZEN_AFTER` seconds
  (default 0: at the first check) → the watchdog thaws it (`WATCHDOG_AUTO_THAW`,
  default true) and posts one 🧊 alert. If the thaw fails (or auto-thaw is off),
  it posts 🟢 when the unit runs again. It reads systemd, not the bot, so it works
  while the bot is stuck. A frozen harness answers no `wl` call;
- the heartbeat is fresh but the bot's Discord gateway has been down for more
  than `WATCHDOG_GATEWAY_AFTER` seconds (default 300) → 🟠 "alive but not
  connected to Discord";
- a turn produces no agent output for more than `WATCHDOG_STALL_AFTER` seconds
  (default 1800) while the harness is alive → ⚠️ "agent may be hung".

Alerts go to the channel with the active turn (or the last active channel).
The posts send a `DiscordBot` User-Agent: Discord's Cloudflare refuses Python's
default one (HTTP 403, error code 1010).

**Agents can't freeze, stop or kill the harness.** Each Claude session gets a
PreToolUse hook (`harness/unitguard.py`, passed with `--settings`; `UNIT_GUARD`,
default true) that refuses Bash commands that freeze, stop, kill, mask or
disable the harness units (bot, watchdog, uptime, dashboard) or the slices
that hold them, restart the bot unit, kill their main processes (`kill`,
`pkill`, `killall`, `kill -1`) or write their `cgroup.freeze`/`cgroup.kill`.
A unit it can't read (`$(...)`, a variable, xargs) is refused for freeze, stop
and kill. Jobs started from an agent session run in that session's scope
(`agent-*.scope`, see "Agent sessions run in their own scopes"; with
`AGENT_SCOPES=false`, in the bot's cgroup), so "freeze the unit of PID X"
stops a whole agent session or the harness: stop only the job (`heavy stop
<job>|--class C|--all-nonprod`, or its own process tree), and start long jobs with
`heavy` or `systemd-run --user --unit=<name>`.
/restart and `wl update` restart the harness.

**Agents can't open raw recordings.** A second PreToolUse hook
(`harness/rawguard.py`; `RAW_GUARD`, default true) refuses Read and Bash calls
that open raw (unblurred) recordings. The check itself is
`placeframe-nav/ops/raw_watch.py hook` (`RAW_GUARD_SCRIPT`, default
`~/github/placeframe-nav/ops/raw_watch.py`). A session gets the hook only if
that file exists when the session starts. If the check is missing, fails or
takes longer than 10 s, the hook allows the call. Only Claude sessions have
these hooks.

## Repository layout

```
harness/
├── bot.py              # Discord client: slash commands, message turns, streaming replies
├── config.py           # .env loading and typed settings
├── instances.py        # channel ↔ instance mapping (data/instances.json)
├── discord_markdown.py # adapts replies to Discord's Markdown, splits long ones
├── logfile.py          # log files for each process, and the /logs export
├── guard.py            # keeps slash commands to this bot's own channels
├── unitguard.py        # hook: agents can't freeze, stop or kill the harness's own units
├── rawguard.py         # hook: agents can't open raw recordings (runs placeframe-nav's check)
├── pending.py          # queued messages: edits and deletes reach the agent
├── whatsapp.py         # optional WhatsApp mirror: one group per instance (neonize)
├── whatsapp_hub.py     # WhatsApp Agents hub: @agent, add:, todo ... via the worklog
├── worklog.py          # shared worklog: event rules and the `wl` commands
├── gdoc.py            # `gdoc`: Markdown reports as Google Docs; gdoc_sync.py edits Docs in place
├── gmail.py           # `gmail`: Gmail drafts for the owner (never sends)
├── wldr.py             # worklog disaster recovery: snapshots, restore test, Litestream units
├── worklog_service.py  # its #worklog transport, local API for `wl`, check-ins, mail delivery
├── dashboard_server.py # standalone worklog dashboard (unit worklog-dashboard-preview.service)
├── web_terminal.py    # web terminal of the dashboard (proxy to ttyd, host picker, command backlog)
├── passkey_web.py     # dashboard routes of passkey sudo: request, approve (one host or several), result, enroll (#2649, #2674)
├── passkey_sudo.py    # passkey sudo root helper: WebAuthn checks, batch approval, runs the approved command (#2649, #2674)
├── workdirs.py         # folder-by-folder workdir suggestions for /new
├── watchdog.py         # separate process: alerts when the harness dies or a turn stalls
├── nonraw.py           # kimi/muse as the OS user pfnonraw, through sudo and the launcher (#1431)
├── uptime.py           # separate unit: internet/system up-down event log + /uptime stats
├── annotmon.py         # in the uptime unit: 60 s public check of Video Annotation and Tutor Eval (#2572, #2621)
└── providers/
    ├── base.py         # AgentProvider ABC + registry
    ├── claude.py       # Claude Code CLI provider
    ├── kimi.py         # Kimi CLI provider
    └── muse.py         # Muse CLI provider (`muse exec --json`)
.env.example            # all configuration keys, documented
setup.sh                # Linux one-line installer and setup wizard
setup.ps1               # Windows one-line installer and setup wizard
bin/wl, bin/wl.cmd      # the `wl` command agents use (stdlib Python)
bin/gdoc, bin/gmail     # the `gdoc` and `gmail` commands agents use
run.sh                  # starts the harness and the watchdog on Linux
run.ps1                 # starts the harness and the watchdog on Windows
scripts/windows/        # enable-agent-ssh.ps1: Windows machine for agents over SSH; power-on-ac.ps1: turn on after a power loss
scripts/ubuntu/         # make-autoinstall-usb.py: USB stick that installs Ubuntu Server with no questions
scripts/bench/          # compute_bench.py (one-machine benchmark, JSON line) and make_report.py (HTML report)
tools/nonraw/           # pfnonraw-launch and setup_nonraw_user.sh (non-raw provider user, #1431)
```

## License

Copyright 2026 Johnny Lee

Licensed under the [Apache License, Version 2.0](LICENSE).
