"""The service: the web UI, and the daemon loop, the push loop, the refresh loop and the watch in a
background thread each. `serve` runs all in one process, or only the web UI. `work` runs only the
loops.

See DESIGN.md, "Processes".
"""

import contextlib
import functools
import logging
import multiprocessing
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Mapping

import uvicorn

from . import activity, assigner, claude, daemon, facts, github, push, store
from .config import RUN_SETTINGS, Config

log = logging.getLogger(__name__)

# The seconds between two looks of `run_refresh` or `run_watch` at the database, and after an error
# of these or of `run_push`.
WATCH_SECONDS = 0.5
WATCH_RETRY = 60


class _Server(uvicorn.Server):
    """A uvicorn server that calls `stop` before it waits for the requests in flight."""

    def __init__(self, config: uvicorn.Config, stop: Callable[[], None]):
        super().__init__(config)
        self.stop = stop

    async def shutdown(self, sockets=None) -> None:
        self.stop()
        await super().shutdown(sockets)


def _not_activity(record: logging.LogRecord) -> bool:
    """False for the access line of a `GET /activity`: an open page sends one each second."""
    return not record.args[2].startswith("/activity")


def run_loop(
    cfg: Config,
    client: github.Client,
    read_token: Callable[[], str],
    writer: github.Writer,
    wake: threading.Event,
    wake_push: threading.Event,
) -> None:
    """Run the daemon loop on its own database connection. An error that ends it is logged."""
    with activity.loop("Poll"):
        try:
            with contextlib.closing(store.connect(store.path(cfg))) as db:
                daemon.daemon(db, cfg, client, read_token, writer, wake, wake_push)
        except claude.Stopped:
            pass
        except BaseException:
            log.exception("an error ended the daemon loop")


def run_push(
    cfg: Config, client: github.Client, writer: github.Writer, wake: threading.Event
) -> None:
    """Loop on its own database connection: sleep until `wake` is set, then push. An error of a push
    is logged. Return when `claude.STOP` is set."""
    with activity.loop("Push"), contextlib.closing(store.connect(store.path(cfg))) as db:
        while True:
            activity.step("")
            wake.wait()
            # Before the push reads the database, so that no later wake is lost.
            wake.clear()
            if claude.STOP.is_set():
                return
            try:
                push.push(db, cfg, client, writer)
                push.push_posts(db, cfg, client, writer)
                push.push_checks(db, cfg, writer, wake)
            except claude.Stopped:
                return
            except Exception:
                log.exception("the push stopped")
                # GitHub asks for a wait of a minute after a rate limit.
                claude.STOP.wait(WATCH_RETRY)


def run_refresh(cfg: Config, client: github.Client, wake_push: threading.Event) -> None:
    """Loop on its own database connection: read the PR of each `pr_event` row, and answer the
    `refresh_request` rows of the web UI with a read of the PR facts, each with a sync. An error is
    logged. Return when `claude.STOP` is set."""
    with contextlib.closing(store.connect(store.path(cfg))) as db:
        wait = WATCH_SECONDS
        while not claude.STOP.wait(wait):
            try:
                if events := db.execute("SELECT * FROM pr_event ORDER BY id").fetchall():
                    _read_events(db, cfg, client, events)
                    with store.write(db):
                        # An event that came during the read has another id.
                        ids = [(e["id"],) for e in events]
                        db.executemany("DELETE FROM pr_event WHERE id = ?", ids)
                    wake_push.set()
                query = "SELECT max(id) FROM refresh_request WHERE ok IS NULL"
                if (last := db.execute(query).fetchone()[0]) is not None:
                    ok = _refresh(db, cfg, client)
                    with store.write(db):
                        db.execute("UPDATE refresh_request SET ok = ? WHERE id <= ?", (ok, last))
                    wake_push.set()
                wait = WATCH_SECONDS
            except Exception:
                log.exception("the refresh loop failed")
                wait = WATCH_RETRY


def _read_events(
    db: sqlite3.Connection, cfg: Config, client: github.Client, events: list[sqlite3.Row]
) -> None:
    """Read the PR of each event, then sync the assignments. An error is logged: the next poll reads
    the PR, as its `updated_at` is another one."""
    with activity.loop("Refresh"):
        activity.step("Read the PRs of webhooks", len(events), unit="PR")
        try:
            viewer = github.viewer(client)
            for event in events:
                with github.of_one_pr(event["repo"], event["number"], "facts read"):
                    facts.refresh_event(db, cfg, client, event, viewer)
                    log.info("%s#%d: read after a webhook", event["repo"], event["number"])
                activity.advance()
            assigner.sync(db, cfg, store.now())
        except claude.Stopped:
            pass
        except Exception:
            log.exception("the read of the PRs of webhooks stopped")


def _refresh(db: sqlite3.Connection, cfg: Config, client: github.Client) -> bool:
    """Read the PR facts, then sync the assignments with them. Return False after an error."""
    with activity.loop("Refresh"):
        try:
            facts.refresh(db, cfg, client, store.now())
            assigner.sync(db, cfg, store.now())
        except claude.Stopped:
            return False
        except Exception:
            log.exception("the refresh stopped")
            return False
    return True


def run_watch(cfg: Config, wake: threading.Event, wake_push: threading.Event) -> None:
    """Connect the loops with the web UI, which can be another process, through the database. Return
    when `claude.STOP` is set.

    Publish the activity. Each change in the web UI has an `audit` row: set `wake_push` for a new
    row, but not for an order or a choice of an author, which push nothing, and `wake` for a
    request of a run and for a change of one of `RUN_SETTINGS` or of the pause of the prompt
    backlog. The start or the end of a run moves the run queue, which the check runs show: set
    `wake_push`.
    """
    with contextlib.closing(store.connect(store.path(cfg))) as db:
        last = db.execute("SELECT coalesce(max(id), 0) FROM audit").fetchone()[0]
        shown, wait = None, WATCH_SECONDS
        runs = (*RUN_SETTINGS, "prompt_paused")
        state = "SELECT max(id), count(*) FILTER (WHERE status = 'running') FROM run"
        known = tuple(db.execute(state).fetchone())
        while not claude.STOP.wait(wait):
            try:
                shown = activity.publish(db, shown)
                query = "SELECT id, kind, subject FROM audit WHERE id > ? ORDER BY id"
                for row in db.execute(query, (last,)).fetchall():
                    last = row["id"]
                    if row["kind"] not in ("order", "author"):
                        wake_push.set()
                    if row["kind"] == "request" or row["subject"] in runs:
                        wake.set()
                if (seen := tuple(db.execute(state).fetchone())) != known:
                    known = seen
                    wake_push.set()
                wait = WATCH_SECONDS
            except Exception:
                log.exception("the watch of the database failed")
                wait = WATCH_RETRY
        db.execute("DELETE FROM activity")


def _stop(wakes: Collection[threading.Event]) -> None:
    claude.STOP.set()
    for wake in wakes:
        wake.set()


@contextlib.contextmanager
def _running(wakes: Collection[threading.Event], loops: Mapping[str, Callable[[], None]]):
    """Run each of `loops` in a thread of its name during the block, which gets the threads. Then
    set `claude.STOP` and each of `wakes`, and join the threads."""
    threads = [threading.Thread(target=loop, name=name) for name, loop in loops.items()]
    try:
        for thread in threads:
            thread.start()
        yield threads
    finally:
        _stop(wakes)
        for thread in threads:
            while thread.is_alive():
                # The workers of a doc build do not see `claude.STOP`.
                for worker in multiprocessing.active_children():
                    worker.terminate()
                thread.join(0.5)


def serve(
    app,
    host: str,
    port: int,
    wakes: Collection[threading.Event],
    loops: Mapping[str, Callable[[], None]],
) -> None:
    """Serve `app`, with each of `loops` in a background thread of its name, until SIGINT, SIGTERM
    or SIGHUP. Then stop the loops (`_running`)."""
    config = uvicorn.Config(
        app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1"
    )
    logging.getLogger("uvicorn.access").addFilter(_not_activity)
    server = _Server(config, functools.partial(_stop, wakes))
    # uvicorn handles the other two. With `nohup`, SIGHUP stays ignored.
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, server.handle_exit)
    # uvicorn raises the signal again when the server has stopped.
    with _running(wakes, loops), contextlib.suppress(KeyboardInterrupt):
        server.run()


def work(wakes: Collection[threading.Event], loops: Mapping[str, Callable[[], None]]) -> None:
    """Run each of `loops` in a thread until a signal of `cli._stop_on_signals`. If a loop ends
    before that, stop the others and raise `SystemExit`, so that systemd starts the worker again."""
    with contextlib.suppress(KeyboardInterrupt), _running(wakes, loops) as threads:
        while all(thread.is_alive() for thread in threads):
            time.sleep(0.5)
        raise SystemExit("a loop of the worker ended")
