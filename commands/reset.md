---
description: Start the experiment over, measuring only what sessions spend from now on
---

Run this and print its output verbatim inside a fenced code block:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" reset
```

The report then counts each session, new or resumed, from its next prompt only. The mode,
compact-at and reduce-output settings are unchanged.
