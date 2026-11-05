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
DEFAULT_MIN_ARM_TURNS = 6
DEFAULT_GATE = 10


def _env_int(name, default):
    try:
        return max(1, int(os.environ[name]))
    except (KeyError, ValueError):
        return default


#: Turns per arm before a session can contribute a paired estimate.
MIN_ARM_TURNS = _env_int("TOKEN_DIET_MIN_TURNS", DEFAULT_MIN_ARM_TURNS)
#: Qualifying sessions before any number is shown. Both are lowerable by env var
#: so the report format can be exercised on one session, which the report then
#: labels: a relaxed threshold produces a shape, not a result.
GATE = _env_int("TOKEN_DIET_GATE", DEFAULT_GATE)
BOOT = 4000
#: First line of the directive. Its presence in an ``attachment`` record marks the
#: turn that follows as treated. Matching only attachments matters: a session that
#: merely *discusses* the directive carries the same text in ordinary output.
INJECTED_MARKER = "Keep this session token-efficient"


def directive():
    text = (HOME / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def arm(key):
    """Deterministic 50/50 split of any string. No stored state to lose."""
    return "treatment" if int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) % 2 else "control"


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


def parse(transcript_path, session_id):
    """Stream one transcript, splitting assistant turns into treated and untreated.

    Records arrive in order, and an injected directive appears as an ``attachment``
    just before the assistant turn it shaped, so a pending flag assigns it to the
    next turn. Assistant records are deduplicated on ``message.id``: real
    transcripts repeat roughly 40% of them, which would otherwise inflate counts.
    """
    inj, ctl, models, cost, unknown = [], [], Counter(), None, False
    pending, seen = False, set()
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
                if not pending and INJECTED_MARKER in json.dumps(rec):
                    pending = True
            elif kind == "assistant" and not rec.get("isSidechain"):
                if rec.get("sessionId") not in (None, session_id):
                    continue  # resumed transcript carrying another session
                msg = rec.get("message") or {}
                mid = msg.get("id")
                if mid in seen:
                    continue  # retried or repeated record
                if mid:
                    seen.add(mid)
                out = (msg.get("usage") or {}).get("output_tokens") or 0
                (inj if pending else ctl).append(out)
                pending = False
                if msg.get("model"):
                    models[msg["model"]] += 1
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
        elif name == "UserPromptSubmit":
            ensure_installed_at()
            # Keyed on the prompt so the split is deterministic and needs no
            # per-session counter: the same prompt always lands in the same arm.
            if arm(f"{session_id}:{event.get('prompt') or ''}") == "treatment":
                text, _ = directive()
                print(
                    json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}})
                )
    except Exception:  # nosec B110 # a measurement hook must never break the user's session
        pass


def effect(treat, ctrl):
    """Relative difference of medians, e.g. -0.14 for 14% lower."""
    base = statistics.median(ctrl)
    return None if base == 0 else statistics.median(treat) / base - 1.0


def paired(rows):
    """One within-session effect per qualifying session.

    The session stays the unit of analysis, so observations remain independent,
    but each session's estimate is already controlled for its own task and model.
    """
    out = []
    for r in rows:
        if len(r["inj"]) >= MIN_ARM_TURNS and len(r["ctl"]) >= MIN_ARM_TURNS:
            got = effect(r["inj"], r["ctl"])
            if got is not None:
                out.append(got)
    return out


def boot_ci(values, n=BOOT, seed=0x5EED):
    """Percentile interval for the median of per-session effects."""
    if not values:
        return None
    rng = random.Random(seed)  # nosec B311 # statistical resampling, not security
    draws = sorted(statistics.median([values[rng.randrange(len(values))] for _ in values]) for _ in range(n))
    return draws[int(0.025 * n)], draws[int(0.975 * n)]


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
            "Token Diet — no sessions measured yet. Open a new Claude Code session; "
            "it counts as soon as it has a few turns."
        ) + tail

    models = Counter(r["model"] for r in rows if r.get("model"))
    model = models.most_common(1)[0][0] if models else "unknown"
    rows = [r for r in rows if r.get("model") == model]
    effects = paired(rows)
    turns = sum(len(r["inj"]) + len(r["ctl"]) for r in rows)
    out = []

    if len(effects) < GATE:
        done = min(len(effects), GATE)
        bar = "#" * (done * 10 // GATE) + "-" * (10 - done * 10 // GATE)
        out.append("Token Diet — not enough data yet\n")
        out.append(f"  [{bar}] {len(effects)}/{GATE} sessions with enough turns in both arms")
        out.append(f"  {len(rows)} session(s) seen, {turns} turns measured")
        out.append(
            f"\nA session contributes once it has {MIN_ARM_TURNS} turns in each arm."
            f"\nWe will not show an estimate below {GATE} of them — it would be noise."
            f"\n\nDirective in use (d:{version}):\n\n{text}"
        )
        return "\n".join(out) + tail

    point = statistics.median(effects)
    lo, hi = boot_ci(effects)
    if GATE != DEFAULT_GATE or MIN_ARM_TURNS != DEFAULT_MIN_ARM_TURNS:
        out.append(
            f"*** TEST MODE — thresholds lowered to {GATE} session(s) of {MIN_ARM_TURNS}"
            f" turns per arm.\n*** This is the report's shape, not a trustworthy result."
            f" Defaults are {DEFAULT_GATE}/{DEFAULT_MIN_ARM_TURNS}.\n"
        )
    tier = "preliminary" if len(effects) < 30 else "measured" if len(effects) < 100 else "well-powered"
    plural = "" if len(effects) == 1 else "s"
    out.append(f"Token Diet — {tier} ({len(effects)} paired session{plural}, {turns} turns, {model})")
    out.append("Each session compares its own treated turns against its own untreated ones.\n")
    out.append(f"  Output per assistant turn   {say(point):<12} (range: {signed(lo)} to {signed(hi)})")
    out.append("")

    if hi < 0:
        out.append("Treated turns are genuinely shorter: the whole plausible range is below zero.")
        if hi - lo > 0.15:
            out.append("The range is wide, so trust the direction more than the exact size.")
    elif lo > 0:
        out.append(
            "On your sessions the directive made responses LONGER. It is not helping"
            "\nyou. Disable it from the /plugin menu."
        )
    else:
        out.append(
            "We can't tell whether this helped you. The range includes zero, which is\nconsistent with no effect."
        )

    spend = [r["cost_usd"] for r in rows if r.get("cost_usd") is not None]
    out.append(
        "\nRead this as a lower bound. An injected directive stays in the context"
        "\nwindow, so later untreated turns have still seen it, and that only ever"
        "\nshrinks the gap. The real effect is at least this large."
        f"\n\nThe directive costs ~{len(text) // 4} tokens on each treated turn."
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
