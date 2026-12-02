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

#: Why each source failed on the last fetch, oldest first, so `status` can say what to fix
#: instead of a bare "unavailable".
REASONS = []
NOT_SIGNED_IN = "the claude CLI is not signed in; run `claude` in a terminal and sign in with /login"


def _fail(reason):
    REASONS.append(reason)
    return None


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
        except subprocess.TimeoutExpired:
            _fail("Keychain read timed out; macOS may be waiting for you to allow access")
        except (OSError, subprocess.SubprocessError):
            raw = ""
    if not raw and CREDENTIALS_FILE.exists():
        raw = CREDENTIALS_FILE.read_text(encoding="utf-8")
    if not raw:
        return _fail(NOT_SIGNED_IN)
    try:
        return json.loads(raw)["claudeAiOauth"]["accessToken"] or _fail(NOT_SIGNED_IN)
    except (ValueError, KeyError, TypeError):
        return _fail("the claude CLI has no claude.ai login (signed in with an API key?)")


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
        return _fail("usage endpoint skipped: no access token") if not REASONS else None
    request = urllib.request.Request(
        USAGE_URL, headers={"Authorization": f"Bearer {secret}", "anthropic-beta": USAGE_BETA}
    )
    try:
        # a fixed https URL
        with opener(request, timeout=timeout) as response:  # nosec B310
            data = json.load(response)
    except urllib.error.HTTPError as err:
        hint = " (login expired; run claude once to refresh it)" if err.code == 401 else ""
        return _fail(f"usage endpoint returned HTTP {err.code}{hint}")
    except (urllib.error.URLError, OSError) as err:
        return _fail(f"usage endpoint unreachable ({getattr(err, 'reason', err)})")
    except ValueError:
        return _fail("usage endpoint returned a body that is not JSON")
    if not isinstance(data, dict):
        return _fail("usage endpoint returned an unexpected body")
    limits = {key: window for key in WINDOWS if (window := _api_window(data.get(key)))}
    return limits or _fail("usage endpoint reported no usage figures")


def fetch_any():
    """The endpoint first, because it is fast and covers every plan; the status line probe after."""
    REASONS.clear()
    secret = access_token()
    if not secret and _surely_signed_out():
        # The probe runs the claude CLI, which reports rate limits only when signed in to a
        # claude.ai plan, and that login is the token just found missing. Skip its 60s wait.
        if os.environ.get("CLAUDE_CODE_DESKTOP_APP_VERSION"):
            _fail("the Claude desktop app signs its own sessions in, so plan usage needs that separate CLI login")
        return None
    return fetch_api(token=lambda: secret) or fetch()


def _surely_signed_out():
    """True only when the CLI can have no login that access_token missed: an env token, another
    config dir, or a Keychain read that timed out all leave the probe worth running."""
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("CLAUDE_CONFIG_DIR"):
        return False
    return NOT_SIGNED_IN in REASONS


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
            limits = _drive(fd, log, timeout)
        finally:
            _stop(pid, fd)
        if limits:
            return limits
        if not _payloads(log):
            return _fail(f"status line probe got no output from {claude!r}")
        return _fail("claude reported no rate limits (it does only when signed in to a Pro, Max or Ultra plan)")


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
        why = "; ".join(dict.fromkeys(REASONS)) or "neither the usage endpoint nor claude reported limits"
        return f"  plan           unavailable ({why})"
    parts = [
        _window(label, limits[key]) for key, label in (("five_hour", "5h"), ("seven_day", "7d")) if limits.get(key)
    ]
    parts = [p for p in parts if p]
    return "  plan           " + ("   ".join(parts) if parts else "unavailable (no windows reported)")
