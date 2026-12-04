"""Transcript reads, token totals and call pricing."""

import glob
import json
import os
from collections import Counter

from . import common

#: First line of the directive. Its presence in an attachment proves the
#: injection reached the model, which is how a treated session is verified rather
#: than assumed. Matching only attachments matters: a session that merely
#: discusses the directive carries the same text in ordinary output.
INJECTED_MARKER = "Keep this session token-efficient"
#: Bumped when parse() adds a field, so cached rows are re-parsed.
ROW_VERSION = 5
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


def transcript_for(session_id):
    """The transcript file for a session, if it exists yet."""
    hits = glob.glob(str(common.PROJECTS / "*" / f"{session_id}.jsonl"))
    return hits[0] if hits else None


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
        "sid": common.sid_hash(session_id),
        "injected": injected,
        "model": models.most_common(1)[0][0] if models else None,
        "prompts": prompts,
        "compactions": compactions,
        "cost_usd": None if unknown else cost,
        "priced_usd": priced,
        **tot,
    }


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
        first = next((t for t in (common.ts(r.get("timestamp")) for r in recs) if t), None)
        if start == 0 or (first and first < since):
            return recs
        n *= 2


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
