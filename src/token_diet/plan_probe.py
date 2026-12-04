"""The status line probe: an interactive claude session in a pseudo-terminal.

Claude Code sends `rate_limits` only to a status line command, only in an interactive
session after its first reply, and only for Pro, Max and Ultra plans. This starts one,
sends a tiny prompt, and reads the field from the payload its status line receives.
"""

import json
import os
import pty
import select
import shlex
import signal
import tempfile
import time
from pathlib import Path

PROMPT = b"reply with just ok\r"
TIMEOUT_S = 60
SETTLE_S = 2
#: Set in the probe's own session, so the plugin's hooks leave it alone.
PROBE_ENV = "TOKEN_DIET_PROBE"


class ProbeError(Exception):
    """The probe ran but got no rate limits; the message says why."""


def fetch(claude="claude", timeout=TIMEOUT_S):
    """The `rate_limits` dict. Raises ProbeError when the session never reported one."""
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
            limits = _drive(fd, log, timeout)
        finally:
            _stop(pid, fd)
        if limits:
            return limits
        if not _payloads(log):
            raise ProbeError(f"status line probe got no output from {claude!r}")
        raise ProbeError("claude reported no rate limits (it does only when signed in to a Pro, Max or Ultra plan)")


def _payloads(log):
    out = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _drive(fd, log, timeout):
    """Keep the session's output drained, send the prompt once it settles, and return the limits."""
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
