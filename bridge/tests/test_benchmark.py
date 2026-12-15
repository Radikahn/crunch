import json

from crunch_bridge.benchmark import Prices, Run, local_usage, session_files, summarize, transcript_usage
from crunch_bridge.claude_usage import ClaudeUsage


def write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def assistant(mid, out):
    return {"type": "assistant", "message": {"id": mid, "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2,
                                                                  "cache_read_input_tokens": 3, "output_tokens": out}}}


def test_transcript_usage_counts_each_response_once_and_includes_subagents(tmp_path):
    write(tmp_path / "p" / "S.jsonl", [
        assistant("a", 10), assistant("a", 10),  # same response, two content blocks
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "job J7: planning\n..."}]}},
        assistant("b", 5)])
    write(tmp_path / "p" / "S" / "subagents" / "x.jsonl", [assistant("a", 100)])  # own file, own ids
    write(tmp_path / "p" / "OTHER.jsonl", [assistant("z", 999)])
    files = session_files("S", tmp_path)
    assert len(files) == 2
    usage, jobs = transcript_usage(files)
    assert usage.output_tokens == 115 and usage.turns == 3 and jobs == ["J7"]


def test_prices_match_gateway_and_claude_billing():
    p = Prices()
    assert p.claude(ClaudeUsage(1_000_000, 1_000_000, 1_000_000, 1_000_000)) == 36.75
    assert p.local(1_000_000, 0, 600_000) == 2.3
    assert local_usage({"recent_jobs": [{"job_id": "a", "prompt_tokens": 5, "completion_tokens": 1, "cached_tokens": 2},
                                        {"job_id": "b", "prompt_tokens": 50}]}, ["a"]) == \
        {"prompt_tokens": 5, "completion_tokens": 1, "cached_tokens": 2}


def test_summary_uses_only_tasks_both_arms_passed():
    runs = [
        Run("t1", "claude", True, 10.0, {}),
        Run("t1", "crunch", True, 3.0, {}, local_cost_usd=20.0),
        Run("t2", "claude", True, 8.0, {}),
        Run("t2", "crunch", False, 2.0, {}, local_cost_usd=9.0),  # failed: excluded from the paired numbers
    ]
    s = summarize(runs)
    assert s["paired_tasks"] == 1
    assert s["direct_savings_usd"] == 7.0 and s["direct_savings_pct"] == 0.7
    assert s["counterfactual_factor"] == 0.5 and s["orchestrator_share"] == 0.3
    assert s["arms"]["crunch"]["pass_rate"] == 0.5 and s["arms"]["claude"]["claude_cost_usd"] == 18.0


def test_fit_avoided_recovers_a_line_and_stays_non_negative():
    from crunch_bridge.benchmark import fit_avoided

    fit = fit_avoided([(100, 1.5), (200, 2.5), (400, 4.5)])
    assert fit["base_usd"] == 0.5 and fit["usd_per_line"] == 0.01 and fit["r2"] == 1.0
    neg = fit_avoided([(100, 3.0), (200, 2.0), (300, 1.0)])  # cost falling with size: no negative slope
    assert neg["usd_per_line"] >= 0 and neg["base_usd"] >= 0
    assert fit_avoided([]) is None


def test_comparison_splits_planning_overhead_and_review():
    parts = {"mechanics": 0.5, "review": 1.0, "rework": 0.25, "other": 0.25}
    runs = [
        Run("t1", "claude", True, 10.0, {}, planning_usd=2.0, post_usd=8.0, lines_changed=200),
        Run("t1", "crunch2", True, 5.0, {}, planning_usd=3.0, post_usd=2.0, parts=parts, delegating=True,
            lines_changed=180),
    ]
    c = summarize(runs)["comparisons"]["crunch2"]
    assert c["direct_savings_usd"] == 5.0 and c["claude_alone_implementation_usd"] == 8.0
    assert c["overhead_usd"] == 1.0 and c["review_usd"] == 1.0 and c["net_savings_usd"] == 7.0
    assert c["planning_delta_usd"] == 1.0


def test_projection_charges_main_session_turns_for_a_bigger_context():
    # Claude alone: 5 post-planning turns in the main session. crunch2: 2 main turns (hand-off, read the report),
    # the rest in a subagent. At 200k extra context, each main turn costs 200k * $0.5/M = $0.10 more.
    runs = [
        Run("t1", "claude", True, 1.0, {}, planning_usd=0.5, post_usd=0.5, lines_changed=100,
            main_turns={"post": 5}),
        Run("t1", "crunch2", True, 1.0, {}, planning_usd=0.5, post_usd=0.5, delegating=True, lines_changed=120,
            parts={"mechanics": 0.3, "review": 0.1, "rework": 0.0, "other": 0.1},
            main_turns={"post": 2, "mechanics": 1, "review": 1, "rework": 0, "other": 0}),
    ]
    c = summarize(runs, context_tokens=200_000)["comparisons"]["crunch2"]
    assert c["net_savings_usd"] == 0.1  # 0.5 - 0.4 at benchmark size
    p = c["projected"]
    assert p["claude_alone_implementation_usd"] == 1.0 and p["arm_post_planning_usd"] == 0.7
    assert p["overhead_usd"] == 0.5 and p["net_savings_usd"] == 0.5 and p["direct_post_planning_savings_usd"] == 0.3


def test_analyze_splits_at_the_hand_off_and_finds_parts(tmp_path):
    from crunch_bridge.benchmark import analyze

    def turn(mid, ts, out, content=None, sidechain=False):
        usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                 "output_tokens": out}
        return {"type": "assistant", "timestamp": ts, "isSidechain": sidechain,
                "message": {"id": mid, "usage": usage, "content": content or []}}

    def call(name, tid, inp):
        return [{"type": "tool_use", "id": tid, "name": name, "input": inp}]

    def res(tid, text):
        return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                                          "content": [{"type": "text", "text": text}]}]}}

    write(tmp_path / "p" / "S.jsonl", [
        turn("a", "2026-01-01T00:00:01.000Z", 40000),                                        # planning: $1
        # The hand-off, written as Claude Code does: its text first, the tool call a moment later (same turn).
        turn("b", "2026-01-01T00:00:02.000Z", 4000, [{"type": "text", "text": "Handing over."}]),
        turn("b", "2026-01-01T00:00:02.500Z", 4000, call("Agent", "x", {"prompt": "spec"})),
        res("x", "job J1: accepted"),
        turn("c", "2026-01-01T00:00:09.000Z", 4000),                                         # reads the report
    ])
    write(tmp_path / "p" / "S" / "subagents" / "d.jsonl", [
        turn("d1", "2026-01-01T00:00:03.000Z", 4000, call("mcp__crunch__crunch_delegate", "t1", {}), True),
        res("t1", "job J1: planning"),
        turn("d2", "2026-01-01T00:00:04.000Z", 4000, call("mcp__crunch__crunch_wait", "t2", {"job_id": "J1"}), True),
        res("t2", "job J1: done"),
        turn("d3", "2026-01-01T00:00:05.000Z", 4000, call("Read", "t3", {"file_path": "x"}), True),
        res("t3", "..."),
        turn("d4", "2026-01-01T00:00:06.000Z", 4000, call("mcp__crunch__crunch_finish", "t4", {"job_id": "J1"}), True),
        res("t4", "job J1: recorded as accepted"),
    ])
    files = session_files("S", tmp_path)
    out = analyze(files, True, Prices())
    assert out["planning_usd"] == 1.0 and out["post_usd"] == 0.6
    assert out["parts"] == {"mechanics": 0.3, "review": 0.2, "rework": 0.0, "spec": 0.1, "other": 0.0}
    alone = analyze(files, False, Prices())  # no edits at all: everything is planning
    assert alone["post_usd"] == 0.0
