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
