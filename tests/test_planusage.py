import json
import sys
import time

import planusage as pu

LIMITS = {"five_hour": {"used_percentage": 62, "resets_at": 1794344400}, "seven_day": {"used_percentage": 33}}

FAKE = """#!{py}
import json, subprocess, sys
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
import os
assert os.environ["TOKEN_DIET_PROBE"] == "1"
cmd = settings["statusLine"]["command"]
def tell(payload):
    subprocess.run(cmd, shell=True, input=json.dumps(payload).encode(), check=True)
tell({{"rate_limits": None}})
line = sys.stdin.readline()
if {reply} and "ok" in line:
    tell({{"rate_limits": {limits}}})
sys.stdin.read()
"""


def fake_claude(tmp_path, reply=True):
    path = tmp_path / "claude"
    path.write_text(FAKE.format(py=sys.executable, reply=reply, limits=json.dumps(LIMITS)), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def test_fetch_reads_rate_limits_after_the_first_reply(tmp_path):
    assert pu.fetch(claude=fake_claude(tmp_path), timeout=20) == LIMITS


def test_fetch_returns_none_when_limits_never_arrive(tmp_path):
    assert pu.fetch(claude=fake_claude(tmp_path, reply=False), timeout=4) is None


def test_fetch_returns_none_when_claude_is_missing(tmp_path):
    assert pu.fetch(claude=str(tmp_path / "nope"), timeout=3) is None


def test_cached_reuses_a_fresh_result_and_refetches_a_stale_one(tmp_path):
    path = tmp_path / "plan.json"
    calls = []

    def fetcher():
        calls.append(1)
        return LIMITS

    assert pu.cached(path, fetcher) == LIMITS
    assert pu.cached(path, fetcher) == LIMITS
    assert len(calls) == 1
    path.write_text(json.dumps({"at": time.time() - 1000, "limits": {}}), encoding="utf-8")
    assert pu.cached(path, fetcher) == LIMITS
    assert len(calls) == 2


def test_cached_does_not_store_a_failed_fetch(tmp_path):
    path = tmp_path / "plan.json"
    assert pu.cached(path, lambda: None) is None
    assert not path.exists()


def test_describe_shows_both_windows_and_the_reset_time():
    line = pu.describe(LIMITS)
    assert "5h ██████░░░░ 62% (resets " in line
    assert "7d ███░░░░░░░ 33%" in line


def test_bar_fills_in_proportion_and_clamps():
    assert pu._bar(0) == "░" * 10
    assert pu._bar(100) == "█" * 10
    assert pu._bar(150) == "█" * 10
    assert pu._bar(-5) == "░" * 10


def test_describe_reports_unavailable_limits():
    assert "unavailable" in pu.describe(None)
    assert "unavailable" in pu.describe({"five_hour": {"used_percentage": None}})
