"""The sync of the assignments with the PR facts."""

import json
import math
import sqlite3
from datetime import datetime, timedelta

from .. import store
from .pool import human_requests, rank
from .priority import priority
from .tables import (
    IN_A_SLOT,
    assignment,
    audit,
    find_pr_row,
    find_reviewer_row,
    insert_assignment,
    open_assignments,
    settings,
)

ACTOR = "daemon"

# End reasons that also end the partner of the assignment.
PARTNER_ENDS = ("expired", "returned", "unassigned", "removed", "given_back")

# End reasons of a `co` assignment after which its partner waits for a new co-reviewer.
CO_LEAVES = ("returned", "removed", "given_back")


def sync(db: sqlite3.Connection, cfg, now: datetime) -> None:
    """Apply the `removed` rule and the sync rules to the assignments, in one transaction."""
    at = store.ts(now)
    with store.write(db):
        s = settings(db)
        query = "SELECT id FROM assignment WHERE state != 'ended' ORDER BY id"
        ids = [r[0] for r in db.execute(query)]
        for assignment_id in ids:
            apply_rules(db, cfg, assignment_id, s, now, at)
        if not cfg.simulate_no_assignments:
            _human_assignees(db, cfg, s, now, at)
            _unassigned(db, at)


def apply_rules(db, cfg, assignment_id: int, s: dict, now: datetime, at: str) -> None:
    """The `removed` rule and rules 1 to 5 for one assignment.

    Each rule sees the changes of the rules before it. A review of the co-reviewer also counts for
    its partner. After it, a request for one of the two counts for both.
    """
    a = assignment(db, assignment_id)
    if a["state"] == "ended":
        return
    if cfg.reviewer(a["reviewer"]) is None:
        end(db, a, "removed", f"removed: {a['reviewer']} is not in [[reviewer]]", at)
        return
    if a["repo"] not in {r.slug for r in cfg.repos}:
        end(db, a, "removed", f"removed: {a['repo']} is not in [[repo]]", at)
        return
    pr = find_pr_row(db, a["repo"], a["number"])
    if pr is None:
        return
    if pr["state"] in ("closed", "merged"):
        end(db, a, pr["state"], f"rule 1: PR is {pr['state']}", at)
        return
    # The newest review of each login, and the newest request of a person for it: the time and the
    # login.
    reviewed = {x["by"].lower(): (x["at"], x["by"]) for x in json.loads(pr["reviews"])}
    asked = {q["reviewer"].lower(): (q["at"], q["reviewer"]) for q in human_requests(pr)}
    me = a["reviewer"].lower()
    partner = a["partner_id"] and assignment(db, a["partner_id"])["reviewer"].lower()
    co = me if a["source"] == "co" else partner
    review_at, by = max((reviewed[x] for x in {me, co} if x in reviewed), default=("", ""))
    state, since = a["state"], a["active_since"]
    if state == "active" and review_at > since:
        state = "reviewed"
        new = {"state": state} | no_other(a)
        change(db, a, new, f"rule 2: review of {by} at {review_at}", at)
    if state == "reviewed":
        # Before the review of the co-reviewer, a request for one is not a request for both.
        askable = {me, partner} if reviewed.get(co, ("",))[0] > since else {me}
        ask_at, who = max((asked[x] for x in askable if x in asked), default=("", ""))
        after = review_at or since
        if ask_at > after:
            state, since = "active", ask_at
            reason = f"rule 3: review request for {who} at {since} after review at {after}"
            change(db, a, {"state": state, "active_since": since}, reason, at)
    if state == "active" and a["source"] != "human":
        # A request for one of a pair is a request for both.
        after = max(since, *(asked.get(x, ("",))[0] for x in (me, partner)))
        other_at, other = _other_review(db, cfg, pr, reviewed, after)
        if other != a["other_reviewer"]:
            if other:
                reason = f"rule 4: review of {other} at {other_at}, who has no assignment of the PR"
            else:
                reason = f"rule 4: the review of {a['other_reviewer']} does not count"
            change(db, a, {"other_reviewer": other}, reason, at)
    days = s["expire_days"]
    since = max(since, pr["ready_at"])
    expired = days > 0 and not pr["draft"] and now - store.parse(since) > timedelta(days=days)
    if state == "active" and a["source"] != "human" and not a["other_reviewer"] and expired:
        end(db, a, "expired", f"rule 5: active and ready since {since}, over {days} days", at)


def _other_review(db, cfg, pr, reviewed: dict, since: str) -> tuple[str, str | None]:
    """The newest review after `since` of a write reviewer that did not write the PR and has no open
    assignment of it: the time and the login, or None as the login. `reviewed` maps each login in
    lower case to its newest review.
    """
    held = {a["reviewer"].lower() for a in open_assignments(db, pr["repo"], pr["number"])}
    writers = {r.login.lower(): r.login for r in cfg.reviewers if r.write}
    able = writers.keys() - held - {pr["author"].lower()}
    found = [(reviewed[x][0], writers[x]) for x in able if x in reviewed]
    return max((x for x in found if x[0] > since), default=("", None))


def no_other(a) -> dict:
    """The change that clears `other_reviewer` of an assignment, if it is set."""
    return {"other_reviewer": None} if a["other_reviewer"] else {}


def change(db, a: dict, new: dict, reason: str, at: str, actor: str = ACTOR) -> None:
    """Set columns of an assignment and write the audit row."""
    old = {k: a[k] for k in new}
    sets = ", ".join(f"{k} = ?" for k in new)
    db.execute(f"UPDATE assignment SET {sets} WHERE id = ?", (*new.values(), a["id"]))
    audit(db, at, actor, "assignment", a["id"], old, new, reason)
    a.update(new)


def end(db, a: dict, end_reason: str, reason: str, at: str, actor: str = ACTOR) -> None:
    """End an assignment. If it is a `co` and the end reason is in `CO_LEAVES`, its partner waits
    for a new co-reviewer; else if the end reason is in `PARTNER_ENDS`, its partner ends.
    """
    new = {"state": "ended", "ended_at": at, "end_reason": end_reason} | no_other(a)
    change(db, a, new, reason, at, actor)
    if a["partner_id"] is None:
        return
    partner = assignment(db, a["partner_id"])
    if partner["state"] == "ended":
        return
    if a["source"] == "co" and end_reason in CO_LEAVES:
        why = f"co-reviewer {a['id']} ended as {end_reason}, so it waits for a co-reviewer"
        change(db, partner, {"partner_id": None}, why, at, actor)
    elif end_reason in PARTNER_ENDS:
        why = f"partner of assignment {a['id']}, which ended as {end_reason}"
        end(db, partner, "partner", why, at, actor)


def _human_assignees(db, cfg, s: dict, now: datetime, at: str) -> None:
    """Rule 6: a `human` assignment for each human assignee that is a reviewer of the config.

    The author of the PR gets none. Rules 2 and 3 apply to the assignment before the slot count,
    and rule 4 again to the other assignments of the PR.
    """
    for pr in (p for p in store.open_prs(db, cfg) if not p["draft"]):
        for x in json.loads(pr["assignees"]):
            r = cfg.reviewer(x["login"])
            if not x["human"] or r is None or r.login.lower() == pr["author"].lower():
                continue
            held = open_assignments(db, pr["repo"], pr["number"])
            if any(a["reviewer"].lower() == r.login.lower() for a in held):
                continue
            new_id = insert_assignment(db, pr, r.login, "human", at, active_since=x["at"] or at)
            if x["at"]:
                reason = f"rule 6: GitHub assignee, set by {x['by']} at {x['at']}"
            else:
                reason = "rule 6: GitHub assignee, the assign event is unknown"
            audit(db, at, ACTOR, "assignment", new_id, None, assignment(db, new_id), reason)
            for assignment_id in (new_id, *(a["id"] for a in held)):
                apply_rules(db, cfg, assignment_id, s, now, at)
            if assignment(db, new_id)["state"] == "active":
                _return_over_limit(db, cfg, r.login, new_id, s, now, at)


def _return_over_limit(db, cfg, login: str, human_id: int, s: dict, now, at: str) -> None:
    """Rule 6: end active `dispatch` and `co` assignments of an over-limit reviewer as `returned`.

    `dispatch` assignments go first, then `co`. In each, the category with the lowest share goes
    first and PRs of maintainers go last, then the lowest current weight; ties by the newest
    assignment.
    """
    limit = find_reviewer_row(db, login)["queue_limit"]
    active = db.execute(f"{IN_A_SLOT} AND reviewer = ?", (login,)).fetchall()
    over = len(active) - limit
    if over <= 0:
        return
    bot = [a for a in active if a["source"] in ("dispatch", "co")]
    weighed = [(a["source"] == "co", *_share_and_weight(db, cfg, a, s, now), -a["id"]) for a in bot]
    for _, _, weight, minus_id in sorted(weighed)[:over]:
        a = assignment(db, -minus_id)
        reason = (
            f"rule 6: {login} is over the limit {limit} after human assignment {human_id};"
            f" dispatch before co, then lowest category share, then lowest current weight;"
            f" {a['source']}, weight {weight:.2f}"
        )
        end(db, a, "returned", reason, at)


def _share_and_weight(db, cfg, a, s: dict, now: datetime) -> tuple[float, float]:
    """The category share and the current weight of the PR of an assignment. The share is infinite
    for a PR of a maintainer. Both are 0 for a PR with no `ok` run."""
    pr = find_pr_row(db, a["repo"], a["number"])
    run = store.classification(db, a["repo"], a["number"])
    if pr is None or run is None:
        return 0, 0
    entry = priority(pr, run, s, now, rank(db, pr), cfg)
    category = entry["category"]
    share = math.inf if category == "maintainer" else s[f"share_{category}"]
    return share, entry["weight"]


def _unassigned(db, at: str) -> None:
    """Rule 7: end each `human` assignment whose reviewer is no longer an assignee of the PR."""
    rows = db.execute(
        "SELECT * FROM assignment WHERE source = 'human' AND state != 'ended' ORDER BY id"
    ).fetchall()
    for a in rows:
        pr = find_pr_row(db, a["repo"], a["number"])
        if pr is None:
            continue
        logins = {x["login"].lower() for x in json.loads(pr["assignees"])}
        if a["reviewer"].lower() not in logins:
            reason = f"rule 7: {a['reviewer']} is not an assignee of the PR"
            end(db, dict(a), "unassigned", reason, at)
