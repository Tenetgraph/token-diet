"""Token Diet: nudge Claude Code to be concise, then measure whether it worked.

Every session is coin-flipped from its id: half get a conciseness directive
injected at SessionStart, half get nothing. Both are measured identically from
the transcript, so the baseline is your own untreated sessions.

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
GATE = 30  # sessions per arm before any number is shown
BOOT = 4000


def directive():
    text = (HOME / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def arm(session_id):
    digest = hashlib.sha256(session_id.encode()).hexdigest()
    return "treatment" if int(digest[:8], 16) % 2 else "control"


def store():
    base = os.environ.get("TOKEN_DIET_DIR") or Path.home() / ".claude" / "token-diet"
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path / "sessions.jsonl"


def parse(transcript_path, session_id):
    """Stream the transcript once. Returns a session record, or None if empty."""
    outs, models, cost, unknown = [], Counter(), None, False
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
        "v": 1,
        "sid": hashlib.sha256(session_id.encode()).hexdigest()[:16],
        "arm": arm(session_id),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": models.most_common(1)[0][0] if models else None,
        "turns": len(outs),
        "out_median": statistics.median(outs),
        "out_sum": sum(outs),
        "cost_usd": None if unknown else cost,
    }


def cmd_hook():
    """Dispatch SessionStart / SessionEnd. Must always exit 0 with clean stdout."""
    try:
        event = json.load(sys.stdin)
        session_id = event.get("session_id") or ""
        name = event.get("hook_event_name")
        if not session_id:
            return
        if name == "SessionStart":
            if arm(session_id) == "treatment":
                text, _ = directive()
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))
        elif name == "SessionEnd":
            record = parse(event.get("transcript_path") or "", session_id)
            if record:
                with open(store(), "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record) + "\n")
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
        got = effect([treat[rng.randrange(len(treat))] for _ in treat], [ctrl[rng.randrange(len(ctrl))] for _ in ctrl])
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


def load():
    path = store()
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return [r for r in rows if r.get("v") == 1 and r.get("arm")]


def cmd_report():
    print(render(load()))


def render(rows):
    text, version = directive()
    if not rows:
        return "Token Diet — no sessions recorded yet. Run a few sessions and check back."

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
        return "\n".join(out)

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
        "plans do\nnot bill per token. Measured on this machine only."
    )
    return "\n".join(out)


def main():
    if (sys.argv[1] if len(sys.argv) > 1 else "report") == "hook":
        cmd_hook()
    else:
        cmd_report()


if __name__ == "__main__":
    main()
