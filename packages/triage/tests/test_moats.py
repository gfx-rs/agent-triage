"""Tests of the safety moats of DESIGN.md that the other tests do not cover."""

import ast
import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

import triage
from triage import claude, crates, git
from triage_mcp import git as mcp_git
from triage_mcp import server as tools


def test_claude_allows_exactly_the_tools_of_the_server(tmp_path):
    context = tools.Context(
        slug="o/r",
        number=1,
        readable=["o/r"],
        trees={"base": tools.Tree(tmp_path, "b"), "head": tools.Tree(tmp_path, "h")},
        checks={},
        store=str(tmp_path / "none"),
        docs=[],
    )
    app = tools.server(context, SimpleNamespace(), tmp_path / "trace", 1)
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert names == set(claude.TOOLS)


def test_the_server_config_is_isolated():
    config = claude.server_config(["--limit", "1"], "token")["mcpServers"][claude.SERVER]
    assert config["args"][:3] == ["-I", "-m", "triage_mcp.server"]
    assert config["env"] == {"GH_TOKEN": "token"}


def test_git_has_no_command_that_makes_a_working_tree():
    # Each git command is a text constant of these modules, so a command that writes files
    # of a PR to disk shows here.
    banned = {"checkout", "switch", "restore", "worktree", "clone", "reset", "stash", "apply", "am"}
    banned |= {"merge", "rebase", "cherry-pick", "--work-tree", "GIT_WORK_TREE", "core.worktree"}
    for module in (mcp_git, git, crates):
        tree = ast.parse(inspect.getsource(module))
        texts = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)}
        assert not {t for t in texts if isinstance(t, str) and t.split("=")[0] in banned}
    for function in (git.fetch, crates.tree):
        assert "--bare" in inspect.getsource(function)


def test_only_the_writer_sends_a_mutation():
    # Each query is a text constant, so a write in another place shows here.
    found = []
    for path in Path(triage.__file__).parent.rglob("*.py"):
        for top in ast.parse(path.read_text()).body:
            texts = [n.value for n in ast.walk(top) if isinstance(n, ast.Constant)]
            if any(isinstance(t, str) and t.lstrip().startswith("mutation") for t in texts):
                found.append((path.name, getattr(top, "name", None)))
    assert found == [("github.py", "Writer")]


def test_only_the_writer_sends_a_rest_write():
    # The app gets its tokens and the web UI makes its login with a POST too.
    found = set()
    for path in Path(triage.__file__).parent.rglob("*.py"):
        for top in ast.parse(path.read_text()).body:
            calls = [n.func for n in ast.walk(top) if isinstance(n, ast.Call)]
            names = {f.attr for f in calls if isinstance(f, ast.Attribute)}
            if names & {"post", "put", "patch", "delete", "request", "send", "build_request"}:
                found.add((path.name, getattr(top, "name", None)))
    assert found == {("github.py", "Writer"), ("github_app.py", "AppToken"), ("auth.py", "http")}


def test_the_web_ui_names_no_model_and_no_github_client():
    allowed = {"activity", "assigner", "config", "patch", "posting", "run_queue", "store"}
    for path in (Path(triage.__file__).parent / "web").glob("*.py"):
        text = path.read_text()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ImportFrom) and node.level == 2:
                names = {node.module.split(".")[0]} if node.module else {a.name for a in node.names}
                assert names <= allowed, path
        assert "Writer" not in text, path
