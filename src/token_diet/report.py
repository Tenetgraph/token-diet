"""Experiment rows, per-arm comparisons, savings estimates and the report."""

import hashlib
import json
import random
import statistics
from datetime import datetime, timezone

from . import common, experiment, transcripts

#: Sessions with fewer prompts are left out of the table and the arm means. Every
#: Conductor restart leaves one-prompt sessions sitting at the ~69k base context,
#: which say nothing about either arm and drag both averages toward empty.
MIN_PROMPTS = common.env_int("TOKEN_DIET_MIN_PROMPTS", 6)
NUMBER_WORDS = dict(enumerate("zero one two three four five six seven eight nine ten".split()))
DAYS_PER_MONTH = 30
TABLE_ROWS = 14
MODE_NOTES = {
    "always": "\n\nMode is always: every session is treated, and no new sessions join the experiment.",
    "off": "\n\nMode is off: the hooks do nothing, and no new sessions join the experiment.",
}


def report_text():
    return render(scan()) + MODE_NOTES.get(experiment.mode(), "")


def scan():
    """Parse every assigned session transcript, with an mtime cache.

    projects/*/*.jsonl matches main-session transcripts only; subagent transcripts
    live a level deeper and are excluded by the glob.
    """
    if experiment.installed_at() is None:
        return []
    cache_path = common.state_dir() / "cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    rows, fresh = [], {}
    for path in sorted(common.PROJECTS.glob("*/*.jsonl")):
        try:
            stat = path.stat()
        except OSError:
            continue
        # Hashed so the cache never stores a path, which would leak project names.
        key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
        stamp = [stat.st_size, int(stat.st_mtime), transcripts.ROW_VERSION]
        hit = cache.get(key)
        if hit and hit.get("stamp") == stamp:
            fresh[key] = hit
            if hit.get("rec"):
                rows.append(hit["rec"])
            continue
        # Assignment is the gate, not the session's age. A long-lived session
        # assigned today is in the experiment; its offset already excludes
        # everything it spent beforehand, so when it first started is irrelevant.
        arm = experiment.arm_of(path.stem)
        if not arm:
            fresh[key] = {"stamp": stamp, "rec": None}
            continue
        try:
            rec = _row(path, arm)
        except OSError:
            continue
        fresh[key] = {"stamp": stamp, "rec": rec}
        if rec:
            rows.append(rec)
    try:
        cache_path.write_text(json.dumps(fresh), encoding="utf-8")
    except OSError:
        pass
    return rows


def _row(path, arm):
    rec = transcripts.parse(path, path.stem, experiment.offset_of(path.stem))
    if not rec:
        return None
    # cost-state is cumulative, so subtract what was already spent.
    base = experiment.cost_baseline(path.stem)
    cost = None if rec["cost_usd"] is None or base is None else rec["cost_usd"] - base
    # Live context, not a cumulative total: the figure the compaction
    # threshold is compared against. cache rd sums every call's reads.
    return {**rec, "arm": arm, "cost_usd": cost, "ctx": transcripts.context_size(str(path))}


def per_prompt(row):
    """Token classes normalised by prompt, so sessions of different length compare."""
    n = max(row.get("prompts") or 0, 1)
    return {k: row[k] / n for k in ("inp", "cre", "rd", "out")}


def _start_hint():
    if common.in_cowork():
        n = NUMBER_WORDS.get(MIN_PROMPTS, str(MIN_PROMPTS))
        return f"Open a new Claude Cowork session or submit at least {n} prompts to an existing one."
    return "Open a new Claude Code session."


def _cost_per_prompt(rows):
    priced = [r["priced_usd"] / max(r.get("prompts") or 0, 1) for r in rows if r.get("priced_usd") is not None]
    return statistics.mean(priced) if priced else None


def _savings(t, c, prompts):
    """The monthly API-equivalent saving if every prompt in ``prompts``, across both arms
    and short sessions too, cost the treated rather than the control price."""
    days = max((datetime.now(timezone.utc) - experiment.installed_at()).total_seconds() / 86400, 1)
    rate = prompts / days
    return (
        f"  Savings per user: about ${(c - t) * rate * DAYS_PER_MONTH:,.0f}/month API-equivalent,"
        f"\n  if all {rate:.0f} prompts/day were treated at ${c - t:.2f} less each.\n"
    )


def _sample(arms, n=TABLE_ROWS):
    """A stable sample of at most ``n`` sessions, each arm keeping its share."""
    total = sum(len(v) for v in arms.values())
    if total <= n:
        return [r for v in arms.values() for r in v]
    picked = []
    for group in arms.values():
        k = min(len(group), max(1, round(n * len(group) / total))) if group else 0
        ordered = sorted(group, key=lambda r: r["sid"])
        # Fixed seed so the table is stable between runs; not security-relevant.
        picked += random.Random(0).sample(ordered, k)  # nosec B311
    return picked[:n]


def render(rows):
    _, version = experiment.directive()
    if experiment.installed_at() is None:
        return "Token Diet — not started yet. Open a new Claude Code session to begin."
    all_prompts = sum(r.get("prompts") or 0 for r in rows)
    rows = [r for r in rows if (r.get("prompts") or 0) >= MIN_PROMPTS]
    if not rows:
        return "Token Diet — no sessions measured yet. " + _start_hint()
    arms = {a: [r for r in rows if r["arm"] == a] for a in ("treated", "control")}
    unit = {a: _cost_per_prompt(arms[a]) for a in arms}
    priced = unit["treated"] is not None and bool(unit["control"])
    reduce = experiment.reduce_output()
    label = f"directive d:{version}" if reduce else "reduce-output off"
    out = [f"Token Diet — {len(rows)} session(s), {label}\n"]
    if priced:
        out.append(_savings(unit["treated"], unit["control"], all_prompts))
    out += _session_table(arms, rows)
    out += _comparison(arms, unit) if all(arms.values()) else [_missing_arm(arms)]
    return "\n".join(out)


def _session_table(arms, rows):
    fmt = common.fmt
    reduce = experiment.reduce_output()
    out = [
        f"  {'session':<9}{'arm':<9}{'prompts':>8}{'output':>9}{'cache rd':>10}{'cache cr':>10}"
        f"{'context':>9}{'comp':>6}{'cost':>9}"
    ]
    shown = _sample(arms)
    for r in sorted(shown, key=lambda r: (r["arm"], -(r.get("prompts") or 0))):
        spent = r.get("priced_usd") or r.get("cost_usd")
        cost = f"${spent:.2f}" if spent else "-"
        flag = "" if not reduce or r["arm"] == "control" or r.get("injected") else " !"
        out.append(
            f"  {r['sid']:<9}{r['arm']:<9}{r.get('prompts') or 0:>8}{fmt(r['out']):>9}"
            f"{fmt(r['rd']):>10}{fmt(r['cre']):>10}{fmt(r.get('ctx') or 0):>9}"
            f"{r.get('compactions') or 0:>6}{cost:>9}{flag}"
        )
    if len(shown) < len(rows):
        out.append(f"\n  Showing a sample of {len(shown)} of {len(rows)} sessions; the figures use all of them.")
    out.append(
        f"\n  cache rd sums reads over every call; context is the live window now."
        f"\n  Treated sessions compact on resume once context reaches {fmt(experiment.compact_at())}."
    )
    if reduce and any(r["arm"] == "treated" and not r.get("injected") for r in rows):
        out.append("\n  ! treated session where the directive never reached the model")
    return out


def _comparison(arms, unit):
    fmt = common.fmt
    out = [f"\n  {'per prompt':<16}{'treated':>12}{'control':>12}{'diff':>9}"]
    for key, label in (("out", "output"), ("rd", "cache read"), ("cre", "cache creation")):
        t = statistics.mean(per_prompt(r)[key] for r in arms["treated"])
        c = statistics.mean(per_prompt(r)[key] for r in arms["control"])
        d = f"{(t / c - 1) * 100:+.0f}%" if c else "-"
        out.append(f"  {label:<16}{fmt(t):>12}{fmt(c):>12}{d:>9}")
    if unit["treated"] is not None and unit["control"]:
        t, c = unit["treated"], unit["control"]
        out.append(f"  {'cost':<16}{f'${t:.2f}':>12}{f'${c:.2f}':>12}{(t / c - 1) * 100:>+8.0f}%")
    out.append(
        f"\n  {len(arms['treated'])} treated vs {len(arms['control'])} control session(s)."
        " Few sessions means these\n  differences are mostly noise; they firm up as sessions accumulate."
    )
    return out


def _missing_arm(arms):
    missing = "control" if not arms["control"] else "treated"
    return f"\n  No {missing} sessions yet, so there is nothing to compare against."
