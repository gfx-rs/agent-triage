"""Tests of the service: the server in the main thread, the loops, and the stop of all."""

import functools
import json
import logging
import multiprocessing
import os
import signal
import sqlite3
import threading
import time

import pytest

from conftest import SLUG, add_pr, add_run, output_value
from triage import (
    activity,
    assigner,
    classify,
    claude,
    cli,
    config,
    daemon,
    docs,
    facts,
    github,
    posting,
    push,
    service,
    store,
    usage,
)

# The longest wait of a test. A broken build fails at it and does not hang.
WAIT = 10


@pytest.fixture(autouse=True)
def signals():
    """Give each signal its handler back, and make each stop the test as in `cli.main`."""
    old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    cli._stop_on_signals()
    yield
    for s, handler in old.items():
        signal.signal(s, handler)


@pytest.fixture
def app():
    """An app that sets `app.up` when the server has its signal handlers."""

    async def app(scope, receive, send):
        while scope["type"] == "lifespan":
            step = (await receive())["type"]
            app.up.set()
            await send({"type": f"{step}.complete"})
            if step == "lifespan.shutdown":
                return

    app.up = threading.Event()
    return app


def stop(app, sent=signal.SIGINT) -> None:
    """Send a signal to this process when the server runs."""
    assert app.up.wait(WAIT)
    os.kill(os.getpid(), sent)


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_signal_stops_the_server_and_the_runs(cfg, db, app, monkeypatch, caplog, name):
    caplog.set_level(logging.INFO)
    add_pr(db)
    monkeypatch.setattr(config, "find", lambda: None)
    monkeypatch.setattr(config, "load", lambda path: cfg)
    monkeypatch.setenv("GH_READ_TOKEN", "read-token")
    for variable in ("TRIAGE_APP_CLIENT_ID", "TRIAGE_APP_KEY_FILE", *cli.SECRETS):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(cli, "create_app", lambda *args, **options: app)
    monkeypatch.setattr(docs, "stale", lambda cfg, now: False)
    monkeypatch.setattr(usage, "update", lambda db, last: None)
    monkeypatch.setattr(facts, "refresh", lambda *args: None)
    threads, pushes, names = [], [], set()
    monkeypatch.setattr(push, "push", lambda *args: pushes.append(threading.current_thread()))
    # So that the handler of the activity goes at the end of the test.
    monkeypatch.setattr(logging.getLogger(), "handlers", list(logging.getLogger().handlers))
    activity._lines.clear()

    def run(db, cfg, client, token, writer, slug, number, trigger):
        threads.append(threading.current_thread())
        names.update((x.name, x.pr) for x in activity.loops())
        row = {"repo": slug, "number": number, "head_sha": "h", "trigger": trigger}
        row |= {"status": "running", "started_at": store.ts(store.now()), "model": "m"}
        store.insert(db, "run", row | {"effort": "e"})
        stop(app, getattr(signal, name))
        assert claude.STOP.wait(WAIT)
        raise claude.Stopped

    monkeypatch.setattr(classify, "run", run)
    cli.main(["serve", "--port", "0", "--dev-login", "eve"])
    assert len(threads) == 1 and not threads[0].is_alive()
    assert pushes and pushes[0].name == "push" and not pushes[0].is_alive()
    assert {("Poll", None), ("Run", (SLUG, 1)), ("Push", None)} == names
    assert activity.loops() == []
    assert "Poll" in {x.loop for x in activity.lines()}
    [made] = store.runs(db, SLUG, 1)
    assert (made["status"], made["error"]) == ("failed", "interrupted")
    row = db.execute("SELECT step, due FROM daemon").fetchone()
    assert tuple(row) == ("stopped", None)
    # The lock is free.
    cli._lock(cfg).close()


@pytest.mark.parametrize("error", [RuntimeError("boom"), SystemExit("boom")])
def test_an_error_of_the_loop_is_logged_and_the_server_goes_on(
    cfg, db, app, monkeypatch, caplog, error
):
    def sync(*args):
        raise error

    monkeypatch.setattr(daemon.docs, "stale", sync)
    wake, after = threading.Event(), []

    def loop():
        service.run_loop(cfg, None, None, github.Writer(None), wake, threading.Event())
        # The server ends only at the signal.
        after.append(claude.STOP.is_set())
        stop(app)

    service.serve(app, "127.0.0.1", 0, [wake], {"daemon": loop})
    assert after == [False] and claude.STOP.is_set() and wake.is_set()
    assert "an error ended the daemon loop" in caplog.text and "boom" in caplog.text
    # The header of the pages warns of a daemon that stopped.
    row = db.execute("SELECT step, failed FROM daemon").fetchone()
    assert (row["step"], json.loads(row["failed"])) == ("stopped", {})


def test_the_stop_ends_the_workers_of_a_doc_build(app):
    codes = []

    def loop():
        worker = multiprocessing.get_context("spawn").Process(target=time.sleep, args=(60,))
        worker.start()
        stop(app)
        worker.join()
        codes.append(worker.exitcode)

    service.serve(app, "127.0.0.1", 0, [], {"daemon": loop})
    assert codes == [-signal.SIGTERM]


def test_an_error_of_a_push_ends_neither_the_push_loop_nor_the_server(
    cfg, app, monkeypatch, caplog
):
    wake, pushes, posts, checks = threading.Event(), [], [], []

    def fail(db, cfg, client, writer):
        pushes.append((client, writer, db.execute("SELECT 1").fetchone()[0]))
        if len(pushes) == 1:
            # The wake comes before the sleep: the loop goes on at once.
            wake.set()
            raise RuntimeError("boom")
        if len(pushes) == 2:
            wake.set()
            return
        # A stop in a push ends the loop.
        stop(app)
        assert claude.STOP.wait(WAIT)
        raise claude.Stopped

    monkeypatch.setattr(push, "push", fail)
    monkeypatch.setattr(push, "push_posts", lambda db, *args: posts.append(args))
    monkeypatch.setattr(push, "push_checks", lambda db, *args: checks.append(args))
    monkeypatch.setattr(service, "WATCH_RETRY", 0)
    loop = functools.partial(service.run_push, cfg, "client", "writer", wake)
    wake.set()
    service.serve(app, "127.0.0.1", 0, [wake], {"push": loop})
    assert pushes == [("client", "writer", 1)] * 3
    assert posts == [(cfg, "client", "writer")] and checks == [(cfg, "writer", wake)]
    assert "the push stopped" in caplog.text and "boom" in caplog.text


def test_the_push_loop_makes_no_push_before_a_wake(cfg, app, monkeypatch):
    wake, pushes = threading.Event(), []
    monkeypatch.setattr(push, "push", lambda *args: pushes.append(1))
    loop = functools.partial(service.run_push, cfg, None, None, wake)
    timer = threading.Timer(0, stop, [app])
    timer.start()
    # The wake of the stop ends the loop with no push.
    service.serve(app, "127.0.0.1", 0, [wake], {"push": loop})
    timer.join()
    assert pushes == [] and "push" not in {t.name for t in threading.enumerate()}


def test_the_refresh_loop_answers_the_web_ui(cfg, db, monkeypatch, caplog):
    monkeypatch.setattr(service, "WATCH_SECONDS", 0.01)
    assigner.init(db, cfg)
    add_pr(db)
    given, synced, wake_push = [], [], threading.Event()
    failures = [facts.Outage("x"), github.RateLimited("x"), RuntimeError("x")]

    def refresh(db, cfg, client, now):
        given.append((client, [x.name for x in activity.loops()]))
        if failures:
            raise failures.pop()

    monkeypatch.setattr(facts, "refresh", refresh)
    monkeypatch.setattr(assigner, "sync", lambda *args: synced.append(1))

    def ask():
        return store.insert(db, "refresh_request", {"ok": None})

    def answer(asked):
        end = time.monotonic() + WAIT
        query = "SELECT ok FROM refresh_request WHERE id = ?"
        while (ok := db.execute(query, (asked,)).fetchone()[0]) is None:
            assert time.monotonic() < end
            time.sleep(0.01)
        return ok

    # The id of a request that gave up is not one of a later request.
    gone = ask()
    db.execute("DELETE FROM refresh_request")
    # One read answers all that ask before it starts.
    first, second = ask(), ask()
    assert first > gone
    thread = threading.Thread(target=service.run_refresh, args=(cfg, "client", wake_push))
    thread.start()
    try:
        assert (answer(first), answer(second)) == (0, 0) and len(given) == 1
        assert [answer(ask()) for _ in range(3)] == [0, 0, 1]
        assert given == [("client", ["Refresh"])] * 4 and synced == [1]
        assert caplog.text.count("the refresh stopped") == 3
    finally:
        claude.STOP.set()
        thread.join()
    assert wake_push.is_set()


def test_the_refresh_loop_reads_the_prs_of_webhooks(cfg, db, monkeypatch, caplog):
    monkeypatch.setattr(service, "WATCH_SECONDS", 0.01)
    monkeypatch.setattr(github, "viewer", lambda client: "bot")
    read, synced, wake_push = [], [], threading.Event()

    def ask(db, n):
        store.add_pr_event(db, SLUG, n, "2026-12-17T11:00:00Z")

    def refresh_event(loop_db, cfg, client, event, viewer):
        read.append(event["number"])
        if event["number"] == 1:
            raise ValueError("odd")
        if read.count(2) == 1:
            # An event that comes during the read of its PR needs one more read.
            ask(loop_db, 2)

    monkeypatch.setattr(facts, "refresh_event", refresh_event)
    monkeypatch.setattr(assigner, "sync", lambda *args: synced.append(1))
    ask(db, 1)
    ask(db, 2)
    thread = threading.Thread(target=service.run_refresh, args=(cfg, "client", wake_push))
    thread.start()
    end = time.monotonic() + WAIT
    while db.execute("SELECT count(*) FROM pr_event").fetchone()[0] or len(synced) < 2:
        assert time.monotonic() < end
        time.sleep(0.01)
    claude.STOP.set()
    thread.join()
    assert read == [1, 2, 2] and len(synced) == 2 and wake_push.is_set()
    assert "o/r#1: facts read failed" in caplog.text


def test_a_stop_in_a_refresh_answers_the_web_ui_and_ends_the_loop(cfg, db, monkeypatch):
    monkeypatch.setattr(service, "WATCH_SECONDS", 0.01)

    def refresh(*args):
        claude.STOP.set()
        raise claude.Stopped

    monkeypatch.setattr(facts, "refresh", refresh)
    store.insert(db, "refresh_request", {"ok": None})
    service.run_refresh(cfg, None, threading.Event())
    assert db.execute("SELECT ok FROM refresh_request").fetchone()[0] == 0


@pytest.fixture
def watch(cfg, db, monkeypatch):
    """`run_watch` in a thread. Return `wait(wakes)`, which waits until these events are set."""
    monkeypatch.setattr(service, "WATCH_SECONDS", 0.01)
    assigner.init(db, cfg)
    add_pr(db)
    wakes = {"daemon": threading.Event(), "push": threading.Event()}
    thread = threading.Thread(target=service.run_watch, args=(cfg, *wakes.values()))
    thread.start()

    def wait(*names):
        """Wait for a look that starts after this call, then compare the wakes."""
        # The wakes come after the write of the activity, so the second mark ends the first look.
        for _ in range(2):
            with activity.loop(f"mark {time.monotonic_ns()}"):
                mark = activity.loops()[-1].name
                end = time.monotonic() + WAIT
                while mark not in {x.name for x in activity.stored_loops(db)}:
                    assert time.monotonic() < end
                    time.sleep(0.01)
        assert {name for name, wake in wakes.items() if wake.is_set()} == set(names)
        for wake in wakes.values():
            wake.clear()

    yield wait
    claude.STOP.set()
    thread.join()
    assert activity.stored_loops(db) == []


def test_the_changes_of_a_maintainer_wake_the_loops(cfg, db, watch, monkeypatch):
    # The start rows of the config wake nothing.
    watch()
    assigner.request_run(db, cfg, SLUG, 1, "eve", store.now())
    watch("daemon", "push")
    assigner.set_settings(db, {"queue_limit": 4}, "eve")
    watch("push")
    assigner.set_settings(db, {"max_runs_per_day": 7}, "eve")
    watch("daemon", "push")
    assigner.set_settings(db, {"prompt_paused": 1}, "eve")
    watch("daemon", "push")
    assigner.set_reviewer(db, cfg, "eve", actor="eve", apply_to_github=True)
    watch("push")
    add_pr(db, 2)
    who = {"user_id": None, "maintainer": True}
    assigner.set_order(db, SLUG, "alice", [2, 1], "eve", store.now(), **who)
    assert db.execute("SELECT count(*) FROM audit WHERE kind = 'order'").fetchone()[0] == 1
    watch()
    posting.set_choice(db, 7, "alice", True, "alice", own=True)
    watch()
    assigner.set_settings(db, {"write_reviews": 1}, "eve")
    watch("push")
    findings = json.dumps(output_value(findings=[{"title": "t"}]))
    run = add_run(db, 2, schema='{"blocking"}', output=findings)
    watch("push")
    pr = db.execute("SELECT * FROM pr WHERE number = 2").fetchone()
    posting.queue(db, pr, run, {0: None}, "eve", store.now(), repos=[], **who)
    watch("push")


def test_a_run_that_starts_or_ends_wakes_the_push(db, watch):
    watch()
    run = add_run(db, status="running")
    watch("push")
    watch()
    db.execute("UPDATE run SET status = 'ok' WHERE id = ?", (run,))
    watch("push")


def test_an_error_of_the_database_does_not_end_the_watch(cfg, db, watch, monkeypatch, caplog):
    monkeypatch.setattr(service, "WATCH_RETRY", 0)
    publish, errors = activity.publish, [sqlite3.OperationalError("database is locked")]

    def fail_once(*args):
        if errors:
            raise errors.pop()
        return publish(*args)

    monkeypatch.setattr(activity, "publish", fail_once)
    watch()
    assert not errors and "the watch of the database failed" in caplog.text


def test_the_access_log_has_no_line_for_the_activity(app):
    timer = threading.Timer(0, stop, [app])
    timer.start()
    service.serve(app, "127.0.0.1", 0, [], {})
    timer.join()
    access = logging.getLogger("uvicorn.access")
    for path, kept in (("/activity?after=1", False), ("/queues", True)):
        args = ("ip", "GET", path, "1.1", 200)
        record = access.makeRecord(access.name, logging.INFO, "", 0, "%s %s %s %s %d", args, None)
        assert bool(access.filter(record)) == kept


def test_the_worker_stops_at_a_signal(app):
    ended = threading.Event()

    def loop():
        app.up.set()
        stop(app, signal.SIGTERM)
        assert claude.STOP.wait(WAIT)
        ended.set()

    wake = threading.Event()
    service.work([wake], {"daemon": loop})
    assert ended.is_set() and wake.is_set()


def test_the_worker_ends_when_a_loop_ends():
    loops = {"daemon": lambda: None, "push": lambda: claude.STOP.wait(WAIT)}
    with pytest.raises(SystemExit, match="a loop of the worker ended"):
        service.work([], loops)
    assert claude.STOP.is_set() and "push" not in {t.name for t in threading.enumerate()}
