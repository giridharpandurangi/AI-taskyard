# Contributing to AI Taskyard

Thank you for helping. This page covers setting up, the project's rules, and the two most
common additions: a runner preset for another AI tool, and an intake adapter for another
place tasks come from.

## Before you start

- [SPEC.md](SPEC.md) is the approved design. Build what it says. If something in it looks
  wrong or a change needs it to say something new, open an issue first: changes to SPEC.md
  need the owner's approval.
- [CLAUDE.md](CLAUDE.md) has the working rules. They are written for AI coding agents, and
  they apply to people too.

## Setting up

You need Python 3.12 or newer and git.

```sh
python -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Run the tests and the linter (ruff) before every commit:

```sh
pytest
ruff check . && ruff format --check .
```

## The rules

- **No real AI, no network in tests.** Tests use pytest's temporary folders. Use the fake
  runner (`src/ai_taskyard/runners/fake.py`) in place of an AI tool, and a fake in place of
  any other service, like the fake mail server in `tests/fakeimap.py`. The `home` and `run`
  fixtures in `tests/conftest.py` give you a fresh workspace and a way to run commands;
  `tests/gitrepo.py` makes a small git repository.
- **Standard library first.** The only required dependency is PyYAML, and pypdf is the
  optional `[pdf]` add-on (SPEC.md section 8). Ask before adding another.
- **Plain code for anything mechanical.** An AI call only where SPEC.md says a judgement is
  needed.
- **`pathlib` for paths**, so the code works on Linux, macOS and Windows.
- **Messages in plain English.** Whatever AI Taskyard prints or writes for people should say
  what happened and what to do next, without jargon.
- **Small commits**, each with a clear message and the tests passing.
- **Keep it generic.** No company names, internal documents, IP addresses, account names or
  secrets. Use only material you wrote for this project or freely available public knowledge.

## Adding a runner preset

A preset is a ready-made `[runners.*]` config block for one AI command-line tool, in
`presets/`. AI Taskyard runs any such tool through its command runner, so a new tool needs a
config block, not code (SPEC.md 6.11). Look at the existing presets first; they show
everything below.

1. **Find out how the tool runs with nobody at the keyboard.** You need its non-interactive
   mode, how it reads a prompt from stdin (or a file), its permission and sandbox modes, and
   a version command. Check the flags against the version you have installed, not only its
   docs: run `TOOL --help` and try them.
2. **Write `presets/TOOL.toml`**, named after the tool:
   - A comment at the top saying which version of the tool, or which docs, it was checked
     against; how the prompt is passed; what the tool may do (its permission mode) and on
     which systems its sandbox works; whether commands get the network; and where to put a
     model name.
   - `[runners.TOOL]` for the orchestrator, worker, verifier and librarian. It may edit files
     and run commands inside the working folder only, and nothing may wait for an approval,
     because nobody is there to give one. Each role writes its answer to a file in the
     working folder's `.task/` folder, so it must be able to write there.
   - `[runners.TOOL-no-tools]` for the splitter, which only reads the text it's given
     (SPEC.md 6.12): no tools at all if the tool allows it, or else a read-only mode.
   - A commented-out `# [roles]` block at the end that names a runner for every role.
3. **Keep to these rules** (`tests/test_presets.py` checks most of them):
   - `prompt = "stdin"`, or `"file"`; never `"arg"`, because on Windows an argument can be
     misread when the tool is started through a `.cmd` or `.bat` file, and other
     accounts on the computer can read a running program's arguments;
   - `version_command = ["TOOL", "--version"]`, so `doctor` and preflight can check the tool;
   - no `<placeholders>`: the preset works as it is, with the tool's default model;
   - no flag that skips the tool's permission checks or sandbox;
   - where the tool allows it, don't load settings, hooks or plugins from the working folder,
     since a worker could have put them there;
   - set `startup_block_patterns`, `rate_limit_patterns` and `auth_error_patterns` if the
     tool's messages for a sign-in prompt, a rate limit or a lost login aren't caught by the
     defaults.
4. **A sandbox that keeps the worker out of the git folder is fine.** A worktree's commits are
   stored in the project's own `.git` folder, outside the worktree. When a worker finishes
   with changes but no commit, AI Taskyard commits them for it (SPEC.md 6.5).
5. **Update the docs and tests:** add the preset to the tables in `presets/README.md`, and
   add it to the preset list and the permission checks in `tests/test_presets.py`.
6. **Try it for real.** Copy the blocks into a scratch workspace's `config.toml`, run
   `ai-taskyard doctor`, then give it a small task in a scratch project with
   `ai-taskyard run --once`. Say in your pull request what you ran and on which system.

## Adding an intake adapter

An intake adapter takes tasks from one kind of place, like the inbox folder or a mail folder.
New sources are planned for v2 (SPEC.md section 11), and SPEC.md 6.1 has to describe a new
one before it is built, so open an issue first.

An adapter only finds new input and says where it came from. Everything else is shared code
in `src/ai_taskyard/intake/base.py`: the first connection, health, trust, reading files,
choosing the title and project, the splitter, and turning input into tasks. Read the folder
adapter (`intake/folder.py`) and the email adapter (`intake/email_imap.py`) first.

1. **Settings.** Add a settings class for `[intake.NAME]` in `config.py`, based on
   `SourceSettings` (`enabled`, `trusted`, `import_existing`). Read and check it in
   `load_config`, and add it to `Config`. Make it switched off by default, and untrusted by
   default if anyone else can put things in the source. A login never goes in `config.toml`:
   the config names environment variables, and the adapter reads them.
2. **The adapter**, in `intake/NAME.py`. It follows the `Adapter` protocol in `intake/base.py`:
   - `name` (as in `[intake.NAME]`), `label` (for people: "the inbox folder"),
     `check_every_s`, and `skip_hint` (where skipped input is, and how to take it in);
   - `skip_existing()`: on the first connection, mark what's in the source as seen and return
     what was skipped;
   - `poll()`: return new input as `IncomingItem`s, and remember what was taken so nothing is
     taken twice. Give each item a source id from `store.new_source(...)`, set `trusted` from
     the settings, and point `file` at the original input (the shared code keeps a copy with
     the task) or put text you read yourself in `text`. Raise `OSError` if the
     source can't be read: that counts as a failed check. Put input it couldn't take this time
     in `problems`, what you should hear about in `news`, and set `more_waiting` if it stopped
     early;
   - don't change the source unless SPEC.md says to (the email adapter opens its folder
     read-only).
3. **Register it** in `Intake._sources` (`intake/base.py`), `SOURCE_LABELS` (same file),
   `enabled_sources` (`status.py`), and the Intake section of `doctor` (`doctor.py`), which
   should check the source can be reached without taking anything from it.
4. **Example config.** Add `[intake.NAME]`, switched off, to
   `src/ai_taskyard/data/config.example.toml` and copy the file to `examples/` (a test
   checks the two are the same). SPEC.md 9.3 shows the same example.
5. **Tests**, with a fake of the source, never the real service: the first connection skips
   what's there, `import_existing` takes it in, nothing is taken twice, a failed check counts
   towards health, untrusted input waits for approval and reaches no AI before that, and the
   source is left as it was.
6. **README.** A section saying how to switch it on, what it reads, and what it never does.
