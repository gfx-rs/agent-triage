"""The push of the assignments to GitHub. See DESIGN.md, "GitHub writes"."""

import logging
import sqlite3

from . import activity, assigner, github, store
from .config import Config

log = logging.getLogger(__name__)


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
