import hashlib
import io
import tarfile
from pathlib import Path

import httpx
import pytest

from crunch_bridge import config, upgrade


def make_tar(members: dict[str, bytes], top: str = "crunch") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            ti = tarfile.TarInfo(f"{top}/{name}" if top else name)
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def ver(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:12]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("CRUNCH_UPDATE_URL",):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.toml")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "SRC_DIR", tmp_path / "data" / "src")
    calls = []
    monkeypatch.setattr(upgrade.subprocess, "run", lambda args, **kw: calls.append(args) or type("R", (), {"returncode": 0, "stderr": ""})())
    monkeypatch.setattr(upgrade.shutil, "which", lambda name: f"/bin/{name}")
    return type("Env", (), {"calls": calls, "tmp": tmp_path})


def serve(monkeypatch, tarball: bytes, version: str | None = None):
    version = version or ver(tarball)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/version":
            return httpx.Response(200, json={"version": version})
        if request.url.path == "/crunch.tar.gz":
            return httpx.Response(200, content=tarball)
        return httpx.Response(404)

    real = httpx.Client
    monkeypatch.setattr(upgrade.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


def install_old(src: Path, version="aaaaaaaaaaaa"):
    src.mkdir(parents=True)
    (src / "VERSION").write_text(version)
    (src / "old.txt").write_text("old")


def test_update_url_env_beats_file_and_strips_slash(env, monkeypatch):
    config.CONFIG_FILE.write_text('update_url = "http://file:1/"\n')
    assert config.update_url() == "http://file:1"
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://env:2/")
    assert config.update_url() == "http://env:2"


def test_no_update_url(env, capsys):
    assert upgrade.run() == 1
    assert "no update server configured" in capsys.readouterr().err


def test_src_missing(env, monkeypatch, capsys):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    assert upgrade.run() == 1
    assert "not managed" in capsys.readouterr().err


def test_up_to_date(env, monkeypatch, capsys):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    tb = make_tar({"bridge/pyproject.toml": b"x"})
    serve(monkeypatch, tb)
    install_old(config.SRC_DIR, ver(tb))
    assert upgrade.run() == 0
    assert "up to date" in capsys.readouterr().out
    assert env.calls == []


def test_check_only_changes_nothing(env, monkeypatch, capsys):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    tb = make_tar({"bridge/pyproject.toml": b"x"})
    serve(monkeypatch, tb)
    install_old(config.SRC_DIR)
    assert upgrade.run(check_only=True) == 0
    assert "update available: aaaaaaaaaaaa -> " + ver(tb) in capsys.readouterr().out
    assert (config.SRC_DIR / "old.txt").exists() and env.calls == []


def test_upgrade_replaces_install(env, monkeypatch, capsys):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    tb = make_tar({"bridge/pyproject.toml": b"x", "skill/crunch/SKILL.md": b"s"})
    serve(monkeypatch, tb)
    install_old(config.SRC_DIR)
    assert upgrade.run() == 0
    assert (config.SRC_DIR / "VERSION").read_text() == ver(tb)
    assert (config.SRC_DIR / "skill/crunch/SKILL.md").read_bytes() == b"s"
    assert not (config.SRC_DIR / "old.txt").exists()
    assert not (config.DATA_DIR / "src.old").exists()
    assert ["uv", "tool", "install", "--force", "--editable", str(config.SRC_DIR / "bridge")] in env.calls
    assert "upgraded aaaaaaaaaaaa -> " in capsys.readouterr().out


def test_sha_mismatch_keeps_old(env, monkeypatch):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    serve(monkeypatch, make_tar({"a": b"1"}), version="bbbbbbbbbbbb")
    install_old(config.SRC_DIR)
    assert upgrade.run() == 1
    assert (config.SRC_DIR / "old.txt").exists()


@pytest.mark.parametrize("members,top", [({"../evil": b"x"}, "crunch"), ({"a": b"x"}, "other")])
def test_malicious_tarball_rejected(env, monkeypatch, members, top):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://u")
    tb = make_tar(members, top)
    serve(monkeypatch, tb)
    install_old(config.SRC_DIR)
    assert upgrade.run() == 1
    assert (config.SRC_DIR / "old.txt").exists()
    assert not (env.tmp / "evil").exists()
    assert env.calls == []


def test_unreachable_server(env, monkeypatch, capsys):
    monkeypatch.setenv("CRUNCH_UPDATE_URL", "http://127.0.0.1:1")
    install_old(config.SRC_DIR)
    assert upgrade.run() == 1
    assert "cannot reach update server" in capsys.readouterr().err
