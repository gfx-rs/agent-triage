import json
import os
import signal
import sqlite3
import subprocess
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from conftest import SLUG, add_pr, add_run, add_usage, make_repo, output_value, pr_node
from triage import (
    assigner,
    classify,
    claude,
    cli,
    config,
    daemon,
    docs,
    document,
    facts,
    github,
    github_app,
    sandbox,
    service,
    store,
    usage,
)


@pytest.fixture
def calls(cfg, db, monkeypatch):
    """Fake the config, the token, GitHub and each command. Return the calls of the commands."""
    made = []
    monkeypatch.setattr(config, "find", lambda: cfg.root / "config" / "triage.toml")
    monkeypatch.setattr(config, "load", lambda path: cfg)
    monkeypatch.setattr(github, "token", lambda: "own-token")
    monkeypatch.setattr(github, "Client", lambda token: f"client {token()}")
    monkeypatch.setattr(github, "Writer", lambda token: SimpleNamespace(token=token and token()))
    monkeypatch.setenv("GH_READ_TOKEN", "read-token")
    for name in ("TRIAGE_APP_CLIENT_ID", "TRIAGE_APP_KEY_FILE", *cli.SECRETS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(docs, "build", lambda cfg: made.append("docs"))
    monkeypatch.setattr(
        daemon,
        "poll",
        lambda db, cfg, client, token, writer, max_runs, parallel: made.append(
            ("poll", client, token(), writer.token, max_runs, parallel)
        ),
    )
    return made


def test_the_lock_allows_one_holder(cfg):
    with cli._lock(cfg), pytest.raises(SystemExit, match="another"):
        cli._lock(cfg)
    cli._lock(cfg).close()


@pytest.mark.parametrize(
    "argv,call",
    [
        (["poll"], ("poll", "client read-token", "read-token", None, None, None)),
        (["poll", "--max-runs", "5"], ("poll", "client read-token", "read-token", None, 5, None)),
        (
            ["poll", "--max-concurrent-runs", "16"],
            ("poll", "client read-token", "read-token", None, None, 16),
        ),
    ],
)
def test_poll(db, calls, argv, call):
    add_pr(db)
    running = add_run(db, status="running")
    cli.main(argv)
    assert calls == [call]
    # Each command that takes the lock ends the runs of a process that stopped.
    assert store.runs(db, SLUG, 1)[0]["id"] == running
    assert store.runs(db, SLUG, 1)[0]["error"] == "interrupted"


def test_a_stopped_command_interrupts_its_runs(db, calls, monkeypatch):
    add_pr(db)

    def poll(*args):
        add_run(db, status="running")
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon, "poll", poll)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["poll"])
    [run] = store.runs(db, SLUG, 1)
    assert (run["status"], run["error"]) == ("failed", "interrupted")


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_stops_a_command_as_ctrl_c_does(db, calls, monkeypatch, name):
    sent = getattr(signal, name)
    monkeypatch.setattr(daemon, "poll", lambda *args: os.kill(os.getpid(), sent))
    old = signal.signal(sent, signal.SIG_DFL)
    try:
        with pytest.raises(KeyboardInterrupt):
            cli.main(["poll"])
        # With `nohup`, the signal stays ignored.
        signal.signal(sent, signal.SIG_IGN)
        cli.main(["poll"])
    finally:
        signal.signal(sent, old)


def test_max_runs_refuses_a_negative_count(calls, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["poll", "--max-runs", "-1"])
    assert e.value.code == 2 and "--max-runs: must be 0 or more" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("value", ["0", "17", "x"])
def test_max_concurrent_runs_flag_is_1_to_16(calls, capsys, value):
    with pytest.raises(SystemExit) as e:
        cli.main(["poll", "--max-concurrent-runs", value])
    assert e.value.code == 2 and "--max-concurrent-runs" in capsys.readouterr().err
    assert calls == []


def test_commands_wait_for_the_lock(cfg, calls):
    with cli._lock(cfg):
        for argv in (
            ["poll"],
            ["serve", "--dev-login", "eve"],
            ["work"],
            ["run", SLUG, "1"],
        ):
            with pytest.raises(SystemExit, match="another"):
                cli.main(argv)
    assert calls == []


def test_the_tokens_of_a_github_app_replace_the_others(calls, monkeypatch, caplog):
    asked = []

    def tokens(slugs, key):
        asked.append((slugs, key))
        return (lambda: "app-read"), (lambda: "app-write")

    monkeypatch.setattr(github_app, "tokens", tokens)
    monkeypatch.setattr(github, "token", None)
    monkeypatch.setenv("TRIAGE_APP_KEY", "the-key")
    cli.main(["poll"])
    # Only the writer gets the token that can write.
    assert calls == [("poll", "client app-read", "app-read", "app-write", None, None)]
    assert asked == [([SLUG], "the-key")]
    assert "GH_READ_TOKEN" not in caplog.text


def test_with_no_read_token_the_reads_and_the_tools_get_the_own_token(calls, monkeypatch, caplog):
    monkeypatch.delenv("GH_READ_TOKEN")
    cli.main(["poll"])
    assert calls == [("poll", "client own-token", "own-token", None, None, None)]
    assert "GH_READ_TOKEN is not set" in caplog.text


def test_no_child_process_gets_a_secret(cfg, calls, monkeypatch):
    names = ("TRIAGE_APP_KEY", "TRIAGE_OAUTH_CLIENT_SECRET", "TRIAGE_SESSION_SECRET")
    names += ("TRIAGE_WEBHOOK_SECRET", "CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setattr(claude, "login_token", "")
    assert set(cli.SECRETS) == set(names)
    code = "import os; print(*os.environ)"
    children = []

    def child(*args, **kwargs):
        """Start a process that inherits the environment, as `usage.read` does."""
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        children.append(run.stdout.split())

    # The first steps of the start and each command.
    monkeypatch.setattr(config, "load", lambda path: child() or cfg)
    monkeypatch.setattr(docs, "build", child)
    monkeypatch.setattr(daemon, "poll", child)
    monkeypatch.setattr(service, "serve", child)
    monkeypatch.setattr(service, "work", child)
    monkeypatch.setattr(sandbox, "check", child)
    monkeypatch.setattr(github_app, "tokens", lambda slugs, key: None)
    for argv in (["docs"], ["poll"], ["serve"], ["work"], ["web"]):
        for name in names:
            monkeypatch.setenv(name, f"secret-{name:_<40}")
        cli.main(argv)
    assert claude.login_token == f"secret-{'CLAUDE_CODE_OAUTH_TOKEN':_<40}"
    assert len(children) == 11
    for found in children:
        assert "GH_READ_TOKEN" in found and not set(names) & set(found)


def test_serve(cfg, calls, monkeypatch):
    monkeypatch.setattr(service, "serve", lambda *args: calls.append(args))
    monkeypatch.setattr(service, "run_loop", lambda *args: calls.append(args))
    monkeypatch.setattr(service, "run_push", lambda *args: calls.append(args))
    monkeypatch.setattr(service, "run_refresh", lambda *args: calls.append(args))
    monkeypatch.setattr(service, "run_watch", lambda *args: calls.append(args))
    argv = ["serve", "--dev-login", "EVE", "--host", "0.0.0.0", "--port", "1"]
    cli.main(argv)
    [(app, host, port, (wake, wake_push), loops)] = calls
    assert (host, port) == ("0.0.0.0", 1)
    state = app.app.state
    assert (state.dev_login, state.can_write) == ("eve", False)
    # Only the loops get a client, and only two of them the `Writer`.
    assert not any(hasattr(value, "token") for value in state._state.values())
    assert "client read-token" not in state._state.values()
    assert list(loops) == ["daemon", "push", "refresh", "watch"]
    for loop in loops.values():
        loop()
    _, client, token, writer, *events = calls[1]
    assert (client, token(), writer.token) == ("client read-token", "read-token", None)
    assert events == [wake, wake_push]
    assert calls[2] == (cfg, client, writer, wake_push)
    assert calls[3] == (cfg, client, wake_push)
    assert calls[4] == (cfg, wake, wake_push)


def test_work_has_the_loops_and_no_web_ui(cfg, calls, monkeypatch):
    monkeypatch.setattr(service, "work", lambda *args: calls.append(args))
    monkeypatch.setattr(sandbox, "check", lambda cfg: calls.append("sandbox"))
    monkeypatch.setattr(cli, "create_app", None)
    cli.main(["work"])
    sandboxed, ((wake, wake_push), loops) = calls
    assert sandboxed == "sandbox"
    assert list(loops) == ["daemon", "push", "refresh", "watch"]
    given, *_, wake_run, wake_loop = loops["daemon"].args
    assert (wake_run, wake_loop) == (wake, wake_push)
    # Only the worker makes the runs of a server.
    assert given.hardened and not cfg.hardened


def test_web_has_no_loop_no_key_no_token_and_no_lock(cfg, db, calls, monkeypatch):
    monkeypatch.setattr(service, "serve", lambda *args: calls.append(args))
    monkeypatch.setattr(github_app, "tokens", None)
    for name in ("Writer", "Client", "token"):
        monkeypatch.setattr(github, name, None)
    monkeypatch.delenv("GH_READ_TOKEN")
    monkeypatch.setenv("TRIAGE_APP_CLIENT_ID", "id")
    add_pr(db)
    add_run(db, status="running")
    with cli._lock(cfg):
        cli.main(["web", "--dev-login", "eve"])
    [(app, host, port, wakes, loops)] = calls
    assert (host, port, wakes, loops) == ("127.0.0.1", 8000, (), {})
    # The variable tells that the worker can write.
    assert app.app.state.can_write
    assert store.runs(db, SLUG, 1)[0]["status"] == "running"


def test_web_refuses_a_database_of_another_version(cfg, db, calls):
    for version in (0, len(store.STEPS) + 1):
        db.execute(f"PRAGMA user_version = {version}")
        with pytest.raises(SystemExit, match=f"schema version {version}"):
            cli.main(["web", "--dev-login", "eve"])
        assert store.version(db) == version
    for f in cfg.var.glob("triage.sqlite*"):
        f.unlink()
    with pytest.raises(SystemExit, match="schema version 0"):
        cli.main(["web", "--dev-login", "eve"])
    assert not store.path(cfg).exists()


def test_no_variable_turns_dev_login_on(calls, monkeypatch):
    monkeypatch.setattr(service, "serve", lambda *args: calls.append(args))
    with pytest.raises(SystemExit, match="TRIAGE_SESSION_SECRET"):
        cli.main(["serve"])
    monkeypatch.setenv("TRIAGE_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("TRIAGE_OAUTH_CLIENT_SECRET", "client-secret")
    for name in ("TRIAGE_DEV_LOGIN", "TRIAGE_DEV", "DEV_LOGIN", "DEV"):
        monkeypatch.setenv(name, "eve")
    cli.main(["serve"])
    [(app, host, *_)] = calls
    assert app.app.state.dev_login is None and host == "127.0.0.1"
    client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 1))
    assert client.get("/queue").status_code == 404


def test_run(cfg, db, calls, monkeypatch, capsys):
    add_pr(db)
    labels = {"new": ["bug"], "applied": False}
    run_id = add_run(db, output=json.dumps(output_value()), labels=json.dumps(labels))
    given = []
    # The usage is read before the limits are checked. The fake read keeps the row.
    monkeypatch.setattr(usage, "update", lambda db, last: given.append("usage"))
    monkeypatch.setattr(
        facts, "refresh_pr", lambda db, cfg, client, slug, n: given.append("refresh") or n == 1
    )

    def run(db, cfg, client, token, writer, slug, number, trigger):
        given.append((client, token(), writer.token, slug, number, trigger))
        return run_id

    monkeypatch.setattr(classify, "run", run)
    cli.main(["run", SLUG, "1"])
    read = ("client read-token", "read-token", None)
    assert given == ["usage", "refresh", (*read, SLUG, 1, "manual")]
    out = json.loads(capsys.readouterr().out)
    assert out == {"run": run_id, "output": output_value(), "labels": labels}
    with pytest.raises(SystemExit, match="does not exist"):
        cli.main(["run", SLUG, "2"])
    # A manual run waits for the usage limits too.
    assigner.init(db, cfg)
    add_usage(db, session=100, read_at=store.now(), resets_at=None)
    given.clear()
    with pytest.raises(SystemExit, match="runs held at the usage limits: Session 100%"):
        cli.main(["run", SLUG, "1"])
    assert given == ["usage"]
    # An old read that holds the runs of a poll does not stop it, and the runs a day do not either.
    now = store.now()
    resets_at = store.ts(now + timedelta(days=1))
    add_usage(db, session=100, read_at=now - timedelta(minutes=31), resets_at=resets_at)
    assert store.usage_holds(db, now)
    assigner.set_settings(db, {"max_runs_per_day": 0}, "alice")
    assert store.day_runs(db, now)["held"]
    cli.main(["run", SLUG, "1"])
    assert given[-1] == (*read, SLUG, 1, "manual")


def test_dry_run_prints_the_exact_prompt_and_message(cfg, db, calls, monkeypatch, capsys):
    diff = {"complete": True, "files": [], "omitted": [], "loc": {}, "changed": []}
    doc = document.build(cfg, make_repo(), pr_node(), diff, {}, [], {}, {})
    given = []

    def prepare(db, cfg, client, slug, n, draft):
        # Like a `manual` run, a dry run takes a draft.
        assert draft
        given.append(store.open_files(db, slug))
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM run")
        return {"doc": doc}

    monkeypatch.setattr(classify, "prepare", prepare)
    add_pr(db)
    add_run(db, status="running")
    # It takes no lock and opens the database read-only, so it runs beside the service.
    with cli._lock(cfg):
        cli.main(["run", SLUG, "1", "--dry-run"])
    assert [r["status"] for r in store.runs(db, SLUG, 1)] == ["running"]
    assert [[p["number"] for p in prs] for prs in given] == [[1]]
    system = classify.system_prompt(cfg, cfg.repo(SLUG))
    expected = f"# System prompt\n\n{system}\n\n# User message\n\n{document.message(doc)}\n"
    assert capsys.readouterr().out == expected


def test_dry_run_with_no_database_has_no_overlap(cfg, calls, monkeypatch):
    # The fixture `calls` makes the database.
    for f in cfg.var.glob("triage.sqlite*"):
        f.unlink()
    given = []
    monkeypatch.setattr(
        classify, "prepare", lambda db, *args, **kw: given.append(db) or {"doc": None}
    )
    monkeypatch.setattr(document, "message", lambda doc: "")
    cli.main(["run", SLUG, "1", "--dry-run"])
    assert given == [None] and not store.path(cfg).exists()


def test_labels_prints_the_differences(cfg, calls, monkeypatch, capsys):
    a, same, gone = (config.Tag(x, f"New {x}.") for x in ("a", "same", "gone"))
    virtual = config.Tag("v", "Virtual.", field="webgpu.true", virtual=True)
    monkeypatch.setattr(cfg, "repos", [config.Repo("o/r", tags=[a, same, gone, virtual])])
    found = [
        {"id": "1", "name": "A", "color": "x", "description": None},
        {"id": "2", "name": "same", "color": "x", "description": "New same."},
        {"id": "3", "name": "v", "color": "x", "description": "Old"},
        {"id": "4", "name": "other", "color": "x", "description": "Old"},
    ]
    monkeypatch.setattr(github, "labels", lambda client, slug: found)
    cli.main(["labels"])
    assert capsys.readouterr().out == "o/r: a\n- \n+ New a.\no/r: gone: not on GitHub\n"


def test_docs_takes_no_token_and_no_lock(cfg, calls, monkeypatch):
    monkeypatch.setattr(github, "token", None)
    with cli._lock(cfg):
        cli.main(["docs"])
    assert calls == ["docs"]
