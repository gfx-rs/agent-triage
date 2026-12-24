"""The push of the assignments to GitHub. See DESIGN.md, "GitHub writes"."""

import itertools
import logging
import sqlite3

from . import assigner, github
from .config import Config

log = logging.getLogger(__name__)


def push(db: sqlite3.Connection, cfg: Config, client: github.Client, writer: github.Writer) -> None:
    """Make each change of `assigner.github_changes` on GitHub, and store it.

    A change that GitHub refuses is logged once and not made again. An error of one PR that
    `github.stops` does not match is logged, and the next push tries again.
    """
    if writer.token is None:
        return
    changes = assigner.github_changes(db, cfg)
    for (repo, number), group in itertools.groupby(changes, lambda c: (c.repo, c.number)):
        with github.of_one_pr(repo, number, "assignment write"):
            now = github.people(client, repo, number)
            if now is None:
                continue
            for c in group:
                if c.add and now["draft"]:
                    continue
                added = c.ours
                if c.add != (c.reviewer.lower() in now[c.kind]) and (c.add or c.ours):
                    added = writer.set_person(db, c)
                    text = (repo, number, "add" if c.add else "remove", c.kind, c.reviewer)
                    if added:
                        log.info("%s#%d: %s %s %s", *text)
                    else:
                        log.warning("%s#%d: GitHub refused to %s %s %s", *text)
                assigner.store_change(db, c, added)
