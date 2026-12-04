import json
import sys
import time
import urllib.error

import pytest

from token_diet import plan_probe, plan_usage, status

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
    assert plan_probe.fetch(claude=fake_claude(tmp_path), timeout=20) == LIMITS


def test_fetch_raises_when_limits_never_arrive(tmp_path):
    with pytest.raises(plan_probe.ProbeError, match="no rate limits"):
        plan_probe.fetch(claude=fake_claude(tmp_path, reply=False), timeout=4)


def test_fetch_raises_when_claude_is_missing(tmp_path):
    with pytest.raises(plan_probe.ProbeError, match="no output"):
        plan_probe.fetch(claude=str(tmp_path / "nope"), timeout=3)


def test_fetch_probe_records_the_probe_failure(monkeypatch):
    def refuse():
        raise plan_probe.ProbeError("probe said no")

    monkeypatch.setattr(plan_probe, "fetch", refuse)
    plan_usage.REASONS.clear()
    assert plan_usage.fetch_probe() is None
    assert plan_usage.REASONS == ["probe said no"]


def test_cached_reuses_a_fresh_result_and_refetches_a_stale_one(tmp_path):
    path = tmp_path / "plan.json"
    calls = []

    def fetcher():
        calls.append(1)
        return LIMITS

    assert plan_usage.cached(path, fetcher) == LIMITS
    assert plan_usage.cached(path, fetcher) == LIMITS
    assert len(calls) == 1
    path.write_text(json.dumps({"at": time.time() - 1000, "limits": {}}), encoding="utf-8")
    assert plan_usage.cached(path, fetcher) == LIMITS
    assert len(calls) == 2


def test_cached_does_not_store_a_failed_fetch(tmp_path):
    path = tmp_path / "plan.json"
    assert plan_usage.cached(path, lambda: None) is None
    assert not path.exists()


def test_describe_shows_both_windows_and_the_reset_time():
    line = status.describe(LIMITS)
    assert "5h ██████░░░░ 62% (resets " in line
    assert "7d ███░░░░░░░ 33%" in line


def test_bar_fills_in_proportion_and_clamps():
    assert status._bar(0) == "░" * 10
    assert status._bar(100) == "█" * 10
    assert status._bar(150) == "█" * 10
    assert status._bar(-5) == "░" * 10


def test_describe_reports_unavailable_limits():
    assert "unavailable" in status.describe(None)
    assert "unavailable" in status.describe({"five_hour": {"used_percentage": None}})


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return self.body.encode()


ENDPOINT = {
    "five_hour": {"utilization": 28.0, "resets_at": "2026-11-17T21:20:00.941468+00:00"},
    "seven_day": {"utilization": 12.0, "resets_at": "2026-11-20T19:00:00.123+00:00"},
    "seven_day_opus": None,
}


def opener_for(body, seen=None):
    def opener(request, timeout):
        if seen is not None:
            seen.append(request)
        return FakeResponse(body)

    return opener


def test_fetch_api_maps_endpoint_windows_to_the_status_line_shape():
    seen = []
    limits = plan_usage.fetch_api(token=lambda: "tok", opener=opener_for(json.dumps(ENDPOINT), seen))
    reset = status.datetime.fromisoformat("2026-11-17T21:20:00+00:00").timestamp()
    assert limits["five_hour"] == {"used_percentage": 28.0, "resets_at": reset}
    assert limits["seven_day"]["used_percentage"] == 12.0
    assert "seven_day_opus" not in limits
    assert seen[0].full_url == plan_usage.USAGE_URL
    assert seen[0].get_header("Authorization") == "Bearer tok"


def test_fetch_api_rounds_reset_to_the_minute_so_the_window_id_is_stable():
    later = dict(ENDPOINT, five_hour={"utilization": 30.0, "resets_at": "2026-11-17T21:20:00.002+00:00"})
    a = plan_usage.fetch_api(token=lambda: "tok", opener=opener_for(json.dumps(ENDPOINT)))
    b = plan_usage.fetch_api(token=lambda: "tok", opener=opener_for(json.dumps(later)))
    assert a["five_hour"]["resets_at"] == b["five_hour"]["resets_at"]


def test_fetch_api_returns_none_without_a_token():
    def never(*args, **kwargs):
        raise AssertionError("no request without a token")

    assert plan_usage.fetch_api(token=lambda: None, opener=never) is None


def test_fetch_api_returns_none_when_the_request_fails():
    def failing(request, timeout):
        raise plan_usage.urllib.error.URLError("offline")

    assert plan_usage.fetch_api(token=lambda: "tok", opener=failing) is None


def test_fetch_api_returns_none_when_no_window_has_a_figure():
    body = json.dumps({"five_hour": None, "seven_day": {"utilization": None}})
    assert plan_usage.fetch_api(token=lambda: "tok", opener=opener_for(body)) is None


def test_access_token_reads_the_credentials_file(tmp_path, monkeypatch):
    creds = tmp_path / ".credentials.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "from-file"}}), encoding="utf-8")
    monkeypatch.setattr(plan_usage.sys, "platform", "linux")
    monkeypatch.setattr(plan_usage, "CREDENTIALS_FILE", creds)
    assert plan_usage.access_token() == "from-file"


def test_access_token_is_none_without_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(plan_usage.sys, "platform", "linux")
    monkeypatch.setattr(plan_usage, "CREDENTIALS_FILE", tmp_path / "missing.json")
    assert plan_usage.access_token() is None


def test_fetch_any_prefers_the_endpoint_and_falls_back_to_the_probe(monkeypatch):
    monkeypatch.setattr(plan_usage, "access_token", lambda: "tok")
    monkeypatch.setattr(plan_usage, "fetch_api", lambda token: {"five_hour": {"used_percentage": 1}})
    monkeypatch.setattr(plan_usage, "fetch_probe", lambda: LIMITS)
    assert plan_usage.fetch_any() == {"five_hour": {"used_percentage": 1}}
    monkeypatch.setattr(plan_usage, "fetch_api", lambda token: None)
    assert plan_usage.fetch_any() == LIMITS


def test_fetch_any_skips_the_probe_without_a_login(monkeypatch):
    def never():
        raise AssertionError("probe ran without a login")

    monkeypatch.setattr(plan_usage, "access_token", lambda: plan_usage._fail(plan_usage.NOT_SIGNED_IN))
    monkeypatch.setattr(plan_usage, "fetch_probe", never)
    monkeypatch.setenv("CLAUDE_CODE_DESKTOP_APP_VERSION", "1.0")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert plan_usage.fetch_any() is None
    line = status.describe(None)
    assert "/login" in line and "desktop app" in line


def test_fetch_any_runs_the_probe_when_a_login_may_exist_elsewhere(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(plan_usage, "fetch_probe", lambda: LIMITS)
    monkeypatch.setattr(plan_usage, "access_token", lambda: plan_usage._fail("Keychain read timed out"))
    assert plan_usage.fetch_any() == LIMITS
    monkeypatch.setattr(plan_usage, "access_token", lambda: plan_usage._fail(plan_usage.NOT_SIGNED_IN))
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(var, "x")
        assert plan_usage.fetch_any() == LIMITS
        monkeypatch.delenv(var)


def test_access_token_explains_an_empty_login(tmp_path, monkeypatch):
    plan_usage.REASONS.clear()
    path = tmp_path / "creds.json"
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": ""}}))
    monkeypatch.setattr(plan_usage.sys, "platform", "linux")
    monkeypatch.setattr(plan_usage, "CREDENTIALS_FILE", path)
    assert plan_usage.access_token() is None
    assert plan_usage.REASONS == [plan_usage.NOT_SIGNED_IN]


def test_fetch_api_names_the_http_status():
    def unauthorized(request, timeout):
        raise urllib.error.HTTPError(plan_usage.USAGE_URL, 401, "Unauthorized", {}, None)

    plan_usage.REASONS.clear()
    assert plan_usage.fetch_api(token=lambda: "tok", opener=unauthorized) is None
    assert "HTTP 401" in status.describe(None)


def test_describe_falls_back_to_the_generic_reason():
    plan_usage.REASONS.clear()
    assert "neither the usage endpoint nor claude" in status.describe(None)
