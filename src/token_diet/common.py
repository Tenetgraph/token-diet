"""Paths, state and formatting shared by every module."""

import hashlib
import os
from datetime import datetime
from pathlib import Path

#: The plugin root: tokendiet.py, prompts/ and a packaged defaults.json live here.
PLUGIN_ROOT = Path(__file__).resolve().parents[2]
PROJECTS = Path.home() / ".claude" / "projects"
#: Entrypoints Cowork runs Claude Code with: on the Mac before October 2026, then in the cloud.
COWORK_ENTRYPOINTS = ("local-agent", "remote_cowork")


def env_int(name, default):
    try:
        return max(1, int(os.environ[name]))
    except (KeyError, ValueError):
        return default


def state_dir():
    base = os.environ.get("TOKEN_DIET_DIR") or Path.home() / ".claude" / "token-diet"
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def sid_hash(session_id):
    return hashlib.sha256(session_id.encode()).hexdigest()[:8]


def ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1000 else f"{n:.0f}"


def in_cowork():
    return os.environ.get("CLAUDE_CODE_ENTRYPOINT") in COWORK_ENTRYPOINTS
