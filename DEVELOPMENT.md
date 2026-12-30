# Development

How to run, change and test agent-triage. The first part is for you, the owner.
[Working on the code](#working-on-the-code) is for coding agents, and [Reference](#reference) is for
both.

## Run it on your computer

You need `uv`, `git`, the `claude` CLI logged in, and `gh` logged in (or a
[token](#environment-variables)). Run each command in the root of the repository.

```sh
uv sync
uv run triage poll --max-runs 0                # read the PRs into var/triage.sqlite, no model run
uv run triage web --dev-login <your login>     # the pages only, on http://127.0.0.1:8000/
```

`web` makes no model run and uses no GitHub token: "Triage now" only stores the request, and
"Refresh" needs a `serve` or a `work` on the same database. `--dev-login` takes a login of
`[[reviewer]]` in `config/triage.toml` and turns authentication off. To open the pages from a phone,
add `--host 0.0.0.0`: then everyone on your network is that maintainer.

The whole service:

```sh
uv run triage docs                             # fetch the specs that changed into var/docs/
uv run triage serve --dev-login <your login>   # the pages and the loops: poll, dispatch, push
```

`serve` starts a model run for each open PR that has none for its current commit and is not a draft.
That takes hours and uses your Claude limits. The run limits are at `/settings`, "Model runs". To
make only some runs, use `uv run triage poll --max-runs 3`. Ctrl-C stops the service and its model
runs.

The page "Service" (`/status`) shows the state of the loops, and the limits of Claude and GitHub. Its
tabs are the daemon log, the runs, the dispatches, the audit log, the reviewers and the settings.

Without a [GitHub App](#github-app), the service writes nothing to GitHub. With one, it writes a
check run on each open PR while the setting `write_checks` is 1, as in the config. You can turn on
the other writes: the labels and their descriptions at `/settings`, "GitHub writes", where you
confirm the list of the changes, the findings at `/settings`, "AI reviews on GitHub", and the
assignees and review requests for each reviewer at `/me` or `/reviewers`.

## Change what Claude does

| To change                                        | Edit                                                 | It applies      |
| ------------------------------------------------ | ---------------------------------------------------- | --------------- |
| The instructions and the rules of the fields     | `config/prompt.md`                                   | At the next run |
| What counts as WebGPU                            | `config/prompt-webgpu.md` (not used for wgpu-native) | At the next run |
| What to look for, and what a serious fix is      | `config/guidance/*.md`, one for each repository      | At the next run |
| A label, its description and its prompt text     | `[[repo.tag]]` in `config/triage.toml`               | At a restart    |
| The labels that a changed path adds              | `[[repo.path_label]]`                                | At a restart    |
| The model, effort, token limits, number of tries | The keys at the top of `config/triage.toml`          | At a restart    |
| Who is a reviewer, and who has write access      | `[[reviewer]]`                                       | At a restart    |
| Priority, run limits, queues, GitHub writes      | `/settings`, `/me` and `/reviewers` in the web UI    | At once         |

`[defaults]` gives only the start values. To change a setting that the database already has, use the
web UI. "Queue limit" at `/settings` is also only a start value, for a reviewer that the database
does not have yet.

If a change of the prompt, the guidance, the text of a tag, the model or the effort can change the
results, raise `prompt_version` in `config/triage.toml` by 1 in the same commit. After the restart,
each open PR gets a new run in the background. "Prompt backlog" at `/status` shows the progress and
can pause it, and "Runs a day for a new prompt" at `/settings` limits it. Do not raise the number for
a typo.

`DESIGN.md`, "Output", has the decisions that the prompt must keep. To test a change of the prompt,
from cheap to expensive:

1. Print the exact prompt and input of an open PR, with no model run. The first time, this fetches
   the git mirrors into `var/git/`.

   ```sh
   uv run triage run gfx-rs/wgpu 1234 --dry-run
   ```

2. Make one run. It prints the output and the labels, and `/run/<id>` has the prompt, the input,
   each tool call and the raw output. The run becomes the review of the PR, and its labels go to
   GitHub if that write is on.

   ```sh
   uv run triage run gfx-rs/wgpu 1234
   ```

3. Replay stored runs, here 257 and 301, with the current prompt. The table compares the findings,
   the blocking findings and the cost. The script reads the first database and the `git/` and
   `docs/` beside it, and writes only the second database, which must not exist. The run limits do
   not apply.

   ```sh
   uv run python scripts/compare_prompts.py var/triage.sqlite var/compare.sqlite 257 301 --at-once 4
   ```

After a change of a label description, `uv run triage labels` shows what differs on GitHub.

## Check and deploy

The check commands are in [AGENTS.md](AGENTS.md#checks). CI also looks for typos (`uvx typos`), and
runs the tests of the sandbox, which need Linux with `bwrap`.

For the server, see [deploy/README.md](deploy/README.md): setup, deploy, rollback, backup, a new
version of the `claude` CLI, and stolen secrets.

## Working on the code

The rules are in [AGENTS.md](AGENTS.md), and [DESIGN.md](DESIGN.md) is the contract. When you change
a behavior, change `DESIGN.md` with it, and [README.md](README.md) if a maintainer sees the change.

### Where things are

Paths are in `packages/triage/src/triage/`, unless they start with `packages/`.

| Task                                              | Code                                                                          |
| ------------------------------------------------- | ----------------------------------------------------------------------------- |
| When a run is due, the run limits, the loops      | `store.run_state`, `run_queue.py`, `daemon.py`, `service.py`                  |
| What the model gets                               | `document.py` (the input), `classify.system_prompt`                           |
| What the model returns                            | `output.py` (schema and validation), `classify.py` (labels)                   |
| The `claude` process and the sandbox of the tools | `claude.py`, `sandbox.py`                                                     |
| The tools of the model                            | `packages/mcp/src/triage_mcp/`                                                |
| The facts of a PR from GitHub                     | `github.py` (the queries), `facts.py` (the `pr` table)                        |
| The weight and the category                       | `assigner/priority.py`                                                        |
| Which PRs are in the pool                         | `assigner/pool.py`                                                            |
| The picks of a dispatch, and when a refill is due | `assigner/dispatch.py`                                                        |
| What brings a PR back, expiry                     | `assigner/sync.py`                                                            |
| Return, Block, Keep, Leave, Reassign, Assign      | `assigner/manual.py`                                                          |
| The writes to GitHub                              | `github.Writer`, `push.py`, `assigner/github_changes.py`                      |
| Which findings go to GitHub, and their Markdown   | `posting.py`, `patch.py` (the lines of the diff)                              |
| A page                                            | `web/app.py` (routes), `web/views.py` (data), `web/templates/`, `web/static/` |
| A route of the API                                | `web/api.py`                                                                  |
| The tables                                        | `store.SCHEMA`, `assigner/tables.py`                                          |

The tests of a module are in `packages/*/tests/`, mostly in the file of the same name. The tests of
`web/` are in `tests/web/`, and those of `github_changes.py` in `test_push.py`.

### Recipes

**A new setting.** Add the key to:

- `config.SETTINGS`, and `config.RUN_SETTINGS` if a change must start a poll;
- `[defaults]` in `config/triage.toml`: an existing database takes its first value from there;
- `LIMITS` in `assigner/tables.py`, if "above 0" is not the correct limit;
- `LABELS` in `web/views.py`, and `SETTING_GROUPS` if it is not in `RUN_SETTINGS`. `prompt_paused` is
  in neither, as it has a button. A GitHub write is in `config.WRITE_SETTINGS` instead, and needs its
  changes in `views.write_changes`;
- `DEFAULTS` in `packages/triage/tests/assigner/conftest.py` and
  `packages/triage/tests/web/test_web.py`.

Read a setting from the database (`assigner.settings`), never from `cfg.defaults`. The replay of a
dispatch uses its stored settings, so `dispatch.choose` must accept that the key is missing.

**A new column.** Add it to `store.SCHEMA` or `assigner/tables.SCHEMA`, and add a step at the end of
`store.STEPS`. The steps also run on a new database, before the assigner tables exist. So the step
must check that the table is there and does not have the column, as `_step_1` does. For the test,
see `test_an_old_assignment_table_gets_the_later_column`.

**A change of an assignment.** Use `change` and `end` of `assigner/sync.py`, which write the audit
row, or `insert_assignment` with `audit`.

**A new route.** Add it to `ROUTES` in `web/app.py` with its access: `ALL`, `USER` (each
user who is logged in, for their own data) or `MAINTAINER`. For `ALL`, add it to
`test_the_routes_for_all` too. Then add its twin to `TABLE` in `web/api.py`: `post`
with its body and answer, or `get` with a reader and a schema. A route that has no use in the API goes
into `NOT_IN_THE_API` of `test_web.py`.

**A new field on a page.** Add it to the schema in `web/api.py`, or the API leaves it out.
`test_each_answer_of_the_api_has_its_schema` fails for a field that is neither in the schema nor in
`LEFT_OUT`, if its test data has the field.

**A new badge or button.** `/queue` is `queue.html.jinja` with the data of `views.queue`. For a
visitor, `/queues` gets only the fields of `views.PUBLIC_REVIEWER`, `views.PUBLIC_ASSIGNMENT` and
`views.final_approvals`. A template shows a missing key as nothing, with no error, so test the HTML.
Only the `data-live` regions of a page update by themselves.

**A new output field.** Change `output.py` and `config/prompt.md`. To make it public, add it to
`views.public_pr`. To keep it private, also name it with the private fields at the start of the
prompt.

**A new tool of the model.** Add it to `packages/mcp/src/triage_mcp/server.py`, `claude.TOOLS` and
`config/prompt.md`.

### Test

```sh
uv run pytest packages/triage/tests/assigner -q        # one directory
uv run pytest packages/triage/tests -q -k new_commits  # by name
```

The full suite takes about a minute. `conftest.py` at the root has the fakes of git, GitHub and the
model. The assigner and web tests have their own `cfg`, `db`, `add_pr` and `add_run`, and no
reviewer is paused there.

To look at a page, use your own checkout and a free port. For pages with data, copy the database of
a running service:

```sh
mkdir -p var
sqlite3 <its checkout>/var/triage.sqlite ".backup var/triage.sqlite"
uv run triage web --port 8001 --dev-login <a login of [[reviewer]]>
```

Open `http://localhost:8001/`. All ports of a host share the session cookie, so
`http://127.0.0.1:8001/` would end the session of a service at `127.0.0.1:8000`. If `web` refuses
the schema of the copy, see [Traps](#traps).

### Traps

- `triage` finds `config/triage.toml` from the current directory upward, and `var/` is beside
  `config/`. So each checkout has its own database, mirrors, docs and lock.
- A copy of a database keeps its settings, including the GitHub writes that are on. If the
  environment has the key of the GitHub App, `serve`, `work`, `poll` and `run` on the copy can write
  to GitHub, even with `--max-runs 0`. On a new database, `serve` and `work` write the check runs.
- `web` does not change the schema. To bring a copy to the schema of your code, run this, and never
  `serve` or `work`:

  ```sh
  env -u TRIAGE_APP_CLIENT_ID -u TRIAGE_APP_KEY_FILE -u TRIAGE_APP_KEY uv run triage poll --max-runs 0
  ```

- A running service reads the prompt files, `packages/mcp`, `static/` and the templates, but not
  `links.html.jinja`, from its checkout with no restart. It reads the other code and `triage.toml`
  only at its start. Do not work in the checkout of a live service.
- Only one of `serve`, `work`, `poll` and `run` can use a `var/` at a time. You can use `web` and
  `run --dry-run` beside it.
- `poll` makes no dispatch, so it fills no queue.
- Read the database with `store.connect`: the `sqlite3` shell cannot read the long texts.
- The table "Safety moats" of `DESIGN.md` names tests. If you rename one, change the table.
- `packages/triage/tests/web/test_moats.py` lists each `fetch`, `load` and `post` of `app.js`. A new
  one fails the test until it is in the list.
- No test runs `app.js`. After a change of it, look at `/`, `/queue` and a PR page in a browser while
  a second tab changes something.

## Reference

### Commands and API

`uv run triage --help` lists the commands. `work`, the loops with no pages, needs Linux with
`bwrap`.

The package `agent-docs` has the list of the specs. `packages/triage/pyproject.toml` pins its commit
in a fork of wgpu. To use a local copy, run `uv run --with-editable <wgpu>/agent-docs triage docs`.
`serve` and `work` also fetch the specs, every `docs_hours`.

If the [CodexBar](https://github.com/steipete/CodexBar) CLI `codexbar` is on `PATH`, `triage` reads
the Claude usage from it, even between the runs. Without it, the usage comes from the model runs.

The API gives the data and the writes of the pages as JSON. `/api` has its documentation, and
`/api/openapi.json` its OpenAPI document. `GET /api/pr/gfx-rs/wgpu/1234` gives a PR. With
`Authorization: Bearer <token>` or `--dev-login`, it also has the private part. A reviewer makes the
token at `/me`. With `--dev-login`, a front end on another origin also needs a token.

### Environment variables

| Variable                     | Content                                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------------------------ |
| `TRIAGE_APP_CLIENT_ID`       | The client ID of the GitHub App. For `web`, it only shows that there is an app.                        |
| `TRIAGE_APP_KEY_FILE`        | The path of the private key of the app.                                                                |
| `TRIAGE_APP_KEY`             | The private key itself, in place of `TRIAGE_APP_KEY_FILE`.                                             |
| `GH_READ_TOKEN`              | With no app: a token with public read access only, for the reads and the model's tools.                |
| `GH_TOKEN`, `GITHUB_TOKEN`   | Used if there is no `GH_READ_TOKEN`, then `gh auth token`. These tokens can have write access.         |
| `CLAUDE_CODE_OAUTH_TOKEN`    | The token of `claude setup-token`, in place of the login of the `claude` CLI.                          |
| `TRIAGE_SESSION_SECRET`      | `serve`, `web`: the key of the session cookie, 32 characters or more.                                  |
| `TRIAGE_OAUTH_CLIENT_SECRET` | `serve`, `web`: the client secret of the login app.                                                    |
| `TRIAGE_OAUTH_CLIENT_ID`     | `serve`, `web`: replaces `web.github_client_id` of the config.                                         |
| `TRIAGE_WEBHOOK_SECRET`      | `serve`, `web`: the secret of the webhook, 32 characters or more. Without it, no webhook is taken.     |
| `TRIAGE_BASE_URL`            | `serve`, `web`: replaces `web.base_url` of the config, but not in the check runs.                      |

With `--dev-login`, `serve` and `web` need no session secret and no client secret.

### GitHub App

A GitHub App gives the service its tokens. The login of the web UI has [its own app](#login-app).

1. Create the app (Developer settings, GitHub Apps) in the settings of the organization that owns
   the repositories. If you create it in your own settings, select "Any account", or you cannot
   install it on the organization.
   - No callback URL.
   - Webhook: active on a server, with the URL `<base url of the web UI>/webhook`, the secret
     `TRIAGE_WEBHOOK_SECRET`, and the events "Pull request" and "Pull request review". GitHub cannot
     reach a local service: there, the PRs change at each poll and with "Refresh".
   - Repository permissions: Checks, Issues and Pull requests "Read and write"; Actions, Commit
     statuses and Contents "Read-only". No other permissions. After a change of these, accept it on
     the installation: until then, all writes fail.
2. Generate a private key, and make the file readable only by the user of the service (`chmod 600`).
3. Install the app on the repositories of `[[repo]]`. They must have one owner.
4. Set `TRIAGE_APP_CLIENT_ID` and `TRIAGE_APP_KEY_FILE`.

To keep the key in 1Password and not on the disk, put references in a file such as `var/app.env`:

```sh
TRIAGE_APP_CLIENT_ID=<client id of the app>
TRIAGE_APP_KEY=op://<vault>/<item>/<field>
```

```sh
op run --env-file var/app.env -- uv run triage serve
```

### Login app

The web UI needs an OAuth App for its login, not the GitHub App above: an OAuth App with no scopes
can only read public data. Create it in the settings of the organization (Developer settings, OAuth
Apps).

- Name: one that says what it is for, such as `wgpu triage login`. Users see it when they log in. Only
  the GitHub App has a bot account that a comment can mention.
- Callback URL: `<base url of the web UI>/auth/callback`.
- Generate a client secret, and set `TRIAGE_OAUTH_CLIENT_ID` and `TRIAGE_OAUTH_CLIENT_SECRET`.

### Test the real login

1. Your account must be in `[[reviewer]]` with its `id` (`gh api users/<login> --jq .id`). Otherwise
   you get the public view.
2. Use a [login app](#login-app) with the callback URL `http://127.0.0.1:8000/auth/callback`, and
   generate a client secret.
3. Start the pages:

   ```sh
   export TRIAGE_BASE_URL=http://127.0.0.1:8000
   export TRIAGE_OAUTH_CLIENT_ID=<client id of the app>
   export TRIAGE_OAUTH_CLIENT_SECRET=<client secret of the app>
   export TRIAGE_SESSION_SECRET=$(openssl rand -hex 32)
   uv run triage web
   ```

4. Open `http://127.0.0.1:8000/`, not `localhost`: the cookie belongs to the host of
   `TRIAGE_BASE_URL`.
