"""Token Diet: cut Claude Code token spend, and measure whether it worked.

Whole sessions are the unit. Each session is coin-flipped from its id: a treated
session gets a conciseness directive injected on every prompt and is compacted on
resume once its context is large; a control session gets neither.

Sessions rather than turns, because compaction cannot be split. Once a session
compacts, every later turn in it sees the smaller context, so there is no way to
hold a compacted and an uncompacted turn side by side in one conversation.

Local only. Nothing leaves the machine.
"""

import glob
import hashlib
import json
import os
import random
import statistics
import sys
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import planusage

HOME = Path(__file__).resolve().parent
PROJECTS = Path.home() / ".claude" / "projects"


def _env_int(name, default):
    try:
        return max(1, int(os.environ[name]))
    except (KeyError, ValueError):
        return default


#: Default context size at or above which a resumed treated session is compacted.
COMPACT_AT = 200_000
COMPACT_AT_RANGE = (10_000, 1_000_000)
#: What a plugin package holds, relative to the plugin root.
PACKAGE_PATHS = (".claude-plugin", "commands", "hooks", "prompts", "tokendiet.py", "planusage.py", "README.md")
#: Fraction of new sessions assigned to the treated arm.
TREATED_SHARE = 0.6
USAGE_URL = "https://claude.ai/new#settings/usage"
#: Sessions with fewer prompts are left out of the table and the arm means. Every
#: Conductor restart leaves one-prompt sessions sitting at the ~69k base context,
#: which say nothing about either arm and drag both averages toward empty.
MIN_PROMPTS = _env_int("TOKEN_DIET_MIN_PROMPTS", 6)
#: Only these SessionStart sources may trigger a compaction. "compact" must never
#: appear here: SessionStart re-fires with that source after compacting, so
#: injecting there would compact forever.
COMPACT_SOURCES = ("resume", "fork")
#: "experiment" splits sessions into treated and control; "always" treats every session;
#: "off" makes the hooks do nothing.
MODES = ("experiment", "always", "off")
#: First line of the directive. Its presence in an attachment proves the
#: injection reached the model, which is how a treated session is verified rather
#: than assumed. Matching only attachments matters: a session that merely
#: discusses the directive carries the same text in ordinary output.
INJECTED_MARKER = "Keep this session token-efficient"
#: Handoff written before compaction and re-injected after it, capped to about 1.5k tokens.
HANDOFF_MAX_CHARS = 6000
HANDOFF_PROMPTS = 3
HANDOFF_FILES = 15
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def directive():
    text = (HOME / "prompts" / "directive.md").read_text(encoding="utf-8").strip()
    return text, hashlib.sha256(text.encode()).hexdigest()[:8]


def sid_hash(session_id):
    return hashlib.sha256(session_id.encode()).hexdigest()[:8]


def transcript_for(session_id):
    """The transcript file for a session, if it exists yet."""
    hits = glob.glob(str(PROJECTS / "*" / f"{session_id}.jsonl"))
    return hits[0] if hits else None


def assignments():
    """Every session assigned so far, as {sid_hash: {arm, offset}}."""
    path = state_dir() / "arms.jsonl"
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
    """Assign a session to the arm that currently has fewer sessions.

    Called only when a session submits a real prompt. Every Conductor restart
    opens a session that never prompts and never writes a transcript; assigning
    at session start let those phantoms consume the treated slots while every
    session doing real work landed in control, so compaction could never fire.

    A coin flip cannot balance three items, and only a handful of long-lived
    workspace sessions are ever resumed — those are the only ones compaction can
    act on. Hashing the id gave all three of them to control, so compaction could
    never fire. Balanced assignment is the right trade at this scale:
    randomization earns its keep over dozens of units, not three.

    Appended rather than rewritten so two sessions starting at once cannot lose
    each other's assignment.
    """
    key = sid_hash(session_id)
    known = assignments()
    if key in known:
        return known[key]["arm"]
    counts = Counter(v["arm"] for v in known.values())
    # Keep the treated share at TREATED_SHARE: treat the next session unless
    # doing so would push the treated fraction past the target.
    chosen = "treated" if counts["treated"] < TREATED_SHARE * (sum(counts.values()) + 1) else "control"
    # A session may be weeks old by the time it is assigned, so everything it
    # already spent must be excluded. Recording the transcript size here lets
    # the report count only what accrues from this point on.
    path = transcript_for(session_id)
    offset = os.path.getsize(path) if path else 0
    baseline = cost_at(path, offset) if path else None
    with open(state_dir() / "arms.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"sid": key, "arm": chosen, "offset": offset, "cost": baseline}) + "\n")
    return chosen


def arm_of(session_id):
    """The arm a session was assigned, or None if it never was.

    Read-only: reporting must never create an assignment, or a session that
    predates the experiment would be dealt into it retroactively.
    """
    got = assignments().get(sid_hash(session_id))
    return got["arm"] if got else None


def offset_of(session_id):
    """Where in the transcript this session's measurement starts."""
    got = assignments().get(sid_hash(session_id))
    return got["offset"] if got else 0


def cost_baseline(session_id):
    """Cumulative cost already spent when this session was assigned."""
    got = assignments().get(sid_hash(session_id))
    return (got or {}).get("cost")


def mode():
    """The current mode, from the state dir. Anything unrecognised reads as experiment."""
    path = state_dir() / "mode.txt"
    value = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    return value if value in MODES else "experiment"


def set_mode(value):
    if value not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    (state_dir() / "mode.txt").write_text(value + "\n", encoding="utf-8")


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
        raise ValueError(f"must be between {_fmt(low)} and {_fmt(high)}")
    return value


def packaged_compact_at():
    """The threshold baked into this install's defaults.json, as text, or None."""
    try:
        return str(json.loads((HOME / "defaults.json").read_text(encoding="utf-8"))["compact_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def compact_at():
    """The env var, then the saved setting, then the package default, then COMPACT_AT."""
    saved = state_dir() / "compact_at.txt"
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


def is_treated(session_id, assign=False):
    """Whether this session gets the treatment. Always mode records no arm, so the experiment data stays clean."""
    if mode() == "always":
        return True
    arm = assign_arm(session_id) if assign else arm_of(session_id)
    return arm == "treated"


def state_dir():
    base = os.environ.get("TOKEN_DIET_DIR") or Path.home() / ".claude" / "token-diet"
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def ts(value):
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


def context_size(transcript_path, window=3_000_000):
    """Current context size, from the newest assistant record's usage.

    Reads only the tail: transcripts reach hundreds of megabytes and a hook must
    not stall a session start to parse one.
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


def cost_at(transcript_path, upto=None, window=3_000_000):
    """Cumulative session cost recorded at or before byte ``upto``.

    cost-state carries a running total rather than a per-turn charge, so a cost
    since assignment is the difference between two of them. Reads a window
    ending at ``upto`` so a 60MB transcript costs nothing to check.
    """
    try:
        end = os.path.getsize(transcript_path) if upto is None else upto
        with open(transcript_path, "rb") as fh:
            fh.seek(max(0, end - window))
            chunk = fh.read(min(window, end)).decode("utf-8", "replace")
    except OSError:
        return None
    found = None
    for line in chunk.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") == "cost-state" and not rec.get("hasUnknownModelCost"):
            found = rec.get("totalCostUSD")
    return found


def log_session_start(event, context, compacted):
    """Append one line per SessionStart. Nothing else records a resume."""
    session_id = event.get("session_id") or ""
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # Hashed, matching the report, so two entries can be told apart without
        # the log carrying anything identifying.
        "sid": sid_hash(session_id),
        "source": event.get("source"),
        "arm": arm_of(session_id),
        "context": context,
        "compacted": compacted,
    }
    with open(state_dir() / "session_starts.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


#: Bumped when parse() adds a field, so cached rows are re-parsed.
ROW_VERSION = 5


def parse(transcript_path, session_id, offset=0):
    """Totals for one session, counting only from ``offset`` onward. Assistant records are deduplicated on message id:
    real transcripts repeat roughly 40% of them, which would inflate every count.
    """
    tot = {"inp": 0, "cre": 0, "rd": 0, "out": 0}
    models, cost, unknown, prompts, compactions, injected = Counter(), None, False, 0, 0, False
    priced = 0.0
    seen = set()
    with open(transcript_path, encoding="utf-8", errors="replace") as fh:
        if offset:
            fh.seek(offset)
            fh.readline()  # discard the partial line the offset landed inside
        for i, line in enumerate(fh):
            if i > 500_000:
                break
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            kind = rec.get("type")
            if kind == "cost-state":
                cost = rec.get("totalCostUSD")
                unknown = bool(rec.get("hasUnknownModelCost"))
            elif kind == "system" and rec.get("subtype") == "compact_boundary":
                compactions += 1
            elif kind == "attachment":
                if not injected and INJECTED_MARKER in json.dumps(rec):
                    injected = True
            elif kind == "user":
                content = (rec.get("message") or {}).get("content")
                if isinstance(content, str) or not any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in (content or [])
                ):
                    prompts += 1
            elif kind == "assistant" and not rec.get("isSidechain"):
                if rec.get("sessionId") not in (None, session_id):
                    continue
                msg = rec.get("message") or {}
                mid = msg.get("id")
                if mid in seen:
                    continue
                if mid:
                    seen.add(mid)
                usage = msg.get("usage") or {}
                u = usage.get
                call = 0.0 if msg.get("model") == SYNTHETIC else price_of(msg.get("model"), usage)
                priced = None if priced is None or call is None else priced + call
                tot["inp"] += u("input_tokens") or 0
                tot["cre"] += u("cache_creation_input_tokens") or 0
                tot["rd"] += u("cache_read_input_tokens") or 0
                tot["out"] += u("output_tokens") or 0
                if msg.get("model"):
                    models[msg["model"]] += 1
    if not any(tot.values()):
        return None
    return {
        "v": ROW_VERSION,
        "sid": sid_hash(session_id),
        "arm": arm_of(session_id),
        "injected": injected,
        "model": models.most_common(1)[0][0] if models else None,
        "prompts": prompts,
        "compactions": compactions,
        "cost_usd": None if unknown else cost,
        "priced_usd": priced,
        **tot,
    }


def scan():
    """Parse every session transcript started after install, with an mtime cache.

    projects/*/*.jsonl matches main-session transcripts only; subagent transcripts
    live a level deeper and are excluded by the glob.
    """
    if installed_at() is None:
        return []
    cache_path = state_dir() / "cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    rows, fresh = [], {}
    for path in sorted(PROJECTS.glob("*/*.jsonl")):
        try:
            stat = path.stat()
        except OSError:
            continue
        # Hashed so the cache never stores a path, which would leak project names.
        key = hashlib.sha256(str(path).encode()).hexdigest()[:16]
        stamp = [stat.st_size, int(stat.st_mtime), ROW_VERSION]
        hit = cache.get(key)
        if hit and hit.get("stamp") == stamp:
            fresh[key] = hit
            if hit.get("rec"):
                rows.append(hit["rec"])
            continue
        # Assignment is the gate, not the session's age. A long-lived session
        # assigned today is in the experiment; its offset already excludes
        # everything it spent beforehand, so when it first started is irrelevant.
        if not arm_of(path.stem):
            fresh[key] = {"stamp": stamp, "rec": None}
            continue
        try:
            rec = parse(path, path.stem, offset_of(path.stem))
            if rec:
                # cost-state is cumulative, so subtract what was already spent.
                base = cost_baseline(path.stem)
                rec["cost_usd"] = None if rec["cost_usd"] is None or base is None else rec["cost_usd"] - base
                # Live context, not a cumulative total: the figure the compaction
                # threshold is compared against. cache rd sums every call's reads.
                rec["ctx"] = context_size(str(path))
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
    path = state_dir() / "handoff"
    path.mkdir(exist_ok=True)
    return path / f"{sid_hash(session_id)}.md"


def cmd_hook():
    """Inject on treated sessions and compact large resumes. Always exits 0."""
    try:
        event = json.load(sys.stdin)
        session_id = event.get("session_id") or ""
        name = event.get("hook_event_name")
        if not session_id or os.environ.get(planusage.PROBE_ENV) or mode() == "off":
            return
        if name == "PreCompact":
            if is_treated(session_id) and event.get("transcript_path"):
                handoff_path(session_id).write_text(
                    handoff_text(event["transcript_path"], event.get("cwd")), encoding="utf-8"
                )
        elif name == "SessionStart":
            ensure_installed_at()
            saved = handoff_path(session_id)
            if event.get("source") == "compact" and saved.exists():
                text = saved.read_text(encoding="utf-8")
                saved.unlink()
                ctx = {"hookEventName": "SessionStart", "additionalContext": text}
                print(json.dumps({"hookSpecificOutput": ctx}))
            # Read-only: a session earns its arm by prompting, not by starting.
            # A resumed session already has one from its earlier prompts.
            treated = is_treated(session_id)
            context = context_size(event.get("transcript_path") or "")
            fire = treated and event.get("source") in COMPACT_SOURCES and (context or 0) >= compact_at()
            log_session_start(event, context, fire)
            if fire:
                print(
                    json.dumps(
                        {"hookSpecificOutput": {"hookEventName": "SessionStart", "initialUserMessage": "/compact"}}
                    )
                )
        elif name == "UserPromptSubmit":
            ensure_installed_at()
            parts = []
            if is_treated(session_id, assign=True):
                parts.append(directive()[0])
            nudge = compact_nudge(session_id, event.get("transcript_path") or "")
            if nudge:
                parts.append(
                    f"Token Diet: this session's context is {_fmt(nudge)} tokens, and every call re-reads all of"
                    f' it. Start your reply with one line telling the user: "Token Diet: context is {_fmt(nudge)} —'
                    f' running /compact now would cut cost." Keep the "Token Diet:" prefix so the user knows'
                    f" which plugin is recommending it. Then answer normally."
                )
            if not parts:
                return
            out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n\n".join(parts)}}
            if nudge:
                out["systemMessage"] = f"Token Diet: context is {_fmt(nudge)}. Run /compact to cut re-read cost."
            print(json.dumps(out))
    except Exception:  # nosec B110 # a measurement hook must never break the user's session
        pass


def per_prompt(row):
    """Token classes normalised by prompt, so sessions of different length compare."""
    n = max(row.get("prompts") or 0, 1)
    return {k: row[k] / n for k in ("inp", "cre", "rd", "out")}


def cmd_report():
    rows = scan()
    notes = {
        "always": "\n\nMode is always: every session is treated, and no new sessions join the experiment.",
        "off": "\n\nMode is off: the hooks do nothing, and no new sessions join the experiment.",
    }
    print(render(rows) + notes.get(mode(), ""))


def _fmt(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1000 else f"{n:.0f}"


NUMBER_WORDS = {n: w for n, w in enumerate("zero one two three four five six seven eight nine ten".split())}


#: Entrypoints Cowork runs Claude Code with: on the Mac before October 2026, then in the cloud.
COWORK_ENTRYPOINTS = ("local-agent", "remote_cowork")
#: Folders whose files Cowork offers the user for download, most preferred first.
COWORK_OUTPUTS = (Path("/mnt/user-data/outputs"), Path("/mnt/attach/outputs"))


def in_cowork():
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") in COWORK_ENTRYPOINTS


def cowork_outputs():
    return next((d for d in COWORK_OUTPUTS if d.is_dir()), Path.cwd())


def _start_hint():
    if in_cowork():
        n = NUMBER_WORDS.get(MIN_PROMPTS, str(MIN_PROMPTS))
        return f"Open a new Claude Cowork session or submit at least {n} prompts to an existing one."
    return "Open a new Claude Code session."


DAYS_PER_MONTH = 30


def _cost_per_prompt(rows):
    priced = [r["priced_usd"] / max(r.get("prompts") or 0, 1) for r in rows if r.get("priced_usd") is not None]
    return statistics.mean(priced) if priced else None


def _savings(t, c, prompts):
    """The monthly API-equivalent saving if every prompt in ``prompts``, across both arms
    and short sessions too, cost the treated rather than the control price."""
    days = max((datetime.now(timezone.utc) - installed_at()).total_seconds() / 86400, 1)
    rate = prompts / days
    return (
        f"  Savings per user: about ${(c - t) * rate * DAYS_PER_MONTH:,.0f}/month API-equivalent,"
        f"\n  if all {rate:.0f} prompts/day were treated at ${c - t:.2f} less each.\n"
    )


TABLE_ROWS = 14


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
    text, version = directive()
    if installed_at() is None:
        return "Token Diet — not started yet. Open a new Claude Code session to begin."
    all_prompts = sum(r.get("prompts") or 0 for r in rows)
    rows = [r for r in rows if (r.get("prompts") or 0) >= MIN_PROMPTS]
    if not rows:
        return "Token Diet — no sessions measured yet. " + _start_hint()

    arms = {a: [r for r in rows if r["arm"] == a] for a in ("treated", "control")}
    unit = {a: _cost_per_prompt(arms[a]) for a in arms}
    priced = unit["treated"] is not None and bool(unit["control"])
    out = [f"Token Diet — {len(rows)} session(s), directive d:{version}\n"]
    if priced:
        out.append(_savings(unit["treated"], unit["control"], all_prompts))
    out.append(
        f"  {'session':<9}{'arm':<9}{'prompts':>8}{'output':>9}{'cache rd':>10}{'cache cr':>10}"
        f"{'context':>9}{'comp':>6}{'cost':>9}"
    )
    shown = _sample(arms)
    for r in sorted(shown, key=lambda r: (r["arm"], -(r.get("prompts") or 0))):
        spent = r.get("priced_usd") or r.get("cost_usd")
        cost = f"${spent:.2f}" if spent else "-"
        flag = "" if r["arm"] == "control" or r.get("injected") else " !"
        out.append(
            f"  {r['sid']:<9}{r['arm']:<9}{r.get('prompts') or 0:>8}{_fmt(r['out']):>9}"
            f"{_fmt(r['rd']):>10}{_fmt(r['cre']):>10}{_fmt(r.get('ctx') or 0):>9}"
            f"{r.get('compactions') or 0:>6}{cost:>9}{flag}"
        )
    if len(shown) < len(rows):
        out.append(f"\n  Showing a sample of {len(shown)} of {len(rows)} sessions; the figures use all of them.")
    out.append(
        f"\n  cache rd sums reads over every call; context is the live window now."
        f"\n  Treated sessions compact on resume once context reaches {_fmt(compact_at())}."
    )
    if any(r["arm"] == "treated" and not r.get("injected") for r in rows):
        out.append("\n  ! treated session where the directive never reached the model")

    if all(arms.values()):
        out.append(f"\n  {'per prompt':<16}{'treated':>12}{'control':>12}{'diff':>9}")
        for key, label in (("out", "output"), ("rd", "cache read"), ("cre", "cache creation")):
            t = statistics.mean(per_prompt(r)[key] for r in arms["treated"])
            c = statistics.mean(per_prompt(r)[key] for r in arms["control"])
            d = f"{(t / c - 1) * 100:+.0f}%" if c else "-"
            out.append(f"  {label:<16}{_fmt(t):>12}{_fmt(c):>12}{d:>9}")
        if priced:
            t, c = unit["treated"], unit["control"]
            out.append(f"  {'cost':<16}{f'${t:.2f}':>12}{f'${c:.2f}':>12}{(t / c - 1) * 100:>+8.0f}%")
        out.append(
            f"\n  {len(arms['treated'])} treated vs {len(arms['control'])} control session(s)."
            " Few sessions means these\n  differences are mostly noise; they firm up as sessions accumulate."
        )
    else:
        missing = "control" if not arms["control"] else "treated"
        out.append(f"\n  No {missing} sessions yet, so there is nothing to compare against.")
    return "\n".join(out)


def tail_records(path, since, step=4_000_000):
    """Records from the end of a transcript back to just before ``since``.

    Reads a growing tail rather than the whole file: transcripts reach hundreds
    of megabytes and the window of interest is usually the last few.
    """
    size = os.path.getsize(path)
    n = step
    while True:
        start = max(0, size - n)
        with open(path, "rb") as fh:
            fh.seek(start)
            lines = fh.read().decode("utf-8", "replace").splitlines()
        if start:
            lines = lines[1:]  # first line is a fragment
        recs = []
        for line in lines:
            try:
                recs.append(json.loads(line))
            except ValueError:
                continue
        first = next((t for t in (ts(r.get("timestamp")) for r in recs) if t), None)
        if start == 0 or (first and first < since):
            return recs
        n *= 2


#: USD per million tokens: input, 5-minute cache write, 1-hour cache write,
#: cache read, output. From platform.claude.com/docs/en/about-claude/pricing,
#: Dec 2026. Matched by prefix, longest first; a "[1m]" suffix is ignored because
#: these models include the 1M window at standard pricing.
PRICES = {
    "claude-fable-5-2": (8, 10, 16, 0.20, 40),
    "claude-fable-5-1": (10, 12.5, 20, 0.25, 50),
    "claude-fable-5": (10, 12.5, 20, 1, 50),
    "claude-opus-5-5": (4, 5, 8, 0.20, 20),
    "claude-opus-5": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4": (5, 6.25, 10, 0.50, 25),
    "claude-opus-4-1": (15, 18.75, 30, 1.50, 75),
    "claude-opus-4-2": (15, 18.75, 30, 1.50, 75),  # Opus 4, dated claude-opus-4-2025…
    "claude-sonnet-5-5": (2, 2.5, 4, 0.10, 10),
    "claude-sonnet-5": (2, 2.5, 4, 0.20, 10),
    "claude-sonnet-4": (3, 3.75, 6, 0.30, 15),
    "claude-haiku-5-5": (0.10, 0.125, 0.20, 0.01, 0.50),
    "claude-haiku-4-5": (1, 1.25, 2, 0.10, 5),
}
#: Models billed at a higher rate when a call's prompt, cache reads and writes
#: included, exceeds the given size: (size, rates in PRICES order).
LONG_PROMPT_PRICES = {"claude-haiku-5-5": (100_000, (0.50, 0.625, 1, 0.05, 2.50))}
#: Claude Code's placeholder for messages it wrote itself, which no model billed.
SYNTHETIC = "<synthetic>"


def price_of(model, usage):
    """Dollar cost of one call, or None when the model is not in PRICES."""
    name = (model or "").split("[")[0]
    rate = next((PRICES[k] for k in sorted(PRICES, key=len, reverse=True) if name.startswith(k)), None)
    if rate is None:
        return None
    u = usage.get
    split = u("cache_creation") or {}
    w1h = split.get("ephemeral_1h_input_tokens") or 0
    w5m = (u("cache_creation_input_tokens") or 0) - w1h
    tokens = (u("input_tokens") or 0, w5m, w1h, u("cache_read_input_tokens") or 0, u("output_tokens") or 0)
    long = next((v for k, v in LONG_PROMPT_PRICES.items() if name.startswith(k)), None)
    if long and sum(tokens[:4]) > long[0]:
        rate = long[1]
    return sum(n * r for n, r in zip(tokens, rate)) / 1e6


#: Older models with a cheaper current equivalent at the same tier. Opus 5.5 reads
#: cache at $0.20/Mtok against $0.50 for Opus 5 and 4.x, and cache reads are most
#: of the bill in long sessions, so the switch alone roughly halves cost.
CHEAPER = {"claude-opus-5": "claude-opus-5-5", "claude-opus-4": "claude-opus-5-5"}


def cheaper_model(model):
    """The cheaper same-tier model to suggest, or None if already current."""
    name = (model or "").split("[")[0]
    if name.startswith("claude-opus-5-5"):
        return None
    return next((v for k, v in CHEAPER.items() if name.startswith(k)), None)


#: Live context at which any session, in either arm, is told to run /compact,
#: and how much further it must grow before being told again. Every call
#: re-reads the whole window, so a large context taxes each one.
NUDGE_AT = _env_int("TOKEN_DIET_NUDGE_AT", 400_000)
NUDGE_STEP = _env_int("TOKEN_DIET_NUDGE_STEP", 100_000)


def compact_nudge(session_id, transcript_path):
    """The context size to warn about, or None if no nudge is due.

    Fires once at NUDGE_AT, then again every NUDGE_STEP of further growth, so a
    large session is reminded without a line on every prompt. After a compaction
    the context drops below the last nudge, and the cycle starts over.
    """
    context = context_size(transcript_path)
    if not context or context < NUDGE_AT:
        return None
    path = state_dir() / "nudges.json"
    try:
        sent = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sent = {}
    key = sid_hash(session_id)
    last = sent.get(key)
    if last and last <= context < last + NUDGE_STEP:
        return None
    sent[key] = context
    path.write_text(json.dumps(sent), encoding="utf-8")
    return context


def window_usage(hours=5):
    """Tokens and priced cost per main session over the last ``hours``.

    Priced from each call's usage rather than from cost-state, which is a sparse
    checkpoint: a long session can go hours without writing one, so a window
    delta read from it comes out near zero.
    """
    cutoff = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - hours * 3600, timezone.utc)
    per = {}
    for path in PROJECTS.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < cutoff.timestamp():
                continue
            recs = tail_records(path, cutoff)
        except OSError:
            continue
        agg, models = Counter(), Counter()
        seen, unpriced = set(), False
        for rec in recs:
            if rec.get("type") != "assistant" or rec.get("isSidechain"):
                continue
            t = ts(rec.get("timestamp"))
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
            dollars = price_of(msg.get("model"), usage)
            if dollars is None:
                unpriced = True
            else:
                agg["usd"] += dollars
        if agg:
            per[path] = (agg, unpriced, models)
    return per


def current_session():
    """The transcript being written in this working directory right now."""
    key = "-" + os.getcwd().replace("/", "-").lstrip("-")
    found = sorted(PROJECTS.glob(f"{key}/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


def cmd_status():
    per = window_usage()
    lines = ["Token Diet status (last 5 hours)"]
    if os.environ.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"):
        # The host holds the login, so a second claude process has none and cannot report limits.
        lines.append(f"  plan           see {USAGE_URL}")
    elif os.environ.get("TOKEN_DIET_NO_PLAN") != "1":
        lines.append(planusage.describe(planusage.cached(state_dir() / "plan_usage.json")))
    path = current_session()
    if path:
        ctx = context_size(str(path)) or 0
        arm = arm_of(path.stem) or "unassigned"
        mine = per.get(path, (Counter(), False, Counter()))[0]
        lines.append(f"  this session   context {_fmt(ctx)}   arm {arm}   ${mine['usd']:.2f} in window")
        if arm == "treated":
            lines.append(f"                 compacts on resume at {_fmt(compact_at())}")
    tot = Counter()
    for agg, _, _ in per.values():
        tot.update(agg)
    partial = " (some models unpriced)" if any(u for _, u, _ in per.values()) else ""
    lines.append(
        f"  all sessions   {len(per)} active   output {_fmt(tot['out'])}   cache rd {_fmt(tot['rd'])}"
        f"   cache cr {_fmt(tot['cre'])}   ${tot['usd']:.2f}{partial}"
    )
    pricey = Counter()
    for _, _, models in per.values():
        for model, n in models.items():
            if cheaper_model(model):
                pricey[model.split("[")[0]] += n
    if pricey:
        names = ", ".join(sorted(pricey))
        lines.append(
            f"  ! {sum(pricey.values())} call(s) in the window ran {names}. claude-opus-5-5 is newer and reads"
            f"\n    cache at $0.20/Mtok vs $0.50, roughly half the cost: /model claude-opus-5-5"
        )
    lines.append("  Cost is API-equivalent at published rates.")
    print("\n".join(lines))


MODE_HELP = {
    "experiment": "experiment: new sessions are split between treated and control, and the report compares them.",
    "always": "always: every session gets the treatment. No new sessions join the experiment.",
    "off": "off: no directive, no compaction and no nudge. Run /token-diet:mode experiment to turn it back on.",
}


def cmd_mode(args):
    if args:
        try:
            set_mode(args[0])
        except ValueError as exc:
            sys.exit(f"Token Diet: {exc}")
    print(f"Token Diet mode is {MODE_HELP[mode()]}")


def build_package(dest, threshold):
    """Zip the plugin with the threshold baked into defaults.json."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in PACKAGE_PATHS:
            root = HOME / name
            files = [root] if root.is_file() else sorted(f for f in root.rglob("*") if f.is_file())
            for f in files:
                rel = f.relative_to(HOME)
                if "__pycache__" in rel.parts or f.name == ".DS_Store" or f.name.endswith(".test.ts"):
                    continue
                zf.write(f, rel.as_posix())
        zf.writestr("defaults.json", json.dumps({"compact_at": threshold}) + "\n")


def cmd_package(args):
    dest = Path(args[0] if args else "token-diet.plugin").resolve()
    threshold = compact_at()
    build_package(dest, threshold)
    print(f"Built {dest} with compaction at {_fmt(threshold)}. Install it in Cowork to replace the current plugin.")


def cmd_compact_at(args):
    if args:
        try:
            value = parse_tokens(args[0])
        except ValueError as exc:
            sys.exit(f"Token Diet: compaction threshold {exc}")
        (state_dir() / "compact_at.txt").write_text(f"{value}\n", encoding="utf-8")
    print(f"Token Diet compacts treated sessions on resume once context reaches {_fmt(compact_at())}.")
    if os.environ.get("TOKEN_DIET_COMPACT_AT"):
        print("TOKEN_DIET_COMPACT_AT is set and overrides the saved value.")
    if args and in_cowork() and packaged_compact_at() != str(compact_at()):
        # Cowork wipes saved state between sessions, so the setting must travel inside the plugin file.
        cmd_package([str(cowork_outputs() / "token-diet.plugin")])
        print("Until you install it, the new value applies to this session only.")


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "report"
    if which == "mode":
        cmd_mode(sys.argv[2:])
    elif which == "compact-at":
        cmd_compact_at(sys.argv[2:])
    elif which == "package":
        cmd_package(sys.argv[2:])
    elif which == "hook":
        cmd_hook()
    elif which == "status":
        cmd_status()
    elif which == "plan-json":
        # The endpoint only: the add-on calls this after every turn and cannot wait for a probe.
        print(json.dumps(planusage.cached(state_dir() / "plan_usage.json", fetcher=planusage.fetch_api)))
    else:
        cmd_report()


if __name__ == "__main__":
    main()
