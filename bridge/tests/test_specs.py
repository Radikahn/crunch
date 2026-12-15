import io
import json

from crunch_bridge import specs

SPEC = """Project: {project}
Slug: in place
Commit message: add pagination

## Goal
Cursor pagination for /orders.

## Context
- `src/orders.py`: the handler

## Test cases
- empty table -> no cursor
- 3 rows, limit 2 -> cursor to row 3

## Checks
- `uv run pytest -q tests/test_orders.py`
- `ruff check src`, `npx tsc --noEmit`

## Scope
- `src/orders.py`
- `tests/test_orders*.py`

## Out of scope
No schema changes.
"""


def test_parse_moves_sections_out_of_the_task():
    p = specs.parse(SPEC.format(project="/p"))
    assert p["checks"] == ["uv run pytest -q tests/test_orders.py", "ruff check src", "npx tsc --noEmit"]
    assert p["scope"] == ["src/orders.py", "tests/test_orders*.py"]
    assert p["test_cases"] == "- empty table -> no cursor\n- 3 rows, limit 2 -> cursor to row 3"
    assert p["task"].startswith("## Goal") and "## Out of scope\nNo schema changes." in p["task"]
    assert "Project:" not in p["task"] and "## Checks" not in p["task"] and "## Test cases" not in p["task"]


def test_parse_leaves_plain_tasks_alone():
    task = "Add a --json flag to `crunch status`."
    assert specs.parse(task) == {"task": task, "test_cases": "", "checks": [], "scope": []}
    assert specs.parse("## Goal\nx\n\nProject: y")["task"] == "## Goal\nx\n\nProject: y"  # after a section: content


def test_hook_saves_driver_prompts_and_the_bridge_finds_them(tmp_path):
    project = tmp_path / "repo"
    project.mkdir()
    prompt = SPEC.format(project=project)
    payload = {"tool_name": "Agent", "tool_input": {"subagent_type": "crunch-driver", "prompt": prompt}}
    assert specs.pre_agent_hook(io.BytesIO(json.dumps(payload).encode()), tmp_path / "specs") == 0
    # "in place" is the empty slug; the path is resolved on both sides.
    assert specs.load(f"{project}/.", "", tmp_path / "specs") == prompt
    assert specs.load(project, "other", tmp_path / "specs") is None


def test_hook_ignores_other_agents_and_bad_input(tmp_path):
    other = {"tool_input": {"subagent_type": "Explore", "prompt": "Project: /x\nSlug: a"}}
    assert specs.pre_agent_hook(io.BytesIO(json.dumps(other).encode()), tmp_path) == 0
    assert specs.pre_agent_hook(io.BytesIO(b"not json"), tmp_path) == 0
    assert not list(tmp_path.iterdir())


def test_slugs_normalise():
    assert specs.key("/p", "in place (worktree mode off)") == specs.key("/p", "")
    assert specs.key("/p", "`add-x`") == specs.key("/p", "add-x") != specs.key("/p", "")
