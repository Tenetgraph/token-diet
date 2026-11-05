---
description: Show whether the conciseness directive is cutting your token spend
argument-hint: "[test]"
---

Show the user the Token Diet report.

If `$ARGUMENTS` is empty, run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

If `$ARGUMENTS` is `test`, run this instead, which lowers the sample thresholds so the
report's full shape is visible from a single session:

```
TOKEN_DIET_GATE=1 TOKEN_DIET_MIN_TURNS=2 python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

Print the output verbatim. Do not recompute it, extrapolate from it, or add any savings
claim the report does not itself make. If the output is marked `TEST MODE`, state plainly
that the number is a format preview and not a trustworthy result.
