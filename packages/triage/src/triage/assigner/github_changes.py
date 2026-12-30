"""The assignees and the review requests that GitHub must get from the assignments.

The database only: `triage.push` makes the writes. See DESIGN.md, "GitHub writes".
"""

import sqlite3
from dataclasses import dataclass

from .. import store
from .tables import find_reviewer_row, gave_up, open_assignments


@dataclass(frozen=True)
class Change:
    """One assignee or review request to add to or to remove from a PR."""

    repo: str
    number: int
    reviewer: str
    kind: str
    """`assignee` or `review_request`."""
    add: bool
    added: bool
    """For a removal: whether the bot added the value. Then it can remove it, if no person set it
    again."""
    given_up: bool = False
    """For a removal: whether the bot can remove the value also if a person set it."""


def applies_to_github(db: sqlite3.Connection, login: str) -> bool:
    """Whether the switch "Apply assignments to GitHub" of a reviewer is on."""
    row = find_reviewer_row(db, login)
    return row is not None and row["apply_to_github"] == 1


def github_changes(db: sqlite3.Connection, cfg, pr) -> list[Change]:
    """The changes of an open PR, for the reviewers whose switch is on.

    A `human` assignment gets no write while it is open: the reviewer is an assignee already.
    """
    key = (pr["repo"], pr["number"])
    query = "SELECT * FROM on_github WHERE repo = ? AND number = ?"
    rows = {(r["reviewer"].lower(), r["kind"]): r for r in db.execute(query, key)}
    wanted = {}
    for a in open_assignments(db, *key):
        if a["source"] == "human":
            continue
        wanted[a["reviewer"].lower(), "assignee"] = a
        if a["state"] == "active":
            wanted[a["reviewer"].lower(), "review_request"] = a
    given_up = _given_up(db, cfg, pr)
    out = []
    for login, kind in sorted((rows.keys() ^ wanted.keys()) | given_up.keys()):
        row, a = rows.get((login, kind)), wanted.get((login, kind))
        if not applies_to_github(db, login) or (a and not _may_add(cfg, pr, kind, a)):
            continue
        added = row is not None and row["added"] == 1
        name = given_up.get((login, kind)) or (a or row)["reviewer"]
        out.append(Change(*key, name, kind, a is not None, added, (login, kind) in given_up))
    return out


def _given_up(db, cfg, pr) -> dict[tuple[str, str], str]:
    """The reviewers with "Inherit assignments" on that a person made an assignee of the PR, and who
    `gave_up` the PR after that. A key is as in `github_changes`, and a value is the login."""
    held = {a["reviewer"].lower() for a in open_assignments(db, pr["repo"], pr["number"])}
    out = {}
    for x in store.loads(pr["assignees"]):
        r = cfg.reviewer(x["login"])
        if r is None or not x["human"] or r.login.lower() in held:
            continue
        inherits = find_reviewer_row(db, r.login)["inherit_assignments"]
        if inherits and gave_up(db, pr, r.login, x["at"]):
            out[r.login.lower(), "assignee"] = r.login
    return out


def _may_add(cfg, pr, kind: str, a) -> bool:
    """Whether the bot may add a value for the assignment `a`."""
    if pr["draft"] or not cfg.is_reviewer(a["reviewer"]):
        return False
    return kind == "assignee" or not a["other_reviewer"]


def store_change(db: sqlite3.Connection, change: Change, added: bool) -> None:
    """Store that a change is done: a row for a value to add, no row for a value to remove."""
    key = (change.repo, change.number, change.reviewer, change.kind)
    with store.write(db):
        if change.add:
            db.execute(
                "INSERT OR REPLACE INTO on_github (repo, number, reviewer, kind, at, added)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (*key, store.ts(store.now()), int(added)),
            )
        else:
            db.execute(
                "DELETE FROM on_github WHERE repo = ? AND number = ? AND reviewer = ? AND kind = ?",
                key,
            )
