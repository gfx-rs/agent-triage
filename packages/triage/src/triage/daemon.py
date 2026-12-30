"""The poll and the daemon loop. See DESIGN.md, "Processes" and "Runs"."""

import contextlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path

from . import activity, assigner, classify, claude, docs, facts, github, store, usage
from .config import DOCS_RETRY, MAX_CONCURRENT_RUNS, Config

log = logging.getLogger(__name__)


# The run order of the triggers. A `manual` run of the daemon comes from a `request` row.
TRIGGER_RANK = {"manual": 0, "first": 1, "retry": 2, "head": 3, "prompt": 4}
# The age of the last usage read at which the daemon reads it again before a run.
USAGE_REREAD = timedelta(seconds=30)
# The longest time in seconds that `make_runs` blocks. Python runs the handler of a SIGINT that a
# worker thread gets only in the main thread, and only when it wakes.
TICK = 0.1
# The seconds between two looks for a new request while workers are free and runs are in flight.
REQUEST_SECONDS = 2
# True while the usage limits hold the runs, so that only a change is logged.
_held = False
# The minutes in which each step of the daemon must check in again. Each run handed out is a
# check-in of `runs`: the limit is two attempts of `claude.TIMEOUT`, and time to fetch the trees.
STEP_MINUTES = {"docs": 60, "PRs": 15, "runs": 60, "dispatches": 5}
# The seconds between two log lines of the runs in progress.
PROGRESS_SECONDS = 60


def interrupt(db: sqlite3.Connection) -> None:
    """Set each `running` run to `failed` with the error `store.INTERRUPTED`."""
    with store.write(db):
        db.execute(
            "UPDATE run SET status = 'failed', error = ?, finished_at = ? WHERE status = 'running'",
            (store.INTERRUPTED, store.ts(store.now())),
        )


def usage_hold(db: sqlite3.Connection, now: datetime) -> str | None:
    """Return why the usage limits hold all runs (`store.usage_holds`), else None."""
    return (
        "; ".join(
            f"{w['label'] or w['key']} {w['used_percent']:g}% (limit {w['limit']}%)"
            f" until {w['resets_at'] or 'an unknown time'}"
            for w in store.usage_holds(db, now)
        )
        or None
    )


def usage_state(db: sqlite3.Connection, now: datetime) -> str:
    """Return the state of the usage limits for a log line: off, held or under the limits."""
    windows = store.usage_windows(db, now)
    if windows is None:
        return "usage limiter off: no usage read"
    if reason := usage_hold(db, now):
        return f"runs held at the usage limits: {reason}"
    used = ", ".join(
        f"{w['label'] or w['key']} {w['used_percent']:g}%"
        for w in windows
        if w["key"] in store.USAGE_LIMITS
    )
    return f"under the usage limits ({used})"


def _check_usage(db: sqlite3.Connection, now: datetime) -> bool:
    """Return True if the usage limits hold all runs. Log only a change."""
    global _held
    reason = usage_hold(db, now)
    if bool(reason) != _held:
        if reason:
            log.warning("runs held at the usage limits: %s", reason)
        else:
            log.info("runs go on: under the usage limits")
    _held = bool(reason)
    return _held


def usage_reader(db: sqlite3.Connection) -> Callable[[bool], None]:
    """Return `read(force)`, which reads the Claude usage (`usage.update`) if `force` is true, there
    is no last read, or the last read is `USAGE_REREAD` or more ago. Only a change of the read
    error is logged."""
    last = {"at": None, "error": None}

    def read(force: bool) -> None:
        if force or last["at"] is None or store.now() - last["at"] >= USAGE_REREAD:
            last["error"] = usage.update(db, last["error"])
            # The time after the read, so that slow reads do not hold each hand-out.
            last["at"] = store.now()

    return read


def due(
    db: sqlite3.Connection, cfg: Config, now: datetime, prompt: bool = True
) -> list[tuple[sqlite3.Row, str]]:
    """Return each PR that is due for a run, with the trigger, in run order.

    A PR with a `request` row and no `running` run is due for a `manual` run. The order is by
    trigger (`TRIGGER_RANK`), then by request time for `manual` and by ready time for the others,
    oldest first. If nothing else is due and nothing holds them (`store.prompt_hold`), the result is
    the next one of the `prompt` runs, or nothing if `prompt` is false.
    """
    requests = store.requests(db)
    hours = assigner.settings(db)["retriage_hours"]
    all_runs = store.open_runs(db)
    out, old = [], []
    for pr in store.open_prs(db, cfg):
        key = (pr["repo"], pr["number"])
        runs = all_runs[key]
        trigger = store.run_state(pr, runs, cfg, hours, now)[0]
        if key in requests and not any(r["status"] == "running" for r in runs):
            out.append((pr, "manual", requests[key]["at"]))
        elif trigger == "prompt":
            old.append(pr)
        elif trigger:
            out.append((pr, trigger, pr["ready_at"]))
    if prompt and old and not out and not store.prompt_hold(db, now):
        return [(assigner.first_for_prompt(db, cfg, old, now), "prompt")]
    out.sort(key=lambda d: (TRIGGER_RANK[d[1]], d[2], d[0]["repo"], d[0]["number"]))
    return [(pr, trigger) for pr, trigger, _ in out]


def can_go_on(db: sqlite3.Connection, cfg: Config) -> bool:
    """True if the next loop can make a run at once: a run is due that nothing holds, and the last
    run was `ok` and of another PR. The runs of an outage count for no limit, and a PR whose facts
    are old can be due again and again, so the sleep must stay between these.
    """
    now = store.now()
    last = db.execute("SELECT repo, number, status FROM run ORDER BY id DESC LIMIT 1").fetchone()
    if last is None or last["status"] != "ok" or store.prompt_hold(db, now):
        return False
    todo = due(db, cfg, now)
    return bool(todo) and (todo[0][0]["repo"], todo[0][0]["number"]) != tuple(last)[:2]


def describe_labels(
    db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer
) -> None:
    """Set each label description on GitHub that is not the one of the config, and create each
    label that a repository does not have, if the setting `write_label_descriptions` is on.

    An error of one repository that `github.stops` does not match is logged, and the next poll tries
    again.
    """
    if not writer.on(db, "write_label_descriptions"):
        return
    for repo in cfg.repos:
        activity.step(f"Check the label descriptions of {repo.slug}")
        try:
            for tag, label in repo.description_changes(github.labels(client, repo.slug)):
                if label:
                    writer.describe_label(db, label["id"], tag.description)
                    log.info("%s: description of %s set", repo.slug, tag.label)
                else:
                    writer.create_label(
                        db, "write_label_descriptions", repo.slug, tag.label, tag.description
                    )
        except Exception as e:
            if github.stops(e):
                raise
            log.warning("%s: label description write failed: %r", repo.slug, e)


def apply_stored(
    db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer
) -> None:
    """Make the label changes of each run of `store.unsent`, while the setting `write_labels` is on.

    A run whose labels went on gets `labels.applied` true. An error of one PR that
    `github.stops` does not match is logged, and the next poll tries again.
    """
    for pr, run, found in store.unsent(db, cfg, assigner.relabel_since(db, store.now())):
        if not writer.on(db, "write_labels"):
            return
        with github.of_one_pr(pr["repo"], pr["number"], "label write"):
            activity.step(f"Write the labels of {pr['repo']}#{pr['number']}")
            classify.send_labels(db, cfg, client, writer, pr["repo"], pr["node_id"], found)
            if not found["applied"]:
                text = store.json_text(found | {"applied": True})
                with store.write(db):
                    db.execute("UPDATE run SET labels = ? WHERE id = ?", (text, run["id"]))
            log.info("%s labels applied", classify.tag(pr["repo"], pr["number"], run["id"]))


def poll(
    db: sqlite3.Connection,
    cfg: Config,
    client: github.Client,
    read_token: Callable[[], str],
    writer: github.Writer,
    max_runs: int | None = None,
    parallel: int | None = None,
) -> None:
    """Make one poll: read the Claude usage, refresh the PR facts, `make_runs`, then read the
    usage again, also after an error. `parallel`, if given, replaces the `max_concurrent_runs`
    setting.

    An error that is not of one PR raises. See DESIGN.md, "Errors".
    """
    read_usage = usage_reader(db)
    read_usage(True)
    try:
        facts.refresh(db, cfg, client, store.now())
        make_runs(db, cfg, client, read_token, writer, max_runs, read_usage, parallel)
    finally:
        read_usage(True)


def make_runs(
    db: sqlite3.Connection,
    cfg: Config,
    client: github.Client,
    read_token: Callable[[], str],
    writer: github.Writer,
    max_runs: int | None,
    read_usage: Callable[[bool], None] | None = None,
    parallel: int | None = None,
) -> None:
    """The poll after the facts refresh: the label writes that are on, then the due runs.

    Read the due runs again before each hand-out, so that a new request goes next. A PR gets one
    run, and one more for each request. At most one run is a `prompt` run: before another one, the
    next poll reads the PRs and the usage again. Hand out at most `max_runs` runs, or no limit if
    None, with at most the `max_concurrent_runs` setting in flight, or `parallel` if given. A change
    of the setting applies at the next hand-out. First delete the `request` rows of PRs that are not
    open: they never run. No run starts while the usage limits (`usage_hold`) or the runs a day
    (`store.day_runs`) hold the runs. Before each run, call `read_usage(False)` if given (see
    `usage_reader`). After an error that is not `classify.Failed`, hand out no more runs, wait for
    the runs in flight, and raise the error of this thread, else the first error of a run in
    hand-out order. An error of this thread that is not an `Exception`, such as Ctrl-C, sets
    `claude.STOP`, which stops the runs in flight.
    """
    describe_labels(db, cfg, client, writer)
    apply_stored(db, cfg, client, writer)
    with store.write(db):
        db.execute(
            "DELETE FROM request WHERE NOT EXISTS (SELECT 1 FROM pr WHERE pr.repo = request.repo"
            " AND pr.number = request.number AND pr.state = 'open')"
        )
    # The rows with a higher id are of the runs of this call, which `started` counts.
    last_id = db.execute("SELECT coalesce(max(id), 0) FROM run").fetchone()[0]
    started, errors, running = [], [], set()
    # The hand-out index of each run, so that errors come in hand-out order.
    order = {}
    todo = due(db, cfg, store.now())
    _log_header(db, cfg, todo, max_runs)
    activity.step("Model runs", len(todo))
    start = time.monotonic()
    # The PR, the start time and the trigger of each run handed out.
    handed = {}
    shown = [start]

    def progress() -> None:
        """Log the runs in flight, at most once in `PROGRESS_SECONDS`."""
        clock = time.monotonic()
        busy = [v for f, v in handed.items() if not f.done()]
        if clock - shown[0] < PROGRESS_SECONDS or not busy:
            return
        shown[0] = clock
        query = "SELECT repo, number, id FROM run WHERE status = 'running' AND id > ?"
        ids = {(r["repo"], r["number"]): r["id"] for r in db.execute(query, (last_id,))}
        text = ", ".join(
            f"{classify.tag(slug, n, ids.get((slug, n)))[:-1]} ({store.span(clock - t)})"
            for slug, n, t, _ in busy
        )
        log.info("%s in progress: %s", store.count(len(busy), "run"), text)

    def next_due() -> tuple[sqlite3.Row, str] | None:
        """Return the first due run that this call can hand out. A failed run waits for the next
        poll, and a request waits for the run of its PR in flight."""
        had_run = {v[:2] for v in handed.values()}
        busy = {handed[f][:2] for f in running}
        prompt = all(v[3] != "prompt" for v in handed.values())
        for pr, trigger in due(db, cfg, store.now(), prompt):
            if (pr["repo"], pr["number"]) not in (busy if trigger == "manual" else had_run):
                return pr, trigger
        return None

    with ThreadPoolExecutor(MAX_CONCURRENT_RUNS, thread_name_prefix="run") as pool:
        try:
            while True:
                # Wait for a free worker if all are busy; else only collect the finished runs.
                limit = parallel or int(assigner.settings(db)["max_concurrent_runs"])
                new, running = _collect(running, limit - 1, order, progress)
                errors += new
                if errors:
                    break
                if (found := next_due()) is None:
                    if not running:
                        break
                    # A request can come while the last runs are in flight.
                    new, running = _collect(
                        running, len(running) - 1, order, progress, REQUEST_SECONDS
                    )
                    errors += new
                    continue
                pr, trigger = found
                if read_usage:
                    read_usage(False)
                now = store.now()
                if _check_usage(db, now):
                    break
                day = store.day_runs(db, now, started, last_id)
                if day["held"]:
                    text = "runs held: %d in the last 24 hours (limit %d)"
                    log.info(text, day["count"], day["limit"])
                    break
                if max_runs is not None and len(started) >= max_runs:
                    break
                # The new usage read, or a pause during it.
                if trigger == "prompt" and store.prompt_hold(db, now):
                    continue
                started.append(store.ts(now))
                slug, number = pr["repo"], pr["number"]
                args = (cfg, client, read_token, writer, slug, number, trigger)
                future = pool.submit(_run_one, *args)
                order[future] = len(started)
                handed[future] = (slug, number, time.monotonic(), trigger)
                running.add(future)
            errors += _collect(running, 0, order, progress)[0]
        except BaseException as e:
            if not isinstance(e, Exception):
                claude.STOP.set()
            errors.insert(0, e)
            errors += _collect(running, 0, order, progress)[0]
    for e in errors[1:]:
        if not isinstance(e, claude.Stopped):
            log.error("another error while the runs stopped: %r", e)
    if started:
        query = "SELECT status, count(*) FROM run WHERE id > ? GROUP BY status"
        counts = dict(db.execute(query, (last_id,)).fetchall())
        text = ", ".join(f"{n} {status}" for status, n in sorted(counts.items())) or "no run row"
        log.info(
            "poll: %s in %s: %s",
            store.count(len(started), "run"),
            store.span(time.monotonic() - start),
            text,
        )
    if errors:
        raise errors[0]


def _log_header(db: sqlite3.Connection, cfg: Config, todo: list, max_runs: int | None) -> None:
    """Log the header of the runs of a poll: the open PRs, the due runs and the usage state."""
    global _held
    now = store.now()
    triggers = Counter(trigger for _, trigger in todo)
    due_text = ", ".join(f"{triggers[t]} {t}" for t in TRIGGER_RANK if triggers[t])
    text = f"{store.count(len(todo), 'run')} due ({due_text})" if todo else "no run due"
    if todo and max_runs is not None and max_runs < len(todo):
        text += f", at most {max_runs} in this poll"
    prs = len(store.open_prs(db, cfg))
    log.info("poll: %s, %s; %s", store.count(prs, "open PR"), text, usage_state(db, now))
    # The header shows the usage state, so `_check_usage` logs only a later change.
    _held = bool(store.usage_holds(db, now))


def _collect(
    running: set, keep: int, order: dict, progress, seconds: float = math.inf
) -> tuple[list, set]:
    """Wait until at most `keep` runs of `running` are in flight, but at most `seconds`, in steps of
    `TICK`. Call `progress()` at each step.

    Return the errors of the finished runs in hand-out order (`order`), and the runs in flight.
    """
    done = set()
    end = time.monotonic() + seconds
    while True:
        progress()
        finished, running = wait(running, TICK if len(running) > keep else 0, FIRST_COMPLETED)
        done |= finished
        activity.advance(len(finished))
        if len(running) <= keep or time.monotonic() >= end:
            errors = [f.exception() for f in sorted(done, key=order.get)]
            return [e for e in errors if e is not None], running


def _run_one(cfg, client, read_token, writer, slug, number, trigger) -> None:
    """Make one run in a worker thread, on its own database connection.

    `classify.run` logs the run. Raise each error but `classify.Failed`. Raise `claude.Stopped` if
    `claude.STOP` is set. After a `manual` run, delete the `request` row of the PR, also if the run
    raised, so that a request gives one run. A stopped run keeps the row for the next start.
    """
    if claude.STOP.is_set():
        raise claude.Stopped
    with (
        activity.loop("Run", (slug, number)),
        contextlib.closing(store.connect(store.path(cfg))) as db,
    ):
        stopped = False
        try:
            classify.run(db, cfg, client, read_token, writer, slug, number, trigger)
        except classify.Failed:
            pass
        except claude.Stopped:
            stopped = True
            raise
        finally:
            if trigger == "manual" and not stopped:
                with store.write(db):
                    db.execute("DELETE FROM request WHERE repo = ? AND number = ?", (slug, number))


def _log_dispatch(db: sqlite3.Connection, dispatch_id: int) -> None:
    """Log the reviewer and the picks of a dispatch."""
    query = "SELECT reviewer, picks FROM dispatch WHERE id = ?"
    reviewer, picks = db.execute(query, (dispatch_id,)).fetchone()
    prs = ", ".join(f"{p['repo']}#{p['number']}" for p in json.loads(picks))
    log.info("dispatch %d for %s: %s", dispatch_id, reviewer, prs or "no PR")


def checker(db: sqlite3.Connection, cfg: Config) -> Callable[..., None]:
    """Return `check_in(step, failed={})`, which writes the `daemon` row that `/status` shows.

    A step of None is the stop of the daemon. An error is only logged.
    """
    started = store.ts(store.now())

    def check_in(step: str | None, failed: Mapping[str, str] = {}) -> None:
        now = store.now()
        minutes = STEP_MINUTES.get(step, cfg.poll_minutes)
        due = None if step is None else store.ts(now + timedelta(minutes=minutes))
        row = (started, store.ts(now), step or "stopped", due, store.json_text(failed))
        try:
            docs_at = docs.built(cfg)
            with store.write(db):
                db.execute(
                    "INSERT INTO daemon (id, started_at, at, step, due, failed, docs_at)"
                    " VALUES (1, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                    " (started_at, at, step, due, failed, docs_at) = (excluded.started_at,"
                    " excluded.at, excluded.step, excluded.due, excluded.failed, excluded.docs_at)",
                    (*row, docs_at and store.ts(docs_at)),
                )
        except Exception:
            log.exception("the check-in of the daemon failed")

    return check_in


def read_login(db: sqlite3.Connection) -> None:
    """Store when the Claude login ends. An error is only logged, and the old value stays."""
    try:
        ends = claude.login_ends()
        with store.write(db):
            db.execute("UPDATE daemon SET login_ends = ?", (ends and store.ts(ends),))
    except Exception as e:
        # Only the type: the text can hold the output of the CLI.
        log.warning("the end of the Claude login is not known: %s", type(e).__name__)


def folder_size(path: Path) -> int:
    """The bytes of the files in a folder; 0 if it does not exist."""
    total = 0
    for folder, _, names in os.walk(path):
        for name in names:
            # git can delete a file during the walk.
            with contextlib.suppress(FileNotFoundError):
                total += os.lstat(os.path.join(folder, name)).st_size
    return total


def measure(db: sqlite3.Connection, cfg: Config) -> None:
    """Store the sizes of the folders that `/status` shows. The walk is too slow for a request. An
    error is only logged, and the old values stay."""
    try:
        sizes = folder_size(cfg.var / "git"), folder_size(cfg.var / "docs")
        with store.write(db):
            db.execute("UPDATE daemon SET git_bytes = ?, docs_bytes = ?", sizes)
    except Exception as e:
        log.warning("the sizes of the folders are not known: %r", e)


def daemon(
    db: sqlite3.Connection,
    cfg: Config,
    client: github.Client,
    read_token: Callable[[], str],
    writer: github.Writer,
    wake: threading.Event,
    wake_push: threading.Event,
) -> None:
    """Loop: the docs if `docs.stale`, the Claude usage, refresh, the assigner sync, the label
    writes, the due runs, the usage again, refresh, the assigner steps, then sleep until `wake` is
    set or `poll_minutes` are over. If `can_go_on`, there is no sleep.
    Set `wake_push` after the sync, before each run and after the assigner steps. When `claude.STOP`
    is set, return or raise `claude.Stopped`.

    After a failed refresh of the docs, the next one is after `config.DOCS_RETRY`.

    The assigner steps run only if no refresh raised.
    Each step, each run handed out, the sleep and the stop are a check-in (`checker`).
    """
    assigner.init(db, cfg)
    with store.write(db):
        # The class of the author and the sizes come from the config, which can have changed. A
        # refresh reads each open PR with no `additions`.
        db.execute("UPDATE pr SET additions = NULL WHERE state = 'open'")
    read_usage = usage_reader(db)
    check_in = checker(db, cfg)
    # The time of the first error of each step since its last end with no error.
    failed = {}
    docs_tried = None

    @contextlib.contextmanager
    def step(name: str, message: str, trace: bool = True):
        """Check in, then run the block. An error is logged with `message` and is in `failed` until
        the step ends with no error."""
        check_in(name, failed)
        try:
            yield
            failed.pop(name, None)
        except Exception as e:
            failed.setdefault(name, store.ts(store.now()))
            log.error("%s: %r", message, e, exc_info=trace)

    def before_run(force: bool) -> None:
        check_in("runs", failed)
        # The check run of the PR of the last run.
        wake_push.set()
        read_usage(force)

    try:
        while not claude.STOP.is_set():
            now, go_on = store.now(), False
            retry = "docs" in failed
            if now - docs_tried >= DOCS_RETRY if retry else docs.stale(cfg, now):
                docs_tried = now
                log.info("daemon: refresh the docs")
                activity.step("Refresh the docs")
                with step("docs", "the refresh of the docs stopped"):
                    if bad := docs.build(cfg):
                        raise RuntimeError(f"no fetch of {', '.join(bad)}")
            with step("PRs", "the PR facts refresh stopped"):
                activity.step("Read the Claude usage")
                read_usage(False)
                read_login(db)
                # No run is in flight here. A run can stay `running` if the write of its end failed.
                interrupt(db)
                facts.refresh(db, cfg, client, store.now())
                assigner.sync(db, cfg, store.now())
                wake_push.set()
                activity.step("Measure the folders")
                measure(db, cfg)
            if "PRs" not in failed:
                # The error can hold the output of the CLI: a repr, and no traceback.
                with step("runs", "the runs stopped", trace=False):
                    make_runs(db, cfg, client, read_token, writer, None, before_run)
                activity.step("Read the Claude usage")
                read_usage(True)
                with step("dispatches", "the assigner steps stopped"):
                    # The runs can take hours.
                    facts.refresh(db, cfg, client, store.now())
                    now = store.now()
                    activity.step("Dispatch")
                    assigner.sync(db, cfg, now)
                    for made in assigner.scheduled_dispatches(db, cfg, now):
                        _log_dispatch(db, made)
                    go_on = can_go_on(db, cfg)
                wake_push.set()
            if go_on and "runs" not in failed:
                continue
            log.info("daemon: sleep %d min", cfg.poll_minutes)
            activity.step("")
            check_in("sleep", failed)
            wake.wait(cfg.poll_minutes * 60)
            # Before the loop reads the database, so that no later wake is lost.
            wake.clear()
    finally:
        check_in(None, failed)
