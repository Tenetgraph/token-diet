---
description: Show or set the context size at which treated sessions compact on resume
argument-hint: "[150k]"
---

Run this and print its output verbatim inside a fenced code block, so its columns stay aligned:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" compact-at $ARGUMENTS
```

With no argument it shows the current threshold. A value such as `150k` sets it, between
10k and 1M. If the output says it built a plugin file, show that file to the user as a
plugin install card so they can install it in one click. If no card can be shown, offer the
file for download and tell them to upload it under Customize → Plugins in place of the
current token-diet.
