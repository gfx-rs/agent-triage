"""The order that an author gives their open PRs in a repository, in place of the oldest first."""

import json
import sqlite3
from datetime import datetime

from .. import store
from .tables import audit


def orders(db: sqlite3.Connection) -> dict[tuple[str, str], sqlite3.Row]:
    """The stored orders, by the repository and the author in lower case."""
    return {(r["repo"], r["author"].lower()): r for r in db.execute("SELECT * FROM pr_order")}


def is_placed(pr, order) -> bool:
    """Whether a row of `orders` has the PR. A PR that became ready after the save has no place."""
    return pr["number"] in store.loads(order["numbers"]) and pr["ready_at"] <= order["at"]


def in_order(prs, orders: dict) -> list:
    """`prs` in the order of their ranks: those of the stored order of their author, then the
    others, oldest `ready_at` first.
    """

    def key(pr) -> tuple:
        row = orders.get((pr["repo"], pr["author"].lower()))
        numbers = store.loads(row["numbers"]) if row else []
        place = numbers.index(pr["number"]) if row and is_placed(pr, row) else len(numbers)
        return place, pr["ready_at"], pr["number"]

    return sorted(prs, key=key)


def author_prs(db: sqlite3.Connection, repo: str, author: str) -> list[sqlite3.Row]:
    """The open PRs of an author in a repository that are not drafts, `in_order`."""
    rows = db.execute(
        "SELECT repo, number, author, author_id, author_class, draft, ready_at FROM pr"
        " WHERE repo = ? AND lower(author) = lower(?) AND state = 'open' AND draft = 0",
        (repo, author),
    )
    return in_order(rows, orders(db))


def is_author(prs, user_id: int | None) -> bool:
    """Whether the GitHub account `user_id` opened each of `prs`, at least one. The login does not
    count: another account can take it after a rename."""
    return bool(prs) and user_id is not None and all(p["author_id"] == user_id for p in prs)


def set_order(
    db: sqlite3.Connection,
    repo: str,
    author: str,
    numbers: list[int] | None,
    actor: str,
    now: datetime,
    *,
    user_id: int | None,
    maintainer: bool,
) -> None:
    """Store the order of the `author_prs`, or delete it if `numbers` is None.

    `actor` has the account `user_id`: raise `PermissionError` if it is neither a `maintainer` nor
    `is_author` of these PRs. Raise `ValueError` if `numbers` is not a permutation of them, or if
    the rank has no effect for the author. With no change, write nothing.
    """
    with store.write(db):
        prs = author_prs(db, repo, author)
        if not maintainer and not is_author(prs, user_id):
            raise PermissionError
        if not prs or prs[0]["author_class"] != "contributor":
            raise ValueError("The PRs of this author have no order.")
        old = [p["number"] for p in prs]
        key = (repo, prs[0]["author"])
        reasons = [] if maintainer else [f"account {user_id}"]
        if numbers is None:
            gone = db.execute("DELETE FROM pr_order WHERE repo = ? AND author = ?", key)
            if not gone.rowcount:
                return
            numbers = [p["number"] for p in in_order(prs, {})]
            reasons.insert(0, "reset")
        elif sorted(numbers) != sorted(old):
            raise ValueError("The open PRs changed. Load the page again.")
        elif numbers == old:
            return
        else:
            db.execute(
                "INSERT OR REPLACE INTO pr_order (repo, author, numbers, actor, at)"
                " VALUES (?, ?, ?, ?, ?)",
                (*key, json.dumps(numbers), actor, store.ts(now)),
            )
        subject = f"{repo} {key[1]}"
        audit(db, store.ts(now), actor, "order", subject, old, numbers, ", ".join(reasons) or None)
