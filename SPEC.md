# AI Taskyard: Specification

|            |                                                                       |
|------------|-----------------------------------------------------------------------|
| Status     | **v0.9, approved by the owner on 6 December 2026.** v0.9: `ai-taskyard fail` gives up on a task that needs you, and the task is kept as `failed`; before this, no task could reach that state (5, 6.13). v0.8, after the security audit: the evidence check rejects a change that touches `.task/`, commands and AI tools that AI Taskyard starts don't get the mailbox login, and tests by code are described as running the worker's code (6.8, 6.12). v0.7: when a worker finishes with changes it didn't commit (a sandbox that keeps the AI tool inside the worktree can also keep it out of the git folder), AI Taskyard commits them on the task branch, with git hooks off (6.5, 6.8). v0.6 describes the email adapter as built: a read-only folder, a `[project]` tag in the subject, and the mail server's sender check, which holds an email that failed it for your approval (6.1); the example config gains `import_existing` and an optional `port` for email (9.3). v0.5 reads Word files with the standard library instead of python-docx, and for an untrusted source runs the splitter only after you approve the input (4, 6.1, 8). v0.4 added two optional project settings to the example config (9.3): `test_timeout_minutes` and `failed_test_patterns`. v0.3 renamed the project to AI Taskyard (working name: agent-kit). Changes need the owner's approval. |
| Date       | 6 December 2026                                                       |
| License    | MIT                                                                   |
| Visual     | `docs/flow.html` shows this whole spec as one diagram.                |

---

## 1. Goal

AI Taskyard lets one person hand tasks to AI coding agents and get them done safely and
independently:

- tasks can come from anywhere: typed text, documents (PDF, Word), email, or any other source
  through a small adapter,
- readiness checks make sure everything is in place before any agent starts,
- a lead agent plans each task,
- worker agents do the work in isolated copies of the repository,
- the result is checked by plain code and by an independent verifier before anything counts as done,
- failures are handled by clear rules instead of being left to chance,
- what was learned is saved, and checked before the next task starts,
- a daily log and a status screen show what happened and what needs you.

It must work with **any AI tool or model provider**, and must not depend on a specific
email service, company or cloud.

### What success looks like

- You hand in a task in whatever form you have it, and later find a verified branch ready to
  merge, plus an entry in the daily log.
- Nothing reaches "done" without passing a check by an agent that did not do the work.
- Workers don't waste time on problems that were already there before they started.
- When something fails, you can always see what happened, what was tried, and what to do next.
- Each finished task leaves behind facts that make the next similar task faster.
- Switching AI provider means editing config, not code.

---

## 2. Users

- **Operator (primary):** the one person who installs and runs AI Taskyard, on their own machine
  or a server they control, against their own repositories.
- **Task senders:** anyone the operator lets send tasks in. Their tasks wait for the operator's
  approval unless their source is marked trusted.
- **Contributors:** anyone adding support for another AI tool (a runner preset) or another
  task source (an intake adapter).
- **Not in v1:** teams sharing one instance with separate roles and permissions.

---

## 3. Words used in this spec

| Term | Meaning |
|------|---------|
| Task | One unit of work, e.g. "add retries to the upload step". Has an ID like `T-0012`. |
| Project | A git repository that tasks are done in. Listed in config. |
| Intake adapter | A small plug-in that turns one kind of input (typed text, a file, an email) into tasks. |
| Trusted source | An adapter you've marked as trusted. Its tasks start without waiting for approval. |
| Risk level | `low`, `normal` or `high`. Decides how much planning and sign-off a task gets. |
| Preflight | Readiness checks run in plain code before a task starts. |
| Baseline | The result of running the project's tests *before* any change, so old failures aren't blamed on the worker. |
| Orchestrator | The lead agent. Plans tasks and makes judgement calls. Runs on the strongest model available, at high effort. |
| Decision queue | The waiting line of things that need the orchestrator's judgement. It handles them in batches, one call at a time. |
| Worker | The agent that does a task. One per task. It may use its own helper sub-agents if its tool supports that. |
| Verifier | A separate agent that checks a worker's result before the task can be marked done. |
| Librarian | The agent that writes facts into the knowledge base after a task. |
| Splitter | A short, cheap AI call that splits one input into several tasks when it contains several requests. |
| Watcher | Plain code (no AI) that checks running workers every few minutes. |
| Runner | The adapter that starts an AI tool, gives it a prompt and collects the result. Every AI call goes through a runner. |
| Knowledge base (KB) | A folder of short facts learned from past tasks, checked before every new task. |
| Worktree | A separate working copy of a git repository on its own branch. Each task gets one, so agents never touch your main checkout or each other's work. |
| Front matter | A small block of `key: value` settings at the top of a Markdown file, between `---` lines. |
| Backoff | Waiting longer after each failed retry (e.g. 1 min, 2 min, 4 min), so a struggling service isn't hammered. |
| Prompt injection | Hiding instructions inside content an AI reads (an email, a document) to make it do something you didn't ask for. |

---

## 4. How a task flows

```
  anything in: typed text, PDF, Word, email, ...
                 │
                 ▼
  INTAKE ADAPTER: reads the text, keeps the original
                 │
  trusted source? ── no ──► WAIT FOR YOUR OK
                 │ yes                │ approved
                 ▼◄───────────────────┘
  SPLITTER (if one input holds several requests)
                 │
  PREFLIGHT: readiness checks + baseline tests            (plain code)
                 │
  KNOWLEDGE LOOKUP ──► ORCHESTRATOR PLANS ──► PLAN CHECK  (plain code)
                 │
                 ▼
  WORKER in its own worktree ◄─── WATCHER every 2 min     (plain code)
    startup check; questions go to the orchestrator first
                 │
                 ▼
  EVIDENCE CHECK ──► VERIFIER ──► TESTS BY CODE ──► YOUR SIGN-OFF
   (plain code)                   (plain code)      (high risk only)
                 │        any fail ──► FAILURE HANDLING (6.7)
                 ▼
  CLOSE CHECK ──► DONE: branch ready for you to merge
                 │
  LIBRARIAN ──► KNOWLEDGE BASE ──► DAILY LOG
```

| Stage | Steps |
|-------|-------|
| 1. Come in | An intake adapter reads the input, pulls out the text and keeps the original. Inputs from untrusted sources wait for your OK. Then the splitter turns multi-request inputs into several tasks. |
| 2. Get ready | Preflight checks the repo, tools, settings and limits, and records a test baseline. The knowledge base is searched. The orchestrator writes a plan, and the plan check confirms it's complete. |
| 3. Do the work | A worker does the task in its own worktree. A startup check confirms it really began. The watcher checks on it. Its questions go to the orchestrator first. |
| 4. Check | Evidence check, independent verifier, then the project's tests run by plain code. High-risk tasks also need your sign-off. The close check confirms nothing is left open. |
| 5. Finish and learn | The branch (`ai-taskyard/T-0012`) is ready for you. AI Taskyard never merges or pushes. The librarian writes facts, and the daily log records it all. |

---

## 5. Task states

| State | Meaning | Moves to |
|-------|---------|----------|
| `new` | Just captured | `awaiting_approval` (untrusted source) or `queued` |
| `awaiting_approval` | Waiting for you to approve | `queued` (approve) or `cancelled` (reject) |
| `queued` | Waiting for a free worker slot or for limits to reset | `preflight` |
| `preflight` | Readiness checks running | `planning`, `queued` (temporary problem), `needs_you` |
| `planning` | Orchestrator writing the plan, then the plan check | `working`, `needs_you` (task unclear or plan incomplete) |
| `working` | Worker running | `checking`, failure handling, `needs_you` (question only you can answer) |
| `checking` | Evidence check, verifier and tests by code | `awaiting_signoff` (high risk), `closing`, failure handling |
| `awaiting_signoff` | High-risk task passed all checks; waiting for your sign-off | `closing`, or `working` (you send it back with notes) |
| `closing` | Close check | `done`, or back to the step that's missing |
| `done` | Verified and closed; branch ready for you to merge | final |
| `needs_you` | Blocked on you: question, repeated failure, or broken setup | `queued` (after you answer or retry it), `failed` (you give up on it) or `cancelled` |
| `failed` | You decided it can't be done (`fail`); kept for history | final (`retry` puts it back in `queued`) |
| `cancelled` | Stopped by you | final |

---

## 6. Core features (v1)

### 6.1 Intake

The core of AI Taskyard only understands one thing: the standard task file (6.14). Everything
that brings tasks in is an **intake adapter**, so tasks can come from anywhere without the core
changing.

**What every adapter does:**

1. Checks its source for new input.
2. Pulls the text out. File reading is shared, so every adapter can handle every supported file
   type, including email attachments.
3. Keeps the original input in the task's `source/` folder.
4. Creates the task, then passes the text to the splitter if needed, which may turn it into
   several tasks (for an untrusted source, once you approve the input).

**Supported files in v1:**

| Type | How it is read |
|------|----------------|
| `.txt`, `.md` | Built in |
| `.pdf` | `pypdf` (optional add-on) |
| `.docx` (Word) | Built in (a `.docx` file is a zip of XML files, read with the standard library) |
| Anything else | Kept with the task, marked "not readable", and you are told |

A PDF with no text inside (a scanned image) is flagged to you. Reading scanned pages (OCR) is out
of scope for v1.

**Splitting:** if one input contains several separate requests (a document listing three
changes, a message asking for two things), the splitter makes one task per request, all linked by
the same `source_id`. The splitter is a short, cheap AI call with no tool access: text in, task
list out. Input typed on the command line is never split. For an untrusted source the splitter
runs only after you approve the input, so no AI reads untrusted text before you have; approving
the input approves every task split from it.

**Trust:** each adapter has a `trusted` setting in config. By default only the command line and
your local inbox folder are trusted. Tasks from any other source wait for your approval and start
at risk level `normal` or higher.

**First connection:** when an adapter is first switched on, anything already sitting in its
source is marked as seen and skipped, unless you set `import_existing = true`. Connecting a full
folder or mailbox never floods the queue.

**Source health:** every check of every source is recorded as OK or failed. After 3 failed
checks in a row, a "Needs you" item is raised and the source shows as unhealthy in `status` and
the daily log. The adapter keeps retrying with backoff.

**v1 adapters:**

- **Command line:** `ai-taskyard add "Title" --project NAME [--file FILE] [--risk LEVEL]`. Trusted.
- **Watched folder:** any supported file dropped into the workspace's `inbox/` folder becomes a
  task. The file is moved to `inbox/processed/` afterwards. Trusted.
- **Email (IMAP),** an optional adapter: one mail folder, opened read-only (emails are never
  changed, moved or marked), an encrypted (TLS) connection, an allowlist of senders, and login
  details read from environment variables. Not trusted. A `[project]` tag at the start of the
  subject picks the project. Each task notes the mail server's own check of the sender (DMARC,
  DKIM, SPF). An email that failed it always waits for your approval, and so does one it didn't
  confirm if you make email trusted.

**Writing a new adapter:** one Python module with a `poll()` function that returns new inputs.
File reading, splitting, trust and health tracking are all handled by the core.

### 6.2 Risk levels

Every task has a risk level: `low`, `normal` or `high`.

- **Who sets it:** you, on the task (`--risk` or `risk:` in front matter). Otherwise the
  orchestrator sets it during planning. The orchestrator may raise your level but never lower it.
- **Automatic raise:** if a worker's change touches a path listed in the project's
  `high_risk_paths` (for example deployment config or CI pipelines), the task becomes `high`.
- Tasks from untrusted sources are never `low`.

| | low | normal | high |
|---|---|---|---|
| Plan | Short: goal, "done when" list | Full plan | Full plan with a risks section |
| Evidence check, verifier, tests by code | Yes | Yes | Yes |
| Your sign-off before done | No | No | **Yes** |

Checking is never skipped at any level.

### 6.3 Preflight (readiness checks)

Preflight is **plain code, not an agent**: fast, free, and it gives the same answer every time.
It runs when a task leaves the queue, before the orchestrator spends anything on planning.

| Check | If it fails |
|-------|-------------|
| Project path exists, is a git repo, base branch exists | `needs_you` |
| Worktree can be created (disk space, no leftover worktree with the same name) | `needs_you`, with a cleanup hint |
| The runners for this task's roles are installed and respond (a quick version command) | back to `queued`; `needs_you` after 3 tries |
| Environment variables the project needs are set (names listed in project config) | `needs_you` |
| Task has a project and a non-empty description | `needs_you` |
| Daily limits leave room for this task | back to `queued` until limits reset |
| Project's own extra checks (`preflight_commands` in config) | `needs_you` |
| **Baseline:** run the project's test command on the base branch | Never blocks. Records which tests *already* fail. |

The worker and verifier are both told which tests were already failing, so nobody spends time
on problems the task didn't cause. Baselines are cached per base-branch commit, so they only
rerun when the code changes. Results go to `preflight.md` in the task folder.

**Before every worker start** (including retries), a shorter re-check runs: runners respond,
limits allow it, worktree is in place, and the **plan check** passes. The plan check confirms
`plan.md` has a goal, at least one acceptance criterion ("done when" item) and steps. An
incomplete plan starts nothing: it goes back to the orchestrator once to be fixed, then to
`needs_you`.

### 6.4 Orchestrator

- Runs on the `orchestrator` runner, which you configure with the strongest model you have, at
  high effort.
- It is called **only when a decision is needed**, which keeps cost down: planning a task,
  answering a worker's question, deciding what to do after a work failure (6.7), and periodic
  check-ins on long-running workers.
- The plan (`plan.md`) contains: the goal restated, risk level, acceptance criteria, steps,
  relevant KB facts, risks, and optionally child tasks. If the task is unclear, the orchestrator
  writes its questions instead, and the task goes to `needs_you`.
- Acceptance criteria: if the task already has them, they are kept. The orchestrator may add
  criteria but never remove yours.
- **Child tasks:** a large task can be split into child tasks that run one after another. Each
  child starts from the previous child's verified branch and is checked on its own. (Running
  children in parallel is a later version.)
- **Redirecting a worker:** most agent tools can't take new instructions mid-run, so "redirect"
  means stop the worker and restart it with extra guidance, resuming the tool's own session
  where the tool supports that.

**Decision queue:** everything that needs the orchestrator goes into a queue stored in SQLite.

- Only one orchestrator call runs at a time. It takes a batch of up to 5 items (default).
- Items for the same task are merged. For example, "worker stalled" and "check-in due" become
  one item.
- Order: worker questions and failures first (they block running work), then check-ins, then new
  plans.
- An item that waits longer than 60 minutes (default), for example because the orchestrator's
  tool is down, raises a "Needs you" item.

### 6.5 Workers

- One worker per task (or child task), in a fresh worktree on branch `ai-taskyard/T-0012`, created
  from the project's base branch.
- Its prompt includes the task, plan, acceptance criteria, preflight results and relevant facts.
  Confirmed facts come first; draft facts are clearly marked as unconfirmed.
- It writes `progress.md` as it goes and `report.md` at the end (what changed, how it was
  tested, open questions). Both go in a `.task/` folder inside the worktree that git ignores, and
  AI Taskyard copies them into the task folder. This works even when the AI tool is only allowed to
  touch its working directory.
- It may use its own tool's sub-agents. AI Taskyard does not manage those.
- It commits to the task branch inside its worktree. It never pushes. If it finishes without a
  commit of its own but has changed files (an AI tool sandboxed to the worktree may be unable
  to write to the git folder), AI Taskyard commits them on the task branch for it, with git
  hooks off, and notes that it did.

**Startup check:** within 2 minutes (default) of starting, the worker must print output or change
a file. If the tool shows a sign-in, trust or permission prompt (spotted using text patterns from
the runner's config), or does nothing at all, it is a mechanical failure (6.7): that runner is
paused and you are asked. **AI Taskyard never signs in or accepts prompts on your behalf.**

**Worker questions:** if the worker can't continue without an answer, it writes `questions.md`
and stops. The question goes to the decision queue. If the orchestrator can answer from the
task, plan, knowledge base or repo, the worker restarts with the answer, and this doesn't count
as an attempt. If not, the task goes to `needs_you` and `ai-taskyard answer T-0012` sends your
answer back.

### 6.6 Watcher

Plain code that runs every 2 minutes (default). For each running worker it checks: is the process
alive, when did it last print output or change a file, and how long has it been running.

| Situation | Action |
|-----------|--------|
| No output and no file change for 10 minutes | Mark "stalled", add to the decision queue |
| Every 30 minutes of runtime | Check-in added to the decision queue: the orchestrator reads `progress.md` and the diff so far, and decides continue, restart with guidance, or stop |
| Runtime over 60 minutes | Stop the worker; failure handling |
| Process exited without finishing | Failure handling |

Every watcher event is recorded in the state database and the daily log.

### 6.7 Failure handling

There are two kinds of failure, handled differently.

**Mechanical failures:** the tool crashed, timed out, got stuck at startup, lost its login, hit
a rate limit, or the disk is full. These are handled **by code, without AI**, because the fix is
always the same:

| Failure | Action |
|---------|--------|
| Crash or timeout | Retry once after a short wait |
| Rate limit | Retry with backoff for up to 30 minutes; other tasks carry on |
| Sign-in, trust or permission prompt; login expired; tool missing | Pause that runner, move its tasks to `needs_you`; other runners carry on |
| Disk full | Pause all new work, `needs_you` |
| Still failing after the above | `needs_you`, with the error |

**Work failures:** the worker stalls, says it is stuck, produces nothing useful, or a check fails
it. These go to the decision queue, and the orchestrator chooses one of:

1. **Retry with guidance:** restart the worker with notes on what to do differently.
2. **Re-plan:** change the plan, or split the task into smaller child tasks.
3. **Switch runner:** hand the task to a different model or tool (`worker_fallback` in config).
4. **Escalate:** move to `needs_you` with a short summary of what was tried and a suggested next step.

Two exceptions skip the orchestrator, because the fix is already spelled out:
- a **failed evidence check** goes straight back to the worker with the list of what's missing;
- a **first verifier fail** goes straight back to the worker with the verdict.

A second fail of either kind goes to the orchestrator.

**Limit:** at most 3 worker attempts per task (default). After that the task always goes to
`needs_you`, so a task can't loop forever or run up cost.

**Whatever the failure:**
- The worktree, branch and all logs are kept so you can inspect them. `ai-taskyard cleanup T-0012` removes them.
- The librarian still runs, because failures teach as much as successes.
- The daily log lists the task under "Needs you" or "Failed".

**If the orchestrator itself fails:** retry once, then `needs_you`. Planning is never skipped.

**If AI Taskyard itself stops** (crash, reboot): all state is in SQLite, so on restart, tasks that
were mid-run are marked "interrupted", their leftovers are checked, and they are re-queued. This
counts as one attempt.

### 6.8 Checking the result

When a worker finishes, five checks run in order. Any fail goes to failure handling (6.7).

**1. Evidence check (plain code).** Cheap checks before spending a verifier run:
- `report.md` exists and isn't empty;
- there is at least one commit on the task branch (the worker's own, or AI Taskyard's for
  changes the worker left, 6.5), and the diff isn't empty;
- no changed file is in the project's `forbidden_paths` (for example CI secrets or lock files you
  don't want touched), or inside `.task/`, which is AI Taskyard's own folder;
- no added file contains anything that looks like a key, token or password;
- if the change touches `high_risk_paths`, the task's risk is raised to `high`.

**2. Verifier (AI, independent by design).**
- Uses the `verifier` runner, which should be a different model or provider from the worker
  where possible. `ai-taskyard doctor` warns if they are the same.
- Receives the task, the acceptance criteria, the diff and the baseline. It does **not** receive
  the worker's report or reasoning, so it can't be talked into a pass.
- Works in its own fresh worktree of the task branch. Any changes it makes are thrown away.
- Runs the project's checks itself (test and lint commands from project config) and reports the
  real output.
- Writes `verdict-N.json` (one per round):
  `{"result": "pass" | "fail", "criteria": [{"text": "...", "met": true, "evidence": "..."}], "checks": [...], "notes": "..."}`.
- A missing or unreadable verdict means the verifier is re-run once, then `needs_you`.

**3. Tests by code (plain code).** If the project defines a test command, AI Taskyard runs it
itself, outside any AI. It passes only if no test fails that wasn't already failing in the
baseline. The test command runs the worker's code with your permissions, not inside the AI tool's
sandbox; to contain it, write a sandbox or container into the test command itself.

**4. Your sign-off (high risk only).** The task waits in `awaiting_signoff`.
`ai-taskyard signoff T-0012` approves it. `ai-taskyard send-back T-0012` returns it to the worker
with your notes, which counts as an attempt.

**5. Close check (plain code).** The task becomes `done` only when all of these are true:
- the verifier passed and tests by code passed;
- sign-off is given (if high risk);
- no questions are open;
- all child tasks are done.

Anything missing sends the task back to that step, and nothing is closed with loose ends.

### 6.9 Knowledge base

- Folder `knowledge/`, one Markdown file per fact (`F-0007.md`):

  ```markdown
  ---
  id: F-0007
  status: draft            # draft | confirmed | retired
  scope: example-app       # a project name, or "all"
  tags: [tests, setup]
  source_task: T-0012
  created: 2026-12-01
  confirmed_by: verifier   # verifier | owner | (empty while draft)
  ---
  The test suite needs `make setup` run first; without it, imports fail.

  Evidence: T-0012 baseline and verifier test output.
  ```

- **Writing:** the librarian runs after every task ends (done, failed or needs_you). It proposes
  up to 5 facts. Before writing a fact it searches for similar ones and updates instead of
  duplicating.
- **Trust:** new facts start as `draft`. A fact becomes `confirmed` when you confirm it
  (`ai-taskyard facts confirm F-0007`) or when the verifier of the same task confirms the evidence
  was in what it checked. Facts from tasks that came from untrusted sources stay `draft` until
  **you** confirm them, so a planted "fact" can't spread. Retired facts are kept for history but
  never used.
- **Lookup:** before planning, a keyword search over title, tags and body. Tag matches count
  more. Only facts scoped to the task's project or `all` are used. The top 10 (default) go to the
  orchestrator and worker, confirmed facts first.
- **No secrets:** the librarian is told never to record secrets, and a pattern filter rejects
  facts containing anything that looks like a key, token or password.

### 6.10 Daily log and status

**Daily log:** one file per day, `daily/YYYY-MM-DD.md`. Events are added through the day, and the
summary is finalised at end of day (default 23:55 local time).

| Section | Shows |
|---------|-------|
| **Needs you** (at the top) | Approvals, questions, sign-offs, blocked tasks, each with how long it has waited. Anything waiting over 2 days is highlighted. |
| Done | Each task, its branch and its check results |
| Failed | Each task and why |
| Caught early | Problems stopped by preflight, plan check or evidence check |
| Sources | Health of each intake source |
| New facts | Drafts to review |
| Usage | Runtime per task and in total, number of AI runs, against daily limits |

It is a plain file, so you can sync it, email it or commit it with your own tools.

**`ai-taskyard status`:** one screen showing:
- counts by state;
- what needs you, oldest first, with waiting time;
- running workers with runtime and last activity;
- intake source health and when the watcher last ran;
- decision queue length;
- today's usage against limits.

### 6.11 Runners

All AI calls go through one interface. Design sketch (not final code):

```python
class Runner(Protocol):
    name: str
    def check(self) -> CheckResult: ...                 # used by preflight
    def start(self, request: RunRequest) -> RunHandle: ...

class RunHandle(Protocol):
    def is_running(self) -> bool: ...
    def last_activity(self) -> datetime: ...            # used by the watcher and startup check
    def stop(self) -> None: ...
    def result(self) -> RunResult: ...

@dataclass
class RunRequest:
    role: str           # orchestrator | worker | verifier | librarian | splitter
    prompt: str
    workdir: Path       # where the tool may work
    timeout_s: int

@dataclass
class RunResult:
    exit_code: int
    output: str
    duration_s: float
    failure_kind: str | None   # None | "crash" | "timeout" | "startup" | "rate_limit" | "auth" | ...
    cost: float | None         # only if the tool reports it
```

v1 ships two runners:

- **Command runner:** runs *any* command-line agent tool, using a template from config. The
  template sets the command, how the prompt is passed, a version command for preflight, and
  optional text patterns for spotting sign-in prompts, rate limits, login errors and cost in the
  output. Supporting a new tool means adding a config block, not writing code. Example presets for
  common public agent CLIs live in `presets/`.
- **Fake runner:** returns scripted answers. Used for tests and dry runs, with no AI or network.

Later: an **API runner** that calls model APIs directly (any provider, including local models
through an OpenAI-compatible endpoint). This adds exact cost tracking and cheap single-call jobs.

Roles map to runners in config. For example, the orchestrator can use the strongest model, the
verifier a different provider, and the librarian and splitter a cheap one.

### 6.12 Safety and limits

- Your main checkout is never touched. Agents work only in worktrees.
- AI Taskyard never pushes, merges, opens pull requests or deploys. You review and merge.
- AI Taskyard never signs in, or accepts trust or permission prompts, on your behalf.
- Tasks from untrusted sources need your approval (6.1). Task text, documents, emails and facts
  are passed to agents as quoted data, with an instruction not to follow commands found inside
  them. This lowers prompt-injection risk but doesn't remove it; approval, sign-off for high-risk
  work, and the checks in 6.8 are the real controls.
- The splitter has no tool access: it only reads text and returns a task list.
- Each runner preset sets the AI tool's own permission mode. The example presets allow edits and
  commands inside the worktree only, where the tool supports that.
- Secrets are read only from environment variables, and a pattern filter removes them from logs,
  reports and facts (best effort). Commands and AI tools that AI Taskyard starts don't get the
  mailbox login.
- Default limits: 2 workers at once, 60 minutes per worker run, 3 worker attempts per task,
  3 child tasks per task.
- **Cost:** v1 records runtime and number of AI runs per task and per day, plus cost when a tool
  reports it. Daily caps on runs and runtime: when one is hit, new tasks wait and the log says
  why. Money caps come with the API runner.

### 6.13 Command line

| Command | Does |
|---------|------|
| `ai-taskyard init` | Create the workspace and an example config |
| `ai-taskyard doctor` | Check config, git, runners and intake sources; warn if worker and verifier use the same model |
| `ai-taskyard status` | One-screen overview (6.10) |
| `ai-taskyard add "Title" --project NAME [--file FILE] [--risk LEVEL]` | Add a task; `--file` takes any supported file |
| `ai-taskyard list [--state STATE]` | List tasks |
| `ai-taskyard show T-0012` | Show a task with its preflight, plan, progress, questions and verdicts |
| `ai-taskyard approve T-0012` / `reject T-0012` | Decide on a task waiting for approval |
| `ai-taskyard answer T-0012` | Answer a task's question and re-queue it |
| `ai-taskyard signoff T-0012` / `send-back T-0012` | Decide on a high-risk task waiting for sign-off |
| `ai-taskyard retry T-0012` / `cancel T-0012` / `stop T-0012` | Control a task |
| `ai-taskyard fail T-0012 [--reason TEXT]` | Give up on a task that needs you; it's kept as `failed`, with its worktree, branch and logs |
| `ai-taskyard cleanup T-0012` | Remove a task's worktree and branch |
| `ai-taskyard run` | Main loop: intake, preflight, decision queue, workers, watcher, checks, daily log |
| `ai-taskyard facts list` / `show` / `confirm` / `retire` | Manage the knowledge base |
| `ai-taskyard log [DATE]` | Print a daily log |

### 6.14 Task file format

```markdown
---
id: T-0012
title: Add retries to the upload step
project: example-app
source: folder           # the adapter's name: cli | folder | email | ...
source_id: S-0031        # shared by all tasks split from one input
trust: trusted           # trusted | needs-approval
risk: normal             # low | normal | high
priority: normal         # low | normal | high
created: 2026-12-01T10:15:00+05:30
---
## What
The upload step fails on brief network errors. Retry up to 3 times with backoff.

## Done when
- Upload retries up to 3 times on connection errors.
- Existing tests pass, and a new test covers the retry.
```

---

## 7. Out of scope for v1

- Direct API runner (planned for v2).
- Vector search in the knowledge base (planned, optional).
- Replies to whoever sent a task. Planned for v2: drafted, checked against the task record, and
  never sent automatically.
- Reading scanned PDFs or images (OCR).
- Web dashboard or other UI. The command line, `status` and Markdown files are the interface.
- Webhooks, issue trackers and chat apps as intake adapters (the adapter design allows them later).
- Running child tasks in parallel.
- Tasks outside a git repository (research, writing, ops). The task format is general so this can come later.
- Teams, multiple operators, roles and permissions.
- Pushing, merging, opening pull requests, deploying.
- A hosted service. AI Taskyard runs on your own machine or server.
- Email login through OAuth (browser sign-in). The email adapter supports username + password or
  app password only.
- Native Windows is best effort. Linux, macOS and WSL (Windows Subsystem for Linux) are supported.

---

## 8. Tech stack

| Choice | Why |
|--------|-----|
| **Python 3.12+** | Email (IMAP), SQLite, TOML reading and process control are all built in, and most AI tools and examples are in Python. |
| **Standard library first** | Fewer dependencies means less to break and less to audit. |
| **PyYAML** | The only required dependency, used to read front matter. |
| **pypdf** | An optional add-on (`pip install ai-taskyard[pdf]`) for reading PDF files. Pure Python, no system packages needed. Word files are read with the standard library. |
| **SQLite** (`state.db`, a single file) | Task states, events, run records, decision queue, source health. Safe when two processes write at once (`run` and `add`), with no database server to run. |
| **Markdown + front matter** | Tasks, plans, reports, facts and logs are readable by you and by any AI, and easy to diff in git. |
| **TOML** config | Easy to read, and Python reads it without extra libraries. |
| **git worktrees** | One isolated copy per task, with no extra tools. |
| **Polling** (checking on a timer) | Sources are checked with simple loops instead of OS file-watch events, so behaviour is the same on every OS and in containers. |
| **pytest**, **ruff** | Testing; linting and formatting in one fast tool. |
| **pyproject.toml**, installed with **pipx** or **uv** | Standard Python packaging. pipx and uv install command-line tools in their own isolated environment. |

**Running it:** `ai-taskyard run` in a terminal, or as a background service (systemd on Linux,
launchd on macOS, Task Scheduler on Windows). A container image may come later.

---

## 9. Folder layout

### 9.1 Source repository

```
ai-taskyard/
├── README.md
├── LICENSE
├── ORIGIN.md
├── SPEC.md
├── pyproject.toml
├── src/ai_taskyard/
│   ├── cli.py              # command-line entry point
│   ├── config.py           # load and validate config.toml
│   ├── models.py           # Task, Fact, Verdict, RunRequest, RunResult
│   ├── store.py            # SQLite state + task folders
│   ├── loop.py             # the `run` main loop
│   ├── preflight.py        # readiness checks + baseline
│   ├── checks.py           # plan, evidence and close checks
│   ├── risk.py             # risk levels and automatic raises
│   ├── decisions.py        # the orchestrator's decision queue
│   ├── failures.py         # failure kinds and retry rules
│   ├── watcher.py          # checks running workers
│   ├── worktrees.py        # create and remove git worktrees
│   ├── knowledge.py        # fact files + keyword search
│   ├── dailylog.py
│   ├── status.py
│   ├── redact.py           # secret pattern filter
│   ├── intake/
│   │   ├── base.py         # adapter interface, trust, first-connect, health
│   │   ├── split.py        # splitter
│   │   ├── read/           # shared file readers
│   │   │   ├── text.py
│   │   │   ├── pdf.py
│   │   │   └── word.py
│   │   ├── cli_input.py
│   │   ├── folder.py
│   │   └── email_imap.py
│   ├── runners/
│   │   ├── base.py         # runner interface
│   │   ├── command.py      # runs any agent CLI from a config template
│   │   └── fake.py         # scripted runner for tests
│   ├── roles/
│   │   ├── orchestrator.py
│   │   ├── worker.py
│   │   ├── verifier.py
│   │   └── librarian.py
│   └── prompts/            # prompt templates per role (Markdown)
├── presets/                # example runner configs for public agent CLIs
├── examples/
│   └── config.example.toml
├── tests/
│   └── fixtures/           # sample PDF, Word and text inputs
└── docs/
    └── flow.html           # the visual version of this spec
```

### 9.2 Workspace (runtime data, default `~/ai-taskyard-home/`)

```
ai-taskyard-home/
├── config.toml
├── state.db                 # SQLite: states, events, runs, baselines, decision queue, source health
├── inbox/                   # drop task files here
│   └── processed/
├── tasks/
│   └── T-0012/
│       ├── task.md
│       ├── source/          # the original input (PDF, Word file, email, ...)
│       ├── preflight.md
│       ├── plan.md
│       ├── progress.md      # copied from the worker as it goes
│       ├── questions.md     # worker's questions, with answers appended
│       ├── report.md        # worker's final summary
│       ├── verdict-1.json   # verifier result, one per round
│       └── runs/            # raw output of every AI run
├── worktrees/
│   └── T-0012/              # git worktree on branch ai-taskyard/T-0012
├── knowledge/
│   └── F-0007.md
└── daily/
    └── 2026-12-01.md
```

### 9.3 Example config (shape, not final)

```toml
workspace = "~/ai-taskyard-home"

[projects.example-app]
path = "~/code/example-app"
base_branch = "main"
test_command = "make test"
lint_command = "make lint"
required_env = ["EXAMPLE_API_URL"]
preflight_commands = ["make deps-check"]
forbidden_paths = [".env", "secrets/"]
high_risk_paths = ["deploy/", ".ci/"]
test_timeout_minutes = 30        # optional (default 30): stop the tests after this long
failed_test_patterns = []        # optional: patterns with one (group) around a failing test's
                                 # name, for test output that isn't recognised (empty = built in)

[runners.strong]
type = "command"
command = ["<agent-cli>", "--model", "<strongest-model>", "--effort", "high"]
prompt = "stdin"                 # stdin | arg | file
version_command = ["<agent-cli>", "--version"]
startup_block_patterns = ["sign in", "log in", "trust this folder"]

[runners.standard]
type = "command"
command = ["<agent-cli>", "--model", "<standard-model>"]
prompt = "stdin"
version_command = ["<agent-cli>", "--version"]

[runners.other]
type = "command"
command = ["<another-agent-cli>", "--model", "<model>"]
prompt = "file"
version_command = ["<another-agent-cli>", "--version"]

[roles]
orchestrator = "strong"
worker = "standard"
worker_fallback = "other"
verifier = "other"               # ideally a different provider from the worker
librarian = "standard"
splitter = "standard"

[intake.cli]
trusted = true

[intake.folder]
enabled = true
trusted = true
import_existing = false

[intake.email]                   # optional adapter
enabled = false
trusted = false
import_existing = false
host = "imap.example.com"
port = 993                       # optional (default 993): IMAP over TLS
username_env = "AI_TASKYARD_IMAP_USER"
password_env = "AI_TASKYARD_IMAP_PASSWORD"
folder = "agent-tasks"
allow_senders = ["you@example.com"]

[limits]
max_workers = 2
worker_run_minutes = 60
worker_startup_seconds = 120
max_worker_attempts = 3
max_child_tasks = 3
decision_batch = 5
decision_wait_minutes = 60
daily_max_runs = 100
daily_max_runtime_hours = 8
```

---

## 10. Testing approach

- The **fake runner** lets the whole task lifecycle (intake → preflight → plan → work → checks →
  failure handling → learn → log) be tested with no AI and no network.
- Tests create throwaway git repositories in temporary folders.
- Failure handling is tested by having the fake runner simulate crashes, timeouts, startup
  prompts, rate limits, stalls, questions and failed checks.
- File reading is tested against sample PDF, Word and text files in `tests/fixtures/`.
- The decision queue is tested for batching, merging and ordering.
- The email adapter is tested against a fake IMAP server class. A manual test against a real
  mailbox is documented.
- Everything runs with one command (`pytest`), so any CI system can run it.

---

## 11. Build order

Each milestone is small enough to land as several small commits.

| # | Milestone |
|---|-----------|
| M1 | Skeleton: `pyproject.toml`, `init`, `add`, `list`, `show`; task files + SQLite state; folder intake for text files |
| M2 | Runners: interface, fake runner, command runner; `doctor` |
| M3 | Preflight, baseline, plan check |
| M4 | Worker in worktrees; evidence check, verifier, tests by code, close check; `run` loop |
| M5 | Failure handling, watcher, startup check, restart recovery |
| M6 | Orchestrator planning, decision queue, worker questions, check-ins, child tasks, risk levels and sign-off |
| M7 | Knowledge base, librarian, lookup, `facts` commands |
| M8 | File reading (PDF, Word), splitter, trust settings, first-connect skip, source health |
| M9 | Email adapter |
| M10 | Daily log, `status`, runner presets, docs |

Then v2: API runner, vector search, replies to task senders, more adapters.

---

## 12. Defaults chosen for you (change any before approving)

- Workspace at `~/ai-taskyard-home`.
- Supported: Linux, macOS, WSL. Native Windows best effort.
- Trusted by default: command line and local inbox folder only.
- 2 workers at once. 60 minutes per worker run. 3 worker attempts per task.
- Worker must show activity within 2 minutes of starting.
- Watcher every 2 minutes. Stalled after 10 minutes with no activity. Check-in every 30 minutes.
- Decision queue: batches of up to 5; raise "Needs you" after 60 minutes waiting.
- Crash retry once. Rate-limit backoff for up to 30 minutes.
- First evidence-check or verifier fail goes straight back to the worker; second goes to the orchestrator.
- Source marked unhealthy after 3 failed checks in a row.
- Baseline cached per base-branch commit.
- Up to 10 facts per lookup, up to 5 new facts per task.
- Inbox folder checked every 10 seconds; email (when enabled) every 5 minutes.
- "Needs you" items highlighted after waiting 2 days.
- Daily log finalised at 23:55 local time.
- Branch names `ai-taskyard/T-0012`.

## 13. Open questions (not blocking v1)

- Reserve the name `ai-taskyard` on PyPI and GitHub before the first release. (AI Taskyard replaced the working name agent-kit on 2 December 2026; on that day `ai-taskyard` was free on PyPI and no GitHub repository used it.)
- Should the daily log optionally be emailed to you? (v2 candidate.)
- Should facts that are used successfully in several tasks be confirmed automatically? (v2 candidate.)
