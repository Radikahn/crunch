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


def use(mid, tool, tool_id, inp=None, sidechain=False):
    """An assistant turn calling any tool (Edit, Bash, Agent...)."""
    usage = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 1}
    return [{"type": "assistant", "isSidechain": sidechain, "message": {"id": mid, "role": "assistant", "usage": usage,
             "content": [{"type": "tool_use", "id": tool_id, "name": tool, "input": inp or {}}]}}]


def test_turns_are_split_into_mechanics_review_and_rework():
    from crunch_bridge.claude_usage import job_turns

    lines = transcript(
        turn("m1", 1, "crunch_delegate", "t1"), result("t1", "job J1: planning"),
        use("m2", "Bash", "b1", {"command": "cd /p && git worktree list"}), result("b1", "ok"),
        turn("m3", 1, "crunch_wait", "t3", "J1"), result("t3", "job J1: awaiting_approval\nPLAN"),
        use("m3b", "Bash", "b0", {"command": "cd /p && grep -n fixture tests/conftest.py"}),  # checking the tests
        result("b0", "..."),
        turn("m4", 1, "crunch_respond", "t4", "J1"), result("t4", "job J1: coding"),      # reviewing the tests
        turn("m5", 1, "crunch_wait", "t5", "J1"), result("t5", "job J1: done\nsummary"),
        use("m6", "Bash", "b2", {"command": "uv run pytest -q"}), result("b2", "1 failed"),  # first review
        use("m7", "Read", "r1", {"file_path": "x.py"}), result("r1", "..."),
        turn("m8", 1, "crunch_revise", "t8", "J1"), result("t8", "job J1: coding"),       # revision round
        turn("m9", 1, "crunch_wait", "t9", "J1"), result("t9", "job J1: done"),
        use("m10", "Read", "r2", {"file_path": "x.py"}), result("r2", "..."),              # re-review = rework
        use("m11", "Bash", "b3", {"command": "sed -i 's/a/b/' x.py"}), result("b3", ""),  # Claude fixing it
        turn("m12", 1, "crunch_finish", "t12", "J1"), result("t12", "job J1: recorded as accepted"),
    )
    u = job_turns(lines, "J1")
    assert u.total.turns == 13
    assert {p: x.turns for p, x in u.parts.items()} == {"mechanics": 5, "review": 4, "rework": 4, "spec": 0}
    # The delegate turn wrote the spec: its output is design work, the rest of it is mechanics.
    assert u.parts["spec"].output_tokens == 1 and u.parts["mechanics"].output_tokens == 4


def test_claude_editing_code_before_any_revise_is_rework():
    from crunch_bridge.claude_usage import job_turns

    lines = transcript(
        turn("m1", 1, "crunch_delegate", "t1"), result("t1", "job J1: coding"),
        turn("m2", 1, "crunch_wait", "t2", "J1"), result("t2", "job J1: done"),
        use("m3", "Edit", "e1", {"file_path": "x.py"}), result("e1", "ok"),
        use("m4", "Read", "r1", {"file_path": "x.py"}), result("r1", "..."),  # after taking over: still rework
    )
    parts = job_turns(lines, "J1").parts
    assert parts["rework"].turns == 2 and parts["review"].turns == 0


def test_driver_subagent_transcript_and_main_session_handoff(tmp_path):
    from crunch_bridge.claude_usage import job_turns, job_usage, find_transcripts

    sub = transcript(
        turn("d1", 1, "crunch_delegate", "t1", sidechain=True), result("t1", "job J1: planning"),
        turn("d2", 1, "crunch_wait", "t2", "J1", sidechain=True), result("t2", "job J1: done"),
        use("d3", "Bash", "b1", {"command": "git diff"}, sidechain=True), result("b1", "diff"),
        turn("d4", 1, "crunch_finish", "t4", "J1", sidechain=True), result("t4", "job J1: recorded as accepted"),
    )
    main = transcript(
        turn("p1", 50),                                                   # planning: not counted
        use("h1", "Agent", "a1", {"prompt": "spec"}), result("a1", "job J1: accepted\nall good"),
        turn("h2", 1),                                                    # reading the driver's report
        turn("h3", 7),                                                    # next task with the user
    )
    assert job_turns(sub, "J1").parts["mechanics"].turns == 0  # sidechain entries are skipped in main mode
    in_sub = job_turns(sub, "J1", sidechain=True)
    assert {p: x.turns for p, x in in_sub.parts.items()} == {"mechanics": 3, "review": 1, "rework": 0, "spec": 0}
    assert in_sub.parts["spec"].output_tokens == 0  # the driver passes the spec on; it didn't write it
    in_main = job_turns(main, "J1")
    assert {p: x.turns for p, x in in_main.parts.items()} == {"mechanics": 1, "review": 1, "rework": 0, "spec": 0}
    assert in_main.parts["spec"].output_tokens == 1 and in_main.parts["mechanics"].output_tokens == 0

    proj = tmp_path / "proj"
    (proj / "sess" / "subagents").mkdir(parents=True)
    (proj / "sess.jsonl").write_text("\n".join(main) + "\n")
    (proj / "sess" / "subagents" / "agent-x.jsonl").write_text("\n".join(sub) + "\n")
    assert len(find_transcripts("J1", 0, tmp_path)) == 2
    import crunch_bridge.claude_usage as cu
    orig = cu.projects_dir
    cu.projects_dir = lambda: tmp_path
    try:
        total, paths = job_usage("J1", 0)
    finally:
        cu.projects_dir = orig
    assert len(paths) == 2 and total.total.turns == 6
    assert total.as_dict()["parts"]["review"]["turns"] == 2


def test_the_turn_that_reads_a_result_is_review_even_if_it_only_finishes():
    from crunch_bridge.claude_usage import job_turns

    lines = transcript(
        turn("m1", 1, "crunch_delegate", "t1"), result("t1", "job J1: planning"),
        turn("m2", 1, "crunch_wait", "t2", "J1"), result("t2", "job J1: awaiting_approval\nTESTS WRITTEN"),
        turn("m3", 1, "crunch_respond", "t3", "J1"), result("t3", "job J1: coding"),
        turn("m4", 1, "crunch_wait", "t4", "J1"), result("t4", "job J1: coding"),   # polling
        turn("m5", 1, "crunch_wait", "t5", "J1"), result("t5", "job J1: done\nDIFF"),
        turn("m6", 1, "crunch_finish", "t6", "J1"), result("t6", "job J1: recorded as accepted"),
    )
    parts = job_turns(lines, "J1").parts
    assert {p: x.turns for p, x in parts.items()} == {"mechanics": 4, "review": 2, "rework": 0, "spec": 0}
