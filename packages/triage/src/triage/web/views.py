"""The data of each page, read from the database with plain SQL and `triage.assigner`.

`public_pr` makes the only view of a PR that a public page gets, with `public_review`,
`public_text`, `public_labels` and `priority_view`, `public_run` the only view of a run, and
`public_boards` the only view of a queue.
The result of another function can hold private model text. The functions read `run.output` and
`run.labels` with defaults, as rows from older code can lack newer keys.
"""

import functools
import hashlib
import json
import re
import shutil
import sqlite3
import zoneinfo
from collections.abc import Container
from datetime import datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .. import assigner, patch, posting, run_queue, store
from ..config import DOCS_RETRY, RUN_SETTINGS, WRITE_SETTINGS, Config, Repo, label_key

TYPES = ("bug", "enhancement")
IMPACTS = ("webgpu", "native")
AUTHOR_CLASSES = ("maintainer", "contributor", "bot")
# The name of each `authorship`. `not_stated` has a name only in the table of the verdicts.
AUTHORSHIP = {
    "hand_written": "Hand-written",
    "ai_assisted": "AI-assisted",
    "ai_written": "AI-written",
}
CONFIDENCE = ("low", "medium", "high")
# The rows of `verdicts` that are public.
PUBLIC_VERDICTS = ("authorship", "type", "impact", "trivial")
FACTORS = ("size", "author", "concurrency", "wait")
SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# The most rows that a list page shows.
LIMIT = 500


# The groups of the settings form: the title and the keys. `WRITE_SETTINGS` are not in the form, nor
# is `prompt_paused`, which has a button on `/status`.
SETTING_GROUPS = {
    "Shares": (
        "share_maintainer",
        "share_webgpu_bug",
        "share_native_bug",
        "share_webgpu_enhancement",
        "share_native_enhancement",
    ),
    "Size": ("size_half", "size_floor"),
    "Author": ("author_floor", "author_half"),
    "Concurrency": ("concurrency_half",),
    "Wait": ("wait_days", "wait_cap"),
    "Queue and dispatches": (
        "queue_limit",
        "dispatch_hour",
        "expire_days",
        "new_commits_days",
    ),
    "Model runs": RUN_SETTINGS,
    "Labels on GitHub": ("relabel_hours",),
    "Check run on GitHub": ("write_checks",),
    "AI reviews on GitHub": ("auto_reviews",),
}


# The label of each field of the settings form and of the `/me` form.
LABELS = {
    "share_maintainer": "Maintainer",
    "share_webgpu_bug": "WebGPU bug",
    "share_native_bug": "Native bug",
    "share_webgpu_enhancement": "WebGPU enhancement",
    "share_native_enhancement": "Native enhancement",
    "size_half": "Lines for halfway",
    "size_floor": "Smallest size factor",
    "author_floor": "First-PR weight",
    "author_half": "Merged PRs for halfway",
    "concurrency_half": "Earlier PRs for half weight",
    "wait_days": "Days for +1",
    "wait_cap": "Highest wait factor",
    "queue_limit": "Queue limit",
    "dispatch_hour": "Dispatch hour",
    "expire_days": "Days to take back",
    "new_commits_days": "Days before new commits count",
    "max_session_percent": "Session limit (%)",
    "max_weekly_percent": "Weekly limit (%)",
    "max_runs_per_day": "Runs a day",
    "prompt_runs_per_day": "Runs a day for a new prompt",
    "prompt_paused": "Prompt backlog paused",
    "max_concurrent_runs": "Parallel runs",
    "retriage_hours": "Hours between automatic runs of a PR",
    "relabel_hours": "Hours before a removed label comes back",
    "write_labels": "Labels of PRs",
    "write_label_descriptions": "Descriptions of labels",
    "write_checks": "Show the state on each PR",
    "auto_reviews": "Automatic by default",
    "timezone": "Time zone",
    "paused": "Paused",
    "theme": "Theme",
    "schedule": "Refill",
    "apply_to_github": "Apply assignments to GitHub",
    "inherit_assignments": "Inherit assignments",
}
# The name of each value of `assigner.SCHEDULES`.
SCHEDULE_NAMES = {
    "daily": "Every day",
    "weekdays": "Monday to Friday",
    "twice a week": "Monday and Thursday",
    "weekly": "Monday",
    "never": "Never",
}


# The chart of each settings group with a factor: the factor, the name of x, each x, and the x that
# have a label.
CURVES = {
    "Size": (assigner.size_factor, "source lines", range(0, 2001, 50), (0, 200, 500, 1000, 2000)),
    "Author": (assigner.author_factor, "merged PRs", range(11), (0, 1, 2, 3, 5, 10)),
    "Concurrency": (
        assigner.concurrency_factor,
        "rank among the open PRs of the author",
        range(1, 11),
        (1, 2, 3, 5, 10),
    ),
    "Wait": (assigner.wait_factor, "days since ready", range(0, 361, 10), (0, 30, 90, 180, 360)),
}


def curve(title: str, settings: dict) -> dict | None:
    """The chart of the factor of a settings group, or None if the group has none.

    `x` of a point is a percentage of the width, from 5 to 95. `y` is in pixels, from 110 for 0 up
    to 25 for `top`, which is at least 1. `width` is the distance of two points.
    """
    if title not in CURVES:
        return None
    factor, name, xs, labels = CURVES[title]
    values = [(x, factor(settings, x)) for x in xs]
    top = max(1, *(value for _, value in values))
    return {
        "name": name,
        "width": 90 / (len(xs) - 1),
        "one": 110 - 85 / top,
        "points": [
            {
                "x": 5 + 90 * i / (len(xs) - 1),
                "y": 110 - 85 * value / top,
                "at": x,
                "value": value,
                "label": x in labels,
            }
            for i, (x, value) in enumerate(values)
        ],
    }


def shares(settings: dict) -> list[dict]:
    """The share of each category in percent, with the place `x` of its part in one bar."""
    keys = SETTING_GROUPS["Shares"]
    total = sum(settings[k] for k in keys)
    out, x = [], 0
    for key in keys:
        percent = 100 * settings[key] / total if total else 0
        name = CATEGORIES[key.removeprefix("share_")]
        out.append({"key": key, "name": name, "x": x, "percent": percent})
        x += percent
    return out


def field_errors(errors: dict) -> dict:
    """`errors` with the key of a field at the start of its message replaced by its label."""
    return {
        key: LABELS[key] + message.removeprefix(key)
        if key in LABELS and message.startswith(key)
        else message
        for key, message in errors.items()
    }


def setting_text(value) -> str:
    """A setting value as the form shows it, exact, with no `.0` on a whole number."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def settings_form(current: dict) -> list[dict]:
    """The groups of `SETTING_GROUPS` for the settings form, with the `current` values."""
    return [
        {
            "title": title,
            "curve": curve(title, current),
            "fields": [
                {
                    "key": key,
                    "label": LABELS[key],
                    "value": setting_text(current[key]),
                    "limit": assigner.limit(key),
                }
                for key in keys
            ],
        }
        for title, keys in SETTING_GROUPS.items()
    ]


def write_settings(current: dict) -> list[dict]:
    """The settings of the GitHub writes, with whether each is on."""
    return [{"key": k, "label": LABELS[k], "on": current[k] == 1} for k in WRITE_SETTINGS]


def write_changes(db, cfg: Config, key: str) -> dict:
    """What the daemon writes to GitHub after the setting `key`, one of `WRITE_SETTINGS`, goes on.

    `rows` are the changes, from the facts of the last poll: the labels of each PR, or the old and
    the new description of each label. `create` has the labels that a repository does not have, by
    repository: the write creates them. `old` is the count of the `rows` of a run from an older
    prompt.
    `unread` are the repositories whose labels no poll has read. A row with `read` false can have
    labels that someone removed: they do not go on.
    `text` is what a maintainer types to confirm, and `version` is another one for other `rows` or
    `create`.
    """
    found = {}
    for r in db.execute("SELECT * FROM label ORDER BY name"):
        found.setdefault(r["repo"], []).append(r)
    unread = [r.slug for r in cfg.repos if r.slug not in found]
    rows, create, old = [], {}, 0
    if key == "write_labels":
        colors = label_colors(db)
        since = assigner.relabel_since(db, store.now())
        for pr, run, labels in store.unsent(db, cfg, since):
            on_pr, gone = json.loads(pr["labels"]), json.loads(pr["unlabeled"] or "[]")
            send, off, _ = cfg.repo(pr["repo"]).labels_to_send(labels, on_pr, gone, since)
            has = colors.get(pr["repo"])
            if new := [x for x in send if has and label_key(x) not in has]:
                create.setdefault(pr["repo"], set()).update(new)
            if send or off:
                row = _item(pr) | {"labels": send, "off": off, "read": pr["unlabeled"] is not None}
                for name, names in (("chips", send), ("off_chips", off)):
                    row[name] = [(x, (has or {}).get(label_key(x))) for x in names]
                rows.append(row)
                old += store.is_old(run, cfg)
        count = sum(len(r["labels"]) for r in rows)
        text = f"add {plural(count, 'label')}"
        if off := sum(len(r["off"]) for r in rows):
            text += f" and remove {plural(off, 'label')}"
    else:
        for repo in cfg.repos:
            for tag, label in repo.description_changes(found.get(repo.slug, [])):
                if label is None:
                    if repo.slug in found:
                        create.setdefault(repo.slug, set()).add(tag.label)
                    continue
                row = {"repo": repo.slug, "label": label["name"], "color": label["color"]}
                rows.append(row | {"old": label["description"], "new": tag.description})
        text = f"set {plural(len(rows), 'description')}"
        if new := sum(map(len, create.values())):
            text += f" and create {plural(new, 'label')}"
    create = {repo: sorted(labels) for repo, labels in create.items()}
    return {
        "rows": rows,
        "create": create,
        "unread": unread,
        "old": old,
        "text": text,
        "version": hashlib.sha256(json.dumps([rows, create]).encode()).hexdigest()[:16],
    }


@functools.cache
def timezones() -> list[tuple[str, list[str]]]:
    """The IANA time zones, grouped by the part before the first `/`; names with none go last."""
    groups: dict[str, list[str]] = {}
    for name in sorted(zoneinfo.available_timezones()):
        region = name.split("/", 1)[0] if "/" in name else "Other"
        groups.setdefault(region, []).append(name)
    other = groups.pop("Other", [])
    return [*groups.items(), *([("Other", other)] if other else [])]


def github_url(repo: str, number: int) -> str | None:
    """The GitHub page of a PR, made from the slug and the number only."""
    if not SLUG.fullmatch(repo):
        return None
    return f"https://github.com/{repo}/pull/{int(number)}"


def short_repos(cfg: Config, text):
    """`text` with each repository of the config named without its owner, but not in a URL, and not
    if two of them have the same name. A value that is no text stays as it is.
    """
    if not isinstance(text, str):
        return text
    slugs = [r.slug for r in cfg.repos]
    names = [slug.split("/")[1] for slug in slugs]
    short = {s: n for s, n in zip(slugs, names, strict=True) if names.count(n) == 1}
    slug = "|".join(re.escape(s) for s in slugs)
    found = re.compile(rf"(?<![\w./-])(?:{slug})(?![\w/-]|\.\w)")
    return found.sub(lambda m: short.get(m[0], m[0]), text)


def changed_lines(pr) -> dict[str, dict]:
    """The changed lines of a PR by the class of the file: `size`, `added` and `removed`, each None
    if no facts read gave it."""
    out = {}
    for name, suffix in (("Source", ""), ("Test", "_test"), ("Generated", "_generated")):
        size, added = pr[f"size{suffix}"], pr[f"additions{suffix}"]
        removed = None if added is None else size - added
        out[name] = {"size": size, "added": added, "removed": removed}
    return out


def _enum(value, allowed: tuple) -> str:
    return value if value in allowed else "unknown"


def _config_labels(cfg: Config, repo: str) -> tuple[set[str], set[str]]:
    """The labels of the free tags and of the path labels of a repository of the config."""
    found = cfg.repo(repo)
    return {t.label for t in found.free_tags}, {p.label for p in found.path_labels}


def label_colors(db) -> dict[str, dict[str, str]]:
    """The GitHub color of each label as 6 hex digits, by repository and `label_key`."""
    out = {}
    for r in db.execute("SELECT repo, name, color FROM label"):
        out.setdefault(r["repo"], {})[label_key(r["name"])] = r["color"]
    return out


def review(cfg: Config, pr, assignments, settings: dict, now: datetime) -> dict:
    """The `reviewers` of a PR and its `phase`.

    The `reviewers` are those of `assignments`, the open ones, each with its `review_status`, then
    the `other_reviews`. The `phase` is the first of `PHASES` that an open assignment is in. With no
    assignment, it is "Waiting for author", "Approved" or "No reviewer". An approval with no write
    access alone does not make a PR "Approved", but "Needs final approval", if it is open and
    not a draft.
    """
    found = [{"login": a["reviewer"]} | review_status(pr, a) for a in assignments]
    others = other_reviews(cfg, pr, assignments)

    def write(logins) -> bool:
        return any(getattr(cfg.reviewer(x), "write", False) for x in logins if x)

    if assignments:
        phase = min((r["phase"] for r in found), key=PHASES.index)
        if phase == "Approved" and not write(
            x for a in assignments for x in (a["reviewer"], a["other_reviewer"])
        ):
            phase = PHASES[0]
    elif assigner.waits_on_author(pr, cfg, settings, now):
        phase = PHASES[1]
    elif write(r["login"] for r in others if r["status"] == "Approved"):
        phase = "Approved"
    elif pr["state"] == "open" and not pr["draft"] and assigner.approvals(pr, cfg):
        phase = FINAL
    else:
        phase = "No reviewer"
    return {"reviewers": found + others, "phase": phase}


def origins(by_path, by_model) -> list[dict]:
    """Each label of the two lists once, sorted, with its origin: `path`, `model` or `both`."""
    path, model = set(by_path), set(by_model)
    origin = {(True, True): "both", (True, False): "path", (False, True): "model"}
    return [{"label": x, "origin": origin[x in path, x in model]} for x in sorted(path | model)]


# The words of GitHub for the state of a review.
REVIEW_STATES = {
    "APPROVED": "Approved",
    "CHANGES_REQUESTED": "Changes requested",
    "COMMENTED": "Commented",
    "DISMISSED": "Review dismissed",
}


# The phases of the review of a PR with a reviewer.
PHASES = ("Review requested", "Waiting for author", "Approved")

# The phase of a PR with no reviewer that only a reviewer with no write access approved.
FINAL = "Needs final approval"


def newest_review(pr, login: str) -> dict:
    """The review of a reviewer: `status`, `new_commits` and `phase`.

    `status` is the state of the review, in the words of GitHub, or None if there is none. As on
    GitHub, a comment does not replace an approval or a request for changes. `new_commits`: the PR
    has commits after the review. `phase` is the phase that the review gives the PR.
    """
    own = [x for x in store.loads(pr["reviews"]) if x["by"].lower() == login.lower()]
    states = [x["state"] for x in own if x["state"] != "COMMENTED"]
    status = REVIEW_STATES.get(states[-1] if states else "COMMENTED", "Commented") if own else None
    head = own[-1].get("head") if own else None
    return {
        "status": status,
        "new_commits": head is not None and head != pr["head_sha"],
        "phase": "Approved" if status == "Approved" else "Waiting for author",
    }


def review_status(pr, a) -> dict:
    """The `newest_review` of the reviewer of an open assignment.

    An `active` assignment is "Review requested". With an `other_reviewer`, `status` is None, and
    the rest is of the review of that person.
    """
    if a["state"] != "active":
        return newest_review(pr, a["reviewer"])
    if a["other_reviewer"]:
        return newest_review(pr, a["other_reviewer"]) | {"status": None}
    return {"status": PHASES[0], "new_commits": False, "phase": PHASES[0]}


def other_reviews(cfg: Config, pr, assignments) -> list[dict]:
    """The login and the `newest_review` of each reviewer of the config that reviewed the PR and has
    none of `assignments`, its open ones. The author of the PR is not in it.
    """
    by = {x["by"].lower() for x in store.loads(pr["reviews"])}
    by -= {pr["author"].lower(), *(a["reviewer"].lower() for a in assignments)}
    return [
        {"login": r.login} | newest_review(pr, r.login)
        for r in cfg.reviewers
        if r.login.lower() in by
    ]


# A path from the model that can go into a link: names of plain characters, none of only dots.
PLAIN_PATH = re.compile(r"(?!\.+(/|$))[\w.+-]+(/(?!\.+(/|$))[\w.+-]+)*", re.ASCII)


def code_href(cfg: Config, pr, run, finding: dict) -> str | None:
    """The place of a finding on GitHub, at the commit that the run read, or None.

    The URL holds only the slug of the config, the head of the run, a path and the integers of the
    lines. The path is one of `pr.files` or a `PLAIN_PATH`, so it cannot leave that commit.
    """
    slug = next((r.slug for r in cfg.repos if r.slug == pr["repo"]), None)
    path = finding["path"] or ""
    if slug is None or not (path in json.loads(pr["files"]) or PLAIN_PATH.fullmatch(path)):
        return None
    # Without `plain`, GitHub shows a Markdown file with no lines.
    line = f"?plain=1#L{int(finding['line'])}" if finding["line"] else ""
    if start := finding.get("start_line"):
        line = line.replace("#L", f"#L{int(start)}-L")
    return f"https://github.com/{slug}/blob/{run['head_sha']}/{quote(path)}{line}"


def input_patches(run) -> dict[str, str]:
    """The patch of each file in the input of a run, by path."""
    return {s["path"]: s["text"] for s in input_sections(run["input"] or "") if s["path"]}


def review_body(
    db: sqlite3.Connection,
    cfg: Config,
    pr,
    run,
    texts: dict[int, str | None],
    inline: Container[int],
    actor: str | None,
) -> tuple[str, list[int]]:
    """The `posting.review_text` of the findings `texts` that `actor` posts, or the bot by itself if
    that is None. The findings `inline` are comments on lines."""
    base_url, findings = cfg.web.base_url.rstrip("/"), store.loads(run["output"])["findings"]
    choice = f"{base_url}/contributor/{quote(pr['author'])}"
    if actor is None:
        who = f"posted automatically ([turn it off]({choice}))"
    else:
        edited = any(text is not None for text in texts.values())
        who = f"{'edited and posted' if edited else 'posted'} by {actor}"
    hours, on = assigner.settings(db)["retriage_hours"], posting.automatic(db, pr)
    after = posting.next_look(hours, on, f"{base_url}/pr/{pr['repo']}/{pr['number']}", choice)
    query = "SELECT 1 FROM post WHERE repo = ? AND number = ? AND status = 'posted'"
    again = db.execute(query, (pr["repo"], pr["number"])).fetchone() is not None
    repos = [r.slug for r in cfg.repos]
    others = {
        n: posting.in_body(f := findings[n], text, code_href(cfg, pr, run, f), repos)
        for n, text in texts.items()
        if n not in inline
    }
    blocking = {n: findings[n]["blocking"] for n in texts}
    return posting.review_text(run, blocking, others, who, after, base_url, again)


# The most characters of the lines that a suggestion replaces, on a page.
OLD_CAP = 20_000


def suggested(run, findings: list[dict]) -> list[list[str] | None]:
    """The suggestion of each finding of a run as the lines of a diff, or None if it has none.

    The old lines come from the patches of the input. One empty `-` line stands for lines that are
    not there or that are over `OLD_CAP`. A row of `store.classifications` has no input, so its
    findings get None.
    """
    # `in` of a row looks at its values.
    has_input = "input" in run.keys()  # noqa: SIM118
    if not has_input or not any(f.get("suggestion") is not None for f in findings):
        return [None] * len(findings)
    files = input_patches(run)

    def lines(f: dict) -> list[str] | None:
        if f.get("suggestion") is None:
            return None
        old = patch.old_lines(files.get(f["path"], ""), f)
        if old is None or sum(map(len, old)) > OLD_CAP:
            old = [""]
        return [f"-{x}" for x in old] + [f"+{x}" for x in patch.new_lines(f["suggestion"])]

    return [lines(f) for f in findings]


def public_review(cfg: Config, pr, run, findings: list[dict]) -> dict | None:
    """The findings of a run as a public review, or None if the run is not `reviewed`.

    `verdict` comes from the findings only, so it tells nothing of the rest of the output. Its
    `confidence` is the highest of the findings that decide it, or None if they have none.
    """
    if not run["reviewed"]:
        return None
    decide = [f for f in findings if f["blocking"]] or findings
    if decide:
        verdict = "Possible problems" if decide[0]["blocking"] else "Minor problems"
    else:
        verdict = "No findings"
    levels = {f.get("confidence") for f in decide}
    return {
        "run_id": int(run["id"]),
        "verdict": verdict,
        "confidence": next((x for x in ("high", "medium", "low") if x in levels), None),
        "model": str(run["model"]),
        "at": str(run["started_at"]),
        "head": str(run["head_sha"]),
        "outdated": run["head_sha"] != pr["head_sha"],
        "findings": [
            {
                "path": f["path"] and str(f["path"]),
                "start_line": f.get("start_line") and int(f["start_line"]),
                "line": f["line"] and int(f["line"]),
                "href": code_href(cfg, pr, run, f),
                "title": str(f["title"]),
                "text": str(f["text"]),
                "suggestion": None if diff is None else str(f["suggestion"]),
                "diff": diff,
                "blocking": bool(f["blocking"]),
                "confidence": _enum(f.get("confidence"), CONFIDENCE),
            }
            for f, diff in zip(findings, suggested(run, findings), strict=True)
        ],
    }


def public_text(output: dict) -> dict:
    """The public texts of an output, less the findings and the reasons of labels, in a new dict."""
    return {
        "summary": str(output["summary"]),
        "authorship": AUTHORSHIP.get(output["authorship"]["value"]),
        "verdicts": [v for v in verdicts(output) if v["name"] in PUBLIC_VERDICTS],
        "related": [
            {
                "repo": str(r["repo"]),
                "number": int(r["number"]),
                "relation": str(r["relation"]),
                "confidence": _enum(r["confidence"], CONFIDENCE),
                "reason": str(r["reason"]),
            }
            for r in output["related"]
        ],
    }


def hidden(run) -> bool:
    """Whether a run has no output for a public page: it has none, or an injection verdict."""
    if run is None or not run["output"]:
        return True
    return store.loads(run["output"])["injection"]["verdict"] is not False


def public_pr(
    pr: sqlite3.Row,
    run: sqlite3.Row | None,
    entry: dict | None,
    cfg: Config,
    review: dict | None = None,
    detail: bool = True,
    place: dict | None = None,
) -> dict:
    """The public view of a PR: GitHub facts, fixed values, `public_review`, `public_text` and
    `public_labels`, in a new dict. With no `detail`, it has the facts and the values only.

    `text` is None if the run is not `described`. `label_table` is for the PR page. `labels` are the
    free tags and the path labels of the config that the run holds, less the path labels that the
    model dropped. `review` is the result of `review`: its `reviewers` and its `phase`. `place` is
    that of `run_queue.places`, for `ai_queue`. A draft gets the facts and the `reviewers` only. A
    PR with no `ok` run, or whose run has an injection verdict, gets the facts and `ai_queue` only:
    a dispatched PR had an `ok` run, so its reviewer would show which of the two it is.
    """
    view = {
        "repo": str(pr["repo"]),
        "number": int(pr["number"]),
        "title": str(pr["title"]),
        "author": str(pr["author"]),
        "author_class": _enum(pr["author_class"], AUTHOR_CLASSES),
        "author_merged": None if pr["author_merged"] is None else int(pr["author_merged"]),
        "state": str(pr["state"]),
        "draft": bool(pr["draft"]),
        "lines": changed_lines(pr),
        "ready_at": str(pr["ready_at"]),
        "updated_at": str(pr["updated_at"]),
        "assignees": [str(x["login"]) for x in store.loads(pr["assignees"])],
        "reviewers": [],
        "phase": None,
        "classified": False,
        "ai_queue": None,
    }
    if place and not view["draft"]:
        view["ai_queue"] = {k: place[k] for k in ("running", "position", "minutes")}
    no_run = entry is None or hidden(run)
    if view["draft"] or not no_run:
        view["reviewers"] = [
            {
                "login": str(r["login"]),
                "status": r["status"] and str(r["status"]),
                "new_commits": bool(r["new_commits"]),
            }
            for r in (review["reviewers"] if review else ())
        ]
    if view["draft"] or no_run:
        return view
    output = store.loads(run["output"])
    free, paths = _config_labels(cfg, view["repo"])
    tags = {t.get("label") for t in output.get("tags", []) if isinstance(t, dict)}
    found = store.loads(run["labels"] or "{}")
    by_path = [x for x in found.get("by_path", []) if x not in found.get("dropped", [])]
    view.update(
        {
            "classified": True,
            "phase": review and str(review["phase"]),
            "labels": sorted({x for x in by_path if x in paths} | {x for x in tags if x in free}),
        }
    )
    if detail:
        view |= {
            "review": public_review(cfg, pr, run, output["findings"]),
            "text": public_text(output) if run["described"] else None,
            "label_table": public_labels(run, cfg, json.loads(pr["labels"])),
        }
    return view | priority_view(entry)


def public_labels(run: sqlite3.Row, cfg: Config, github: list[dict] = ()) -> dict:
    """The public part of `run_labels`: the labels of the config and those of `github`.

    The rows have the confidences and the reasons only if the run is `described`.
    """
    repo = cfg.repo(run["repo"])
    known = {x.label for x in (*repo.tags, *repo.path_labels)}
    told = run["described"]
    return {
        "labels": [
            {
                "label": str(x["label"]),
                "origin": str(x["origin"]),
                "status": [str(word) for word in x["status"]],
                "dropped": bool(x["dropped"]),
                "confidence": _enum(x.get("confidence"), CONFIDENCE) if told else None,
                "reason": str(x["reason"]) if told and x["reason"] else None,
            }
            for x in run_labels(run, github, repo)["labels"]
            if x["label"] in known or x["human"] is not None
        ]
    }


def priority_view(entry: dict) -> dict:
    """The fixed values of a priority entry, in a new dict."""
    inputs = entry["inputs"]
    merged = inputs["author_merged"]
    return {
        "type": _enum(inputs["type"], TYPES),
        "impact": _enum(inputs["impact"], IMPACTS),
        "category": CATEGORIES[entry["category"]],
        "weight": float(entry["weight"]),
        "factors": {k: float(entry["factors"][k]) for k in FACTORS},
        "inputs": {
            "author_class": _enum(inputs["author_class"], AUTHOR_CLASSES),
            "author_merged": None if merged is None else int(merged),
            "size": int(inputs["size"]),
            "rank": int(inputs["rank"]),
            "days": float(inputs["days"]),
        },
    }


def weigh(db, cfg: Config, pr, run: sqlite3.Row | None, settings: dict, now: datetime):
    """The priority entry of a PR with its classification `run`, or None if `run` is None."""
    if run is None:
        return None
    return assigner.priority(pr, run, settings, now, assigner.rank(db, pr), cfg)


# The name of each category of a priority entry.
CATEGORIES = {
    "maintainer": "maintainer",
    "webgpu_bug": "WebGPU bug",
    "native_bug": "native bug",
    "webgpu_enhancement": "WebGPU enhancement",
    "native_enhancement": "native enhancement",
}


def plural(n, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def tiles(factors: dict, inputs: dict, settings: dict) -> list[dict]:
    """The factors of a weight as tiles: name, value, the input that made it, and a bar.

    `inputs` holds the inputs of a priority entry. `bar` is the value divided by the top of the
    factor's range, and `one` the place of 1 on it; `pull` is `down` below 1, `up` above 1, else
    `none`.
    """
    contributor = inputs["author_class"] not in ("maintainer", "bot")
    always = f"{inputs['author_class']}: always 1"
    merged = inputs["author_merged"]
    texts = {
        "size": plural(inputs["size"], "source line"),
        "author": plural(merged or 0, "merged PR") if contributor else always,
        "concurrency": f"rank {inputs['rank']} of the author's open PRs" if contributor else always,
        "wait": f"{inputs['days']:.1f} days since ready",
    }
    tops = {
        "size": 1,
        "author": 1,
        "concurrency": 1,
        "wait": max(settings.get("wait_cap", 1), 1),
    }
    out = []
    for name in FACTORS:
        value = float(factors[name])
        top = tops[name]
        out.append(
            {
                "name": name,
                "value": value,
                "input": texts[name],
                "bar": max(0.0, min(1.0, value / top)),
                "one": min(1.0, 1 / top),
                "pull": "down" if value < 1 else "up" if value > 1 else "none",
            }
        )
    return out


def find_pr(db, repo: str, number: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM pr WHERE repo = ? AND number = ?", (repo, number)).fetchone()


def index(
    db,
    cfg: Config,
    settings: dict,
    now: datetime,
    only: Container | None = None,
    detail: bool = False,
) -> tuple[list[dict], list[dict], list[tuple]]:
    """The public view of each open PR of the config, in two groups. With `only`, of the PRs of
    these `(repo, number)`. `detail` is that of `public_pr`.

    The first group holds each PR that `public_pr` classifies, by category in the order of
    `CATEGORIES`, then highest weight first. The second group holds each other open PR, newest
    `ready_at` first. The third value is not public: the `pr` row and the classification of each PR
    of the second group, for `not_classified`.
    """
    classified, others, left = [], [], []
    prs = store.open_prs(db, cfg)
    runs, assignments = store.classifications(db), assigner.all_open(db)
    ranks = assigner.ranks(prs, assigner.orders(db))
    places = run_queue.places(db, cfg, now)
    for pr in sorted(prs, key=lambda p: p["ready_at"], reverse=True):
        key = pr["repo"], pr["number"]
        if only is not None and key not in only:
            continue
        run = runs.get(key)
        entry = run and assigner.priority(pr, run, settings, now, ranks[key], cfg)
        reviews = review(cfg, pr, assignments[key], settings, now)
        view = public_pr(pr, run, entry, cfg, reviews, detail, places.get(key))
        if view["classified"]:
            classified.append(view)
        else:
            others.append(view)
            left.append((pr, run))
    order = list(CATEGORIES.values())
    classified.sort(key=lambda v: (order.index(v["category"]), -v["weight"]))
    return classified, others, left


def start_text(minutes: int | None) -> str:
    """When a run starts, from the `minutes` of `run_queue.places`; empty if it is not known."""
    if minutes is None:
        return ""
    if minutes == 0:
        return "soon"
    return f"in about {f'{minutes} min' if minutes < 60 else f'{minutes / 60:.0f} h'}"


def queue_text(place: dict | None, again: bool = False) -> str | None:
    """A place of `run_queue.places` in words, or None with no place. `again` is whether the page
    shows an older review."""
    if place is None:
        return None
    name = "New AI review" if again else "AI review"
    if place["running"]:
        return f"{name} in progress"
    start = start_text(place["minutes"])
    return f"{name}: position {place['position']} in the queue{start and f', starts {start}'}"


# The text for a PR that is not a draft, with no public review and no place in the queue: after an
# injection verdict or too many failed runs.
NO_REVIEW = "AI review not available yet"


def no_review(view: dict, reason: str | None = None) -> str:
    """Why the page of a PR with no `queue_text` has no AI review. `reason` is that of
    `store.run_state`, for a maintainer."""
    if view["state"] != "open":
        return "No AI review"
    if view["draft"]:
        return "No AI review while the PR is a draft"
    return f"No AI review: {reason}" if reason else NO_REVIEW


def status_line(view: dict) -> str:
    """The line that a PR gets on GitHub: whose turn it is, and the result of the AI review or the
    place of the PR in its queue.

    `view` is a `public_pr` with detail, so the line holds public values only.
    """
    if view["draft"]:
        return "Draft: ready the PR to enter the review queue"
    if not view["classified"]:
        return queue_text(view["ai_queue"]) or NO_REVIEW

    def who(*statuses) -> str:
        found = [r["login"] for r in view["reviewers"] if r["status"] in statuses]
        first, *rest = found or ["a reviewer"]
        return f"{first} and {len(rest)} others" if len(rest) > 1 else " and ".join([first, *rest])

    phase = view["phase"]
    if phase == PHASES[0]:
        line = f"Waiting for review by {who(PHASES[0])}"
    elif phase == PHASES[1]:
        reviewed = who("Changes requested", "Commented", "Review dismissed")
        line = f"Waiting for author: re-request {reviewed} when ready"
    elif phase == "Approved":
        line = f"Approved by {who('Approved')}"
    elif phase == FINAL:
        line = f"Approved by {who('Approved')}, needs a final approval"
    else:
        line = "Waiting for a reviewer"
    if text := queue_text(view["ai_queue"], again=True):
        return f"{line} · {text}"
    if (review := view["review"]) is None:
        return line
    blocking = sum(f["blocking"] for f in review["findings"])
    minor = len(review["findings"]) - blocking
    found = [plural(blocking, "possible problem")] if blocking else []
    if minor:
        found.append(f"{minor} minor" if blocking else plural(minor, "minor problem"))
    old = " of an older commit" if review["outdated"] else ""
    return f"{line} · AI review{old}: {', '.join(found) or 'no findings'}"


def qualifiers(view: dict) -> tuple[tuple[str, str], ...]:
    """The values of a `public_pr` for the qualifiers of the search, joined with `|`. `review` has
    the phase, and also "Changes requested" if a reviewer has that status.
    """
    changes = REVIEW_STATES["CHANGES_REQUESTED"]
    review = [changes] if any(r["status"] == changes for r in view["reviewers"]) else []
    return (
        ("author", view["author"]),
        ("label", "|".join(view.get("labels", ()))),
        ("review", "|".join([view["phase"] or "", *review])),
        ("reviewer", "|".join(r["login"] for r in view["reviewers"])),
        ("assignee", "|".join(view["assignees"])),
        ("repo", view["repo"].split("/")[1]),
        ("is", "draft" if view["draft"] else ""),
        ("pr", str(view["number"])),
    )


def categories(prs: list[dict], shares: list[dict]) -> list[dict]:
    """Each of `shares` with its `prs` of the first group of `index`, the count of them in each of
    its `phases`, and the longest `wait` in days."""
    out = []
    for s in shares:
        found = [p for p in prs if p["category"] == s["name"]]
        phases = [p["phase"] for p in found]
        out.append(
            s
            | {
                "id": s["key"].removeprefix("share_").replace("_", "-"),
                "prs": found,
                "phases": {x: phases.count(x) for x in ("No reviewer", FINAL, *PHASES)},
                "wait": max((p["inputs"]["days"] for p in found), default=None),
            }
        )
    return out


def own_author(db, cfg: Config, user_id: int | None) -> str | None:
    """The author of the open PRs of a GitHub account, or None if it has none in the config."""
    if user_id is None:
        return None
    query = "SELECT repo, author FROM pr WHERE author_id = ? AND state = 'open'"
    query += " ORDER BY updated_at DESC"
    slugs = {r.slug for r in cfg.repos}
    return next((r["author"] for r in db.execute(query, (user_id,)) if r["repo"] in slugs), None)


def account(db, login: str, user: str | None, user_id: int | None, maintainer: bool) -> int | None:
    """The ID of the account of the author `login`, if the account `user_id` with the login `user`
    can change its choice for the posts of findings, else None."""
    query = "SELECT author_id, author_class FROM pr WHERE lower(author) = lower(?)"
    row = db.execute(f"{query} ORDER BY updated_at DESC", (login,)).fetchone()
    if user is not None and user.lower() == login.lower():
        # The PRs of the login can be of an account that had it before.
        return user_id
    if row is None or row["author_class"] == "bot":
        return None
    return row["author_id"] if maintainer or row["author_id"] == user_id else None


def contributor(
    db,
    cfg: Config,
    login: str,
    settings: dict,
    now: datetime,
    user: str | None,
    user_id: int | None,
    maintainer: bool,
) -> dict | None:
    """The public page of the author `login`, or None if the `pr` table has no PR of it and it is
    not `user`, the login of the account `user_id`.

    `repos` has each repository with a PR of the author: its count of `merged` PRs, None for a bot,
    the public view of each open PR that is not a draft, in the order of the ranks, and of each
    draft. `order` is the stored order, or None if it has no effect. `can_order` is whether the
    account `user_id` can change it.
    """
    query = (
        "SELECT repo, number, author, author_class, author_merged, state FROM pr"
        " WHERE lower(author) = lower(?) ORDER BY updated_at"
    )
    rows = db.execute(query, (login,)).fetchall()
    by_repo = {r.slug: [p for p in rows if p["repo"] == r.slug] for r in cfg.repos}
    rows = [p for found in by_repo.values() for p in found]
    if rows:
        author, author_class = rows[-1]["author"], rows[-1]["author_class"]
    elif user is not None and user.lower() == login.lower():
        author, author_class = user, "maintainer" if maintainer else "contributor"
    else:
        return None
    keys = {(p["repo"], p["number"]) for p in rows if p["state"] == "open"}
    classified, others, _ = index(db, cfg, settings, now, only=keys)
    shown = {(v["repo"], v["number"]): v for v in classified + others}
    orders = assigner.orders(db)
    repos = []
    for repo, found in by_repo.items():
        if not found:
            continue
        ranked = assigner.author_prs(db, repo, author)
        may = maintainer or assigner.is_author(ranked, user_id)
        order = orders.get((repo, author.lower()))
        # The count of a PR is of its last read, so a PR that merged after it is not in it.
        merged = sum(p["state"] == "merged" for p in found)
        merged = max(merged, *(p["author_merged"] or 0 for p in found))
        repos.append(
            {
                "repo": repo,
                "merged": None if author_class == "bot" else merged,
                "prs": [shown[repo, p["number"]] for p in ranked],
                "drafts": [v for k, v in shown.items() if k[0] == repo and v["draft"]],
                "order": order
                if any(order and assigner.is_placed(p, order) for p in ranked)
                else None,
                "can_order": may and len(ranked) > 1 and author_class == "contributor",
            }
        )
    return {
        "login": author,
        "author_class": author_class,
        "merged": sum(r["merged"] or 0 for r in repos),
        "repos": repos,
    }


def freshness(db, cfg: Config, now: datetime) -> list[dict]:
    """The time of the last PR facts refresh of each repository of the config, or None.

    `stale` is true if it is None or older than 3 poll intervals.
    """
    at = {r["repo"]: r["at"] for r in db.execute("SELECT repo, at FROM refresh")}
    limit = timedelta(minutes=3 * cfg.poll_minutes)
    return [
        {
            "repo": r.slug,
            "at": at.get(r.slug),
            "stale": r.slug not in at or now - store.parse(at[r.slug]) > limit,
        }
        for r in cfg.repos
    ]


def not_classified(db, cfg: Config, left: list[tuple], settings: dict, now: datetime) -> dict:
    """Why each PR of `left`, from `index`, has no public classification, by `(repo, number)`.

    `text` is the reason and the place of the PR in the run queue, and `run` the run that it names,
    if any.
    """
    all_runs = store.open_runs(db)
    places = run_queue.places(db, cfg, now)

    def why(pr, run) -> dict:
        key = pr["repo"], pr["number"]
        place, runs = places.get(key), all_runs[key]
        last = runs[-1] if runs else None
        text = queue_text(place)
        if place and place["running"]:
            return {"text": text, "run": last, "running": True}
        if pr["draft"]:
            reason, last = "draft", None
        elif run:
            reason, last = "injection verdict", run
        elif place:
            reason = None
        else:
            reason = store.run_state(pr, runs, cfg, settings["retriage_hours"], now)[1]
        text = " · ".join(x for x in (reason, text) if x)
        return {"text": text, "run": last, "running": False}

    return {(pr["repo"], pr["number"]): why(pr, run) for pr, run in left}


def pr_private(db, cfg: Config, pr, run, entry: dict | None, now: datetime) -> dict:
    """The maintainer part of the PR page.

    `run` is the classification, and `entry` the result of `weigh`. `said`, `review`, `labels` and
    `entry` take the place of the public values, also for a PR whose public view has none.
    """
    repo, number = pr["repo"], pr["number"]
    runs = store.runs(db, repo, number)
    settings = assigner.settings(db)
    trigger, reason = store.run_state(pr, runs, cfg, settings["retriage_hours"], now)
    request = db.execute(
        "SELECT * FROM request WHERE repo = ? AND number = ?", (repo, number)
    ).fetchone()
    assignments = db.execute(
        "SELECT * FROM assignment WHERE repo = ? AND number = ? ORDER BY id", (repo, number)
    ).fetchall()
    ids = [str(a["id"]) for a in assignments]
    audit_rows = db.execute(
        "SELECT * FROM audit WHERE kind = 'assignment' AND subject IN"
        f" ({', '.join('?' * len(ids))}) ORDER BY id",
        ids,
    ).fetchall()
    said = model_said(db, cfg, run)
    held = [a for a in assignments if a["state"] != "ended"]
    days = settings["expire_days"]
    return {
        "said": said,
        "review": said and public_review(cfg, pr, run, said["findings"]),
        "labels": run_labels(run, json.loads(pr["labels"]), cfg.repo(repo)),
        "trigger": trigger,
        "run_reason": reason,
        "request": request and dict(request),
        "running": any(r["status"] == "running" for r in runs),
        "pool_reason": assigner.pool_reason(db, cfg, repo, number, now),
        "entry": entry and priority_view(entry),
        "assignments": [
            dict(a)
            | {
                "expires": expires(a, pr, days, now),
                "shared_with": assigner.shared_with(db, cfg, a),
            }
            | (review_status(pr, a) if a["state"] != "ended" else {})
            for a in assignments
        ],
        "other_reviews": other_reviews(cfg, pr, held),
        "blocked": blocked(assignments),
        "can_assign": pr["state"] == "open" and not pr["draft"] and not held,
        "audit": [dict(a) for a in audit_rows],
        "runs": [dict(r) | {"seconds": seconds(r)} for r in reversed(runs)],
    }


# How long before its end the end of an assignment shows.
EXPIRES_SOON = timedelta(days=7)


def expires(a, pr, days: float, now: datetime) -> str | None:
    """The time at which rule 5 of the sync ends an assignment, with the setting `expire_days`, or
    None if it does not end it in the next `EXPIRES_SOON`.
    """
    if not days or pr["draft"] or a["state"] != "active":
        return None
    if a["source"] in assigner.BY_A_PERSON or a["other_reviewer"]:
        return None
    end = store.parse(max(a["active_since"], pr["ready_at"])) + timedelta(days=days)
    return store.ts(end) if end - now <= EXPIRES_SOON else None


def blocked(assignments) -> list[dict]:
    """The reviewers that are blocked from a PR, by the `given_back` assignments of the PR: the
    login and the time of the newest one.
    """
    out = {}
    for a in assignments:
        if a["end_reason"] == "given_back":
            out[a["reviewer"].lower()] = {"login": a["reviewer"], "at": a["ended_at"]}
    return list(out.values())


# The marks of `run.labels` that the label table shows, with their status words.
MARKS = {
    "new": "new",
    "dropped": "dropped by model",
}


def run_labels(run, github: list[dict] = (), repo: Repo | None = None) -> dict:
    """The label table of a run or a PR.

    First each label of the `ok` run `run`, if not None, with its origin, the model's reason of a
    free tag or of a dropped path label, and the marks of `run.labels`. Then each other label of
    `github`, the labels of the PR on GitHub, with the origin `human` or `not_human`. A label of
    `github` has its `human` flag; each other label has `human` None. `status` is the words of the
    marks and of `on GitHub`. With `repo`, a field tag of the run goes if `github` has only the
    other label of its field: that one counts.
    """
    found = json.loads(run["labels"] or "{}") if run else {}
    output = json.loads(run["output"]) if run else {}
    tags = {t.get("label"): t for t in output.get("tags", []) if isinstance(t, dict)}
    reasons = {label: t.get("reason") for label, t in tags.items()}
    # A drop that an injection verdict withholds is not in `dropped`, and shows no reason.
    reasons |= {
        d.get("label"): d.get("reason")
        for d in output.get("drop", [])
        if isinstance(d, dict) and d.get("label") in found.get("dropped", [])
    }
    # Matched as `label_key` matches: case and spaces ignored.
    on = {label_key(x["name"]): x for x in github}
    ran = origins(found.get("by_path", []), found.get("by_model", []))
    if repo:
        fields = repo.fields_on(list(on))
        fixed = {label_key(t.label) for t in repo.tags if t.group in fields}
        ran = [x for x in ran if (key := label_key(x["label"])) in on or key not in fixed]
    flag = {True: ["on GitHub (human)"], False: ["on GitHub (not human)"], None: []}
    items = [
        item
        | {
            "reason": reasons.get(item["label"]),
            "confidence": tags.get(item["label"], {}).get("confidence"),
            "human": on.get(label_key(item["label"]), {}).get("human"),
        }
        | {m: item["label"] in found.get(m, []) for m in MARKS}
        for item in ran
    ]
    for item in items:
        item["status"] = [word for m, word in MARKS.items() if item[m]] + flag[item["human"]]
    items += [
        {"label": x["name"], "origin": "human" if x["human"] else "not_human", "reason": None}
        | {"human": x["human"]}
        | dict.fromkeys(MARKS, False)
        | {"status": ["on GitHub"]}
        for key, x in on.items()
        if key not in {label_key(i["label"]) for i in ran}
    ]
    return {
        "run_id": run["id"] if run else None,
        "labels": items,
        "withheld": found.get("withheld") is True,
    }


def run_page(db, cfg: Config, run_id: int) -> dict | None:
    """The run page: the run, its input sections, output, usage and attempts, or None."""
    run = db.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    if run is None:
        return None
    attempts = []
    for a in db.execute("SELECT * FROM attempt WHERE run_id = ? ORDER BY n", (run_id,)):
        attempt = dict(a)
        for key in ("errors", "transcript", "tool_calls", "usage"):
            attempt[key] = json.loads(a[key] or "null")
        attempt["usage"] = attempt["usage"] or {}
        attempt["tokens"] = token_counts(attempt["usage"])
        attempt["failed"] = bool(attempt["errors"])
        attempt["turns"], attempt["unmatched"] = transcript_turns(
            attempt["transcript"], attempt["tool_calls"], lambda r, n: pr_href(db, cfg, r, n)
        )
        attempts.append(attempt)
    sections = input_sections(run["input"] or "")
    files = {s["path"]: s["id"] for s in sections if s.get("path")}
    key = (run["repo"], run["number"], run_id)
    before = db.execute(
        "SELECT max(id) FROM run WHERE repo = ? AND number = ? AND id < ?", key
    ).fetchone()[0]
    after = db.execute(
        "SELECT min(id) FROM run WHERE repo = ? AND number = ? AND id > ?", key
    ).fetchone()[0]
    return {
        "run": dict(run),
        "attempts": attempts,
        "sections": sections,
        "said": model_said(db, cfg, run, files),
        "labels": run_labels(run) if run["output"] else None,
        "usage": usage(attempts),
        "seconds": seconds(run),
        "before": before,
        "after": after,
    }


def public_run(db, cfg: Config, run_id: int) -> dict | None:
    """The public view of a run in a new dict, with the keys of `run_page` that are public, or None.

    A run is public if it is `reviewed` and not `hidden`, and `public_pr` shows a review of its PR.
    For each other run, the page is the one of an id that does not exist: a page of a failed run
    would tell a visitor that the other missing ids have an injection verdict.
    """
    row = db.execute("SELECT repo, number FROM run WHERE id = ?", (run_id,)).fetchone()
    if row is None or row["repo"] not in {r.slug for r in cfg.repos}:
        return None
    key = (row["repo"], row["number"])
    pr = find_pr(db, *key)
    current = store.classification(db, *key)
    if pr["draft"] or hidden(current) or not current["reviewed"]:
        return None
    query = f"SELECT id, output, {store.PUBLIC} FROM run WHERE repo = ? AND number = ? ORDER BY id"
    ids = [r["id"] for r in store.texts(db, query, key) if r["reviewed"] and not hidden(r)]
    if run_id not in ids:
        return None
    query = f"SELECT *, {store.PUBLIC} FROM run WHERE id = ?"
    run = db.execute(query, (run_id,)).fetchone()
    attempts = [
        dict(a) | {k: json.loads(a[k] or "null") for k in ("usage", "tool_calls", "transcript")}
        for a in db.execute("SELECT * FROM attempt WHERE run_id = ? ORDER BY n", (run_id,))
    ]
    for a in attempts:
        a["usage"] = a["usage"] or {}
    sections = input_sections(run["input"])
    files = {s["path"]: s["id"] for s in sections if s["path"]}
    output = json.loads(run["output"])
    review = public_review(cfg, pr, run, output["findings"])
    told = public_text(output) if run["described"] else {}
    texts = ("repo", "model", "effort", "status", "started_at", "finished_at", "head_sha")
    texts += ("base_sha", "prompt_sha", "trees", "docs", "system_prompt", "schema", "input")
    index = ids.index(run_id)
    return {
        "run": {k: str(run[k]) for k in texts}
        | {
            "id": int(run["id"]),
            "number": int(run["number"]),
            "prompt_version": run["prompt_version"] and int(run["prompt_version"]),
            "cost_usd": run["cost_usd"] and float(run["cost_usd"]),
        },
        "attempts": [
            {
                "n": int(a["n"]),
                "failed": a["errors"] != "[]",
                "cost_usd": a["cost_usd"] and float(a["cost_usd"]),
                "duration_ms": a["duration_ms"] and int(a["duration_ms"]),
                "tokens": token_counts(a["usage"]),
                "tools": public_tools(a["transcript"]),
            }
            for a in attempts
        ],
        "sections": sections,
        "said": {k: review[k] for k in ("model", "at")}
        | {"findings": [f | {"anchor": files.get(f["path"])} for f in review["findings"]]}
        | told
        | {"related": linked(db, cfg, told.get("related", []))},
        "labels": public_labels(run, cfg),
        "usage": usage(attempts),
        "seconds": seconds(run),
        "before": ids[index - 1] if index else None,
        "after": ids[index + 1] if index + 1 < len(ids) else None,
    }


def seconds(run) -> float | None:
    """The seconds from the start to the end of a run, or None if it has not ended."""
    try:
        start, end = store.parse(run["started_at"]), store.parse(run["finished_at"])
    except (TypeError, ValueError):
        return None
    return (end - start).total_seconds()


# The header line of an input section: the line, the kind, and the metadata JSON if any.
SECTION = re.compile(r"^(===== triage:([a-z-]+)(?: (.*))? =====)(?:\n|\Z)", re.M)


def input_sections(text: str) -> list[dict]:
    """The sections of a user message (see DESIGN.md, "Input").

    Each has an `id` for a link, the `kind`, a short `title`, the `header` line, the `text` and,
    for a file, the `path`. Text before the first header is a section of kind `start`. The `end`
    section goes. `document.defuse` makes sure that only a real header starts with the marker.
    """
    parts = SECTION.split(text)
    # After the text before the first header, each header gives four parts: the line, the kind,
    # the metadata and the text up to the next header.
    found = [("", "start", None, parts[0])]
    found += zip(parts[1::4], parts[2::4], parts[3::4], parts[4::4], strict=True)
    out = []
    for header, kind, meta, body in found:
        if kind == "end" or (kind == "start" and not body):
            continue
        try:
            meta = json.loads(meta or "{}")
        except ValueError:
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        path = meta.get("path")
        out.append(
            {
                "id": f"in-{len(out) + 1}",
                "kind": kind,
                "title": _section_title(kind, meta),
                "header": header,
                "text": body,
                "path": path if kind == "file" and isinstance(path, str) else None,
                "short": _short(body),
            }
        )
    return out


def _section_title(kind: str, meta: dict) -> str:
    """A short name of a section from its metadata: the path of a file or thread, the author of
    a comment or review.
    """
    if meta.get("path"):
        line = meta.get("line")
        return f"{meta['path']}:{line}" if isinstance(line, int) else str(meta["path"])
    if "author" in meta:
        state = f", {meta['state'].lower()}" if isinstance(meta.get("state"), str) else ""
        return f"{meta['author']}{state}"
    return ""


# The `usage` keys of an attempt, with the name that the page shows. The output has the thinking.
TOKENS = {
    "input_tokens": "input",
    "output_tokens": "output",
    "thinking_tokens": "thinking",
    "cache_creation_input_tokens": "cache write",
    "cache_read_input_tokens": "cache read",
}


def token_counts(usage: dict) -> dict[str, int]:
    """The counts of `TOKENS` in the `usage` of an attempt, by name."""
    return {name: int(usage[key]) for key, name in TOKENS.items() if key in usage}


def all_input(tokens: dict) -> int:
    """All input tokens of `tokens`, by the names of `TOKENS`: also the cache writes and reads."""
    return tokens["input"] + tokens["cache write"] + tokens["cache read"]


def usage(attempts: list[dict]) -> dict:
    """The tokens of `TOKENS` summed over the attempts, `read_in`: all input tokens, `cached`: the
    part of them that the cache gave or None, the CLI seconds and the tool calls.
    """
    tokens = {name: sum(a["usage"].get(key, 0) for a in attempts) for key, name in TOKENS.items()}
    read_in = all_input(tokens)
    times = [a["duration_ms"] for a in attempts if a["duration_ms"] is not None]
    return {
        "tokens": tokens,
        "read_in": read_in,
        "cached": tokens["cache read"] / read_in if read_in else None,
        "seconds": sum(times) / 1000 if times else None,
        "tool_calls": sum(len(a["tool_calls"]) for a in attempts),
    }


def pr_href(db, cfg: Config, repo, number) -> str | None:
    """The link of an issue or PR that model or tool output names, or None.

    Only a repository of the config with a positive integer number gets a link: its PR page if the
    `pr` table has the row, else the issue on GitHub, which goes to the PR if it is one. The URL
    holds only the slug of the config and the integer, so no model text goes into it.
    """
    # Not `cfg.repo`, which raises: an unknown repository gets no link.
    slug = next((r.slug for r in cfg.repos if r.slug == repo), None)
    if slug is None or type(number) is not int or number < 1:
        return None
    if find_pr(db, slug, number) is None:
        return f"https://github.com/{slug}/issues/{number}"
    return f"/pr/{slug}/{number}"


# The colour of each verdict that is true. A false verdict has none.
TRUE_TONES = {"injection": "bad", "security": "bad", "serious_fix": "warn", "trivial": "ok"}


def verdicts(output: dict) -> list[dict]:
    """The classification and the verdicts of an output, as rows of the verdict table."""
    kind = output.get("type") or {}
    rows = [("type", str(kind.get("value")), "info", kind.get("confidence"), kind.get("reason"))]
    if isinstance(output.get("authorship"), dict):
        a = output["authorship"]
        name = AUTHORSHIP.get(a.get("value"), "Not stated")
        rows.insert(0, ("authorship", name, "info", a.get("confidence"), a.get("reason")))
    if isinstance(output.get("webgpu"), dict):
        w = output["webgpu"]
        impact = "webgpu" if w.get("verdict") else "native"
        rows.append(("impact", impact, "info", w.get("confidence"), w.get("reason")))
    for name in ("injection", "security", "serious_fix", "trivial"):
        v = output.get(name) or {}
        true = v.get("verdict") is True
        reason = v.get("quote") if name == "injection" else v.get("reason")
        tone = TRUE_TONES[name] if true else ""
        value = "yes" if true else "no"
        rows.append((name.replace("_", " "), value, tone, v.get("confidence"), reason))
    keys = ("name", "value", "tone", "confidence", "reason")
    return [dict(zip(keys, row, strict=True)) for row in rows]


def flags(output: dict) -> list[dict]:
    """The verdicts of an output that are true, as badges."""
    reach = (output.get("security") or {}).get("reach")
    names = {"security": f"Security ({reach})"} if reach in ("web", "native") else {}
    return [
        {
            "name": names.get(v["name"], v["name"].capitalize()),
            "tone": v["tone"],
            "confidence": v["confidence"],
            "reason": v["reason"],
        }
        for v in verdicts(output)
        if v["tone"] and v["tone"] != "info"
    ]


def linked(db, cfg: Config, items: list[dict]) -> list[dict]:
    """The `related` items of an output, each with its link, and its state if it is a PR of the
    `pr` table that is not open."""
    out = []
    for r in items:
        href = pr_href(db, cfg, r.get("repo"), r.get("number"))
        pr = find_pr(db, r["repo"], r["number"]) if href else None
        state = pr["state"] if pr and pr["state"] != "open" else None
        out.append(r | {"href": href, "state": state})
    return out


def model_said(db, cfg: Config, run, files: dict[str, str] | None = None) -> dict | None:
    """The output of an `ok` run for a page, or None.

    `files` maps a file path to the id of its input section, for a link from a finding.
    """
    if run is None or not run["output"]:
        return None
    output = json.loads(run["output"])
    files = files or {}
    findings = [f for f in output.get("findings", []) if isinstance(f, dict)]
    diffs = suggested(run, findings)
    findings = [
        f | {"anchor": files.get(f.get("path")), "diff": d}
        for f, d in zip(findings, diffs, strict=True)
    ]
    return {
        "run_id": run["id"],
        "model": run["model"],
        "at": run["started_at"],
        "summary": output.get("summary"),
        "verdicts": verdicts(output),
        "flags": flags(output),
        "findings": findings,
        "related": linked(db, cfg, output.get("related", [])),
    }


# The prefix of the tool names of the MCP server in the transcript.
MCP_PREFIX = re.compile(r"mcp__[A-Za-z0-9_-]+?__")
# A tool result or an input section longer than this, in lines or characters, starts closed.
SHORT_LINES, SHORT_CHARS = 12, 1500


def transcript_turns(
    transcript: list[dict], calls: list[dict], href
) -> tuple[list[dict], list[dict]]:
    """The transcript of an attempt as turns, and the MCP tool calls that match no tool use.

    Each `tool_use` gets its `tool_result` by id and the first unmatched MCP call of the same
    tool whose arguments hold its input, which must be a JSON object: `args`, the input as
    `(key, JSON text)` pairs, and `call` with `chars`, `items` and `error`. A result with no tool
    use is a turn of its own. `href` gives the link of an item, or None. If the entries have `at`,
    `seconds` of a tool turn is the time to its result, and of each other turn the time since the
    entry before it.
    """
    results = {e.get("id"): e for e in transcript if e.get("kind") == "tool_result"}
    uses = {e.get("id") for e in transcript if e.get("kind") == "tool_use"}
    free = list(calls)
    turns = []
    last = 0
    for e in transcript:
        kind = e.get("kind")
        since, last = _seconds(last, e.get("at")), e.get("at")
        if kind == "tool_result":
            if e.get("id") not in uses:
                turns.append({"kind": "result", "result": _result(e)})
            continue
        if kind != "tool_use":
            turns.append(e | {"seconds": since})
            continue
        tool = MCP_PREFIX.sub("", e.get("tool", ""), count=1)
        try:
            args = json.loads(e.get("input", ""))
        except ValueError:
            args = None
        call = next((c for c in free if _matches(c, tool, args)), None)
        if call is not None:
            free.remove(call)
            call = _call(call, href)
        pairs = None
        if isinstance(args, dict) and tool != "StructuredOutput":
            pairs = [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in args.items()]
        turns.append(
            e
            | {
                "kind": "tool",
                "tool": tool,
                "args": pairs,
                "result": _result(results.get(e.get("id"))),
                "call": call,
                "seconds": _seconds(e.get("at"), results.get(e.get("id"), {}).get("at")),
            }
        )
    return turns, [_call(c, href) for c in free]


def public_tools(transcript: list[dict]) -> list[dict]:
    """The tool calls of a transcript in order, with nothing that the model or a tool wrote: the
    tool, and `at`, `seconds` and `error` as `transcript_turns` has them. The size of a result is
    not public: it can identify the file that the model read, such as `SECURITY.md`.
    """
    results = {e.get("id"): e for e in transcript if e["kind"] == "tool_result"}
    tools = []
    for e in transcript:
        if e["kind"] != "tool_use":
            continue
        tool = MCP_PREFIX.sub("", e["tool"], count=1)
        result = results.get(e["id"])
        tools.append(
            {
                "tool": tool,
                "at": e.get("at"),
                "seconds": _seconds(e.get("at"), result and result.get("at")),
                "error": result is not None and result.get("error") is True,
            }
        )
    return tools


def _seconds(start: float | None, end: float | None) -> float | None:
    return None if start is None or end is None else end - start


def _matches(call: dict, tool: str, args) -> bool:
    """True if `call` is of `tool` and its arguments hold each pair of the object `args`."""
    given = call.get("args")
    if call.get("tool") != tool or not isinstance(args, dict) or not isinstance(given, dict):
        return False
    return all(given.get(k) == v for k, v in args.items())


def _call(call: dict, href) -> dict:
    """An MCP call with a link for each item that has one."""
    items = [
        i | {"href": href(i.get("repo"), i.get("number"))}
        for i in call.get("items") or []
        if isinstance(i, dict)
    ]
    return call | {"items": items}


def _short(text: str) -> bool:
    """True if `text` has at most `SHORT_LINES` lines and `SHORT_CHARS` characters."""
    return text.count("\n") < SHORT_LINES and len(text) <= SHORT_CHARS


def _result(entry: dict | None) -> dict | None:
    if entry is None:
        return None
    text = entry.get("text", "")
    lines = text.count("\n") + 1 if text else 0
    return entry | {"lines": lines, "short": _short(text)}


def queue(db, cfg: Config, login: str, now: datetime) -> list[dict]:
    """The assignments of a reviewer that are not ended, with the title, the author and its class,
    the size and the draft flag of each PR, its `review_status`, the `other_reviews`, `again`: the
    reviewer has a review of an earlier round, `expires` and `shared_with`.
    """
    days = assigner.settings(db)["expire_days"]
    items = []
    for a in assigner.queue(db, login):
        pr = find_pr(db, a["repo"], a["number"])
        items.append(
            dict(a)
            | {
                "title": pr["title"] if pr else "",
                "author": pr["author"] if pr else "",
                "author_class": pr["author_class"] if pr else "",
                "lines": changed_lines(pr) if pr else None,
                "draft": bool(pr["draft"]) if pr else False,
                "other_reviews": other_reviews(cfg, pr, [a]) if pr else [],
                "again": bool(pr) and reviewed_before(pr, a),
                "expires": expires(a, pr, days, now) if pr else None,
                "shared_with": assigner.shared_with(db, cfg, a),
            }
            | (review_status(pr, a) if pr else {"phase": PHASES[a["state"] == "reviewed"]})
        )
    return items


def reviewed_before(pr, a) -> bool:
    """Whether the reviewer of an assignment has a review that is not after its `active_since`."""
    return any(
        x["by"].lower() == a["reviewer"].lower() and x["at"] <= a["active_since"]
        for x in json.loads(pr["reviews"])
    )


# The groups of a queue whose assignments use a slot, then the others.
IN_SLOTS = ("First review", "Re-review")
GROUPS = (*IN_SLOTS, "Reviewed by someone else", *PHASES[1:], "Draft")


def queue_groups(items: list[dict]) -> dict[str, list[dict]]:
    """The items of a `queue` by each of `GROUPS`. In "Waiting for author", the PRs with new commits
    go first."""
    groups = {name: [] for name in GROUPS}
    for a in items:
        if a["draft"]:
            name = "Draft"
        elif a["other_reviewer"]:
            name = "Reviewed by someone else"
        elif a["phase"] == PHASES[0]:
            name = IN_SLOTS[a["again"]]
        else:
            name = a["phase"]
        groups[name].append(a)
    groups["Waiting for author"].sort(key=lambda a: not a["new_commits"])
    return groups


def next_dispatch(db, reviewer: dict, hour: int, now: datetime) -> dict | None:
    """The next scheduled dispatch of a reviewer, as `assigner.scheduled_dispatches` makes it, or
    None if the reviewer is paused or has no day in its schedule.

    `due` is true if `assigner.due_day` gives a day: the daemon makes it after the due runs. Else
    `at` is the local time of the dispatch and `hours` the hours until then.
    """
    days = assigner.SCHEDULES[reviewer["schedule"]]
    if reviewer["paused"] or not days:
        return None
    if assigner.due_day(db, reviewer, hour, now):
        return {"due": True}
    zone = ZoneInfo(reviewer["timezone"])
    local = now.astimezone(zone)
    query = "SELECT max(local_date) FROM dispatch WHERE kind = 'scheduled' AND reviewer = ?"
    done = db.execute(query, (reviewer["login"],)).fetchone()[0] or ""
    day = local.date()
    if local.hour >= hour:
        day += timedelta(days=1)
    # A change of the time zone can put a done day after today.
    while day.weekday() not in days or day.isoformat() <= done:
        day += timedelta(days=1)
    at = datetime.combine(day, time(hour), zone)
    return {"due": False, "at": at, "hours": (at - now).total_seconds() / 3600}


def fill_slots(reviewer: dict, items: list[dict]) -> dict:
    """The `queue_groups` of the `queue` of a reviewer: `groups` has all, and `slots` the ones that
    use a slot. `active` is the count of the PRs in slots, and `empty` of the free slots. `over`
    marks the newest assignments in slots, over the limit.
    """
    for a in items:
        a["over"] = False
    groups = queue_groups(items)
    slots = {name: groups[name] for name in IN_SLOTS}
    active = sorted((a for group in slots.values() for a in group), key=lambda a: a["id"])
    limit = reviewer["queue_limit"]
    for i, a in enumerate(active):
        a["over"] = i >= limit
    return {
        "groups": groups,
        "slots": slots,
        "active": len(active),
        "empty": max(0, limit - len(active)),
    }


def board(db, cfg: Config, reviewer: dict, now: datetime, hour: int) -> dict:
    """A reviewer with its `fill_slots`, its last dispatch and its next scheduled dispatch."""
    last = db.execute(
        "SELECT id, at, kind, picks FROM dispatch WHERE reviewer = ? ORDER BY id DESC LIMIT 1",
        (reviewer["login"],),
    ).fetchone()
    return reviewer | {
        **fill_slots(reviewer, queue(db, cfg, reviewer["login"], now)),
        "last_dispatch": last and dict(last) | {"picks": len(json.loads(last["picks"]))},
        "next_dispatch": next_dispatch(db, reviewer, hour, now),
        "local": now.astimezone(ZoneInfo(reviewer["timezone"])),
    }


def boards(db, cfg: Config, now: datetime) -> list[dict]:
    """The `board` of each reviewer of the config."""
    hour = int(assigner.settings(db)["dispatch_hour"])
    return [board(db, cfg, r, now, hour) for r in assigner.reviewers(db, cfg)]


def final_approvals(db, cfg: Config, now: datetime) -> list[dict]:
    """The PRs in the phase `FINAL`, the oldest approval first. Not each of them is in the pool. The
    public queues show all of these fields.

    `by` has the logins of these reviewers, and `at` the time of the oldest approval.
    """
    held, settings, out = assigner.all_open(db), assigner.settings(db), []
    for pr in store.open_prs(db, cfg):
        found = assigner.approvals(pr, cfg)
        if not found or held[pr["repo"], pr["number"]]:
            continue
        if review(cfg, pr, [], settings, now)["phase"] != FINAL:
            continue
        by = [r.login for r in cfg.reviewers if r.login.lower() in found]
        item = {k: pr[k] for k in ("repo", "number", "title", "author")}
        out.append(item | {"by": by, "at": min(found.values())})
    return sorted(out, key=lambda x: x["at"])


# The fields of a reviewer and of an assignment on the public queues.
PUBLIC_REVIEWER = ("login", "write", "paused", "queue_limit")
PUBLIC_ASSIGNMENT = ("repo", "number", "title", "over")


def public_boards(db, cfg: Config, now: datetime) -> tuple[list[dict], list[dict]]:
    """The `fill_slots` of each reviewer of the config, with public fields only, and the
    `final_approvals`.

    A PR whose `public_pr` names no reviewer is not in them, and no count includes it.
    """
    waiting = final_approvals(db, cfg, now)
    only = assigner.all_open(db).keys() | {(x["repo"], x["number"]) for x in waiting}
    classified, others, _ = index(db, cfg, assigner.settings(db), now, only=only)
    shown = {(v["repo"], v["number"]) for v in classified + others if v["reviewers"]}
    out = []
    for r in assigner.reviewers(db, cfg):
        items = [a for a in queue(db, cfg, r["login"], now) if (a["repo"], a["number"]) in shown]
        filled = fill_slots(r, items)
        groups = {
            name: [{k: a[k] for k in PUBLIC_ASSIGNMENT} for a in group]
            for name, group in filled["groups"].items()
        }
        out.append(
            {k: r[k] for k in PUBLIC_REVIEWER}
            | {k: filled[k] for k in ("active", "empty")}
            | {"groups": groups, "slots": {name: groups[name] for name in IN_SLOTS}}
        )
    return out, [x for x in waiting if (x["repo"], x["number"]) in shown]


def system(db, cfg: Config, now: datetime) -> dict:
    """The pool size, the open PRs that wait for a run by trigger, the count of the due runs, also
    the requested ones, less the `prompt` runs, and the `running` runs.

    `prompt` counts the open PRs that are not a draft and have a review: `total`, `current` of them
    from the current prompt, and `due` of them for a `prompt` run.
    """
    waiting = dict.fromkeys(("first", "retry", "head"), 0)
    requests = store.requests(db)
    hours = assigner.settings(db)["retriage_hours"]
    due = 0
    prompt = {"total": 0, "current": 0, "due": 0}
    runs = store.open_runs(db)
    for pr in store.open_prs(db, cfg):
        found = runs[pr["repo"], pr["number"]]
        trigger, _ = store.run_state(pr, found, cfg, hours, now)
        if not pr["draft"] and (ok := [r for r in found if r["status"] == "ok"]):
            # As `store.CLASSIFICATION` selects it.
            review = max(ok, key=lambda r: (r["head_sha"] == pr["head_sha"], r["id"]))
            prompt["total"] += 1
            prompt["current"] += not store.is_old(review, cfg)
        if trigger == "prompt":
            prompt["due"] += 1
            trigger = None
        asked = (pr["repo"], pr["number"]) in requests
        due += bool(trigger or (asked and not any(r["status"] == "running" for r in found)))
        if trigger in waiting:
            waiting[trigger] += 1
    running = db.execute(
        "SELECT id, repo, number, trigger, started_at FROM run WHERE status = 'running' ORDER BY id"
    ).fetchall()
    return {
        "pool": len(assigner.pool(db, cfg, now)),
        "waiting": waiting,
        "due": due,
        "prompt": prompt,
        "running": [dict(r) for r in running],
    }


def prompt_backlog(db, system: dict, now: datetime) -> dict:
    """The `prompt` counts of `system`, with the `day` of the `prompt` runs (`store.day_runs`), the
    `run` in progress, if any, whether a maintainer `paused` them, and `reason`: why no such run can
    start now, or None."""
    counts = system["prompt"]
    reason = store.prompt_hold(db, now)
    if not reason and system["due"]:
        reason = "Other runs go first"
    if not reason and not counts["due"]:
        left = plural(counts["total"] - counts["current"], "PR")
        reason = f"{left} with a new head or too many failed runs"
    return counts | {
        "day": store.day_runs(db, now, prompt=True),
        "run": next((r for r in system["running"] if r["trigger"] == "prompt"), None),
        "paused": assigner.settings(db)["prompt_paused"] == 1,
        "reason": reason,
    }


# The time after `daemon.due` at which the daemon is overdue.
DAEMON_GRACE = timedelta(minutes=2)
# The time before the end of the Claude login at which the header starts to warn.
LOGIN_WARNING = timedelta(days=7)


def daemon_status(db, now: datetime) -> dict:
    """The `daemon` row with its `status`: "Sleeping", "Working", "Overdue", "Stopped", or "Not
    started" with no row. `next` is the start of the next loop, or None if it is not known. `login`
    is None until the Claude login is about to end, then "soon", then "ended".
    """
    row = db.execute("SELECT * FROM daemon").fetchone()
    if row is None:
        empty = {"next": None, "docs_at": None, "login_ends": None, "login": None}
        return empty | {"status": "Not started", "failed": {}}
    ends = row["login_ends"] and store.parse(row["login_ends"])
    login = "soon" if ends and ends - now <= LOGIN_WARNING else None
    if ends and ends <= now:
        login = "ended"
    out = dict(row) | {"failed": json.loads(row["failed"]), "next": None, "login": login}
    if row["due"] is None:
        return out | {"status": "Stopped"}
    if now > store.parse(row["due"]) + DAEMON_GRACE:
        return out | {"status": "Overdue"}
    if row["step"] == "sleep":
        return out | {"status": "Sleeping", "next": row["due"]}
    return out | {"status": "Working"}


# The time for which the PR reads or the model runs can fail before the service is not healthy.
UNHEALTHY = timedelta(hours=1)
# The age of the last backup from which the service is not healthy. A backup runs each hour.
BACKUP_LATE = timedelta(hours=3)


def healthy(db, cfg: Config, now: datetime) -> bool:
    """True if the daemon is on time, neither the PR reads nor the model runs have failed for
    `UNHEALTHY`, and the backup is not late."""
    if backup_late(cfg, now):
        return False
    status = daemon_status(db, now)
    since = [status["failed"].get(step) for step in ("PRs", "runs")]
    return status["status"] in ("Sleeping", "Working") and not any(
        at and now - store.parse(at) > UNHEALTHY for at in since
    )


def backup_late(cfg: Config, now: datetime) -> bool:
    """True if the last backup is older than `BACKUP_LATE`. Each backup of a server touches the file
    `backup` beside the database; with no such file, there are no backups."""
    try:
        at = store.path(cfg).resolve().with_name("backup").stat().st_mtime
    except FileNotFoundError:
        return False
    return now.timestamp() - at > BACKUP_LATE.total_seconds()


# The docs that only a Mac can fetch. `deploy/push-mac-docs.sh` sends them to a server.
MAC_DOCS = ("metal-api", "metal-stdlib")
MAC_DOCS_OLD = timedelta(days=90)


def mac_docs(cfg: Config, now: datetime) -> str | None:
    """The problem of the `MAC_DOCS` in the doc store: "missing", "old" or None."""
    try:
        # The time of the state file is the time of the last check of the doc.
        at = min((cfg.var / "docs" / d / ".state.json").stat().st_mtime for d in MAC_DOCS)
    except FileNotFoundError:
        return "missing"
    return "old" if now.timestamp() - at > MAC_DOCS_OLD.total_seconds() else None


def daemon_jobs(db, cfg: Config, status: dict, system: dict, boards: list[dict], now) -> list[dict]:
    """The jobs of the daemon: the step, the last time and the next time of each.

    `status` is of `daemon_status`, and `system` of `system`. A job that is due waits for the next
    loop. The runs also wait for the end of each limit that holds them. Only a daemon that is
    "Sleeping" or "Working" has next times.
    """
    loop = status["next"]
    read = [f["at"] for f in freshness(db, cfg, now)]
    run = db.execute("SELECT max(finished_at) AS at FROM run").fetchone()
    dispatch = db.execute("SELECT max(at) AS at FROM dispatch WHERE kind = 'scheduled'").fetchone()
    coming = [b["next_dispatch"] for b in boards if b["next_dispatch"]]
    later = [store.ts(d["at"]) for d in coming if not d["due"]]
    docs = status["docs_at"]
    pause = DOCS_RETRY if "docs" in status["failed"] else timedelta(hours=cfg.docs_hours)
    docs_next = docs and store.ts(store.parse(docs) + pause)
    limits = (subscription(db, now), store.day_runs(db, now))
    held = [x["until"] for x in limits if x and x["held"]]
    runs_next = (None if None in held else max(held)) if held else loop
    dispatch_next = loop if any(d["due"] for d in coming) else min(later, default=None)
    jobs = [
        {"step": "PRs", "last": None if None in read else min(read), "next": loop},
        {
            "step": "runs",
            "last": run["at"],
            "next": runs_next if system["due"] else None,
            "due": system["due"],
            "held": bool(held),
        },
        {
            "step": "dispatches",
            "last": dispatch["at"],
            "next": dispatch_next,
        },
        {"step": "docs", "last": docs, "next": max(docs_next, loop or docs_next) if docs else loop},
    ]
    if status["status"] not in ("Sleeping", "Working"):
        for job in jobs:
            job["next"] = None
    return jobs


def storage(db, cfg: Config) -> dict[str, int | None]:
    """The bytes of the database, of the Git mirrors and the docs as `daemon.measure` stored them,
    and of the free disk."""
    row = db.execute("SELECT git_bytes, docs_bytes FROM daemon").fetchone()
    # On a server, the path is a link to a file in another directory.
    db = store.path(cfg).resolve()
    return {
        # Also the WAL files of SQLite.
        "database": sum(p.stat().st_size for p in db.parent.glob(f"{db.name}*")),
        "git": row and row["git_bytes"],
        "docs": row and row["docs_bytes"],
        "free": shutil.disk_usage(cfg.var).free,
    }


def subscription(db, now: datetime) -> dict | None:
    """The `usage` row of the Claude subscription (see `triage.usage.parse`), or None.

    `windows` is `store.usage_windows`, and `read_at` the time of the read. `held` is
    `store.usage_holds`, and `until` is the last reset time of `held`, or None if one is unknown.
    A window with no label gets the label "Unnamed window".
    """
    row = db.execute("SELECT read_at, data FROM usage").fetchone()
    if row is None:
        return None
    held = store.usage_holds(db, now)
    resets = [w["resets_at"] for w in held]

    def named(windows):
        return [w | {"label": w["label"] or "Unnamed window"} for w in windows]

    return json.loads(row["data"]) | {
        "windows": named(store.usage_windows(db, now)),
        "held": named(held),
        "read_at": row["read_at"],
        "until": None if None in resets else max(resets, default=None),
    }


# The name of each `github_limit.resource` that the clients use.
GITHUB_LIMITS = {"graphql": "GraphQL API", "core": "REST API"}


def github_limits(db, now: datetime) -> list[dict]:
    """The rate limits of GitHub as windows, in the form of the ones of `subscription`, with `used`
    and `allowed`. After the reset time, the use is 0."""
    out = []
    for r in db.execute("SELECT * FROM github_limit ORDER BY resource DESC"):
        ended = store.parse(r["resets_at"]) <= now
        used = 0 if ended else r["allowed"] - r["remaining"]
        out.append(
            {
                "label": GITHUB_LIMITS.get(r["resource"], r["resource"]),
                "used": used,
                "allowed": r["allowed"],
                "used_percent": round(100 * used / r["allowed"], 1) if r["allowed"] else 0,
                "resets_at": None if ended else r["resets_at"],
            }
        )
    return out


def waiting_runs(db, cfg: Config, now: datetime) -> list[dict]:
    """The PRs that wait for a run, in run order: each place of `run_queue.places`, with `start`."""
    return [
        place | {"repo": repo, "number": number, "start": start_text(place["minutes"])}
        for (repo, number), place in run_queue.places(db, cfg, now).items()
        if not place["running"]
    ]


def runs(db, also: int | None = None) -> list[dict]:
    """The newest `LIMIT` runs, and the run `also`, with the title of the PR, the seconds, and the
    tokens of `TOKENS` summed over the attempts, as `tokens_in` (all input) and `tokens_out`.
    """
    sums = ", ".join(f"sum(json_extract(a.usage, '$.{key}')) AS {key}" for key in TOKENS)
    rows = db.execute(
        "SELECT run.id, run.repo, run.number, run.status, run.trigger, run.model, run.effort,"
        f" run.started_at, run.finished_at, run.cost_usd, run.error, pr.title, {sums}"
        " FROM run LEFT JOIN pr USING (repo, number) LEFT JOIN attempt a ON a.run_id = run.id"
        " WHERE run.id IN (SELECT id FROM run ORDER BY id DESC LIMIT ?) OR run.id = ?"
        " GROUP BY run.id ORDER BY run.id DESC",
        (LIMIT, also),
    )
    out = []
    for r in rows:
        tokens = {name: r[key] or 0 for key, name in TOKENS.items()}
        read_in = all_input(tokens)
        out.append(
            dict(r) | {"seconds": seconds(r), "tokens_in": read_in, "tokens_out": tokens["output"]}
        )
    return out


def audit_columns(rows: list[dict]) -> list[str]:
    """The columns of `old`, `new` and `reason` that are not empty in at least one audit row."""
    return [key for key in ("old", "new", "reason") if any(r[key] for r in rows)]


def audit(db, also: int | None = None) -> list[dict]:
    """The newest `LIMIT` audit rows, as many of the kinds that contributors write, and the row
    `also`: those of contributors must not push the others out. An assignment row also has the
    `repo`, `number` and `reviewer` of its assignment, or None for each.
    """
    own = "kind IN ('order', 'post', 'author')"
    rows = db.execute(
        "SELECT audit.*, a.repo, a.number, a.reviewer FROM audit LEFT JOIN assignment a"
        " ON audit.kind = 'assignment' AND audit.subject = CAST(a.id AS TEXT)"
        f" WHERE audit.id IN (SELECT id FROM audit WHERE NOT {own} ORDER BY id DESC LIMIT ?)"
        f" OR audit.id IN (SELECT id FROM audit WHERE {own} ORDER BY id DESC LIMIT ?)"
        " OR audit.id = ? ORDER BY audit.id DESC",
        (LIMIT, LIMIT, also),
    )
    return [dict(r) for r in rows]


def dispatches(db, also: int | None = None) -> list[dict]:
    """The newest `LIMIT` dispatches, and the dispatch `also`."""
    rows = db.execute(
        "SELECT id, reviewer, actor, at, kind, local_date, wanted, picks FROM dispatch"
        " WHERE id IN (SELECT id FROM dispatch ORDER BY id DESC LIMIT ?) OR id = ?"
        " ORDER BY id DESC",
        (LIMIT, also),
    )
    return [dict(r) | {"picks": json.loads(r["picks"])} for r in rows]


def picks(db, cfg: Config, dispatch_id: int) -> list[dict]:
    """The picks of a dispatch, each with the title of its PR, and its name as `ref`."""

    def one(p) -> dict:
        ref = short_repos(cfg, f"{p['repo']}#{p['number']}")
        return p | {"ref": ref, "title": find_pr(db, p["repo"], p["number"])["title"]}

    row = db.execute("SELECT picks FROM dispatch WHERE id = ?", (dispatch_id,)).fetchone()
    return [one(p) for p in json.loads(row[0])]


def dispatch_page(db, dispatch_id: int) -> dict | None:
    """A dispatch with its pool and picks, and whether `replay` gives the stored picks."""
    row = db.execute("SELECT * FROM dispatch WHERE id = ?", (dispatch_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    for key in ("settings", "pool", "excluded", "picks"):
        out[key] = json.loads(row[key])
    # A pick of an older dispatch has more keys.
    picks = [{k: p[k] for k in ("repo", "number")} for p in out["picks"]]
    out["replays"] = assigner.replay(row) == picks
    # The pool of an older dispatch has no category.
    for e in out["pool"]:
        e["category"] = CATEGORIES.get(e.get("category"), "")
    out["pool"].sort(key=lambda e: (e["category"], -e["key"]))
    return out


def security(db, cfg: Config) -> list[dict]:
    """Open PRs whose classification has a security verdict, with the reason and the reach. The
    ones that web content can reach go first."""
    out = []
    runs = store.classifications(db, "json_extract(run.output, '$.security.verdict')")
    for pr in store.open_prs(db, cfg):
        run = runs.get((pr["repo"], pr["number"]))
        if run is None:
            continue
        found = store.loads(run["output"])["security"]
        item = {"run_id": run["id"], "reason": found["reason"], "reach": found.get("reach")}
        out.append(_item(pr) | item)
    return sorted(out, key=lambda i: i["reach"] != "web")


def _item(pr) -> dict:
    return {"repo": pr["repo"], "number": pr["number"], "title": pr["title"]}
