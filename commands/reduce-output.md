---
description: Show or set whether treated sessions get the conciseness directive
argument-hint: "[on|off]"
---

Run this and print its output verbatim inside a fenced code block, so its columns stay aligned:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" reduce-output $ARGUMENTS
```

With no argument it shows the current setting. `on` adds the conciseness directive to every
prompt in a treated session; `off`, the default, adds it to none. Compaction is unaffected.
If the output says it built a plugin file, show that file to the user as a plugin install card
so they can install it in one click. If no card can be shown, offer the file for download and
tell them to upload it under Customize → Plugins in place of the current token-diet.
