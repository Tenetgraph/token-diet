---
description: Switch between the treated-versus-control experiment and treating every session
argument-hint: "[experiment|always|off]"
---

Run this and print its output verbatim inside a fenced code block, so its columns stay aligned:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" mode $ARGUMENTS
```

With no argument it shows the current mode. `always` treats every new prompt and stops
adding sessions to the experiment; `off` makes the hooks do nothing; `experiment` resumes the
treated-versus-control split.
