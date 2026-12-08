"""Hook events: directive injection, compaction on resume, the compact nudge and the handoff."""

import json
import os
from datetime import datetime, timezone

from . import common, experiment, plan_probe, transcripts

#: Only these SessionStart sources may trigger a compaction. "compact" must never
#: appear here: SessionStart re-fires with that source after compacting, so
#: injecting there would compact forever.
COMPACT_SOURCES = ("resume", "fork")
#: Handoff written before compaction and re-injected after it, capped to about 1.5k tokens.
HANDOFF_MAX_CHARS = 6000
HANDOFF_PROMPTS = 3
HANDOFF_FILES = 15
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
#: Live context at which any session, in either arm, is told to run /compact,
#: and how much further it must grow before being told again. Every call
#: re-reads the whole window, so a large context taxes each one.
NUDGE_AT = common.env_int("TOKEN_DIET_NUDGE_AT", 400_000)
NUDGE_STEP = common.env_int("TOKEN_DIET_NUDGE_STEP", 100_000)


def handle(event):
    """The JSON objects to print for one hook event, in order."""
    session_id = event.get("session_id") or ""
    if not session_id or os.environ.get(plan_probe.PROBE_ENV) or experiment.mode() == "off":
        return []
    name = event.get("hook_event_name")
    if name == "PreCompact":
        return _pre_compact(event, session_id)
    if name == "SessionStart":
        return _session_start(event, session_id)
    if name == "UserPromptSubmit":
        return _user_prompt(event, session_id)
    return []


def _pre_compact(event, session_id):
    if experiment.is_treated(session_id) and event.get("transcript_path"):
        handoff_path(session_id).write_text(handoff_text(event["transcript_path"], event.get("cwd")), encoding="utf-8")
    return []


def _session_start(event, session_id):
    experiment.ensure_installed_at()
    out = []
    saved = handoff_path(session_id)
    if event.get("source") == "compact" and saved.exists():
        text = saved.read_text(encoding="utf-8")
        saved.unlink()
        out.append({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})
    # Read-only: a session earns its arm by prompting, not by starting.
    # A resumed session already has one from its earlier prompts.
    treated = experiment.is_treated(session_id)
    context = transcripts.context_size(event.get("transcript_path") or "")
    fire = treated and event.get("source") in COMPACT_SOURCES and (context or 0) >= experiment.compact_at()
    log_session_start(event, context, fire)
    if fire:
        out.append({"hookSpecificOutput": {"hookEventName": "SessionStart", "initialUserMessage": "/compact"}})
    return out


def _user_prompt(event, session_id):
    experiment.ensure_installed_at()
    parts = []
    if experiment.is_treated(session_id, assign=True) and experiment.reduce_output():
        parts.append(experiment.directive()[0])
    nudge = compact_nudge(session_id, event.get("transcript_path") or "")
    if nudge:
        size = common.fmt(nudge)
        parts.append(
            f"Token Diet: this session's context is {size} tokens, and every call re-reads all of"
            f' it. Start your reply with one line telling the user: "Token Diet: context is {size} —'
            f' running /compact now would cut cost." Keep the "Token Diet:" prefix so the user knows'
            f" which plugin is recommending it. Then answer normally."
        )
    if not parts:
        return []
    out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n\n".join(parts)}}
    if nudge:
        out["systemMessage"] = f"Token Diet: context is {common.fmt(nudge)}. Run /compact to cut re-read cost."
    return [out]


def log_session_start(event, context, compacted):
    """Append one line per SessionStart. Nothing else records a resume."""
    session_id = event.get("session_id") or ""
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # Hashed, matching the report, so two entries can be told apart without
        # the log carrying anything identifying.
        "sid": common.sid_hash(session_id),
        "source": event.get("source"),
        "arm": experiment.arm_of(session_id),
        "context": context,
        "compacted": compacted,
    }
    with open(common.state_dir() / "session_starts.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def handoff_text(transcript_path, cwd=None):
    """Recent user prompts and edited files, read from the transcript with no model call."""
    prompts, files = [], []
    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            content = (rec.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else []
            if rec.get("type") == "user":
                if isinstance(content, str):
                    prompts.append(content)
                elif not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                    prompts.append(" ".join(b.get("text", "") for b in blocks if isinstance(b, dict)))
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") in EDIT_TOOLS:
                    path = (b.get("input") or {}).get("file_path") or (b.get("input") or {}).get("notebook_path")
                    if path and cwd and path.startswith(cwd.rstrip(os.sep) + os.sep):
                        path = os.path.relpath(path, cwd)
                    if path:
                        files = [f for f in files if f != path] + [path]
    per = HANDOFF_MAX_CHARS // (HANDOFF_PROMPTS + 2)
    text = "Token Diet handoff: facts from before compaction.\n\nMost recent requests, oldest first:\n"
    text += "\n".join(f"- {p.strip()[:per]}" for p in prompts[-HANDOFF_PROMPTS:])
    if files:
        text += "\n\nFiles edited, most recent last:\n" + "\n".join(f"- {f}" for f in files[-HANDOFF_FILES:])
    return text[:HANDOFF_MAX_CHARS]


def handoff_path(session_id):
    path = common.state_dir() / "handoff"
    path.mkdir(exist_ok=True)
    return path / f"{common.sid_hash(session_id)}.md"


def compact_nudge(session_id, transcript_path):
    """The context size to warn about, or None if no nudge is due.

    Fires once at NUDGE_AT, then again every NUDGE_STEP of further growth, so a
    large session is reminded without a line on every prompt. After a compaction
    the context drops below the last nudge, and the cycle starts over.
    """
    context = transcripts.context_size(transcript_path)
    if not context or context < NUDGE_AT:
        return None
    path = common.state_dir() / "nudges.json"
    try:
        sent = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sent = {}
    key = common.sid_hash(session_id)
    last = sent.get(key)
    if last and last <= context < last + NUDGE_STEP:
        return None
    sent[key] = context
    path.write_text(json.dumps(sent), encoding="utf-8")
    return context
