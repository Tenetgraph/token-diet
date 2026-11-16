# Token Diet for Claude Desktop

Claude Desktop's chat mode can't run the plugin. Chat has no hook system, and an
installed extension can't inject instructions or read token counts, so there is
nothing to automate and nothing to measure. Cowork in Claude Desktop does run the
plugin; the main [README](../README.md) covers installing it there. See [Why chat mode has no
plugin](#why-chat-mode-has-no-plugin) below.

What does work is setting the directive once, by hand. It takes about a minute.

## Option A — personal preferences (recommended)

Applies to every conversation automatically.

**Settings → Profile → personal preferences**, then paste the text below.

## Option B — a Custom Style

Applies only when you select the style, which is useful if you want concise mode
for some work and not other work.

**Style selector (below the message box) → Create style**, paste the text below as
the instructions, and name it "Concise".

## The text to paste

```
Keep responses token-efficient:

- Answer directly. No preamble, no restating my question back to me.
- Don't summarize what you just said at the end of a response.
- Give me the answer first. Add reasoning only if I ask for it or if the
  answer is genuinely contestable.
- Skip caveats unless they would change my decision.
- Don't offer unsolicited alternatives, follow-up suggestions, or next steps.
- Don't re-explain context I gave you in my own message.
- For factual questions, two sentences beats two paragraphs.
- Match length to the question. A yes/no question gets a yes or no.
```

## Why chat mode has no plugin

The Claude Code version of this works because a `SessionStart` hook can inject text
into the model's context and the transcript records real token usage. Neither exists
in Desktop's chat mode:

- The MCP `instructions` field is **stored but never read** by Claude Desktop
  ([claude-code#43749](https://github.com/anthropics/claude-code/issues/43749)), and
  the same is true of claude.ai
  ([claude-ai-mcp#93](https://github.com/anthropics/claude-ai-mcp/issues/93), open).
- Extension `hooks/hooks.json` files install but never fire.
- MCP resources are opt-in; the model won't read one proactively.
- Tool descriptions do reach the model, but they're truncated and only
  probabilistically followed — and stuffing behavioral rules into a field meant to
  describe a tool is a hack we're not going to ship.
- Nothing exposes token counts or assistant output to an extension, so the A/B
  measurement the Claude Code plugin performs is impossible here.

If Anthropic starts reading the `instructions` field on Desktop, this becomes
automatable and we'll ship it.

## No measurement here

The Claude Code plugin tells you whether the directive actually helped, because it
can run a controlled experiment. This page can't. Treat the Desktop version as
an unmeasured best effort — the directive is the same idea, but you're taking it on
faith rather than on evidence.

If you want the number, use the [Claude Code plugin](../README.md).
