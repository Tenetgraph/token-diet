import io
import json
import random
import statistics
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


def session(inj_val, ctl_val, n=td.SPREAD_MIN_TURNS, model="m1", cost=1.0):
    return {"v": 3, "sid": "x", "model": model, "inj": [inj_val] * n, "ctl": [ctl_val] * n, "cost_usd": cost}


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


def injection():
    return {"type": "attachment", "content": td.INJECTED_MARKER + " ..."}


def counter():
    return {"type": "attachment", "content": td.CONTROL_MARKER + " ..."}


def session_file(tmp_path, sid, lines, when=None):
    first = {
        "type": "queue-operation",
        "sessionId": sid,
        "timestamp": (when or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"),
    }
    return transcript(tmp_path / "projects" / "proj" / f"{sid}.jsonl", [first, *lines])


# --- randomization ---


def test_should_inject_is_a_fair_coin():
    rng = random.Random(1234)
    n = sum(td.should_inject(rng) for _ in range(10_000))
    assert 4700 < n < 5300


def test_repeated_prompts_do_not_pin_to_one_arm():
    # Keying on prompt text sent every repeat of a prompt to the same arm, which
    # sorted the arms by prompt type rather than by chance. One real session had
    # 10 of its 20 treated turns from a single repeated prompt.
    rng = random.Random(7)
    arms = {td.should_inject(rng) for _ in range(40)}
    assert arms == {True, False}


# --- per-turn attribution ---


def test_parse_assigns_an_injection_to_the_following_turn(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            counter(),
            assistant(500, mid="a"),  # control
            injection(),
            assistant(100, mid="b"),  # treated
            counter(),
            assistant(400, mid="c"),  # control
        ],
    )
    rec = td.parse(p, "abc")
    assert rec["inj"] == [100]
    assert rec["ctl"] == [500, 400]


def test_parse_sums_a_whole_agentic_loop_into_one_observation(tmp_path):
    # One user prompt spawns many assistant records (text, tool_use, tool_result,
    # text...). They are all under the same injection, so they are one observation
    # for that prompt, which is the unit randomization acts on.
    p = transcript(
        tmp_path / "t.jsonl",
        [
            injection(),
            assistant(100, mid="a"),
            {"type": "user"},
            assistant(50, mid="b"),
            {"type": "user"},
            assistant(25, mid="c"),
            counter(),
            assistant(200, mid="d"),
            assistant(10, mid="e"),
        ],
    )
    rec = td.parse(p, "abc")
    assert rec["inj"] == [175]  # 100 + 50 + 25
    assert rec["ctl"] == [210]  # 200 + 10


def test_parse_excludes_turns_with_no_injection_at_all(tmp_path):
    # Neither arm: the hook did not run, so the turn is evidence about nothing.
    p = transcript(tmp_path / "t.jsonl", [assistant(500, mid="a"), counter(), assistant(100, mid="b")])
    rec = td.parse(p, "abc")
    assert rec["inj"] == [] and rec["ctl"] == [100]


def test_parse_closes_a_span_when_the_next_injection_arrives(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [injection(), assistant(10, mid="a"), counter(), assistant(20, mid="b")])
    rec = td.parse(p, "abc")
    assert (rec["inj"], rec["ctl"]) == ([10], [20])


def test_parse_ignores_the_directive_quoted_in_ordinary_output(tmp_path):
    # A session that merely discusses the directive must not look treated.
    p = transcript(
        tmp_path / "t.jsonl",
        [
            counter(),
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
    rec = td.parse(p, "abc")
    assert rec["inj"] == [] and rec["ctl"] == [10]  # quoted text must not mark it treated


def test_parse_dedupes_repeated_assistant_records(tmp_path):
    # Real transcripts repeat ~40% of assistant records under the same message id.
    p = transcript(tmp_path / "t.jsonl", [counter(), assistant(10, mid="a"), assistant(10, mid="a")])
    assert td.parse(p, "abc")["ctl"] == [10]


def test_parse_excludes_sidechain_turns(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [counter(), assistant(10, mid="a"), assistant(999, mid="x", sidechain=True)])
    assert td.parse(p, "abc")["ctl"] == [10]


def test_parse_tolerates_malformed_and_partial_lines(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [counter(), assistant(10, mid="a"), "{not json", '{"partial"'])
    assert td.parse(p, "abc")["ctl"] == [10]


def test_parse_ignores_other_sessions_in_a_resumed_transcript(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [counter(), assistant(10, sid="other", mid="a"), counter(), assistant(20, sid="abc", mid="b")],
    )
    assert td.parse(p, "abc")["ctl"] == [20]


def test_parse_returns_none_when_no_assistant_turns(tmp_path):
    assert td.parse(transcript(tmp_path / "t.jsonl", [{"type": "user"}]), "abc") is None


def test_parse_keeps_the_last_cost_state(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            counter(),
            assistant(10, mid="a"),
            {"type": "cost-state", "totalCostUSD": 0.5, "hasUnknownModelCost": False},
            {"type": "cost-state", "totalCostUSD": 1.25, "hasUnknownModelCost": False},
        ],
    )
    assert td.parse(p, "abc")["cost_usd"] == 1.25


def test_parse_drops_cost_when_model_cost_unknown(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            counter(),
            assistant(10, mid="a"),
            {"type": "cost-state", "totalCostUSD": 9.0, "hasUnknownModelCost": True},
        ],
    )
    assert td.parse(p, "abc")["cost_usd"] is None


# --- scanning live transcripts ---


def test_started_at_scans_past_untimestamped_opening_records(tmp_path):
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
    transcript(
        tmp_path / "projects" / "proj" / "sess.jsonl", [{"type": "last-prompt"}, assistant(10, sid="sess", mid="a")]
    )
    assert td.scan() == ([], 1)


def test_scan_returns_nothing_before_install(tmp_path):
    session_file(tmp_path, "sess", [counter(), assistant(10, sid="sess", mid="a")])
    assert td.scan() == ([], 0)


def test_scan_measures_an_open_session(tmp_path):
    install()
    session_file(tmp_path, "sess", [injection(), assistant(10, sid="sess", mid="a")])
    found, skipped = td.scan()
    assert skipped == 0 and found[0]["inj"] == [10]


def test_scan_excludes_sessions_that_predate_the_install(tmp_path):
    install(hours_ago=1)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    session_file(tmp_path, "older", [assistant(10, sid="older", mid="a")], when=old)
    assert td.scan() == ([], 1)


def test_scan_caches_unchanged_files(tmp_path, monkeypatch):
    install()
    session_file(tmp_path, "sess", [counter(), assistant(10, sid="sess", mid="a")])
    assert len(td.scan()[0]) == 1
    monkeypatch.setattr(td, "parse", lambda *a, **k: pytest.fail("re-parsed a cached file"))
    assert len(td.scan()[0]) == 1


def test_scan_skips_subagent_transcripts(tmp_path):
    install()
    session_file(tmp_path, "sess", [counter(), assistant(10, sid="sess", mid="a")])
    transcript(
        tmp_path / "projects" / "proj" / "sess" / "subagents" / "agent-1.jsonl", [assistant(999, sid="sess", mid="z")]
    )
    assert len(td.scan()[0]) == 1


def test_scan_stores_no_paths(tmp_path):
    install()
    session_file(tmp_path, "sess", [counter(), assistant(10, sid="sess", mid="a")])
    td.scan()
    assert "projects" not in (td.state_dir() / "cache.json").read_text(encoding="utf-8")


# --- hooks ---


def run_hook(monkeypatch, capsys, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    td.cmd_hook()
    return capsys.readouterr().out


def test_prompt_submit_injects_on_a_treated_turn(monkeypatch, capsys):
    monkeypatch.setattr(td, "should_inject", lambda *a: True)
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "x"})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.INJECTED_MARKER)


def test_prompt_submit_injects_the_neutraliser_on_an_untreated_turn(monkeypatch, capsys):
    # Control turns are actively neutralised. Left alone they would still carry
    # the directive from an earlier treated turn, so both arms were treated.
    monkeypatch.setattr(td, "should_inject", lambda *a: False)
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "x"})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.CONTROL_MARKER)


def test_session_start_records_the_install_time_without_injecting(monkeypatch, capsys):
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "a"})
    first = td.installed_at()
    assert out == "" and first is not None
    run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "b"})
    assert td.installed_at() == first  # not bumped by later sessions


def test_resume_compacts_when_the_context_is_large(tmp_path, monkeypatch, capsys):
    f = session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT + 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": "s", "source": "resume", "transcript_path": f},
    )
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_resume_leaves_a_small_context_alone(tmp_path, monkeypatch, capsys):
    f = session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT - 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": "s", "source": "resume", "transcript_path": f},
    )
    assert out == ""


def test_the_compact_source_never_retriggers_compaction(tmp_path, monkeypatch, capsys):
    # SessionStart re-fires with source "compact" after compacting. Injecting
    # there would compact forever.
    f = session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT * 10)
    for src in ("compact", "startup", "clear"):
        out = run_hook(
            monkeypatch,
            capsys,
            {"hook_event_name": "SessionStart", "session_id": "s", "source": src, "transcript_path": f},
        )
        assert out == "", f"source {src!r} must not trigger compaction"


def test_every_session_start_is_logged(tmp_path, monkeypatch, capsys):
    # Nothing else records a resume, so this log is the only way to find out
    # how often resumes actually happen.
    f = session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    monkeypatch.setattr(td, "context_size", lambda *a, **k: 123)
    run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": "s", "source": "startup", "transcript_path": f},
    )
    rows = [json.loads(x) for x in (td.state_dir() / "session_starts.jsonl").read_text().splitlines()]
    assert rows[0]["source"] == "startup" and rows[0]["context"] == 123
    assert rows[0]["compacted"] is False


def test_context_size_reads_the_newest_usage(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {"type": "assistant", "message": {"id": "a", "usage": {"cache_read_input_tokens": 10}}},
            {
                "type": "assistant",
                "message": {
                    "id": "b",
                    "usage": {"input_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 900},
                },
            },
        ],
    )
    assert td.context_size(p) == 1005


def test_hook_never_raises_or_prints_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json at all"))
    td.cmd_hook()
    assert capsys.readouterr().out == ""


# --- statistics ---


def test_effect_is_relative_median_difference():
    assert td.effect([50], [100]) == pytest.approx(-0.5)


def test_effect_guards_zero_baseline():
    assert td.effect([50], [0]) is None


def test_spread_needs_enough_turns_in_both_arms():
    thin = {"v": 3, "sid": "x", "model": "m1", "inj": [1], "ctl": [2] * 50, "cost_usd": None}
    assert td.spread([thin]) == []
    assert len(td.spread([session(100, 200)])) == 1


def test_boot_ci_brackets_the_point_estimate_and_excludes_zero():
    treat = [100 + i % 7 for i in range(40)]
    ctrl = [200 + i % 7 for i in range(40)]
    lo, hi = td.boot_ci(treat, ctrl)
    assert lo <= td.effect(treat, ctrl) <= hi
    assert hi < 0


def test_boot_ci_spans_zero_when_arms_match():
    same = [100 + i % 7 for i in range(40)]
    lo, hi = td.boot_ci(same, list(same))
    assert lo <= 0 <= hi


def test_boot_ci_caps_resampling_on_a_huge_session(monkeypatch):
    # A 6000-turn session must not make the report hang.
    monkeypatch.setattr(td, "BOOT", 50)
    big_a = [100 + i % 11 for i in range(6000)]
    big_b = [200 + i % 11 for i in range(6000)]
    lo, hi = td.boot_ci(big_a, big_b)
    assert hi < 0


# --- report ---


def test_report_says_so_before_the_first_session():
    assert "not started yet" in td.render([])


def test_report_handles_an_install_with_no_measured_sessions():
    install()
    assert "no turns measured yet" in td.render([])


def test_report_mentions_excluded_pre_install_sessions():
    install()
    assert "predate the install" in td.render([], skipped=4)


def test_report_withholds_numbers_before_the_gate():
    install()
    out = td.render([session(100, 200)])  # 6 turns per arm, gate is 10
    assert "not enough data yet" in out
    assert "One session is enough" in out
    assert td.INJECTED_MARKER in out  # shows the directive while waiting
    assert "50%" not in out


def test_report_reaches_the_gate_from_a_single_session():
    install()
    one = {
        "v": 3,
        "sid": "x",
        "model": "m1",
        "inj": [100 + i % 7 for i in range(td.GATE)],
        "ctl": [200 + i % 7 for i in range(td.GATE)],
        "cost_usd": 1.0,
    }
    out = td.render([one])
    assert "not enough data yet" not in out
    assert "Across 1 session," in out
    assert "Real reduction" in out


def test_report_warns_that_one_session_does_not_generalise():
    install()
    one = {
        "v": 3,
        "sid": "x",
        "model": "m1",
        "inj": [100 + i % 7 for i in range(td.GATE)],
        "ctl": [200 + i % 7 for i in range(td.GATE)],
        "cost_usd": 1.0,
    }
    assert "does not tell you whether the same holds" in td.render([one])


def test_report_shows_per_session_spread_once_several_sessions_exist():
    install()
    out = td.render([session(100 + i * 10, 200, n=8) for i in range(4)])
    assert "Per-session effects run" in out


def test_report_shows_a_real_reduction():
    install()
    out = td.render([session(100 + i, 200 + i) for i in range(12)])
    assert "Real reduction" in out
    assert "Tokens per turn (mean)" in out


def test_report_shows_both_mean_and_median():
    # They can disagree sharply on skewed data; the mean is the one that bills.
    install()
    skewed = {
        "v": 3,
        "sid": "x",
        "model": "m1",
        "inj": [120] * 10 + [900] * 10,
        "ctl": [90] * 10 + [1400] * 10,
        "cost_usd": 1.0,
    }
    out = td.render([skewed])
    assert "Tokens per turn (mean)" in out
    assert "Typical turn (median)" in out
    assert "the one that bills" in out


def test_effect_defaults_to_the_mean_not_the_median():
    treat, ctrl = [1, 1, 1, 100], [1, 1, 1, 1]
    assert td.effect(treat, ctrl) == pytest.approx(24.75)  # mean-driven
    assert td.effect(treat, ctrl, statistics.median) == pytest.approx(0.0)


def test_report_says_nothing_on_a_null_result():
    install()
    assert "Real" not in td.render([session(200 + i, 200 + i) for i in range(12)])


def test_report_admits_when_it_made_things_worse():
    install()
    out = td.render([session(300 + i, 200 + i) for i in range(12)])
    assert "Real increase" in out
    assert "/plugin" in out  # tells the user how to disable it


def test_report_labels_itself_when_the_threshold_is_lowered(monkeypatch):
    install()
    monkeypatch.setattr(td, "GATE", 2)
    out = td.render([session(100, 200)])
    assert "TEST MODE" in out
    assert "not a trustworthy result" in out


def test_report_is_not_labelled_at_the_default_threshold():
    install()
    assert "TEST MODE" not in td.render([session(100 + i, 200 + i) for i in range(12)])


def test_report_calls_the_size_a_lower_bound_when_the_direction_is_clear():
    install()
    out = td.render([session(100 + i, 200 + i) for i in range(12)])
    assert "lower bound" in out
    assert "context" in out


def test_report_does_not_claim_a_lower_bound_on_a_null_result():
    # "the real effect is at least this large" is meaningless when the sign is
    # unknown, and reads as a finding where there is none.
    install()
    out = td.render([session(200 + i, 200 + i) for i in range(12)])
    assert "lower bound" not in out
    assert "cannot separate those" in out


def test_report_reports_total_spend_without_splitting_it_by_arm():
    install()
    out = td.render([session(100 + i, 200 + i, cost=2.0) for i in range(12)])
    assert "not separable" in out
    assert "$24.00" in out
