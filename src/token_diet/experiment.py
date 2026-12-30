"""Treatment assignment, cost baselines, the mode and saved settings."""

import hashlib
import json
import os
from collections import Counter
from datetime import datetime, timezone

from . import common, transcripts

#: Default context size at or above which a resumed treated session is compacted.
COMPACT_AT = 200_000
COMPACT_AT_RANGE = (10_000, 1_000_000)
#: Fraction of new sessions assigned to the treated arm.
TREATED_SHARE = 0.6
#: "experiment" splits sessions into treated and control; "always" treats every session;
#: "off" makes the hooks do nothing.
MODES = ("experiment", "always", "off")
#: Whether treated sessions get the conciseness directive. Off unless the user turns it on.
REDUCE_OUTPUT = False
SWITCH = {"on": True, "off": False}


def directive():
    text = (common.PLUGIN_ROOT / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def assignments():
    """Every session assigned so far, as {sid_hash: {arm, offset, cost}}."""
    path = common.state_dir() / "arms.jsonl"
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("sid") and rec.get("arm"):
            out[rec["sid"]] = {
                "arm": rec["arm"],
                "offset": rec.get("offset") or 0,
                "cost": rec.get("cost"),
            }
    return out


def assign_arm(session_id):
    """Assign a session to an arm, keeping the treated share at TREATED_SHARE.

    Called only when a session submits a real prompt. Every Conductor restart
    opens a session that never prompts and never writes a transcript; assigning
    at session start let those phantoms consume the treated slots while every
    session doing real work landed in control, so compaction could never fire.

    A coin flip cannot balance three items, and only a handful of long-lived
    workspace sessions are ever resumed — those are the only ones compaction can
    act on. Balanced assignment is the right trade at this scale:
    randomization earns its keep over dozens of units, not three.

    Appended rather than rewritten so two sessions starting at once cannot lose
    each other's assignment.
    """
    key = common.sid_hash(session_id)
    known = assignments()
    if key in known:
        return known[key]["arm"]
    counts = Counter(v["arm"] for v in known.values())
    # Treat the next session unless doing so would push the treated fraction past the target.
    chosen = "treated" if counts["treated"] < TREATED_SHARE * (sum(counts.values()) + 1) else "control"
    # A session may be weeks old by the time it is assigned, so everything it
    # already spent must be excluded. Recording the transcript size here lets
    # the report count only what accrues from this point on.
    path = transcripts.transcript_for(session_id)
    offset = os.path.getsize(path) if path else 0
    baseline = transcripts.cost_at(path, offset) if path else None
    with open(common.state_dir() / "arms.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"sid": key, "arm": chosen, "offset": offset, "cost": baseline}) + "\n")
    return chosen


def arm_of(session_id):
    """The arm a session was assigned, or None if it never was.

    Read-only: reporting must never create an assignment, or a session that
    predates the experiment would be dealt into it retroactively.
    """
    got = assignments().get(common.sid_hash(session_id))
    return got["arm"] if got else None


def offset_of(session_id):
    """Where in the transcript this session's measurement starts."""
    got = assignments().get(common.sid_hash(session_id))
    return got["offset"] if got else 0


def cost_baseline(session_id):
    """Cumulative cost already spent when this session was assigned."""
    got = assignments().get(common.sid_hash(session_id))
    return (got or {}).get("cost")


def is_treated(session_id, assign=False):
    """Whether this session gets the treatment. Always mode records no arm, so the experiment data stays clean."""
    if mode() == "always":
        return True
    arm = assign_arm(session_id) if assign else arm_of(session_id)
    return arm == "treated"


def mode():
    """The current mode, from the state dir. Anything unrecognised reads as experiment."""
    path = common.state_dir() / "mode.txt"
    value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    return value if value in MODES else "experiment"


def set_mode(value):
    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    (common.state_dir() / "mode.txt").write_text(value + "\n", encoding="utf-8")


def parse_tokens(text):
    """'150k', '0.5m' or '150,000' as a token count within COMPACT_AT_RANGE."""
    raw = text.strip().lower().replace(",", "").replace("_", "")
    scale = {"k": 1_000, "m": 1_000_000}.get(raw[-1:], 1)
    try:
        value = int(float(raw.rstrip("km")) * scale)
    except (ValueError, OverflowError):
        raise ValueError(f"not a token count: {text!r}") from None
    low, high = COMPACT_AT_RANGE
    if not low <= value <= high:
        raise ValueError(f"must be between {common.fmt(low)} and {common.fmt(high)}")
    return value


def packaged(key):
    """A setting baked into this install's defaults.json, or None."""
    try:
        return json.loads((common.PLUGIN_ROOT / "defaults.json").read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return None


def packaged_compact_at():
    """The threshold baked into this install's defaults.json, as text, or None."""
    value = packaged("compact_at")
    return None if value is None else str(value)


def reduce_output():
    """The saved setting, then the package default, then REDUCE_OUTPUT."""
    saved = common.state_dir() / "reduce_output.txt"
    value = SWITCH.get(saved.read_text(encoding="utf-8").strip()) if saved.exists() else None
    if value is None:
        value = packaged("reduce_output")
    return value if isinstance(value, bool) else REDUCE_OUTPUT


def save_reduce_output(value):
    if value not in SWITCH:
        raise ValueError("reduce-output must be on or off")
    (common.state_dir() / "reduce_output.txt").write_text(value + "\n", encoding="utf-8")


def compact_at():
    """The env var, then the saved setting, then the package default, then COMPACT_AT."""
    saved = common.state_dir() / "compact_at.txt"
    candidates = (
        os.environ.get("TOKEN_DIET_COMPACT_AT"),
        saved.read_text(encoding="utf-8") if saved.exists() else None,
        packaged_compact_at(),
    )
    for raw in filter(None, candidates):
        try:
            return parse_tokens(raw)
        except ValueError:
            continue
    return COMPACT_AT


def save_compact_at(value):
    (common.state_dir() / "compact_at.txt").write_text(f"{value}\n", encoding="utf-8")


def installed_at():
    path = common.state_dir() / "installed_at.txt"
    return common.ts(path.read_text(encoding="utf-8").strip()) if path.exists() else None


def ensure_installed_at():
    path = common.state_dir() / "installed_at.txt"
    if not path.exists():
        path.write_text(datetime.now(timezone.utc).isoformat(timespec="seconds"), encoding="utf-8")


#: Experiment data a reset moves aside. Settings (mode, compact-at, reduce-output) stay.
RESET_FILES = ("arms.jsonl", "session_starts.jsonl")


def reset():
    """Start the experiment over and return the folder the old data was moved to.

    Every session, old or new, is assigned afresh on its next prompt, with its
    offset at that point, so only spend after the reset is measured.
    """
    state = common.state_dir()
    now = datetime.now(timezone.utc)
    archive = state / "archive" / now.strftime("%Y%m%dT%H%M%S%fZ")
    archive.mkdir(parents=True)
    for name in RESET_FILES:
        if (state / name).exists():
            (state / name).rename(archive / name)
    # Derived from the assignments, so it would replay the old rows.
    (state / "cache.json").unlink(missing_ok=True)
    (state / "installed_at.txt").write_text(now.isoformat(timespec="seconds"), encoding="utf-8")
    return archive
