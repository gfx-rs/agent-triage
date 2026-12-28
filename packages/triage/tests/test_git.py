import os
import signal
import subprocess
import threading

import pytest

from conftest import commit
from triage import claude, git


def test_a_second_holder_of_the_mirror_lock_waits(tmp_path):
    mirror = tmp_path / "git" / "o-r.git"
    got = threading.Event()

    def second():
        with git.locked(mirror):
            got.set()

    with git.locked(mirror):
        thread = threading.Thread(target=second)
        thread.start()
        assert not got.wait(0.05)
    assert got.wait(5)
    thread.join()


def test_a_stale_lock_file_of_git_goes(tmp_path, work):
    commit(work, "a")
    mirror, spec = tmp_path / "o-r.git", "+refs/heads/trunk:refs/base"
    git.fetch(mirror, str(work), [spec])
    new = commit(work, "b")
    lock = mirror / "refs" / "base.lock"
    lock.touch()
    with git.locked(mirror), pytest.raises(subprocess.SubprocessError, match="base.lock"):
        git.fetch(mirror, str(work), [spec])
    os.utime(lock, (0, 0))
    with git.locked(mirror):
        git.fetch(mirror, str(work), [spec])
    assert git.resolve(mirror, "refs/base") == new


@pytest.mark.parametrize(
    "code,stop,error",
    [
        (-signal.SIGINT, False, claude.Stopped),
        (1, True, claude.Stopped),
        (1, False, subprocess.SubprocessError),
    ],
)
def test_only_a_fetch_that_ctrl_c_stopped_raises_stopped(tmp_path, monkeypatch, code, stop, error):
    """A fetch that dies from SIGINT, or fails while `claude.STOP` is set, raises `Stopped`."""

    def run(git_dir, *args, **kwargs):
        if args[0] == "fetch":
            raise subprocess.CalledProcessError(code, ["git", "fetch"], stderr=b"fatal: no ref\n")

    monkeypatch.setattr(git, "run", run)
    monkeypatch.setattr(claude, "STOP", threading.Event())
    if stop:
        claude.STOP.set()
    text = "git fetch: fatal: no ref" if error is subprocess.SubprocessError else None
    with pytest.raises(error, match=text):
        git.fetch(tmp_path / "o-r.git", "https://github.com/o/r.git", [])
