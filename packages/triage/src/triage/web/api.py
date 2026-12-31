"""The JSON API: one table of its routes, which also makes the OpenAPI document and the page `/api`.

A route has the access of the page with the same data, and a write also has its handler. `pick`
makes each answer of a read from its schema: a field goes out only if the schema names it. `app`
imports this module only in `create_app`, as this module imports `app`.
"""

import functools
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from starlette.responses import JSONResponse, Response

from .. import activity, assigner, posting, run_queue, store
from . import app, views

# The parts of a JSON schema. `null` permits null, and `note` adds a description.
STR, INT, NUM, BOOL = ({"type": t} for t in ("string", "integer", "number", "boolean"))
TIME = STR | {"format": "date-time"}
OBJECT = {"type": "object"}
REFS = "#/components/schemas/"
# The schemas with a name, by name.
SHAPES: dict[str, dict] = {}


def null(schema: dict) -> dict:
    if "type" not in schema:
        return {"anyOf": [schema, {"type": "null"}]}
    out = schema | {"type": [schema["type"], "null"]}
    return out | {"enum": [*schema["enum"], None]} if "enum" in schema else out


def note(schema: dict, text: str) -> dict:
    return schema | {"description": text}


def one_of(*values: str) -> dict:
    return STR | {"enum": list(values)}


def many(schema: dict) -> dict:
    return {"type": "array", "items": schema}


def by_key(schema: dict) -> dict:
    """An object whose keys are data."""
    return {"type": "object", "additionalProperties": schema}


def obj(fields: dict, optional: dict | None = None) -> dict:
    """An object with all of `fields`, and those of `optional` only in some answers."""
    return OBJECT | {"required": list(fields), "properties": fields | (optional or {})}


def rows(fields: dict, optional: dict | None = None) -> dict:
    """A list of objects."""
    return many(obj(fields, optional))


def shape(name: str, fields: dict, optional: dict | None = None, text: str = "") -> dict:
    """Name an `obj`, and return the reference to it."""
    SHAPES[name] = obj(fields, optional) | ({"description": text} if text else {})
    return {"$ref": REFS + name}


def resolve(schema: dict) -> dict:
    """The schema that a reference, or a schema or null, stands for."""
    if "anyOf" in schema:
        return resolve(schema["anyOf"][0])
    return SHAPES[schema["$ref"].removeprefix(REFS)] if "$ref" in schema else schema


def pick(schema: dict, value):
    """`value` as JSON data with only the properties that `schema` names. A time becomes text."""
    if value is None:
        return None
    schema = resolve(schema)
    if "properties" in schema:
        must = schema["required"]
        items = schema["properties"].items()
        return {k: pick(s, value[k]) for k, s in items if k in must or k in value}
    if "additionalProperties" in schema:
        return {k: pick(schema["additionalProperties"], v) for k, v in value.items()}
    if "items" in schema:
        return [pick(schema["items"], x) for x in value]
    return store.ts(value) if isinstance(value, datetime) else value


# The PRs.

CONFIDENCE = one_of(*views.CONFIDENCE, "unknown")
CATEGORY = one_of(*views.CATEGORIES.values())
STATUS = null(one_of(views.PHASES[0], *views.REVIEW_STATES.values()))
PHASE = one_of("No reviewer", views.FINAL, *views.PHASES)
HOSTILE = "Written by a model that read the PR."
REF = {"repo": note(STR, "`owner/name`."), "number": INT}
PR_REF = obj(REF)

ACTOR = shape("Actor", {"actor": note(STR, "A login."), "at": TIME})
FRESHNESS = shape(
    "Freshness",
    {
        "repo": STR,
        "at": note(null(TIME), "The last read of the PRs from GitHub."),
        "stale": note(BOOL, "The read is late: the data can be old."),
    },
)
SIZE = shape(
    "Lines",
    {"size": null(INT), "added": null(INT), "removed": null(INT)},
    text="Changed lines. Null before the first read that has them.",
)
REVIEWER_STATUS = {
    "login": STR,
    "status": note(STATUS, "The state of the review on GitHub. Null with no review."),
    "new_commits": note(BOOL, "The PR has commits after the review."),
}
REVIEW_STATUS = shape("ReviewStatus", REVIEWER_STATUS)
OTHER_REVIEW = shape("OtherReview", REVIEWER_STATUS | {"phase": PHASE})
AI_QUEUE = shape(
    "Place",
    {
        "running": BOOL,
        "position": note(null(INT), "From 1. Null while the review runs."),
        "minutes": note(null(INT), "The estimated time to the start. Null if a limit holds it."),
    },
    text="The place of the PR in the queue of the AI reviews.",
)
FACTORS = obj(dict.fromkeys(views.FACTORS, NUM))
PRIORITY_FIELDS = {
    "type": one_of(*views.TYPES, "unknown"),
    "impact": one_of(*views.IMPACTS, "unknown"),
    "category": CATEGORY,
    "weight": note(NUM, "The chance of the PR against the others of its category."),
    "factors": note(FACTORS, "The weight is their product."),
    "inputs": obj(
        {
            "author_class": one_of(*views.AUTHOR_CLASSES, "unknown"),
            "author_merged": null(INT),
            "size": note(INT, "Changed source lines."),
            "rank": note(INT, "The place among the open PRs of the author, from 1."),
            "days": note(NUM, "Days since the PR was ready for review."),
        }
    ),
}
PRIORITY = shape("Priority", PRIORITY_FIELDS)
SUMMARY_FIELDS = REF | {
    "title": STR,
    "author": STR,
    "author_class": one_of(*views.AUTHOR_CLASSES, "unknown"),
    "author_merged": note(null(INT), "Merged PRs of the author in the repository."),
    "state": one_of("open", "closed", "merged"),
    "draft": BOOL,
    "lines": note(
        obj({"Source": SIZE, "Test": SIZE, "Generated": SIZE}), "By the class of the file."
    ),
    "ready_at": TIME,
    "updated_at": TIME,
    "assignees": many(STR),
    "reviewers": many(REVIEW_STATUS),
    "phase": null(PHASE),
    "classified": note(BOOL, "The PR has a public result. Only then it has the optional fields."),
    "ai_queue": null(AI_QUEUE),
}
CLASSIFIED_FIELDS = {"labels": note(many(STR), "Labels that the review selects.")}
CLASSIFIED_FIELDS |= PRIORITY_FIELDS
PR_SUMMARY = shape("PRSummary", SUMMARY_FIELDS, CLASSIFIED_FIELDS)
FINDING = shape(
    "Finding",
    {
        "path": null(STR),
        "start_line": note(null(INT), "The first line of a range that ends at `line`."),
        "line": null(INT),
        "href": note(null(STR), "The place on GitHub."),
        "title": STR,
        "text": note(STR, "Paragraphs, lists with `- ` and code blocks in ``` lines."),
        "suggestion": note(
            null(STR),
            "The code that replaces the lines. An empty text deletes them. The `sections` of the"
            " run have the patches with the old lines.",
        ),
        "blocking": BOOL,
        "confidence": CONFIDENCE,
    },
    {"comment_url": note(null(STR), "Its comment on GitHub. Only in the answer of a PR.")},
    text=HOSTILE,
)
REVIEW = shape(
    "Review",
    {
        "run_id": INT,
        "verdict": one_of("Possible problems", "Minor problems", "No findings"),
        "confidence": null(one_of("low", "medium", "high")),
        "model": STR,
        "at": TIME,
        "head": note(STR, "The commit that the model read."),
        "outdated": note(BOOL, "The PR has another head."),
        "findings": many(FINDING),
    },
)
RELATED_FIELDS = REF | {
    "relation": note(STR, "Such as `blocked_by` or `duplicate`."),
    "confidence": CONFIDENCE,
    "reason": STR,
    "href": note(null(STR), "A path of this site, or a URL of GitHub."),
    "state": note(null(STR), "`closed` or `merged`. Null for an open or an unknown one."),
}
RELATED = shape("Related", RELATED_FIELDS)
TEXT = shape(
    "Text",
    {
        "summary": STR,
        "authorship": null(one_of(*views.AUTHORSHIP.values())),
        "verdicts": rows(
            {
                "name": STR,
                "value": STR,
                "tone": note(STR, "The color of the page."),
                "confidence": CONFIDENCE,
                "reason": STR,
            }
        ),
        "related": many(RELATED),
    },
    text=HOSTILE,
)
LABEL_FIELDS = {
    "label": STR,
    "origin": note(
        one_of("path", "model", "both", "human", "not_human"),
        "Who selected it, or, for a label that is only on GitHub, who set it.",
    ),
    "status": many(STR),
    "dropped": note(BOOL, "A path label that the model dropped."),
    "reason": null(STR),
}
LABELS = shape(
    "Labels",
    {"labels": rows(LABEL_FIELDS | {"confidence": null(CONFIDENCE)})},
)
PRIVATE_LABELS = shape(
    "PrivateLabels",
    {
        "run_id": null(INT),
        "withheld": note(BOOL, "The run has an injection verdict: none of its labels goes on."),
        "labels": rows(
            LABEL_FIELDS | {"new": BOOL, "human": note(null(BOOL), "Null if it is not on GitHub.")},
            {"confidence": null(CONFIDENCE)},
        ),
    },
)
COLORS = by_key(note(STR, "6 hex digits."))
COLORS_TEXT = "The colors of GitHub. A key is a label in lower case."
ASSIGNMENT_FIELDS = REF | {
    "id": INT,
    "reviewer": STR,
    "source": note(one_of("dispatch", "manual", "human"), "`human`: an assignee on GitHub."),
    "dispatch_id": null(INT),
    "state": one_of("active", "reviewed", "ended"),
    "created_at": TIME,
    "active_since": TIME,
    "ended_at": null(TIME),
    "end_reason": null(STR),
    "weight": note(null(NUM), "At the dispatch."),
    "other_reviewer": note(null(STR), "Who reviewed the PR while this reviewer did not."),
    "expires": note(null(TIME), "Only in the last days before it."),
    "shared_with": note(null(STR), "Another reviewer with write access who has the PR too."),
}
OPEN_FIELDS = {
    "status": STATUS,
    "new_commits": BOOL,
    "phase": PHASE,
}
ASSIGNMENT = shape("Assignment", ASSIGNMENT_FIELDS, OPEN_FIELDS)
AUDIT = shape(
    "Audit",
    {
        "id": INT,
        "at": TIME,
        "actor": note(STR, "A login, `daemon` or `config`."),
        "kind": note(
            STR,
            "Such as `setting`, `reviewer`, `assignment`, `request`, `order`, `post` or `author`.",
        ),
        "subject": note(
            STR, "A setting, a login, the id of an assignment, a PR or `owner/name author`."
        ),
        "old": note({}, "The value before the change. The form depends on the kind."),
        "new": {},
        "reason": null(STR),
    },
    {
        "repo": note(null(STR), "Of the assignment, as the two below."),
        "number": null(INT),
        "reviewer": null(STR),
    },
)
RUN_STATUS = one_of("running", "ok", "failed")
TRIGGER = one_of(*run_queue.TRIGGER_RANK)
RUN_FIELDS = {
    "id": INT,
    "trigger": TRIGGER,
    "status": RUN_STATUS,
    "started_at": TIME,
    "finished_at": null(TIME),
    "seconds": null(NUM),
    "model": STR,
    "effort": STR,
    "cost_usd": null(NUM),
    "error": null(STR),
}
REQUEST = shape(
    "Request", REF | {"actor": STR, "at": TIME}, text="A run that a maintainer asked for."
)
OUTPUT = note(null(OBJECT), f"The output of the model. Its form can change. {HOSTILE}")
PR_PRIVATE = shape(
    "PRPrivate",
    {
        "review": null(REVIEW),
        "labels": PRIVATE_LABELS,
        "trigger": note(null(TRIGGER), "Of the run that is due."),
        "run_reason": note(STR, "Why a run is due or not."),
        "request": null(REQUEST),
        "running": BOOL,
        "pool_reason": note(null(STR), "Why the PR is not in the pool. Null: it is."),
        "can_assign": BOOL,
        "assignments": many(ASSIGNMENT),
        "other_reviews": note(many(OTHER_REVIEW), "Of reviewers with no assignment."),
        "blocked": rows({"login": STR, "at": TIME}),
        "priority": null(PRIORITY),
        "run_id": null(INT),
        "output": OUTPUT,
        "related": note(null(many(RELATED)), f"Of the output. {HOSTILE}"),
        "runs": many(shape("PRRun", RUN_FIELDS | {"head_sha": STR, "base_sha": null(STR)})),
        "audit": many(AUDIT),
    },
    text="Also for a PR with no public result.",
)
POST = shape(
    "Post",
    {
        "run_id": note(INT, "The `run` of the write."),
        "findings": note(
            rows(
                {
                    "can_post": BOOL,
                    "status": note(
                        null(one_of("waiting", "posted", "failed")), "Null for one with no post."
                    ),
                    "error": note(null(STR), "Why the post failed."),
                    "review_url": note(null(STR), "The posted review on GitHub."),
                    "text": note(
                        null(STR),
                        "The Markdown of the comment with no footer, for a maintainer to edit. Null"
                        " for an author, and if `can_post` is false.",
                    ),
                }
            ),
            "One for each finding of the review, in the same order.",
        ),
    },
    text="What the user of the request can post on GitHub.",
)
PR = shape(
    "PR",
    {
        "url": note(null(STR), "The page on GitHub."),
        "head_sha": STR,
        "refreshed_at": null(TIME),
        "stale": SHAPES["Freshness"]["properties"]["stale"],
        "label_colors": note(COLORS, COLORS_TEXT),
    }
    | SUMMARY_FIELDS
    | {
        "post": note(null(POST), "Null if the user cannot post, or if there is no public finding."),
        "private": null(PR_PRIVATE),
    },
    CLASSIFIED_FIELDS
    | {
        "review": null(REVIEW),
        "text": note(null(TEXT), "Null for a review of an old prompt."),
        "label_table": LABELS,
    },
)
SHARES = rows(
    {
        "name": CATEGORY,
        "percent": note(NUM, "The share of the picks."),
        "key": note(STR, "The setting of the share."),
    }
)
RUN_REF = shape("RunRef", {"id": INT, "status": RUN_STATUS, "error": null(STR)})
PR_LIST = obj(
    {
        "prs": note(
            many(PR_SUMMARY),
            "The classified ones first: by category, then by weight. Then the others.",
        ),
        "categories": SHARES,
        "label_colors": note(by_key(COLORS), f"By repository. {COLORS_TEXT}"),
        "freshness": many(FRESHNESS),
        "private": null(
            shape(
                "PRListPrivate",
                {
                    "not_classified": rows(
                        REF
                        | {
                            "text": note(STR, "Why the PR has no result, and its place."),
                            "run": null(RUN_REF),
                            "running": BOOL,
                        }
                    ),
                    "requests": many(REQUEST),
                },
            )
        ),
    }
)


def _run_ref(run) -> dict | None:
    """The `RunRef` of a row of `store.open_runs`, or of a classification, which has no `error`."""
    if run is None:
        return None
    failed = run["status"] == "failed"
    return {"id": run["id"], "status": run["status"], "error": run["error"] if failed else None}


def prs(page) -> dict:
    settings, now = assigner.settings(page.db), store.now()
    classified, others, left = views.index(page.db, page.cfg, settings, now)
    private = None
    if page.maintainer:
        reasons = views.not_classified(page.db, page.cfg, left, settings, now)
        private = {
            "not_classified": [
                {"repo": repo, "number": number} | why | {"run": _run_ref(why["run"])}
                for (repo, number), why in reasons.items()
            ],
            "requests": store.requests(page.db).values(),
        }
    return {
        "prs": classified + others,
        "categories": views.shares(settings),
        "label_colors": views.label_colors(page.db),
        "freshness": views.freshness(page.db, page.cfg, now),
        "private": private,
    }


def pr(page) -> dict | None:
    if (found := app.pr_data(page)) is None:
        return None
    row, run, private = (found[k] for k in ("row", "run", "private"))
    if private:
        private |= {
            "priority": private["entry"],
            "run_id": run and run["id"],
            "output": run and json.loads(run["output"]),
            "related": private["said"] and private["said"]["related"],
            "audit": [_audit(a) for a in private["audit"]],
        }
    post = None
    # A draft has no public review.
    if found["posts"] and found["pr"].get("review"):
        post = {"run_id": run["id"], "findings": _posts(page, found)}
    return found["pr"] | {
        "url": views.github_url(row["repo"], row["number"]),
        "head_sha": row["head_sha"],
        "refreshed_at": found["fresh"]["at"],
        "stale": found["fresh"]["stale"],
        "label_colors": found["colors"],
        "post": post,
        "private": private,
    }


def _posts(page, found: dict) -> list[dict]:
    """The `findings` of `POST`, from `app.pr_data`."""
    out, repos = [], [r.slug for r in page.cfg.repos]
    for n, post in enumerate(found["posts"]):
        may, status = n in found["left"], post and post["status"]
        finding = found["pr"]["review"]["findings"][n]
        out.append(
            {
                "can_post": may,
                "status": "waiting" if status == "sending" else status,
                "error": post and post["error"],
                "review_url": post and post["review_url"],
                "text": posting.markdown(finding, repos) if may and page.maintainer else None,
            }
        )
    return out


CONTRIBUTOR = obj(
    {
        "login": STR,
        "author_class": one_of(*views.AUTHOR_CLASSES),
        "merged": INT,
        "repos": rows(
            {
                "repo": STR,
                "merged": note(null(INT), "Null for a bot."),
                "prs": note(many(PR_SUMMARY), "The open ones, in the order of the author."),
                "drafts": many(PR_SUMMARY),
                "order": note(null(ACTOR), "Who set the order. Null: oldest first."),
                "can_order": note(BOOL, "The user of this request can set the order."),
            }
        ),
        "automatic": note(BOOL, "The bot posts the findings on the PRs of the author by itself."),
        "auto_reviews": note(
            null(
                obj(
                    {
                        "choice": one_of(*app.CHOICES),
                        "default": note(BOOL, "What `default` stands for."),
                    }
                )
            ),
            "The choice for `automatic`. Null if the user of this request cannot change it.",
        ),
        "freshness": many(FRESHNESS),
    }
)


def contributor(page) -> dict | None:
    if (found := app.contributor_data(page)) is None:
        return None
    choice = found["choice"] and {"choice": found["choice"], "default": found["default"]}
    return found["author"] | {
        "automatic": found["automatic"],
        "auto_reviews": choice,
        "freshness": found["fresh"],
    }


LISTED = REF | {"title": STR, "run_id": INT}
SECURITY = obj(
    {
        "prs": rows(
            LISTED
            | {
                "reason": note(STR, HOSTILE),
                "reach": note(null(one_of("web", "native")), "Who can reach the problem."),
            }
        )
    }
)
NEEDS_LOOK = obj(
    {
        "prs": rows(
            LISTED
            | {
                "kind": one_of("injection", "failures"),
                "text": note(null(STR), "The quote of the PR, or the error of the last run."),
            }
        )
    }
)


def security(page) -> dict:
    return {"prs": views.security(page.db, page.cfg)}


def needs_look(page) -> dict:
    return {"prs": assigner.needs_look(page.db, page.cfg, store.now())}


# The queues.

GROUP = f"By group: {', '.join(f'`{x}`' for x in views.GROUPS)}. The first two use slots."
OVER = note(BOOL, "Over the queue limit.")
BOARD_FIELDS = {
    "login": STR,
    "write": note(BOOL, "The reviewer has write access."),
    "paused": BOOL,
    "queue_limit": INT,
    "active": note(INT, "PRs in slots."),
    "empty": note(INT, "Free slots."),
}
ZONE = note(STR, "IANA name.")
DISPATCH_KIND = one_of("scheduled", "fill", "one_more")
BOARD = shape(
    "Queue",
    BOARD_FIELDS
    | {
        "timezone": ZONE,
        "groups": note(
            by_key(
                many(
                    shape(
                        "QueueItem",
                        ASSIGNMENT_FIELDS
                        | {
                            "title": STR,
                            "author": STR,
                            "author_class": STR,
                            "lines": null(SUMMARY_FIELDS["lines"]),
                            "draft": BOOL,
                            "other_reviews": many(OTHER_REVIEW),
                            "again": note(BOOL, "The reviewer reviewed an earlier round."),
                            "over": OVER,
                            "phase": PHASE,
                        },
                        {k: OPEN_FIELDS[k] for k in ("status", "new_commits")},
                    )
                )
            ),
            GROUP,
        ),
        "last_dispatch": null(
            obj({"id": INT, "at": TIME, "kind": DISPATCH_KIND, "picks": note(INT, "The count.")})
        ),
        "next_dispatch": note(
            null(obj({"due": BOOL}, {"at": TIME})),
            "Null if none comes. With `due`, it waits for the AI reviews.",
        ),
    },
)
WAITING = shape(
    "FinalApproval",
    REF | {"title": STR, "author": STR, "by": many(STR), "at": note(TIME, "The oldest approval.")},
    text="A PR that only reviewers with no write access approved.",
)
QUEUE = obj({"queue": BOARD, "freshness": many(FRESHNESS)})
QUEUES = obj(
    {
        "reviewers": many(
            shape(
                "PublicQueue",
                BOARD_FIELDS
                | {
                    "groups": note(by_key(rows(REF | {"title": STR, "over": OVER})), GROUP),
                },
            )
        ),
        "waiting": many(WAITING),
        "freshness": many(FRESHNESS),
        "private": note(
            null(obj({"reviewers": many(BOARD), "waiting": many(WAITING)})),
            "With the PRs that the public view leaves out.",
        ),
    }
)


def queue(page) -> dict | None:
    found = app.queue_data(page)
    return found and {"queue": found["me"], "freshness": found["fresh"]}


def queues(page) -> dict:
    db, cfg, now = page.db, page.cfg, store.now()
    reviewers, waiting = views.public_boards(db, cfg, now)
    private = None
    if page.maintainer:
        private = {
            "reviewers": views.boards(db, cfg, now),
            "waiting": views.final_approvals(db, cfg, now),
        }
    fresh = views.freshness(db, cfg, now)
    return {"reviewers": reviewers, "waiting": waiting, "freshness": fresh, "private": private}


# The runs.

SEARCH = {"q": "An id. The answer has its row too, also if it is an older one."}
NEWEST = f"The newest {views.LIMIT}."
DAY_RUNS = shape(
    "DayRuns",
    {
        "count": note(INT, "The runs of the last 24 hours."),
        "limit": NUM,
        "held": BOOL,
        "until": note(null(TIME), "When the next run can start. Null if not held."),
    },
)
RUNNING = shape("Running", {"id": INT} | REF | {"trigger": TRIGGER, "started_at": TIME})
BACKLOG = shape(
    "Backlog",
    {
        "total": note(INT, "Open PRs with a review, less the drafts."),
        "current": note(INT, "Those with a review of the current prompt."),
        "due": INT,
        "day": DAY_RUNS,
        "run": null(RUNNING),
        "paused": BOOL,
        "reason": note(null(STR), "Why no run of the backlog can start."),
    },
    text="The PRs whose review is of an older prompt.",
)
RUNS = obj(
    {
        "runs": note(
            many(
                shape(
                    "RunSummary",
                    RUN_FIELDS
                    | REF
                    | {
                        "title": null(STR),
                        "tokens_in": note(INT, "With the cache writes and reads."),
                        "tokens_out": INT,
                    },
                )
            ),
            NEWEST,
        ),
        "waiting": rows(
            REF
            | {
                "title": STR,
                "trigger": TRIGGER,
                "position": INT,
                "minutes": SHAPES["Place"]["properties"]["minutes"],
            }
        ),
        "backlog": BACKLOG,
    }
)
TOKENS = shape(
    "Tokens",
    {},
    {
        "input": note(INT, "Not from the cache."),
        "output": note(INT, "With the thinking."),
        "thinking": INT,
        "cache_write": INT,
        "cache_read": INT,
    },
)
AT = note(null(NUM), "Seconds from the start of the attempt.")
RUN_PRIVATE = shape(
    "RunPrivate",
    {
        "trigger": TRIGGER,
        "error": null(STR),
        "cuts": note(many(STR), "The texts that were too long."),
        "output": OUTPUT,
        "labels": note(null(OBJECT), "What the run did with the labels."),
        "label_table": null(PRIVATE_LABELS),
        "attempts": rows(
            {
                "n": INT,
                "errors": many(STR),
                "raw_output": note({}, "The output before the checks."),
                "transcript": many(
                    shape(
                        "TranscriptEntry",
                        {
                            "kind": note(
                                one_of("text", "thinking", "tool_use", "tool_result", "cut"),
                                "`cut`: the transcript stops at its size limit.",
                            )
                        },
                        {
                            "at": NUM,
                            "id": note(STR, "Joins a `tool_result` to its `tool_use`."),
                            "tool": STR,
                            "input": note(STR, "JSON text."),
                            "text": STR,
                            "error": BOOL,
                            "cut": note(BOOL, "A text of the entry is cut."),
                        },
                    )
                ),
                "tool_calls": many(
                    shape(
                        "ToolCall",
                        {"tool": STR, "args": OBJECT, "chars": INT},
                        {
                            "items": note(many(OBJECT), "The issues and PRs that it gave."),
                            "error": null(STR),
                        },
                        text="As the server of the tools saw it.",
                    )
                ),
            }
        ),
        "before": null(INT),
        "after": null(INT),
    },
    text="`before` and `after` count each run of the PR.",
)
RUN = obj(
    REF
    | {k: RUN_FIELDS[k] for k in ("id", "status", "started_at", "finished_at", "seconds")}
    | {k: RUN_FIELDS[k] for k in ("model", "effort", "cost_usd")}
    | {
        "head_sha": STR,
        "base_sha": null(STR),
        "prompt_version": null(INT),
        "prompt_sha": note(null(STR), "The first 12 digits of the SHA-256."),
        "trees": note(null(by_key(STR)), "The commit of each tree that the model could read."),
        "docs": note(null(by_key(STR)), "The version of each doc."),
        "findings": note(null(many(FINDING)), "Null if the run is not public."),
        "text": null(TEXT),
        "label_table": null(LABELS),
        "system_prompt": null(STR),
        "schema": note(null(OBJECT), "The JSON schema of the output."),
        "sections": note(
            rows(
                {
                    "kind": note(STR, "Such as `file` or `comment`."),
                    "title": STR,
                    "path": null(STR),
                    "header": note(STR, "The line above the text, with metadata as JSON."),
                    "text": STR,
                }
            ),
            "The complete input, less its last line. Contributors wrote most of it.",
        ),
        "usage": obj(
            {
                "tokens": TOKENS,
                "seconds": note(null(NUM), "The time in the CLI."),
                "tool_calls": INT,
            }
        ),
        "attempts": rows(
            {
                "n": INT,
                "failed": BOOL,
                "cost_usd": null(NUM),
                "duration_ms": null(INT),
                "tokens": TOKENS,
                "tools": many(
                    shape("ToolUse", {"tool": STR, "at": AT, "seconds": null(NUM), "error": BOOL})
                ),
            }
        ),
        "before": note(null(INT), "The previous public run of the PR."),
        "after": null(INT),
        "private": null(RUN_PRIVATE),
    }
)


def runs(page) -> dict:
    now = store.now()
    return {
        "runs": views.runs(page.db, app.searched_id(page)),
        "waiting": views.waiting_runs(page.db, page.cfg, now),
        "backlog": views.prompt_backlog(page.db, views.system(page.db, page.cfg, now), now),
    }


def run(page) -> dict | None:
    run_id = page.request.path_params["id"]
    public = views.public_run(page.db, page.cfg, run_id)
    private = views.run_page(page.db, page.cfg, run_id) if page.maintainer else None
    if (found := public or private) is None:
        return None
    row, said = found["run"], public and public["said"]
    return row | {
        "seconds": found["seconds"],
        **{k: _loads(row[k]) for k in ("trees", "docs", "schema")},
        "findings": said and said["findings"],
        "text": said if said and "summary" in said else None,
        "label_table": public and public["labels"],
        "sections": found["sections"],
        "usage": found["usage"] | {"tokens": _tokens(found["usage"]["tokens"])},
        "attempts": [
            # Only the private attempts have a transcript.
            {"tools": views.public_tools(a.get("transcript", ()))}
            | a
            | {"tokens": _tokens(a["tokens"])}
            for a in found["attempts"]
        ],
        "before": public and public["before"],
        "after": public and public["after"],
        "private": private and _run_private(private),
    }


def _run_private(found: dict) -> dict:
    """The data of `RUN_PRIVATE`, from `views.run_page`."""
    row = found["run"]
    return found | {
        "trigger": row["trigger"],
        "error": row["error"],
        "cuts": _loads(row["cuts"]) or [],
        "output": _loads(row["output"]),
        "labels": _loads(row["labels"]),
        "label_table": found["labels"],
        "attempts": [a | {"raw_output": _loads(a["raw_output"])} for a in found["attempts"]],
    }


def _loads(text: str | None):
    return None if text is None else json.loads(text)


def _tokens(counts: dict) -> dict:
    return {name.replace(" ", "_"): n for name, n in counts.items()}


# The service.

WINDOW = {
    "key": note(null(STR), "`primary` is the session and `secondary` the week."),
    "label": STR,
    "used_percent": NUM,
    "window_minutes": null(NUM),
    "resets_at": null(TIME),
    "pace_stage": null(STR),
    "pace_summary": null(STR),
}
SERVICE_FIELDS = {
    "daemon": shape(
        "Daemon",
        {
            "status": one_of("Not started", "Sleeping", "Working", "Overdue", "Stopped"),
            "next": note(null(TIME), "The start of the next loop."),
            "failed": note(by_key(TIME), "The first error of each step that fails."),
            "docs_at": null(TIME),
            "login_ends": note(null(TIME), "The end of the Claude login."),
        },
        {
            "started_at": TIME,
            "at": note(TIME, "The start of the step."),
            "step": STR,
            "due": note(null(TIME), "When the next sign of life is due."),
        },
    ),
    "loops": rows(
        {
            "name": STR,
            "pr": null(PR_REF),
            "step": note(STR, "Empty while the loop waits for work."),
            "done": INT,
            "total": null(INT),
            "unit": note(STR, "What `done` counts, if there is no `total`."),
            "since": note(TIME, "The start of the step."),
        }
    ),
    "subscription": note(
        null(
            shape(
                "Subscription",
                {
                    "plan": null(STR),
                    "read_at": TIME,
                    "windows": rows(WINDOW),
                    "held": note(rows(WINDOW | {"limit": NUM}), "Those that hold the runs."),
                    "until": note(null(TIME), "The end of the hold. Null if not known."),
                    "cost": null(
                        obj(
                            {
                                "used": null(NUM),
                                "limit": null(NUM),
                                "currency": null(STR),
                                "period": null(STR),
                            }
                        )
                    ),
                },
            )
        ),
        "The use of the Claude subscription.",
    ),
    "day_runs": DAY_RUNS,
    "github_limits": rows(
        {
            "label": STR,
            "used": INT,
            "allowed": INT,
            "used_percent": NUM,
            "resets_at": null(TIME),
        }
    ),
}
AFTER = {"after": "An id. Only the lines after it."}
LINES = note(
    rows(
        {
            "id": INT,
            "at": TIME,
            "level": STR,
            "loop": STR,
            "text": STR,
            "trace": note(STR, "The Python traceback, or empty."),
        }
    ),
    "Newest first.",
)
STATUS_PAGE = obj(
    SERVICE_FIELDS
    | {
        "pool": note(INT, "The PRs that wait for a reviewer."),
        "waiting": note(by_key(INT), "The open PRs that wait for a run, by trigger."),
        "due": note(INT, "The runs that are due, less those of the backlog."),
        "running": many(RUNNING),
        "jobs": rows(
            {"step": STR, "last": null(TIME), "next": null(TIME)},
            {"due": INT, "held": BOOL},
        ),
        "backlog": BACKLOG,
        "storage": note(by_key(null(INT)), "Bytes."),
    }
)


def _service(page, now: datetime) -> dict:
    """The data of `SERVICE_FIELDS`."""
    return {
        "daemon": views.daemon_status(page.db, now),
        "loops": [
            asdict(x)
            | {"pr": x.pr and {"repo": x.pr[0], "number": x.pr[1]}, "since": _time(x.since)}
            for x in activity.stored_loops(page.db)
        ],
        "subscription": views.subscription(page.db, now),
        "day_runs": store.day_runs(page.db, now),
        "github_limits": views.github_limits(page.db, now),
    }


def _time(at: float) -> datetime:
    return datetime.fromtimestamp(at, UTC)


def log(page) -> dict:
    lines = activity.stored_lines(page.db, app.after_id(page))
    return {"lines": [asdict(x) | {"at": _time(x.at)} for x in lines]}


def activity_state(page) -> dict:
    return _service(page, store.now()) | log(page)


def status(page) -> dict:
    db, cfg, now = page.db, page.cfg, store.now()
    system, service = views.system(db, cfg, now), _service(page, now)
    boards = views.boards(db, cfg, now)
    return (
        system
        | service
        | {
            "jobs": views.daemon_jobs(db, cfg, service["daemon"], system, boards, now),
            "backlog": views.prompt_backlog(db, system, now),
            "storage": views.storage(db, cfg),
        }
    )


DISPATCH_FIELDS = {
    "id": INT,
    "reviewer": STR,
    "actor": note(STR, "A login or `daemon`."),
    "at": TIME,
    "kind": DISPATCH_KIND,
    "local_date": note(null(STR), "`YYYY-MM-DD`, the day of a scheduled dispatch."),
    "wanted": note(INT, "How many PRs it could give."),
    "picks": many(PR_REF),
}
DISPATCH = obj(
    DISPATCH_FIELDS
    | {
        "seed": note(STR, "A 63-bit integer as text."),
        "replays": note(BOOL, "The same data gives the same picks."),
        "settings": by_key(NUM),
        "pool": many(
            shape(
                "PoolEntry",
                REF
                | {
                    "author": STR,
                    "run_id": INT,
                    "category": note(STR, "Empty in an old dispatch."),
                    "weight": NUM,
                    "key": note(NUM, "The random key of the draw. The highest wins."),
                    "factors": by_key(NUM),
                    "inputs": note(OBJECT, "What made the factors and the category."),
                },
                {"approved_at": note(TIME, "The approval of a reviewer with no write access.")},
            )
        ),
        "excluded": rows(REF | {"reason": STR}),
    }
)


DISPATCHES = obj({"dispatches": note(rows(DISPATCH_FIELDS), NEWEST)})
AUDITS = obj(
    {
        "rows": note(
            many(AUDIT),
            f"The newest {views.LIMIT}, and also the newest {views.LIMIT} of the kinds"
            " `order`, `post` and `author`, which contributors write.",
        )
    }
)


def dispatches(page) -> dict:
    return {"dispatches": views.dispatches(page.db, app.searched_id(page))}


def dispatch(page) -> dict | None:
    found = views.dispatch_page(page.db, page.request.path_params["id"])
    return found and found | {"seed": str(found["seed"])}


def audit(page) -> dict:
    return {"rows": [_audit(a) for a in views.audit(page.db, app.searched_id(page))]}


def _audit(row) -> dict:
    return dict(row) | {k: _loads(row[k]) for k in ("old", "new")}


# The settings and the reviewers.

LIMIT = shape(
    "Limit",
    {
        "low": NUM,
        "high": null(NUM),
        "integer": BOOL,
        "above": note(BOOL, "The value must be above `low`, not equal to it."),
    },
)
WRITE = {"key": STR, "label": STR, "on": BOOL}
GITHUB_APP = note(BOOL, "The service can write to GitHub.")
SETTINGS = obj(
    {
        "settings": rows({"key": STR, "label": STR, "group": STR, "value": NUM, "limit": LIMIT}),
        "categories": SHARES,
        "writes": note(rows(WRITE), "Each has its own route."),
        "github_app": GITHUB_APP,
    }
)
WRITE_CHANGES = obj(
    WRITE
    | {
        "github_app": GITHUB_APP,
        "rows": note(
            rows(
                {"repo": STR},
                {
                    "number": INT,
                    "title": STR,
                    "labels": note(many(STR), "Those that go on the PR."),
                    "off": note(many(STR), "Those that the bot takes off."),
                    "read": note(BOOL, "False: the removed labels are not known yet."),
                    "label": STR,
                    "color": STR,
                    "old": note(null(STR), "The description on GitHub."),
                    "new": STR,
                },
            ),
            "The labels of a PR, or the description of a label.",
        ),
        "create": note(by_key(many(STR)), "The labels that GitHub does not have, by repository."),
        "unread": note(many(STR), "The repositories whose labels are not read yet."),
        "old": note(INT, "The rows from a review of an older prompt."),
        "text": note(STR, "The write that turns it on needs this text and the `version`."),
        "version": STR,
    }
)
REVIEWER_FIELDS = {
    "login": STR,
    "write": BOARD_FIELDS["write"],
    "active": BOARD_FIELDS["active"],
    "queue_limit": INT,
    "timezone": ZONE,
    "schedule": note(one_of(*views.SCHEDULE_NAMES), "The days of the refills."),
    "paused": BOOL,
    "inherit_assignments": BOOL,
    "apply_to_github": BOOL,
}
REVIEWERS = obj({"reviewers": many(shape("Reviewer", REVIEWER_FIELDS)), "github_app": GITHUB_APP})
ME = obj(
    REVIEWER_FIELDS
    | {
        "theme": one_of(*assigner.THEMES),
        "api_token": note(BOOL, "There is a token."),
        "github_app": GITHUB_APP,
    }
)


def _github_app(page) -> dict:
    return {"github_app": page.request.app.state.can_write}


def settings(page) -> dict:
    now = assigner.settings(page.db)
    fields = [
        {
            "key": key,
            "label": views.LABELS[key],
            "group": group,
            "value": now[key],
            "limit": asdict(assigner.limit(key)),
        }
        for group, keys in views.SETTING_GROUPS.items()
        for key in keys
    ]
    shares, writes = views.shares(now), views.write_settings(now)
    return {"settings": fields, "categories": shares, "writes": writes} | _github_app(page)


def write_setting(page) -> dict | None:
    key = page.request.path_params["key"]
    writes = {w["key"]: w for w in views.write_settings(assigner.settings(page.db))}
    if key not in writes:
        return None
    return writes[key] | views.write_changes(page.db, page.cfg, key) | _github_app(page)


def reviewers(page) -> dict:
    return {"reviewers": assigner.reviewers(page.db, page.cfg)} | _github_app(page)


def me(page) -> dict:
    token = app.auth.has_api_token(page.db, page.cfg.reviewer(page.maintainer))
    found = assigner.reviewer(page.db, page.cfg, page.maintainer)
    return found | {"api_token": token} | _github_app(page)


# The table.


PARAMETER = re.compile(r"\{(\w+)(:int)?\}")


@dataclass(frozen=True)
class Endpoint:
    """A route of the API. `path` and `page` have no `app.API` prefix."""

    method: str
    path: str
    summary: str
    answer: dict | None
    """The schema of the answer, or None for a stream of events."""
    read: Callable | None = None
    """Gives the data of `answer`, or None for a 404. None: the handler of the page answers."""
    body: dict | None = None
    query: dict[str, str] = field(default_factory=dict)
    page: str = ""
    """The path of the page that decides the access, if it is not `path`."""

    @property
    def url(self) -> str:
        return app.API.rstrip("/") + self.path

    @property
    def id(self) -> str:
        """A name with no special character, for the document and the link to the route."""
        path = PARAMETER.sub(r"by_\1", self.path)
        return re.sub(r"\W+", "_", self.method.lower() + path)

    @functools.cached_property
    def _route(self) -> tuple:
        key = self.method, self.page or self.path
        return next((h, who) for method, path, h, who in app.ROUTES if (method, path) == key)

    @property
    def who(self) -> str:
        return self._route[1]

    def handler(self, page) -> Response:
        if self.read is None:
            return self._route[0](page)
        value = self.read(page)
        if value is None:
            return page.error(404, "Not found.")
        return JSONResponse(pick(self.answer, value))


def get(path: str, summary: str, read, answer: dict | None, **options) -> Endpoint:
    return Endpoint("GET", path, summary, answer, read, **options)


def post(path: str, summary: str, body: dict | None = None, **answer: dict) -> Endpoint:
    """A write. Its answer has `ok` and the fields of `answer`."""
    return Endpoint("POST", path, summary, obj({"ok": BOOL} | answer), body=body)


REVIEWER = obj({"reviewer": note(STR, "The login of a reviewer.")})
SWITCH = one_of("0", "1")
NUMBER = note(STR, "A number as text.")
PICKED = rows(REF | {"title": STR, "ref": note(STR, "The short name.")})
ONE_DISPATCH = {"dispatch": note(INT, "Its id."), "picks": PICKED}
CHANGED = note(many(STR), "The keys of the settings that changed.")
SAVED = {
    "queue_limit": NUMBER,
    "timezone": ZONE,
    "schedule": REVIEWER_FIELDS["schedule"],
} | dict.fromkeys(app.SWITCHES, SWITCH)
CHOSEN = note(
    obj(
        {
            "run": note(STR, "`post.run_id` of the PR."),
            "findings": note(STR, "The index of each finding, from 0, with spaces."),
        }
    )
    | {"patternProperties": {"^text-[0-9]+$": STR}},
    "A maintainer can also give `text-<index>`: the Markdown that replaces the text of that"
    " finding.",
)
PR_PATH = "/pr/{owner}/{name}/{number:int}"
ORDER_PATH = "/contributor/{login}/{owner}/{name}"

TABLE = {
    "PRs": [
        get("/prs", "The open PRs.", prs, PR_LIST, page="/"),
        get(PR_PATH, "A PR, also a closed one.", pr, PR),
        get("/contributor/{login}", "The open PRs of an author.", contributor, CONTRIBUTOR),
        post(
            f"{ORDER_PATH}/order",
            "Set the order of the open PRs of an author in a repository.",
            obj({"order": note(STR, "The number of each PR that is not a draft, with spaces.")}),
        ),
        post(
            f"{ORDER_PATH}/reset",
            "Remove the order of an author in a repository: the oldest PR is first again.",
        ),
        post(
            "/contributor/{login}/reviews",
            "Select if the bot posts the findings on the PRs of an author by itself.",
            obj({"auto_reviews": one_of(*app.CHOICES)}),
        ),
        post(
            f"{PR_PATH}/assign",
            "Give the PR to a reviewer.",
            REVIEWER,
            assignment=note(INT, "Its id."),
        ),
        post(f"{PR_PATH}/unblock/{{login}}", "Let the dispatches give the PR to a reviewer again."),
        post(f"{PR_PATH}/triage", "Ask for an AI review."),
        post(
            f"{PR_PATH}/post",
            "Post findings of the AI review on GitHub. Read the PR again for the result.",
            CHOSEN,
        ),
        post(
            f"{PR_PATH}/post/preview",
            "Get the text of the review that the same body posts. This writes nothing.",
            CHOSEN,
            text=note(STR, "Markdown, with the findings that cannot be a comment on a line."),
            html=note(STR, "The same as HTML."),
        ),
        post("/refresh", "Read the PRs from GitHub. The answer comes after the read."),
        get("/security", "The PRs with a security verdict.", security, SECURITY),
        get("/needs-look", "The PRs that need a look of a person.", needs_look, NEEDS_LOOK),
    ],
    "Queues": [
        get("/queues", "The queue of each reviewer.", queues, QUEUES),
        get("/queue", "Your queue.", queue, QUEUE),
        get("/queue/{login}", "The queue of a reviewer.", queue, QUEUE),
        post("/queue/fill", "Fill your free slots.", **ONE_DISPATCH),
        post("/queue/one-more", "Get one PR, also over the limit.", **ONE_DISPATCH),
        post("/queues/{login}/fill", "Fill the free slots of a reviewer.", **ONE_DISPATCH),
        post(
            "/queues/fill-all",
            "Fill the free slots of each reviewer who is not paused.",
            dispatches=rows({"reviewer": STR} | ONE_DISPATCH),
        ),
        post("/assignment/{id:int}/return", "Put the PR of an assignment back in the pool."),
        post(
            "/assignment/{id:int}/block",
            "Put the PR back in the pool, and block its reviewer from it until an unblock.",
        ),
        post(
            "/assignment/{id:int}/keep",
            "Keep the PR in the queue after another reviewer reviewed it.",
        ),
        post("/assignment/{id:int}/leave", "End an assignment whose PR another reviewer has too."),
        post(
            "/assignment/{id:int}/move",
            "Move the PR of an assignment to another reviewer.",
            REVIEWER,
        ),
        get("/dispatches", "The dispatches.", dispatches, DISPATCHES, query=SEARCH),
        get("/dispatches/{id:int}", "A dispatch with its pool.", dispatch, DISPATCH),
    ],
    "Runs": [
        get("/runs", "The AI reviews and their queue.", runs, RUNS, query=SEARCH),
        get("/run/{id:int}", "An AI review with its input and output.", run, RUN),
    ],
    "Service": [
        get("/status", "The state of the service.", status, STATUS_PAGE),
        get(
            "/activity",
            "What each loop does, the limits, and the log.",
            activity_state,
            obj(SERVICE_FIELDS | {"lines": LINES}),
            query=AFTER,
        ),
        get("/log", "The log.", log, obj({"lines": LINES}), query=AFTER),
        get(
            "/changes",
            "Events that tell when to read the PRs, the runs and the queues again.",
            None,
            None,
        ),
        post("/status/pause", "Pause the reviews of the backlog."),
        post("/status/resume", "Let the reviews of the backlog go on after a pause."),
        get("/audit", "The changes that people and the service made.", audit, AUDITS, query=SEARCH),
    ],
    "Settings": [
        get("/me", "Your settings.", me, ME),
        post("/me", "Change your settings.", obj({}, SAVED | {"theme": one_of(*assigner.THEMES)})),
        get("/reviewers", "The reviewers.", reviewers, REVIEWERS),
        post(
            "/reviewers",
            "Change the settings of reviewers. A field that is not valid does not stop the others.",
            note(by_key(STR), "A key is `<login>.<field>`, with the fields of `/me` less `theme`."),
        ),
        get("/settings", "The settings of the tool.", settings, SETTINGS),
        post(
            "/settings",
            "Change settings. All of them, or none if one is not valid.",
            note(by_key(NUMBER), "By key."),
            changed=CHANGED,
        ),
        get(
            "/settings/{key}",
            "What a GitHub write does when it goes on.",
            write_setting,
            WRITE_CHANGES,
        ),
        post(
            "/settings/{key}",
            "Turn a GitHub write on.",
            obj({"version": STR, "text": note(STR, "Both from the read of this path.")}),
            changed=CHANGED,
        ),
        post("/settings/{key}/off", "Turn a GitHub write off.", changed=CHANGED),
    ],
}

ENDPOINTS = [e for group in TABLE.values() for e in group]
ACCESS = {
    app.ALL: "Public",
    app.USER: "The author of the PRs, or a maintainer",
    app.USER_READ: "The author of the PRs, or a maintainer",
    app.MAINTAINER: "Maintainers",
}
ERROR = shape("Error", {"error": STR})
FIELD_ERRORS = shape(
    "FieldErrors", {"errors": note(by_key(STR), "The error of each field, or of the request.")}
)


# The text and the schema of each error, by status.
ERRORS = {
    401: ("The token is not valid.", ERROR),
    403: ("The body is not valid, or a session gave no CSRF token.", FIELD_ERRORS),
    404: ("Not found, or not for this user.", ERROR),
    422: ("The write is not possible.", FIELD_ERRORS),
    429: ("Too many requests.", ERROR),
}


def answers(e: Endpoint) -> dict[int, tuple[str, dict | None]]:
    """The text and the schema of each answer of a route, by status."""
    out = {200: ("OK", e.answer)} | ERRORS
    if e.method == "GET":
        del out[403], out[422]
        if e.who == app.ALL and "{" not in e.path:
            del out[404]
    return out


def parameters(e: Endpoint) -> list[dict]:
    """The OpenAPI parameters of a route."""
    path = [
        {"name": name, "in": "path", "required": True, "schema": INT if number else STR}
        for name, number in PARAMETER.findall(e.path)
    ]
    query = [
        {"name": name, "in": "query", "description": text, "schema": STR}
        for name, text in e.query.items()
    ]
    return path + query


def _operation(group: str, e: Endpoint) -> dict:
    stream = {"text/event-stream": {"schema": STR}}
    out = {
        "tags": [group],
        "operationId": e.id,
        "summary": e.summary,
        "description": f"Access: {ACCESS[e.who]}.",
        "security": [{"token": []}] if e.who != app.ALL else [{}, {"token": []}],
        "parameters": parameters(e),
        "responses": {
            str(status): {
                "description": text,
                "content": {"application/json": {"schema": schema}} if schema else stream,
            }
            for status, (text, schema) in answers(e).items()
        },
    }
    if e.method == "POST":
        content = {"application/json": {"schema": e.body or obj({})}}
        out["requestBody"] = {"required": True, "content": content}
    return out


def openapi(page) -> Response:
    paths = {}
    for group, endpoints in TABLE.items():
        for e in endpoints:
            path = PARAMETER.sub(r"{\1}", e.url)
            paths.setdefault(path, {})[e.method.lower()] = _operation(group, e)
    document = {
        "openapi": "3.1.0",
        "info": {
            "title": "wgpu triage",
            "version": "1",
            "description": "Fields can be added at any time. Texts are hostile: escape them."
            f" See {page.request.app.state.base_url}/api.",
        },
        "paths": paths,
        "components": {
            "schemas": SHAPES,
            "securitySchemes": {"token": {"type": "http", "scheme": "bearer"}},
        },
    }
    return JSONResponse(document)


def inner(schema: dict) -> dict | None:
    """The object with no name in a schema, a list or a map of such objects, or None."""
    while "properties" not in schema and "$ref" not in schema:
        found = schema.get("anyOf", [None])[0] or schema.get("items")
        if (found := found or schema.get("additionalProperties")) is None:
            return None
        schema = found
    return None if "$ref" in schema else schema


def kind(schema: dict) -> tuple[str, str, str]:
    """The type of a schema in words: a text, the name of a shape or "", and a text."""
    if "$ref" in schema:
        return "", schema["$ref"].removeprefix(REFS), ""
    if "anyOf" in schema:
        before, name, after = kind(schema["anyOf"][0])
        return before, name, f"{after} or null"
    if "enum" in schema:
        return ", ".join(json.dumps(x) for x in schema["enum"]), "", ""
    word = schema.get("type", "any value")
    end = "" if isinstance(word, str) else " or null"
    word = "time" if "format" in schema else word if isinstance(word, str) else word[0]
    for key, of in (("items", "list of "), ("additionalProperties", "map of ")):
        if key in schema:
            before, name, after = kind(schema[key])
            return of + before, name, after + end
    return word, "", end


def documentation(page) -> Response:
    return page.render(
        "api.html.jinja",
        table=TABLE,
        shapes=SHAPES,
        access=ACCESS,
        errors=ERRORS,
        parameters=parameters,
        inner=inner,
        kind=kind,
        base_url=page.request.app.state.base_url,
        limits={
            "visitor": page.cfg.web.public_per_ip_per_minute,
            "user": app.USER_LIMITS,
            "body": app.MAX_BODY_BYTES,
        },
    )


# The routes for `create_app`, in the form of `app.ROUTES`.
ROUTES = [(e.method, e.url, e.handler, e.who) for e in ENDPOINTS]
ROUTES += [
    ("GET", "/api", documentation, app.ALL),
    ("GET", f"{app.API}openapi.json", openapi, app.ALL),
]
