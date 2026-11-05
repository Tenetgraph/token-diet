import io
import json

import pytest

import tokendiet as td


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_DIET_DIR", str(tmp_path / "store"))


def pick(want):
    return next(s for s in (f"s{i}" for i in range(200)) if td.arm(s) == want)


def rows(arm, n, out_median, turns=20, cost=1.0, model="m1"):
    return [
        {
            "v": 1,
            "sid": f"{arm}{i}",
            "arm": arm,
            "ts": "t",
            "model": model,
            "turns": turns + (i % 5),
            "out_median": out_median + (i % 5),
            "out_sum": 100,
            "cost_usd": cost,
        }
        for i in range(n)
    ]


def transcript(path, lines):
    path.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines), encoding="utf-8")
    return str(path)


def assistant(out, sid="abc", mid="m1", sidechain=False, model="m1"):
    return {
        "type": "assistant",
        "sessionId": sid,
        "isSidechain": sidechain,
        "message": {"id": mid, "model": model, "usage": {"output_tokens": out}},
    }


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
    assert rec["turns"] == 3
    assert rec["out_median"] == 30
    assert rec["out_sum"] == 240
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
    assert rec["turns"] == 1 and rec["out_median"] == 20


def test_parse_returns_none_when_no_assistant_turns(tmp_path):
    p = transcript(tmp_path / "t.jsonl", [{"type": "user"}])
    assert td.parse(p, "abc") is None


def test_parse_drops_cost_when_model_cost_unknown(tmp_path):
    p = transcript(
        tmp_path / "t.jsonl",
        [
            assistant(10, mid="a"),
            {"type": "cost-state", "totalCostUSD": 9.0, "hasUnknownModelCost": True},
        ],
    )
    assert td.parse(p, "abc")["cost_usd"] is None


# --- hooks ---


def run_hook(monkeypatch, capsys, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    td.cmd_hook()
    return capsys.readouterr().out


def test_session_start_injects_only_for_treatment(monkeypatch, capsys):
    out = run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": pick("treatment")})
    assert json.loads(out)["hookSpecificOutput"]["additionalContext"].startswith("Keep this session")


def test_session_start_is_silent_for_control(monkeypatch, capsys):
    assert run_hook(monkeypatch, capsys, {"hook_event_name": "SessionStart", "session_id": pick("control")}) == ""


def test_session_end_appends_a_record(monkeypatch, capsys, tmp_path):
    p = transcript(tmp_path / "t.jsonl", [assistant(10, sid="abc", mid="a")])
    run_hook(monkeypatch, capsys, {"hook_event_name": "SessionEnd", "session_id": "abc", "transcript_path": p})
    assert td.load()[0]["turns"] == 1


def test_hook_never_raises_or_prints_on_bad_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json at all"))
    td.cmd_hook()
    assert capsys.readouterr().out == ""
    assert (
        run_hook(
            monkeypatch,
            capsys,
            {"hook_event_name": "SessionEnd", "session_id": "x", "transcript_path": "/nope/missing.jsonl"},
        )
        == ""
    )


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


def test_report_handles_no_data():
    assert "no sessions recorded" in td.render([])


def test_report_withholds_numbers_before_the_gate():
    out = td.render(rows("treatment", 5, 100) + rows("control", 5, 200))
    assert "not enough data yet" in out
    assert "would be noise" in out
    assert "Keep this session" in out  # shows the directive while waiting
    assert "50%" not in out


def test_report_shows_a_real_reduction():
    out = td.render(rows("treatment", 40, 100) + rows("control", 40, 200))
    assert "genuinely lower" in out
    assert "Output per assistant turn" in out


def test_report_calls_a_null_result_inconclusive():
    out = td.render(rows("treatment", 40, 200) + rows("control", 40, 200))
    assert "can't tell whether this helped" in out


def test_report_admits_when_it_made_things_worse():
    out = td.render(rows("treatment", 40, 400) + rows("control", 40, 200))
    assert "INCREASED" in out
    assert "/plugin" in out  # tells the user how to disable it


def test_report_downgrades_a_per_turn_win_when_turns_rise():
    out = td.render(rows("treatment", 40, 100, turns=60) + rows("control", 40, 200, turns=20))
    assert "inconclusive overall" in out


def test_report_labels_cost_as_api_equivalent():
    out = td.render(rows("treatment", 40, 100) + rows("control", 40, 200))
    assert "API-equivalent" in out
    assert "do\nnot bill per token" in out
