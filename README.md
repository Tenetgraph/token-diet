# Token Diet

A Claude Code plugin that nudges Claude to be concise — and then honestly tells you
whether that actually cut your token spend.

Most "make your agent cheaper" advice has no feedback loop: you add a prompt, you feel
thriftier, you never find out. Token Diet runs a real experiment on your own machine.

## How it works

Every session is coin-flipped from its session id:

- **Treatment (~50%)** — a short conciseness directive is injected at session start.
- **Control (~50%)** — nothing is injected.

Both arms are measured identically from Claude Code's own transcript, which records
per-message token usage and a per-model cost figure. `/token-diet` compares the two
groups.

So the baseline is **your own untreated sessions, collected concurrently** — not a
published average, not a guess, and not a before/after comparison that would be
confounded by whatever else changed in your week.

Yes, this means half your sessions deliberately don't get the directive. That is the
price of knowing whether it works at all.

## Install

Requires `python3` (preinstalled on macOS and most Linux). No other dependencies.

```
/plugin marketplace add Tenetgraph/token-diet
/plugin install token-diet@token-diet
```

Then run `/token-diet` any time to see the report.

## What the report says

Nothing, at first. Below 30 sessions per arm it shows a progress bar and refuses to
print an estimate, because at that sample size any number would be noise.

Past the gate it reports three things, each with a 95% interval:

| Metric | Why |
|---|---|
| **Output tokens per assistant turn** | Primary. What the directive directly targets. Median, so one giant summary turn doesn't dominate. |
| **Turns per session** | Guardrail. Conciseness can backfire by causing clarification round-trips. A per-turn win with a turn-count regression is reported as inconclusive, not as a win. |
| **API-equivalent cost per session** | The headline. Taken from Claude Code's own cost accounting, not a pricing table we maintain. |

If the result is null, it says so. If the directive made things **worse** on your
sessions, it says that too, and tells you how to turn it off. That branch is tested.

## Claude Desktop

Desktop has no hook system and exposes no token counts, so neither the injection nor
the measurement can be automated there. [`desktop/`](desktop/README.md) has a
paste-in version of the directive and an explanation of why that's the best available
option.

## Privacy

Local only. There is no network code in this plugin.

- Records go to `~/.claude/token-diet/sessions.jsonl`, one line per session.
- Session ids are SHA-256 hashed before storage. No prompts, file contents, file paths,
  or project names are ever recorded — only counts.
- Delete that file to reset the experiment.

## Limitations

- You need roughly 60 sessions (30 per arm) before any number appears. At 30/arm only
  effects around 40% are reliably detectable; precision improves as you keep working.
- Only your dominant model is compared, since token economics differ per model.
- "API-equivalent cost" is Anthropic's per-token figure. On Pro/Max subscriptions there
  is no marginal per-token charge, so treat it as a consistent yardstick, not a bill.
- `SessionEnd` may not fire if Claude Code is killed hard, so some sessions go
  unrecorded. Missingness is random with respect to arm, so it costs precision rather
  than introducing bias.
- Results describe your sessions on your machine. They don't generalise to your team.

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
