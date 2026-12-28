"""Tests of the sandbox of the tools. Those that start it need Linux with `bwrap`: CI has both."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import SLUG, commit, git
from triage import claude, sandbox, store
from triage_mcp.server import Context, Tree

linux = pytest.mark.skipif(sys.platform != "linux", reason="bwrap is only on Linux")


@pytest.fixture
def mirror(cfg, work) -> Path:
    """A bare mirror in `var/git` with one commit, which has the file `a.rs`."""
    (work / "a.rs").write_text("fn a() {}\n")
    commit(work, "a")
    path = cfg.var / "git" / "o-r.git"
    git(work, "clone", "-q", "--bare", str(work), str(path))
    return path


def inside(cfg, directory: Path, code: str, *args: str) -> str:
    """The output of the Python `code` in the sandbox."""
    cmd = [*sandbox.prefix(cfg, directory), sys.executable, "-I", "-c", code, *args]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("in_sandbox", [False, pytest.param(True, marks=linux)])
def test_the_server_answers(cfg, mirror, tmp_path, in_sandbox):
    directory = tmp_path / "run"
    directory.mkdir()
    tree = Tree(mirror, git(mirror, "rev-parse", "HEAD"))
    trees = {"base": tree, "head": tree}
    context = Context(SLUG, 1, [SLUG], trees, {}, str(cfg.var / "docs"), [])
    (directory / "context.json").write_text(context.dump())
    args = ["--context", str(directory / "context.json"), "--trace", str(directory / "trace")]
    prefix = sandbox.prefix(cfg, directory) if in_sandbox else ()
    config = claude.server_config([*args, "--limit", "9"], "token", prefix)
    server = config["mcpServers"][claude.SERVER]
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
    hello["clientInfo"] = {"name": "test", "version": "1"}
    call = {"name": "read_file", "arguments": {"tree": "head", "path": "a.rs"}}
    with subprocess.Popen(
        [server["command"], *server["args"]],
        env={"PATH": os.environ["PATH"]} | server["env"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        for n, method, params in (
            (1, "initialize", hello),
            (None, "notifications/initialized", {}),
            (2, "tools/call", call),
        ):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            message |= {"id": n} if n else {}
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
            if n:
                answer = json.loads(process.stdout.readline())
        process.stdin.close()
    assert answer["id"] == 2 and "fn a() {}" in answer["result"]["content"][0]["text"]
    assert json.loads((directory / "trace").read_text())["tool"] == "read_file"


@linux
def test_the_sandbox_hides_all_other_files_and_processes(cfg, db, mirror, tmp_path, monkeypatch):
    monkeypatch.setenv(claude.LOGIN_VARIABLE, "login-secret")
    directory = tmp_path / "run"
    directory.mkdir()
    code = """
import json, os, sys
from pathlib import Path
def fails(action):
    try:
        action()
    except OSError:
        return True
database, mirror, directory, pid = sys.argv[1:]
(Path(directory) / "trace").write_text("x")
print(json.dumps({
    "root": os.listdir("/"),
    "database": os.path.exists(database),
    "env": "login-secret" in str(os.environ),
    "read only": fails(lambda: (Path(mirror) / "config").write_text("x")),
    "no signal": fails(lambda: os.kill(int(pid), 0)),
}))
"""
    args = (store.path(cfg), mirror, directory, os.getpid())
    found = json.loads(inside(cfg, directory, code, *map(str, args)))
    assert not {"proc", "run", "sys", "boot"} & set(found.pop("root"))
    assert found.pop("read only") and found.pop("no signal")
    assert not found.pop("database") and not found.pop("env")
    assert (directory / "trace").read_text() == "x"


@linux
def test_check_finds_a_visible_secret(cfg, db, tmp_path, monkeypatch):
    sandbox.check(cfg)
    key = cfg.var / "git" / "key.pem"
    key.parent.mkdir()
    key.write_text("key")
    monkeypatch.setenv("TRIAGE_APP_KEY_FILE", str(key))
    with pytest.raises(SystemExit, match="visible.*key.pem"):
        sandbox.check(cfg)


def test_check_refuses_a_machine_with_no_bwrap(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SystemExit, match="the sandbox of the tools does not work: .*bwrap"):
        sandbox.check(cfg)
