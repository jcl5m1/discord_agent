# Google Colab MCP server for the harness (#1572)

Research and partial install, 2026-12-13, on 28palomas-rtx3090.
Agent: harness-2@28palomas-rtx3090/sub-1.

## Decisions for you

1. **Path** (open). Options: A) Colab CLI from Bash, B) hosted Colab MCP endpoint, C) local `colab-mcp` server.
   Recommendation: A now, B later if you want MCP tools. C needs a browser tab, so it does not work headless.
   Reply: "colab path A" or "colab path A+B".
2. **Google account** (open). The sign-in must use the account that holds your Colab subscription and compute units:
   your personal Gmail account or your Workspace account. Recommendation: the account that shows the units at
   colab.research.google.com/signup. Reply: "colab account gmail" or "colab account workspace".
3. **Register the MCP endpoint in Claude Code user config** (open). I did not do it: a change to Claude Code configuration
   needs your own approval, not an agent message. Recommendation: yes, after decision 1 is A+B and the sign-in works.
   Reply: "register colab mcp".
4. **How other machines get Colab** (open). Options: install the Colab CLI on each machine, run one shared server, or a
   `heavy --class colab` path. Recommendation: install the CLI on each Linux machine (28palomas-rtx3090, acerhelios300,
   gx10-645d), one sign-in per machine with the same Google account, and wrap it later in `heavy --class colab` on each
   machine for the budget guard. No shared server: it would hold one token for all machines on the network.
   arcade-rtx5070 (Windows): the CLI supports Linux and macOS only, so use WSL there or leave it out.
   Details: [Many agents and machines](#7-many-agents-and-machines). Reply: "colab machines per-host" or another option.
5. **When to use Colab, and the budget guard** (open). Recommendation: local GPU first. Use Colab only when the job needs
   more VRAM than the local GPU has (more than 24 GB on 28palomas), or the local GPU is busy for more than 2 hours and the
   job cannot wait. T4/L4 without asking; A100/H100 only after you approve the job. Each job states a CU cap (default 20 CU),
   and no new session starts when `colab usage` shows less than a floor (default 50 CU) left. Every session ends with
   `colab stop` and a worklog note of the CU used. Reply: "colab rule ok" or new numbers.
6. **Onboarding text** (open). Add a short Colab paragraph (the rule in decision 5, `colab run`, always stop) to the agent
   onboarding text, with a BRIEF_VERSION bump in `harness/worklog.py`. Recommendation: yes, after the sign-in works.
   I did not change it. Reply: "colab onboarding yes".

## Summary

- Google has two official Colab MCP servers. Both are from the `googlecolab` team.
  - The **local server** `googlecolab/colab-mcp` (March 2026, Apache-2.0) is a bridge to a Colab notebook that is open
    in a browser tab. It is **not headless**.
  - The **hosted endpoint** `https://colaboratory.googleapis.com/mcp` (Colab API, November 2026) runs in Google's cloud.
    It is **headless**. It needs a Google OAuth token with the `colaboratory` scope and a Google Cloud quota project.
    Claude Code's built-in MCP OAuth does not work with it, so a small token helper must supply the header.
- The official **Colab CLI** (`google-colab-cli` 0.8.1, 2026-12-05, Apache-2.0) does the same work from the shell.
  It is headless, signs in with a copy-and-paste code (a browser on any machine), and needs **no** Google Cloud project.
  It uses your own Colab subscription and compute units. I installed it in user space.
- The user must do one sign-in step. No agent can do it for you (task rule: agents do not start or finish an OAuth sign-in).

## 1. Official servers and alternatives

| Item | Source | Status | License | Headless |
|---|---|---|---|---|
| Local `colab-mcp` | [github.com/googlecolab/colab-mcp](https://github.com/googlecolab/colab-mcp), [Google blog 2026-03-17](https://developers.googleblog.com/en/announcing-the-colab-mcp-server-connect-any-ai-agent-to-google-colab/) | Public, no releases, issues closed to outside contributors | Apache-2.0 | No. A Colab notebook must be open in a browser. |
| Hosted MCP endpoint | [Colab API MCP reference](https://developers.google.com/colab/api/reference/mcp) | Public, API `v1beta` | Google service | Yes |
| Colab CLI | [github.com/googlecolab/google-colab-cli](https://github.com/googlecolab/google-colab-cli), [Google blog 2026-06-05](https://developers.googleblog.com/introducing-the-google-colab-cli/) | 0.8.1 | Apache-2.0 | Yes |

Community servers exist (for example `mcp-server-colab-exec`, `colab-mcp-bridge` on GitHub and PyPI). They are not needed:
the official options cover the use case.

## 2. What each option can do

**Hosted MCP endpoint.** I checked `tools/list` without a token on 2026-12-13. It returns 10 tools:
`create_runtime`, `list_runtimes`, `get_runtime`, `delete_runtime`, `list_runtime_specs`, `create_session`,
`list_sessions`, `delete_session`, `execute_code`, `get_subscription`. A call to `list_runtimes` without a token
returns HTTP 401, as expected.

- Runtime choice: `list_runtime_specs` gives the accelerators and your eligibility. One tester saw T4, L4, G4, A100,
  TPU v5e1 and v6e1 as eligible; H100 needed a higher tier
  ([test write-up, 2026-11-17](https://dev.to/gde/the-colab-mcp-endpoint-from-claude-code-set-it-up-test-it-run-a-notebook-on-a-tpu-4ck9)).
- `execute_code` returns text only (no images). One call stops at about 300 seconds. For long jobs, start the job in the
  background on the runtime and poll it.
- File transfer: `get_runtime` describes HTTP upload and download to the runtime. There is no Drive tool.
- No notebook (.ipynb) editing. It works on runtimes and kernels, not on notebook files.

**Colab CLI.** `colab new -s NAME --gpu T4|L4|G4|A100|H100` or `--tpu v5e1|v6e1`, `colab exec -s NAME -f job.py`
(also runs .ipynb files), `colab run --gpu T4 job.py` (start, run, stop in one step), `colab upload`, `colab download`,
`colab ssh -s NAME -- CMD`, `colab status`, `colab log`, `colab usage` (compute-unit rate and balance), `colab stop`.
Kernel state stays between `exec` calls. `colab drivemount` exists but needs a person at a terminal.

**Local `colab-mcp`.** Creates and edits notebook cells, runs them, installs packages, in a notebook that you have open in
the browser. Good for work at a desk, not for the headless harness.

## 3. Install and sign-in

### What I did (2026-12-13)

1. `uv tool install google-colab-cli` (user space, `~/.local/bin/colab`, Python 3.13 in a uv tool venv). No sudo.
2. Probed the hosted endpoint with `tools/list` (no token). Result above.
3. I did **not** sign in, did **not** register an MCP server, and did **not** change any config.

`claude mcp list` after the install (no Colab server registered):

```
claude.ai Claude Docs: https://api.anthropic.com/v1/pages/mcp - ✔ Connected
claude.ai Google Sheets: https://sheetsmcp.googleapis.com/mcp/v1 - ✔ Connected
claude.ai Google Slides: https://slidesmcp.googleapis.com/mcp/v1 - ✔ Connected
claude.ai Google Docs: https://docsmcp.googleapis.com/mcp/v1 - ✔ Connected
claude.ai Google Drive: https://drivemcp.googleapis.com/mcp/v1 - ✔ Connected
```

### Sign-in (user step, path A)

- **Machine:** 28palomas-rtx3090, in a terminal (local or SSH). The token goes into the GNOME keyring of user `jcl5m1`
  on that machine.
- **Browser:** yes, but on any machine (laptop or phone). The CLI does not need a browser on 28palomas.
- **Account:** the Google account that holds your Colab subscription and compute units (decision 2).
- **Command:** `colab sessions`. It prints a URL. Open it, sign in, approve, copy the code that Google shows, and paste it
  into the terminal. Then run `colab usage` to see the account's compute-unit balance.
- **Scopes the CLI asks for:** `openid`, `userinfo.profile`, `userinfo.email`, `cloud-platform`, `colaboratory`,
  `drive.file`. The OAuth client is Google's own Cloud SDK client, shipped in the CLI package.
- **Risk:** the token is in the GNOME keyring. If the machine starts without a desktop login, the keyring can stay locked
  and `colab` then fails. Tell me if that happens; a fix needs your approval.

### Hosted MCP endpoint (path B, optional, after path A works)

1. Pick a Google Cloud project as the quota project and enable the API:
   `gcloud services enable colaboratory.googleapis.com --project <PROJECT>`.
   The project is used for API quota only. The runtime still uses your Colab subscription (secondary source; not
   confirmed in Google docs). No Colab Enterprise or Vertex AI billing is involved.
2. Add a token helper. It reads the Colab CLI token from the keyring and prints the request headers:

   ```python
   #!/home/jcl5m1/.local/share/uv/tools/google-colab-cli/bin/python
   import json, os, keyring
   from google.auth.transport.requests import Request
   from google.oauth2.credentials import Credentials
   info = json.loads(keyring.get_password("google-colab-cli", "oauth_token"))
   creds = Credentials.from_authorized_user_info(info)
   creds.refresh(Request())
   print(json.dumps({"Authorization": f"Bearer {creds.token}",
                     "x-goog-user-project": os.environ["COLAB_QUOTA_PROJECT"]}))
   ```

3. Register it (decision 3), user scope, on 28palomas only:

   ```
   claude mcp add-json colab --scope user '{"type":"http","url":"https://colaboratory.googleapis.com/mcp","headersHelper":"COLAB_QUOTA_PROJECT=<PROJECT> <path-to-helper>","timeout":700000}'
   claude mcp get colab
   ```

   This step is not tested here. A tester reports "Connected" with the same setup.

### Local `colab-mcp` (path C, not for the harness)

`claude mcp add colab-mcp --scope user -- uvx git+https://github.com/googlecolab/colab-mcp`, then open a Colab notebook in a
browser on the same machine. Not recommended for 28palomas.

### Existing Google OAuth clients on 28palomas (report only; not reused)

| File | Kind | Note |
|---|---|---|
| `~/.config/placeframe/social_login.json` | Web client, project placeframe-515217 | App sign-in client. Web type, not usable for a CLI flow. |
| `~/.config/discord-agent/gmail_token.json` | Installed-app token, Workspace account | Gmail compose scope only. |
| `~/.config/audio-context/google_token.json` | Installed-app token | Drive read-only scope only. |
| `~/.config/rclone/rclone.conf` | rclone client | Used by `gdoc`. |
| `~/.config/gcloud` | gcloud, two accounts signed in | No ADC with the `colaboratory` scope. |

The Colab CLI does not need any of these: it ships its own client. No `~/.colab-cli-oauth-config.json` exists.

## 4. Limits and cost

- **Compute units (CU).** Pay-as-you-go: about USD 9.99 per 100 CU. Pro: about USD 9.99 a month for 100 CU. Pro+: about
  USD 49.99 a month for 500 CU. CU expire after 90 days. Approximate rates (third-party measurements, they change):
  T4 1.2 to 1.8 CU/h, L4 1.7 to 2.0 CU/h, A100 5.4 to 15 CU/h, H100 higher
  ([McCormick, 2026-03](https://mccormickml.com/2024/04/23/colab-gpus-features-and-pricing/)). Use `colab usage` for the
  real rate and balance of your account.
- **Tier gates.** H100 and some TPUs need Pro or Pro+. Capacity is not guaranteed: `create_runtime` or `colab new` can
  fail with "no capacity".
- **Session time.** Paid runtimes run up to about 24 hours. The CLI keeps the kernel alive while it runs; an idle VM still
  spends CU. Always stop the session.
- **Per call.** Hosted MCP `execute_code`: about 300 seconds per call.
- **Terms.** Colab Terms of Service apply to the CLI and the API. Google built both for agents, so automation through
  them is in scope. Do not use Colab for mining, remote desktops, or as a public service.
- **Colab Enterprise / Vertex AI.** A different product with Google Cloud billing. Colab consumer CU do not apply there.
  Not needed.

## 5. Headless alternatives

The Colab CLI is the headless alternative. It is official and covers runtime choice, run, upload, download and stop. A
local Jupyter kernel gateway is not needed. Colab Enterprise does not use your CU.

## 6. Recommendation

1. You sign in once (section 3, path A). Then reply to decisions 2, 4, 5 and 6.
2. One agent on 28palomas uses `colab` from Bash for GPU jobs: `colab run --gpu T4 job.py` for one-shot jobs,
   `colab new` + `colab exec` + `colab stop` for longer work. The bundled skill (`colab skill`) gives agents the rules.
3. If you want MCP tools in Claude Code too, do path B and reply "register colab mcp". User scope on 28palomas only.

## 7. Many agents and machines

- **One sign-in, many agents on one machine: yes.** The token is in the keyring of user `jcl5m1`, so every agent that runs
  as that user on that machine can use it. Each agent must use its own session name (`-s <agent>-<job>`), because the
  CLI keeps its session list in one shared file, `~/.config/colab-cli/sessions.json`.
- **At the same time: yes, up to the account limit.** Colab limits how many runtimes one account can have at the same time.
  Google does not publish the number; it depends on the tier. When the limit is reached, `colab new` (or `create_runtime`)
  fails. The CU balance is one pool for the account, so parallel jobs spend it faster.
- **Many machines: one sign-in per machine.** Do not copy the token between machines (it is a secret). The user does the
  copy-and-paste sign-in once on each machine, with the same Google account. All machines then share one CU balance.
- **Session limits:** about 24 hours per runtime on paid tiers; capacity is not guaranteed; an idle runtime still spends
  CU until `colab stop`.
- **Other CLIs (not Claude Code):** the Colab CLI is a shell tool, so any agent CLI that can run shell commands can use it.
  This is one more reason to prefer the CLI over an MCP server.
- **Windows (arcade-rtx5070):** the CLI supports Linux and macOS only. WSL may work but is not tested.

## Sources

- [googlecolab/colab-mcp](https://github.com/googlecolab/colab-mcp)
- [Announcing the Colab MCP Server, Google Developers Blog, 2026-03-17](https://developers.googleblog.com/en/announcing-the-colab-mcp-server-connect-any-ai-agent-to-google-colab/)
- [Colab API MCP reference](https://developers.google.com/colab/api/reference/mcp)
- [googlecolab/google-colab-cli](https://github.com/googlecolab/google-colab-cli) and [PyPI google-colab-cli](https://pypi.org/project/google-colab-cli/)
- [Introducing the Google Colab CLI, Google Developers Blog, 2026-06-05](https://developers.googleblog.com/introducing-the-google-colab-cli/)
- [Colab MCP endpoint from Claude Code (tester), 2026-11-18](https://dev.to/gde/the-colab-mcp-endpoint-from-claude-code-set-it-up-test-it-run-a-notebook-on-a-tpu-4ck9)
- [Colab API launch summary, AlphaSignal, 2026-11-17](https://alphasignal.ai/news/google-opens-colab-s-gpu-and-tpu-power-to-ai-agents-without-a-browser)
- [Colab GPU features and pricing, McCormick](https://mccormickml.com/2024/04/23/colab-gpus-features-and-pricing/)
