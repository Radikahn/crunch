from pathlib import Path

from crunch_bridge import server


def file_diff(path, body):
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}"


def test_review_diff_inlines_files_collapses_approved_tests_and_lists_overflow(monkeypatch):
    monkeypatch.setattr(server, "REVIEW_DIFF_CHARS", 300)
    patch = (file_diff("src/a.py", "+small\n") + file_diff("tests/test_a.py", "+approved\n")
             + file_diff("src/big.py", "+" + "x" * 400 + "\n"))
    out = server.review_diff(patch, {"tests/test_a.py"}, Path("/tmp/p.patch"))
    assert "+small" in out and "+approved" not in out and "xxxx" not in out
    assert "tests/test_a.py (approved test, unchanged since review)" in out
    assert "src/big.py (" in out and "/tmp/p.patch" in out
    assert server.review_diff("", set(), Path("/tmp/p")) == "(no changes)"


def test_render_shows_checks_and_tests_for_review():
    job = {"job_id": "J", "state": "awaiting_approval", "plan": {
        "understanding": "u", "approach": "a", "files_to_change": ["x.py"], "test_files": ["tests/t.py"],
        "tests_run": [{"command": "pytest", "exit_code": 1, "output": "ImportError: thing"}],
        "tests_diff": "+def test_thing(): ..."}}
    out = server._render(job)
    assert "TESTS WRITTEN" in out and "ImportError" in out and "+def test_thing" in out
    done = {"job_id": "J", "state": "done", "auto_approved": True, "result": {"summary": "s"},
            "verification": {"passed": False, "rounds": 4, "restored_tests": ["tests/t.py"], "out_of_scope": [],
                             "checks": [{"command": "pytest", "exit_code": 1, "output": "boom", "seconds": 2}]}}
    out = server._render(done)
    assert "FAILED after 4 attempts" in out and "boom" in out and "auto-approved" in out and "tests/t.py" in out
