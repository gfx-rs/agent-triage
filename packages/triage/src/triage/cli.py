"""`triage`: the service or a part of it, one poll, one run on one PR, the doc store, or the label
descriptions."""

import argparse
import contextlib
import dataclasses
import fcntl
import functools
import json
import logging
import os
import signal
import sys
import threading

from . import (
    activity,
    assigner,
    classify,
    claude,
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
)
from .web.app import create_app

# The variables that `main` takes out of the environment, so that no child process gets them. The
# `claude` process gets the last one from `claude.run`.
SECRETS = (
    "TRIAGE_APP_KEY",
    "TRIAGE_OAUTH_CLIENT_SECRET",
    "TRIAGE_WEBHOOK_SECRET",
    "TRIAGE_SESSION_SECRET",
    claude.LOGIN_VARIABLE,
)


def _lock(cfg):
    """Lock `var/` for one `serve`, `work`, `poll` or `run`. The lock holds until it closes."""
    cfg.var.mkdir(parents=True, exist_ok=True)
    lock = (cfg.var / "lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise SystemExit("another `triage serve`, `work`, `poll` or `run` runs") from None
    return lock


def _stop_on_signals() -> None:
    """Make SIGTERM and SIGHUP stop the command as Ctrl-C does, so that no `claude` process and no
    file with a token stays. A signal that the parent process ignores (`nohup`) stays ignored."""
    for s in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(s) == signal.SIG_DFL:
            signal.signal(s, signal.default_int_handler)


class _Format(logging.Formatter):
    """The time, the level if it is not INFO, and the message."""

    def format(self, record: logging.LogRecord) -> str:
        record.level = "" if record.levelno == logging.INFO else f"{record.levelname} "
        return super().format(record)


def setup_logging() -> None:
    """Log INFO and up to stderr, with `_Format`. httpx logs each request at INFO: not those."""
    handler = logging.StreamHandler()
    handler.setFormatter(_Format("%(asctime)s %(level)s%(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _run(db, cfg, client, read_token, writer, args) -> None:
    """Read the Claude usage, then make one `manual` run unless the usage limits hold the runs.

    A stale read does not stop it, so that the run can give a new one.
    """
    daemon.usage_reader(db)(True)
    now = store.now()
    reason = daemon.usage_hold(db, now)
    if reason and not store.usage_stale(db.execute("SELECT read_at FROM usage").fetchone()[0], now):
        raise SystemExit(f"runs held at the usage limits: {reason}")
    if not facts.refresh_pr(db, cfg, client, args.repo, args.number):
        raise SystemExit(f"{args.repo}#{args.number} does not exist")
    try:
        run_id = classify.run(db, cfg, client, read_token, writer, args.repo, args.number, "manual")
    except classify.Failed as e:
        raise SystemExit(f"run failed: {str(e)!r}") from None
    run = db.execute("SELECT output, labels FROM run WHERE id = ?", (run_id,)).fetchone()
    out = {"run": run_id, "output": json.loads(run["output"]), "labels": json.loads(run["labels"])}
    json.dump(out, sys.stdout, indent=2)
    print()


def _labels(cfg, client) -> None:
    """Print each label whose description on GitHub is not the one of the config."""
    for repo in cfg.repos:
        for tag, label in classify.description_changes(client, repo):
            if label is None:
                print(f"{repo.slug}: {tag.label}: not on GitHub")
            else:
                old = label["description"] or ""
                print(f"{repo.slug}: {tag.label}\n- {old}\n+ {tag.description}")


def _loops(cfg, client, read_token, writer) -> tuple[tuple, dict]:
    """The wakes and the loops of the service. From now on, the activity keeps the log lines."""
    logging.getLogger().addHandler(activity.Handler())
    wakes = wake, wake_push = threading.Event(), threading.Event()
    return wakes, {
        "daemon": functools.partial(service.run_loop, cfg, client, read_token, writer, *wakes),
        "push": functools.partial(service.run_push, cfg, client, writer, wake_push),
        "refresh": functools.partial(service.run_refresh, cfg, client, wake_push),
        "watch": functools.partial(service.run_watch, cfg, wake, wake_push),
    }


def _serve(cfg, client, read_token, writer, env, args) -> None:
    """Serve the web UI, and run the loops."""
    can_write = writer.token is not None
    path, login = store.path(cfg), args.dev_login
    app = create_app(cfg, path, env=env, stop=claude.STOP, dev_login=login, can_write=can_write)
    service.serve(app, args.host, args.port, *_loops(cfg, client, read_token, writer))


def _web(cfg, env, args) -> None:
    """Serve the web UI, on the database of a `work` or a `serve`.

    It takes no lock, so it makes no step of the schema: raise `SystemExit` if the schema version is
    not the one of this code.
    """
    path, found = store.path(cfg), 0
    if path.exists():
        with contextlib.closing(store.connect(path)) as db:
            if (found := store.version(db)) == len(store.STEPS):
                # The config can have a reviewer that the database does not have yet.
                assigner.init(db, cfg)
    if found != len(store.STEPS):
        raise SystemExit(
            f"the database has schema version {found}, this code needs {len(store.STEPS)}:"
            " start `triage work` or `serve` first"
        )
    can_write = bool(os.environ.get("TRIAGE_APP_CLIENT_ID"))
    login = args.dev_login
    app = create_app(cfg, path, env=env, stop=claude.STOP, dev_login=login, can_write=can_write)
    service.serve(app, args.host, args.port, (), {})


def _dry_run(cfg, client, args) -> None:
    """Print the system prompt and the user message that a run would give the model."""
    db = store.read_only(store.path(cfg))
    try:
        p = classify.prepare(db, cfg, client, args.repo, args.number, draft=True)
    finally:
        if db:
            db.close()
    system = classify.system_prompt(cfg, cfg.repo(args.repo))
    sys.stdout.write(
        f"# System prompt\n\n{system}\n\n# User message\n\n{document.message(p['doc'])}\n"
    )


def _runs(text: str) -> int:
    """The value of `--max-runs`: an integer, 0 or more."""
    n = int(text)
    if n < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return n


def _parallel(text: str) -> int:
    """The value of `--max-concurrent-runs`: an integer from 1 to `MAX_CONCURRENT_RUNS`."""
    n = int(text)
    if not 1 <= n <= config.MAX_CONCURRENT_RUNS:
        raise argparse.ArgumentTypeError(f"must be 1 to {config.MAX_CONCURRENT_RUNS}")
    return n


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="triage")
    sub = p.add_subparsers(dest="command", required=True)
    for name, text in (
        ("serve", "serve the web UI, and poll and assign in a loop"),
        ("web", "serve only the web UI: no model run and no GitHub token"),
    ):
        serve = sub.add_parser(name, help=text)
        serve.add_argument("--host", default="127.0.0.1", help="the address to listen on")
        serve.add_argument("--port", type=int, default=8000, help="the port")
        serve.add_argument(
            "--dev-login",
            metavar="LOGIN",
            help="log in each request as LOGIN, a reviewer; no OAuth, for local development",
        )
    sub.add_parser("work", help="only poll and assign in a loop, with no web UI")
    poll = sub.add_parser("poll", help="refresh the PR facts and make the due runs, once")
    poll.add_argument(
        "--max-runs", type=_runs, metavar="N", help="make at most N runs in this poll"
    )
    poll.add_argument(
        "--max-concurrent-runs",
        type=_parallel,
        metavar="N",
        help="make at most N runs at one time; replaces the setting",
    )
    one = sub.add_parser(
        "run", help="make one run on one PR, with no check of the due rule or the runs a day"
    )
    one.add_argument("repo")
    one.add_argument("number", type=int)
    one.add_argument(
        "--dry-run", action="store_true", help="print the prompt and the input; run no model"
    )
    sub.add_parser("docs", help="fetch the docs that changed to the doc store")
    sub.add_parser("labels", help="compare the label descriptions of GitHub to the config")
    args = p.parse_args(argv)
    setup_logging()
    _stop_on_signals()
    secrets = {name: os.environ.pop(name, "") for name in SECRETS}
    claude.login_token = secrets.pop(claude.LOGIN_VARIABLE)
    cfg = config.load(config.find())
    if args.command == "docs":
        if failed := docs.build(cfg):
            raise SystemExit(f"the fetch of these docs failed: {', '.join(failed)}")
        return None
    if args.command == "web":
        # With no key of the GitHub App.
        return _web(cfg, os.environ | secrets, args)
    if app := github_app.tokens([r.slug for r in cfg.repos], secrets["TRIAGE_APP_KEY"]):
        read_token, write_token = app
    else:
        token = os.environ.get("GH_READ_TOKEN") or github.token()
        read_token, write_token = (lambda: token), None
    client, writer = github.Client(read_token), github.Writer(write_token)
    if args.command == "labels":
        return _labels(cfg, client)
    if args.command == "run" and args.dry_run:
        # No lock and a read-only database, so that it can run beside the service.
        return _dry_run(cfg, client, args)
    with _lock(cfg), contextlib.closing(store.connect(store.path(cfg))) as db:
        store.init(db)
        assigner.init(db, cfg)
        daemon.interrupt(db)
        if not app and not os.environ.get("GH_READ_TOKEN"):
            logging.warning(
                "GH_READ_TOKEN is not set, so the tools of the model get a token that can"
                " possibly write"
            )
        try:
            if args.command == "run":
                _run(db, cfg, client, read_token, writer, args)
            elif args.command == "poll":
                parallel = args.max_concurrent_runs
                daemon.poll(db, cfg, client, read_token, writer, args.max_runs, parallel)
            elif args.command == "work":
                cfg = dataclasses.replace(cfg, hardened=True)
                sandbox.check(cfg)
                service.work(*_loops(cfg, client, read_token, writer))
            else:
                _serve(cfg, client, read_token, writer, os.environ | secrets, args)
        finally:
            # The lock makes each `running` run one of this process, also after Ctrl-C.
            daemon.interrupt(db)
