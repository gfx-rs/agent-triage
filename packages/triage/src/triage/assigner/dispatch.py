"""Weighted random dispatches of PRs for a reviewer, their replay, and the scheduled dispatches."""

import json
import math
import random
import secrets
import sqlite3
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .. import store
from .pool import scan
from .tables import (
    SCHEDULES,
    assignment,
    audit,
    insert_assignment,
    reviewer,
    reviewers,
    settings,
)

KINDS = ("scheduled", "one_more", "fill")


def choose(entries: list[dict], seed: int, wanted: int, s: dict) -> tuple[list[float], list[dict]]:
    """Steps 4 to 6 of a dispatch: the keys and the picks. `s` holds the share of each category."""
    rng = random.Random(seed)
    keys = []
    for e in entries:
        u = rng.random()
        keys.append(math.log(u) / e["weight"] if u > 0 else -math.inf)
    approved = [e for e in entries if "approved_at" in e]
    picks = sorted(approved, key=lambda e: e["approved_at"])[:wanted]
    # An entry of an older dispatch has no category: its weight alone set the order.
    left = {}
    for i in sorted(range(len(entries)), key=lambda i: -keys[i]):
        if "approved_at" not in entries[i]:
            left.setdefault(entries[i].get("category", "maintainer"), []).append(i)
    while left and len(picks) < wanted:
        category = "maintainer"
        # With the settings of an older dispatch, the PRs of maintainers go first.
        if category not in left or "share_maintainer" in s:
            [category] = rng.choices(list(left), [s[f"share_{c}"] for c in left])
        picks.append(entries[left[category].pop(0)])
        if not left[category]:
            del left[category]
    return keys, [{"repo": e["repo"], "number": e["number"]} for e in picks]


def replay(row) -> list[dict]:
    """The picks of steps 4 to 6 on the stored pool, seed and settings of a `dispatch` row."""
    pool, settings = json.loads(row["pool"]), json.loads(row["settings"])
    return choose(pool, row["seed"], row["wanted"], settings)[1]


def due_day(db: sqlite3.Connection, me: dict, hour: int, now: datetime) -> date | None:
    """The day whose scheduled dispatch of the reviewer `me` is due: the newest day of its schedule
    whose `hour` is past in its time zone. None if that day or a later one has a scheduled dispatch,
    if the reviewer is paused, or if the hour was past when its last pause ended.
    """
    days = SCHEDULES[me["schedule"]]
    if me["paused"] or not days:
        return None
    zone = ZoneInfo(me["timezone"])
    local = now.astimezone(zone)
    day = local.date()
    if local.hour < hour:
        day -= timedelta(days=1)
    while day.weekday() not in days:
        day -= timedelta(days=1)
    if store.ts(datetime.combine(day, time(hour), zone)) <= me["resumed_at"]:
        return None
    done = db.execute(
        "SELECT 1 FROM dispatch WHERE kind = 'scheduled' AND reviewer = ? AND local_date >= ?",
        (me["login"], day.isoformat()),
    ).fetchone()
    return None if done else day


def dispatch(
    db: sqlite3.Connection,
    cfg,
    login: str,
    kind: str,
    actor: str,
    now: datetime,
    *,
    seed: int | None = None,
) -> int | None:
    """Run one dispatch for a reviewer of the config and return the id of its `dispatch` row.

    A `scheduled` dispatch runs only if the reviewer has a `due_day`; else it returns None.
    `seed` is for tests; else it is `secrets.randbits(63)`.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown dispatch kind {kind}")
    with store.write(db):
        me = reviewer(db, cfg, login)
        s = settings(db)
        local_date = None
        if kind == "scheduled":
            day = due_day(db, me, s["dispatch_hour"], now)
            if day is None:
                return None
            local_date = day.isoformat()
        wanted = 1 if kind == "one_more" else max(0, me["free"])
        entries, excluded = scan(db, cfg, now, me["login"])
        if seed is None:
            seed = secrets.randbits(63)
        keys, picks = choose(entries, seed, wanted, s)
        for e, key in zip(entries, keys, strict=True):
            e["key"] = key
        at = store.ts(now)
        dispatch_id = db.execute(
            "INSERT INTO dispatch (reviewer, actor, at, kind, local_date, seed, wanted, settings,"
            " write_free, pool, excluded, picks, skips)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                me["login"],
                actor,
                at,
                kind,
                local_date,
                seed,
                wanted,
                json.dumps(s),
                "{}",
                store.pack(json.dumps(entries)),
                json.dumps(excluded),
                json.dumps(picks),
                "[]",
            ),
        ).lastrowid
        by_pr = {(e["repo"], e["number"]): e for e in entries}
        for pick in picks:
            e = by_pr[pick["repo"], pick["number"]]
            weight = e["weight"]
            reason = f"dispatch {dispatch_id} ({kind}): {e['category']}, weight {weight:.2f}"
            if "approved_at" in e:
                reason += f"; approved with no write access at {e['approved_at']}"
            cols = {"dispatch_id": dispatch_id, "weight": weight}
            new_id = insert_assignment(db, pick, me["login"], "dispatch", at, **cols)
            audit(db, at, actor, "assignment", new_id, None, assignment(db, new_id), reason)
    return dispatch_id


def dispatch_order(db: sqlite3.Connection, cfg) -> list[dict]:
    """The reviewers of the config in the order of their dispatches, when several run in a row: a
    random one, so that no reviewer always gets the first choice of the pool.
    """
    everyone = reviewers(db, cfg)
    random.SystemRandom().shuffle(everyone)
    return everyone


def scheduled_dispatches(db: sqlite3.Connection, cfg, now: datetime) -> list[int]:
    """Run the `scheduled` dispatch of each reviewer of the config, in the `dispatch_order`. Return
    the ids of those that ran."""
    order = dispatch_order(db, cfg)
    ids = (dispatch(db, cfg, r["login"], "scheduled", "daemon", now) for r in order)
    return [i for i in ids if i is not None]
