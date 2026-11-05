import io
import json
from datetime import datetime, timedelta, timezone

import pytest

import tokendiet as td


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_DIET_DIR", str(tmp_path / "store"))
    monkeypatch.setattr(td, "PROJECTS", tmp_path / "projects")
    (tmp_path / "projects").mkdir()


def install(hours_ago=1):
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    (td.state_dir() / "installed_at.txt").write_text(when.isoformat(timespec="seconds"), encoding="utf-8")
    return when


def pick(want):
    return next(s for s in (f"s{i}" for i in range(200)) if td.arm(s) == want)


def rows(arm, n, out_median, turns=20, cost=1.0, model="m1"):
    return [
        {
            "v": 2,
            "sid": f"{arm}{i}",
            "arm": arm,
            "injected": arm == "treatment",
            "model": model,
            "turns": turns + (i % 5),
            "out_median": out_median + (i % 5),
            "out_sum": 100,
            "cost_usd": cost,
        }
        for i in range(n)
    ]


def transcript(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines), encoding="utf-8")
    return str(path)


def assistant(out, sid="abc", mid="m1", sidechain=False, model="m1"):
    return {
        "type": "assistant",
        "sessionId": sid,
        "isSidechain": sidechain,
        "message": {"id": mid, "model": model, "usage": {"output_tokens": out}},
    }


def session_file(tmp_path, sid, lines, when=None):
    first = {
        "type": "queue-operation",
        "sessionId": sid,
        "timestamp": (when or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"),
    }
    return transcript(tmp_path / "projects" / "proj" / f"{sid}.jsonl", [first, *lines])


# --- arm assignment ---


def test_arm_is_deterministic():
    assert td.arm("abc") == td.arm("abc")


def test_arm_splits_roughly_evenly():
    n = sum(td.arm(f"session-{i}") == "treatment" for i in range(10_000))
    assert 4700 < n < 5300


# --- transcript parsing ---


def test_parse_collects_median_turns_and_cost(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            assistant(10, mid="a"),
            assistant(30, mid="b"),
            assistant(200, mid="c"),
            {"type": "cost-state", "totalCostUSD": 0.5, "hasUnknownModelCost": False},
            {"type": "cost-state", "totalCostUSD": 1.25, "hasUnknownModelCost": False},
        ],
    )
    rec = td.parse(p, "abc")
    assert (rec["turns"], rec["out_median"], rec["out_sum"]) == (3, 30, 240)
    assert rec["cost_usd"] == 1.25  # last cost-state wins
    assert rec["model"] == "m1"


def test_parse_tolerates_malformed_and_partial_lines(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), "{not json", '{"partial"'])
    assert td.parse(p, "abc")["turns"] == 1


def test_parse_excludes_sidechain_and_dedupes_retries(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            assistant(10, mid="a"),
            assistant(10, mid="a"),
            assistant(999, mid="x", sidechain=True),
        ],
    )
    assert td.parse(p, "abc")["turns"] == 1


def test_parse_ignores_other_sessions_in_a_resumed_transcript(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, sid="other", mid="a"), assistant(20, sid="abc", mid="b")])
    rec = td.parse(p, "abc")
    assert (rec["turns"], rec["out_median"]) == (1, 20)


def test_parse_returns_none_when_no_assistant_turns(tmp_path):
    assert td.parse(transcript(tmp_path / "t.jsonl", [{"type": "user"}]), "abc") is None


def test_parse_drops_cost_when_model_cost_unknown(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            assistant(10, mid="a"),
            {"type": "cost-state", "totalCostUSD": 9.0, "hasUnknownModelCost": True},
        ],
    )
    assert td.parse(p, "abc")["cost_usd"] is None


def test_parse_detects_the_injected_directive_in_an_attachment(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {"type": "attachment", "content": td.INJECTED_MARKER + " ..."},
            assistant(10, mid="a"),
        ],
    )
    assert td.parse(p, "abc")["injected"] is True


def test_parse_ignores_the_directive_quoted_in_ordinary_output(tmp_path):
    # A session that merely discusses the directive must not look treated.
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {
                "type": "assistant",
                "sessionId": "abc",
                "message": {
                    "id": "a",
                    "model": "m1",
                    "usage": {"output_tokens": 10},
                    "content": f"the directive says {td.INJECTED_MARKER}",
                },
            },
        ],
    )
    assert td.parse(p, "abc")["injected"] is False


# --- scanning live transcripts ---


def test_started_at_reads_only_the_first_record(tmp_path):
    sid = "sess"
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    session_file(tmp_path, sid, [assistant(10, sid=sid, mid="a")], when=when)
    assert td.started_at(tmp_path / "projects" / "proj" / f"{sid}.jsonl") == when


def test_started_at_scans_past_untimestamped_opening_records(tmp_path):
    # Real transcripts can open with last-prompt / ai-title rows that carry no
    # timestamp at all, so line one is not a reliable source.
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {"type": "last-prompt"},
            {"type": "ai-title"},
            {"type": "assistant", "timestamp": when.isoformat().replace("+00:00", "Z")},
        ],
    )
    assert td.started_at(p) == when


def test_scan_excludes_a_session_of_unknown_age(tmp_path):
    # Fail closed: no timestamp anywhere means we cannot prove it is post-install.
    install()
    sid = pick("treatment")
    transcript(
        tmp_path / "projects" / "proj" / f"{sid}.jsonl", [{"type": "last-prompt"}, assistant(10, sid=sid, mid="a")]
    )
    assert td.scan() == ([], 1)


def test_scan_returns_nothing_before_install(tmp_path):
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    assert td.scan() == ([], 0)


def test_scan_measures_an_open_session(tmp_path):
    install()
    sid = pick("treatment")
    session_file(
        tmp_path, sid, [{"type": "attachment", "content": td.INJECTED_MARKER}, assistant(10, sid=sid, mid="a")]
    )
    found, skipped = td.scan()
    assert skipped == 0
    assert found[0]["arm"] == "treatment" and found[0]["injected"] is True


def test_scan_excludes_sessions_that_predate_the_install(tmp_path):
    install(hours_ago=1)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    session_file(tmp_path, "older", [assistant(10, sid="older", mid="a")], when=old)
    rows_, skipped = td.scan()
    assert (rows_, skipped) == ([], 1)


def test_scan_caches_unchanged_files(tmp_path, monkeypatch):
    install()
    sid = pick("control")
    session_file(tmp_path, sid, [assistant(10, sid=sid, mid="a")])
    assert len(td.scan()[0]) == 1
    monkeypatch.setattr(td, "parse", lambda *a, **k: pytest.fail("re-parsed a cached file"))
    assert len(td.scan()[0]) == 1


def test_scan_skips_subagent_transcripts(tmp_path):
    install()
    sid = pick("control")
    session_file(tmp_path, sid, [assistant(10, sid=sid, mid="a")])
    transcript(tmp_path / "projects" / "proj" / sid / "subagents" / "agent-1.jsonl", [assistant(999, sid=sid, mid="z")])
    assert len(td.scan()[0]) == 1


# --- hook ---


def run_hook(monkeypatch, capsys, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    td.cmd_hook()
    return capsys.readouterr().out


def test_session_start_injects_only_for_treatment(monkeypatch, capsys):
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": pick("treatment")})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.INJECTED_MARKER)


def test_session_start_is_silent_for_control(monkeypatch, capsys):
    assert run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": pick("control")}) == ""


def test_session_start_records_the_install_time_once(monkeypatch, capsys):
    run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "a"})
    first = installed = td.installed_at()
    assert installed is not None
    run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "b"})
    assert td.installed_at() == first  # not bumped on later sessions


def test_hook_never_raises_or_prints_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json at all"))
    td.cmd_hook()
    assert capsys.readouterr().out == ""


# --- statistics ---


def test_effect_is_relative_median_difference():
    assert td.effect([50], [100]) == pytest.approx(-0.5)


def test_effect_guards_zero_baseline():
    assert td.effect([50], [0]) is None


def test_boot_ci_brackets_the_point_estimate_and_excludes_zero():
    treat = [100 + i % 5 for i in range(40)]
    ctrl = [200 + i % 5 for i in range(40)]
    lo, hi = td.boot_ci(treat, ctrl)
    assert lo <= td.effect(treat, ctrl) <= hi
    assert hi < 0


def test_boot_ci_spans_zero_when_arms_match():
    same = [100 + i % 5 for i in range(40)]
    lo, hi = td.boot_ci(same, list(same))
    assert lo <= 0 <= hi


# --- report ---


def test_report_says_so_before_the_first_session():
    assert "not started yet" in td.render([])


def test_report_handles_an_install_with_no_measured_sessions():
    install()
    assert "no sessions measured yet" in td.render([])


def test_report_mentions_excluded_pre_install_sessions():
    install()
    assert "predate the install" in td.render([], skipped=4)


def test_report_withholds_numbers_before_the_gate():
    install()
    out = td.render(rows("treatment", 5, 100) + rows("control", 5, 200))
    assert "not enough data yet" in out
    assert "would be noise" in out
    assert td.INJECTED_MARKER in out  # shows the directive while waiting
    assert "50%" not in out


def test_report_shows_a_real_reduction():
    install()
    out = td.render(rows("treatment", 40, 100) + rows("control", 40, 200))
    assert "genuinely lower" in out
    assert "Output per assistant turn" in out


def test_report_calls_a_null_result_inconclusive():
    install()
    assert "can't tell whether this helped" in td.render(rows("treatment", 40, 200) + rows("control", 40, 200))


def test_report_admits_when_it_made_things_worse():
    install()
    out = td.render(rows("treatment", 40, 400) + rows("control", 40, 200))
    assert "INCREASED" in out
    assert "/plugin" in out  # tells the user how to disable it


def test_report_downgrades_a_per_turn_win_when_turns_rise():
    install()
    out = td.render(rows("treatment", 40, 100, turns=60) + rows("control", 40, 200, turns=20))
    assert "inconclusive overall" in out


def test_report_excludes_treatment_sessions_the_directive_never_reached():
    install()
    broken = rows("treatment", 3, 100)
    for r in broken:
        r["injected"] = False
    out = td.render(rows("treatment", 40, 100) + rows("control", 40, 200) + broken)
    assert "3 treatment session(s) excluded" in out


def test_report_warns_about_uninjected_sessions_before_the_gate_too():
    install()
    broken = rows("treatment", 2, 100)
    for r in broken:
        r["injected"] = False
    out = td.render(broken + rows("control", 1, 200))
    assert "2 treatment session(s) excluded" in out


def test_report_labels_cost_as_api_equivalent():
    install()
    out = td.render(rows("treatment", 40, 100) + rows("control", 40, 200))
    assert "API-equivalent" in out
    assert "do\nnot bill per token" in out
