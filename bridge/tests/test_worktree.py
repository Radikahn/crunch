import io
import subprocess
import tarfile

from crunch_bridge import worktree


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def make_repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("node_modules/\n")
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("ignored")
    (tmp_path / "untracked.py").write_text("y = 2\n")
    git(tmp_path, "add", ".gitignore", "a.py")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return tmp_path


def test_pack_includes_untracked_and_skips_ignored(tmp_path):
    root = make_repo(tmp_path)
    packed = worktree.pack(worktree.toplevel(str(root)))
    with tarfile.open(fileobj=io.BytesIO(packed.archive), mode="r:gz") as tar:
        names = set(tar.getnames())
    assert names == {".gitignore", "a.py", "untracked.py"}


def test_apply_patch_roundtrip(tmp_path):
    root = make_repo(tmp_path)
    patch = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+z = 3\n"
    )
    res = worktree.apply_patch(root, patch, tmp_path / "saved.patch")
    assert res.ok, res.detail
    assert (root / "a.py").read_text() == "x = 2\n" and (root / "new.py").read_text() == "z = 3\n"
    again = worktree.apply_patch(root, patch, tmp_path / "saved2.patch")
    assert not again.ok and "saved2.patch" in again.detail


def tar_members(packed):
    with tarfile.open(fileobj=io.BytesIO(packed.archive), mode="r:gz") as tar:
        return {m.name: (m.mode, tar.extractfile(m).read() if m.isfile() else None) for m in tar.getmembers()}


def test_pack_uploads_crlf_checkout_as_lf_and_apply_restores_crlf(tmp_path):
    # What a Windows checkout with core.autocrlf=true looks like.
    root = make_repo(tmp_path)
    git(root, "config", "core.autocrlf", "true")
    (root / "a.py").write_bytes(b"x = 1\r\ny = 1\r\n")
    (root / "untracked.py").write_bytes(b"u = 1\r\n")
    (root / "blob.bin").write_bytes(b"\x00\x01\r\n\x02")
    members = tar_members(worktree.pack(worktree.toplevel(str(root))))
    assert members["a.py"][1] == b"x = 1\ny = 1\n"
    assert members["untracked.py"][1] == b"u = 1\n"
    assert members["blob.bin"][1] == b"\x00\x01\r\n\x02"  # binary is never touched

    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n x = 1\n-y = 1\n+y = 2\n"
    res = worktree.apply_patch(root, patch, tmp_path / "p.patch")
    assert res.ok, res.detail
    assert (root / "a.py").read_bytes() == b"x = 1\r\ny = 2\r\n"


def test_pack_keeps_crlf_when_git_does_not_convert(tmp_path):
    root = make_repo(tmp_path)
    (root / "win.bat").write_bytes(b"echo hi\r\n")  # untracked, no autocrlf, no attributes
    assert tar_members(worktree.pack(worktree.toplevel(str(root))))["win.bat"][1] == b"echo hi\r\n"


def test_pack_takes_modes_from_index_and_skips_index_symlinks(tmp_path):
    root = make_repo(tmp_path)
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "link").write_text("a.py")  # a symlink checked out as a file (core.symlinks=false)
    git(root, "add", "run.sh", "link")
    git(root, "update-index", "--chmod=+x", "run.sh")
    blob = subprocess.run(["git", "hash-object", "-w", "link"], cwd=root, capture_output=True, text=True).stdout.strip()
    git(root, "update-index", "--cacheinfo", f"120000,{blob},link")
    packed = worktree.pack(worktree.toplevel(str(root)))
    members = tar_members(packed)
    assert members["run.sh"][0] == 0o755 and members["a.py"][0] == 0o644
    assert "link" not in members and "link (symlink)" in packed.skipped


def test_apply_patch_saves_utf8_bytes_verbatim(tmp_path):
    root = make_repo(tmp_path)
    patch = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 'héllo ✓'\n"
    assert worktree.apply_patch(root, patch, tmp_path / "s.patch").ok
    assert (tmp_path / "s.patch").read_bytes() == patch.encode()


def test_task_worktree_lifecycle(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    project = make_repo(tmp_path)
    wt = worktree.create_task_worktree(project, "add-thing")
    assert wt == (project / ".crunch" / "add-thing").resolve()
    assert ".crunch/" in (project / ".git" / "info" / "exclude").read_text()
    assert worktree.create_task_worktree(project, "add-thing") == wt  # reused, not recreated
    base = worktree.head(wt)
    (wt / "a.py").write_text("x = 1\nx = 2\n")
    (wt / "new.py").write_text("a\nb\nc")
    stats = worktree.diff_stats(wt, base)
    assert (stats.files, stats.added, stats.deleted) == (2, 4, 0)
    assert not worktree.remove_task_worktree(wt)  # dirty: kept
    sha = worktree.commit_all(wt, "add thing")
    assert sha and worktree.commit_all(wt, "again") is None
    assert worktree.diff_stats(wt, base).added == 4  # committed work still counts against the base
    assert worktree.remove_task_worktree(wt) and not wt.exists()
    branches = subprocess.run(["git", "branch"], cwd=project, capture_output=True, text=True).stdout
    assert "crunch/add-thing" in branches
    try:
        worktree.create_task_worktree(project, "../escape")
    except ValueError:
        pass
    else:
        raise AssertionError("slug with a path must be refused")
