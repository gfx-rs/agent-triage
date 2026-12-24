"""The assignees and the review requests that GitHub must get from the assignments.

The database only: `triage.push` makes the writes. See DESIGN.md, "GitHub writes".
"""

import json
import sqlite3
from dataclasses import dataclass

from .. import store
from .pool import human_requests
from .tables import find_reviewer_row, open_assignments


@dataclass(frozen=True)
class Change:
    """One assignee or review request to add to or to remove from a PR."""

    repo: str
    number: int
    reviewer: str
    kind: str
    """`assignee` or `review_request`."""
    add: bool
    ours: bool
    """True if the bot made the value that can be on GitHub now. Only then can the bot remove it."""


def applies_to_github(db: sqlite3.Connection, login: str) -> bool:
    """Whether the switch "Apply assignments to GitHub" of a reviewer is on."""
    row = find_reviewer_row(db, login)
    return row is not None and row["apply_to_github"] == 1


def github_changes(db: sqlite3.Connection, cfg) -> list[Change]:
    """The changes of the open PRs, one PR after the other, for the reviewers whose switch is on."""
    out = []
    for pr in store.open_prs(db, cfg):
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
        for login, kind in sorted(rows.keys() | wanted.keys()):
            row, a = rows.get((login, kind)), wanted.get((login, kind))
            if not applies_to_github(db, login) or (a and not _add(pr, kind, row, a)):
                continue
            ours = row is not None and row["added"] == 1 and not _set_by_person(pr, row)
            out.append(Change(*key, (a or row)["reviewer"], kind, a is not None, ours))
    return out


def _add(pr, kind: str, row, a) -> bool:
    """Whether to add the value that the assignment `a` wants, with its `on_github` row or None."""
    if pr["draft"]:
        return False
    if kind == "assignee":
        return row is None
    return not a["other_reviewer"] and (row is None or row["at"] < a["active_since"])


def _set_by_person(pr, row) -> bool:
    """Whether a person set the value of an `on_github` row again after the row."""
    if row["kind"] == "assignee":
        found = [(x["login"], x["at"] or "") for x in json.loads(pr["assignees"]) if x["human"]]
    else:
        found = [(q["reviewer"], q["at"]) for q in human_requests(pr)]
    return any(x.lower() == row["reviewer"].lower() and at > row["at"] for x, at in found)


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
