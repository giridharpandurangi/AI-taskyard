# AI Taskyard

A small kit for running AI coding agents on tasks, with any AI tool or provider.
Tasks come in from the command line, a folder or email. A lead agent plans them,
worker agents do them in isolated git worktrees, and an independent verifier checks
the result before anything counts as done. What was learned is saved for next time,
and a daily log records what happened.

> **Status:** early development. Milestones M1 to M5 are built: you can add tasks from the
> command line or an inbox folder, set up AI tools as runners, and have `ai-taskyard run` take
> each task through preflight, an AI worker in its own git worktree, an evidence check, an
> independent AI verifier, your project's own tests and a close check, ending with a branch
> for you to review and merge. Crashes, rate limits, sign-in problems, stalled runs and
> restarts are handled by fixed rules. Until M6 (the orchestrator) the plan is made from the
> task itself, and most failed checks wait for you. Tested on Windows (Python 3.14 and 3.12)
> and Linux (Ubuntu 24.04 in WSL, Python 3.12).
> The design is in [SPEC.md](SPEC.md); the build order is in its section 11.

## Try it

You need Python 3.12 or newer and git. From this folder:

```sh
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Create a workspace (the folder where AI Taskyard keeps its tasks and settings,
`~/ai-taskyard-home` by default):

```sh
ai-taskyard init
```

Add a task from the command line, then look at it:

```sh
ai-taskyard add "Fix the login page" --project example-app
ai-taskyard list
ai-taskyard show T-0001
```

Or drop a text file into the inbox folder, and check the inbox once:

```sh
echo "Speed up the search page" > ~/ai-taskyard-home/inbox/search.txt
ai-taskyard run --once
ai-taskyard list
```

`example-app` is the sample project in `~/ai-taskyard-home/config.toml`. List your own
git repositories there under `[projects.NAME]`. AI Taskyard never changes your checkout: it
reads the base branch and runs your tests in a throwaway copy.

`run --once` also runs **preflight** on queued tasks, as many as there are free worker slots
(`max_workers`, 2 by default). It checks the repository, environment variables, AI tools,
daily limits and disk space, runs the project's `preflight_commands`, and runs its
`test_command` once on the base branch to record which tests already fail. That run happens
in a fresh copy where nothing is installed yet, so put any setup in `test_command` itself, for
example `npm ci && npm test`. The results go to the task's `preflight.md` (shown by
`ai-taskyard show`). A ready task moves to `planning`; one with a problem moves to
`needs_you`, with what to fix.

### Setting up AI tools

Set up your AI tools under `[runners.NAME]` in `config.toml` (replace the `<placeholders>`
with a real command-line tool and model). The tool must run without anyone at the keyboard,
already signed in: AI Taskyard never signs in or answers prompts for you. Then check
everything:

```sh
ai-taskyard doctor
```

It checks your projects, asks each AI tool for its version (no AI work is done), and warns
if the worker and verifier use the same model.

### Running tasks

`ai-taskyard run` keeps going until you press Ctrl-C; `run --once` stops when there's nothing
more to do without you. For each ready task it:

1. writes a plan from the task (its goal, your "done when" items, general steps);
2. starts the **worker** AI in a fresh git worktree on branch `ai-taskyard/T-0001`. It commits
   there and writes a progress note and a report;
3. runs the **evidence check**: a report, at least one commit, nothing in `forbidden_paths`,
   nothing that looks like a key or password. A change to `high_risk_paths` makes the task high
   risk;
4. starts the **verifier** AI in its own throwaway copy. It sees the task, the "done when"
   items and the diff, but not the worker's report, and writes a verdict on each item;
5. runs your `test_command` itself: no test may fail that wasn't already failing;
6. closes the task. High-risk work waits for your sign-off first.

A finished task leaves its branch for you to review and merge; AI Taskyard never pushes or
merges. Several tasks run side by side, up to `max_workers`. Every AI run's output is saved in
the task's `runs/` folder, with anything that looks like a secret hidden.

Write "done when" items in the task file, and the verifier checks each one:

```markdown
The upload step fails on brief network errors.

## Done when
- Upload retries up to 3 times on connection errors.
- A new test covers the retry.
```

To move a task along yourself:

```sh
ai-taskyard show T-0001       # its plan, report, verdicts, checks and history
ai-taskyard stop T-0001       # stop it now; it waits for you, worktree kept
ai-taskyard retry T-0001      # you fixed what it needed: back to the queue
ai-taskyard approve T-0002    # a task waiting for your OK joins the queue
ai-taskyard reject T-0002     # ...or doesn't
ai-taskyard signoff T-0003    # high-risk work you've reviewed can close
ai-taskyard send-back T-0003 --notes "Keep the old flag working"   # ...or goes back
ai-taskyard cancel T-0004     # give up on a task that isn't finished
ai-taskyard cleanup T-0004    # remove its worktree and branch (and any work on them)
```

`stop` works from another terminal while `run` is going: the run notices within a few seconds.

### When something goes wrong

Problems with the AI tool itself are handled the same way every time, without asking an AI:

| What happened | What AI Taskyard does |
|---------------|-----------------------|
| The tool crashed or ran past `worker_run_minutes` | Tries again once after a minute, then asks you |
| A rate limit ("too many requests") | Waits 1, 2, 4, 8, 8... minutes between tries, for up to 30 minutes |
| A sign-in, trust or permission prompt, a lost login, or the tool isn't installed | Pauses that runner for every task and asks you. AI Taskyard never signs in for you |
| A full disk (under 1 GB free) | Pauses all new work |

A **watcher** keeps an eye on every AI run. In its first 2 minutes (`worker_startup_seconds`)
a run must print something or change a file; one stuck at a prompt, or doing nothing, pauses
its runner. After that, a run with no output and no file change for 10 minutes is stalled: it
is stopped and the task waits for you. Set `startup_block_patterns` on a runner to the prompts
its tool shows, such as `["sign in", "trust this folder"]`.

When a check fails the work, what failed is saved in the task's `notes.md` for the worker's
next run. A first failed evidence check, or a first fail from the verifier, goes straight back
to the worker. Anything else waits for you for now (from M6 the orchestrator decides). A task
gets at most `max_worker_attempts` worker runs (3 by default); rate limits and sign-in problems
don't count, since the tool never got to work.

If AI Taskyard itself stops while a worker is running (Ctrl-C, a crash, a reboot), the next
`run` records the run as interrupted and puts the task back in the queue, which counts as an
attempt; checks that were cut short run again. A worktree is never thrown away.

`retry` means you've stepped in: the attempt count starts again, and any runner the task uses
is no longer paused. `doctor` and the end of `run --once` list paused runners and why.

To use another workspace, pass `--workspace PATH` or set `AI_TASKYARD_HOME`.

### Running AI Taskyard's own tests

Run the tests and the linter:

```sh
pytest
ruff check . && ruff format --check .
```

## What it will do

- Take tasks from the command line, a watched folder, or an email inbox (any IMAP provider).
- Check that everything is ready before a task starts, so agents don't waste time on setup
  problems or on test failures that were already there.
- Plan each task with a lead "orchestrator" agent running on the strongest model you configure.
- Give each task its own worker agent in its own git worktree, so nothing touches your main checkout.
- Watch running workers and step in when they stall.
- Handle failures with clear rules: retry, re-plan, switch model, or ask you.
- Check every result with an independent verifier before it is marked done.
- Save what was learned as short facts, and look them up before the next task.
- Write a daily log of what happened and what needs you.
- Work with any AI tool or provider. Switching is a config change.

## What it won't do

- Push, merge or deploy. You stay in control of what lands.

## License

MIT. See [LICENSE](LICENSE).

## Origin

See [ORIGIN.md](ORIGIN.md).
