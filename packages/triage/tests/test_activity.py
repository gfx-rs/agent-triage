"""Tests of the activity of the loops and of the kept log lines."""

import logging
import threading

import httpx
import pytest

from triage import activity, github


@pytest.fixture(autouse=True)
def lines():
    activity._lines.clear()
    yield
    activity._lines.clear()


def state() -> list[tuple]:
    return [(x.name, x.step, x.done, x.total) for x in activity.loops()]


def test_each_thread_has_its_own_loop():
    ready, go = threading.Event(), threading.Event()

    def push():
        with activity.loop("Push"):
            activity.step("Write", 2)
            activity.advance()
            ready.set()
            go.wait(10)

    thread = threading.Thread(target=push)
    with activity.loop("Poll"):
        thread.start()
        assert ready.wait(10)
        activity.step("Read", unit="PR")
        activity.advance(5)
        assert state() == [("Poll", "Read", 5, None), ("Push", "Write", 1, 2)]
        # A new step counts from 0.
        activity.step("Sync")
        assert state()[0] == ("Poll", "Sync", 0, None)
        go.set()
        thread.join()
    assert state() == []


def test_with_no_loop_a_step_does_nothing():
    activity.step("Read", 3)
    activity.advance()
    assert state() == []


def test_an_error_ends_the_loop():
    with pytest.raises(RuntimeError), activity.loop("Poll"):
        raise RuntimeError
    assert state() == []


def test_publish_stores_the_state_for_another_process(db, monkeypatch):
    monkeypatch.setattr(activity, "LINES", 2)
    logger = logging.getLogger("triage.test")
    monkeypatch.setattr(logging.getLogger(), "handlers", [activity.Handler()])
    logger.setLevel(logging.INFO)
    assert activity.stored_loops(db) == [] and activity.stored_lines(db) == []
    with activity.loop("Run", ("o/r", 1)):
        activity.step("Model", unit="tool call")
        for text in ("a", "b", "c"):
            logger.info(text)
        shown = activity.publish(db, None)
        [run] = activity.stored_loops(db)
        assert (run.name, run.pr, run.step) == ("Run", ["o/r", 1], "Model") and run.seconds < 60
        assert [x.text for x in activity.stored_lines(db)] == ["c", "b"]
        [newest] = activity.stored_lines(db, activity.stored_lines(db)[1].id)
        assert newest == activity.lines()[0]
        # With no change, there is no write.
        changes = db.total_changes
        assert activity.publish(db, shown) == shown and db.total_changes == changes
        activity.advance()
        activity.publish(db, shown)
        assert activity.stored_loops(db)[0].done == 1


def test_publish_stores_the_newest_rate_limits(db):
    def note(resource, remaining, **over):
        headers = {"limit": "5000", "remaining": remaining, "reset": "1797508800"} | over
        headers = {f"X-RateLimit-{k}": v for k, v in headers.items() if v is not None}
        response = httpx.Response(200, headers=headers | {"X-RateLimit-Resource": resource})
        client = httpx.Client(
            transport=httpx.MockTransport(lambda request: response),
            event_hooks=github.LIMIT_HOOK,
        )
        client.get("https://x")

    def stored():
        return [tuple(r) for r in db.execute("SELECT * FROM github_limit ORDER BY resource")]

    note("graphql", "4000")
    note("graphql", "3999")
    note("core", "10")
    # A response with no rate limit, or with another form, changes nothing.
    note("core", None)
    note("core", "x")
    assert stored() == []
    shown = activity.publish(db, None)
    first = [("core", 5000, 10, "2026-12-17T12:00:00Z")]
    assert stored() == [*first, ("graphql", 5000, 3999, "2026-12-17T12:00:00Z")]
    changes = db.total_changes
    activity.publish(db, shown)
    assert db.total_changes == changes
    note("graphql", "3998")
    activity.publish(db, shown)
    assert stored() == [*first, ("graphql", 5000, 3998, "2026-12-17T12:00:00Z")]


def test_the_clients_keep_the_rate_limits():
    for client in (github.Client(lambda: "t"), github.Writer(lambda: "t")):
        assert client.http.event_hooks["response"] == github.LIMIT_HOOK["response"]


def test_the_kept_lines(monkeypatch):
    log = logging.getLogger("triage.test")
    handler = activity.Handler()
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    log.setLevel(logging.DEBUG)
    with activity.loop("Poll"):
        for n in range(activity.LINES + 5):
            log.info("line %d", n)
    log.debug("a detail")
    logging.getLogger("triagex").error("another logger")
    logging.getLogger("uvicorn.access").error("%s %s %s", "127.0.0.1", "GET", "/")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")
    found = activity.lines()
    assert len(found) == activity.LINES
    assert (found[0].text, found[0].level, found[0].loop) == ("failed", "ERROR", "")
    assert "ValueError: boom" in found[0].trace
    assert (found[1].text, found[1].loop, found[1].trace) == (
        f"line {activity.LINES + 4}",
        "Poll",
        "",
    )
    # Lines of the same millisecond have different ids too.
    ids = [x.id for x in found]
    assert ids == sorted(set(ids), reverse=True)
    assert activity.lines(found[2].id) == found[:2]
