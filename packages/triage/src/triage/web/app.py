"""The web UI: the app factory and the route table with the access of each route.

No handler starts a model run or reads a PR from GitHub: "Triage now" writes a `request` row for the
daemon loop, and "Refresh" and a webhook a row for the refresh loop. The only network calls are the
two OAuth calls.
"""

import asyncio
import contextlib
import functools
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import zoneinfo
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import jinja2
from markupsafe import Markup, escape
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import activity, assigner, config, patch, posting, run_queue, store
from ..config import Config
from . import auth, markdown, views
from .limits import Window

HERE = Path(__file__).parent
HEADERS = [
    (
        b"content-security-policy",
        b"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'"
        b" https://avatars.githubusercontent.com;"
        b" connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"x-robots-tag", b"noindex"),
]
IMMUTABLE = b"max-age=31536000, immutable"
OAUTH_PATHS = ("/login", "/auth/callback")
# A path of this site. A browser reads `//` and `/\` at the start as another site.
LOCAL_PATH = re.compile(r"/(?!/)[!-\[\]-~]{1,300}")
# The routes that answer JSON, also for an error, and that take an API token.
API = "/api/"
# Each origin can read the answers of the API, but only without cookies. See `Headers`.
CORS = (b"access-control-allow-origin", b"*")
PREFLIGHT = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST",
    "Access-Control-Allow-Headers": "Authorization, Content-Type",
    "Access-Control-Max-Age": "86400",
}
# Room for the texts of a post.
MAX_BODY_BYTES = 64 * 1024
BAD_REQUEST = (
    "The request needs `Content-Type: application/json` and a JSON object with text values,"
    f" at most {MAX_BODY_BYTES // 1024} KiB."
)
# The events of the GitHub App that change the PR facts, and the largest payload. The text of a PR
# has at most 65,536 characters, and an edit has it two times.
WEBHOOK_EVENTS = ("pull_request", "pull_request_review")
MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
# How many webhooks are read at a time, and the seconds for each.
WEBHOOK_READS, WEBHOOK_SECONDS = 4, 5
# The seconds between two looks of `/changes` at the database, between two signs of life, and until
# the browser must connect again, so that a stream ends after its session.
CHANGES_SECONDS = 0.25
CHANGES_PING = 15
CHANGES_END = 600
# The longest wait of "Refresh" for the refresh loop.
REFRESH_SECONDS = 60
# Path ids above this get 404. It is a round number below 2^63 - 1, the largest SQLite integer.
MAX_ID = 10**18 - 1
# `id:12` or `12` in a search.
SEARCHED_ID = re.compile(r"(?:^|\s)(?:id:)?#?([0-9]{1,18})(?:\s|$)", re.I)
# Unicode categories that `plain` shows as escapes: controls, format (such as bidi controls),
# private use, surrogates, and line and paragraph separators.
HIDDEN = {"Cc", "Cf", "Co", "Cs", "Zl", "Zp"}
# A setting value of the form: at most 9 digits before and after the point.
NUMBER = re.compile(r"[0-9]{1,9}(\.[0-9]{1,9})?")
NOT_NUMBER = "The value must be a number such as 3 or 0.5"
# The numbers of an order.
NUMBERS = re.compile(r"[0-9]{1,9}( [0-9]{1,9})*")
# The choices of an author for the automatic posts.
CHOICES = {"default": None, "on": True, "off": False}
# The POSTs of an account that is not a maintainer: the most, and the seconds for them.
USER_LIMITS = ((10, 60), (50, 24 * 3600))

# The pages of the tabs of "Service".
TABS = {
    "/status": "Status",
    "/log": "Daemon log",
    "/runs": "Runs",
    "/dispatches": "Dispatches",
    "/audit": "Audit",
    "/reviewers": "Reviewers",
    "/settings": "Settings",
}
# The macros of `links.html.jinja`. A page has hundreds of each.
LINKS = (
    "github_link",
    "pr_link",
    "user",
    "author_link",
    "chip",
    "qualifiers",
    "pr_cells",
    "run_row",
)

# The access of a route. Names, not strings, in `ROUTES`: a typo fails at import, not open.
ALL = "all"
# Each account that is logged in. The handler checks that it is the author.
USER = "user"
# The same, for a POST that writes nothing: `USER_LIMITS` does not count it.
USER_READ = "user read"
MAINTAINER = "maintainer"


@dataclass
class Page:
    """One request after `guard`: the database, the user and the body of a POST."""

    request: Request
    db: sqlite3.Connection
    cfg: Config
    login: str | None
    """The GitHub login of the session or of the API token."""
    maintainer: str | None
    """The login as `[[reviewer]]` spells it, if the user is a maintainer."""
    body: dict[str, str]
    changes: str = ""
    """`store.changes` before the handler read anything, for a page of a maintainer."""

    @property
    def user_id(self) -> int | None:
        """The account ID of the user, or None for a visitor and in the public view."""
        if self.maintainer:
            # A request with an API token can have the session of another user.
            return self.cfg.reviewer(self.maintainer).id
        return self.request.session.get("id") if self.login else None

    def render(self, template: str, status: int = 200, **data) -> HTMLResponse:
        if self.maintainer:
            row = assigner.reviewer(self.db, self.cfg, self.maintainer)
            zone, data["theme"] = row["timezone"], row["theme"]
            now = store.now()
            data["subscription"] = views.subscription(self.db, now)
            data["github_limits"] = views.github_limits(self.db, now)
            data["day_runs"] = store.day_runs(self.db, now)
            data["daemon"] = views.daemon_status(self.db, now)
            data["loops"] = activity.stored_loops(self.db)
            data["lines_kept"] = activity.stored_lines(self.db)
            data["look"] = len(assigner.needs_look(self.db, self.cfg, now))
            data["changes"] = self.changes
        else:
            zone = "UTC"
            own = views.own_author(self.db, self.cfg, self.user_id) or self.login
            data["own_page"] = contributor_url(own)
        return render(
            self.request, template, status, self.login, self.maintainer, zone=zone, **data
        )

    def error(self, status: int, message: str) -> Response:
        if self.request.url.path.startswith(API):
            return error(self.request, status, message)
        return self.render("error.html.jinja", status, code=status, message=message)


def contributor_url(author: str | None) -> str | None:
    return author and f"/contributor/{quote(author, safe='')}"


def tab(path: str) -> str | None:
    """The key of `TABS` for a path: also `/runs` for a run, and `/dispatches` for a dispatch."""
    path = "/runs" if path.startswith("/run/") else path
    return next((t for t in TABS if path == t or path.startswith(f"{t}/")), None)


def render(
    request: Request,
    template: str,
    status: int,
    login: str | None,
    maintainer: str | None,
    zone: str = "UTC",
    **data,
) -> HTMLResponse:
    """A page. `zone` is the time zone of the times on it."""
    state = request.app.state
    html = state.templates.get_template(template).render(
        zone=zone,
        login=login,
        maintainer=maintainer,
        csrf=request.session.get("csrf", ""),
        dev_login=state.dev_login,
        public=request.session.get("public"),
        path=request.url.path,
        tab=tab(request.url.path),
        **data,
    )
    return HTMLResponse(html, status_code=status, headers={"Cache-Control": "no-store"})


def answer(errors: dict, **data) -> JSONResponse:
    """The answer of a POST: 422 with the error of each field, else `ok` and `data`."""
    if errors:
        return JSONResponse({"errors": views.field_errors(errors)}, status_code=422)
    return JSONResponse({"ok": True} | data)


def error(
    request: Request,
    status: int,
    message: str,
    login: str | None = None,
    maintainer: str | None = None,
) -> Response:
    """The error page, or its JSON for an `API` path. `message` is a fixed text, never data."""
    if request.url.path.startswith(API):
        return JSONResponse({"error": message}, status, {"Cache-Control": "no-store"})
    return render(
        request, "error.html.jinja", status, login, maintainer, code=status, message=message
    )


def plain(value):
    """The `finalize` of the templates: show hidden characters as `\\u{...}` text.

    Autoescape then escapes the result.
    """
    if value is None:
        return ""
    if isinstance(value, Markup):
        return value
    text = str(value)
    # No character of `HIDDEN` is printable.
    if text.isprintable():
        return text
    return "".join(
        f"\\u{{{ord(c):04x}}}" if c not in "\n\t" and unicodedata.category(c) in HIDDEN else c
        for c in text
    )


def code(value) -> Markup:
    """Model text with each part in `backticks` as `<code>`. All else of it is escaped text."""
    return Markup(re.sub(r"`([^`]+)`", r"<code>\1</code>", str(escape(plain(value)))))


def prose(value) -> Markup:
    """The text of a finding as HTML: its `posting.blocks`, each line as in `code`."""
    out = []
    for kind, lines, _ in posting.blocks(str(value)):
        if kind == "code":
            out.append(Markup('<pre class="code">{}</pre>').format(plain("\n".join(lines))))
        elif kind == "list":
            items = Markup("").join(Markup("<li>{}</li>").format(code(x)) for x in lines)
            out.append(Markup("<ul>{}</ul>").format(items))
        else:
            out.append(Markup("<p>{}</p>").format(Markup("<br>").join(map(code, lines))))
    return Markup("").join(out)


def as_json(value, **options) -> str:
    """JSON text or a value as JSON, with the `json.dumps` options. Text that is not JSON stays as
    it is.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, ensure_ascii=False, **options)


def fields(value) -> str:
    """JSON text, or a dict or list, as plain text: an object as a `key: value` line for each key,
    a whole number with no `.0`, a `weight` with 2 decimals, text with no quotes. Text that is not
    JSON stays as it is.
    """
    if not isinstance(value, dict | list):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return value

    def one(v) -> str:
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return v if isinstance(v, str) else as_json(v, separators=(", ", ": "))

    if isinstance(value, dict):
        weight = value.get("weight")
        if weight is not None:
            value = value | {"weight": short(weight)}
        return "\n".join(f"{k}: {one(v)}" for k, v in value.items())
    return one(value)


def duration(value) -> str:
    """Seconds as `12.3 s`, `4 min 12 s` or `1 h 3 min`; nothing for None."""
    if value is None:
        return ""
    value = round(value, 1)
    if value < 60:
        return f"{value:.1f} s"
    minutes, rest = divmod(round(value), 60)
    if minutes < 60:
        return f"{minutes} min {rest} s"
    return f"{minutes // 60} h {minutes % 60} min"


def days(value) -> str:
    """Days as `less than 1 min`, `4 min` under 1 hour, `5 h` under 2 days, else as `3 days`;
    nothing for None. The value is rounded to the unit before the unit is chosen.
    """
    if value is None:
        return ""
    minutes, hours = round(value * 1440), round(value * 24)
    if minutes < 1:
        return "less than 1 min"
    if minutes < 60:
        return f"{minutes} min"
    if hours < 48:
        return f"{hours} h"
    return f"{round(value)} days"


def age(value) -> str:
    """The `days` from a time of the form of `store.ts` to now, at least 0; nothing for None."""
    if value is None:
        return ""
    return days(max(0, (store.now() - store.parse(value)).total_seconds() / 86400))


def until(value) -> str:
    """The `days` from now to a time of the form of `store.ts`, as `in 5 min`, or `now`."""
    left = (store.parse(value) - store.now()).total_seconds() / 86400
    return f"in {days(left)}" if left > 0 else "now"


def number(value) -> str:
    return f"{value:.4g}" if isinstance(value, int | float) else ""


def short(value: float) -> str:
    """A weight or a factor with 2 decimals."""
    return f"{value:.2f}"


@jinja2.pass_context
def when(context, value, zone: str | None = None, short: bool = False):
    """A time, or a text of the form of `store.ts`, as `YYYY-MM-DD HH:MM` and the zone abbreviation.
    Other text stays as it is.

    With `zone`, the result is plain text in that zone; `short` gives the weekday instead of the
    date, and no zone: Firefox takes a page with many "EST" for French. With no `zone`, it is a
    `<time>` element whose text is in the time zone of the page, and `app.js` shows it in the time
    zone of the browser.
    """
    if not isinstance(value, datetime):
        try:
            value = store.parse(value)
        except (TypeError, ValueError):
            return "" if value is None else str(value)
    local = value.astimezone(zoneinfo.ZoneInfo(zone or context["zone"]))
    text = local.strftime("%a %H:%M" if short else "%Y-%m-%d %H:%M %Z")
    if zone:
        return text
    # `format` escapes each part: a time in a fixed format and a zone abbreviation.
    return Markup('<time datetime="{}">{}</time>').format(store.ts(value), text)


@jinja2.pass_context
def clock(context, at: float) -> Markup:
    """A `<time>` element with the time of day of a `time.time`, in the time zone of the page.
    `app.js` shows it in the time zone of the browser."""
    value = datetime.fromtimestamp(at, UTC)
    text = value.astimezone(zoneinfo.ZoneInfo(context["zone"])).strftime("%H:%M:%S")
    return Markup('<time class="clock" datetime="{}">{}</time>').format(store.ts(value), text)


def static(name: str) -> str:
    """The URL of a file of `static/`, with its version: another file has another URL."""
    return f"/static/{name}?v={(HERE / 'static' / name).stat().st_mtime_ns:x}"


def templates(cfg: Config) -> jinja2.Environment:
    """The template environment. Autoescape is on for every template."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(HERE / "templates"),
        autoescape=True,
        finalize=plain,
    )
    env.filters["pretty"] = lambda value: as_json(value, indent=2)
    env.filters["compact"] = lambda value: as_json(value, separators=(", ", ": "))
    env.filters["code"] = code
    env.filters["prose"] = prose
    env.filters["fields"] = fields
    env.filters["num"] = number
    env.filters["short"] = short
    env.filters["when"] = when
    env.filters["clock"] = clock
    env.globals["github_url"] = views.github_url
    env.globals["tiles"] = views.tiles
    env.globals["audit_columns"] = views.audit_columns
    env.filters["short_repos"] = functools.partial(views.short_repos, cfg)
    env.filters["duration"] = duration
    env.filters["span"] = store.span
    env.filters["days"] = days
    env.filters["age"] = age
    env.filters["until"] = until
    env.globals["comment_text"] = functools.partial(
        posting.markdown, repos=[r.slug for r in cfg.repos]
    )
    env.globals["label_key"] = config.label_key
    env.globals["plural"] = views.plural
    env.globals["queue_text"] = views.queue_text
    env.globals["no_review"] = views.no_review
    env.globals["TABS"] = TABS
    env.globals["static"] = static
    links = env.get_template("links.html.jinja").module
    for name in LINKS:
        # `typed`, as an escaped text and a plain text can be equal.
        env.globals[name] = functools.lru_cache(maxsize=4096, typed=True)(getattr(links, name))
    return env


def client_key(host: str) -> str:
    """The rate-limit key of a client address: the address, or its /64 prefix for IPv6."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if address.version == 6 and address.ipv4_mapped is None:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return host


async def read_bytes(request: Request, limit: int) -> bytes | None:
    """The body, or None if it has more than `limit` bytes."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


async def read_body(request: Request) -> dict[str, str] | None:
    """The JSON object of the body, or None if it is not an object of text values.

    The `application/json` type also needs a CORS preflight, so no other site can send it.
    """
    kind = request.headers.get("content-type", "").split(";")[0].strip()
    if kind != "application/json":
        return None
    body = await read_bytes(request, MAX_BODY_BYTES)
    if body is None:
        return None
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        return None
    return data


def identify(request: Request) -> tuple[str | None, str | None]:
    """The login and the maintainer login of `request`, both None in the public view.

    A maintainer has the account ID of a `[[reviewer]]`: another user can take an old login.
    """
    state = request.app.state
    if state.dev_login:
        request.session.setdefault("csrf", secrets.token_urlsafe(32))
        login = maintainer = state.dev_login
    else:
        login, user_id = auth.session_user(request.session, state.cfg.web.session_hours)
        maintainer = next((r.login for r in state.cfg.reviewers if r.id == user_id), None)
    if request.session.get("public"):
        return None, None
    return login, maintainer


def identify_token(state, header: str) -> str | None:
    """The maintainer login of the API token in an `Authorization` header, or None."""
    with contextlib.closing(store.connect(state.db_path)) as db:
        user_id = auth.api_user(db, header)
    return next((r.login for r in state.cfg.reviewers if r.id == user_id), None)


def guard(handler, who: str):
    """The endpoint of a route: rate limits, the access `who`, the CSRF check, the database.

    A user that is not a maintainer gets 404 for a maintainer route, and a visitor for a `USER` or
    `USER_READ` route. `USER_LIMITS` holds the other users on a `USER` route. An `API` route with an
    `Authorization` header takes the user from it only: a token that is not valid gets 401. Such a
    request needs no CSRF token, as a browser never adds this header by itself.
    """

    async def endpoint(request: Request) -> Response:
        state = request.app.state
        # uvicorn takes the client from `X-Forwarded-For` only if the peer is 127.0.0.1 (see
        # `service.serve`), so a reverse proxy on the host must set that header.
        ip = client_key(request.client.host) if request.client else "unknown"
        header = request.headers.get("authorization")
        by_token = header is not None and request.url.path.startswith(API)
        if by_token:
            login = maintainer = await run_in_threadpool(identify_token, state, header)
        else:
            login, maintainer = identify(request)
        if request.url.path in OAUTH_PATHS:
            allowed = state.login_limit.hit(ip)
        else:
            allowed = maintainer is not None or state.public_limit.hit(ip)
        if not allowed:
            return error(request, 429, "Too many requests.", login, maintainer)
        if by_token and maintainer is None:
            return error(request, 401, "The token is not valid.")
        if (who == MAINTAINER and maintainer is None) or (
            who in (USER, USER_READ) and login is None
        ):
            return error(request, 404, "Not found.", login, maintainer)
        if who == USER and maintainer is None:
            account = str(request.session["id"])
            if not all(limit.hit(account) for limit in state.user_limits):
                return error(request, 429, "Too many requests.", login, maintainer)
        if any(isinstance(v, int) and v > MAX_ID for v in request.path_params.values()):
            return error(request, 404, "Not found.", login, maintainer)
        body = {}
        if request.method == "POST":
            token = request.headers.get("x-csrf-token")
            may = by_token or auth.csrf_ok(request.session, token)
            body = await read_body(request) if may else None
            if body is None:
                text = "Load the page again."
                if by_token:
                    text = BAD_REQUEST
                return JSONResponse({"errors": {"request": text}}, 403)

        def call() -> Response:
            with contextlib.closing(store.connect(state.db_path)) as db:
                changes = store.changes(db) if maintainer and request.method == "GET" else ""
                return handler(Page(request, db, state.cfg, login, maintainer, body, changes))

        response = await run_in_threadpool(call)
        response.headers["Cache-Control"] = "no-store"
        return response

    return endpoint


def index(page: Page) -> Response:
    settings = assigner.settings(page.db)
    now = store.now()
    prs, others, left = views.index(page.db, page.cfg, settings, now)
    colors = views.label_colors(page.db)
    for v in prs:
        found = colors.get(v["repo"], {})
        v["chips"] = tuple((x, found.get(config.label_key(x))) for x in v["labels"])
    for v in prs + others:
        v["qualifiers"] = views.qualifiers(v)
    reasons, requests = {}, {}
    if page.maintainer:
        requests = store.requests(page.db)
        reasons = views.not_classified(page.db, page.cfg, left, settings, now)
    return page.render(
        "index.html.jinja",
        prs=prs,
        categories=views.categories(prs, views.shares(settings)),
        others=others,
        reasons=reasons,
        requests=requests,
        fresh=views.freshness(page.db, page.cfg, now),
    )


def pr_row(page: Page) -> sqlite3.Row | None:
    """The `pr` row of the path, or None if there is none in a repository of the config."""
    p = page.request.path_params
    row = views.find_pr(page.db, f"{p['owner']}/{p['name']}", p["number"])
    return row if row and row["repo"] in {r.slug for r in page.cfg.repos} else None


def with_input(page: Page, run: sqlite3.Row) -> dict:
    """A `store.classification` with the input of the run, which has the patches."""
    text = page.db.execute("SELECT input FROM run WHERE id = ?", (run["id"],)).fetchone()
    return dict(run) | dict(text)


def pr_views(page: Page, row, run, now: datetime) -> tuple[dict, dict | None]:
    """The public view of a PR, and the private one for a maintainer. `run` is its
    classification."""
    if run is not None:
        # The diff of a suggestion comes from the patches that the run read.
        run = with_input(page, run)
    settings = assigner.settings(page.db)
    entry = views.weigh(page.db, page.cfg, row, run, settings, now)
    held = assigner.open_assignments(page.db, row["repo"], row["number"])
    review = views.review(page.cfg, row, held, settings, now)
    place = run_queue.places(page.db, page.cfg, now).get((row["repo"], row["number"]))
    public = views.public_pr(row, run, entry, page.cfg, review, place=place)
    private = None
    if page.maintainer:
        private = views.pr_private(page.db, page.cfg, row, run, entry, now)
    for view in (public, private or {}):
        if review := view.get("review"):
            for finding, post in zip(review["findings"], posting.posts(page.db, run), strict=True):
                finding["comment_url"] = post and post["status"] == "posted" and post["url"] or None
    return public, private


def pr_data(page: Page) -> dict | None:
    """The data of a PR for its page and the API, or None if there is no such PR.

    `posts` has the `posting.posts` for a user who can post findings, and `left` the indexes of the
    findings that this user can post.
    """
    if (row := pr_row(page)) is None:
        return None
    now = store.now()
    run = store.classification(page.db, row["repo"], row["number"])
    public, private = pr_views(page, row, run, now)
    if text := public.get("text"):
        text["related"] = views.linked(page.db, page.cfg, text["related"])
    colors = views.label_colors(page.db).get(row["repo"], {})
    posts, left = [], []
    if posting.is_public(run) and posting.can_post(row, page.user_id, page.maintainer is not None):
        posts = posting.posts(page.db, run)
        if page.request.app.state.can_write and not posting.obstacle(row, run, run["id"]):
            left = [n for n, p in enumerate(posts) if p is None or p["status"] == "failed"]
    fresh = next(f for f in views.freshness(page.db, page.cfg, now) if f["repo"] == row["repo"])
    return {
        "row": row,
        "run": run,
        "pr": public,
        "private": private,
        "posts": posts,
        "left": left,
        "fresh": fresh,
        "colors": colors,
    }


def pr(page: Page) -> Response:
    if (data := pr_data(page)) is None:
        return page.error(404, "Not found.")
    settings, reviewers = assigner.settings(page.db), assigner.reviewers(page.db, page.cfg)
    return page.render("pr.html.jinja", settings=settings, reviewers=reviewers, **data)


def post_findings(preview: bool) -> Callable[[Page], Response]:
    """Queue a post of the findings of the body: `run`, the indexes `findings` and, for each text
    that a maintainer changed, `text-<index>`. A `preview` writes nothing, and answers with the text
    of the review as Markdown and as HTML."""

    def handler(page: Page) -> Response:
        row, body = pr_row(page), page.body
        maintainer = page.maintainer is not None
        if row is None or not posting.can_post(row, page.user_id, maintainer):
            return page.error(404, "Not found.")
        run, chosen = body.get("run", ""), body.get("findings", "")
        if not NUMBERS.fullmatch(run) or not NUMBERS.fullmatch(chosen):
            return answer({"findings": "Select a finding."})
        run_id, texts = int(run.split()[0]), {int(n): body.get(f"text-{n}") for n in chosen.split()}
        user = page.maintainer or page.login
        who = {"user_id": page.user_id, "maintainer": maintainer}
        who["repos"] = [r.slug for r in page.cfg.repos]
        try:
            if not preview:
                posting.queue(page.db, row, run_id, texts, user, store.now(), **who)
                return answer({})
            found, texts = posting.check(page.db, row, run_id, texts, **who)
        except ValueError as e:
            return answer({"findings": str(e)})
        # The push reads the diff again, so it can put a finding of a cut file on its lines.
        files, findings = (
            views.input_patches(with_input(page, found)),
            json.loads(found["output"])["findings"],
        )
        inline = [
            n for n in texts if patch.comment_lines(files.get(findings[n]["path"], ""), findings[n])
        ]
        text, _ = views.review_body(page.db, page.cfg, row, found, texts, inline, user)
        return answer({}, text=text, html=markdown.html(text))

    return handler


def run(page: Page) -> Response:
    view = views.run_page if page.maintainer else views.public_run
    data = view(page.db, page.cfg, page.request.path_params["id"])
    if data is None:
        return page.error(404, "Not found.")
    colors = views.label_colors(page.db).get(data["run"]["repo"], {})
    return page.render("run.html.jinja", colors=colors, **data)


def queue_data(page: Page) -> dict | None:
    """The queue of the reviewer of the path, or of the logged-in maintainer, for its page and the
    API. None if there is no such reviewer."""
    login = page.request.path_params.get("login", page.maintainer)
    try:
        me = assigner.reviewer(page.db, page.cfg, login)
    except ValueError:
        return None
    hour, now = int(assigner.settings(page.db)["dispatch_hour"]), store.now()
    return {
        "me": views.board(page.db, page.cfg, me, now, hour),
        "fresh": views.freshness(page.db, page.cfg, now),
    }


def queue(page: Page) -> Response:
    if (data := queue_data(page)) is None:
        return page.error(404, "Not found.")
    reviewers = assigner.reviewers(page.db, page.cfg)
    return page.render("queue.html.jinja", reviewers=reviewers, **data)


def author_login(page: Page) -> str:
    """The author of the path, or the user."""
    return page.request.path_params.get("login", page.login)


def own_account(page: Page) -> int | None:
    """The `views.account` of `author_login` for the user."""
    login = author_login(page)
    who = (page.login, page.user_id, page.maintainer is not None)
    return views.account(page.db, login, *who)


def contributor_data(page: Page) -> dict | None:
    """The data of `author_login` for its page, `/me` and the API, or None if there is none.

    `choice` is the key of `CHOICES`, or None for a user who cannot change it, and `default` is
    whether the choice "default" posts. `automatic` is whether the bot posts, for all users.
    """
    author = views.contributor(
        page.db,
        page.cfg,
        author_login(page),
        assigner.settings(page.db),
        store.now(),
        page.login,
        page.user_id,
        maintainer=page.maintainer is not None,
    )
    if author is None:
        return None
    own = account = own_account(page)
    if own is None:
        account = views.account(page.db, author["login"], None, None, maintainer=True)
    on = None if account is None else posting.choice(page.db, account)
    choice = None
    if own is not None:
        choice = next(name for name, value in CHOICES.items() if value is on)
    default = assigner.settings(page.db)["auto_reviews"] == 1
    automatic = author["author_class"] != "bot" and account is not None
    automatic = automatic and (default if on is None else on)
    repos = {r["repo"] for r in author["repos"]}
    fresh = [f for f in views.freshness(page.db, page.cfg, store.now()) if f["repo"] in repos]
    return {
        "author": author,
        "fresh": fresh,
        "choice": choice,
        "default": default,
        "automatic": automatic,
    }


def contributor(page: Page) -> Response:
    if (data := contributor_data(page)) is None:
        return page.error(404, "Not found.")
    return page.render("contributor.html.jinja", **data)


def author_choice(page: Page) -> Response:
    """Store the choice `auto_reviews` of the body for the author of the path."""
    login = page.request.path_params["login"]
    if (account := own_account(page)) is None:
        return page.error(404, "Not found.")
    if (value := page.body.get("auto_reviews")) not in CHOICES:
        return answer({"auto_reviews": "Select one of the choices."})
    user = page.maintainer or page.login
    posting.set_choice(page.db, account, login, CHOICES[value], user, own=page.maintainer is None)
    return answer({})


def order(reset: bool):
    """Handle a save of the order of the body, or a reset, for the PRs of the author of the path."""

    def handler(page: Page) -> Response:
        p, text = page.request.path_params, page.body.get("order", "")
        repo = f"{p['owner']}/{p['name']}"
        if repo not in {r.slug for r in page.cfg.repos}:
            return page.error(404, "Not found.")
        if not reset and not NUMBERS.fullmatch(text):
            return answer({"order": "The order must be the numbers of the PRs"})
        try:
            assigner.set_order(
                page.db,
                repo,
                p["login"],
                None if reset else [int(x) for x in text.split()],
                page.maintainer or page.login,
                store.now(),
                user_id=page.user_id,
                maintainer=page.maintainer is not None,
            )
        except PermissionError:
            return page.error(404, "Not found.")
        except ValueError as e:
            return answer({"order": str(e)})
        return answer({})

    return handler


def return_pr(page: Page) -> Response:
    """End the assignment of the path."""
    try:
        assigner.return_pr(
            page.db, page.cfg, page.request.path_params["id"], page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def block(page: Page) -> Response:
    """End the assignment of the path, and block its reviewer from the PR."""
    try:
        assigner.block(
            page.db, page.cfg, page.request.path_params["id"], page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def keep(page: Page) -> Response:
    """Keep the assignment of the path, whose PR someone else reviewed."""
    try:
        assigner.keep(page.db, page.request.path_params["id"], page.maintainer, store.now())
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def leave(page: Page) -> Response:
    """End the assignment of the path, whose PR another reviewer has too."""
    try:
        assigner.leave(
            page.db, page.cfg, page.request.path_params["id"], page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def unblock(page: Page) -> Response:
    """End the block of the reviewer of the path from the PR of the path."""
    p = page.request.path_params
    try:
        assigner.unblock(
            page.db,
            f"{p['owner']}/{p['name']}",
            p["number"],
            p["login"],
            page.maintainer,
            store.now(),
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def move(page: Page) -> Response:
    """Move an assignment to the reviewer of the body."""
    to = page.body.get("reviewer", "")
    try:
        assigner.move(
            page.db, page.cfg, page.request.path_params["id"], to, page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({})


def assign(page: Page) -> Response:
    """Assign the PR to the reviewer of the body. The answer has the id of the assignment."""
    p = page.request.path_params
    repo, to = f"{p['owner']}/{p['name']}", page.body.get("reviewer", "")
    try:
        new_id = assigner.assign(
            page.db, page.cfg, repo, p["number"], to, page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"assignment": str(e)})
    return answer({}, assignment=new_id)


def request_run(page: Page) -> Response:
    """Ask the daemon for a `manual` run of the PR."""
    p = page.request.path_params
    repo = f"{p['owner']}/{p['name']}"
    try:
        assigner.request_run(page.db, page.cfg, repo, p["number"], page.maintainer, store.now())
    except ValueError as e:
        return answer({"run": str(e)})
    return answer({})


def dispatch_button(kind: str):
    """The handler of a dispatch button: a dispatch of `kind` for the logged-in maintainer only. The
    answer has the id of the dispatch and its picks.
    """

    def handler(page: Page) -> Response:
        return _dispatch(page, page.maintainer, kind)

    return handler


def fill_for(page: Page) -> Response:
    """A `fill` dispatch for the reviewer of the path, by the logged-in maintainer. A paused
    reviewer gets none.
    """
    try:
        login = assigner.reviewer(page.db, page.cfg, page.request.path_params["login"])
    except ValueError as e:
        return answer({"dispatch": str(e)})
    if login["paused"]:
        return answer({"dispatch": f"{login['login']} is paused"})
    return _dispatch(page, login["login"], "fill")


def fill_all(page: Page) -> Response:
    """The assigner sync, then a `fill` dispatch for each reviewer that is not paused, in the
    `dispatch_order`. The answer has each dispatch with its reviewer and picks.
    """
    assigner.sync(page.db, page.cfg, store.now())
    logins = [r["login"] for r in assigner.dispatch_order(page.db, page.cfg) if not r["paused"]]
    out = []
    for login in logins:
        dispatch_id = assigner.dispatch(
            page.db, page.cfg, login, "fill", page.maintainer, store.now()
        )
        picks = views.picks(page.db, page.cfg, dispatch_id)
        out.append({"dispatch": dispatch_id, "reviewer": login, "picks": picks})
    return answer({}, dispatches=out)


def reviewers_post(page: Page) -> Response:
    """Save the fields of the body, which maps `login.field` to a value. A field that is not valid
    does not stop the others.
    """
    errors = {}
    for key, value in page.body.items():
        login, _, field = key.rpartition(".")
        if field not in REVIEWER_FIELDS:
            errors[key] = f"{field} is not a field"
        elif found := views.field_errors(save_reviewer(page, login, {field: value})):
            [errors[key]] = found.values()
    return answer(errors)


# The fields of a reviewer that each maintainer can change.
SWITCHES = ("paused", "apply_to_github", "inherit_assignments")
REVIEWER_FIELDS = ("queue_limit", "timezone", "schedule", *SWITCHES)


def save_reviewer(page: Page, login: str, body: dict[str, str]) -> dict[str, str]:
    """Change the fields of a reviewer to the texts of `body`, or none if one is not valid. Return
    the error of each field.
    """
    body, errors = dict(body), {}
    if "queue_limit" in body and not NUMBER.fullmatch(body["queue_limit"]):
        errors["queue_limit"] = NOT_NUMBER
    elif "queue_limit" in body:
        try:
            body["queue_limit"] = assigner.check_setting("queue_limit", body["queue_limit"])
        except ValueError as e:
            errors["queue_limit"] = str(e)
    if "timezone" in body and body["timezone"] not in zoneinfo.available_timezones():
        errors["timezone"] = f"{body['timezone']} is not an IANA time zone"
    switches = [key for key in SWITCHES if key in body]
    errors |= {key: f"{key} must be 0 or 1" for key in switches if body[key] not in ("0", "1")}
    if body.get("theme", "system") not in assigner.THEMES:
        errors["theme"] = "theme must be system, light or dark"
    if body.get("schedule", "daily") not in assigner.SCHEDULES:
        errors["schedule"] = f"schedule must be one of {', '.join(assigner.SCHEDULES)}"
    if errors:
        return errors
    body |= {key: body[key] == "1" for key in switches}
    try:
        assigner.set_reviewer(page.db, page.cfg, login, actor=page.maintainer, **body)
    except ValueError as e:
        errors["form"] = str(e)
    if "inherit_assignments" in body:
        assigner.sync(page.db, page.cfg, store.now())
    return errors


def refresh(page: Page) -> Response:
    """Ask the refresh loop to read the PR facts, and wait until it has."""
    asked = store.insert(page.db, "refresh_request", {"ok": None})
    end = time.monotonic() + REFRESH_SECONDS
    query = "SELECT ok FROM refresh_request WHERE id = ?"
    try:
        while (ok := page.db.execute(query, (asked,)).fetchone()[0]) is None:
            if time.monotonic() >= end:
                text = f"No answer from the worker in {REFRESH_SECONDS} s"
                return answer({"refresh": text})
            if page.request.app.state.stop.wait(0.1):
                return answer({"refresh": "The service stops"})
    finally:
        with store.write(page.db):
            page.db.execute("DELETE FROM refresh_request WHERE id = ?", (asked,))
    return answer({} if ok else {"refresh": "The refresh failed"})


def _dispatch(page: Page, login: str, kind: str) -> Response:
    """The assigner sync, then a dispatch of `kind` for `login`. The answer has its id and picks."""
    assigner.sync(page.db, page.cfg, store.now())
    try:
        dispatch_id = assigner.dispatch(
            page.db, page.cfg, login, kind, page.maintainer, store.now()
        )
    except ValueError as e:
        return answer({"dispatch": str(e)})
    return answer({}, dispatch=dispatch_id, picks=views.picks(page.db, page.cfg, dispatch_id))


def queues(page: Page) -> Response:
    if not page.maintainer:
        now = store.now()
        reviewers, waiting = views.public_boards(page.db, page.cfg, now)
        return page.render(
            "queues.html.jinja",
            reviewers=reviewers,
            waiting=waiting,
            fresh=views.freshness(page.db, page.cfg, now),
        )
    return page.render(
        "queues.html.jinja",
        reviewers=views.boards(page.db, page.cfg, store.now()),
        waiting=views.final_approvals(page.db, page.cfg, store.now()),
        can_take=page.cfg.reviewer(page.maintainer).write,
    )


def reviewers(page: Page) -> Response:
    return page.render(
        "reviewers.html.jinja",
        reviewers=assigner.reviewers(page.db, page.cfg),
        limit=assigner.limit("queue_limit"),
        timezones=views.timezones(),
        schedules=views.SCHEDULE_NAMES,
        can_write=page.request.app.state.can_write,
    )


def status(page: Page) -> Response:
    now = store.now()
    boards = views.boards(page.db, page.cfg, now)
    system = views.system(page.db, page.cfg, now)
    daemon = views.daemon_status(page.db, now)
    return page.render(
        "status.html.jinja",
        system=system,
        jobs=views.daemon_jobs(page.db, page.cfg, daemon, system, boards, now),
        backlog=views.prompt_backlog(page.db, system, now),
        storage=views.storage(page.db, page.cfg),
        mac_docs=views.mac_docs(page.cfg, store.now()),
    )


def pause_prompt(on: bool):
    """The handler that pauses the `prompt` runs, or lets them go on."""

    def handler(page: Page) -> Response:
        assigner.set_settings(page.db, {"prompt_paused": int(on)}, page.maintainer)
        return answer({})

    return handler


def healthz(page: Page) -> Response:
    """The state of the service for a monitor, with no details."""
    ok = views.healthy(page.db, page.cfg, store.now())
    return PlainTextResponse("ok" if ok else "not healthy", 200 if ok else 503)


def changes(page: Page) -> Response:
    """Events that each have `store.changes`: one at the start, then one after each change."""
    return StreamingResponse(_changes(page.request.app.state), media_type="text/event-stream")


async def _changes(state):
    # On the event loop: each read is short, and a reader never waits in WAL mode.
    with contextlib.closing(store.connect(state.db_path)) as db:
        start = alive = time.monotonic()
        commits = sent = None
        while True:
            # Another value after each commit of another connection.
            if (seen := db.execute("PRAGMA data_version").fetchone()[0]) != commits:
                commits = seen
                if (found := store.changes(db)) != sent:
                    sent, alive = found, time.monotonic()
                    yield f"data: {found}\n\n"
            if time.monotonic() - alive >= CHANGES_PING:
                alive = time.monotonic()
                yield ":\n\n"
            if state.stop.is_set() or time.monotonic() - start >= CHANGES_END:
                return
            await asyncio.sleep(CHANGES_SECONDS)


async def webhook(request: Request) -> Response:
    """Take a webhook of the GitHub App: ask the refresh loop to read the PR that it names.

    Only the signature gives access. Of the payload, only the repository, and the number, the state
    and the time of the PR count.
    """
    state = request.app.state
    signature = request.headers.get("x-hub-signature-256", "")
    refused = PlainTextResponse("The signature is not valid.", 401)
    if not state.webhook_secret or not signature:
        return refused
    try:
        # Everyone can send a body, so only a few are in memory at a time.
        async with state.webhook_reads, asyncio.timeout(WEBHOOK_SECONDS):
            body = await read_bytes(request, MAX_WEBHOOK_BYTES)
    except (ClientDisconnect, TimeoutError):
        return PlainTextResponse("The payload is not complete.", 400)
    if body is None:
        return PlainTextResponse("The payload is too large.", 413)
    if not signed(state.webhook_secret, body, signature):
        return refused
    try:
        payload = json.loads(body)
        if request.headers.get("x-github-event") in WEBHOOK_EVENTS:
            pr = payload["pull_request"]
            event = (
                payload["repository"]["full_name"],
                int(pr["number"]),
                store.ts(store.parse(pr["updated_at"])),
            )
            await run_in_threadpool(keep_event, state, *event, pr["state"] == "open")
    except (KeyError, TypeError, ValueError, RecursionError):
        return PlainTextResponse("The payload has another form.", 400)
    return Response(status_code=204)


def signed(secret: str, body: bytes, signature: str) -> bool:
    """Whether `signature` is the `X-Hub-Signature-256` of `body`."""
    good = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(good.encode(), signature.encode())


def keep_event(state, repo: str, number: int, updated_at: str, is_open: bool) -> None:
    """Store a `pr_event`, but not of a repository out of the config or of a closed PR that has no
    `pr` row."""
    if repo not in {r.slug for r in state.cfg.repos}:
        return
    with contextlib.closing(store.connect(state.db_path)) as db:
        if is_open or views.find_pr(db, repo, number):
            store.add_pr_event(db, repo, number, updated_at)


def activity_state(page: Page) -> Response:
    """The parts of a page that show the activity, with the log lines after the id `after`."""
    lines = activity.stored_lines(page.db, after_id(page))
    return page.render("activity.html.jinja", lines=lines)


def after_id(page: Page) -> int:
    """The id `?after=` of a log line, or 0."""
    after = page.request.query_params.get("after", "")
    return int(after) if after.isdecimal() and len(after) < 19 else 0


def log_page(page: Page) -> Response:
    return page.render("log.html.jinja", keep=activity.LINES)


def me(page: Page) -> Response:
    return page.render(
        "me.html.jinja",
        me=assigner.reviewer(page.db, page.cfg, page.maintainer),
        limit=assigner.limit("queue_limit"),
        timezones=views.timezones(),
        themes=assigner.THEMES,
        schedules=views.SCHEDULE_NAMES,
        can_write=page.request.app.state.can_write,
        api_token=auth.has_api_token(page.db, page.cfg.reviewer(page.maintainer)),
        **contributor_data(page),
    )


def me_token(page: Page) -> Response:
    """Make an API token. Only this answer has it."""
    return answer({}, token=auth.new_api_token(page.db, page.cfg.reviewer(page.maintainer)))


def me_token_delete(page: Page) -> Response:
    auth.delete_api_token(page.db, page.cfg.reviewer(page.maintainer))
    return answer({})


def me_post(page: Page) -> Response:
    """Save the fields of the body, or none if one is not valid. A field that is not in the body
    keeps its value.
    """
    unknown = page.body.keys() - {*REVIEWER_FIELDS, "theme"}
    errors = {key: f"{key} is not a field" for key in unknown}
    return answer(errors or save_reviewer(page, page.maintainer, page.body))


def settings(page: Page) -> Response:
    current = assigner.settings(page.db)
    groups = views.settings_form(current)
    return page.render(
        "settings.html.jinja",
        groups=groups,
        writes=views.write_settings(current),
        settings=current,
        shares=views.shares(current),
        can_write=page.request.app.state.can_write,
    )


def settings_post(page: Page) -> Response:
    """Save each setting of the body, or none if one is not valid. The answer names the settings
    that changed.
    """
    current = assigner.settings(page.db)
    errors = {}
    for key, value in page.body.items():
        if key not in current:
            errors[key] = f"unknown setting {key}"
        elif key in config.WRITE_SETTINGS:
            errors[key] = f"{key} has its own page"
        elif not NUMBER.fullmatch(value):
            errors[key] = NOT_NUMBER
        else:
            try:
                assigner.check_setting(key, value)
            except ValueError as e:
                errors[key] = str(e)
    changed = []
    if not errors:
        try:
            changed = assigner.set_settings(page.db, page.body, page.maintainer)
        except ValueError as e:
            errors["form"] = str(e)
    return answer(errors, changed=changed)


def searched_id(page: Page) -> int | None:
    """The id in the search `?q=`. A table shows its row even if it is an old one."""
    found = SEARCHED_ID.search(page.request.query_params.get("q", ""))
    return int(found[1]) if found else None


def write_setting(page: Page) -> Response:
    """The changes that a setting of the GitHub writes makes, and the form that turns it on."""
    key = page.request.path_params["key"]
    if key not in config.WRITE_SETTINGS:
        return page.error(404, "Not found.")
    return page.render(
        "write.html.jinja",
        key=key,
        name=views.LABELS[key],
        on=assigner.settings(page.db)[key] == 1,
        writes=views.write_changes(page.db, page.cfg, key),
        can_write=page.request.app.state.can_write,
    )


def write_on(page: Page) -> Response:
    """Turn on a setting of the GitHub writes, if the body names the changes as they are now
    (`version`), has the typed `text` of `views.write_changes`, and no repository is `unread`."""
    key = page.request.path_params["key"]
    if key not in config.WRITE_SETTINGS:
        return page.error(404, "Not found.")
    if not page.request.app.state.can_write:
        return answer({"write": "There is no GitHub App"})
    changes = views.write_changes(page.db, page.cfg, key)
    if changes["unread"]:
        return answer({"write": "Not turned on: the labels of a repository are not read yet"})
    if page.body.get("version") != changes["version"]:
        return answer({"write": "Not turned on: the list of changes is different now"})
    if page.body.get("text") != changes["text"]:
        return answer({"write": f"Not turned on: the text is not “{changes['text']}”"})
    return answer({}, changed=assigner.set_settings(page.db, {key: 1}, page.maintainer))


def write_off(page: Page) -> Response:
    key = page.request.path_params["key"]
    if key not in config.WRITE_SETTINGS:
        return page.error(404, "Not found.")
    return answer({}, changed=assigner.set_settings(page.db, {key: 0}, page.maintainer))


def runs(page: Page) -> Response:
    now = store.now()
    return page.render(
        "runs.html.jinja",
        runs=views.runs(page.db, searched_id(page)),
        waiting=views.waiting_runs(page.db, page.cfg, now),
        backlog=views.prompt_backlog(page.db, views.system(page.db, page.cfg, now), now),
    )


def audit(page: Page) -> Response:
    return page.render("audit.html.jinja", rows=views.audit(page.db, searched_id(page)))


def dispatches(page: Page) -> Response:
    found = views.dispatches(page.db, searched_id(page))
    return page.render("dispatches.html.jinja", dispatches=found)


def dispatch(page: Page) -> Response:
    data = views.dispatch_page(page.db, page.request.path_params["id"])
    if data is None:
        return page.error(404, "Not found.")
    return page.render("dispatch.html.jinja", dispatch=data)


def security(page: Page) -> Response:
    return page.render("security.html.jinja", items=views.security(page.db, page.cfg))


def needs_look(page: Page) -> Response:
    items = assigner.needs_look(page.db, page.cfg, store.now())
    return page.render("needs_look.html.jinja", items=items)


def login(page: Page) -> Response:
    state = page.request.app.state
    # The page to show after the login.
    page.request.session.pop("next", None)
    after = page.request.query_params.get("next", "")
    if LOCAL_PATH.fullmatch(after) and not after.startswith(OAUTH_PATHS):
        page.request.session["next"] = after
    url = auth.start(page.request.session, state.client_id, redirect_uri(state.base_url))
    return RedirectResponse(url, status_code=303)


def callback(page: Page) -> Response:
    state = page.request.app.state
    after = page.request.session.pop("next", None)
    try:
        auth.finish(
            page.request.session,
            dict(page.request.query_params),
            state.client_id,
            state.client_secret,
            redirect_uri(state.base_url),
            state.http,
        )
    except auth.LoginError as e:
        return page.error(400, str(e))
    if after:
        return RedirectResponse(after, status_code=303)
    page.login, maintainer = identify(page.request)
    own = contributor_url(views.own_author(page.db, page.cfg, page.user_id))
    return RedirectResponse("/queue" if maintainer else own or "/", status_code=303)


def logout(page: Page) -> Response:
    page.request.session.clear()
    return answer({})


def public_view(on: bool):
    """Handle the start or the end of the public view of the session."""

    def handler(page: Page) -> Response:
        page.request.session["public"] = on
        return answer({})

    return handler


async def http_error(request: Request, exc: HTTPException) -> Response:
    """The error page of an unknown path or method."""
    message = "Not found." if exc.status_code == 404 else "The request is not valid."
    return error(request, exc.status_code, message, *identify(request))


def redirect_uri(base_url: str) -> str:
    return base_url.rstrip("/") + "/auth/callback"


# Each route with its access. `guard` enforces the access column. `/static` serves the CSS and
# the script to all. `api.TABLE` has the JSON twin of each page and of each write.
ROUTES = [
    ("GET", "/", index, ALL),
    ("GET", "/pr/{owner}/{name}/{number:int}", pr, ALL),
    ("POST", "/pr/{owner}/{name}/{number:int}/post", post_findings(preview=False), USER),
    (
        "POST",
        "/pr/{owner}/{name}/{number:int}/post/preview",
        post_findings(preview=True),
        USER_READ,
    ),
    ("GET", "/contributor/{login}", contributor, ALL),
    ("POST", "/contributor/{login}/reviews", author_choice, USER),
    ("POST", "/contributor/{login}/{owner}/{name}/order", order(reset=False), USER),
    ("POST", "/contributor/{login}/{owner}/{name}/reset", order(reset=True), USER),
    ("GET", "/runs", runs, MAINTAINER),
    ("GET", "/run/{id:int}", run, ALL),
    ("GET", "/queue", queue, MAINTAINER),
    ("POST", "/queue/one-more", dispatch_button("one_more"), MAINTAINER),
    ("POST", "/queue/fill", dispatch_button("fill"), MAINTAINER),
    ("GET", "/queue/{login}", queue, MAINTAINER),
    ("POST", "/assignment/{id:int}/return", return_pr, MAINTAINER),
    ("POST", "/assignment/{id:int}/block", block, MAINTAINER),
    ("POST", "/assignment/{id:int}/keep", keep, MAINTAINER),
    ("POST", "/assignment/{id:int}/leave", leave, MAINTAINER),
    ("POST", "/assignment/{id:int}/move", move, MAINTAINER),
    ("POST", "/pr/{owner}/{name}/{number:int}/assign", assign, MAINTAINER),
    ("POST", "/pr/{owner}/{name}/{number:int}/triage", request_run, MAINTAINER),
    ("POST", "/pr/{owner}/{name}/{number:int}/unblock/{login}", unblock, MAINTAINER),
    ("POST", "/refresh", refresh, MAINTAINER),
    ("GET", "/status", status, MAINTAINER),
    ("POST", "/status/pause", pause_prompt(on=True), MAINTAINER),
    ("POST", "/status/resume", pause_prompt(on=False), MAINTAINER),
    ("GET", "/activity", activity_state, MAINTAINER),
    ("GET", "/log", log_page, MAINTAINER),
    ("GET", "/queues", queues, ALL),
    ("POST", "/queues/fill-all", fill_all, MAINTAINER),
    ("POST", "/queues/{login}/fill", fill_for, MAINTAINER),
    ("GET", "/reviewers", reviewers, MAINTAINER),
    ("POST", "/reviewers", reviewers_post, MAINTAINER),
    ("GET", "/me", me, MAINTAINER),
    ("POST", "/me", me_post, MAINTAINER),
    ("POST", "/me/token", me_token, MAINTAINER),
    ("POST", "/me/token/delete", me_token_delete, MAINTAINER),
    ("GET", "/settings", settings, MAINTAINER),
    ("POST", "/settings", settings_post, MAINTAINER),
    ("GET", "/settings/{key}", write_setting, MAINTAINER),
    ("POST", "/settings/{key}", write_on, MAINTAINER),
    ("POST", "/settings/{key}/off", write_off, MAINTAINER),
    ("GET", "/audit", audit, MAINTAINER),
    ("GET", "/dispatches", dispatches, MAINTAINER),
    ("GET", "/dispatches/{id:int}", dispatch, MAINTAINER),
    ("GET", "/security", security, MAINTAINER),
    ("GET", "/needs-look", needs_look, MAINTAINER),
    ("GET", "/changes", changes, MAINTAINER),
    ("GET", "/healthz", healthz, ALL),
    ("GET", "/login", login, ALL),
    ("GET", "/auth/callback", callback, ALL),
    ("POST", "/logout", logout, ALL),
    ("POST", "/public-view/start", public_view(on=True), MAINTAINER),
    ("POST", "/public-view/stop", public_view(on=False), ALL),
]


class Headers:
    """ASGI wrapper that adds `HEADERS` to each response, also errors and static files.

    A page of another origin can read an `API` route, but the browser sends it no cookie: without a
    token it is a visitor. With dev login, a visitor is a maintainer, so there it needs a token.
    A browser keeps a file of `static` for a year, and a file with no version, such as an image of
    the CSS, for a day.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        file = scope["path"].startswith("/static/")
        api = scope["path"].startswith(API)
        if api and scope["method"] == "OPTIONS":
            return await Response(status_code=204, headers=PREFLIGHT)(scope, receive, send)
        names = {name for name, _ in scope["headers"]}
        cors = api and (not self.app.state.dev_login or b"authorization" in names)
        keep = IMMUTABLE if scope["query_string"].startswith(b"v=") else b"max-age=86400"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                cache = [(b"cache-control", keep)] if file and message["status"] < 400 else []
                added = HEADERS + cache + ([CORS] if cors else [])
                names = {name for name, _ in added}
                kept = [h for h in message.get("headers", []) if h[0].lower() not in names]
                message["headers"] = kept + added
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(
    cfg: Config,
    db_path: Path,
    *,
    env: Mapping[str, str],
    stop: threading.Event,
    can_write: bool,
    http=auth.http,
    dev_login: str | None = None,
) -> Headers:
    """The ASGI app. Raises `SystemExit` if a secret is missing.

    `TRIAGE_BASE_URL` and `TRIAGE_OAUTH_CLIENT_ID` replace `web.base_url` and
    `web.github_client_id` of the config. `http` sends the two OAuth requests; tests replace it.
    With `dev_login`, a login in `[[reviewer]]`, the app needs no secret and has no OAuth routes.
    `stop` ends the requests that wait. `can_write` tells the pages that there is a GitHub App.
    """
    if dev_login is not None:
        reviewer = cfg.reviewer(dev_login)
        if reviewer is None:
            raise SystemExit("--dev-login must be a login of [[reviewer]] in the config")
        dev_login = reviewer.login
        session_secret = secrets.token_urlsafe(32)
        client_secret = ""
    else:
        session_secret = env.get("TRIAGE_SESSION_SECRET", "")
        if len(session_secret) < 32:
            raise SystemExit("TRIAGE_SESSION_SECRET must have at least 32 characters")
        client_secret = env.get("TRIAGE_OAUTH_CLIENT_SECRET", "")
        if not client_secret:
            raise SystemExit("TRIAGE_OAUTH_CLIENT_SECRET is not set")
    webhook_secret = env.get("TRIAGE_WEBHOOK_SECRET", "")
    if webhook_secret and len(webhook_secret) < 32:
        raise SystemExit("TRIAGE_WEBHOOK_SECRET must have at least 32 characters")

    # `api` imports this module.
    from . import api

    routes = [
        Route(path, guard(h, who), methods=[method])
        for method, path, h, who in ROUTES + api.ROUTES
        if dev_login is None or path not in OAUTH_PATHS
    ]
    routes.append(Route("/webhook", webhook, methods=["POST"]))
    routes.append(Mount("/static", StaticFiles(directory=HERE / "static"), name="static"))
    base_url = env.get("TRIAGE_BASE_URL") or cfg.web.base_url
    session = Middleware(
        SessionMiddleware,
        secret_key=session_secret,
        max_age=cfg.web.session_hours * 3600,
        same_site="lax",
        # Browsers drop a `Secure` cookie over http, Safari also on loopback.
        https_only=dev_login is None and base_url.startswith("https://"),
    )
    app = Starlette(
        routes=routes, middleware=[session], exception_handlers={HTTPException: http_error}
    )
    # A redirect to the path with or without a slash takes its host from the `Host` header.
    app.router.redirect_slashes = False
    web = cfg.web
    app.state.cfg = cfg
    app.state.base_url = base_url
    app.state.client_id = env.get("TRIAGE_OAUTH_CLIENT_ID") or web.github_client_id
    app.state.db_path = db_path
    app.state.http = http
    app.state.stop = stop
    app.state.can_write = can_write
    app.state.client_secret = client_secret
    app.state.webhook_secret = webhook_secret
    app.state.webhook_reads = asyncio.Semaphore(WEBHOOK_READS)
    app.state.dev_login = dev_login
    app.state.templates = templates(cfg)
    app.state.login_limit = Window(web.login_per_ip_per_minute, 60)
    app.state.public_limit = Window(web.public_per_ip_per_minute, 60)
    app.state.user_limits = [Window(*limit) for limit in USER_LIMITS]
    return Headers(app)
