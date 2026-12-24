"""The service: the web UI in the main thread, and the daemon loop and the push loop in one
background thread each.

See DESIGN.md, "Processes".
"""

import contextlib
import logging
import multiprocessing
import signal
import threading
from collections.abc import Callable, Collection, Mapping

import uvicorn

from . import activity, claude, daemon, github, push, store
from .config import Config

log = logging.getLogger(__name__)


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
            except claude.Stopped:
                return
            except Exception:
                log.exception("the push of the assignments stopped")


def serve(
    app,
    host: str,
    port: int,
    wakes: Collection[threading.Event],
    loops: Mapping[str, Callable[[], None]],
) -> None:
    """Serve `app`, with each of `loops` in a background thread of its name, until SIGINT, SIGTERM
    or SIGHUP. Then set `claude.STOP` and each of `wakes`, and join the threads."""

    def stop() -> None:
        claude.STOP.set()
        for wake in wakes:
            wake.set()

    config = uvicorn.Config(
        app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1"
    )
    logging.getLogger("uvicorn.access").addFilter(_not_activity)
    server = _Server(config, stop)
    # uvicorn handles the other two. With `nohup`, SIGHUP stays ignored.
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, server.handle_exit)
    threads = [threading.Thread(target=loop, name=name) for name, loop in loops.items()]
    try:
        for thread in threads:
            thread.start()
        # uvicorn raises the signal again when the server has stopped.
        with contextlib.suppress(KeyboardInterrupt):
            server.run()
    finally:
        stop()
        for thread in threads:
            while thread.is_alive():
                # The workers of a doc build do not see `claude.STOP`.
                for worker in multiprocessing.active_children():
                    worker.terminate()
                thread.join(0.5)
