"""Tests of the service: the server in the main thread, the two loops, and the stop of all."""

import functools
import json
import logging
import multiprocessing
import os
import signal
import threading
import time

import pytest

from conftest import SLUG, add_pr
from triage import (
    activity,
    classify,
    claude,
    cli,
    config,
    daemon,
    docs,
    facts,
    github,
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
    assert (row["step"], json.loads(row["failed"])) == ("stopped", [])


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
    wake, pushes = threading.Event(), []

    def fail(db, cfg, client, writer):
        pushes.append((client, writer, db.execute("SELECT 1").fetchone()[0]))
        if len(pushes) == 1:
            # The wake comes before the sleep: the loop goes on at once.
            wake.set()
            raise RuntimeError("boom")
        # A stop in a push ends the loop.
        stop(app)
        assert claude.STOP.wait(WAIT)
        raise claude.Stopped

    monkeypatch.setattr(push, "push", fail)
    loop = functools.partial(service.run_push, cfg, "client", "writer", wake)
    wake.set()
    service.serve(app, "127.0.0.1", 0, [wake], {"push": loop})
    assert pushes == [("client", "writer", 1)] * 2
    assert "the push of the assignments stopped" in caplog.text and "boom" in caplog.text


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


def test_web_only_has_no_thread(app):
    timer = threading.Timer(0, stop, [app])
    timer.start()
    service.serve(app, "127.0.0.1", 0, [], {})
    timer.join()
    assert claude.STOP.is_set()
