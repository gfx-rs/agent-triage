# agent-triage

An LLM classifies the PRs of `gfx-rs/wgpu` and `gfx-rs/wgpu-native` and reviews their code. A fixed
formula turns the classification and the facts of each PR into a weight. A weighted random dispatch
gives PRs to reviewers. The two repositories share the reviewers, the pool and the dispatches.

The model reads the PR with read-only tools and returns tags, short reasons and findings. Most of
its output is public, and the bot can post the findings on the PR. It cannot run code, write a file,
write to GitHub, assign a reviewer or set a priority. Each run and each dispatch, with its weights,
is stored with its inputs, so a maintainer can see why a result happened.

This file is the contract between the code (`packages/`), the prompt and guidance (`config/`) and
the config (`config/triage.toml`): the rules, and the reasons that the code does not show. The code
has the exact caps, routes, columns and messages. `README.md` is for the maintainers who use the
tool, `DEVELOPMENT.md` tells how to run, change and test it, and `deploy/README.md` how to run a
server.

## Layout

- `packages/mcp` (`triage_mcp`) is the MCP server of the model's tools. It has no database and no
  write, and imports nothing of `triage`.
- `packages/triage` (`triage`) is all other code. `triage.assigner` (priority, pool, dispatches,
  assignments) has the database only: no network, token or model. `triage.web` starts no model run
  and holds no `Writer`. `config`, `store`, `activity` and `run_queue` are for all. The other modules are the overseer: GitHub, the model, the CLI and the
  loops.
- `var/` is not in git: `triage.sqlite`, `docs/`, `git/` (mirrors) and `lock`.
- `agent-docs`, a package of the wgpu repository, has the list of the specs and fetches them.

## Threat model

Anyone can open a PR. All PR text, code, commit messages, check names, CI logs, issues and comments
are hostile input: they can try to steer the model and to run code on the machine. The model treats
the docs as data too.

So the design assumes that the model is steered. It only reads, through fixed tools, and the
overseer validates its output against fixed enums and caps. The moats hold even if the model does
exactly what the PR author wants.

The model sees the system prompt (`prompt.md`, `prompt-webgpu.md`, the labels, the guidance), the
user message ("Input") and the results of its tool calls. It does not see the reviewers, the
weights, the queues, a token or the environment. `triage run --dry-run` prints the exact prompt and
message.

A steered model can change only:

- Labels, from the fixed list of the config, and which path labels it drops. With an injection
  verdict, no label of the model goes on and no drop counts, so all path labels go on.
- `type` and `webgpu`, which select the priority category. It can choose the category with the
  fewest PRs. The maintainer category comes from the author, a fact.
- The injection verdict, which hides the model's texts from the public and puts the PR on the "needs
  a human look" list.
- The texts of its output, and the next run of the PR, through its findings. Its
  findings and suggested changes can go on the PR as comments of the bot.

The MCP server is safe because the model picks only the arguments of fixed reads: objects of mirrors
that the overseer fetched, files of the doc store, fixed GraphQL queries on the `readable`
repositories, and the CI logs of the PR head. It cannot choose a host, a URL, a query or a path on
disk. The server has no database, no write and no shell.

## Safety moats

Each row has a test. When two test directories have a file of the same name, the package or the part
of `triage` is in parentheses. `agent-docs` and its tests are in the wgpu repository.

| Moat | Where | Test |
| --- | --- | --- |
| No PR code runs: bare mirrors, object reads only, no checkout | `triage_mcp.git`, `triage.git` | (triage) `test_moats::test_git_has_no_command_that_makes_a_working_tree` |
| git runs no hook or program, reads no machine config, gets a fresh env | `triage_mcp.git.SAFE`, `DIFF_ARGS`, `_env` | (mcp) `test_moats::test_git_ignores_config_and_programs_from_the_environment` |
| Crates only from crates.io, with the checksum of the base branch's `Cargo.lock` | `triage.crates` | `test_crates::test_a_crate_that_does_not_match_the_lock_file_is_not_in_the_tree` |
| Size caps | `triage_mcp`, `triage.claude`, `agent_docs.fetch` | (mcp) `test_moats::test_a_large_file_is_binary_to_diff_and_too_large_to_read`, `test_server::test_search_snippets_are_capped`, (mcp) `test_github::test_job_log_follows_no_redirect_and_stops_at_the_limit`, (agent-docs) `test_fetch::test_download`, `test_fetch::test_tarball_size_limit`, `test_claude::test_transcript_caps` |
| Model jail | `triage.claude` | `test_claude::test_run_isolates_the_process`, `test_claude::test_check_refuses`, (triage) `test_moats::test_claude_allows_exactly_the_tools_of_the_server` |
| `triage work` runs only the tested version of the CLI | `triage.claude.check_version` | `test_claude::test_another_version_of_the_cli_stops_only_a_hardened_run` |
| The tools of `triage work` run in a sandbox with no database, key, login or process of the machine, and it does not start without one | `triage.sandbox` | `test_sandbox::test_the_sandbox_hides_all_other_files_and_processes`, `test_check_finds_a_visible_secret`, `test_check_refuses_a_machine_with_no_bwrap`, `test_classify::test_the_tools_of_the_worker_run_in_the_sandbox` |
| Fixed reads: arguments only, trees not commits, literal pathspecs, scoped GraphQL | `triage_mcp.server` | `test_server::test_git_tools`, `test_diff_file`, `test_github_tools`, `test_scoped_query` |
| Read-only client and `python -I` | `triage_mcp.github`, `triage.claude` | (mcp) `test_moats::test_the_read_client_refuses_mutations`, (triage) `test_moats::test_the_server_config_is_isolated` |
| `triage_mcp.server` loads no module outside `triage_mcp` | `packages/mcp` | (mcp) `test_moats::test_the_server_loads_only_triage_mcp` |
| Only the MCP server of the model gets a token | `triage.claude` | `test_claude::test_run_isolates_the_process` |
| The reads and the tools get the app token that can only read; only `github.Writer` gets the one that can write | `triage.github_app`, `triage.cli` | `test_github_app::test_one_token_can_write`, `test_cli::test_the_tokens_of_a_github_app_replace_the_others`, `test_github::test_the_client_refuses_a_mutation_and_stops` |
| Only a section header starts with the marker | `triage.document.message` | `test_document::test_only_section_headers_start_with_the_marker` |
| A doc read stays in the directory of its doc | `triage_mcp.docs` | (mcp) `test_docs::test_a_read_stays_in_the_directory_of_the_doc`, `test_server::test_doc_tools` |
| The private fields of a run do not go into the input of the next one | `triage.store.last_findings` | `test_classify::test_a_run_gets_the_findings_of_the_last_run_on_another_head` |
| Path caps of `diff.omitted`, `shared` and threads | `triage.document` | `test_document::test_build_shape`, `test_overlapping`, `test_conversation_classes_limits_and_threads` |
| Labels only from the config enum; injection withholds labels and drops | `triage.output`, `triage.classify` | `test_output::test_schema_enums`, `test_classify::test_injection_withholds_model_labels_and_the_setting_off_writes_nothing`, `test_classify::test_the_model_can_drop_path_labels` |
| Only labels of the config go to GitHub, never a forbidden one; the config refuses forbidden labels and clashes | `triage.classify`, `triage.config.Repo.labels_to_send`, `triage.config` | `test_classify::test_send_labels_sends_only_labels_of_the_config`, `test_config::test_refuses_forbidden_labels`, `test_config::test_refuses_two_tags_with_the_same_label` |
| GitHub writes only through `github.Writer`, which asks for its token only while the setting of the write is on | `triage.github.Writer` | (triage) `test_moats::test_only_the_writer_sends_a_mutation`, `test_github::test_the_writer_makes_no_token_while_the_setting_is_off`, `test_daemon::test_apply_stored`, `test_daemon::test_describe_labels`, `test_classify::test_injection_withholds_model_labels_and_the_setting_off_writes_nothing` |
| Assignees and review requests need the switch of the reviewer: while it is off, no write and no token | `triage.github.Writer`, `triage.assigner` | (triage) `test_moats::test_only_the_writer_sends_a_rest_write`, `test_github::test_the_writer_makes_no_token_while_the_switch_of_the_person_is_off`, `test_push::test_a_switch_that_is_off_writes_nothing`, `test_push::test_the_writer_reads_the_switch_just_before_each_write` |
| The bot removes a label only if it added it, and the PR gets or has the other one of the field | `triage.config.Repo.field_changes`, `triage.github.own_labels` | `test_classify::test_field_changes`, `test_facts::test_the_labels_of_the_app_are_its_own`, `test_github::test_pr_labels`, `test_daemon::test_apply_stored` |
| The bot removes only an assignee or a review request that it added, or an assignee with "Inherit assignments" on who gave up the PR, and does not undo a removal by a person | `triage.assigner`, `triage.push` | `test_push::test_the_bot_removes_only_what_it_added`, `test_push::test_a_person_who_sets_it_again_owns_it`, `test_push::test_a_reviewer_who_gives_up_a_pr_is_no_longer_an_assignee`, `test_push::test_a_human_removal_is_not_undone`, `test_push::test_a_refusal_is_logged_once` |
| The check run of a PR has only values of the public view, and is never a failure | `triage.web.views.status_line`, `triage.github.Writer.set_check` | `test_web::test_the_status_line_has_only_public_values`, `test_push::test_a_check_run_loses_its_text_with_the_public_result`, `test_github::test_set_check`, `test_push::test_a_check_run_needs_the_setting` |
| A review request of the bot does not count as one of a person | `triage.facts.row`, `triage.assigner` | `test_facts::test_row`, `test_push::test_a_request_of_the_bot_brings_nothing_back`, `test_sync::test_rule_3_ignores_a_request_of_the_bot`, `test_pool::test_pool_rules` |
| Each GitHub write but the check run is off at the start, also in an old database, and so is the automatic post | `config/triage.toml`, `triage.assigner.init` | `test_config::test_the_shipped_config_loads`, `test_tables::test_an_old_database_gets_the_github_writes_off` |
| Only findings of the public review of an open PR that is not a draft go to GitHub. A run with an injection verdict posts nothing | `triage.posting.obstacle`, `is_public` | `test_posting::test_only_findings_of_the_public_review_of_an_open_pr_can_be_posted`, `test_posting::test_a_run_with_no_public_findings_posts_nothing`, `test_posting::test_a_post_looks_at_the_pr_again_before_it_goes_out` |
| Model text in a comment makes no mention, image, HTML, emoji, math or list, and no link but `#1` and `owner/name#1` of a config repository. Only its code spans, its bold title and its suggestion have an effect | `triage.posting.escape`, `code_span` | `test_posting::test_model_text_has_no_effect_on_github_but_code`, `test_posting::test_the_comment_of_a_finding`, `test_posting::test_a_finding_in_the_text_of_the_review` |
| A posted review is always a `COMMENT`: it never approves or requests changes | `triage.github.Writer.post_review` | `test_posting::test_a_post_is_one_review_with_a_comment_for_each_finding_in_the_diff` |
| The bot sends no finding again that is on the PR, or that can be there | `triage.push.push_posts`, `triage.posting.queue`, `run_ended` | `test_posting::test_a_post_that_a_run_deleted_does_not_go_out`, `test_posting::test_a_post_with_no_answer_never_goes_out_again`, `test_posting::test_a_post_that_a_stop_of_the_process_cut_never_goes_out_again`, `test_posting::test_a_later_run_posts_only_what_is_not_there_and_marks_what_is_fixed` |
| An automatic post needs both the setting of the write and the choice of the author, or `auto_reviews` if the author made none | `triage.posting.automatic` | `test_posting::test_an_automatic_post_follows_the_setting_and_the_choice`, `test_posting::test_no_post_goes_out_while_the_setting_is_off` |
| A line number of the model costs no time or memory, whatever its value | `triage.patch`, `triage.web.views.suggested` | `test_web::test_a_finding_shows_its_range_its_code_and_its_suggestion`, `test_posting::test_a_range_that_starts_above_the_diff_is_cut` |
| A review of the bot does not count as one of a person | `triage.facts.row` | `test_facts::test_a_review_of_the_app_is_no_review` |
| The label and the description write go on only when a maintainer types the text of the changes as they are at that moment, also for a direct request | `triage.web.app.write_on`, `settings_post`, `triage.web.views.write_changes` | `test_web::test_the_general_settings_do_not_turn_on_a_github_write`, `test_web::test_a_github_write_goes_on_only_for_the_changes_that_the_page_shows`, `test_web::test_the_page_of_a_github_write_shows_what_the_daemon_writes` |
| No child process gets the login secrets or the key of the GitHub App in its environment, and only `claude` gets its login token | `triage.cli.main`, `triage.claude` | `test_cli::test_no_child_process_gets_a_secret`, `test_claude::test_the_model_process_gets_the_login_token`, `test_claude::test_login_ends` |
| Runs a day, `max_concurrent_runs` and the usage limits | `triage.store.day_runs`, `triage.daemon`, `triage.store.usage_holds` | `test_daemon::test_the_runs_a_day_hold_each_run`, `test_daemon::test_a_pr_that_breaks_the_cli_waits_after_max_failures`, `test_daemon::test_the_runs_a_day_count_the_runs_in_flight`, `test_daemon::test_runs_are_made_with_max_concurrent_runs_at_once`, `test_daemon::test_usage_limits_hold_each_run`, `test_daemon::test_no_usage_read_holds_no_run`, `test_daemon::test_the_daemon_reads_the_usage_again_between_runs`, `test_cli::test_run` |
| A `prompt` run starts only with a known, low use of the Claude account, in its own limit, and not while a maintainer pauses it | `triage.store.prompt_hold`, `triage.run_queue.due` | `test_store::test_prompt_hold`, `test_daemon::test_the_limit_of_the_prompt_runs`, `test_daemon::test_a_failed_prompt_run`, `test_daemon::test_a_hold_during_the_usage_read_stops_the_prompt_run` |
| The web UI starts no run and has no GitHub client: "Triage now" and "Refresh" write a row for the loops. `triage web` gets no GitHub token | `triage.web`, `triage.cli` | (triage) `test_moats::test_the_web_ui_names_no_model_and_no_github_client`, `test_cli::test_web_has_no_loop_no_key_no_token_and_no_lock`, `test_web::test_run_request`, `test_web::test_refresh` |
| Public pages and API answers show only the public view, and are the same for two PRs that differ only in the security verdict or the no-classification reason | `triage.web.views.public_pr`, `public_boards` | `test_web::test_public_pages_hold_only_the_public_view`, `test_web::test_public_pr_is_an_allowlist`, `test_web::test_public_queues`, `test_web::test_security_flag_is_invisible_on_public_pages`, `test_web::test_reason_is_invisible_on_public_pages` |
| A public run page holds no private field and no text of the transcript, is the same with and without a flag, and is the page of an unknown run if the run is not public | `triage.web.views.public_run` | `test_web::test_a_public_run_page_has_no_private_text`, `test_web::test_public_run_is_an_allowlist`, `test_web::test_a_flag_is_invisible_on_a_public_run_page`, `test_web::test_a_run_that_is_not_public_looks_like_an_unknown_one` |
| Maintainer routes give 404 to others; the account ID checked at each request | `triage.web.app.guard` | `test_web::test_maintainer_routes_refuse_others`, `test_web::test_removed_maintainer_loses_access`, `test_web::test_a_maintainer_is_an_account_id` |
| An account that is not a maintainer posts findings only on its own PRs, by account ID, and sends no text | `triage.posting.queue`, `triage.web.app.post_findings` | `test_posting::test_an_author_posts_only_on_an_own_pr_and_sends_no_text`, `test_web::test_an_author_posts_the_findings_of_an_own_pr`, `test_web::test_a_front_end_can_post_findings_with_the_api` |
| An account that is not a maintainer changes only its own choice for the automatic posts, by account ID | `triage.web.app.author_choice` | `test_web::test_the_choice_of_a_contributor` |
| An account that is not a maintainer orders only its own open PRs: by account ID, not by login, as a full permutation, with a limit a minute and a day, and an audit row for each change | `triage.web.app.guard`, `USER_LIMITS`, `triage.assigner.set_order` | `test_web::test_nobody_else_orders_the_prs_of_a_contributor`, `test_web::test_the_limits_of_a_contributor`, `test_web::test_a_maintainer_orders_the_prs_of_others`, `test_order::test_only_the_account_of_the_author_sets_an_order`, `test_order::test_an_order_is_a_permutation_of_the_open_prs`, `test_order::test_each_change_of_an_order_has_an_audit_row` |
| An API token opens only the `/api/` routes, and one that is not valid gets 401, not the public view | `triage.web.app.guard` | `test_web::test_the_api_gives_the_private_part_to_a_maintainer_only`, `test_web::test_a_post_with_a_token` |
| An API route has the access of its page. Its answer has only the fields of its schema, and those that only a maintainer sees are in `private`. Only `post`, `can_order` and `auto_reviews` also depend on the account | `triage.web.api.Endpoint`, `pick` | `test_web::test_each_route_is_in_the_api_with_the_same_access`, `test_web::test_each_answer_of_the_api_has_its_schema` |
| Another origin can read only the `/api/` routes, with no cookie, and with dev login only with a token | `triage.web.app.Headers` | `test_web::test_other_origins_read_the_api_only` |
| Escaping, CSP and script rules; links hold no model text but a checked path | `triage.web.app`, `static/app.js` | `test_web::test_model_text_is_escaped`, `test_web::test_run_page`, `test_web::test_model_output_links_only_config_repos`, `test_web::test_a_finding_links_to_its_code`, `test_web::test_headers`, (web) `test_moats::test_scripts_come_only_from_the_static_file` |
| CSRF token header and JSON body on each POST but `/webhook`. An API POST with a valid token needs no CSRF token | `triage.web.app.guard` | `test_web::test_post_without_csrf_fails`, `test_web::test_a_post_of_a_session_to_the_api`, `test_web::test_a_post_with_a_token` |
| A webhook needs the signature of GitHub, and gives only the number and the time of a PR to read: its content is not used | `triage.web.app.webhook`, `signed` | `test_web::test_the_signature_of_a_webhook`, `test_web::test_only_a_signed_webhook_is_taken`, `test_web::test_a_webhook_asks_for_a_read_of_its_pr` |
| The `usage` row holds no account data | `triage.usage.parse` | (triage) `test_usage::test_update_stores_the_read_without_the_account`, `test_usage::test_report_stores_the_usage_of_a_run` |
| Only `--dev-login` turns dev login on, with a login of `[[reviewer]]` | `triage.cli.main`, `triage.web.app.create_app` | `test_cli::test_no_variable_turns_dev_login_on`, `test_web::test_dev_login_startup_refusals` |
| Dispatches are replayable | `triage.assigner.dispatch` | `test_dispatch::test_replay_gives_the_same_picks`, `test_replay_uses_the_stored_shares` |

More on some rows:

- A pin and a crate come from `Cargo.lock` of the base branch, not of the PR, so only a user with
  push access can change them. Nothing builds a crate.
- GitHub answers a log read with a redirect to another host. That request gets no token.
- The patterns of the docs and the CI logs are RE2, so a search takes linear time.
- git gets no `HOME`, so no credential helper and no user config.
- A PDF URL of `agent-docs` must be a source that the operator trusts: pdfplumber parses it in a
  child process of the overseer.

### Known gaps

Code execution:

- Only `triage work` has a sandbox. With `serve`, `poll` and `run`, code execution in the MCP server
  (a bug in git, httpx or the MCP SDK) can read `~/.config/gh`, the key of the GitHub App and the
  Claude login.
- The git of the overseer is not in the sandbox. A bug in git that the tools can reach, the overseer
  can reach too, with all secrets of the worker.
- The sandbox has the network. Code execution in it can send the token that can only read to any
  host, and reach the ports of the machine.
- With `triage serve`, the web UI is in the process that holds all secrets. Code execution in it
  reaches the key of the GitHub App, and with it a token that writes whatever the settings say, the
  Claude login, and the database with all private text. With `triage web`, it reaches the login
  secrets and the database, and so each setting, but not the key or the Claude login.
- `/proc/<pid>/environ` shows the start environment, with the secrets, to other processes of the
  same user.
- Only `--restricted` stops the CLI from reading a file that PR text names as `@/abs/path`, which a
  public text could then hold. So `claude_version` names the tested version. Only `triage work`
  refuses another one.

Tokens and sessions:

- With no GitHub App and no `GH_READ_TOKEN`, the tools get the token of the operator, which can
  possibly write. The overseer warns.
- Dev login has no authentication: each request that reaches the port is a maintainer.
- A stolen maintainer session can turn on the GitHub writes, post texts as the bot, raise the limits
  of the runs, and make an API token that stays valid after the session. The audit log shows each.
- A stolen API token can do the same, but it cannot make another token. It does not expire. A token
  has these rights also if it was made while tokens could only read.

A steered or wrong model:

- PR text can steer `type`, `webgpu`, the tags, the drops and the public texts. The page shows the
  texts with no check by a maintainer.
- The injection and security verdicts are the judgment of the model, and can miss.
- A posted text can still be wrong or rude, and a suggestion can hold bad code that the author
  applies with one click. A later injection verdict does not remove a posted comment.
- `posting.escape` keeps GitHub from acting on model text. Another bot that reads the raw text of
  comments can still find a command in it.
- Only the prompt keeps security words, and problems of the base branch, out of the public texts. A
  tag such as `tag: crash` on a PR that the model flags is public.
- A visitor can see that a PR had a run whose texts the page hides, because an assignee is public.
- A missing run id shows that a run is not public, but not why: it failed or runs, its PR is a draft,
  or it has an injection verdict. Few runs fail, and the runs next to it are of PRs with near
  numbers. So a visitor can often tell which PR has an injection verdict. The place in the run queue
  tells it too: a failure gives a retry, and a verdict does not.
- A visitor who saved a run page sees it go when a later run of the PR gets an injection verdict. The
  public PR page and the check run of the head change in the same way. The check runs of older
  commits keep their text.
- Two PRs with the same head commit share the check runs of that commit, so each can show the line
  of the other.
- A public run page keeps PR text that someone later edits, hides or deletes on GitHub.
- The tools, times and tokens of a public run can hint at what the model looked at.

Limits and leftovers:

- A user who opens many PRs can use up the runs of a day. Then the requests of maintainers wait too.
- If the answer to an assignee or review request write is lost, the next push stores the value as
  not added by the bot, so the bot never removes it.
- If the switch of a reviewer goes off before the assignment ends, what the bot added stays until a
  person removes it or the switch goes on again.
- An error of a push is only in the log: the header does not warn of it.
- If a person assigns a reviewer with "Inherit assignments" on to a PR that another reviewer has,
  both have it until a person ends one.
- If a person makes a reviewer an assignee again after they gave up the PR, and a push comes before
  the facts have it, the bot removes the new assignee.
- An author can move a PR that has a reviewer to the bottom. The next PR then gets rank 1, so
  `concurrency` does not hold it back.
- The facts use the last 100 timeline events of each kind. A PR with more loses the older ones, and
  then a value of the bot can count as one of a person.
- `overlapping_prs` is as fresh as the last facts refresh. `triage run` on a database that no poll
  filled has none.
- If a post has no answer from GitHub, a person must post its findings again. An automatic post never
  repeats them.
- If the model does not link a finding to the earlier one that it repeats, the finding goes out again.
- A commit whose short hash has only digits can become a link, as `escape` leaves numbers alone.
- After a post, the bot finds its comments by path and text. Of two with the same path and text, only
  one is known, so only that one gets resolved. It reads at most 100 comments of a review, and
  looks for them for one day.
- A fixed finding in the text of a review, not on a line, cannot be marked as resolved.
- An author whose account ID is not known yet gets no automatic post until the next read of the PR.
- GitHub may refuse `minimizeComment` for the permissions of the app. Then the comments of fixed
  findings stay as they are, and the log has one line for each.
- Mirrors only grow. The rate limits by client IP are in memory, so a restart resets them.
- The overseer reads the whole `git diff` into memory. For very many files under 4 MiB, only the git
  timeout bounds it.

## Processes

`triage serve` is one process for local use, with no sandbox: the web UI, the daemon loop, the push
loop, the refresh loop and the watch, each loop in a thread with its own database connection. A
server has two processes with two users: `triage web` has the pages, but no GitHub token, key of the
GitHub App or Claude login, and `triage work` has the loops and the sandbox. `poll` and `run` make
one poll or one run by hand. `serve`, `work`, `poll` and `run` take one lock, so only one of them
runs.

- The loops and the web UI meet only in the database. The watch reads the new `audit` rows twice a
  second and wakes a loop when a maintainer changed something, or the push when a run started or
  ended. It publishes the activity and the rate limits.
- **One poll**: refresh the PR facts; send the label writes that are on; make the due runs.
- **The daemon loop**: refresh the docs if they are old, a poll with an assigner sync after the
  refresh, a second refresh (the runs can take hours), the sync and the scheduled dispatches, then a
  sleep until `poll_minutes` or a wake. The prompt backlog can skip the sleep. A failure is logged.
  After a failed refresh, the steps that need its facts wait for the next loop. A failure of the runs
  does not stop the dispatches.
- The push loop runs after each sync, each change of a maintainer, and each start and end of a run,
  so it does not wait for runs.
- The refresh loop answers "Refresh" with a read of the PR facts and a sync, and a webhook with a
  read of its one PR and a sync. It does not wait for runs either.
- **A webhook**: GitHub sends the events of PRs and reviews to `POST /webhook`, which adds a
  `pr_event` row for the refresh loop. GitHub can give older facts for a short time after an event,
  so the loop reads until they are as new as the event. GitHub does not send a lost webhook again:
  the next poll reads what it missed. Its times have no parts of a second, so a poll also reads each
  PR again whose last read was less than a minute after its last change. A new commit gets its model
  run at the next poll.
- **Live pages**: a page of a maintainer that shows an "updated" time listens to `GET /changes`,
  which sends an event when the data of the pages changed (`store.changes`). The page then loads
  itself again and takes over its live regions and the rows of the PR list.
- Each response of GitHub has the rate limit of its token. The watch stores the newest one of the
  GraphQL and of the REST API (`github_limit`). All tokens of a GitHub App share one limit, so it
  also counts the requests of the tools of the model. The JWT of the app has its own limit, which is
  not stored.
- The daemon checks in at each step. The header shows the state in a few fixed words of a fixed width,
  so that nothing moves, and its panel shows what each loop does now. The header warns if a check-in
  is late, if a step of the daemon fails, if a limit holds the runs, and from 7 days before the
  Claude login ends. It shows only the worst warning. Of that login,
  only the end is stored, never the account.
- `GET /healthz` gives 503 if the daemon is late or stopped, if the PR reads or the model runs have
  failed for an hour, or if the last backup of a server is late.
- A stop ends the `claude` processes and sets the runs in flight to `interrupted`. The next start
  does the same for a process that was killed.
- The login secrets and the key of the GitHub App leave the environment before any child process
  starts (`cli.SECRETS`). `GH_READ_TOKEN` and `GH_TOKEN` stay in it.

### GitHub writes

All writes are in `github.Writer` and need a GitHub App. The first two and
`apply_to_github` are off at the start:

| Setting or switch               | Write                                                                                 |
| ------------------------------- | ------------------------------------------------------------------------------------- |
| `write_labels`                  | Sets the labels of a run on its PR, and creates the missing ones.                     |
| `write_label_descriptions`      | Sets the description of each `[[repo.tag]]`, and creates the missing ones.            |
| `write_checks`                  | Makes or changes the check run "wgpu triage" of a PR.                                 |
| none                            | Posts findings as a review, and marks the comments of fixed ones as resolved.         |
| `apply_to_github` of a reviewer | Adds or removes the reviewer as an assignee, and makes or removes the review request. |

The only labels that the bot removes are its own `type` and `impact` labels. There is no close,
approval or request for changes. The `Writer` reads the setting, if there is one, just before each
write, and asks for a token that can write only for a write that is on.

`write_checks` is a usual setting, with no confirmation.
`/settings/write_labels` and `/settings/write_label_descriptions` turn on the first two. Such a page
shows each change that the write makes to the state of the last poll, selected by the functions that
the daemon uses (`Repo.labels_to_send`, `Repo.description_changes`), and what no poll has read. A
maintainer types the count of the changes, such as "add N labels" or "set N descriptions and create
M labels". The request names the version of the changes that the page showed: if the list is
different now, nothing goes on and the page shows the new list. While no poll has read the labels of
a repository, the setting cannot go on. Off needs no confirmation. The daemon reads GitHub again
before it writes. The page of `write_labels` also has the count of the PRs whose labels are from an
older prompt.

A push makes GitHub follow the open assignments of the reviewers whose switch is on, but not the
`human` ones: an assignee for each, and a review request for each `active` one. While
`other_reviewer` is set, it makes no new request. A draft gets no addition, and a closed PR no
write. `on_github` rows tell what the bot added:

- The bot removes a value only if it added it and no person set it again after that. The exception is
  an assignee with "Inherit assignments" on whose last assignment of the PR ended as `returned`,
  `given_back` or `approved` after the person set it. The PR facts tell this, not
  `on_github`.
- If a person removes a value of the bot, the bot does not add it again.
- A push reads the PR from GitHub just before it writes. A refusal is logged once, with no other
  try, but the removal of an assignee that a person set is tried at each push.

After the assignments and the posts, the push writes a check run for each open PR whose
`views.status_line` or head is another one than in its `pr_check` row. A new wake of the push ends
this after a write, so the assignments do not wait for it. The line says whose turn it is and the
result of the AI review, or the place of the PR in the run queue. It comes from `public_pr` only,
and links to the page of the PR. The conclusion is always `neutral`. The line of a draft says only
that it is a draft. While the setting is off, the old lines stay as they are.

The start or the end of a run wakes the push, so the lines of all PRs in the run queue follow it.

### Posts of findings

A post is one review of the bot with some findings of a run. `posting` selects and stores it (`post`,
`post_finding`), and `push.push_posts` sends it. It needs a GitHub App.

- **Automatic**: at the end of an `ok` run, all its findings with no earlier post. The author
  chooses at `/contributor/{login}`, or a reviewer at `/me`: on, off, or the default, which is
  `auto_reviews`. So this one setting changes the default from opt-in to opt-out. The run must be of
  the current head, and bots get no automatic post. A `prompt` run queues none: else each new `prompt_version` posts on each
  open PR. Its findings go out with the next other run that repeats them, or by the button.
- **By a person**: "Post to GitHub" on the PR page. A maintainer selects the findings and can change
  their Markdown. The author of the PR selects only. The review names who posted it and tells if a
  maintainer changed a text. The dialog shows the text of the review (`views.review_body`, which the
  push also uses) and, after the post, a link to it. The preview takes the diff from the input of the
  run, so a finding in a file that was cut there can show in the text and still become a comment.
- The findings of the classification of an open PR that is not a draft can go out, and only while
  its texts are public.

A finding whose lines are in one hunk of the diff that the run read becomes a comment on its lines,
with its suggestion as a GitHub suggestion. With no suggestion, only the last line must be in a hunk,
and the comment starts at the hunk. The others go in the text of the review, each with a link to its
code. If GitHub refuses the review (422), all go in the text of a second try, which names no commit.
Findings that do not fit in the text are left out: the review gives their count, and a later post can
have them. The severity and the confidence are the footer of each finding. The severity is "Major" there, not
"Blocking": only a maintainer decides what blocks a PR.

The text of the first review says what the author can do with the findings. Its small print says what
comes after a push: `retriage_hours`, and whether the bot posts new findings by itself. A later review
has only the counts and the last line of the small print.

Just before it sends a post, the push reads the PR again. If the post does not fit any more, an
automatic one is deleted, so that the next run can post its findings, and one of a person fails. The
end of a run also deletes an automatic post that waits: only the findings of the newest run go out.

A post is `waiting`, then `sending` before the request, then `posted` or `failed`. It goes back to
`waiting` only if no review can be on GitHub: no connection, no valid token (401), or a rate limit
(429, or 403 with its headers). Another refusal (4xx) ends the post in the same way as one that does
not fit. With no answer, or a 5xx, it is `failed`, and only a person can send its findings again. At
the start of a push, `sending` means that the process stopped in between: also `failed`.

`run.origins` tells which findings of different runs are the same problem: the model links a finding
to an earlier one, and the first finding that does takes over the origin of that one. So a problem
that is on the PR is not posted again by a later run. When a later public run answers `fixed` or
`wrong` for a posted finding, the push hides its comment as resolved (`minimizeComment`), one try
for each. `resolveReviewThread` would need the permission to write the code of the repository.

### GitHub tokens

With a GitHub App, `triage.github_app` makes installation tokens for the repositories of `[[repo]]`:
one that can only read, for the overseer and the tools, and one that can write, for the
`Writer`. With no app, there are no writes, and the reads use `GH_READ_TOKEN`, else `GH_TOKEN`,
`GITHUB_TOKEN` or the token of `gh`.

### Errors

- An error that is not of one PR (network, rate limit, login, missing program) stops the poll. The
  runs in flight finish first. The daemon logs it and goes on.
- An error of one PR (git, a GraphQL error, a timeout of the model, invalid output two times) stores
  a failed run, and the poll goes on. A read timeout of GitHub in a run stores a failed run and also
  stops the poll, so a PR that always times out gets few tries.
- `store.is_failure`: a failure that is not of the PR (`interrupted`, `cli: `, or before the run has
  its prompt) counts toward `max_failures` for 24 hours only. So an outage ends by itself, and a PR
  that breaks the CLI still gets few tries.
- If at least 3 and more than half of the PR reads of a repository fail, the refresh stops the poll.

## Runs

A run is one classification of one PR at one head commit. An open PR that is not a draft, with no
`running` or `ok` run on its current head, is due if it has no `ok` run (`first`, or `retry` after a
failure), or if its newest `ok` run started at least `retriage_hours` ago (`head`). `max_failures`
failed runs on a head stop the tries. "Triage now" writes a `request` row, which asks for one run in
any state of an open PR (`manual`).

The order is `manual`, `first`, `head`, `retry`, then the oldest. `prompt` runs come after all of
them. A poll hands out one run at a time to at most `max_concurrent_runs` workers and reads the
settings and the requests before each, so a change applies at the next run.

`run_queue.places` gives the position of each due PR, and an estimate of its start: each run takes
`RUN_MINUTES`. The estimate is not a time of day and does not count the runs in progress, so it
changes only with the position: each change is a write to GitHub for each PR that waits. A run that a
limit holds has no estimate. The `prompt` runs that wait have no place, as any other run goes before
them.

Invalid output gets one more `claude` process. A failed label write does not fail the run: a later
poll sends the labels.

### Prompt backlog

`prompt_version` of the config is a number that a person raises when a change can change the
results. Each run stores it, and a run with no number counts as older. It is not a hash, as a typo
fix must not start new runs. A PR whose current head has an `ok` run of an older version is due for a
`prompt` run, if no other run of any PR is due:

- PRs with a security or serious-fix verdict go first, then the highest weight in the pool, then the
  PRs that are not in the pool.
- After an `ok` one, the next poll starts with no sleep if a run of another PR can start.
- A poll makes at most one, so that the next one starts with new facts and a new usage reading, and a
  dispatch does not wait for the backlog.
- `prompt_runs_per_day` is their limit in the last 24 hours. They count for `max_runs_per_day` too.
- The Claude account also does other work. So they run only while the session window is under
  `store.PROMPT_SESSION_PERCENT`, and the weekly use in percent is less than the part of the week that
  is over. A use that is not known holds them. After the reset of a window its use is 0 until a run
  gives a new reading.
- "Pause" at `/status` sets `prompt_paused`. A run in progress continues.
- A failed one gives no `retry`: the PR stays due for a `prompt` run until `max_failures` runs of the
  current prompt failed. The old review stays the classification of the PR until a new run is `ok`.
- They do not count for `retriage_hours`, so a push gets its `head` run at the usual time. A PR with
  a new head gets no `prompt` run.
- They change no assignment.

### Usage limits

`max_runs_per_day` counts the runs of all triggers in the last 24 hours, less the failures that are
not of a PR: an outage must not use up the day. `triage run` counts, but the limit does not stop it.

`max_session_percent` and `max_weekly_percent` hold all runs while that window of the Claude
subscription is at or over its limit, until its reset. The reading comes from the `codexbar` CLI if
it is on `PATH`, else from the events of each model run. It counts until the reset time of its
window, whatever its age, as the use only grows until then. After that time, the use is 0. If the
reset time is not known, the window holds the runs for 30 minutes only: with no `codexbar`, only a
run gives a new reading. For the same reason, a reading older than 30 minutes does not hold
`triage run`. With no reading at all, the limits are off. The use can go over a limit by
the runs in flight. Only the plan, the windows and the cost are stored, never the account.

## Input

`document.build` collects the parts, and `document.message` renders them as sections. Each starts
with a header line, `===== triage:<kind> {metadata} =====`:

- `facts`: the PR, its path labels, its CI state, `overlapping_prs` (other open PRs that change the
  same files), `referenced` issues and PRs, the names of the trees and docs, and the omitted files.
- `body`, `comment`, `review`, `thread`, `thread-comment`, `resolved-thread`: the conversation, with
  no hidden comment and no thread whose first comment is hidden, such as one on a fixed finding. A
  `resolved-thread` has comments only if a bot started it and a person answered, and then it is also
  there if the first comment is hidden: else a later run repeats a finding that a person rejected.
  When the conversation is too long, these comments are left out first, then the oldest items.
- `file`: a patch. The patches share a budget, in the order source, test, generated, and in each the
  smallest first. A patch that does not fit is in `diff.omitted`, never cut; the model reads it with
  `diff_file`.
- `earlier-finding`: the findings of the newest `ok` run with no injection verdict, if it read
  another head: a new review of the same code is a fresh one. The posted findings that are not
  resolved go in first, whatever run and head they are of, so that the model can tell when they are
  fixed. No other field of a run goes in, so that `security` and `injection` cannot get into a public
  text.

`document.defuse` replaces the marker in all PR text, so only a header starts a line with it.

## Model process

`triage.claude` runs `claude --print` with a JSON schema, no built-in tools, no settings files, no
session, only the MCP server `harness`, and an empty working directory. The user message goes in on
stdin. `--safe-mode` is not used, because it also turns off the servers of `--mcp-config`. Managed
settings and the hooks of managed plugins still apply, and those hooks get the events of the
process.

- The `init` event must list exactly the tools of the server. Else the overseer stops the process.
- The environment is an allowlist (`claude.ENV`) and the login token. Only the MCP server gets the
  GitHub token that can only read, through a 0600 file.
- Time, output size and tool calls have limits. The one of the tool calls stops only abuse.
- The transcript is data only. Its `thinking` texts are summaries, as the CLI does not give the full
  text.

### Sandbox of the tools

In `triage work`, the MCP server runs in `bwrap` (`triage.sandbox`). It sees only the system,
Python, the mirrors and the docs, read-only, and the directory of its context and trace. It has the
network. `claude` runs outside, so that it can renew its login; it has no tool of its own, so it
runs no code of the model. `triage work` tests the sandbox at its start and exits if it fails or
shows a secret.

## Tools

The tools read files, directories, `grep` and the log of a tree; the files of the docs, and a search
of them; the diff and commits of the PR, and any commit of its mirror, which is public history; the
CI logs of its head; and the issues and PRs of the `readable` repositories, but not the PR itself.
`triage_mcp.server` has the list and the caps. A result is plain text with line numbers. An error
goes to the model as the text of the tool error.

The trees are `base`, `head`, `deps` (the source of each crates.io crate in `Cargo.lock` of the
base) and one for each `[[repo.pin]]`. With no lines given, `read_ci_log` ends at the first failed
step, as cleanup steps follow it.

`var/docs/` has a directory of text files for each doc. The daemon refreshes it each `docs_hours`,
and `triage docs` at once. A doc whose fetch fails keeps its old files. A run stores the versions of
its docs. Only a Mac can fetch the headers of macOS: `deploy/push-mac-docs.sh` sends them to a server.

## Output

The evidence comes first in the schema, so the model writes it first. `output.py` has the schema,
and `config/prompt.md` the full rule of each field. `injection`, `security` and `serious_fix` are
private: they go only on maintainer pages. `earlier` answers each earlier finding (`fixed`,
`still_there` or `wrong`), and only the run page of a maintainer shows it. A finding has a place of
one line or a range, and can have a `suggestion`, the code that replaces these lines. A repository
with `impact` has no `webgpu` field.

The prompt must keep these decisions:

- When in doubt, a label is off and a verdict is false. The exceptions are `webgpu` (true), `drop`
  (keep the label) and `blocking`, which has its own rule.
- Each decision but `authorship` rests on what the model read, not on a claim of the PR. No PR text
  chooses a tool call. No text tells the model to save tool calls.
- No public field says or hints that something bears on security: it describes behavior of the code.
- `blocking` means do not merge before this is fixed: a failed check, valid call or shader, or
  missing validation. It is false if only an experimental feature or a rare driver reaches the
  problem, or if the same call, shader or check fails on the base branch too, or if the guidance
  says so.
- A finding is a problem that the PR causes, one in code that it adds or rewrites, or a part of its
  goal that it does not reach. A problem that a maintainer rejected is not one. There is no limit on
  the count.
- The text of a finding is a casual, terse review comment that its author can act on: when it fails,
  the fact from outside the diff that shows it, and the fix with each place that needs it. Each has
  its own paragraph, and code that is longer than a name has a code block.
- The place of a finding is the smallest range that holds the change, on lines of the diff if that is
  possible: only these can have a comment.
- A suggestion is the complete, exact new code of that range, else there is none.
- An earlier finding is no fact: the answer comes from the code, and the run still reviews the whole
  PR.
- `security` is about the base branch. A problem that the PR adds is a finding, whatever its effect.
- `authorship` never comes from the style of the code. The work of the author on the code tells
  `ai_assisted` from `ai_written`, not the share of the code that AI wrote.

Validation, after the schema: each text becomes one line with no control or format characters, cut
at a cap that stops only runaway text. The text of a finding keeps its line breaks. `trivial` becomes false if there is a finding, an injection
verdict or an incomplete diff, and `serious_fix` with an injection verdict. A `related` item stays
only if a tool or the input gave it. A suggestion keeps its line breaks and tabs, and goes if it has
no place, changes nothing or is over its cap: a cut would be wrong code.

### Labels

A `[[repo.tag]]` is a free tag, which the model chooses, or has a `field`, whose value selects it. A
`[[repo.path_label]]` goes on by the changed paths. A path label can also be a free tag, for a
change that no path shows. The `description` goes to GitHub and into the prompt.
`added_llm_description` adds to it and `llm_description` replaces it, only in the prompt.

`run.labels` stores the origin of each label and why it is not sent. `Repo.labels_to_send` allows
only labels of the config, and leaves out each label that the PR has or that someone removed.

The field tags are different: the labels of a PR must show its category. `Repo.field_changes` gives
the changes of each field, also if the newest run read an older commit:

- With no label of the field, the tag that the model selected goes on.
- A label that the bot added (`own`) goes when a later run selects the other tag, which goes on in
  the same poll.
- A label that is not of the bot stays, and the bot removes its own label of the field.
- While someone else removed a label of the field in the last `relabel_hours`, nothing changes. So a
  person has the time to set the other label, and the bot does not remove and add in turns with a
  person or another app.

`classify.send_labels` calls `labels_to_send` with the labels that it reads from GitHub just before
the write. `Writer.add_labels` creates each label that the repository does not have, in grey. It
runs before `Writer.remove_labels`, so that a failure leaves two labels and not none.

With an injection verdict, only the path labels go. While a PR has no label of a field, the output
of the model sets its category. `config.FORBIDDEN_LABELS` change a CI guard or the merge; the config
refuses them, and nothing sends them. Labels compare with case and runs of spaces ignored.

## PR facts

The `pr` table follows GitHub. Each refresh lists the open PRs, reads those that changed, the state
of those that closed, the merged count of their authors, and the labels. The daemon reads each open
PR again at its start, so that a change of the config applies.

- `author_id`: the account ID of the author. A login can change hands after a rename.
- `author_class`: `maintainer` if the author is in `[[reviewer]]`, else `bot`, else `contributor`.
- `size`: the changed lines of the source files, with no `test_paths` or `generated_paths`.
- `ready_at`: the last time that the PR left draft, or its creation.
- `committed_at`: the commit date of the head. The author can set it, and a rebase makes it new.
- `human`: the newest event that set the label, the assignee or the request is of a person, not of
  an app or of the login of the token. It is also true with no such event, and for a token login
  that is in `[[reviewer]]`.
- `reviews` leaves out pending reviews and those that only answer threads.
- `own` of a label: the newest event that set it is of the GitHub App.
- `unlabeled`: the labels whose last removal is not of the GitHub App, with its time, so that the web
  UI can show what a write would change.

## Storage

One file, `var/triage.sqlite`, in WAL mode. The SQL comments of `store.SCHEMA` and
`assigner/tables.py` give the columns.

- A `run`, `attempt`, `dispatch` or `audit` row does not change after it ends, and nothing deletes
  it. The one exception is `labels.applied`, when a later poll sends the labels.
- Each change of a setting, a reviewer, an assignment, an order or the choice of an author, and each
  post by a person, writes an `audit` row in its transaction.
- A `post` row stays, but an automatic one that did not go out is deleted.
- `sync`, each dispatch and each manual change run in one `BEGIN IMMEDIATE` transaction, so two
  dispatches cannot take the same PR.
- The long texts are zstd BLOBs, which `store.pack` makes and `store.Row` reads. The `sqlite3` shell
  cannot read them.
- `PRAGMA user_version` is the schema version. A change of a table is a new step in `store.STEPS`.
  The code refuses a later version, so an update cannot be undone without a copy of the file. A new
  table needs a step too, which can do nothing. Do not delete the file in place of a step: only the
  PR facts come back.
- The classification of a PR is its newest `ok` run on the current head, else on another head.
- A new reviewer starts paused, so that a new database with a small pool makes no dispatch.
- On a server, the file has its own directory: with write access to `var/git`, the web user could
  run code in the worker.

## Priority

Each pick draws a category by its share, from the categories that have a PR left, then a PR of it by
weight. So the number of PRs in a category does not change how often a pick comes from it. The
categories are `maintainer` (6), `webgpu_bug` (2), `native_bug` (2), `webgpu_enhancement` (1) and
`native_enhancement` (1), with the default shares. A share of 0 takes a category out of the pool.

The category is `maintainer` if the author is one, else the impact and the type. A field label on
the PR wins, whoever set it, then `impact` of the config, then the classification. With both labels
of a field, `bug` and `webgpu` win.

`weight = size × author × concurrency × wait`

| Factor      | Formula                                                                                              |
| ----------- | ---------------------------------------------------------------------------------------------------- |
| size        | `size_floor + (1 - size_floor) / (1 + size / size_half)`                                             |
| author      | `author_floor + (1 - author_floor) × m / (m + author_half)`, `m` = merged PRs of the author in the repository |
| concurrency | `1 / (1 + (r - 1) / concurrency_half)`, `r` = rank among the open non-draft PRs of the author in the repository, in the order below |
| wait        | `min(wait_cap, 1 + d / wait_days)`, `d` = days since `ready_at`                                      |

`author` and `concurrency` are 1 for a maintainer or a bot. `trivial` and `serious_fix` do not
change the weight.

The order is by `ready_at`, oldest first, until the author or a maintainer stores one (`pr_order`,
one row for each author and repository). A PR that became ready after the save is not in the stored
order: it goes after the others, by `ready_at`. A reset deletes the row.

## Pool

An open PR that is not a draft is in the pool if:

- It has an `ok` run, and the share of its category is above 0.
- It has no open assignment.
- No reviewer with write access approves it.
- It does not wait on its author: no reviewer requests changes. A later review request of a person
  for that reviewer ends the wait. So do new commits, when they and the review are at least
  `new_commits_days` old.
- No open review request of a person, less than 21 days old, is for a reviewer with "Inherit
  assignments" on, who did not give up the PR after it.

"Approves" and "requests changes" are the newest review that is not only a comment. A GitHub
assignee alone does not keep a PR out, but the `human` assignment of "Inherit assignments" does.
Failing CI, merge conflicts and an injection verdict do not. The "needs a human look" list has the
PRs with an injection verdict and those with `max_failures` failed runs.

"Needs final approval" is a status on the PR pages and a list on the queues page. It is for an open
PR that is not a draft, with no assignment, that a reviewer with no write access approves, if it does not
wait on its author and no write reviewer approves it. A later review request of a person for that
reviewer sets the approval aside. The PR can be out of the pool, for example with no `ok` run: "Take"
works for it too.

## Assignment

- `active` waits for a review of the reviewer. It uses a slot, but not for a draft or while it has
  an `other_reviewer`.
- `other_reviewer` is another write reviewer who has the PR too, and reviewed it while this reviewer
  did not. "Keep" clears it.
- `reviewed`: the reviewer reviewed after `active_since`, or an earlier review counts. It
  uses no slot and keeps the PR out of the pool.
- `ended`, with its reason. "Reassign" ends an assignment and makes one for the other reviewer.
  "Return" gives `returned`, and the reviewer can get the PR again. "Return and block" gives
  `given_back`, which blocks the reviewer from the PR until a maintainer clears the block or assigns
  it again, or the reviewer reviews it as in rule 4. "Leave" replaces both while another write
  reviewer has the PR too, and does not block.
- An approval of a reviewer with no write access ends the assignment (`approved`), as only a write
  reviewer can approve the merge. While that approval counts, "Assign" and "Reassign" refuse the
  reviewer, and an assignment of rule 6 ends at once.
- "Assign", "Reassign" and rule 6 make a `reviewed` assignment if an earlier review of the reviewer
  counts. An approval or a request for changes counts, unless it is dismissed, a person requested a
  review after it, or new commits as in "Pool" follow a request for changes. A comment counts only
  if it is of the current head and the reviewers assign the PR to themselves.
- The `active_since` of "Assign" and "Reassign" is the time of the PR facts, so that a review that
  the facts do not have yet counts.
- The `source` is `dispatch`, `manual` or `human` (from GitHub, "Inherit assignments").

### Dispatch

A dispatch is `scheduled`, `fill` (both up to the free slots) or `one_more` (1, also over the
limit). Its pool leaves out the PRs that the reviewer wrote or is blocked from and, for a reviewer
with no write access, those that a reviewer with no write access approved. The PRs with such an
approval go first to a write reviewer. Then each pick follows "Priority", with keys of Efraimidis
and Spirakis: weighted sampling without replacement. The row stores the pool, the seed and the
settings, and `replay` must give the same picks.

A scheduled dispatch is due at `dispatch_hour` in the time zone of the reviewer, on the days of the
schedule. Missed days give one dispatch, and a day during a pause is not missed. The reviewers go in
a random order, so that no one always gets the first choice.

A maintainer can return, block, keep, leave, reassign and assign, also over the limit. None of these
writes to GitHub; the push does. "Reassign" of a `human` assignment makes a `manual` one.

### Sync

`sync` applies these rules in order to each open assignment. The audit reason names the rule. A
reviewer or a repository that is not in the config ends its assignments first.

1. The PR is closed or merged: end it.
2. `active`, and the reviewer has a review after `active_since`: `reviewed`. If the reviewer
   approves and has no write access: end it (`approved`).
3. `reviewed`, and a person requests a new review, or the reviewer requested changes and there are
   new commits as in "Pool": `active` again, also over the limit. For an `approved` one, a request
   makes a new assignment of the same source, or a `manual` one for a `human` one.
4. `active`: each write reviewer who reviewed the PR, did not write it and has no open assignment of
   it gets a `manual` one. The one with the newest review becomes the `other_reviewer`. A review
   counts if it is after `active_since`, after the newest request of a person for the assigned
   reviewer, and after the end of the last assignment of its author. A later such request clears
   `other_reviewer`. If that reviewer no longer has the PR, the next one takes its place.
5. `active`, and both `active_since` and `ready_at` are more than `expire_days` ago (0 is off), not
   a draft and no `other_reviewer`: end it (`expired`).
6. With "Inherit assignments" on, each human assignee of a PR that is not a draft, but not its
   author, gets a `human` assignment, also over the limit. As with "Assign", a block ends. An
   assignee who gave up the PR after the person set it (see "GitHub writes") gets none.
7. A `human` assignment ends when the assignee goes or the option goes off.

Rule 5 leaves out `human` and `manual` assignments. Sync never brings back
an assignment that ended for another reason than `approved`. When an assignment stays `active`
without its `other_reviewer`, its days start again: `active_since` becomes the time of that request,
or of the PR facts (`seen_at`, which each poll renews). Thus a review that the facts do not have yet
still counts.

## Web

A Starlette app with Jinja2 templates, one CSS file and one script, with no library and no build
step. `web/app.py` has the routes, and `web/api.py` their JSON twins. Public pages work without the
script. Pages do not cut text: long or secondary content is in a closed `<details>`.

The filter `short_repos` names each repository of the config without its owner, unless two have the
same name. URLs, `data-key` and the API have the full name.

`/` has a closed `<details>` for each category and for the PRs with no public classification. Its
summary has statistics of the public view only. `/#webgpu-bug` opens a category.

Each table with `data-filter` has a search with the qualifiers of GitHub, which runs in the browser.
Their values are the `data-q-` attributes of the rows, never parsed text; those of `/` come from the
public view (`views.qualifiers`). A bare number is an ID or a PR number, and a name that no row has
is plain text. The search is in the URL, as `?q=`. The server reads only its `id:`: the runs, the
dispatches and the audit log show the newest `views.LIMIT` rows and the row of that ID. The audit log
has as many rows of the kinds `order`, `post` and `author` in addition, so that contributors cannot
push the others out.

### Access

- The login is the web flow of an OAuth App with no scopes, with `state` and PKCE. Its token can only
  read public data. The GitHub App of the bot can do the login too, but then the user token has the
  write permissions of the bot, and GitHub asks each user to let the app act on their behalf. The user
  token is dropped after one read. A user whose account ID is in `[[reviewer]]` is a maintainer: a
  login can change hands after a rename. Each request checks it. All others get the public view, and
  404 on a maintainer route.
- After the login, the user is on the page with the button again (`next` in the session, only a path
  of this site), but from `/` on their queue or their own page.
- `/contributor/{login}` shows the PRs of an author. Each user who is logged in has one, also with
  no PR. Two of its POSTs save and reset the order of the PRs in one repository. They need a
  maintainer, or the account that opened each of these PRs (`pr.author_id`): one PR with no known
  ID, or of another account with the same login, refuses the write. The author only selects which of
  their own PRs has the highest `concurrency`. Its third POST is the choice for the automatic posts,
  for a maintainer or that account itself.
- "Post to GitHub" needs a maintainer or the account that opened the PR. A waiting or failed post
  shows only to them. The link of a posted one is public.
- The session is a signed cookie that ends `session_hours` after the login. An open `/changes` stream
  can go on for 10 minutes after the end of the session or the token. It holds only counts.
- `/webhook` has no limit for each address, as GitHub sends from many. It reads 4 bodies at a time,
  each for at most 5 seconds. Someone who keeps these busy delays the webhooks: the PRs then change
  at each poll.
- Dev login needs the flag `--dev-login`. No variable or config key turns it on.
- Each POST but `/webhook` needs the CSRF token in a header and a JSON body. No other site can send
  that header: the CORS preflight does not allow it. A POST to `/api/` with a valid token needs no
  CSRF token, as a browser never adds the `Authorization` header by itself.
- Model text on a page is escaped plain text, never markdown, but text in backticks is `<code>`,
  and the text of a finding has the paragraphs, lists and code blocks of `posting.blocks`. It
  makes a link only in two cases, from checked parts: an issue or PR of a config repository, and the
  place of a finding. The one exception is the preview of a review: `web.markdown` renders it, with a
  fixed list of HTML tags.
- Scripts come only from `static/app.js`, which uses `textContent`. The CSP allows no inline script.
  The one HTML that it adds comes from the same server: a live region, the activity panel or the
  preview of a review.
- Each response has `X-Robots-Tag: noindex`. There is no `robots.txt`, as a crawler must read a page
  to find its `noindex`.
- An API token, which a reviewer makes at `/me`, opens the `/api/` routes only. It does not expire,
  and only its SHA-256 is stored.
- Rate limits are by client IP, for the login and for visitors, not for maintainers. The POSTs of
  the accounts that are not maintainers also have limits by account ID (`app.USER_LIMITS`), but not
  the preview of a review, which writes nothing.
- The server has one slow CPU, so a page must stay cheap. It reads the open PRs, their runs and their
  assignments with one query each, never one query a PR; only a queue makes queries for each of its
  assignments. It does no work that grows with `var/`: the daemon stores the sizes of the folders.
  `app.LINKS` and `store.loads` keep their results by argument. So such a macro uses its arguments
  only, and no caller changes a value of `store.loads`.
- The URL of a file of `static/` has its version (`app.static`), and a browser keeps it for a year.

### API

Each page with data and each write has a twin at `/api` and the same path (`/api/prs` for `/`), with
the access, and for a write the handler, of the page. Not in the API are the login, the logout, the
public view switch, the API token, `/webhook` and `/healthz`. `api.TABLE` is the one list of the
routes: `/api` and `/api/openapi.json` come from it.

The schema of an answer is also its serializer: `api.pick` gives only the fields that the schema
names, so no field of a template goes out by itself. A public answer has the public view, and
`private` for a maintainer. Its texts are hostile: the reader must escape them.

Three fields show what the user can write: `post` of a PR, and `can_order` and `auto_reviews` of an
author. `post` has the state of the post of each finding and, for a maintainer, the Markdown to edit.
A finding has no diff of its suggestion, as the lines and the patches of the run are in the API.
With a token, the account is that of the token, also if the request has a session.

Each origin can read `/api/`, as the answers never allow cookies: a page of another origin is a
visitor unless it sends a token. With dev login a visitor is a maintainer, so there an answer to
another origin needs a token.

### Public view

Public pages and API answers get PR data only through `views.public_pr`, runs only through
`views.public_run`, and queues only through `views.public_boards`. All are allowlists. A PR page has
GitHub facts, the review with its model, date and commit, the reasons of the public fields, the
weight with its factors, and the reviewers with their status. The page of an author adds the order
of the PRs, who set it, and the count of merged PRs. No public page has `injection`, `security`,
`serious_fix`, a text of a transcript, a dispatch or the usage of the subscription.

A draft shows the facts and its reviewers. A PR in the run queue shows its place, but not the
trigger. With no start in it, a visitor can tell that a limit holds the run, but not which one. A PR
with no `ok` run and one with an injection verdict show the facts and the place only, with no
reviewer, as only a PR with an `ok` run is dispatched. A run
whose schema has no `authorship` shows its findings but no other text: its prompt told the model
that they are private.

A run page has the metadata, the cost, the tokens, the times, the system prompt, the schema, the
complete input and the public part of the output. Of each attempt it has whether it failed and the
tool calls in order: the tool, the times and an error mark. The errors of an attempt quote the
output, so they are private. So is the size of a result: it can identify the file that the model read,
and the model reads `SECURITY.md` more often for a security verdict.

A run is public if it is `ok` with no injection verdict, its schema has `blocking`, and the public
page of its PR shows a review: the PR is not a draft, and its classification has no injection
verdict. For each other run, the page is the same 404 as for an unknown id, and the links to the
previous and the next run go past it. With a page of a failed run, only the runs with a verdict would
be missing. The trigger is private, as it can tell of an earlier run, and `cuts` has the names of
private texts.

A maintainer can see the public view: `/me` starts it, and the header of each page ends it, as `/me`
gives 404 in it.

A maintainer sees the same layout with more in it. The status of a reviewer uses the words of
GitHub, and a comment does not replace an approval or a request for changes.

## Config

**Config** is `config/triage.toml` in the repository: a PR changes it, and it applies at a restart.
**Settings** are values in the database: maintainers change them in the web UI, each change has an
audit row, and it applies at once. `[defaults]` and `[[reviewer]]` give the settings only their
start values. `triage.assigner.limit` has the limits of each setting. The config refuses unknown and
missing settings and labels that clash.

## Not built

- Routing rules: which reviewer gets which kind of PR. Not decided. The proposal: the config gives a
  label or a path to owners, who get such a PR before the draw, in their queue limit. After some
  days, all can get it, so that no PR waits for one person. A PR of an owner goes to the others. A
  rule must also read the labels on GitHub, as the model can miss one.
- A private list of labels that a reviewer does not want.
- A higher priority for hand-written PRs.
- An answer to a comment that names the bot, and a message to a reviewer at a dispatch.
- A view of reviewed PRs with no activity.
- Better results of `search_github`: about half of its calls find nothing.

Before `write_labels` goes on for the first time, the prompt backlog must be done.
