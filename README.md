# AI Coding Usage Tracker (`plantrack`)

A CLI that tracks quotas, usage and subscription state for your AI coding plan
subscriptions — MiniMax (CN / International), GLM Coding Plan (Z.ai), Claude Code,
ChatGPT Codex, Volcano Engine Ark (Agent Plan / Coding Plan), CodeBuddy Code,
Qoder CLI credits (Intl / CN) and Google Antigravity — in one table.

```
$ plantrack status
                                                                                  AI Coding Plans (reset times in HKT (UTC+08:00))
+-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------+
| Plan                        | Auth    | Active | Subscription   | 5h used                                       | Weekly used                                   | Note                                          |
|-----------------------------+---------+--------+----------------+-----------------------------------------------+-----------------------------------------------+-----------------------------------------------|
| MiniMax Coding Plan (CN)    | api-key | yes    | active (local) | 8% used, 5h0m left (reset 2026-08-16 20:00)   | 22% used, 9h0m left (reset 2026-08-17 00:00)  |                                               |
| MiniMax Coding Plan (Intl)  | api-key | no     | active (local) | -                                             | -                                             | API error 2062: no active subscription        |
| GLM Coding Plan (Z.ai Intl) | api-key | yes    | pro            | 55% used, 2h4m left (reset 2026-08-16 17:04)  | 28% used, 10h9m left (reset 2026-08-17 01:09) |                                               |
| Claude Code (Anthropic)     | oauth   | yes    | pro            | 39% used, 1h50m left (reset 2026-08-16 16:50) | 33% used, 5h0m left (reset 2026-08-16 20:00)  | rate limits as of 3m ago (statusline capture) |
| ChatGPT Codex (OpenAI)      | oauth   | yes    | plus 25d left  | -                                             | -                                             | Codex returned no active quota windows        |
| Volcano Ark (Volcano Engine)| oauth   | yes    | Agent Plan small 30d left | 1% used, 2h38m left (reset 2026-12-25 21:38) | 7% used, 2d16h left (reset 2026-12-28 00:00) |                                               |
| Antigravity (Google)        | oauth   | yes    | active (local) | -                                             | 75% used, 5d23h left (reset 2026-12-19 12:37) |                                               |
+-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------+
```

Windows are shown as **used** percentages (the same convention as the claude.ai
usage bar, the MiniMax console and the Z.ai console).

The `Note` column is where the table explains itself: how old the Claude
statusline capture is, whether the row was served from the status cache, and
any error a provider returned.

## Install

Requires Python 3.13+ and [uv](https://docs.astral.sh/uv/). Tracking a
ChatGPT Codex plan from a VPS also requires the
[Codex CLI](https://developers.openai.com/codex/app-server). It is started as a
local stdio child process only; this project never enables its experimental
WebSocket listener. Tracking Google Antigravity reads the CLI's local
conversation stores and runs `agy usage --json`, so `agy` must be on `PATH` (or
`PLANTRACK_AGY_EXECUTABLE` must point at it). Tracking a Volcano Engine Ark
subscription shells out to the ArkCLI, so `arkcli` must be installed and logged
in (`arkcli auth login`); set `PLANTRACK_ARKCLI_EXECUTABLE` to use a binary
outside `PATH`.

```bash
uv sync
```

All commands run through the project venv:

```bash
uv run plantrack --help
```

A short alias is installed alongside the full name — `ptk` (3 chars), same
command:

```bash
uv run ptk status
uv run ptk usage -d 7
```

### Install as a global command (no `uv run`)

```bash
uv tool install .
```

After this, `ptk status` (and `plantrack status`) work from any directory and
any shell — Git Bash, PowerShell, CMD — with no `uv run` prefix, and the
installed command is fully independent of this checkout. For development,
`uv tool install --editable .` keeps the command in sync with the working
copy instead. If the command is not found after installing, run
`uv tool update-shell` and restart the shell; updates need
`uv tool install --force .` (or `uv tool upgrade ai-coding-usage-tracker`).

`ptk --version` prints the installed version.

### Ubuntu / VPS setup

Install Python 3.13+, `uv`, and the Codex CLI for the dedicated Unix user that
will run the monitor. For example, after installing Node.js:

```bash
npm install -g @openai/codex
git clone <your-repository-url> ai-coding-usage-tracker
cd ai-coding-usage-tracker
uv sync
uv run plantrack codex-login
```

`codex-login` prints a verification URL and a device code. Open the URL from
your normal browser, approve it, and keep the VPS terminal open until it says
the login completed. The Codex CLI refreshes and stores its own login under
`~/.codex`; do not copy an `auth.json` file from another machine.

Protect the service user's Codex credentials:

```bash
chmod 700 ~/.codex
chmod 600 ~/.codex/auth.json
```

For a custom CLI location (or a test double), set
`PLANTRACK_CODEX_EXECUTABLE=/absolute/path/to/codex`. On shared machines,
prefer an absolute path: the app-server child is resolved via `PATH`
otherwise, and it only ever receives a minimal allowlisted environment
(no secrets you export, such as `PLANTRACK_CLAUDE_SESSION_KEY`).

## Sample commands

### `status` — quota windows and subscription state

```bash
uv run plantrack status                     # all plans, reset times in Hong Kong time (default)
uv run plantrack status --tz Asia/Tokyo     # reset times in another timezone
uv run plantrack status --refresh           # bypass the cache, fetch live data
uv run plantrack status --json              # machine-readable JSON
uv run plantrack status --watch             # keep the table open, redraw every 5s
uv run plantrack status --watch --interval 2
```

- Quota windows (5-hour / weekly) are fetched live from the provider APIs where
  available (MiniMax CN, GLM, ChatGPT Codex through the local Codex App Server,
  Volcano Ark through `arkcli usage plan`, and Antigravity through its own
  `agy usage --json` command). Other window lengths are retained in JSON output
  safely; a `Monthly used` column appears when a plan reports a monthly window
  (Volcano Agent Plan), and `Session used` when one reports a session window
  (Volcano Coding Plan).
- Plan checks run in parallel, so one slow provider does not delay the others.
- Results are cached in the local SQLite database for 5 minutes (override with
  `PLANTRACK_CACHE_TTL` seconds, or bypass once with `--refresh`), so repeated
  runs are instant and providers are not hammered. Cached rows say so in the
  Note column.
- `--watch` re-reads everything on disk once per interval, so rows backed by a
  local capture — the Qoder credit snapshots and the Claude statusline file —
  change as soon as the tool writes new numbers. Provider APIs still obey the
  5-minute cache (`PLANTRACK_CACHE_TTL`), and `--refresh` applies to the first
  redraw only: later ticks that are cache hits neither refetch nor rewrite the
  cache. Redraws never add history rows. Ctrl+C stops the loop and leaves the
  last frame on screen. `--watch` cannot be combined with `--json` (exit 2),
  and `--interval` bottoms out at 0.5 seconds.
- Claude Code windows come from the statusline capture (see below).
- Reset times render in `Asia/Hong_Kong` by default. Override per-run with
  `--tz`, or persistently with the `PLANTRACK_TZ` environment variable.

### `usage` — daily token usage

```bash
uv run plantrack usage                      # last 14 days
uv run plantrack usage --days 7             # last 7 days
uv run plantrack usage --days 30 --json     # last 30 days as JSON
uv run plantrack usage --plan glm-intl      # one plan only
uv run plantrack usage --plan chatgpt-codex --days 7
```

Plan ids: `minimax-cn`, `minimax-intl`, `glm-intl`, `claude-code`,
`chatgpt-codex`, `volcano`, `codebuddy`, `qoder-intl`, `qoder-cn` (Qoder plans
report credits in `status` only; they have no token usage rows) and
`antigravity`. OpenCode usage routed through the `volcengine-agent-plan` or
`volcengine-coding-plan` provider is attributed to `volcano`.

For an authenticated ChatGPT Codex plan, usage first comes from account-wide
daily buckets returned by the local Codex App Server. Those buckets are a
total, so `plantrack` records them as input tokens with source `codex-account`
and model `chatgpt-codex account total`; they are preferred over local Codex
session logs to avoid double counting. Request counts are zero for these rows
because the account API does not provide them. If that call is unavailable,
Codex session logs are used as a fallback. The other sources are parsed from
local tool logs:

| Source | Log location |
|---|---|
| Claude Code | `~/.claude/projects/**/*.jsonl` |
| CodeBuddy Code | `~/.codebuddy/projects/**/*.jsonl` |
| Codex | `~/.codex/sessions/**/*.jsonl` + `archived_sessions/` |
| OpenCode | `~/.local/share/opencode/storage/{message,part}/` |
| Antigravity | `~/.gemini/antigravity-cli/conversations/*.db` (SQLite) |

Model names are attributed to plans (`glm-5.2` → GLM plan, `MiniMax-M3` →
MiniMax plan), so usage routed through Claude Code with a third-party endpoint
still lands on the right subscription.

### `plan` — choose which plans are tracked

```bash
uv run plantrack plan list                        # every known plan and its state
uv run plantrack plan disable minimax-intl        # hide a plan you do not use
uv run plantrack plan enable minimax-intl         # track it again
uv run plantrack plan remove minimax-intl         # drop any stored key AND disable
uv run plantrack plan add glm-intl --api-key KEY   # track a plan auto-discovery cannot find
uv run plantrack plan add glm-intl --from-scan     # copy the API key the scan found on disk
uv run plantrack plan add --from-scan              # list what a scan found, with tracking state
uv run plantrack plan add --from-scan --all        # adopt every plan the scan found
```

Disabled plans disappear from both `status` and `usage`. `plan remove` also
deletes a key stored by `plan add` (use `plan disable` to keep it). Manually
added keys live in `~/.config/plantrack/config.json` — it is created with
owner-only permissions (`0600`, directory `0700`); protect backups the same
way. When `--api-key` is omitted, the command prompts for the key with hidden
input instead of putting it on the command line. `--api-host` (MiniMax plans
only) is validated against the official MiniMax domains and rejects anything
else, so a pasted "mirror" URL cannot receive your key.

`plan add PLAN_ID --from-scan` resolves the API key from what discovery found
in the tool's config files and stores it in plantrack's config with the same
`0600` protection, then enables the plan. A copied key is a snapshot, and a
re-run never overwrites one — it reports the plan as already tracked. If the
tool config later rotates the key, refresh with `plan remove PLAN_ID` followed
by `plan add PLAN_ID --from-scan`, or store the new key with `--api-key`. OAuth
plans (`claude-code`, `chatgpt-codex`), Volcano Ark (`volcano`), CodeBuddy Code
(`codebuddy`) and the Qoder plans (`qoder-intl`, `qoder-cn`) have no key to
store, so `--from-scan` on them only enables the plan and confirms tracking
comes from their credential, transcripts or login-state file; `--api-key` is
refused for them. A plan whose credentials discovery cannot see exits with an
error listing what IS discoverable.

### `scan` — inspect what plantrack can see on this PC

```bash
uv run plantrack scan          # tables: config files, usage logs, discovered plans
uv run plantrack scan --json   # the same as JSON
```

Reports which tool configuration and credential files exist (with size and last
modification), how many local usage log files each tool has written, and which
plans discovery found — useful when setting up a new machine or diagnosing a
plan that does not show up. The discovered-plans table carries a State column
(`tracked` / `disabled`): plans removed with `plan remove` still appear as long
as their config files exist, and `scan --json` plan entries carry a `disabled`
field.

### `history` — recorded usage and status over time

Every `usage` run records its aggregated daily rows into a local SQLite
database, and every live `status` check stores a timestamped snapshot (kept
for 180 days). History therefore survives local tool logs being rotated or
cleaned up.

```bash
uv run plantrack history usage --days 30              # recorded daily token usage
uv run plantrack history usage --plan glm-intl --json
uv run plantrack history status --hours 24            # status snapshots over time
```

All of plantrack's own records live in one data home, `~/.local/ptk/`
(respecting `PLANTRACK_HOME`):

| File | Purpose |
|---|---|
| `~/.local/ptk/plantrack.db` | SQLite: usage history, status snapshots, status cache |
| `~/.local/ptk/claude-rate-limits.json` | Claude 5h/7d windows from the statusline capture |
| `~/.local/ptk/claude-profile.json` | Claude account profile cache (12h) |
| `~/.local/ptk/qoder-{intl,cn}-credits.json` | Last Qoder CLI credit snapshot read from its run logs |
| `~/.local/ptk/session-key` | claude.ai `sessionKeyV3` cookie (see `refresh-claude`) |
| `~/.local/ptk/payloads/` | Raw provider dumps when `PLANTRACK_DEBUG_PAYLOAD=1` |

Configuration (disabled plans, manual keys) stays at
`~/.config/plantrack/config.json`. Nothing points into a repository checkout
unless you explicitly configure it. Data from the pre-0.2.0 layout
(`~/.local/state/plantrack/`, `~/.claude/plantrack-*.json`) is moved into
`~/.local/ptk/` automatically on the first run.

### Debugging provider payloads

Set `PLANTRACK_DEBUG_PAYLOAD=1` to keep the raw JSON of every provider
response under `~/.local/ptk/payloads/` — one file per endpoint,
overwritten on each fetch. Useful to see exactly which fields an endpoint
returns (for example whether a quota API exposes absolute token counts in
addition to percentages):

```bash
PLANTRACK_DEBUG_PAYLOAD=1 uv run plantrack status --refresh
ls ~/.local/ptk/payloads/
```

### `refresh-claude` — refresh Claude subscription state and limits

```bash
uv run plantrack refresh-claude
```

Refreshes two things:

- **Subscription state** from the account profile endpoint. This needs no extra
  setup — the local Claude Code OAuth token is already scoped for it.
- **5h/7d rate limits** from the same Anthropic endpoints the claude.ai web app
  uses. This part is *optional*: the statusline capture below already keeps
  those windows current with no credential at all, and this command reports
  them instead of failing when no session key is configured. Configure a key
  only if you want the numbers refreshed while Claude Code is closed.

The rate-limit endpoints cannot be reached with the local Claude Code OAuth
token — `GET /api/organizations/{uuid}/rate_limits` and `/usage` reject it with
`403 account_session_invalid` whatever its scopes, because they accept only a
claude.ai *account session*. That cookie is what the claude.ai web and desktop
apps send, and it is the only credential that unlocks this path.

The split runs both ways: `/api/oauth/profile` refuses a session key with the
same `403 account_session_invalid`. Neither credential substitutes for the
other, so each is only ever sent to the endpoint that accepts it — the OAuth
token for the profile, the session key for the organization endpoints.

The windows live in `/usage`, as `five_hour` and `seven_day` objects keyed on
`utilization` (percent used) plus an ISO `resets_at`. `/rate_limits` answers
200 with per-model concurrency tiers and no usage windows at all, so it is
tried only as a fallback shape. Set `PLANTRACK_DEBUG_PAYLOAD=1` to dump either
response to `~/.local/ptk/payloads/` when the shape changes again.

To configure the key:

1. Open claude.ai in your browser → F12 → Application → Cookies → `sessionKeyV3`
2. Copy the value into `~/.local/ptk/session-key` (single line, no quotes)
3. `chmod 600 ~/.local/ptk/session-key` — it is a live account cookie; treat
   it like a password

The key file never lives in a repository checkout by default. Alternatives:
the `PLANTRACK_CLAUDE_SESSION_KEY` env var, the `PLANTRACK_SESSION_KEY_FILE`
env var (any path), or a persistent `"session_key_file": "/path/to/key"`
entry in `~/.config/plantrack/config.json`.
Once configured, `plantrack status` also auto-refreshes automatically whenever
the statusline capture is stale. If you still have an old `.session-key` in a
project root, move it to `~/.local/ptk/session-key`.

## How each plan is tracked

| Plan | Credentials found in | Quota source |
|---|---|---|
| MiniMax CN | opencode `auth.json`, `~/.claude/settings-mx-cn.json` | Live API (`/v1/token_plan/remains`) |
| MiniMax Intl | `~/.codex/config.toml` (MCP env) | Live API (same endpoint, minimax.io) |
| GLM (Z.ai) | opencode `auth.json`, `~/.claude/settings-glm.json` | Live API (`/api/monitor/usage/quota/limit`) |
| Claude Code | `~/.claude/.credentials.json` (OAuth) | Statusline capture + optional session-key refresh; subscription from `/api/oauth/profile` |
| ChatGPT Codex | `~/.codex/auth.json` (ChatGPT login) | Local Codex App Server (`account/rateLimits/read`, `account/usage/read`) with local session fallback |
| Volcano Ark | `~/.arkcli/config.yaml` (plan profile type only) | `arkcli usage plan --format json` (quota windows) + `arkcli plans get --format json` (status and expiry) |
| CodeBuddy Code | `~/.codebuddy/projects/**/*.jsonl` (transcripts only) | Tokens from transcripts; credit balance only if `~/.codebuddy/plan-credits-auth` supplies a cookie/token for the billing API |
| Qoder CLI (Intl / CN) | `~/.qoder/.qoder-app-status.json` / `~/.qoder-cn/.qoder-app-status.json` (login state only) | Last `/api/v2/quota/usage` response logged in `~/.qoder*/logs/runs/*/qodercli.log` |
| Antigravity | `~/.gemini/antigravity-cli/` (CLI Google login) | `agy usage --json` (weekly model-group quota); token usage from the local conversation stores |

### CodeBuddy Code usage

CodeBuddy Code writes one transcript per session under
`~/.codebuddy/projects/<project>/`, and every model step in it records the
tokens it spent (input, output and cached input) together with the model. Those
records are the whole of what plantrack reads, so `usage --plan codebuddy`
works with no key, no login file and no network:

| Date | Plan | Model | In | Out | Cache R | Reqs |
|---|---|---|---|---|---|---|
| 2026-11-06 | CodeBuddy Code (Tencent) | deepseek-v4.1-flash | 16.8M | 96.3k | 16.5M | 149 |

The CLI itself has no `usage` or `credits` subcommand, never calls a billing
endpoint, and neither the login state nor the transcripts carry a plan tier —
unlike qodercli, which at least used to log its quota response. So the balance
is opt-in: put one header line in `~/.codebuddy/plan-credits-auth` and `status`
fetches the cycle's allowance from the console's own billing endpoint at most
once every ten minutes.

```bash
printf 'Cookie: session=...; session_2=...\n' > ~/.codebuddy/plan-credits-auth
chmod 600 ~/.codebuddy/plan-credits-auth
```

CodeBuddy and WorkBuddy are two front-ends of one account and serve the same
numbers; the default is WorkBuddy's summary, which needs no request body:

```bash
# default
POST https://www.workbuddy.cn/billing/meter/get-user-resource-summary   {}
# CodeBuddy's package listing, if you prefer it (the body is built for you)
URL: https://www.codebuddy.cn/billing/meter/get-user-resource-free-packages
```

A `URL:` line under the cookie picks the second one. Both responses are read:
`data.CreditGroups` / `data.Packages` (`CycleTotalCapacity` / `CycleUsedCapacity`,
with `Precise` decimal twins) and `SubscriptionPackageName` from WorkBuddy,
`data.Accounts[]` (`PackageName`, `CycleCapacitySize` / `CycleCapacityUsed`,
`CycleEndTime`) from the package listing.

Each successful call invalidates the session: the next request with the same
cookie answers `401`, so one paste buys exactly one refresh. The result is
cached for ten minutes and keeps showing with its age; when the age stops
moving, paste a new cookie. A failed refresh never blanks the row — the old
balance stays, with the reason (`credit fetch failed: HTTP 401, ...`) beside it.
Without the auth file, the row says `usage only; add plan-credits-auth in
~/.codebuddy for a credit balance` and no network call is made. The cached
balance lives in `~/.local/ptk/codebuddy-credits.json` (owner-only).

If the response shape ever changes, set `PLANTRACK_DEBUG_PAYLOAD=1` and run
`plantrack status --refresh`: the raw JSON lands in
`~/.local/ptk/payloads/codebuddy-credits.json` so the parser can be fixed
without guessing.

### Qoder CLI credits

Qoder does not reset on a 5h or weekly schedule; it spends credits from pools
(plan, add-on, org package, dedicated packages). They appear in a **Credits
used** column, which `status` adds only when a Qoder plan is tracked, e.g.
`add-on 91% used (2100/2300)` — the same numbers `qodercli` shows under
`/usage`. Free accounts have a 0/0 plan pool, so only the add-on pool shows.

The numbers come from the CLI's own run logs, not from the network:
qodercli up to 1.1.82 logs every quota response it receives (at startup and on
`/usage`), and plantrack reads the newest one. The bearer token under
`~/.qoder*/.auth/` is never read. The Note column says how old the snapshot
is (`credits as of 28m ago (qodercli log)`).

qodercli 1.1.83 stopped logging the response body. Once the installed CLI
(`~/.qoder*/bin/*/version.txt`) is 1.1.83 or later, the balance stops
refreshing and the Note says `balance frozen at this snapshot` straight away;
on an older CLI, a snapshot over 6 hours old asks you to run `/usage`. The
last good snapshot is kept in `~/.local/ptk/qoder-intl-credits.json` /
`qoder-cn-credits.json` (owner-only, pool numbers and expiry only — no account
id), so it survives log cleanup and the dozens of new runs a busy machine
writes each day. Each check reads only run logs written after that snapshot,
skips runs whose `manifest.json` records a CLI version that logs no bodies
(only `cli_version` is read from it), and examines at most the last 64 MB of
the 40 newest logs, so it stays fast on machines with gigabytes of Qoder
logs.

Because a run log is just a file, `status --watch` re-reads it on every redraw:
the moment qodercli appends a quota response, the next tick shows it. On 1.1.83
there is nothing new to find, so the row stays at its last snapshot and keeps
saying so.

### Volcano Engine Ark subscription

Volcano Engine's Ark platform (火山方舟) sells two subscription families:
**Agent Plan** (AFP quota on 5h / weekly / monthly windows) and **Coding Plan**
(percent-only session / weekly / monthly windows). plantrack tracks whichever
ones the account holds through the ArkCLI:

```bash
arkcli auth login          # once, if not already logged in
uv run plantrack status    # the Volcano Ark row shows quota windows and expiry
```

Discovery looks only at the profile types in `~/.arkcli/config.yaml`
(`agent-plan`, `coding-plan`, `agent-plan-team`, `coding-plan-team`); a
`platform` (pay-as-you-go) profile has no subscription to track. Credentials
stay in ArkCLI's own files and are never read by plantrack. The provider shells
out to `arkcli` with an allowlisted environment, asking for:

- `arkcli usage plan --format json` — the live quota snapshot per subscribed
  product. Agent Plan windows carry absolute `used` / `total` AFP values and a
  percentage; Coding Plan windows carry only a percentage. They are shown as
  used percentages, with `used` / `total` retained in `status --json`.
- `arkcli plans get --format json` — the subscription status and expiry date,
  which fill the Subscription column (for example `Agent Plan small 30d left`).

If several products are subscribed, the row shows the primary one (Agent Plan
before Coding Plan) and the Note names the others. A failed `plans get` query
never hides the quota windows; the Note explains what could not be read. The
5-minute status cache keeps ArkCLI calls infrequent, and `status --refresh`
forces a live check. Set `PLANTRACK_ARKCLI_EXECUTABLE` when `arkcli` is not on
`PATH`.

### What the Subscription column means

The column shows the plan tier, plus a countdown **only when the provider
reports a real end date** — a ChatGPT Codex plan's `chatgpt_subscription_active_until`,
or a Claude Code trial. An open-ended Claude subscription has no end date to
show, so the cell simply reads `pro` or `max`.

Claude's plan tier, subscription status and billing channel come from
`https://api.anthropic.com/api/oauth/profile`, cached for 12 hours in
`~/.local/ptk/claude-profile.json` (the last known state is reused when
the account is unreachable). The OAuth credential's own lifetime is reported
separately as `auth_days_left` in `--json`, and is appended to the column as
`(auth 3d)` only when re-authentication is due within a week — it is a token
expiry, not a billing date.

A subscription status is only surfaced when it means the plan may stop working
(`past_due`, `canceled`, `unpaid`, …). Accounts billed through the App Store or
Play Store keep a permanently `incomplete` record on Anthropic's side because a
third party collects the payment, so that value is carried in `--json` but
never shown as a warning.

### Claude statusline capture (set this up once)

Claude Code pipes a JSON blob to its status line command on every refresh, and
that blob carries the account's 5h/7d rate-limit windows. Capturing it is the
primary way Claude quota windows reach plantrack: without it the Claude row has
no windows and you need a claude.ai session key (see `refresh-claude` above)
instead.

This repository ships the wrapper that does the capture,
[`scripts/statusline-wrapper.sh`](scripts/statusline-wrapper.sh). It reads the
blob once and feeds the same bytes to two consumers: `ptk capture-claude`,
which caches the windows in `~/.local/ptk/claude-rate-limits.json`, and your own
statusline command, whose output still renders as the status line unchanged.

Install it:

```bash
cp scripts/statusline-wrapper.sh ~/.claude/statusline-wrapper.sh
chmod +x ~/.claude/statusline-wrapper.sh
```

Then point the `statusLine` entry of `~/.claude/settings.json` at the wrapper,
passing your existing statusline command as its argument:

```json
{
  "statusLine": {
    "type": "command",
    "command": "~/.claude/statusline-wrapper.sh ~/.claude/statusline-command.sh"
  }
}
```

If you have no statusline command of your own yet, drop the argument — the
wrapper then only captures, and the status line stays empty. Two environment
variables cover the awkward cases: `PLANTRACK_STATUSLINE_COMMAND` gives the
wrapped command as a shell string (so it can carry its own arguments), and
`PLANTRACK_PTK` gives the path to the executable when `ptk` is not on the PATH
Claude Code runs commands with (`uv tool install .` puts it there).

The capture is best effort by design: a missing `ptk`, a rejected payload or a
hung capture can never break the status line or leak output into it. Claude Code
refreshes the status line roughly every 5 minutes, so any open session keeps the
numbers current — no manual action needed. To confirm it is working, open a
Claude Code session and then check the cache:

```bash
cat ~/.local/ptk/claude-rate-limits.json
uv run ptk status                    # the Claude row now shows both windows
```

### Scheduled monitoring

Both `status --json` and `usage --json` are suitable for cron, systemd timers,
or a monitoring collector. Run them as the same dedicated user that completed
`codex-login`.

```bash
uv run plantrack status --json > /var/lib/plantrack/status.json
uv run plantrack usage --days 30 --json > /var/lib/plantrack/usage.json
```

For cron, run every 15 minutes (create `/var/lib/plantrack` with ownership for
the service user first). The collected JSON contains account emails, so keep
the directory out of other users' reach:

```bash
install -o plantrack -g plantrack -m 750 -d /var/lib/plantrack
```

```cron
*/15 * * * * cd /opt/ai-coding-usage-tracker && umask 027 && /usr/local/bin/uv run plantrack status --json > /var/lib/plantrack/status.json
```

For systemd, use the same command in a oneshot service and timer:

```ini
# /etc/systemd/system/plantrack-status.service
[Service]
Type=oneshot
User=plantrack
WorkingDirectory=/opt/ai-coding-usage-tracker
ExecStart=/bin/sh -c '/usr/local/bin/uv run plantrack status --json > /var/lib/plantrack/status.json'
```

```ini
# /etc/systemd/system/plantrack-status.timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
```

This observes the authenticated ChatGPT Codex plan wherever you use Codex, but
provider-specific local detail (Claude transcripts, OpenCode storage, and local
Codex fallback sessions) still requires those agents and their configuration to
exist on the monitored machine.

Note that `status --json` includes the account email for plans that report one
(Claude, Codex), so protect the collected files the same way as other
credentials.

## Development

```bash
uv run pytest                # run the test suite
uv run pytest -q             # quiet mode
uv run ruff check .          # lint (config in pyproject.toml)
uv run ruff format --check . # formatting
uv lock --check              # uv.lock is in sync with pyproject.toml
```

GitHub Actions runs exactly these four checks on every push and pull request
(`.github/workflows/ci.yml`), on the Python version pinned in `.python-version`.

Project layout:

```
scripts/
└── statusline-wrapper.sh   # Claude statusline tee into `ptk capture-claude`
src/ai_coding_usage_tracker/
├── cli.py              # Typer commands (status, usage, plan, scan, ...)
├── config.py           # user config: disabled plans and manual API keys
├── discovery.py        # credential auto-discovery from local tool configs
├── models.py           # dataclasses shared across providers
├── parsing.py          # shared JSON/timestamp/token parsing helpers
├── paths.py            # config directory resolution (PLANTRACK_HOME override)
├── scan.py             # local-PC scan of tool configs, credentials and logs
├── store.py            # SQLite: usage history, status snapshots, status cache
├── tracker.py          # assembles PlanStatus for each discovered plan (parallel)
├── usage.py            # aggregation of usage records across providers
└── providers/
    ├── minimax.py      # MiniMax token plan remains API
    ├── zai.py          # Z.ai monitor quota API
    ├── claude.py       # Claude OAuth state + transcript parsing
    ├── claude_limits.py# Claude rate limit cache + session-key refresh
    ├── claude_profile.py # Claude account profile (plan tier, billing, status)
    ├── codex.py        # Codex JWT claims + session log parsing
    ├── volcano.py      # Volcano Engine Ark quotas via ArkCLI
    └── opencode.py     # OpenCode storage parsing
```

Use `PLANTRACK_HOME=<dir>` to point discovery at a fake home directory
(used by the tests).

## License

[MIT](LICENSE) © 2026 EnlightenK
