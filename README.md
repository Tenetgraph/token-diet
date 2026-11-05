# Token Diet

A Claude Code plugin that nudges Claude to be concise — and then honestly tells you
whether that actually cut your token spend.

Most "make your agent cheaper" advice has no feedback loop: you add a prompt, you feel
thriftier, you never find out. Token Diet runs a real experiment on your own machine.

## How it works

Randomization happens **per turn**, not per session. Each prompt is coin-flipped from
its own text:

- **Treated turns (~50%)** get a short conciseness directive injected before Claude answers.
- **Untreated turns** get nothing.

Every session therefore contains both arms, and each session is compared against
*itself*. That matters: the biggest source of noise in this kind of measurement is
that one task simply isn't like another. Comparing turns inside a single session
removes task, project, and model differences for free, which is why this needs about
10 sessions rather than the ~60 a session-level comparison would require.

Measurement reads Claude Code's own transcripts **live**, so a session counts as soon
as it has enough turns and keeps counting as it grows. It never waits for you to close
anything — which matters, because measuring only at session close would quietly
exclude your longest-running sessions, and those are the expensive ones.

## Install

Requires `python3` (preinstalled on macOS and most Linux). No other dependencies.

```
/plugin marketplace add Tenetgraph/token-diet
/plugin install token-diet@token-diet
```

Then run `/token-diet` any time to see the report.

## What the report says

Nothing, at first. A session contributes an estimate once it has **6 turns in each
arm**, and the report shows no number until **10 such sessions** exist. Below that, any
figure would be noise, so it shows a progress bar instead.

Past the gate it reports one metric with a 95% interval: **median output tokens per
assistant turn**, computed within each session and then pooled across sessions.

If the result is null, it says so. If the directive made responses **longer** on your
sessions, it says that too, and tells you how to turn it off. That branch is tested.

## Read the number as a lower bound

An injected directive stays in the context window. A turn treated at prompt 5 is still
visible at prompt 6, so later untreated turns have *also* seen it. This contamination
can only shrink the measured gap, never inflate it — so the true effect is at least as
large as what's reported. The report says this too.

This is the main cost of the per-turn design, and it's a deliberate trade: a
conservative estimate you can get in a day beats an unbiased one that needs two months.

## What this design cannot measure

Being explicit, since these were real losses:

- **Cost split by arm.** Claude Code reports cost per *session*, not per turn. When both
  arms share a session, dollars can't be attributed to either. The report shows total
  API-equivalent spend as context, never as an effect.
- **Turns per session.** A session-level design can detect "conciseness backfired by
  causing extra round-trips." A within-session design cannot, because both arms live in
  the same conversation.

## Privacy

Local only. There is no network code in this plugin.

- State lives in `~/.claude/token-diet/`: an install timestamp and a parse cache.
- Session ids and transcript paths are SHA-256 hashed before storage. No prompts, file
  contents, file paths, or project names are ever recorded — only counts.
- `rm -rf ~/.claude/token-diet` resets the experiment.

## Limitations

- Only sessions started after install count. Earlier sessions were never randomized, so
  including them would turn this into a confounded before/after comparison. A session
  whose age can't be established is excluded too.
- Only your dominant model is compared, since token economics differ per model.
- "API-equivalent cost" is Anthropic's per-token figure. On Pro/Max subscriptions there
  is no marginal per-token charge, so treat it as a yardstick, not a bill.
- Short sessions never qualify. A session needs 12+ turns to contribute.
- Results describe your sessions on your machine. They don't generalise to your team.

## Claude Desktop

Desktop has no hook system and exposes no token counts, so neither the injection nor
the measurement can be automated there. [`desktop/`](desktop/README.md) has a paste-in
version of the directive and an explanation of why that's the best available option.

## Uninstall

Disable or remove from the `/plugin` menu. To delete collected data:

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
