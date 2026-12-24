"""Tests of the activity of the loops and of the kept log lines."""

import logging
import threading

import pytest

from triage import activity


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
    logging.getLogger("uvicorn.access").error("GET /")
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
