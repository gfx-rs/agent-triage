"""The push of the assignments and the check runs to GitHub. See DESIGN.md, "GitHub writes"."""

import logging
import sqlite3
import threading

from . import activity, assigner, claude, github, store
from .config import Config
from .web import views

log = logging.getLogger(__name__)

# The seconds after each write of a check run. GitHub allows 80 such writes a minute.
CHECK_PAUSE = 1


def push(db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer) -> None:
    """Make each change of `assigner.github_changes` on GitHub, and store it.

    A change that GitHub refuses is logged once and not made again, but the removal of an assignee
    that a person set is tried at each push. An error of one PR that
    `github.stops` does not match is logged, and the next push tries again.
    """
    if writer.token is None:
        return
    prs = store.open_prs(db, cfg)
    activity.step("Apply the assignments to GitHub", len(prs))
    for pr in prs:
        activity.advance()
        repo, number = pr["repo"], pr["number"]
        if not (changes := assigner.github_changes(db, cfg, pr)):
            continue
        with github.of_one_pr(repo, number, "assignment write"):
            now = github.people(client, repo, number)
            if now is None:
                continue
            for c in changes:
                if c.add and now["draft"]:
                    continue
                by_person = now[c.kind].get(c.reviewer.lower())
                # A value that is there stays if the bot needs it, or if it is not of the bot and
                # the reviewer did not give it up.
                if c.add:
                    write = by_person is None
                else:
                    write = by_person is not None and (c.given_up or c.added and not by_person)
                done = write and writer.set_person(db, c)
                if write:
                    text = (repo, number, "add" if c.add else "remove", c.kind, c.reviewer)
                    if done:
                        log.info("%s#%d: %s %s %s", *text)
                    else:
                        log.warning("%s#%d: GitHub refused to %s %s %s", *text)
                assigner.store_change(db, c, done)


def push_checks(
    db: sqlite3.Connection, cfg: Config, writer: github.Writer, wake: threading.Event
) -> None:
    """Write the `views.status_line` of each open PR whose check run is of another commit or has
    another line, and store it. Return after a write if `wake` is set: there is newer data to push.

    A draft gets no new check run, but one of its head is changed. An error of one PR is as in
    `push`. After an error, the next push makes a new check run in place of a change.
    """
    if not writer.on(db, "write_checks"):
        return
    old = {(r["repo"], r["number"]): r for r in db.execute("SELECT * FROM pr_check")}
    heads = {(p["repo"], p["number"]): p["head_sha"] for p in store.open_prs(db, cfg)}
    classified, others, _ = views.index(
        db, cfg, assigner.settings(db), store.now(), only=heads, detail=True
    )
    activity.step("Write the check runs", len(heads))
    for view in classified + others:
        activity.advance()
        repo, number, line = view["repo"], view["number"], views.status_line(view)
        head, last = heads[repo, number], old.get((repo, number))
        if last is not None and last["head_sha"] != head:
            last = None
        if last["line"] == line if last else view["draft"]:
            continue
        url = f"{cfg.web.base_url.rstrip('/')}/pr/{repo}/{number}"
        with github.of_one_pr(repo, number, "check run write"):
            db.execute("DELETE FROM pr_check WHERE repo = ? AND number = ?", (repo, number))
            check = writer.set_check(db, repo, head, last and last["id"], line, url)
            db.execute(
                "INSERT INTO pr_check (repo, number, head_sha, id, line) VALUES (?, ?, ?, ?, ?)",
                (repo, number, head, check, line),
            )
        if claude.STOP.wait(CHECK_PAUSE):
            raise claude.Stopped
        if wake.is_set():
            return
