import io
import json
import subprocess

import pytest

from crunch_bridge import optin


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a.py").write_text("x = 1\n")
    git(root, "add", "a.py")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return root


def run_hook(cwd):
    out = io.StringIO()
    assert optin.session_start_hook(io.StringIO(json.dumps({"cwd": str(cwd)})), out) == 0
    return out.getvalue()


def test_off_by_default(repo):
    assert not optin.is_enabled(repo)
    assert run_hook(repo) == ""


def test_enable_disable_from_subdir(repo):
    (repo / "sub").mkdir()
    optin.enable(repo / "sub")
    assert optin.is_enabled(repo)
    assert not subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout
    assert optin.disable(repo) is True
    assert not optin.is_enabled(repo)
    assert optin.disable(repo) is False


def test_worktrees_share_the_flag(repo, tmp_path):
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "crunch/x")
    optin.enable(repo)
    assert optin.is_enabled(wt)


def test_hook_reports_enabled(repo):
    optin.enable(repo)
    payload = json.loads(run_hook(repo))
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "crunch is enabled" in payload["hookSpecificOutput"]["additionalContext"]


def test_hook_never_fails(tmp_path):
    assert run_hook(tmp_path / "missing") == ""
    out = io.StringIO()
    assert optin.session_start_hook(io.StringIO("not json"), out) == 0


def test_enable_outside_repo_raises(tmp_path):
    with pytest.raises(ValueError):
        optin.enable(tmp_path)


def test_install_hook_idempotent_and_preserves_settings(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "other"}]}]}}))
    assert optin.install_hook("/bin/crunch", settings) is True
    assert optin.install_hook("crunch", settings) is False
    data = json.loads(settings.read_text())
    assert data["model"] == "x"
    commands = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
    assert commands == ["other", "/bin/crunch hook session-start"]
    assert data["hooks"]["PreToolUse"] == [
        {"matcher": "Agent|Task", "hooks": [{"type": "command", "command": "/bin/crunch hook pre-agent"}]}]


def test_hook_command_is_shell_safe_on_windows():
    assert optin.hook_command(r"C:\Users\Ann Lee\.local\bin\crunch.EXE") == '"C:/Users/Ann Lee/.local/bin/crunch.EXE" hook session-start'
    assert optin.hook_command("/home/a/.local/bin/crunch") == "/home/a/.local/bin/crunch hook session-start"


def test_install_hook_recognises_windows_entry(tmp_path):
    settings = tmp_path / "settings.json"
    assert optin.install_hook(r"C:\Program Files\crunch.exe", settings) is True
    assert optin.install_hook("/usr/bin/crunch", settings) is False


def test_hook_reads_utf8_bytes(repo, tmp_path):
    optin.enable(repo)
    out = io.StringIO()
    optin.session_start_hook(io.BytesIO(json.dumps({"cwd": str(repo)}, ensure_ascii=False).encode()), out)
    assert "crunch is enabled" in out.getvalue()


def test_worktree_mode_precedence(repo, tmp_path):
    g = tmp_path / "cfg" / "worktree"
    assert optin.worktree_mode(repo, g) is True
    optin.set_worktree_mode(False, None, g)
    assert optin.worktree_mode(repo, g) is False
    optin.set_worktree_mode(True, repo, g)
    assert optin.worktree_mode(repo, g) is True
    optin.set_worktree_mode(None, repo, g)
    assert optin.worktree_mode(repo, g) is False


def test_hook_reports_worktree_mode(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(optin, "GLOBAL_WORKTREE_FILE", tmp_path / "w")
    optin.enable(repo)
    assert "Worktree mode is ON" in json.loads(run_hook(repo))["hookSpecificOutput"]["additionalContext"]
    optin.set_worktree_mode(False, repo)
    assert "Worktree mode is OFF" in json.loads(run_hook(repo))["hookSpecificOutput"]["additionalContext"]


def test_install_agent_links_and_refreshes(tmp_path):
    src = tmp_path / "src" / "crunch-driver.md"
    src.parent.mkdir()
    src.write_text("---\nname: crunch-driver\n---\n")
    agents = tmp_path / "agents"
    assert optin.install_agent(agents, src) == "linked"
    assert (agents / "crunch-driver.md").read_text() == src.read_text()
    assert optin.install_agent(agents, src) == "present"
    (agents / "crunch-driver.md").unlink()
    (agents / "crunch-driver.md").write_text("stale copy")
    assert optin.install_agent(agents, src) == "linked"
    assert optin.install_agent(agents, tmp_path / "nope.md") == "missing"
    assert optin.DRIVER_AGENT.exists()  # shipped in the repo next to the skill
