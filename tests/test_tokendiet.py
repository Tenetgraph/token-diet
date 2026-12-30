import io
import json
import math
import os
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from token_diet import cli, common, experiment, hooks, packaging, plan_usage, report, status, transcripts


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_DIET_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("TOKEN_DIET_NO_PLAN", "1")
    monkeypatch.delenv("TOKEN_DIET_COMPACT_AT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setattr(common, "PROJECTS", tmp_path / "projects")
    (tmp_path / "projects").mkdir()


def install(hours_ago=1):
    when = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    (common.state_dir() / "installed_at.txt").write_text(when.isoformat(timespec="seconds"), encoding="utf-8")
    return when


def pick(want):
    """A session id already assigned to the wanted arm."""
    for i in range(400):
        sid = f"s{i}"
        if experiment.assign_arm(sid) == want:
            return sid
    raise AssertionError("no session landed in " + want)


def row(arm, prompts=10, out=1000, rd=50000, cre=5000, injected=True, model="m1", cost=1.0, priced=None):
    return {
        "v": transcripts.ROW_VERSION,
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
    cli.cmd_hook()
    return capsys.readouterr().out


# --- assignment ---


def test_arm_is_stable_for_a_session():
    # Must not change across resumes, or a session would switch arms mid-flight.
    first = experiment.assign_arm("abc")
    assert experiment.assign_arm("abc") == first


def test_assignment_balances_exactly():
    # A coin flip gave all three resumable sessions to control, so compaction
    # could never fire. Exact balance is the point of this.
    arms = [experiment.assign_arm(f"session-{i}") for i in range(40)]
    assert arms.count("treated") == int(40 * experiment.TREATED_SHARE)


def test_assignment_tracks_the_target_share_at_every_step():
    # Never drifts more than one session from the target, so a short run still
    # has both arms represented.
    treated = 0
    for n in range(1, 21):
        treated += experiment.assign_arm(f"x{n}") == "treated"
        assert abs(treated - experiment.TREATED_SHARE * n) <= 1


def test_arm_of_never_creates_an_assignment():
    # Reporting must not deal a pre-existing session into the experiment.
    assert experiment.arm_of("brand-new") is None
    assert experiment.assignments() == {}


# --- hooks ---


def test_treated_session_gets_the_directive_on_every_prompt(monkeypatch, capsys):
    experiment.save_reduce_output("on")
    out = run_hook(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": pick("treated"), "prompt": "x"}
    )
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(transcripts.INJECTED_MARKER)


def test_control_session_gets_nothing(monkeypatch, capsys):
    out = run_hook(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": pick("control"), "prompt": "x"}
    )
    assert out == ""


def test_resume_compacts_a_treated_session_with_large_context(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT + 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_resume_never_compacts_a_control_session(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT * 10)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("control"), "source": "resume", "transcript_path": "x"},
    )
    assert out == ""


def test_small_context_is_left_alone(monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT - 1)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert out == ""


def test_the_compact_source_never_retriggers_compaction(monkeypatch, capsys):
    # SessionStart re-fires with source "compact" after compacting; injecting
    # there would compact forever.
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT * 10)
    for src in ("compact", "startup", "clear"):
        out = run_hook(
            monkeypatch,
            capsys,
            {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": src, "transcript_path": "x"},
        )
        assert out == "", f"source {src!r} must not compact"


def test_every_session_start_is_logged(monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: 123)
    run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("control"), "source": "startup", "transcript_path": "x"},
    )
    rows = [json.loads(x) for x in (common.state_dir() / "session_starts.jsonl").read_text().splitlines()]
    assert rows[0]["source"] == "startup" and rows[0]["context"] == 123 and rows[0]["arm"] == "control"
    assert len(rows[0]["sid"]) == 8  # lets two same-second entries be told apart


def test_session_start_does_not_assign_an_arm(monkeypatch, capsys):
    # Every Conductor restart opens a session that never prompts and never
    # writes a transcript. Assigning at session start let those phantoms take
    # the treated slots while real work landed in control.
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: 123)
    run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": "phantom", "source": "startup", "transcript_path": "x"},
    )
    assert experiment.assignments() == {}


def test_a_prompt_earns_the_arm(monkeypatch, capsys):
    run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "real", "prompt": "x"})
    assert experiment.arm_of("real") is not None


def test_phantom_sessions_do_not_consume_the_balance(monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: 1)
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
    arms = [experiment.assign_arm(f"real{i}") for i in range(4)]
    assert arms.count("treated") == math.ceil(4 * experiment.TREATED_SHARE)  # phantoms took no slots


def test_hook_never_raises_or_prints_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))
    cli.cmd_hook()
    assert capsys.readouterr().out == ""


def test_hook_ignores_plan_usage_probe_sessions(monkeypatch, capsys):
    monkeypatch.setenv("TOKEN_DIET_PROBE", "1")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "probe", "source": "startup"})
    assert out == ""
    assert experiment.arm_of("probe") is None


# --- parsing ---


def test_scan_labels_each_row_with_its_arm(tmp_path):
    install()
    arm = experiment.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    assert report.scan()[0]["arm"] == arm


def test_scan_drops_sessions_that_were_never_assigned(tmp_path):
    install()
    session_file(tmp_path, "unassigned-sess", [assistant(10, sid="unassigned-sess", mid="a")])
    assert report.scan() == []


def test_parse_totals_every_token_class(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a", rd=500, cre=40), assistant(20, mid="b", rd=600)])
    rec = transcripts.parse(p, "abc")
    assert (rec["out"], rec["rd"], rec["cre"]) == (30, 1100, 40)


def test_parse_dedupes_repeated_assistant_records(tmp_path):
    # Real transcripts repeat ~40% of assistant records under the same id.
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), assistant(10, mid="a")])
    assert transcripts.parse(p, "abc")["out"] == 10


def test_parse_excludes_sidechain_turns(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), assistant(999, mid="x", sidechain=True)])
    assert transcripts.parse(p, "abc")["out"] == 10


def test_parse_counts_prompts_not_tool_results(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {"type": "user", "message": {"content": "a real prompt"}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}},
            assistant(10, mid="a"),
        ],
    )
    assert transcripts.parse(p, "abc")["prompts"] == 1


def test_parse_counts_compactions(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [{"type": "system", "subtype": "compact_boundary"}, assistant(10, mid="a")])
    assert transcripts.parse(p, "abc")["compactions"] == 1


def test_parse_detects_the_injected_directive(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl", [{"type": "attachment", "content": transcripts.INJECTED_MARKER}, assistant(10, mid="a")]
    )
    assert transcripts.parse(p, "abc")["injected"] is True


def test_parse_ignores_the_directive_quoted_in_ordinary_output(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            {
                "type": "assistant",
                "sessionId": "abc",
                "message": {
                    "id": "a",
                    "usage": {"output_tokens": 10},
                    "content": f"quoting {transcripts.INJECTED_MARKER}",
                },
            }
        ],
    )
    assert transcripts.parse(p, "abc")["injected"] is False


def test_parse_tolerates_malformed_lines(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, mid="a"), "{not json", '{"partial"'])
    assert transcripts.parse(p, "abc")["out"] == 10


def test_parse_returns_none_for_an_empty_session(tmp_path):
    assert transcripts.parse(transcript(tmp_path / "t.jsonl", [{"type": "user"}]), "abc") is None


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
    experiment.assign_arm("sess")
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(assistant(5, sid="sess", mid="new")))
        fh.write("\n" + json.dumps({"type": "cost-state", "totalCostUSD": 100.25, "hasUnknownModelCost": False}))
    found = report.scan()
    assert found[0]["cost_usd"] == pytest.approx(0.25)  # not 100.25


def test_parse_drops_cost_when_model_cost_unknown(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [assistant(10, mid="a"), {"type": "cost-state", "totalCostUSD": 9.0, "hasUnknownModelCost": True}],
    )
    assert transcripts.parse(p, "abc")["cost_usd"] is None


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
    assert transcripts.context_size(p) == 1005


def test_context_size_handles_a_missing_file():
    assert transcripts.context_size("/nope/missing.jsonl") is None


# --- scanning ---


def test_scan_includes_an_old_session_once_it_is_assigned(tmp_path):
    # A session started days ago is still in the experiment if it was assigned
    # today: its offset already excludes everything it spent beforehand. Gating
    # on the session's age instead dropped every long-lived workspace session.
    install(hours_ago=1)
    old = datetime.now(timezone.utc) - timedelta(days=3)
    experiment.assign_arm("older")
    session_file(tmp_path, "older", [assistant(10, sid="older", mid="a")], when=old)
    found = report.scan()
    assert found[0]["out"] == 10


def test_scan_excludes_a_session_of_unknown_age(tmp_path):
    # Fail closed: no timestamp means we cannot prove it is post-install.
    install()
    transcript(tmp_path / "projects" / "proj" / "s.jsonl", [{"type": "last-prompt"}, assistant(10, sid="s", mid="a")])
    assert report.scan() == []


def test_scan_measures_a_live_session(tmp_path):
    install()
    experiment.assign_arm("sess")  # assigned before it has content
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    found = report.scan()
    assert found[0]["out"] == 10


def test_only_tokens_after_assignment_are_counted(tmp_path):
    # A session can be weeks old when it is assigned. Everything it already
    # spent belongs to neither arm.
    install()
    f = session_file(tmp_path, "sess", [assistant(9999, sid="sess", mid="old")])
    experiment.assign_arm("sess")  # baseline taken here, after the expensive turn
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps(assistant(10, sid="sess", mid="new")))
    found = report.scan()
    assert found[0]["out"] == 10  # not 10009


def test_offset_skips_the_partial_line_it_lands_in(tmp_path):
    f = session_file(tmp_path, "sess", [assistant(5000, sid="sess", mid="a"), assistant(7, sid="sess", mid="b")])
    mid = os.path.getsize(f) - 20  # lands inside the final record
    assert transcripts.parse(f, "sess", mid) is None  # the partial line is discarded


def test_scan_caches_unchanged_files(tmp_path, monkeypatch):
    install()
    experiment.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    assert len(report.scan()) == 1
    monkeypatch.setattr(transcripts, "parse", lambda *a, **k: pytest.fail("re-parsed a cached file"))
    assert len(report.scan()) == 1


def test_scan_skips_subagent_transcripts(tmp_path):
    install()
    experiment.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    transcript(tmp_path / "projects" / "proj" / "sess" / "subagents" / "a.jsonl", [assistant(999, sid="sess", mid="z")])
    assert len(report.scan()) == 1


def test_scan_stores_no_paths(tmp_path):
    install()
    experiment.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a")])
    report.scan()
    assert "projects" not in (common.state_dir() / "cache.json").read_text(encoding="utf-8")


# --- report ---


def test_report_says_so_before_the_first_session():
    assert "not started yet" in report.render([])


def test_report_handles_no_sessions():
    install()
    assert "no sessions measured yet" in report.render([])


def test_report_shows_a_row_for_every_session_immediately():
    # No gate: one session is shown, not withheld.
    install()
    out = report.render([row("treated")])
    assert "1 session(s)" in out
    assert "treated" in out


def test_report_shows_live_context_per_session():
    install()
    r = row("treated")
    r["ctx"] = 456_000
    out = report.render([r, row("control")])
    assert "context" in out and "456k" in out


def test_scan_records_live_context(tmp_path):
    install()
    experiment.assign_arm("sess")
    session_file(tmp_path, "sess", [assistant(10, sid="sess", mid="a", rd=900, cre=100)])
    assert report.scan()[0]["ctx"] == 1000


def test_report_hides_sessions_with_few_prompts():
    install()
    out = report.render([row("treated", prompts=3), row("treated"), row("control")])
    assert "hidden" not in out
    assert "2 session(s)" in out.splitlines()[0]


def test_report_with_only_small_sessions_says_so():
    install()
    out = report.render([row("treated", prompts=1)])
    assert "no sessions measured yet" in out


def test_report_compares_arms_once_both_exist():
    install()
    out = report.render([row("treated", out=800), row("control", out=1000)])
    assert "per prompt" in out
    assert "-20%" in out


def test_report_estimates_the_daily_saving():
    install()
    rows = [row("treated", prompts=10, priced=2.0), row("control", prompts=10, priced=5.0), row("control", prompts=2)]
    out = report.render(rows)
    assert "-60%" in out
    # Under a day since install counts as one day. All 22 prompts, the short session's
    # included, at $0.30 less each: $6.60/day, $198 over 30 days.
    assert "Savings per user: about $198/month" in out.splitlines()[2]


def test_report_omits_the_saving_without_priced_sessions():
    install()
    assert "Savings" not in report.render([row("treated"), row("control")])


def test_parse_prices_each_call_and_ignores_synthetic_messages(tmp_path):
    p = transcript(
        tmp_path / "s.jsonl",
        [assistant(1_000_000, mid="a", model="claude-opus-5-5"), assistant(5, mid="b", model=transcripts.SYNTHETIC)],
    )
    assert transcripts.parse(p, "abc")["priced_usd"] == pytest.approx(20)


def test_parse_leaves_cost_unpriced_when_a_model_is_unknown(tmp_path):
    p = transcript(tmp_path / "s.jsonl", [assistant(10, mid="a", model="mystery")])
    assert transcripts.parse(p, "abc")["priced_usd"] is None


def test_report_says_when_one_arm_is_missing():
    install()
    assert "No control sessions yet" in report.render([row("treated")])


def test_report_flags_a_treated_session_the_directive_missed():
    install()
    experiment.save_reduce_output("on")
    out = report.render([row("treated", injected=False), row("control")])
    assert "never reached the model" in out


def test_report_warns_that_few_sessions_are_noisy():
    install()
    assert "mostly noise" in report.render([row("treated"), row("control")])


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
    assert transcripts.price_of("claude-opus-5", usage) == pytest.approx(46.75)


def test_price_of_ignores_the_1m_suffix_and_prefers_the_longest_match():
    usage = {"output_tokens": 1_000_000}
    assert transcripts.price_of("claude-opus-5-5[1m]", usage) == pytest.approx(20)  # 5.5, not 5
    assert transcripts.price_of("claude-opus-5[1m]", usage) == pytest.approx(25)


def test_price_of_covers_fable_sonnet_4_and_early_opus_4():
    usage = {"output_tokens": 1_000_000}
    assert transcripts.price_of("claude-fable-5-2", usage) == pytest.approx(40)
    assert transcripts.price_of("claude-fable-5-1", usage) == pytest.approx(50)
    assert transcripts.price_of("claude-fable-5", usage) == pytest.approx(50)
    assert transcripts.price_of("claude-sonnet-4-6", usage) == pytest.approx(15)
    assert transcripts.price_of("claude-opus-4-1-20250805", usage) == pytest.approx(75)
    assert transcripts.price_of("claude-opus-4-20250514", usage) == pytest.approx(75)
    assert transcripts.price_of("claude-opus-4-7", usage) == pytest.approx(25)


def test_price_of_charges_long_haiku_5_5_prompts_the_higher_rate():
    short = {"input_tokens": 50_000, "cache_read_input_tokens": 50_000, "output_tokens": 1_000}
    long = {"input_tokens": 50_000, "cache_read_input_tokens": 50_001, "output_tokens": 1_000}
    assert transcripts.price_of("claude-haiku-5-5", short) == pytest.approx(
        (50_000 * 0.10 + 50_000 * 0.01 + 1_000 * 0.50) / 1e6
    )
    assert transcripts.price_of("claude-haiku-5-5", long) == pytest.approx(
        (50_000 * 0.50 + 50_001 * 0.05 + 1_000 * 2.50) / 1e6
    )


def test_price_of_returns_none_for_an_unknown_model():
    assert transcripts.price_of("claude-mystery-9", {"output_tokens": 10}) is None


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
    ((agg, unpriced, models),) = status.window_usage().values()
    assert models["claude-opus-5"] == 1
    assert agg["out"] == 1_000_000 and agg["usd"] == pytest.approx(25) and not unpriced


def test_tail_records_reads_back_past_the_cutoff(tmp_path):
    lines = [
        {"type": "x", "timestamp": (datetime.now(timezone.utc) - timedelta(hours=h)).isoformat()} for h in (9, 6, 1)
    ]
    p = transcript(tmp_path / "t.jsonl", lines)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=5)
    assert len(transcripts.tail_records(p, cutoff, step=60)) >= 2  # grew until it saw a pre-cutoff record


# --- model warning ---


def test_cheaper_model_flags_older_opus():
    assert status.cheaper_model("claude-opus-5") == "claude-opus-5-5"
    assert status.cheaper_model("claude-opus-4-7[1m]") == "claude-opus-5-5"


def test_cheaper_model_leaves_current_and_other_tiers_alone():
    assert status.cheaper_model("claude-opus-5-5[1m]") is None
    assert status.cheaper_model("claude-sonnet-5-5") is None


# --- compact nudge ---


def nudge_hook(monkeypatch, capsys, sid, ctx):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: ctx)
    return run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "x", "transcript_path": "x"},
    )


def test_nudge_reaches_a_control_session(monkeypatch, capsys):
    sid = pick("control")
    out = json.loads(nudge_hook(monkeypatch, capsys, sid, hooks.NUDGE_AT + 1))
    assert "/compact" in out["hookSpecificOutput"]["additionalContext"]
    assert "/compact" in out["systemMessage"]


def test_treated_session_gets_directive_and_nudge_together(monkeypatch, capsys):
    experiment.save_reduce_output("on")
    sid = pick("treated")
    ctx = json.loads(nudge_hook(monkeypatch, capsys, sid, hooks.NUDGE_AT + 1))["hookSpecificOutput"][
        "additionalContext"
    ]
    assert ctx.startswith(transcripts.INJECTED_MARKER) and "/compact" in ctx


def test_no_nudge_below_the_threshold(monkeypatch, capsys):
    assert nudge_hook(monkeypatch, capsys, pick("control"), hooks.NUDGE_AT - 1) == ""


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
    assert experiment.mode() == "experiment"


def test_set_mode_persists_and_rejects_unknown_values():
    experiment.set_mode("always")
    assert experiment.mode() == "always"
    with pytest.raises(ValueError):
        experiment.set_mode("sometimes")
    assert experiment.mode() == "always"


def test_always_mode_treats_every_session_without_assigning_an_arm(monkeypatch, capsys):
    experiment.save_reduce_output("on")
    experiment.set_mode("always")
    for i in range(4):
        out = run_hook(
            monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": f"s{i}", "prompt": "x"}
        )
        assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(transcripts.INJECTED_MARKER)
    assert experiment.assignments() == {}


def test_always_mode_treats_a_session_previously_assigned_control(monkeypatch, capsys):
    sid = pick("control")
    experiment.save_reduce_output("on")
    experiment.set_mode("always")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "x"})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith(transcripts.INJECTED_MARKER)


def test_always_mode_compacts_a_large_resume(monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT + 1)
    experiment.set_mode("always")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": "new", "source": "resume"})
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_switching_back_to_experiment_resumes_assignment(monkeypatch, capsys):
    experiment.set_mode("always")
    experiment.set_mode("experiment")
    run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "back", "prompt": "x"})
    assert experiment.arm_of("back") in ("treated", "control")


def test_mode_command_prints_and_sets(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode", "always"])
    cli.main()
    assert "always" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode"])
    cli.main()
    assert "always" in capsys.readouterr().out


def test_mode_command_rejects_unknown_values(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tokendiet.py", "mode", "bogus"])
    with pytest.raises(SystemExit):
        cli.main()
    assert experiment.mode() == "experiment"


def test_report_says_when_mode_is_always(capsys):
    experiment.set_mode("always")
    cli.main([])
    assert "Mode is always" in capsys.readouterr().out


def test_off_mode_injects_nothing_and_assigns_no_arm(monkeypatch, capsys):
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: hooks.NUDGE_AT + 1)
    experiment.set_mode("off")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": "off1", "prompt": "x"})
    assert out == ""
    assert experiment.assignments() == {}


def test_off_mode_skips_compaction_for_a_treated_session(monkeypatch, capsys):
    sid = pick("treated")
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: experiment.COMPACT_AT + 1)
    experiment.set_mode("off")
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": sid, "source": "resume"})
    assert out == ""


def test_report_says_when_mode_is_off(capsys):
    experiment.set_mode("off")
    cli.main([])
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
    assert len(json.loads(out)["hookSpecificOutput"]["additionalContext"]) <= hooks.HANDOFF_MAX_CHARS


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
    text = hooks.handoff_text(transcript(tmp_path / "t.jsonl", lines), cwd="/repo")
    assert "- src/a.py" in text
    assert "- /elsewhere/b.py" in text


def test_empty_report_points_cowork_users_at_cowork(monkeypatch):
    install()
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote_cowork")
    assert report.render([]).startswith(
        "Token Diet — no sessions measured yet. Open a new Claude Cowork session"
        f" or submit at least {report.NUMBER_WORDS[report.MIN_PROMPTS]} prompts to an existing one."
    )
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    assert "Open a new Claude Code session." in report.render([])


def test_status_skips_the_plan_probe_when_the_host_holds_the_login(monkeypatch, capsys):
    monkeypatch.delenv("TOKEN_DIET_NO_PLAN")
    monkeypatch.setenv("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "1")
    monkeypatch.setattr(plan_usage, "cached", lambda *a, **k: pytest.fail("probe must not run without a login"))
    cli.main(["status"])
    assert f"plan           see {status.USAGE_PAGE}" in capsys.readouterr().out


def test_plan_json_prints_the_cached_limits(monkeypatch, capsys):
    limits = {"five_hour": {"used_percentage": 80, "resets_at": 1794953000}}
    monkeypatch.setattr(plan_usage, "cached", lambda *a, **k: limits)
    monkeypatch.setattr(cli.sys, "argv", ["tokendiet.py", "plan-json"])
    cli.main()
    assert json.loads(capsys.readouterr().out) == limits


def test_plan_json_prints_null_when_no_limits(monkeypatch, capsys):
    monkeypatch.setattr(plan_usage, "cached", lambda *a, **k: None)
    monkeypatch.setattr(cli.sys, "argv", ["tokendiet.py", "plan-json"])
    cli.main()
    assert capsys.readouterr().out.strip() == "null"


@pytest.mark.parametrize(("text", "want"), [("150k", 150_000), ("0.5m", 500_000), ("150,000", 150_000)])
def test_parse_tokens_reads_suffixes_and_commas(text, want):
    assert experiment.parse_tokens(text) == want


@pytest.mark.parametrize("text", ["abc", "5k", "2m", "", "inf", "nan"])
def test_parse_tokens_rejects_junk_and_out_of_range(text):
    with pytest.raises(ValueError):
        experiment.parse_tokens(text)


def test_compact_at_defaults_to_200k():
    assert experiment.compact_at() == experiment.COMPACT_AT


def test_compact_at_command_saves_the_threshold(capsys):
    cli.cmd_compact_at(["150k"])
    assert "150k" in capsys.readouterr().out
    assert experiment.compact_at() == 150_000


def test_compact_at_command_rejects_a_bad_value():
    with pytest.raises(SystemExit):
        cli.cmd_compact_at(["lots"])
    assert experiment.compact_at() == experiment.COMPACT_AT


def test_env_var_outranks_the_saved_threshold(monkeypatch):
    cli.cmd_compact_at(["150k"])
    monkeypatch.setenv("TOKEN_DIET_COMPACT_AT", "300000")
    assert experiment.compact_at() == 300_000


def test_packaged_default_applies_when_nothing_is_saved(tmp_path, monkeypatch):
    (tmp_path / "defaults.json").write_text(json.dumps({"compact_at": 120_000}))
    monkeypatch.setattr(common, "PLUGIN_ROOT", tmp_path)
    assert experiment.compact_at() == 120_000
    cli.cmd_compact_at(["150k"])
    assert experiment.compact_at() == 150_000


def test_resume_compacts_at_the_saved_threshold(monkeypatch, capsys):
    cli.cmd_compact_at(["100k"])
    capsys.readouterr()
    monkeypatch.setattr(transcripts, "context_size", lambda *a, **k: 150_000)
    out = run_hook(
        monkeypatch,
        capsys,
        {"hook_event_name": "SessionStart", "session_id": pick("treated"), "source": "resume", "transcript_path": "x"},
    )
    assert json.loads(out)["hookSpecificOutput"]["initialUserMessage"] == "/compact"


def test_package_bakes_the_threshold_into_the_plugin_file(tmp_path):
    cli.cmd_compact_at(["150k"])
    dest = tmp_path / "token-diet.plugin"
    packaging.build_package(dest, experiment.compact_at(), experiment.reduce_output())
    with zipfile.ZipFile(dest) as zf:
        names = set(zf.namelist())
        assert json.loads(zf.read("defaults.json")) == {"compact_at": 150_000, "reduce_output": False}
    assert {".claude-plugin/plugin.json", "hooks/hooks.json", "tokendiet.py", "commands/compact-at.md"} <= names
    assert not any("__pycache__" in n or n.endswith(".test.ts") or n.startswith("tests/") for n in names)


@pytest.mark.parametrize("entrypoint", common.COWORK_ENTRYPOINTS)
def test_compact_at_in_cowork_builds_a_plugin_file_in_outputs(tmp_path, monkeypatch, capsys, entrypoint):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    monkeypatch.setattr(packaging, "COWORK_OUTPUTS", (tmp_path / "missing", outputs))
    cli.cmd_compact_at(["150k"])
    assert "Install it in Cowork" in capsys.readouterr().out
    with zipfile.ZipFile(outputs / "token-diet.plugin") as zf:
        assert json.loads(zf.read("defaults.json"))["compact_at"] == 150_000


def test_compact_at_outside_cowork_builds_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(packaging, "COWORK_OUTPUTS", (tmp_path,))
    cli.cmd_compact_at(["150k"])
    assert not (tmp_path / "token-diet.plugin").exists()


def test_compact_at_in_cowork_skips_the_build_when_the_install_already_has_the_value(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    (home / "defaults.json").write_text(json.dumps({"compact_at": 150_000}))
    monkeypatch.setattr(common, "PLUGIN_ROOT", home)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "remote_cowork")
    monkeypatch.setattr(packaging, "COWORK_OUTPUTS", (tmp_path,))
    cli.cmd_compact_at(["150k"])
    assert "Install it" not in capsys.readouterr().out
    assert not (tmp_path / "token-diet.plugin").exists()


def _many(treated, control):
    rows = [row("treated") for _ in range(treated)] + [row("control") for _ in range(control)]
    return [{**r, "sid": f"s{i:02d}"} for i, r in enumerate(rows)]


def table_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("  s") and ("treated" in ln or "control" in ln)]


def test_report_samples_the_table_down_to_fourteen_sessions_keeping_each_arms_share():
    install()
    out = report.render(_many(20, 10))
    shown = table_lines(out)
    assert len(shown) == report.TABLE_ROWS
    assert sum("treated" in ln for ln in shown) == 9
    assert "Showing a sample of 14 of 30 sessions" in out
    assert "30 session(s)" in out
    assert report.render(_many(20, 10)) == out


def test_report_shows_every_session_up_to_fourteen():
    install()
    out = report.render(_many(9, 5))
    assert len(table_lines(out)) == 14
    assert "sample" not in out


def test_entrypoint_runs_the_cli_from_the_plugin_root(tmp_path):
    import subprocess
    import sys

    root = common.PLUGIN_ROOT
    env = {**os.environ, "TOKEN_DIET_DIR": str(tmp_path / "store")}
    done = subprocess.run(  # nosec B603
        [sys.executable, str(root / "tokendiet.py"), "mode"], capture_output=True, text=True, env=env, cwd=tmp_path
    )
    assert done.returncode == 0 and "Token Diet mode is experiment" in done.stdout


# --- reduce-output ---


def test_treated_session_gets_no_directive_by_default(monkeypatch, capsys):
    out = run_hook(
        monkeypatch, capsys, {"hook_event_name": "UserPromptSubmit", "session_id": pick("treated"), "prompt": "x"}
    )
    assert out == ""


def test_reduce_output_command_turns_the_directive_on_and_off(capsys):
    cli.cmd_reduce_output([])
    assert "off" in capsys.readouterr().out
    cli.cmd_reduce_output(["on"])
    assert "is on" in capsys.readouterr().out
    assert experiment.reduce_output() is True
    cli.cmd_reduce_output(["off"])
    assert experiment.reduce_output() is False


def test_reduce_output_command_rejects_a_bad_value():
    with pytest.raises(SystemExit):
        cli.cmd_reduce_output(["maybe"])
    assert experiment.reduce_output() is False


def test_reduce_output_packaged_default_applies_when_nothing_is_saved(tmp_path, monkeypatch):
    (tmp_path / "defaults.json").write_text(json.dumps({"compact_at": 120_000, "reduce_output": True}))
    monkeypatch.setattr(common, "PLUGIN_ROOT", tmp_path)
    assert experiment.reduce_output() is True
    experiment.save_reduce_output("off")
    assert experiment.reduce_output() is False


@pytest.mark.parametrize("entrypoint", common.COWORK_ENTRYPOINTS)
def test_reduce_output_in_cowork_bakes_the_setting_into_a_plugin_file(tmp_path, monkeypatch, capsys, entrypoint):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    monkeypatch.setattr(packaging, "cowork_outputs", lambda: tmp_path)
    cli.cmd_reduce_output(["on"])
    with zipfile.ZipFile(tmp_path / "token-diet.plugin") as zf:
        assert json.loads(zf.read("defaults.json"))["reduce_output"] is True


def test_report_header_says_reduce_output_is_off_and_flags_nothing():
    install()
    out = report.render([row("treated", injected=False), row("control")])
    assert "reduce-output off" in out.splitlines()[0]
    assert "never reached the model" not in out


def test_reset_drops_every_assignment_and_restarts_the_clock():
    install(hours_ago=48)
    pick("treated")
    experiment.reset()
    assert experiment.assignments() == {}
    assert datetime.now(timezone.utc) - experiment.installed_at() < timedelta(minutes=1)


def test_reset_archives_the_old_assignments():
    install()
    sid = pick("treated")
    archived = experiment.reset()
    assert common.sid_hash(sid) in (archived / "arms.jsonl").read_text(encoding="utf-8")


def test_reset_keeps_the_saved_settings():
    experiment.set_mode("always")
    experiment.save_compact_at(150_000)
    experiment.save_reduce_output("on")
    experiment.reset()
    assert (experiment.mode(), experiment.compact_at(), experiment.reduce_output()) == ("always", 150_000, True)


def test_a_session_resumed_after_reset_counts_only_new_spend(tmp_path):
    install()
    session_file(tmp_path, "old", [assistant(500, sid="old")])
    experiment.assign_arm("old")
    experiment.reset()
    path = session_file(tmp_path, "old", [assistant(500, sid="old")])
    experiment.assign_arm("old")
    with open(path, "a", encoding="utf-8") as fh:
        for rec in (assistant(9, sid="old", mid="m2"), assistant(70, sid="old", mid="m3")):
            fh.write(json.dumps(rec) + "\n")
    # parse skips the line the offset lands in, so only the last record counts.
    assert [r["out"] for r in report.scan()] == [70]


def test_reset_command_reports_where_the_old_data_went(capsys):
    install()
    pick("treated")
    cli.main(["reset"])
    out = capsys.readouterr().out
    assert "reset" in out.lower() and "archive" in out
