"""The pool of PRs that a dispatch can give, and the "needs a human look" list."""

import sqlite3
from collections import Counter
from datetime import datetime, timedelta

from .. import store
from .order import author_prs, in_order, orders
from .priority import priority
from .tables import all_open, find_pr_row, find_reviewer_row, gave_up, open_assignments, settings

# How long an open review request of a person keeps a PR out of the pool, if the reviewer inherits
# assignments.
REQUEST_AGE = timedelta(days=21)


def rank(db: sqlite3.Connection, pr) -> int:
    """The rank of a PR among the open non-draft PRs of its author in its repository, from 1.

    `in_order` gives the order.
    """
    others = [p for p in author_prs(db, pr["repo"], pr["author"]) if p["number"] != pr["number"]]
    return ranks([*others, pr], orders(db))[pr["repo"], pr["number"]]


def ranks(prs, orders: dict) -> dict[tuple[str, int], int]:
    """The `rank` of each of `prs`, all the open PRs, by `(repo, number)`. `orders` is the result of
    `order.orders`."""
    before, out = Counter(), {}
    for pr in in_order(prs, orders):
        author = pr["repo"], pr["author"].lower()
        out[pr["repo"], pr["number"]] = before[author] + 1
        before[author] += not pr["draft"]
    return out


def human_requests(pr) -> list[dict]:
    """The review requests of the PR that a person made, oldest first. An entry with no `human` flag
    is of a person."""
    return [q for q in store.loads(pr["requests"]) if q.get("human", True)]


def decisions(pr, cfg) -> list[tuple]:
    """Each reviewer of the config, less the author, that has a review of the PR other than a
    `COMMENTED` one, with the newest such review."""
    newest = {x["by"].lower(): x for x in store.loads(pr["reviews"]) if x["state"] != "COMMENTED"}
    newest.pop(pr["author"].lower(), None)
    return [(r, newest[r.login.lower()]) for r in cfg.reviewers if r.login.lower() in newest]


def _asked(pr) -> dict[str, str]:
    """The time of the newest request of a person for each reviewer, by login in lower case."""
    return {q["reviewer"].lower(): q["at"] for q in human_requests(pr)}


def approvals(pr, cfg) -> dict[str, str]:
    """The time of the approval of each reviewer with no write access, by login in lower case.

    An approval does not count if a later request of a person asks that reviewer again.
    """
    asked = _asked(pr)
    return {
        r.login.lower(): x["at"]
        for r, x in decisions(pr, cfg)
        if not r.write and x["state"] == "APPROVED" and asked.get(r.login.lower(), "") <= x["at"]
    }


def new_commits(pr, review: dict, s: dict, now: datetime) -> bool:
    """Whether the head of the PR is not the commit of `review`, and both are at least
    `new_commits_days` old."""
    at = pr["committed_at"]
    if at is None or review.get("head") in (None, pr["head_sha"]):
        return False
    return now - store.parse(max(at, review["at"])) >= timedelta(days=s["new_commits_days"])


def waits_on_author(pr, cfg, s: dict, now: datetime) -> str | None:
    """Why the PR waits on its author, or None.

    It waits if one of the `decisions` requests changes, no later request of a person asks that
    reviewer again, and the PR has no `new_commits` after it.
    """
    asked = _asked(pr)
    for r, x in decisions(pr, cfg):
        if x["state"] != "CHANGES_REQUESTED" or asked.get(r.login.lower(), "") > x["at"]:
            continue
        if not new_commits(pr, x, s, now):
            return f"waits on its author: changes requested by {x['by']} at {x['at']}"
    return None


def check(db, cfg, pr, run, assignments, rank: int, s: dict, now: datetime) -> tuple:
    """`(reason, None)` for the first pool rule that the PR fails, else `(None, entry)`.

    `run` is its classification, and `assignments` its open ones.
    """
    if pr["state"] != "open":
        return f"PR is {pr['state']}", None
    if pr["draft"]:
        return "PR is a draft", None
    if run is None:
        return "no AI review", None
    if assignments:
        return f"{assignments[0]['state']} assignment of {assignments[0]['reviewer']}", None
    for r, x in decisions(pr, cfg):
        if r.write and x["state"] == "APPROVED":
            return f"approved by {r.login} at {x['at']}", None
    reason = waits_on_author(pr, cfg, s, now)
    if reason:
        return reason, None
    for q in human_requests(pr):
        new = now - store.parse(q["at"]) < REQUEST_AGE
        r = cfg.is_reviewer(q["reviewer"]) and find_reviewer_row(db, q["reviewer"])
        waits = r and r["inherit_assignments"] and new and q.get("open", True)
        if waits and not gave_up(db, pr, r["login"], q["at"]):
            return f"review requested from {q['reviewer']} at {q['at']}", None
    entry = priority(pr, run, s, now, rank, cfg)
    if s[f"share_{entry['category']}"] <= 0:
        return "the share of its category is 0", None
    if approved := approvals(pr, cfg):
        entry["approved_at"] = min(approved.values())
    return None, entry


def is_blocked(db: sqlite3.Connection, pr, login: str) -> bool:
    """Whether an assignment of `login` on the PR ended as `given_back`."""
    row = db.execute(
        "SELECT 1 FROM assignment WHERE repo = ? AND number = ? AND reviewer = ?"
        " AND end_reason = 'given_back'",
        (pr["repo"], pr["number"], login),
    ).fetchone()
    return row is not None


def scan(db: sqlite3.Connection, cfg, now: datetime, reviewer: str | None = None) -> tuple:
    """`(entries, excluded)` for the open non-draft PRs, each sorted by `(repo, number)`.

    `entries` is the pool, less the PRs that `reviewer` wrote, is blocked from or, with no write
    access, that have `approvals`. The entry of a PR with `approvals` has `approved_at`, the time of
    the oldest one. `excluded` holds `{"repo", "number", "reason"}` for each other PR.
    """
    s = settings(db)
    write = reviewer is None or cfg.reviewer(reviewer).write
    entries, excluded = [], []
    prs = store.open_prs(db, cfg)
    runs, assignments, rank_of = store.classifications(db), all_open(db), ranks(prs, orders(db))
    for pr in (p for p in prs if not p["draft"]):
        key = pr["repo"], pr["number"]
        reason, entry = check(db, cfg, pr, runs.get(key), assignments[key], rank_of[key], s, now)
        if reason is None and reviewer is not None and pr["author"].lower() == reviewer.lower():
            reason = "own PR"
        if reason is None and reviewer is not None and is_blocked(db, pr, reviewer):
            reason = "blocked"
        if reason is None and not write and "approved_at" in entry:
            reason = "approved with no write access"
        if reason is None:
            entries.append(entry)
        else:
            excluded.append({"repo": pr["repo"], "number": pr["number"], "reason": reason})
    return entries, excluded


def pool(db: sqlite3.Connection, cfg, now: datetime) -> list[dict]:
    """The pool entries, sorted by `(repo, number)`."""
    return scan(db, cfg, now)[0]


def first_for_prompt(db: sqlite3.Connection, cfg, prs: list, now: datetime):
    """The one of `prs`, open PRs with a classification, that gets the next `prompt` run.

    A security or serious-fix verdict goes first, then the highest weight in the pool. A PR that is
    not in the pool has no weight.
    """
    weights = {(e["repo"], e["number"]): e["weight"] for e in pool(db, cfg, now)}
    runs = store.classifications(db)

    def key(pr) -> tuple[bool, float]:
        at = pr["repo"], pr["number"]
        # The refresh loop can close a PR after the caller read it.
        output = store.loads(runs[at]["output"]) if at in runs else {}
        serious = any(output.get(k, {}).get("verdict") for k in ("security", "serious_fix"))
        return serious, weights.get(at, 0)

    return max(prs, key=key)


def pool_reason(db: sqlite3.Connection, cfg, repo: str, number: int, now: datetime) -> str | None:
    """The first pool rule that the PR fails, as a short text, or None if it is in the pool."""
    pr = find_pr_row(db, repo, number)
    if pr is None:
        return "no PR facts"
    run, held = store.classification(db, repo, number), open_assignments(db, repo, number)
    return check(db, cfg, pr, run, held, rank(db, pr), settings(db), now)[0]


def needs_look(db: sqlite3.Connection, cfg, now: datetime) -> list[dict]:
    """Open PRs with an injection verdict on the current head, or that failed too often.

    Each item has `repo`, `number`, `title`, `url`, `kind` (`injection` or `failures`), `run_id`
    and `text`: the quote, or the error of the last failed run. A failed run counts if
    `triage.store.is_failure` counts it at `now`.
    """
    on_head = "run.head_sha = pr.head_sha"
    hostile = store.classifications(
        db, f"{on_head} AND json_extract(run.output, '$.injection.verdict')"
    )
    runs = store.open_runs(db, on_head)
    failed = {}
    for key, found in runs.items():
        counted = [r for r in found if store.is_failure(r, now)]
        if len(counted) >= cfg.max_failures and not any(r["status"] == "ok" for r in found):
            failed[key] = counted[-1]
    out = []
    for pr in store.open_prs(db, cfg) if hostile or failed else ():
        key = pr["repo"], pr["number"]
        item = {"repo": pr["repo"], "number": pr["number"], "title": pr["title"], "url": pr["url"]}
        if run := hostile.get(key):
            text = store.loads(run["output"])["injection"]["quote"]
            out.append(item | {"kind": "injection", "run_id": run["id"], "text": text})
        elif run := failed.get(key):
            out.append(item | {"kind": "failures", "run_id": run["id"], "text": run["error"]})
    return out
