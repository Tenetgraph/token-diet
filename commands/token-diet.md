---
description: Show whether the conciseness directive is cutting your token spend
argument-hint: "[status|test]"
---

Show the user the Token Diet report.

If `$ARGUMENTS` is empty, run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

If `$ARGUMENTS` is `status`, run this instead. It shows this session's live context
and the last five hours of usage across all sessions:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" status
```

If `$ARGUMENTS` is `test`, run this instead, which lowers the turn threshold so the
report's full shape is visible after only a couple of turns:

```
TOKEN_DIET_GATE=2 python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

Print the output verbatim. Do not recompute it, extrapolate from it, or add any savings
claim the report does not itself make. If the output is marked `TEST MODE`, state plainly
that the number is a format preview and not a trustworthy result.
