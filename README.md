# AI Taskyard

A small kit for running AI coding agents on tasks, with any AI tool or provider.
Tasks come in from the command line, a folder or email. A lead agent plans them,
worker agents do them in isolated git worktrees, and an independent verifier checks
the result before anything counts as done. What was learned is saved for next time,
and a daily log records what happened.

> **Status:** early development. Milestones M1 to M10, everything planned for v1, are built.
> You can add tasks from the command line, an inbox folder or a mail folder (text, Markdown,
> PDF and Word files, and emails with their attachments; an input asking for several things
> becomes one task per request), set up AI tools as runners (with ready-made presets for
> Claude Code, Codex CLI and Gemini CLI), and have `ai-taskyard run` take each task through
> preflight, a plan from a lead "orchestrator" AI, an AI worker in its own git worktree, an
> evidence check, an independent AI verifier, your project's own tests and a close check,
> ending with a branch for you to review and merge. The orchestrator also sets each task's
> risk level, answers the worker's questions, decides what to do after a failed check, checks
> in on long runs, and splits big tasks into child tasks. After each task, a "librarian" AI
> saves what it learned as short facts, which later tasks get in their prompts. Crashes, rate
> limits, sign-in problems and restarts are handled by fixed rules. `ai-taskyard status` shows
> how things stand, and a daily log records each day.
> Tested on Windows (Python 3.14 and 3.12) and Linux (Ubuntu 24.04 in WSL, Python 3.12).
> The design is in [SPEC.md](SPEC.md); the build order is in its section 11.
> [docs/how-it-works.md](docs/how-it-works.md) explains every part in detail, and
> [docs/flow.html](docs/flow.html) shows it as one diagram.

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

A new workspace folder is made yours alone: another account on the computer that could change
its settings could have commands run as you. `doctor` warns if a workspace isn't.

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

### What the inbox takes

`ai-taskyard run` checks the inbox folder every 10 seconds. It reads `.txt`, `.md` and Word
(`.docx`) files itself, and PDF files once you add the PDF add-on (`pip install
"ai-taskyard[pdf]"`; `doctor` says if it's missing). A PDF that is only a scanned image has no
text to read; it is flagged to you, like any file that can't be read, and kept with its task.
Long files are cut at 100,000 characters for the AI; the whole file is always kept.

A file can be written as a task: a `title:` in its front matter, and `## What` and
`## Done when` sections (see SPEC.md 6.14). Front matter can also set `project:`, `risk:` and
`priority:`. Any other file is plain text: its first line becomes the title.

**One input, several tasks.** A plain-text input that asks for several separate things (a
document listing three changes, say) becomes one task per request, all sharing its source id
(`S-0001`). A short AI call, the **splitter**, makes that judgement: it gets the text and
nothing else, and prints the list of requests. Text typed with `ai-taskyard add` and files
written as a task are never split. Until the splitter is done, the task waits in the queue;
`show` says so, and afterwards lists the tasks its input became. If the splitter fails twice,
gives an answer that can't be used twice, finds more than 10 requests, or its runner is paused,
the input simply stays one task, with a note saying why. Set the `splitter` role in `[roles]`
to a cheap model.

**Trust.** The inbox is trusted by default. With `trusted = false` under `[intake.folder]`,
its tasks wait for you (`ai-taskyard approve` or `reject`) and are never low risk. Their text
reaches no AI, the splitter included, before you approve it; approving an input approves
every task split from it.

**The first time the inbox is switched on**, files already in it are moved to `inbox/skipped/`
rather than all becoming tasks at once; move one back to take it in. Set
`import_existing = true` under `[intake.folder]` to take them all in instead. A workspace made
with `init` has its inbox switched on from the start.

**Health.** Every check of a source is recorded. After 3 failed checks in a row (the inbox
folder is missing, say, or a file can't be moved out of it) the source is unhealthy: `doctor`
and the end of `run --once` say so, and it is checked less often, every 20 s, 40 s and so on
up to 30 minutes, until it works again.

### Taking tasks from email

AI Taskyard can read one mail folder in any mailbox that offers IMAP. Switch it on in
`config.toml`:

```toml
[intake.email]
enabled = true
host = "imap.example.com"            # your provider's IMAP server
folder = "agent-tasks"               # the one mail folder AI Taskyard reads
allow_senders = ["you@example.com"]  # only emails from these addresses are taken
```

The login stays out of `config.toml`: put the mailbox's user name and password in the
environment variables `AI_TASKYARD_IMAP_USER` and `AI_TASKYARD_IMAP_PASSWORD` (or other names,
set with `username_env` and `password_env`). Programs AI Taskyard starts (your project's
commands, the AI tools, git) don't get these two variables. Use an app password if your provider
offers them;
signing in through a browser (OAuth) isn't supported. Then run `ai-taskyard doctor`, which logs
in and opens the folder.

- `ai-taskyard run` checks the folder every 5 minutes over an encrypted connection (TLS, port
  993 unless you set `port`), and the server's certificate must check out. The folder is
  opened read-only: AI Taskyard never changes, moves or marks your email, and remembers
  which emails it has taken.
- Emails from senders not in `allow_senders` are skipped, and you're told; only their sender
  and subject are downloaded. So are emails whose From line is so malformed that the address
  in it is a guess. Emails over 25 MB are skipped too.
- The subject becomes the title. Start it with a project's name in brackets, like
  `[shop] Fix the login page`, to pick the project (`Re:` and `Fwd:` are dropped).
  `project:` front matter at the top of the email also works, and with only one project in
  `config.toml` nothing is needed.
- The task's text is the email's body (its HTML turned into text, if it has no plain text),
  then each attachment the inbox could read (text, Markdown, PDF, Word) and each forwarded
  email. Attachments are read until the text reaches what a task takes (100,000 characters),
  and at most 50 of them; the task says how many weren't. The email itself is kept in the
  task's `source/` folder as an `.eml` file.
- Email is not trusted: each task waits for your approval, and no AI reads it, the splitter
  included, before you approve it. An email asking for several things is split like any input.
- **Anyone can fake a From address.** So each email task gets a note with your mail server's
  own check of the sender (the DMARC, DKIM and SPF results in its Authentication-Results
  header). Look at it in `ai-taskyard show` before you approve. If the check failed, the reason
  the task waits says so. If you set `trusted = true`, an email without a DMARC pass still
  waits for you.
- The first time email is switched on, what's already in the folder is skipped (it stays
  there); `import_existing = true` takes it in instead. At most 20 emails are taken per check,
  and the rest straight after. A login that's refused, a server that can't be reached or a
  missing folder counts as a failed check (see Health above).

**Trying it with a real mailbox** (the automated tests use a fake mail server):

1. In your mailbox, make a folder (or label) called `agent-tasks`, and an app password for
   IMAP if your provider uses them.
2. Add the `[intake.email]` section above with your provider's IMAP host and your own address
   in `allow_senders`, and set the two environment variables.
3. Run `ai-taskyard doctor`. Its Intake section should say "logged in to ...; folder
   'agent-tasks' opened read-only".
4. Run `ai-taskyard run --once`. The first time, what's already in the folder is skipped.
5. Send yourself an email titled `[your-project] Try AI Taskyard`, move it into `agent-tasks`,
   and run `ai-taskyard run --once` again. It becomes a task waiting for your approval;
   `ai-taskyard show` lists the sender check.
6. In your mail app, the email is still where you put it, and still unread.

### Setting up AI tools

Set up your AI tools under `[runners.NAME]` in `config.toml`: replace the `<placeholders>`
with a real command-line tool and model, or copy a ready-made block from [presets/](presets/)
for Claude Code, Codex CLI or Gemini CLI. Its README says what each lets the AI do, and which
systems its sandbox works on. The tool must run without anyone at the keyboard, already
signed in: AI Taskyard never signs in or answers prompts for you. Then check everything:

```sh
ai-taskyard doctor
```

It checks your projects, asks each AI tool for its version (no AI work is done), and warns
if the worker and verifier use the same model.

### Running tasks

`ai-taskyard run` keeps going until you press Ctrl-C; `run --once` stops when there's nothing
more to do without you. To have `run` start by itself and keep running, see
[Running AI Taskyard in the background](docs/running-as-a-service.md). For each ready task it:

1. asks the **orchestrator** AI for a plan: the goal, your "done when" items word for word
   (plus any it adds), the steps, and a risk level. AI Taskyard checks the plan has all of
   that; one that doesn't goes back to the orchestrator once to be fixed;
2. starts the **worker** AI in a fresh git worktree on branch `ai-taskyard/T-0001`. It commits
   there and writes a progress note and a report. If its sandbox kept it from committing,
   AI Taskyard commits the changes it left, with git hooks off, and notes that it did;
3. runs the **evidence check**: a report, at least one commit, nothing in `forbidden_paths`,
   nothing that looks like a key or password in any of the branch's commits (even one a later
   commit takes out), nothing inside `.task/` (AI Taskyard's own folder). A link or submodule
   counts as the folder it opens as. A change to `high_risk_paths` makes the task high risk. A
   change too big to read through (over 50 MB of diff) fails the check;
4. starts the **verifier** AI in its own throwaway copy. It sees the task, the "done when"
   items and the diff, but not the worker's report, and writes a verdict on each item;
5. runs your `test_command` itself: no test may fail that wasn't already failing (a failing
   run that prints over 200,000 characters fails, as not every failing test can be read).
   This runs the worker's code with your permissions, not inside the AI tool's sandbox. To
   contain it, put a sandbox or container in `test_command` itself, for example with Docker
   on Linux or macOS:
   `docker run --rm -v "$PWD":/work -w /work python:3.12 sh -c "pip install -e . && pytest"`;
6. closes the task, if its branch is still at the commit the checks looked at (if not, the
   checks run again). High-risk work waits for your sign-off first.

A finished task leaves its branch for you to review and merge; AI Taskyard never pushes or
merges. Several tasks run side by side, up to `max_workers`. Every AI run's output is saved in
the task's `runs/` folder, with anything that looks like a secret hidden, and the values of
the environment variables named in `password_env` and in a project's `required_env` (8
characters or longer). When a run ends, however it ends, everything it started is stopped
too, so no helper a test command or AI tool left behind keeps running. On Windows, a program
left in the working folder (a `node.cmd`, say) never runs in place of the real one.

Write "done when" items in the task file, and the verifier checks each one (with none, the
orchestrator writes them):

```markdown
The upload step fails on brief network errors.

## Done when
- Upload retries up to 3 times on connection errors.
- A new test covers the retry.
```

### The orchestrator

Everything that needs a judgement call waits in a **decision queue** and goes to the
orchestrator in batches: one call handles up to `decision_batch` tasks (5) from one project.
A task from a source you don't trust (an email) shares a call only with tasks from that same
source, so its text can't steer your other tasks.
It works in a throwaway copy of the project's base branch, reads the code, and writes one
decision per task. Each decision is kept in the task's `decisions.md`.

- **Plans and risk.** You can set a task's risk with `--risk low|normal|high` or `risk:` in
  its file. Otherwise the orchestrator sets it. It may raise your level but never lower it,
  and a task from an untrusted source is never low. A high-risk plan must list its risks, and
  the finished work waits for your sign-off.
- **Questions.** A worker that's unsure writes its questions and stops (that run doesn't count
  as an attempt). The orchestrator answers if it can and the worker starts again. If only you
  can answer, or after 3 rounds, the task waits for you: answer with
  `ai-taskyard answer T-0005 --text "..."` (or `--file answer.md`).
- **Failed checks.** See below.
- **Check-ins.** Every 30 minutes of a worker run, and when a run goes quiet, the orchestrator
  looks at its progress and change so far and lets it continue, restarts it with guidance, or
  stops it and hands the task to you.
- **Child tasks.** A plan may split a big task into 2 to `max_child_tasks` (3) child tasks. They
  are new tasks (T-0007, T-0008...) that run one after another, each starting from the work of
  the one before and each checked on its own. When all are done, their work is brought onto
  the parent task's branch, checked as a whole, and the parent is done. `cancel`, `stop`,
  `fail` and `retry` on the parent apply to its child tasks too. `fail` refuses while one of
  them is still under way.

### What it learns

When a task ends (done, failed or waiting for you) after an AI worked on it, the
**librarian** AI reads what happened: the plan, the report, the verdicts, the checks and the
change. It writes up to `new_facts_per_task` (5) short facts to the **knowledge base**, the
`knowledge/` folder in your workspace, one Markdown file per fact (`F-0007.md`). A fact is
something that would save the next task time, like "The test suite needs `make setup` run
first", with the evidence that showed it. If a similar fact is already there, the librarian
updates it instead of writing another. Anything that looks like a key or password is thrown
away.

New facts are **drafts**. For a task from a trusted source, the verifier's AI tool then gets
one short run to check each draft against what it checked; the ones its evidence shows become
**confirmed**. Before a task is planned, AI Taskyard looks up the facts that match its words
(tags count most), for its project or for `all` projects. The best `facts_per_lookup` (10)
go to the orchestrator and the worker, confirmed ones first and drafts marked as unconfirmed.
The list is kept in the task's `facts.md`.

Facts from a task with an untrusted source are never used until you confirm them, so a
planted "fact" can't spread. Learning never holds a task up: it runs one at a time beside the
workers, and if the librarian fails, the task is unaffected.

```sh
ai-taskyard facts list              # facts in use and drafts (--status, --project)
ai-taskyard facts show F-0007       # one fact: where it came from, whether lookups use it
ai-taskyard facts confirm F-0007    # you've checked it: lookups use it as confirmed
ai-taskyard facts retire F-0007     # it's wrong or out of date: kept, never used again
```

You can also edit a fact file by hand. `facts list` says if one can't be read.

### Moving a task along

To move a task along yourself:

```sh
ai-taskyard show T-0001       # its plan, report, verdicts, checks and history
ai-taskyard stop T-0001       # stop it now; it waits for you, worktree kept
ai-taskyard retry T-0001      # you fixed what it needed: back to the queue
ai-taskyard fail T-0001 --reason "The old API is gone"   # give up on a task that needs you
ai-taskyard answer T-0005 --text "Use the v2 API"   # answer its open question
ai-taskyard approve T-0002    # a task waiting for your OK joins the queue (split first)
ai-taskyard reject T-0002     # ...or doesn't
ai-taskyard signoff T-0003    # high-risk work you've reviewed can close
ai-taskyard send-back T-0003 --notes "Keep the old flag working"   # ...or goes back
ai-taskyard cancel T-0004     # drop a task that isn't finished, for good
ai-taskyard cleanup T-0004    # remove its worktree and branch (and any work on them)
```

`stop` works from another terminal while `run` is going: the run notices within a few seconds.
A task you `fail` is kept as failed, with any worktree, branch and logs it has, and the daily
log lists it under Failed with your `--reason`; `retry` brings it back. A cancelled task
can't come back.

### Seeing how things stand

```sh
ai-taskyard status            # one screen: what needs you, what's running, today's usage
ai-taskyard log               # today's daily log (or `log yesterday`, `log 2026-12-03`)
```

`status` says whether `run` is running and when its watcher last looked, how many tasks are in
each state, and what needs you, oldest first, with the command that moves each one along
(anything waiting over 2 days is marked). It lists the AI runs going now, with how long each
has run and when it last did something, then the health of each intake source, the decisions
waiting for the orchestrator, and today's AI runs and hours against your daily limits.

While `run` is going, it keeps a **daily log** up to date, `daily/YYYY-MM-DD.md` in your
workspace, rewritten at most once a minute. It starts with a summary:

- **Needs you:** each task, paused runner or unhealthy source waiting for you, how long it has
  waited, and what to do next;
- **Done:** each task, its branch and its check results;
- **Failed:** each task you gave up on, and why;
- **Caught early:** problems stopped by preflight, the plan check or the evidence check;
- **Sources:** each intake source's health and checks;
- **New facts:** drafts for you to review;
- **Usage:** AI runs and runtime per task and in total, against your daily limits.

Then come the day's events, in order. The summary is finalised at 23:55; anything later that
day still goes under the events. If `run` wasn't running at 23:55, it finalises that day the
next time it starts (up to 7 days back), marked as late. The log is a plain Markdown file, so
you can sync it, email it or commit it with your own tools. Text that came from a task or an
email is written so it can't add HTML, images or links whose words hide where they go.

### When something goes wrong

Problems with the AI tool itself are handled the same way every time, without asking an AI:

| What happened | What AI Taskyard does |
|---------------|-----------------------|
| The tool crashed or ran past `worker_run_minutes` | Tries again once after a minute, then asks you |
| A rate limit ("too many requests") | Waits 1, 2, 4, 8, 8... minutes between tries, for up to 30 minutes |
| A sign-in, trust or permission prompt, a lost login, or the tool isn't installed | Pauses that runner for every task and asks you. AI Taskyard never signs in for you |
| A full disk (under 1 GB free) | Pauses all new work |

Prompts, rate limits and lost logins are spotted in the last 30 lines of the tool's output,
where it prints its own messages, so a failing test that says "401 Unauthorized" earlier on
doesn't pause the runner.

A **watcher** keeps an eye on every AI run. In its first 2 minutes (`worker_startup_seconds`)
a run must print something or change a file; one stuck at a prompt, or doing nothing, pauses
its runner. After that, a worker with no output and no file change for 10 minutes is stalled:
the orchestrator decides whether it carries on, restarts or stops (a stalled verifier is
stopped and the task waits for you). Set `startup_block_patterns` on a runner to the prompts
its tool shows, such as `["sign in", "trust this folder"]`.

When a check fails the work, what failed is saved in the task's `notes.md` for the worker's
next run. A first failed evidence check, or a first fail from the verifier, goes straight back
to the worker. Anything else goes to the orchestrator, which chooses: retry with guidance,
re-plan, switch to another AI tool (`worker_fallback` in `[roles]`), or hand the task to you
with a summary and a suggested next step. A task gets at most `max_worker_attempts` worker runs
(3 by default), whatever the orchestrator says; rate limits, sign-in problems and runs that
stopped to ask a question don't count.

If the orchestrator's own run fails, it's tried once more, then its tasks wait for you. So do
tasks whose decision is unusable twice, or that wait over `decision_wait_minutes` (60) for one.

If AI Taskyard itself stops while a worker is running (Ctrl-C, a crash, a reboot), the next
`run` stops the AI tool if it's still going, records the run as interrupted and puts the
task back in the queue, which counts as an attempt; checks that were cut short run again. A
worktree is never thrown away.

`retry` means you've stepped in: the attempt count starts again, and any runner the task uses
is no longer paused. `doctor` and the end of `run --once` list paused runners and why.

To use another workspace, pass `--workspace PATH` or set `AI_TASKYARD_HOME`.

### Running AI Taskyard's own tests

Run the tests and the linter:

```sh
pytest
ruff check . && ruff format --check .
```

To add a preset for another AI tool, or another place tasks come from, see
[CONTRIBUTING.md](CONTRIBUTING.md).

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
