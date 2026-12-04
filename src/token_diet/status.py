"""The rolling usage window and the status lines."""

import os
from collections import Counter
from datetime import datetime, timezone

from . import common, experiment, plan_usage, transcripts

USAGE_PAGE = "https://claude.ai/new#settings/usage"
BAR_WIDTH = 10
#: Older models with a cheaper current equivalent at the same tier. Opus 5.5 reads
#: cache at $0.20/Mtok against $0.50 for Opus 5 and 4.x, and cache reads are most
#: of the bill in long sessions, so the switch alone roughly halves cost.
CHEAPER = {"claude-opus-5": "claude-opus-5-5", "claude-opus-4": "claude-opus-5-5"}


def status_text():
    fmt = common.fmt
    per = window_usage()
    lines = ["Token Diet status (last 5 hours)"]
    if os.environ.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"):
        # The host holds the login, so a second claude process has none and cannot report limits.
        lines.append(f"  plan           see {USAGE_PAGE}")
    elif os.environ.get("TOKEN_DIET_NO_PLAN") != "1":
        lines.append(describe(plan_usage.cached(common.state_dir() / "plan_usage.json")))
    path = current_session()
    if path:
        ctx = transcripts.context_size(str(path)) or 0
        arm = experiment.arm_of(path.stem) or "unassigned"
        mine = per.get(path, (Counter(), False, Counter()))[0]
        lines.append(f"  this session   context {fmt(ctx)}   arm {arm}   ${mine['usd']:.2f} in window")
        if arm == "treated":
            lines.append(f"                 compacts on resume at {fmt(experiment.compact_at())}")
    tot = Counter()
    for agg, _, _ in per.values():
        tot.update(agg)
    partial = " (some models unpriced)" if any(u for _, u, _ in per.values()) else ""
    lines.append(
        f"  all sessions   {len(per)} active   output {fmt(tot['out'])}   cache rd {fmt(tot['rd'])}"
        f"   cache cr {fmt(tot['cre'])}   ${tot['usd']:.2f}{partial}"
    )
    lines += _cheaper_hint(per)
    lines.append("  Cost is API-equivalent at published rates.")
    return "\n".join(lines)


def _cheaper_hint(per):
    pricey = Counter()
    for _, _, models in per.values():
        for model, n in models.items():
            if cheaper_model(model):
                pricey[model.split("[")[0]] += n
    if not pricey:
        return []
    names = ", ".join(sorted(pricey))
    return [
        f"  ! {sum(pricey.values())} call(s) in the window ran {names}. claude-opus-5-5 is newer and reads"
        f"\n    cache at $0.20/Mtok vs $0.50, roughly half the cost: /model claude-opus-5-5"
    ]


def cheaper_model(model):
    """The cheaper same-tier model to suggest, or None if already current."""
    name = (model or "").split("[")[0]
    if name.startswith("claude-opus-5-5"):
        return None
    return next((v for k, v in CHEAPER.items() if name.startswith(k)), None)


def window_usage(hours=5):
    """Tokens and priced cost per main session over the last ``hours``.

    Priced from each call's usage rather than from cost-state, which is a sparse
    checkpoint: a long session can go hours without writing one, so a window
    delta read from it comes out near zero.
    """
    cutoff = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - hours * 3600, timezone.utc)
    per = {}
    for path in common.PROJECTS.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff.timestamp():
                continue
            recs = transcripts.tail_records(path, cutoff)
        except OSError:
            continue
        got = _session_window(recs, cutoff)
        if got[0]:
            per[path] = got
    return per


def _session_window(recs, cutoff):
    agg, models = Counter(), Counter()
    seen, unpriced = set(), False
    for rec in recs:
        if rec.get("type") != "assistant" or rec.get("isSidechain"):
            continue
        t = common.ts(rec.get("timestamp"))
        if not t or t < cutoff:
            continue
        msg = rec.get("message") or {}
        mid = msg.get("id")
        if mid in seen:
            continue
        if mid:
            seen.add(mid)
        usage = msg.get("usage") or {}
        agg["out"] += usage.get("output_tokens") or 0
        agg["rd"] += usage.get("cache_read_input_tokens") or 0
        agg["cre"] += usage.get("cache_creation_input_tokens") or 0
        if msg.get("model"):
            models[msg["model"]] += 1
        dollars = transcripts.price_of(msg.get("model"), usage)
        if dollars is None:
            unpriced = True
        else:
            agg["usd"] += dollars
    return agg, unpriced, models


def current_session():
    """The transcript being written in this working directory right now."""
    key = "-" + os.getcwd().replace("/", "-").lstrip("-")
    found = sorted(common.PROJECTS.glob(f"{key}/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


def _bar(pct, width=BAR_WIDTH):
    filled = round(min(max(pct, 0), 100) / 100 * width)
    return "█" * filled + "░" * (width - filled)


def _window(name, w):
    pct = w.get("used_percentage")
    if pct is None:
        return None
    reset = w.get("resets_at")
    when = f" (resets {datetime.fromtimestamp(reset).strftime('%a %H:%M')})" if reset else ""
    return f"{name} {_bar(pct)} {pct:.0f}%{when}"


def describe(limits):
    """One status line for the plan windows."""
    if not limits:
        why = "; ".join(dict.fromkeys(plan_usage.REASONS)) or "neither the usage endpoint nor claude reported limits"
        return f"  plan           unavailable ({why})"
    parts = [
        _window(label, limits[key]) for key, label in (("five_hour", "5h"), ("seven_day", "7d")) if limits.get(key)
    ]
    parts = [p for p in parts if p]
    return "  plan           " + ("   ".join(parts) if parts else "unavailable (no windows reported)")
