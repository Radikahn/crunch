"""The CLI's help screens, usage errors and generated shell completions."""

import shutil
import subprocess

import pytest

from crunch_bridge import cli, completions


@pytest.fixture
def parser():
    return cli.build_parser()


def visible(parser):
    return list(parser.visible_subcommands())


def test_root_help_groups_every_visible_command(parser, capsys):
    parser.print_help()
    out = capsys.readouterr().out
    for heading in ("Usage", "Repository", "Observe", "Setup", "Options"):
        assert heading in out
    for name in visible(parser):
        assert name in out
    assert "Claude Code hook entry points" not in out  # the internal `hook` command stays hidden


def test_subcommand_help_shows_arguments_and_examples(parser, capsys):
    with pytest.raises(SystemExit) as e:
        parser.parse_args(["worktree", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "crunch worktree [on|off|default] [options]" in out
    assert "--all-repos" in out and "Examples" in out


def test_no_args_prints_help(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 0
    assert "Repository" in capsys.readouterr().out


def test_unknown_command_suggests_closest(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["enabel"])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "unknown command" in err and "crunch enable" in err


def test_bad_flag_points_at_subcommand_help(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["watch", "--bogus"])
    assert e.value.code == 2
    assert "crunch watch --help" in capsys.readouterr().err


@pytest.mark.parametrize("shell", completions.SHELLS)
def test_completions_cover_the_tree(parser, shell):
    script = completions.generate(shell, parser)
    for name in visible(parser):
        assert name in script
    for flag in ("--all-repos", "--raw", "--summarize", "--install"):
        assert (f"-l {flag[2:]}" if shell == "fish" else flag) in script
    assert "--refresh" not in script          # hidden flag
    assert "session-start" not in script      # hidden command
    assert "on off default" in script         # choices


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
def test_completion_script_parses(parser, shell, tmp_path):
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} not installed")
    f = tmp_path / f"crunch.{shell}"
    f.write_text(completions.generate(shell, parser))
    r = subprocess.run([exe, "-n", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_bash_completion_behaviour(parser, tmp_path):
    if not shutil.which("bash"):
        pytest.skip("bash not installed")
    f = tmp_path / "crunch.bash"
    f.write_text(completions.generate("bash", parser))
    probe = f"""
source {f}
t() {{ COMP_WORDS=("$@"); COMP_CWORD=$((${{#COMP_WORDS[@]}}-1)); COMPREPLY=(); _crunch; echo "${{COMPREPLY[*]}}"; }}
t crunch wo
t crunch worktree ''
t crunch worktree --a
t crunch completions ''
"""
    lines = subprocess.run(["bash", "-c", probe], capture_output=True, text=True).stdout.splitlines()
    assert lines == ["worktree", "on off default", "--all-repos", "bash zsh fish"]


def test_install_and_refresh(parser, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    path = completions.install("zsh", parser)
    assert path == tmp_path / ".zfunc" / "_crunch" and path.read_text().startswith("#compdef crunch")
    path.write_text(path.read_text() + "# stale\n")
    assert completions.refresh(parser) == [path]  # rewrites what is installed ...
    assert "# stale" not in path.read_text()
    assert not completions.install_path("bash").exists()  # ... and installs nothing new
    assert completions.zsh_needs_fpath(path.parent)
    (tmp_path / ".zshrc").write_text("fpath=(~/.zfunc $fpath)\n")
    assert not completions.zsh_needs_fpath(path.parent)
