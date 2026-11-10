"""Plan usage percent, read from the status line data of a short interactive claude session.

Claude Code sends `rate_limits` only to a status line command, and only in an interactive
session after its first reply. This starts one in a pseudo-terminal, sends a tiny prompt,
and reads the field from the payload its status line receives.
"""

import json
import os
import pty
import select
import shlex
import signal
import tempfile
import time
from datetime import datetime
from pathlib import Path

PROMPT = b"reply with just ok\r"
TIMEOUT_S = 60
SETTLE_S = 2
CACHE_TTL_S = 300
PROBE_ENV = "TOKEN_DIET_PROBE"
BAR_WIDTH = 10


def fetch(claude="claude", timeout=TIMEOUT_S):
    """The `rate_limits` dict, or None when the session never reported one."""
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "payloads.jsonl"
        log.touch()
        cmd = f"cat >> {shlex.quote(str(log))}; echo >> {shlex.quote(str(log))}"
        settings = json.dumps({"statusLine": {"type": "command", "command": cmd}})
        pid, fd = pty.fork()
        if pid == 0:
            os.environ[PROBE_ENV] = "1"
            try:
                # fixed argv to the claude binary, no shell involved
                os.execvp(claude, [claude, "--model", "haiku", "--settings", settings])  # nosec B606
            finally:
                os._exit(127)
        try:
            return _drive(fd, log, timeout)
        finally:
            _stop(pid, fd)


def _payloads(log):
    out = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _drive(fd, log, timeout):
    deadline = time.monotonic() + timeout
    ready_at = None
    sent = False
    while time.monotonic() < deadline:
        if select.select([fd], [], [], 0.5)[0]:
            try:
                os.read(fd, 65536)
            except OSError:
                return None
        payloads = _payloads(log)
        limits = next((p["rate_limits"] for p in reversed(payloads) if p.get("rate_limits")), None)
        if limits:
            return limits
        if payloads and ready_at is None:
            ready_at = time.monotonic() + SETTLE_S
        if not sent and ready_at is not None and time.monotonic() >= ready_at:
            os.write(fd, PROMPT)
            sent = True
    return None


def _stop(pid, fd):
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except (ProcessLookupError, ChildProcessError):
        pass
    os.close(fd)


def cached(path, fetcher=fetch, ttl=CACHE_TTL_S):
    """Fetch through a small cache file, so repeated status calls stay fast."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if time.time() - data["at"] < ttl:
            return data["limits"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    limits = fetcher()
    if limits:
        path.write_text(json.dumps({"at": time.time(), "limits": limits}), encoding="utf-8")
    return limits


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
        return "  plan           unavailable (claude did not report its limits)"
    parts = [
        _window(label, limits[key]) for key, label in (("five_hour", "5h"), ("seven_day", "7d")) if limits.get(key)
    ]
    parts = [p for p in parts if p]
    return "  plan           " + ("   ".join(parts) if parts else "unavailable (no windows reported)")
