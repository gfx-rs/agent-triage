"""The service: the web UI in the main thread and the daemon loop in one background thread.

See DESIGN.md, "Processes".
"""

import contextlib
import logging
import multiprocessing
import signal
import threading
from collections.abc import Callable

import uvicorn

from . import claude, daemon, github, store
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


def run_loop(
    cfg: Config,
    client: github.Client,
    read_token: Callable[[], str],
    writer: github.Writer,
    wake: threading.Event,
) -> None:
    """Run the daemon loop on its own database connection. An error that ends it is logged."""
    try:
        with contextlib.closing(store.connect(store.path(cfg))) as db:
            daemon.daemon(db, cfg, client, read_token, writer, wake)
    except claude.Stopped:
        pass
    except BaseException:
        log.exception("an error ended the daemon loop")


def serve(
    app, host: str, port: int, wake: threading.Event, loop: Callable[[], None] | None
) -> None:
    """Serve `app`, with `loop` in a background thread if it is not None, until SIGINT, SIGTERM or
    SIGHUP. Then set `claude.STOP` and `wake`, and join the thread."""

    def stop() -> None:
        claude.STOP.set()
        wake.set()

    config = uvicorn.Config(
        app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="127.0.0.1"
    )
    server = _Server(config, stop)
    # uvicorn handles the other two. With `nohup`, SIGHUP stays ignored.
    if signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, server.handle_exit)
    thread = threading.Thread(target=loop, name="daemon") if loop else None
    try:
        if thread:
            thread.start()
        # uvicorn raises the signal again when the server has stopped.
        with contextlib.suppress(KeyboardInterrupt):
            server.run()
    finally:
        stop()
        while thread and thread.is_alive():
            # The workers of a doc build do not see `claude.STOP`.
            for worker in multiprocessing.active_children():
                worker.terminate()
            thread.join(0.5)
