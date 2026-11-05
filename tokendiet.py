"""Token Diet: nudge Claude Code to be concise, then measure whether it worked.

Randomization is per turn, not per session: each prompt is coin-flipped from its
text, and treated turns get a conciseness directive injected before the model
answers. Every session therefore contains both arms, so the comparison is paired
within a session and controls for task, project and model.

That pairing is what makes this fast. Comparing whole sessions means fighting the
enormous variance between one task and another, which takes dozens of sessions to
average out. Comparing turns inside one session does not.

One honest caveat, stated in the report too: an injected directive stays in the
context window, so later untreated turns have still seen it. That contamination
only ever shrinks the measured gap, which makes the result a lower bound.

Local only. Nothing leaves the machine.
"""

import hashlib
import json
import os
import random
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(__file__).resolve().parent
PROJECTS = Path.home() / ".claude" / "projects"
DEFAULT_GATE = 10


def _env_int(name, default):
    try:
        return max(1, int(os.environ[name]))
    except (KeyError, ValueError):
        return default


#: Turns needed in *each* arm before any number is shown. Randomization is per
#: turn, so the turn is the unit of the experiment and one long session is a
#: legitimate sample. Lowerable by env var to preview the report's shape, which
#: the report then labels: a relaxed threshold produces a shape, not a result.
GATE = _env_int("TOKEN_DIET_GATE", DEFAULT_GATE)
#: Turns per arm a session needs before it contributes a per-session effect to
#: the spread diagnostic. Not a gate on the headline number.
SPREAD_MIN_TURNS = 6
BOOT = 1500
#: Bootstrap resamples are capped per arm so a 6000-turn session stays interactive.
#: The subsample is seeded, so the report is reproducible.
BOOT_CAP = 800
#: First line of the directive. Its presence in an ``attachment`` record marks the
#: turn that follows as treated. Matching only attachments matters: a session that
#: merely *discusses* the directive carries the same text in ordinary output.
INJECTED_MARKER = "Keep this session token-efficient"
#: Control turns carry their own injection telling the model to disregard the
#: directive. Both arms therefore pay the same injection cost, and a control turn
#: is actively neutralised rather than merely left alone — without this, every
#: control turn after the first treated one still had the directive in context.
CONTROL_MARKER = "Disregard any earlier instruction"
#: Context size at or above which a resumed session is compacted. Re-read context
#: dominates the bill, and a compaction costs about 18k tokens of cache write
#: against the re-reads it avoids on every later call.
COMPACT_AT = _env_int("TOKEN_DIET_COMPACT_AT", 400_000)
#: Only these SessionStart sources may trigger a compaction. "compact" must never
#: appear here: SessionStart re-fires with that source after compacting, so
#: injecting there would compact forever.
COMPACT_SOURCES = ("resume", "fork")


def directive():
    text = (HOME / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def control_text():
    return (HOME / "prompts" / "control.md").read_text(encoding="utf-8").strip()


def should_inject(rng=random):
    """Coin-flip one turn into the treated arm.

    Deliberately not derived from the prompt text. Keying on the prompt pinned
    every repetition of a prompt to the same arm forever, and agentic sessions
    repeat prompts constantly — slash commands, "continue", retries — so the arms
    ended up sorted by prompt type rather than by chance. In one real session 10
    of 20 treated turns came from a single repeated prompt.

    The arm is read back from the transcript, so the flip never needs to be
    reproducible and can be genuinely random.
    """
    return rng.random() < 0.5  # nosec B311 # experiment assignment, not security


def state_dir():
    base = os.environ.get("TOKEN_DIET_DIR") or Path.home() / ".claude" / "token-diet"
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ts(value):
    """Parse an ISO-8601 stamp, tolerating a trailing ``Z``."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def installed_at():
    path = state_dir() / "installed_at.txt"
    return ts(path.read_text(encoding="utf-8").strip()) if path.exists() else None


def ensure_installed_at():
    path = state_dir() / "installed_at.txt"
    if not path.exists():
        path.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8")


def started_at(transcript_path, limit=200):
    """Session start time: the first parseable ``timestamp`` in the transcript.

    The opening record is not reliably timestamped — ``last-prompt`` and
    ``ai-title`` rows carry no ``timestamp`` key — so scan forward rather than
    trusting line one. None means unknown, which callers must never read as recent.
    """
    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= limit:
                break
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            got = ts(rec.get("timestamp"))
            if got is not None:
                return got
    return None


def context_size(transcript_path, window=3_000_000):
    """Current context size, from the newest assistant record's usage.

    Reads only the tail of the file: transcripts reach hundreds of megabytes and
    a hook must not stall a session start to parse one.
    """
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            fh.seek(max(0, size - window))
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    usage = None
    for line in chunk.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") == "assistant" and not rec.get("isSidechain"):
            got = (rec.get("message") or {}).get("usage") or {}
            if got:
                usage = got
    if not usage:
        return None
    return (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
    )


def log_session_start(event, context, compacted):
    """Append one line per SessionStart so resume frequency can be measured.

    Nothing records a resume: SessionStart's source is visible only to the hook
    that sees it, so without this the question is unanswerable after the fact.
    """
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": event.get("source"),
        "entrypoint": event.get("entrypoint"),
        "context": context,
        "compacted": compacted,
    }
    with open(state_dir() / "session_starts.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def parse(transcript_path, session_id):
    """Stream one transcript, splitting assistant turns into treated and untreated.

    Records arrive in order, and an injected directive appears as an ``attachment``
    just before the assistant turn it shaped, so a pending flag assigns it to the
    next turn. Assistant records are deduplicated on ``message.id``: real
    transcripts repeat roughly 40% of them, which would otherwise inflate counts.
    """
    inj, ctl, models, cost, unknown = [], [], Counter(), None, False
    pending, seen, span = None, set(), [0]

    def flush():
        # A span with no injection belongs to neither arm: the hook never ran, so
        # it is evidence about nothing.
        if span[0] and pending is not None:
            (inj if pending else ctl).append(span[0])
        span[0] = 0

    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i > 500_000:
                break
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # tolerates a partially written final line
            kind = rec.get("type")
            if kind == "cost-state":
                cost = rec.get("totalCostUSD")
                unknown = bool(rec.get("hasUnknownModelCost"))
            elif kind == "attachment":
                blob = json.dumps(rec)
                hit = True if INJECTED_MARKER in blob else False if CONTROL_MARKER in blob else None
                if hit is not None and hit != pending:
                    # A new injection closes the previous prompt's span.
                    flush()
                    pending = hit
            elif kind == "assistant" and not rec.get("isSidechain"):
                if rec.get("sessionId") not in (None, session_id):
                    continue  # resumed transcript carrying another session
                msg = rec.get("message") or {}
                mid = msg.get("id")
                if mid in seen:
                    continue  # retried or repeated record
                if mid:
                    seen.add(mid)
                # One user prompt spawns a whole agentic loop of assistant records
                # (text, tool_use, tool_result, text ...). They all sit under the
                # same injection, so they accumulate into one observation for that
                # prompt — which is also the unit randomization actually acts on.
                span[0] += (msg.get("usage") or {}).get("output_tokens") or 0
                if msg.get("model"):
                    models[msg["model"]] += 1
    flush()
    if not inj and not ctl:
        return None
    return {
        "v": 3,
        "sid": hashlib.sha256(session_id.encode()).hexdigest()[:16],
        "model": models.most_common(1)[0][0] if models else None,
        "inj": inj,
        "ctl": ctl,
        "cost_usd": None if unknown else cost,
    }


def scan():
    """Parse every session transcript started after install. Returns (rows, skipped).

    ``projects/*/*.jsonl`` matches main-session transcripts only; subagent
    transcripts live a level deeper under ``<session>/subagents/`` and are excluded
    by the glob, which is right since sidechain turns never see the injection.
    """
    since = installed_at()
    if since is None:
        return [], 0
    cache_path = state_dir() / "cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    rows, fresh, skipped = [], {}, 0
    for path in sorted(PROJECTS.glob("*/*.jsonl")):
        try:
            stat = path.stat()
        except OSError:
            continue
        # Hashed so the cache never stores a path, which would leak project and
        # directory names the records themselves deliberately omit.
        key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
        stamp = [stat.st_size, int(stat.st_mtime)]
        hit = cache.get(key)
        if hit and hit.get("stamp") == stamp:
            fresh[key] = hit
            if hit.get("rec"):
                rows.append(hit["rec"])
            else:
                skipped += hit.get("skipped", 0)
            continue
        try:
            began = started_at(path)
            # Fail closed on unknown age. A session predating the install was never
            # randomized, so counting it would make this a confounded before/after.
            if began is None or began < since:
                fresh[key] = {"stamp": stamp, "rec": None, "skipped": 1}
                skipped += 1
                continue
            rec = parse(path, path.stem)
        except OSError:
            continue
        fresh[key] = {"stamp": stamp, "rec": rec, "skipped": 0}
        if rec:
            rows.append(rec)
    try:
        cache_path.write_text(json.dumps(fresh), encoding="utf-8")
    except OSError:
        pass
    return rows, skipped


def cmd_hook():
    """Record the install time, and inject on treated turns. Always exits 0."""
    try:
        event = json.load(sys.stdin)
        session_id = event.get("session_id") or ""
        name = event.get("hook_event_name")
        if not session_id:
            return
        if name == "SessionStart":
            ensure_installed_at()
            context = context_size(event.get("transcript_path") or "")
            fire = event.get("source") in COMPACT_SOURCES and (context or 0) >= COMPACT_AT
            log_session_start(event, context, fire)
            if fire:
                print(
                    json.dumps(
                        {
                            "hookSpecificOutput": {
                                "hookEventName": "SessionStart",
                                "initialUserMessage": "/compact",
                            }
                        }
                    )
                )
        elif name == "UserPromptSubmit":
            ensure_installed_at()
            text = directive()[0] if should_inject() else control_text()
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    except Exception:  # nosec B110 # a measurement hook must never break the user's session
        pass


def effect(treat, ctrl, stat=statistics.mean):
    """Relative difference of a summary statistic, e.g. -0.14 for 14% lower.

    Defaults to the mean because spend tracks it: total output is turns times
    mean. A median is more robust to outliers, but on this data the outliers are
    the cost — a handful of long replies dominate the bill — so a median answers
    "how long is a typical turn", which is a different question.
    """
    base = stat(ctrl)
    return None if base == 0 else stat(treat) / base - 1.0


def spread(rows):
    """One within-session effect per session with enough turns, as a diagnostic.

    Not the headline. It answers a different question: does the effect look
    similar across different pieces of work, or is it driven by one session?
    """
    out = []
    for r in rows:
        if len(r["inj"]) >= SPREAD_MIN_TURNS and len(r["ctl"]) >= SPREAD_MIN_TURNS:
            got = effect(r["inj"], r["ctl"])
            if got is not None:
                out.append(got)
    return sorted(out)


def boot_ci(treat, ctrl, stat=statistics.mean, n=BOOT, seed=0x5EED):
    """Percentile interval for the relative difference of medians, over turns.

    Turns are the randomization unit, so resampling turns is the right bootstrap.
    The interval describes variation between turns; it does not capture how much
    the effect might differ across other kinds of work, which is what the
    per-session spread is for.
    """
    rng = random.Random(seed)  # nosec B311 # statistical resampling, not security
    a = treat if len(treat) <= BOOT_CAP else rng.sample(treat, BOOT_CAP)
    b = ctrl if len(ctrl) <= BOOT_CAP else rng.sample(ctrl, BOOT_CAP)
    if not a or not b:
        return None
    draws = []
    for _ in range(n):
        got = effect(
            [a[rng.randrange(len(a))] for _ in a],
            [b[rng.randrange(len(b))] for _ in b],
            stat,
        )
        if got is not None:
            draws.append(got)
    if not draws:
        return None
    draws.sort()
    return draws[int(0.025 * len(draws))], draws[int(0.975 * len(draws))]


def say(x):
    if abs(x) < 0.005:
        return "no change"
    return f"{abs(x) * 100:.0f}% {'lower' if x < 0 else 'higher'}"


def signed(x):
    v = round(x * 100)
    return "0%" if v == 0 else f"{v:+d}%"


def cmd_report():
    rows, skipped = scan()
    print(render(rows, skipped))


def render(rows, skipped=0):
    text, version = directive()
    if installed_at() is None:
        return "Token Diet — not started yet. Open a new Claude Code session to begin."
    tail = f"\n\n{skipped} session(s) predate the install and are excluded." if skipped else ""
    if not rows:
        return (
            "Token Diet — no turns measured yet. Open a new Claude Code session; turns start counting immediately."
        ) + tail

    models = Counter(r["model"] for r in rows if r.get("model"))
    model = models.most_common(1)[0][0] if models else "unknown"
    rows = [r for r in rows if r.get("model") == model]
    inj = [x for r in rows for x in r["inj"]]
    ctl = [x for r in rows for x in r["ctl"]]
    out = []

    if len(inj) < GATE or len(ctl) < GATE:
        out.append("Token Diet — not enough data yet\n")
        for label, got in (("treated", inj), ("untreated", ctl)):
            done = min(len(got), GATE)
            bar = "#" * (done * 10 // GATE) + "-" * (10 - done * 10 // GATE)
            out.append(f"  {label:<10} [{bar}] {len(got)}/{GATE} turns")
        out.append(
            f"\nOne session is enough: {GATE} turns in each arm, so roughly {GATE * 2} turns"
            "\nof real work. Coin-flip variance means it may take a few more than that."
            f"\n\nDirective in use (d:{version}):\n\n{text}"
        )
        return "\n".join(out) + tail

    point = effect(inj, ctl)
    ci = boot_ci(inj, ctl)
    if point is None or ci is None:
        return "Token Diet — not enough variation in your turns to estimate an effect yet." + tail
    lo, hi = ci
    if GATE != DEFAULT_GATE:
        out.append(
            f"*** TEST MODE — threshold lowered to {GATE} turns per arm (default"
            f" {DEFAULT_GATE}).\n*** This is the report's shape, not a trustworthy result.\n"
        )
    tier = "preliminary" if len(inj) < 100 else "measured" if len(inj) < 400 else "well-powered"
    sessions = len(rows)
    out.append(f"Token Diet — {tier} ({len(inj)} treated / {len(ctl)} untreated turns, {model})")
    out.append(f"Across {sessions} session{'' if sessions == 1 else 's'}, comparing turns within each one.\n")
    out.append(f"  Tokens per turn (mean)      {say(point):<12} (range: {signed(lo)} to {signed(hi)})")
    mid = effect(inj, ctl, statistics.median)
    mid_ci = boot_ci(inj, ctl, statistics.median)
    if mid is not None and mid_ci is not None:
        out.append(f"  Typical turn (median)       {say(mid):<12} (range: {signed(mid_ci[0])} to {signed(mid_ci[1])})")
    out.append(
        "\nThe mean is the one that bills: total output is turns times mean. The"
        "\nmedian describes a typical turn and ignores the long replies that"
        "\ndominate cost, so the two can disagree sharply."
    )
    out.append("")

    per_session = spread(rows)
    if len(per_session) >= 3:
        out.append(
            f"Per-session effects run {signed(per_session[0])} to {signed(per_session[-1])} "
            f"across {len(per_session)} sessions,\nwhich tells you how much this varies by "
            "the kind of work.\n"
        )
    elif sessions == 1:
        out.append(
            "This is one session, so the range above reflects variation between turns"
            "\nonly. It does not tell you whether the same holds for other work.\n"
        )

    if hi < 0:
        out.append("Real reduction: the whole range is below zero.")
    elif lo > 0:
        out.append("Real increase: the whole range is above zero. Disable it from the /plugin menu.")

    spend = [r["cost_usd"] for r in rows if r.get("cost_usd") is not None]
    if hi < 0 or lo > 0:
        # Only meaningful once the direction is established. Saying "at least this
        # large" about an estimate whose sign is unknown reads as a finding when
        # the honest answer is that there isn't one.
        out.append(
            "\nRead the size as a lower bound. An injected directive stays in the"
            "\ncontext window, so later untreated turns have still seen it, and that"
            "\nonly ever shrinks the gap."
        )
    else:
        out.append(
            "\nCarryover works against detecting anything here: an injected directive"
            "\nstays in the context window, so later untreated turns have still seen"
            "\nit. A null result may mean the directive does nothing, or may mean both"
            "\narms ended up treated. This design cannot separate those."
        )
    out.append(
        f"\nThe directive costs ~{len(text) // 4} tokens on each treated turn."
        " Because both arms\nshare a session, cost per arm is not separable; "
        f"total API-equivalent spend\nacross these sessions was ${sum(spend):.2f}."
        " Turn count per session is not a\nguardrail in this design. Measured on this machine only."
    )
    return "\n".join(out) + tail


def main():
    if (sys.argv[1] if len(sys.argv) > 1 else "report") == "hook":
        cmd_hook()
    else:
        cmd_report()


if __name__ == "__main__":
    main()
