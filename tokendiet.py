"""Token Diet: nudge Claude Code to be concise, then measure whether it worked.

Every session is coin-flipped from its id: half get a conciseness directive
injected at SessionStart, half get nothing. Both are measured identically by
reading Claude Code's own transcripts, so the baseline is your own untreated
sessions.

Measurement reads transcripts live rather than waiting for a session to end.
A session that stays open for days still counts, which matters because the
long sessions are the expensive ones.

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
GATE = 30  # sessions per arm before any number is shown
BOOT = 4000
#: First line of the directive. Its presence in an ``attachment`` record proves
#: the SessionStart injection actually reached the model. Matching only on
#: attachments matters: a session that merely *discusses* the directive (such as
#: one editing this repo) carries the same text in ordinary assistant output.
INJECTED_MARKER = "Keep this session token-efficient"


def directive():
    text = (HOME / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def arm(session_id):
    digest = hashlib.sha256(session_id.encode()).hexdigest()
    return "treatment" if int(digest[:8], 16) % 2 else "control"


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
    """When the experiment started. Sessions older than this were never randomized."""
    path = state_dir() / "installed_at.txt"
    if not path.exists():
        return None
    return ts(path.read_text(encoding="utf-8").strip())


def ensure_installed_at():
    path = state_dir() / "installed_at.txt"
    if not path.exists():
        path.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8")


def started_at(transcript_path, limit=200):
    """Session start time: the first parseable ``timestamp`` in the transcript.

    The opening record is not reliably timestamped — ``last-prompt`` and
    ``ai-title`` rows carry no ``timestamp`` key — so scan forward a little
    rather than trusting line one. Returns None when no stamp is found, which
    callers must treat as unknown, never as recent.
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
    """Stream one transcript. Returns a session record, or None if it has no turns."""
    outs, models, cost, unknown, injected = [], Counter(), None, False, False
    seen = set()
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
                if not injected and INJECTED_MARKER in json.dumps(rec):
                    injected = True
            elif kind == "assistant" and not rec.get("isSidechain"):
                if rec.get("sessionId") not in (None, session_id):
                    continue  # resumed transcript carrying another session
                msg = rec.get("message") or {}
                mid = msg.get("id")
                if mid in seen:
                    continue  # retried request
                if mid:
                    seen.add(mid)
                outs.append((msg.get("usage") or {}).get("output_tokens") or 0)
                if msg.get("model"):
                    models[msg["model"]] += 1
    if not outs:
        return None
    return {
        "v": 2,
        "sid": hashlib.sha256(session_id.encode()).hexdigest()[:16],
        "arm": arm(session_id),
        "injected": injected,
        "model": models.most_common(1)[0][0] if models else None,
        "turns": len(outs),
        "out_median": statistics.median(outs),
        "out_sum": sum(outs),
        "cost_usd": None if unknown else cost,
    }


def scan():
    """Parse every session transcript started after install. Returns (rows, skipped).

    ``projects/*/*.jsonl`` matches main-session transcripts only; subagent
    transcripts live one level deeper under ``<session>/subagents/`` and are
    excluded by the glob, which is what we want since sidechain traffic never
    sees the injected directive.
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
        # Hashed so the cache never stores a path, which would leak project
        # and directory names the records themselves deliberately omit.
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
            # Fail closed on unknown age. A session that started before the
            # install was never randomized, so counting it would turn the
            # experiment into a confounded before/after comparison.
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
    """Inject the directive on SessionStart. Must always exit 0 with clean stdout."""
    try:
        event = json.load(sys.stdin)
        session_id = event.get("session_id") or ""
        if not session_id or event.get("hook_event_name") != "SessionStart":
            return
        ensure_installed_at()
        if arm(session_id) == "treatment":
            text, _ = directive()
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))
    except Exception:  # nosec B110 # a measurement hook must never break the user's session
        pass


def effect(treat, ctrl):
    """Relative difference of medians, e.g. -0.14 for 14% lower."""
    base = statistics.median(ctrl)
    return None if base == 0 else statistics.median(treat) / base - 1.0


def boot_ci(treat, ctrl, n=BOOT, seed=0x5EED):
    rng = random.Random(seed)  # nosec B311 # statistical resampling, not security
    draws = []
    for _ in range(n):
        got = effect(
            [treat[rng.randrange(len(treat))] for _ in treat],
            [ctrl[rng.randrange(len(ctrl))] for _ in ctrl],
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


def measure(treat, ctrl, field):
    a = [r[field] for r in treat if r.get(field) is not None]
    b = [r[field] for r in ctrl if r.get(field) is not None]
    if len(a) < GATE or len(b) < GATE:
        return None
    point, ci = effect(a, b), boot_ci(a, b)
    return None if point is None or ci is None else (point, ci)


def cmd_report():
    rows, skipped = scan()
    print(render(rows, skipped))


def render(rows, skipped=0):
    text, version = directive()
    if installed_at() is None:
        return "Token Diet — not started yet. Open a new Claude Code session to begin."
    # A treatment session with no injection record means the hook did not run.
    broken = [r for r in rows if r["arm"] == "treatment" and not r.get("injected")]
    rows = [r for r in rows if not (r["arm"] == "treatment" and not r.get("injected"))]

    notes = []
    if skipped:
        notes.append(f"{skipped} session(s) predate the install and are excluded.")
    if broken:
        notes.append(f"{len(broken)} treatment session(s) excluded: the directive never reached the model.")
    tail = "\n\n" + "\n".join(notes) if notes else ""

    if not rows:
        return (
            "Token Diet — no sessions measured yet. Open a new Claude Code session; "
            "this one is counted as soon as it has a reply."
        ) + tail

    models = Counter(r["model"] for r in rows if r.get("model"))
    model = models.most_common(1)[0][0] if models else "unknown"
    rows = [r for r in rows if r.get("model") == model]
    treat = [r for r in rows if r["arm"] == "treatment"]
    ctrl = [r for r in rows if r["arm"] == "control"]
    out = []

    if len(treat) < GATE or len(ctrl) < GATE:
        out.append("Token Diet — not enough data yet\n")
        for label, group in (("treatment", treat), ("control", ctrl)):
            done = min(len(group), GATE)
            bar = "#" * (done * 10 // GATE) + "-" * (10 - done * 10 // GATE)
            out.append(f"  {label:<10} [{bar}] {len(group)}/{GATE} sessions")
        out.append(
            f"\nWe will not show you an estimate yet. With fewer than {GATE} sessions"
            "\nper arm, any number we printed would be noise."
            f"\n\nDirective in use (d:{version}):\n\n{text}"
        )
        return "\n".join(out) + tail

    n = min(len(treat), len(ctrl))
    tier = "preliminary" if n < 100 else "measured" if n < 300 else "well-powered"
    out.append(f"Token Diet — {tier} ({len(treat)} treatment / {len(ctrl)} control sessions, {model})")
    out.append("Negative numbers mean less spend. Ranges are 95% intervals.\n")

    results = {}
    for label, field in (
        ("Output per assistant turn", "out_median"),
        ("Turns per session", "turns"),
        ("API-equivalent cost per session", "cost_usd"),
    ):
        got = measure(treat, ctrl, field)
        results[field] = got
        if got is None:
            out.append(f"  {label:<33} not enough data")
            continue
        point, (lo, hi) = got
        out.append(f"  {label:<33} {say(point):<12} (range: {signed(lo)} to {signed(hi)})")

    primary, guard = results["out_median"], results["turns"]
    out.append("")
    if primary is None:
        out.append("No estimate for the primary metric yet.")
    elif primary[1][1] < 0:
        out.append("Output per turn is genuinely lower: the whole plausible range is below zero.")
        if primary[1][1] - primary[1][0] > 0.15:
            out.append("The range is wide, so trust the direction more than the exact size.")
        if guard and guard[1][0] > 0:
            out.append(
                "\nBut turns per session went up, so the per-turn saving may not"
                "\nreach your session total. Treat this as inconclusive overall."
            )
    elif primary[1][0] > 0:
        out.append(
            "On your sessions the directive INCREASED output per turn. It is not"
            "\nhelping you. Disable it from the /plugin menu."
        )
    else:
        out.append(
            "We can't tell whether this helped you. The range includes zero, which"
            "\nis consistent with no effect. Keep collecting data, or turn it off."
        )

    out.append(
        f"\nThe directive itself costs ~{len(text) // 4} tokens per treatment "
        "session,\nalready included above. Cost is API-equivalent; subscription "
        "plans do\nnot bill per token. Open sessions are included as they stand. "
        "Measured\non this machine only."
    )
    return "\n".join(out) + tail


def main():
    if (sys.argv[1] if len(sys.argv) > 1 else "report") == "hook":
        cmd_hook()
    else:
        cmd_report()


if __name__ == "__main__":
    main()
