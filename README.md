# agent-triage

Tools to triage the PRs of `gfx-rs/wgpu` and `gfx-rs/wgpu-native`. An LLM (`claude -p`) reads each
PR that is ready for review and classifies it: bug or enhancement, WebGPU or native (each
wgpu-native PR is native), free tags, a security flag. A fixed formula turns that and the PR facts
into a weight, and a weighted random dispatch gives PRs to reviewers. The LLM also reviews the code,
for the public PR page. The model cannot write, assign or set a priority. At the start,
nothing writes to GitHub: a maintainer turns on the label writes in the settings, and the assignment
writes for each reviewer.

`DESIGN.md` is the full contract. This file is the short tour.

## How it works

A review:

![Claude reviews a PR. The findings go to a public page, the labels to GitHub, and the category to the pool.](docs/review.svg)

The states of a PR, and the actions that move it:

![The states of a PR: pool, review requested, waiting for author, approved. The arrows are the actions that move it between them.](docs/allocation.svg)

New commits bring a PR back only after "Request changes". After a comment or an approval, only a new
review request does.

## What the model sees and what it can do

The model gets three inputs, and nothing else:

1. The system prompt: `config/prompt.md`, `config/prompt-webgpu.md` (not for wgpu-native), the
   tag descriptions of `config/triage.toml`, and the guidance file of the repository.
2. One user message of sections: a JSON block of the PR facts and the names of the trees and docs
   that the tools can read, then the body, each comment, review and thread, the patch of each file
   and the findings of the last run on the PR, as plain text. Only the header of a section can start
   with `===== triage:`.
3. The results of its tool calls: read-only git, doc and GitHub reads. The prompt tells it to read
   the code around the diff and to search GitHub for related PRs and issues in each run.

What it can change: the labels that it proposes (only from the config list), the path labels of the
PR that it drops (they do not go on, and none comes off GitHub), the `type` and `webgpu` fields that
pick the priority category (a wgpu-native PR has no `webgpu` field), the injection verdict that
hides its texts from the public, and the texts of its output, most of which are public.

To see the exact text for a PR, with no model run:

```sh
uv run triage run gfx-rs/wgpu 1234 --dry-run
```

After a run, the run page of the web UI (`/run/{id}`) shows the exact system prompt, the input, the
raw output, and the transcript of the model: its text, each tool call and each tool result.

To test a change of the prompt, replay stored runs by their ids into a new database. This starts the
model for each run, and neither the run budget nor the usage limits stop it:

```sh
uv run python scripts/compare_prompts.py var/triage.sqlite var/compare.sqlite 257 301 --at-once 4
```

The table shows the findings, the blocking findings and the cost, old and new. With `--earlier`, a
run whose input has no earlier findings gets its own findings as the earlier ones.

## What you can change

For what config and settings are, see `DESIGN.md`, "Config".

| File or place                          | Controls                                                                                                |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `config/prompt.md`                     | The instructions, the output rules, and the meaning of each field.                                      |
| `config/prompt-webgpu.md`              | The meaning of the `webgpu` field. A repository with `impact` does not get it.                          |
| `config/guidance/*.md`                 | What to look for in a PR of a repository, and what a serious fix is.                                    |
| `[[repo.tag]]` in `config/triage.toml` | Each label, its description for GitHub (`triage labels`), and its text in the prompt.                   |
| `[[repo.path_label]]`                  | Labels that a changed path adds. The model can add a tag that no path shows.                            |
| `impact` in `[[repo]]`                 | `"native"`: each PR of the repository is native, and the model gets no `webgpu` field.                  |
| `[[reviewer]]`                         | The maintainers, their GitHub account IDs, write access and start time zone.                            |
| Top-level keys                         | The retries, model, effort and token limits.                                                            |
| `[defaults]`                           | The start values of the settings.                                                                       |
| Web UI, `/settings`                    | The settings: priority, queue limit, dispatch hour, expiry, limits of the runs, GitHub writes.          |
| Web UI, `/me`                          | Your own queue limit, time zone, refill days, pause, theme and switches for the assignments on GitHub.  |
| Web UI, `/reviewers`                   | The same for each reviewer, but not the theme.                                                          |
| Web UI, `/queues`                      | Fill or clear all queues.                                                                               |

## Why it is safe

The design assumes that a PR author steers the model. These hold even then:

- The tools are an MCP server in its own process and package (`triage_mcp`), which imports nothing
  else. It has no write, no shell and no access to the database.
- Each tool is a fixed read. The model picks arguments only: a tree, a path, a pattern. It cannot
  pick a host, a URL, a query or a path on disk. GraphQL goes through a client that refuses a
  mutation.
- No PR code runs. Git reads objects of bare mirrors, with no hooks, no config of the machine and
  no diff programs.
- Token split: the MCP server gets the token that can only read (of the GitHub App, or
  `GH_READ_TOKEN`), through a 0600 file. The `claude` process gets no token, no built-in tools and
  no settings. With no app and no `GH_READ_TOKEN`, the MCP server gets your own token, which can
  possibly write.
- Each GitHub write is off at the start. Two have a setting: one sets the descriptions of the labels
  of the config, and one adds labels to PRs: only labels of the config, never a virtual label, never
  a label that changes a CI guard or the merge (`config.FORBIDDEN_LABELS`), and only the path labels
  while the run has an injection verdict. The others have a switch for each reviewer, "Apply
  assignments to GitHub": they add and remove the reviewer as an assignee, and make and remove the
  review request. The bot removes only what it added. One object (`github.Writer`) makes all writes,
  only with a GitHub App, and asks for a token that can write only while the setting or the switch
  is on.
- No child process inherits the login secrets or the key of the GitHub App.
- Private fields stay private: the injection, security and serious-fix fields, and the transcript, are
  on maintainer pages only.
- At most `max_runs_per_day` runs (a setting, 100 at the start) start in 24 hours. `triage run` counts,
  but the limit does not stop it.
- Usage limits: no run starts while the Claude subscription's session or weekly window is at or
  over its setting (80% at the start). With no reading, or an old one under the limits, they are off.
  `triage run` goes on if the reading is over 30 minutes old.
- On a server, `triage web` and `triage work` are two processes with two users, so the web UI cannot
  read the Claude login or the key of the GitHub App. The tools of `triage work` run in a sandbox
  (`bwrap`) with no database, key or login.

Each of these rules has a test. See the table in `DESIGN.md`, "Safety moats", and its known gaps.
The largest gap: `triage serve` has no sandbox, and its web UI is in the process that holds the
Claude login and the key of the GitHub App. So code execution in it or in the tools reaches both.

## Run it

You need `uv`, `git`, the `claude` CLI logged in, and a GitHub token. Run the commands in this
folder. Each model run reports the use of the Claude subscription, which `/status` shows and the
usage limits use. The [CodexBar](https://github.com/steipete/CodexBar) CLI `codexbar` is optional: if
it is on `PATH`, `serve`, `work` and `poll` read the use from it instead, also between the runs.

```sh
uv sync
uv run triage docs                                # fetch the specs that changed into var/docs/
uv run triage run gfx-rs/wgpu 1234 --dry-run
uv run triage run gfx-rs/wgpu 1234                # one run, prints the output and labels
uv run triage poll                                # refresh the PR facts, make the due runs
uv run triage poll --max-runs 3                   # the same, but at most 3 runs
uv run triage poll --max-concurrent-runs 8        # at most 8 runs at one time
uv run triage labels                              # compare the label descriptions of GitHub
uv run triage serve --port 8000                   # the service: the web UI on 127.0.0.1 (--host to
                                                  # change), and poll, assign, sleep in a loop
uv run triage web                                 # only the web UI of the service
uv run triage work                                # only the loop of the service
```

`GET /api/pr/gfx-rs/wgpu/1234` gives a PR as JSON. With `Authorization: Bearer <token>`, or
with `--dev-login`, it also has the private part. A reviewer makes the token at `/me`.

Only one `serve`, `work`, `poll` or `run` can run at a time; `web` can run beside each. Ctrl-C stops
the service and its model runs. Each new reviewer starts paused: end the pause at `/me` to get the
scheduled dispatches.

To write to GitHub, set up a GitHub App (below). Then turn on the label writes at `/settings`,
"GitHub writes", and "Apply assignments to GitHub" of a reviewer at `/me` or `/reviewers`. A change
applies at the next write, with no restart. To put the service on a server, see `deploy/README.md`.

The daemon loop of the service refreshes the specs once a day (`docs_hours`).
The package `agent-docs` of the wgpu repository has the list of the specs and fetches them;
`packages/triage/pyproject.toml` pins its commit. To use a local copy, run
`uv run --with-editable <wgpu>/agent-docs triage docs`.

The first poll makes a run for each open PR and takes hours. At most `max_concurrent_runs` runs (a
setting, 5 at the start; `poll --max-concurrent-runs N` replaces it) go at one time. The daemon
makes the scheduled dispatches after the due runs of a loop. It sleeps when no run is due, when a
limit holds the due runs, and after an error. `/status` shows when the daemon last checked in and
when each job is next. `GET /healthz` gives 200 or 503, for a monitor.

| Variable                                           | Content                                                                                             |
| -------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `TRIAGE_APP_CLIENT_ID`                             | The client ID of a GitHub App. Its tokens replace `GH_READ_TOKEN` and `GH_TOKEN`.                   |
| `TRIAGE_APP_KEY_FILE`                              | The path of the private key of the GitHub App.                                                      |
| `TRIAGE_APP_KEY`                                   | The private key itself, in place of `TRIAGE_APP_KEY_FILE`.                                          |
| `GH_READ_TOKEN`                                    | With no app, and for `web`: the token of all reads and of the tools, with public read access only.  |
| `GH_TOKEN` or `GITHUB_TOKEN`, else `gh auth token` | The same, if there is no `GH_READ_TOKEN`. The tools then get a token that can possibly write.       |
| `CLAUDE_CODE_OAUTH_TOKEN`                          | The token of `claude setup-token`, in place of the login of `claude auth login`.                    |
| `TRIAGE_OAUTH_CLIENT_SECRET`                       | `serve`, `web`: a client secret of the GitHub App or OAuth App. Needed without `--dev-login`.       |
| `TRIAGE_SESSION_SECRET`                            | `serve`, `web`: the key of the session cookie, 32 characters or more. Needed without `--dev-login`. |
| `TRIAGE_BASE_URL`                                  | `serve`, `web`: replaces `web.base_url` of the config.                                              |
| `TRIAGE_OAUTH_CLIENT_ID`                           | `serve`, `web`: replaces `web.github_client_id` of the config.                                      |

### GitHub App

One GitHub App gives the service its tokens and the web UI its login. The GitHub writes need it.

1. Create the app (Developer settings, GitHub Apps) in the settings of the organization that owns the
   repositories. In your own settings, select "Any account", or it cannot go on the organization.
   Use these values:
   - Callback URL: `<base url of the web UI>/auth/callback`. Webhook: not active.
   - Repository permissions: Issues and Pull requests "Read and write"; Actions, Checks, Commit
     statuses and Contents "Read-only". No other permissions.
2. Generate a private key, and make the file readable only by the user of the service
   (`chmod 600`).
3. Install the app on the repositories of `[[repo]]`.
4. Set these variables:

   ```sh
   export TRIAGE_APP_CLIENT_ID=<client id of the app>
   export TRIAGE_APP_KEY_FILE=<path of the private key>
   ```

To keep the key in 1Password and not on the disk, put references in a file, such as `var/app.env`,
and start the service with `op run`:

```sh
TRIAGE_APP_CLIENT_ID=<client id of the app>
TRIAGE_APP_KEY=op://<vault>/<item>/<field>
```

```sh
op run --env-file var/app.env -- uv run triage serve
```

For the login of the web UI, generate a client secret and set the variables of "Local web UI".

### Local web UI

```sh
uv run triage poll --max-runs 0                   # makes var/triage.sqlite, with the PR facts
uv run triage web --dev-login <your login>
```

Then open `http://127.0.0.1:8000/`. `web` makes no model run and no GitHub write; `serve` is the
whole service. The login must be in `[[reviewer]]`. Dev login skips the login app and its secrets,
and logs in each request as that login: each request that reaches the port is a maintainer.

`/` lists each open PR: the classified PRs by category and weight, then the others, with the time
when the PR list was last read. "Triage now" on a PR asks for a run of it in any state, and
wakes the daemon loop, which makes the run.

The button in the header shows what the service does now, such as "Read the changed PRs of
gfx-rs/wgpu 120 of 214". It opens the state of each loop, the model runs and the Claude limits.
`/log` is the live log; the page "Service" (`/status`) links to it, to the runs, the dispatches, the
audit log and the settings.

To open it from a phone on the same network, add `--host 0.0.0.0` and open
`http://<address of the computer>:8000/`.

On a page with a long list, "/" goes to the filter box, and a click on a column header sorts the
rows.

To test the real login:

1. Create a GitHub App (see "GitHub App") or an OAuth App with the callback URL
   `http://127.0.0.1:8000/auth/callback`.
2. Set the variables, then start the service.

   ```sh
   export TRIAGE_BASE_URL=http://127.0.0.1:8000
   export TRIAGE_OAUTH_CLIENT_ID=<client id of the app>
   export TRIAGE_OAUTH_CLIENT_SECRET=<a client secret of the app>
   export TRIAGE_SESSION_SECRET=$(openssl rand -hex 32)
   uv run triage web
   ```

3. Open `http://127.0.0.1:8000/`, the host of `TRIAGE_BASE_URL`: a session cookie of `localhost`
   does not go to `127.0.0.1`.

The session cookie is `Secure` only if the base URL starts with `https://`.

## How priority and assignment work

Each pick draws a category by its share, from the categories that have a PR: maintainer 6/12, WebGPU
bug 2/12, native bug 2/12, WebGPU enhancement 1/12, native enhancement 1/12. In a category, a PR has
a chance in proportion to its weight:

`weight = size × author × concurrency × wait`

The shares are settings. A wgpu-native PR is native from the config.

Each reviewer has one queue for both repositories, with a limit. On the refill days of the reviewer,
and when the reviewer presses "One more" or "Fill", a dispatch picks PRs from the pool. A PR that a
reviewer with no write access approved goes first to one with write access. Each dispatch stores its
seed and pool, so it can be replayed. On `/queue` and on a PR page, a maintainer can return a PR to
the pool, which blocks its reviewer from it until a maintainer clears the block on the PR page,
reassign it, or assign a PR. For a reviewer with "Inherit assignments" on, a PR that a
person assigned to them on GitHub is in their queue. If another maintainer reviews the PR first, its
reviewer transfers it to them or keeps it. For a reviewer with "Apply assignments to GitHub" on, the
assignee and the review request on GitHub follow the assignments. `/queue/<login>` is the queue of
another maintainer. See `DESIGN.md`, "Priority", "Pool" and "Assignment".

## Checks

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
```
