---
description: Show whether the conciseness directive is cutting your token spend
argument-hint: "[test]"
---

Show the user the Token Diet report.

If `$ARGUMENTS` is empty, run:

```
python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

If `$ARGUMENTS` is `test`, run this instead, which shows every session however few
prompts it has, so the report's full shape is visible right away:

```
TOKEN_DIET_MIN_PROMPTS=1 python3 "${CLAUDE_PLUGIN_ROOT}/tokendiet.py" report
```

Print the output verbatim inside a fenced code block, so its columns stay aligned. Do not recompute it, extrapolate from it, or add any savings
claim the report does not itself make. If `$ARGUMENTS` is `test`, state plainly that
the output includes sessions too short to mean anything, so it is a format preview and not a
trustworthy result.
