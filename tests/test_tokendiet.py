import io
import json
import math
import os
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

import tokendiet as td


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_DIET_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("TOKEN_DIET_NO_PLAN", "1")
    monkeypatch.delenv("TOKEN_DIET_COMPACT_AT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setattr(td, "PROJECTS", tmp_path / "projects")
    (tmp_path / "projects").mkdir()


def install(hours_ago=1):
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    (td.state_dir() / "installed_at.txt").write_text(when.isoformat(timespec="seconds"), encoding="utf-8")
    return when


def pick(want):
    """A session id already assigned to the wanted arm."""
    for i in range(400):
        sid = f"s{i}"
        if td.assign_arm(sid) == want:
            return sid
    raise AssertionError("no session landed in " + want)


def row(arm, prompts=10, out=1000, rd=50000, cre=5000, injected=True, model="m1", cost=1.0, priced=None):
    return {
        "v": td.ROW_VERSION,
        "priced_usd": priced,
        "sid": "x",
        "arm": arm,
        "injected": injected,
        "model": model,
        "prompts": prompts,
        "compactions": 0,
        "cost_usd": cost,
        "inp": 10,
        "cre": cre,
        "rd": rd,
        "out": out,
    }


def transcript(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines), encoding="utf-8")
    return str(path)


def assistant(out, sid="abc", mid="m1", sidechain=False, model="m1", rd=0, cre=0):
    return {
        "type": "assistant",
        "sessionId": sid,
        "isSidechain": sidechain,
        "message": {
            "id": mid,
            "model": model,
            "usage": {"output_tokens": out, "cache_read_input_tokens": rd, "cache_creation_input_tokens": cre},
        },
    }


def session_file(tmp_path, sid, lines, when=None):
    first = {
        "type": "queue-operation",
        "sessionId": sid,
        "timestamp": (when or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"),
    }
    return transcript(tmp_path / "projects" / "proj" / f"{sid}.jsonl", [first, *lines])


def run_hook(monkeypatch, capsys, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    td.cmd_hook()
    return capsys.readouterr().out


# --- assignment ---


def test_arm_is_stable_for_a_session():
    # Must not change across resumes, or a session would switch arms mid-flight.
    first = td.assign_arm("abc")
    assert td.assign_arm("abc") == first


def test_assignment_balances_exactly():
    # A coin flip gave all three resumable sessions to control, so compaction
    # could never fire. Exact balance is the point of this.
    arms = [td.assign_arm(f"session-{i}") for i in range(40)]
    assert arms.count("treated") == int(40 * td.TREATED_SHARE)


def test_assignment_tracks_the_target_share_at_every_step():
    # Never drifts more than one session from the target, so a short run still
    # has both arms represented.
    treated = 0
    for n in range(1, 21):
        treated += td.assign_arm(f"x{n}") == "treated"
        assert abs(treated - td.TREATED_SHARE * n) <= 1


def test_arm_of_never_creates_an_assignment():
    # Reporting must not deal a pre-existing session into the experiment.
    assert td.arm_of("brand-new") is None
    assert td.assignments() == {}


# --- hooks ---


def test_treated_session_gets_the_directive_on_every_prompt(monkeypatch, capsys):
    out = run_hook(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": pick("treated"), "prompt": "x"}
    )
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.INJECTED_MARKER)


def test_control_session_gets_nothing(monkeypatch, capsys):
    out = run_hook(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": pick("control"), "prompt": "x"}
    )
    assert out == ""


def test_resume_compacts_a_treated_session_with_large_context(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT + 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_resume_never_compacts_a_control_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT * 10)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("control"), "source": "resume", "transcript_path": "x"},
    )
    assert out == ""


def test_small_context_is_left_alone(monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT - 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert out == ""


def test_the_compact_source_never_retriggers_compaction(monkeypatch, capsys):
    # SessionStart re-fires with source "compact" after compacting; injecting
    # there would compact forever.
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT * 10)
    for src in ("compact", "startup", "clear"):
        out = run_hook(
            monkeypatch,
            capsys,
            {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": src, "transcript_path": "x"},
        )
        assert out == "", f"source {src!r} must not compact"


def test_every_session_start_is_logged(monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: 123)
    run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("control"), "source": "startup", "transcript_path": "x"},
    )
    rows = [json.loads(x) for x in (td.state_dir() / "session_starts.jsonl").read_text().splitlines()]
    assert rows[0]["source"] == "startup" and rows[0]["context"] == 123 and rows[0]["arm"] == "control"
    assert len(rows[0]["sid"]) == 8  # lets two same-second entries be told apart


def test_session_start_does_not_assign_an_arm(monkeypatch, capsys):
    # Every Conductor restart opens a session that never prompts and never
    # writes a transcript. Assigning at session start let those phantoms take
    # the treated slots while real work landed in control.
    monkeypatch.setattr(td, "context_size", lambda *a, **k: 123)
    run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": "phantom", "source": "startup", "transcript_path": "x"},
    )
    assert td.assignments() == {}


def test_a_prompt_earns_the_arm(monkeypatch, capsys):
    run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "real", "prompt": "x"})
    assert td.arm_of("real") is not None


def test_phantom_sessions_do_not_consume_the_balance(monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: 1)
    for i in range(6):  # six restarts, none of which prompt
        run_hook(
            monkeypatch,
            capsys,
            {
                "hook_event_name": "SessionStart",
                "session_id": f"phantom{i}",
                "source": "startup",
                "transcript_path": "x",
            },
        )
    arms = [td.assign_arm(f"real{i}") for i in range(4)]
    assert arms.count("treated") == math.ceil(4 * td.TREATED_SHARE)  # phantoms took no slots


def test_hook_never_raises_or_prints_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    td.cmd_hook()
    assert capsys.readouterr().out == ""


def test_hook_ignores_plan_usage_probe_sessions(monkeypatch, capsys):
    monkeypatch.setenv("TOKEN_DIET_PROBE", "1")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "probe", "source": "startup"})
    assert out == ""
    assert td.arm_of("probe") is None


# --- parsing ---


def test_parse_reports_no_arm_for_an_unassigned_session(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, sid="never-assigned", mid="a")])
    assert td.parse(p, "never-assigned")["arm"] is None


def test_scan_drops_sessions_that_were_never_assigned(tmp_path):
    install()
    session_file(tmp_path, "unassigned-sess", [assistant(10, sid="unassigned-sess", mid="a")])
    assert td.scan() == []


def test_parse_totals_every_token_class(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a", rd=500, cre=40), assistant(20, mid="b", rd=600)])
    rec = td.parse(p, "abc")
    assert (rec["out"], rec["rd"], rec["cre"]) == (30, 1100, 40)


def test_parse_dedupes_repeated_assistant_records(tmp_path):
    # Real transcripts repeat ~40% of assistant records under the same id.
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), assistant(10, mid="a")])
    assert td.parse(p, "abc")["out"] == 10


def test_parse_excludes_sidechain_turns(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), assistant(999, mid="x", sidechain=True)])
    assert td.parse(p, "abc")["out"] == 10


def test_parse_counts_prompts_not_tool_results(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {"type": "user", "message": {"content": "a real prompt"}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            assistant(10, mid="a"),
        ],
    )
    assert td.parse(p, "abc")["prompts"] == 1


def test_parse_counts_compactions(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [{"type": "system", "subtype": "compact_boundary"}, assistant(10, mid="a")])
    assert td.parse(p, "abc")["compactions"] == 1


def test_parse_detects_the_injected_directive(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl", [{"type": "attachment", "content": td.INJECTED_MARKER}, assistant(10, mid="a")]
    )
    assert td.parse(p, "abc")["injected"] is True


def test_parse_ignores_the_directive_quoted_in_ordinary_output(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {
                "type": "assistant",
                "sessionId": "abc",
                "message": {"id": "a", "usage": {"output_tokens": 10}, "content": f"quoting {td.INJECTED_MARKER}"},
            }
        ],
    )
    assert td.parse(p, "abc")["injected"] is False


def test_parse_tolerates_malformed_lines(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), "{not json", '{"partial"'])
    assert td.parse(p, "abc")["out"] == 10


def test_parse_returns_none_for_an_empty_session(tmp_path):
    assert td.parse(transcript(tmp_path / "t.jsonl", [{"type": "user"}]), "abc") is None


def test_cost_is_measured_from_the_assignment_baseline(tmp_path):
    # cost-state is cumulative, so a session assigned mid-life would otherwise
    # report its entire lifetime spend against a single prompt.
    install()
    f = session_file(
        tmp_path,
        "sess",
        [
            assistant(10, sid="sess", mid="old"),
            {"type": "cost-state", "totalCostUSD": 100.0, "hasUnknownModelCost": False},
        ],
    )
    td.assign_arm("sess")
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(assistant(5, sid="sess", mid="new")))
        fh.write("\n" + json.dumps({"type": "cost-state", "totalCostUSD": 100.25, "hasUnknownModelCost": False}))
    found = td.scan()
    assert found[0]["cost_usd"] == pytest.approx(0.25)  # not 100.25


def test_parse_drops_cost_when_model_cost_unknown(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [assistant(10, mid="a"), {"type": "cost-state", "totalCostUSD": 9.0, "hasUnknownModelCost": True}],
    )
    assert td.parse(p, "abc")["cost_usd"] is None


# --- context size ---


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


def test_context_size_handles_a_missing_file():
    assert td.context_size("/nope/missing.jsonl") is None


# --- scanning ---


def test_scan_includes_an_old_session_once_it_is_assigned(tmp_path):
    # A session started days ago is still in the experiment if it was assigned
    # today: its offset already excludes everything it spent beforehand. Gating
    # on the session's age instead dropped every long-lived workspace session.
    install(hours_ago=1)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    td.assign_arm("older")
    session_file(tmp_path, "older", [assistant(10, sid="older", mid="a")], when=old)
    found = td.scan()
    assert found[0]["out"] == 10


def test_scan_excludes_a_session_of_unknown_age(tmp_path):
    # Fail closed: no timestamp means we cannot prove it is post-install.
    install()
    transcript(tmp_path / "projects" / "proj" / "s.jsonl", [{"type": "last-prompt"}, assistant(10, sid="s", mid="a")])
    assert td.scan() == []


def test_scan_measures_a_live_session(tmp_path):
    install()
    td.assign_arm("sess")  # assigned before it has content
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    found = td.scan()
    assert found[0]["out"] == 10


def test_only_tokens_after_assignment_are_counted(tmp_path):
    # A session can be weeks old when it is assigned. Everything it already
    # spent belongs to neither arm.
    install()
    f = session_file(tmp_path, "sess", [assistant(9999, sid="sess", mid="old")])
    td.assign_arm("sess")  # baseline taken here, after the expensive turn
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(assistant(10, sid="sess", mid="new")))
    found = td.scan()
    assert found[0]["out"] == 10  # not 10009


def test_offset_skips_the_partial_line_it_lands_in(tmp_path):
    f = session_file(tmp_path, "sess", [assistant(5000, sid="sess", mid="a"), assistant(7, sid="sess", mid="b")])
    mid = os.path.getsize(f) - 20  # lands inside the final record
    assert td.parse(f, "sess", mid) is None  # the partial line is discarded


def test_scan_caches_unchanged_files(tmp_path, monkeypatch):
    install()
    td.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    assert len(td.scan()) == 1
    monkeypatch.setattr(td, "parse", lambda *a, **k: pytest.fail("re-parsed a cached file"))
    assert len(td.scan()) == 1


def test_scan_skips_subagent_transcripts(tmp_path):
    install()
    td.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    transcript(tmp_path / "projects" / "proj" / "sess" / "subagents" / "a.jsonl", [assistant(999, sid="sess", mid="z")])
    assert len(td.scan()) == 1


def test_scan_stores_no_paths(tmp_path):
    install()
    td.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    td.scan()
    assert "projects" not in (td.state_dir() / "cache.json").read_text(encoding="utf-8")


# --- report ---


def test_report_says_so_before_the_first_session():
    assert "not started yet" in td.render([])


def test_report_handles_no_sessions():
    install()
    assert "no sessions measured yet" in td.render([])


def test_report_shows_a_row_for_every_session_immediately():
    # No gate: one session is shown, not withheld.
    install()
    out = td.render([row("treated")])
    assert "1 session(s)" in out
    assert "treated" in out


def test_report_shows_live_context_per_session():
    install()
    r = row("treated")
    r["ctx"] = 456_000
    out = td.render([r, row("control")])
    assert "context" in out and "456k" in out


def test_scan_records_live_context(tmp_path):
    install()
    td.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a", rd=900, cre=100)])
    assert td.scan()[0]["ctx"] == 1000


def test_report_hides_sessions_with_few_prompts():
    install()
    out = td.render([row("treated", prompts=3), row("treated"), row("control")])
    assert "hidden" not in out
    assert "2 session(s)" in out.splitlines()[0]


def test_report_with_only_small_sessions_says_so():
    install()
    out = td.render([row("treated", prompts=1)])
    assert "no sessions measured yet" in out


def test_report_compares_arms_once_both_exist():
    install()
    out = td.render([row("treated", out=800), row("control", out=1000)])
    assert "per prompt" in out
    assert "-20%" in out


def test_report_estimates_the_daily_saving():
    install()
    rows = [row("treated", prompts=10, priced=2.0), row("control", prompts=10, priced=5.0), row("control", prompts=2)]
    out = td.render(rows)
    assert "-60%" in out
    # Under a day since install counts as one day. All 22 prompts, the short session's
    # included, at $0.30 less each: $6.60/day, $198 over 30 days.
    assert "Savings per user: about $198/month" in out.splitlines()[2]


def test_report_omits_the_saving_without_priced_sessions():
    install()
    assert "Savings" not in td.render([row("treated"), row("control")])


def test_parse_prices_each_call_and_ignores_synthetic_messages(tmp_path):
    p = transcript(
        tmp_path / "s.jsonl",
        [assistant(1_000_000, mid="a", model="claude-opus-5-5"), assistant(5, mid="b", model=td.SYNTHETIC)],
    )
    assert td.parse(p, "abc")["priced_usd"] == pytest.approx(20)


def test_parse_leaves_cost_unpriced_when_a_model_is_unknown(tmp_path):
    p = transcript(tmp_path / "s.jsonl", [assistant(10, mid="a", model="mystery")])
    assert td.parse(p, "abc")["priced_usd"] is None


def test_report_says_when_one_arm_is_missing():
    install()
    assert "No control sessions yet" in td.render([row("treated")])


def test_report_flags_a_treated_session_the_directive_missed():
    install()
    out = td.render([row("treated", injected=False), row("control")])
    assert "never reached the model" in out


def test_report_warns_that_few_sessions_are_noisy():
    install()
    assert "mostly noise" in td.render([row("treated"), row("control")])


# --- status ---


def test_price_of_uses_published_rates():
    usage = {
        "input_tokens": 1_000_000,
        "cache_read_input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_creation_input_tokens": 2_000_000,
        "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000},
    }
    # opus-5: 5 input + 0.50 read + 25 output + 6.25 (5m) + 10 (1h)
    assert td.price_of("claude-opus-5", usage) == pytest.approx(46.75)


def test_price_of_ignores_the_1m_suffix_and_prefers_the_longest_match():
    usage = {"output_tokens": 1_000_000}
    assert td.price_of("claude-opus-5-5[1m]", usage) == pytest.approx(20)  # 5.5, not 5
    assert td.price_of("claude-opus-5[1m]", usage) == pytest.approx(25)


def test_price_of_covers_fable_sonnet_4_and_early_opus_4():
    usage = {"output_tokens": 1_000_000}
    assert td.price_of("claude-fable-5-2", usage) == pytest.approx(40)
    assert td.price_of("claude-fable-5-1", usage) == pytest.approx(50)
    assert td.price_of("claude-fable-5", usage) == pytest.approx(50)
    assert td.price_of("claude-sonnet-4-6", usage) == pytest.approx(15)
    assert td.price_of("claude-opus-4-1-20250805", usage) == pytest.approx(75)
    assert td.price_of("claude-opus-4-20250514", usage) == pytest.approx(75)
    assert td.price_of("claude-opus-4-7", usage) == pytest.approx(25)


def test_price_of_charges_long_haiku_5_5_prompts_the_higher_rate():
    short = {"input_tokens": 50_000, "cache_read_input_tokens": 50_000, "output_tokens": 1_000}
    long = {"input_tokens": 50_000, "cache_read_input_tokens": 50_001, "output_tokens": 1_000}
    assert td.price_of("claude-haiku-5-5", short) == pytest.approx((50_000 * 0.10 + 50_000 * 0.01 + 1_000 * 0.50) / 1e6)
    assert td.price_of("claude-haiku-5-5", long) == pytest.approx((50_000 * 0.50 + 50_001 * 0.05 + 1_000 * 2.50) / 1e6)


def test_price_of_returns_none_for_an_unknown_model():
    assert td.price_of("claude-mystery-9", {"output_tokens": 10}) is None


def test_window_usage_counts_only_calls_inside_the_window(tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(hours=8)).isoformat().replace("+00:00", "Z")
    new = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def rec(t, mid, out):
        return {
            "type": "assistant",
            "timestamp": t,
            "message": {"id": mid, "model": "claude-opus-5", "usage": {"output_tokens": out}},
        }

    transcript(tmp_path / "projects" / "p" / "s.jsonl", [rec(old, "a", 999), rec(new, "b", 1_000_000)])
    ((agg, unpriced, models),) = td.window_usage().values()
    assert models["claude-opus-5"] == 1
    assert agg["out"] == 1_000_000 and agg["usd"] == pytest.approx(25) and not unpriced


def test_tail_records_reads_back_past_the_cutoff(tmp_path):
    lines = [
        {"type": "x", "timestamp": (datetime.now(timezone.utc) - timedelta(hours=h)).isoformat()} for h in (9, 6, 1)
    ]
    p = transcript(tmp_path / "t.jsonl", lines)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=5)
    assert len(td.tail_records(p, cutoff, step=60)) >= 2  # grew until it saw a pre-cutoff record


# --- model warning ---


def test_cheaper_model_flags_older_opus():
    assert td.cheaper_model("claude-opus-5") == "claude-opus-5-5"
    assert td.cheaper_model("claude-opus-4-7[1m]") == "claude-opus-5-5"


def test_cheaper_model_leaves_current_and_other_tiers_alone():
    assert td.cheaper_model("claude-opus-5-5[1m]") is None
    assert td.cheaper_model("claude-sonnet-5-5") is None


# --- compact nudge ---


def nudge_hook(monkeypatch, capsys, sid, ctx):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: ctx)
    return run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "x", "transcript_path": "x"},
    )


def test_nudge_reaches_a_control_session(monkeypatch, capsys):
    sid = pick("control")
    out = json.loads(nudge_hook(monkeypatch, capsys, sid, td.NUDGE_AT + 1))
    assert "/compact" in out["hookSpecificOutput"]["additionalContext"]
    assert "/compact" in out["systemMessage"]


def test_treated_session_gets_directive_and_nudge_together(monkeypatch, capsys):
    sid = pick("treated")
    ctx = json.loads(nudge_hook(monkeypatch, capsys, sid, td.NUDGE_AT + 1))["hookSpecificOutput"]["additionalContext"]
    assert ctx.startswith(td.INJECTED_MARKER) and "/compact" in ctx


def test_no_nudge_below_the_threshold(monkeypatch, capsys):
    assert nudge_hook(monkeypatch, capsys, pick("control"), td.NUDGE_AT - 1) == ""


def test_nudge_repeats_only_after_further_growth(monkeypatch, capsys):
    sid = pick("control")
    assert nudge_hook(monkeypatch, capsys, sid, 450_000)
    assert nudge_hook(monkeypatch, capsys, sid, 500_000) == ""  # grew 50k, under the step
    assert nudge_hook(monkeypatch, capsys, sid, 560_000)  # grew 110k


def test_nudge_rearms_after_a_compaction(monkeypatch, capsys):
    sid = pick("control")
    assert nudge_hook(monkeypatch, capsys, sid, 700_000)
    assert nudge_hook(monkeypatch, capsys, sid, 410_000)  # dropped after compacting, regrew past 400k


# --- mode ---


def test_mode_defaults_to_experiment():
    assert td.mode() == "experiment"


def test_set_mode_persists_and_rejects_unknown_values():
    td.set_mode("always")
    assert td.mode() == "always"
    with pytest.raises(ValueError):
        td.set_mode("sometimes")
    assert td.mode() == "always"


def test_always_mode_treats_every_session_without_assigning_an_arm(monkeypatch, capsys):
    td.set_mode("always")
    for i in range(4):
        out = run_hook(
            monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": f"s{i}", "prompt": "x"}
        )
        assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.INJECTED_MARKER)
    assert td.assignments() == {}


def test_always_mode_treats_a_session_previously_assigned_control(monkeypatch, capsys):
    sid = pick("control")
    td.set_mode("always")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "x"})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(td.INJECTED_MARKER)


def test_always_mode_compacts_a_large_resume(monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT + 1)
    td.set_mode("always")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "new", "source": "resume"})
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_switching_back_to_experiment_resumes_assignment(monkeypatch, capsys):
    td.set_mode("always")
    td.set_mode("experiment")
    run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "back", "prompt": "x"})
    assert td.arm_of("back") in ("treated", "control")


def test_mode_command_prints_and_sets(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode", "always"])
    td.main()
    assert "always" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode"])
    td.main()
    assert "always" in capsys.readouterr().out


def test_mode_command_rejects_unknown_values(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode", "bogus"])
    with pytest.raises(SystemExit):
        td.main()
    assert td.mode() == "experiment"


def test_report_says_when_mode_is_always(capsys):
    td.set_mode("always")
    td.cmd_report()
    assert "Mode is always" in capsys.readouterr().out


def test_off_mode_injects_nothing_and_assigns_no_arm(monkeypatch, capsys):
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.NUDGE_AT + 1)
    td.set_mode("off")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "off1", "prompt": "x"})
    assert out == ""
    assert td.assignments() == {}


def test_off_mode_skips_compaction_for_a_treated_session(monkeypatch, capsys):
    sid = pick("treated")
    monkeypatch.setattr(td, "context_size", lambda *a, **k: td.COMPACT_AT + 1)
    td.set_mode("off")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": sid, "source": "resume"})
    assert out == ""


def test_report_says_when_mode_is_off(capsys):
    td.set_mode("off")
    td.cmd_report()
    assert "Mode is off" in capsys.readouterr().out


# --- handoff ---


def user_prompt(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool_use(name, path):
    return {
        "type": "assistant",
        "message": {"id": path, "content": [{"type": "tool_use", "name": name, "input": {"file_path": path}}]},
    }


def compact_session(tmp_path, monkeypatch, capsys, sid, lines):
    path = transcript(tmp_path / "t" / f"{sid}.jsonl", lines)
    run_hook(monkeypatch, capsys, {"hook_event_name": "PreCompact", "session_id": sid, "transcript_path": path})
    return run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": sid, "source": "compact"})


def test_handoff_carries_recent_prompts_and_edited_files_across_compaction(tmp_path, monkeypatch, capsys):
    sid = pick("treated")
    lines = [user_prompt(f"prompt {i}") for i in range(5)]
    lines += [tool_use("Edit", "/repo/a.py"), tool_use("Write", "/repo/b.py"), tool_use("Read", "/repo/c.py")]
    ctx = json.loads(compact_session(tmp_path, monkeypatch, capsys, sid, lines))["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart"
    text = ctx["additionalContext"]
    assert "prompt 4" in text and "prompt 2" in text and "prompt 1" not in text
    assert "/repo/a.py" in text and "/repo/b.py" in text and "/repo/c.py" not in text


def test_handoff_is_used_once(tmp_path, monkeypatch, capsys):
    sid = pick("treated")
    compact_session(tmp_path, monkeypatch, capsys, sid, [user_prompt("hi")])
    again = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": sid, "source": "compact"})
    assert again == ""


def test_handoff_is_capped(tmp_path, monkeypatch, capsys):
    sid = pick("treated")
    out = compact_session(tmp_path, monkeypatch, capsys, sid, [user_prompt("x" * 50_000)])
    assert len(json.loads(out)["hookSpecificOutput"]["additionalContext"]) <= td.HANDOFF_MAX_CHARS


def test_control_sessions_get_no_handoff(tmp_path, monkeypatch, capsys):
    assert compact_session(tmp_path, monkeypatch, capsys, pick("control"), [user_prompt("hi")]) == ""


def test_handoff_skips_tool_results_as_prompts(tmp_path, monkeypatch, capsys):
    sid = pick("treated")
    result = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "SECRET OUTPUT"}]}}
    out = compact_session(tmp_path, monkeypatch, capsys, sid, [user_prompt("real ask"), result])
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "real ask" in text and "SECRET OUTPUT" not in text


def test_handoff_paths_are_relative_to_the_working_directory(tmp_path):
    lines = [user_prompt("hi"), tool_use("Edit", "/repo/src/a.py"), tool_use("Edit", "/elsewhere/b.py")]
    text = td.handoff_text(transcript(tmp_path / "t.jsonl", lines), cwd="/repo")
    assert "- src/a.py" in text
    assert "- /elsewhere/b.py" in text


def test_empty_report_points_cowork_users_at_cowork(monkeypatch):
    install()
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote_cowork")
    assert td.render([]).startswith(
        "Token Diet — no sessions measured yet. Open a new Claude Cowork session"
        f" or submit at least {td.NUMBER_WORDS[td.MIN_PROMPTS]} prompts to an existing one."
    )
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    assert "Open a new Claude Code session." in td.render([])


def test_status_skips_the_plan_probe_when_the_host_holds_the_login(monkeypatch, capsys):
    monkeypatch.delenv("TOKEN_DIET_NO_PLAN")
    monkeypatch.setenv("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "1")
    monkeypatch.setattr(td.planusage, "cached", lambda *a, **k: pytest.fail("probe must not run without a login"))
    td.cmd_status()
    assert f"plan           see {td.USAGE_URL}" in capsys.readouterr().out


def test_plan_json_prints_the_cached_limits(monkeypatch, capsys):
    limits = {"five_hour": {"used_percentage": 80, "resets_at": 1794953000}}
    monkeypatch.setattr(td.planusage, "cached", lambda *a, **k: limits)
    monkeypatch.setattr(td.sys, "argv", ["tokendiet.py", "plan-json"])
    td.main()
    assert json.loads(capsys.readouterr().out) == limits


def test_plan_json_prints_null_when_no_limits(monkeypatch, capsys):
    monkeypatch.setattr(td.planusage, "cached", lambda *a, **k: None)
    monkeypatch.setattr(td.sys, "argv", ["tokendiet.py", "plan-json"])
    td.main()
    assert capsys.readouterr().out.strip() == "null"


@pytest.mark.parametrize(("text", "want"), [("150k", 150_000), ("0.5m", 500_000), ("150,000", 150_000)])
def test_parse_tokens_reads_suffixes_and_commas(text, want):
    assert td.parse_tokens(text) == want


@pytest.mark.parametrize("text", ["abc", "5k", "2m", "", "inf", "nan"])
def test_parse_tokens_rejects_junk_and_out_of_range(text):
    with pytest.raises(ValueError):
        td.parse_tokens(text)


def test_compact_at_defaults_to_200k():
    assert td.compact_at() == td.COMPACT_AT


def test_compact_at_command_saves_the_threshold(capsys):
    td.cmd_compact_at(["150k"])
    assert "150k" in capsys.readouterr().out
    assert td.compact_at() == 150_000


def test_compact_at_command_rejects_a_bad_value():
    with pytest.raises(SystemExit):
        td.cmd_compact_at(["lots"])
    assert td.compact_at() == td.COMPACT_AT


def test_env_var_outranks_the_saved_threshold(monkeypatch):
    td.cmd_compact_at(["150k"])
    monkeypatch.setenv("TOKEN_DIET_COMPACT_AT", "300000")
    assert td.compact_at() == 300_000


def test_packaged_default_applies_when_nothing_is_saved(tmp_path, monkeypatch):
    (tmp_path / "defaults.json").write_text(json.dumps({"compact_at": 120_000}))
    monkeypatch.setattr(td, "HOME", tmp_path)
    assert td.compact_at() == 120_000
    td.cmd_compact_at(["150k"])
    assert td.compact_at() == 150_000


def test_resume_compacts_at_the_saved_threshold(monkeypatch, capsys):
    td.cmd_compact_at(["100k"])
    capsys.readouterr()
    monkeypatch.setattr(td, "context_size", lambda *a, **k: 150_000)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_package_bakes_the_threshold_into_the_plugin_file(tmp_path):
    td.cmd_compact_at(["150k"])
    dest = tmp_path / "token-diet.plugin"
    td.build_package(dest, td.compact_at())
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        assert json.loads(zf.read("defaults.json")) == {"compact_at": 150_000}
    assert {".claude-plugin/plugin.json", "hooks/hooks.json", "tokendiet.py", "commands/compact-at.md"} <= names
    assert not any("__pycache__" in n or n.endswith(".test.ts") or n.startswith("tests/") for n in names)


@pytest.mark.parametrize("entrypoint", td.COWORK_ENTRYPOINTS)
def test_compact_at_in_cowork_builds_a_plugin_file_in_outputs(tmp_path, monkeypatch, capsys, entrypoint):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    monkeypatch.setattr(td, "COWORK_OUTPUTS", (tmp_path / "missing", outputs))
    td.cmd_compact_at(["150k"])
    assert "Install it in Cowork" in capsys.readouterr().out
    with zipfile.ZipFile(outputs / "token-diet.plugin") as zf:
        assert json.loads(zf.read("defaults.json")) == {"compact_at": 150_000}


def test_compact_at_outside_cowork_builds_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(td, "COWORK_OUTPUTS", (tmp_path,))
    td.cmd_compact_at(["150k"])
    assert not (tmp_path / "token-diet.plugin").exists()


def test_compact_at_in_cowork_skips_the_build_when_the_install_already_has_the_value(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    (home / "defaults.json").write_text(json.dumps({"compact_at": 150_000}))
    monkeypatch.setattr(td, "HOME", home)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote_cowork")
    monkeypatch.setattr(td, "COWORK_OUTPUTS", (tmp_path,))
    td.cmd_compact_at(["150k"])
    assert "Install it" not in capsys.readouterr().out
    assert not (tmp_path / "token-diet.plugin").exists()


def _many(treated, control):
    rows = [row("treated") for _ in range(treated)] + [row("control") for _ in range(control)]
    return [{**r, "sid": f"s{i:02d}"} for i, r in enumerate(rows)]


def table_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("  s") and ("treated" in ln or "control" in ln)]


def test_report_samples_the_table_down_to_fourteen_sessions_keeping_each_arms_share():
    install()
    out = td.render(_many(20, 10))
    shown = table_lines(out)
    assert len(shown) == td.TABLE_ROWS
    assert sum("treated" in ln for ln in shown) == 9
    assert "Showing a sample of 14 of 30 sessions" in out
    assert "30 session(s)" in out
    assert td.render(_many(20, 10)) == out


def test_report_shows_every_session_up_to_fourteen():
    install()
    out = td.render(_many(9, 5))
    assert len(table_lines(out)) == 14
    assert "sample" not in out
