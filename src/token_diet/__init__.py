"""Token Diet: cut Claude Code token spend, and measure whether it worked.

Whole sessions are the unit. A treated session gets a conciseness directive injected on
every prompt and is compacted on resume once its context is large; a control session gets
neither. Sessions rather than turns, because compaction cannot be split: once a session
compacts, every later turn in it sees the smaller context.

Local only, except for the plan usage request in plan_usage.
"""
