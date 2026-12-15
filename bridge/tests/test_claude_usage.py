import json
import os
import time

from crunch_bridge.claude_usage import find_transcript, usage_for_job


def turn(mid, out, tool=None, tool_id=None, job=None, sidechain=False):
    """One assistant response, written as Claude Code does: one line per content block, same id and usage."""
    usage = {"input_tokens": 1, "cache_creation_input_tokens": 10, "cache_read_input_tokens": 100,
             "output_tokens": out}
    lines = [{"type": "assistant", "isSidechain": sidechain,
              "message": {"id": mid, "role": "assistant", "usage": usage,
                          "content": [{"type": "text", "text": "thinking about it"}]}}]
    if tool:
        lines.append({"type": "assistant", "isSidechain": sidechain,
                      "message": {"id": mid, "role": "assistant", "usage": usage,
                                  "content": [{"type": "tool_use", "id": tool_id, "name": f"mcp__crunch__{tool}",
                                               "input": {"job_id": job} if job else {"task": "x"}}]}})
    return lines


def result(tool_id, text):
    return [{"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": [{"type": "text", "text": text}]}]}}]


def transcript(*parts):
    return [json.dumps(line) for part in parts for line in part]


def test_window_runs_from_delegate_to_finish():
    lines = transcript(
        turn("m0", 1000),                                        # planning with the user: not counted
        turn("m1", 7, "crunch_delegate", "t1"), result("t1", "job J1: planning"),
        turn("m2", 5, "crunch_wait", "t2", "J1"), result("t2", "job J1: done"),
        turn("m3", 3),                                           # reviewing the diff
        turn("m4", 2, "crunch_finish", "t4", "J1"), result("t4", "job J1: recorded as accepted"),
        turn("m5", 500),                                         # unrelated work afterwards
    )
    u = usage_for_job(lines, "J1")
    assert u.turns == 4 and u.output_tokens == 17
    assert u.input_tokens == 4 and u.cache_write_tokens == 40 and u.cache_read_tokens == 400


def test_parallel_jobs_split_turns_without_double_counting():
    lines = transcript(
        turn("a", 1, "crunch_delegate", "t1"), result("t1", "job J1: planning"),
        turn("b", 10, "crunch_delegate", "t2"), result("t2", "job J2: planning"),
        turn("c", 100),                                          # follows the most recent reference: J2
        turn("d", 1000, "crunch_wait", "t3", "J1"), result("t3", "job J1: done"),
        turn("e", 10000),                                        # J1 again
    )
    j1, j2 = usage_for_job(lines, "J1"), usage_for_job(lines, "J2")
    assert j1.output_tokens == 1 + 1000 + 10000 and j2.output_tokens == 10 + 100
    assert j1.turns + j2.turns == 5


def test_sidechains_and_unknown_jobs_are_ignored():
    lines = transcript(turn("a", 1, "crunch_delegate", "t1"), result("t1", "job J1: planning"),
                       turn("s", 99, sidechain=True), ["not json"])
    assert usage_for_job(lines, "J1").output_tokens == 1
    assert usage_for_job(lines, "J9").turns == 0


def test_find_transcript_picks_recent_file_mentioning_job(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "old.jsonl").write_text("job J1: planning\n")
    os.utime(proj / "old.jsonl", (0, 0))
    (proj / "other.jsonl").write_text("nothing\n")
    (proj / "hit.jsonl").write_text("job J1: planning\n")
    (proj / "sess").mkdir()
    (proj / "sess" / "sub.jsonl").write_text("job J1: planning\n")
    assert find_transcript("J1", time.time() - 60, tmp_path) == proj / "hit.jsonl"
    assert find_transcript("J2", 0, tmp_path) is None
