"""Plan usage percent for the logged-in Claude account.

The first source is Anthropic's usage endpoint, called with Claude Code's own login. It is
undocumented, but it answers for every plan, Team included, in milliseconds.

The fallback is Claude Code's documented status line data. Claude Code sends `rate_limits`
only to a status line command, only in an interactive session after its first reply, and
only for Pro, Max and Ultra plans. This starts one in a pseudo-terminal, sends a tiny
prompt, and reads the field from the payload its status line receives.
"""

import json
import os
import pty
import select
import shlex
import signal

# only a fixed argv to the macOS security tool
import subprocess  # nosec B404
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

PROMPT = b"reply with just ok\r"
TIMEOUT_S = 60
SETTLE_S = 2
CACHE_TTL_S = 300
PROBE_ENV = "TOKEN_DIET_PROBE"
BAR_WIDTH = 10
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
USAGE_BETA = "oauth-2025-04-20"
KEYCHAIN_SERVICE = "Claude Code-credentials"
CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"
API_TIMEOUT_S = 10
WINDOWS = ("five_hour", "seven_day")


def access_token():
    """Claude Code's OAuth access token: the macOS Keychain first, then the credentials file."""
    raw = ""
    if sys.platform == "darwin":
        try:
            # fixed argv to the macOS security tool, no shell
            raw = subprocess.run(  # nosec B603 B607
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raw = ""
    if not raw and CREDENTIALS_FILE.exists():
        raw = CREDENTIALS_FILE.read_text(encoding="utf-8")
    try:
        return json.loads(raw)["claudeAiOauth"]["accessToken"] or None
    except (ValueError, KeyError, TypeError):
        return None


def _api_window(bucket):
    """One endpoint window in the status line shape. The reset time is rounded to the minute,
    because the endpoint reports it with microseconds that differ from call to call."""
    if not isinstance(bucket, dict) or bucket.get("utilization") is None:
        return None
    try:
        reset = datetime.fromisoformat(bucket["resets_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        reset = None
    return {"used_percentage": bucket["utilization"], "resets_at": round(reset / 60) * 60 if reset else None}


def fetch_api(token=access_token, opener=urllib.request.urlopen, timeout=API_TIMEOUT_S):
    """The plan windows from Anthropic's usage endpoint, or None when it cannot answer."""
    secret = token()
    if not secret:
        return None
    request = urllib.request.Request(
        USAGE_URL, headers={"Authorization": f"Bearer {secret}", "anthropic-beta": USAGE_BETA}
    )
    try:
        # a fixed https URL
        with opener(request, timeout=timeout) as response:  # nosec B310
            data = json.load(response)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    limits = {key: window for key in WINDOWS if (window := _api_window(data.get(key)))}
    return limits or None


def fetch_any():
    """The endpoint first, because it is fast and covers every plan; the status line probe after."""
    return fetch_api() or fetch()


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


def cached(path, fetcher=fetch_any, ttl=CACHE_TTL_S):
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
        return "  plan           unavailable (neither the usage endpoint nor claude reported limits)"
    parts = [
        _window(label, limits[key]) for key, label in (("five_hour", "5h"), ("seven_day", "7d")) if limits.get(key)
    ]
    parts = [p for p in parts if p]
    return "  plan           " + ("   ".join(parts) if parts else "unavailable (no windows reported)")
