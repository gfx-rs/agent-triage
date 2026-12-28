import json
import runpy
from pathlib import Path

import pytest

from conftest import SLUG, add_pr, add_run, commit, output_value, pr_node
from triage import claude, config, document, git, github, output, store
from triage_mcp.server import Context

SCRIPT = Path(__file__).parents[3] / "scripts" / "compare_prompts.py"
FINDING = {"path": "a.rs", "line": 1, "title": "Lost", "text": "It fails.", "blocking": True}
FINDING |= {"confidence": "high"}


@pytest.fixture
def replay(cfg, db, work, monkeypatch, tmp_path):
    """Two `ok` runs, 1 with a finding and 2 with none, and a fake model that gives the finding.

    Return a function that runs the script on them, with more arguments. It returns the new runs by
    id, and the call of the model for each run by its input.
    """
    head = commit(work, "head")
    repo = cfg.repo(SLUG)
    schema = json.dumps(output.schema(repo, cfg.readable, []))
    diff = {"complete": True, "files": [], "omitted": [], "loc": {}, "changed": []}
    trees = json.dumps({"base": head, "head": head})
    for number, findings in ((1, [FINDING]), (2, [])):
        add_pr(db, number)
        doc = document.build(cfg, repo, pr_node(number=number), diff, {}, [], {}, {})
        values = {"output": json.dumps(output_value(findings=findings)), "cost_usd": 0.5}
        values |= {"input": document.message(doc), "schema": schema, "trees": trees}
        add_run(db, number, head=head, **values)
    calls = {}

    def run_model(system, message, schema, model, effort, server_args, *args, **limits):
        file = server_args[server_args.index("--context") + 1]
        tools = Context.load(Path(file).read_text())
        calls[tools.number] = message, tools
        value = output_value(findings=[FINDING])
        if "earlier" in schema["properties"]:
            value["earlier"] = {"1": {"status": "still_there", "reason": "r"}}
        return claude.Result(value, {}, "new-model", 0.25, 10)

    monkeypatch.setenv("GH_READ_TOKEN", "t")
    monkeypatch.setattr(config, "find", lambda: None)
    monkeypatch.setattr(config, "load", lambda path: cfg)
    monkeypatch.setattr(git, "mirror", lambda var, slug: work / ".git")
    monkeypatch.setattr(github, "pull_request", lambda *a: pr_node(headRefOid=head))
    monkeypatch.setattr(claude, "run", run_model)
    main = runpy.run_path(str(SCRIPT))["main"]
    # The handler of SIGTERM is of the whole process.
    monkeypatch.setattr("signal.signal", lambda *a: None)

    def call(*args):
        new = tmp_path / "new.sqlite"
        main([str(store.path(cfg)), str(new), "2", "1", "--at-once", "2", *args])
        rows = store.read_only(new).execute("SELECT * FROM run").fetchall()
        return {r["id"]: r for r in rows}, calls

    return call


def test_a_replay_has_the_same_input_and_leaves_the_old_database(replay, db, capsys):
    before = list(db.iterdump())
    rows, calls = replay()
    assert list(db.iterdump()) == before
    for old in db.execute("SELECT * FROM run"):
        new = rows[old["id"]]
        assert new["input"] == old["input"] == calls[old["number"]][0]
        assert (new["status"], new["model"], new["cost_usd"]) == ("ok", "new-model", 0.25)
        assert new["system_prompt"].startswith("Triage the PR.")
        assert calls[old["number"]][1].trees["head"].commit == old["head_sha"]
    lines = [" ".join(x.split()) for x in capsys.readouterr().out.splitlines()]
    assert lines[0] == "run findings blocking cost in $"
    assert sorted(lines[1:3]) == [
        "o/r#1 run 1 1 -> 1 1 -> 1 0.5 -> 0.25",
        "o/r#2 run 2 0 -> 1 0 -> 1 0.5 -> 0.25",
    ]
    assert lines[3:] == ["2 runs 1 -> 2 1 -> 2 1 -> 0.5"]
    with pytest.raises(SystemExit, match="exists"):
        replay()


def test_with_earlier_a_run_gets_its_own_findings(replay):
    rows, calls = replay("--earlier")
    section = "===== triage:earlier-finding "
    assert [calls[n][0].count(section) for n in (1, 2)] == [1, 0]
    assert calls[1][0].endswith("Lost\nIt fails.\n" + document.END)
    assert json.loads(rows[1]["output"])["earlier"]["1"]["status"] == "still_there"


def test_a_failed_replay_does_not_stop_the_others(replay, monkeypatch, capsys):
    good = claude.run

    def run_model(system, message, *args, **limits):
        if '"number": 1,' in message:
            raise claude.TaskError("Claude process timed out")
        return good(system, message, *args, **limits)

    monkeypatch.setattr(claude, "run", run_model)
    rows, _ = replay()
    assert (rows[1]["status"], rows[2]["status"]) == ("failed", "ok")
    assert "failed: TaskError('Claude process timed out')" in capsys.readouterr().out
