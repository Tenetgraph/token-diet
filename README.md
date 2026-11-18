# Token Diet

A Claude plugin that cuts token spend and measures whether the cut was real. It is intentionally very simple and requires you to configure nothing. The default mode, "experiment", runs an experiment where only some sessions get the token-saving commands. This allows you to see token savings after you run somewhere between 8 and 10 sessions. Once you are convinced, change the mode to "always" to apply the token-savings to all future sessions.

- Treated sessions get a short conciseness directive on every prompt, and are compacted
  when resumed with a large context.
- Control sessions get neither.
- `/token-diet` compares the two arms on your own sessions.

## Install

Requires `python3` on the `PATH` that Claude Code runs hooks with. macOS and most Linux
distributions include it. There are no other dependencies.

Run these inside Claude Code:

```
/plugin marketplace add Tenetgraph/token-diet
/plugin install token-diet@token-diet
```

Then start a new session. The hooks load at session start, so sessions that are
already open stay unchanged.

The plugin installs into `~/.claude`, so installing it once enables it in every
environment on the machine that reads that directory (see below).

To install from a local clone instead:

```
/plugin marketplace add /path/to/token-diet
/plugin install token-diet@token-diet
```

### Claude Cowork

Cowork, the agent mode in the Claude Desktop app, runs Claude Code in its own cloud
environment, so it installs the plugin from a file rather than from a marketplace.
Each Cowork session starts with empty plugin state, so every session is treated: the
plugin runs always-on, and token savings cannot be compared between sessions.

#### Install

1. In a clone of this repository on the Mac, build the plugin file:

   ```
   git pull
   python3 tokendiet.py package
   ```

   This writes `token-diet.plugin` in the current folder.
2. In a Cowork chat, attach `token-diet.plugin` and ask: "Show a card that lets me install
   this plugin."
3. Click **Install** on the card. Typing "install" does not work: the session cannot
   install plugins itself.
4. Start a new Cowork session. Plugins load only when a session starts.
5. Run `/token-diet:compact-at`. A reply such as "Token Diet compacts treated sessions on
   resume once context reaches 200k" confirms the plugin is loaded.

If no card appears, use **Customize → Plugins**: remove the current token-diet, then choose
**Add → Upload plugin** and pick the file.

#### Change the compaction threshold

Cowork forgets saved settings between sessions, so the threshold has to travel inside the
plugin file.

1. In any Cowork session, run `/token-diet:compact-at 150k`, with the value you want
   between 10k and 1M.
2. The reply ends with "Built …/token-diet.plugin with compaction at 150k", followed by a
   plugin card. Until it is installed, the value applies to the current session only.
3. Click **Install** on the card. No download is needed.
4. Start a new Cowork session and run `/token-diet:compact-at`. It shows the new value and
   offers no card.

#### Update

1. Build and install the new version as in Install. A new version comes with the default
   200k.
2. If a custom threshold is in use, run `/token-diet:compact-at` with it again in a new
   session and install the card it offers.

Building on a Mac where `/token-diet:compact-at` was set in Claude Code bakes that value into
the file instead, so step 2 is not needed there.

#### What differs in Cowork

- Cowork stores its transcripts and the plugin's state inside its own environment, in
  `/root/.claude`, not in `~/.claude` on the Mac. Run `/token-diet:token-diet` and
  `/token-diet:status` inside Cowork to see the current session.
- `/token-diet:status` links to claude.ai's usage page instead of showing plan usage,
  because Cowork holds the login.

## Where it works

The plugin needs Claude Code's hooks and plugin commands. It works anywhere Claude Code
itself runs on the local machine and reads `~/.claude`.

| Environment | Works | Notes |
|---|---|---|
| Claude Code CLI in any terminal | Yes | Includes macOS Terminal, iTerm2, Warp, Ghostty, tmux and Linux terminals |
| Terminal inside an IDE | Yes | Running `claude` in the integrated terminal of VS Code, Cursor, Windsurf, JetBrains IDEs, Zed or any other editor |
| Claude Code extension for VS Code | Yes | Shares the plugins installed by the CLI |
| Cursor | Yes | Through the Claude Code extension for VS Code, or the CLI in its terminal |
| Conductor | Yes | Each workspace runs Claude Code, so every workspace session is in the experiment |
| Claude Cowork (Claude Desktop) | Yes | Installed from a `.plugin` file, with its own state and report. See [Claude Cowork](#claude-cowork) |
| Claude Code on the web (claude.ai/code) | No | Sessions run on a remote machine without the local `~/.claude` |
| Claude Desktop chat mode | No | It has no hooks. [`desktop/`](desktop/README.md) has a paste-in version of the directive |

- A GUI app launched from the Dock may run hooks with a shorter `PATH` than a terminal.
  If `python3` resolves only in the terminal, start the app from the terminal, or link
  `python3` into `/usr/bin` or `/usr/local/bin`.
- Sessions from every local environment land in the same experiment, because each one
  writes its transcripts to `~/.claude/projects`. Cowork is the exception.

## Commands

| Command | What it does |
|---|---|
| `/token-diet:token-diet` | Shows the report: one row per session with its arm, prompts, output tokens, cache reads, cache writes, live context, compactions and cost, then the per-prompt difference between treated and control |
| `/token-diet:status` | Shows plan usage, this session's live context, arm and spend, and every session's spend in the last five hours. Flags calls that ran an older, more expensive Opus model |
| `/token-diet:mode` | Shows the current mode |
| `/token-diet:mode always` | Treats every session and adds no new sessions to the experiment |
| `/token-diet:mode off` | Turns the plugin off: no directive, no compaction and no nudge. The report and status still work |
| `/token-diet:mode experiment` | Resumes the treated-versus-control split. This is the default |
| `/token-diet:compact-at` | Shows the context size at which treated sessions compact on resume |
| `/token-diet:compact-at 150k` | Sets that size, between 10k and 1M. It is saved in `~/.claude/token-diet` and survives plugin updates. In Cowork it also builds a new plugin file to upload |

### Turning it off

`/token-diet:mode off` pauses the plugin without uninstalling it.

- No new prompt gets the directive.
- No resumed session is compacted, and no session gets the `/compact` nudge.
- No new session joins the experiment. Sessions keep the arms they already have.
- `/token-diet` and `/token-diet:status` still work, and the report says the mode is off.
- `/token-diet:mode experiment` turns it back on.

### The report

- A session joins the experiment on its first prompt after install, and only what it
  spends from that point counts.
- 60% of new sessions are treated and 40% are control. Assignment balances toward that
  share rather than flipping a coin, because only a handful of sessions are long-lived.
- Sessions with fewer than 6 prompts are left out of the table, because they say little
  about either arm. Their prompts still count toward savings per user.
- Past 14 sessions, the table shows a fixed sample of 14 that keeps each arm's share. The
  per-prompt figures and savings per user still use every session.
- With few sessions, the differences are mostly noise. The report says so.
- Cost is the API-equivalent figure at published rates, priced from each call's tokens.
  On a Pro or Max plan it is a yardstick, not a bill.
- Savings per user is the per-prompt cost difference between control and treated, times
  the prompts per day since install in every session in the experiment, short ones
  included, over 30 days. It assumes every session were treated, and carries the same
  noise as the per-prompt figures.

### Status

- Plan usage comes from Anthropic's usage endpoint, called with Claude Code's own login.
  The endpoint is undocumented and can change. It answers for every plan, Team included.
- If the endpoint cannot answer, plan usage comes from a short interactive `claude`
  session that sends one tiny prompt. That works only on Pro, Max and Ultra plans, and
  needs the `claude` CLI on `PATH`.
- The result is cached for five minutes. Set `TOKEN_DIET_NO_PLAN=1` to skip it.
- Cowork holds the login itself, so its status links to claude.ai's usage page instead.

### Automatic behaviour

These run from the hooks, with no command.

| Behaviour | Applies to | Setting |
|---|---|---|
| Conciseness directive on every prompt | Treated sessions | Text in `prompts/directive.md` |
| `/compact` on resume or fork once context reaches 200K | Treated sessions | `/token-diet:compact-at`, or `TOKEN_DIET_COMPACT_AT`, which overrides it |
| One-line nudge to run `/compact` at 400K context, then every further 100K | All sessions | `TOKEN_DIET_NUDGE_AT`, `TOKEN_DIET_NUDGE_STEP` |
| Handoff of the last 3 requests and the last 15 edited files across any compaction | Treated sessions | Capped at 6,000 characters |
| Compaction once per 5-hour window when plan usage reaches 75%, at the end of a turn | All sessions, on Claude Code 2.1.290 or later | `TOKEN_DIET_PLAN_COMPACT_AT` |

## Privacy

Local, except for plan usage. The only thing the plugin sends off the machine is the
plan usage request: Claude Code's login token goes to `api.anthropic.com`, the same
service Claude Code already sends it to. Nothing about sessions goes with it.

- State lives in `~/.claude/token-diet/`.
- Session ids are SHA-256 hashed before storage. The report records only counts, with
  no prompts, file contents, file paths or project names.
- The compaction handoff is the exception. It writes the last few prompts and edited
  file paths to `~/.claude/token-diet/handoff/` just before compaction and deletes the
  file once the compacted session has read it.

## Uninstall

To pause it without uninstalling, run `/token-diet:mode off`. To remove it, disable or
remove the plugin from the `/plugin` menu. To delete its data and reset the
experiment:

```
rm -rf ~/.claude/token-diet
```

## Development

```
uv sync --group dev
uv run ruff check . && uv run ruff format --check .
uv run bandit -r tokendiet.py -q
uv run pytest -q
```

All logic lives in `tokendiet.py`. The directive text is `prompts/directive.md`.

Licensed Apache-2.0. Built by [TenetGraph](https://tenetgraph.ai).
