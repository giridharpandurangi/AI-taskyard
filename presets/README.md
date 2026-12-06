# Runner presets

Example `[runners.*]` blocks for public AI agent command-line tools. AI Taskyard runs any such tool
through its command runner (SPEC.md 6.11), so supporting a tool is a config block, not code.

| File | Tool | Runners |
|------|------|---------|
| `claude-code.toml` | Claude Code (`claude`) | `claude`, `claude-no-tools` |
| `codex.toml` | Codex CLI (`codex`) | `codex`, `codex-no-tools` |
| `gemini-cli.toml` | Gemini CLI (`gemini`) | `gemini`, `gemini-no-tools` |

## Using one

1. Copy the `[runners.*]` blocks you want into your `config.toml`. The runner names differ from
   preset to preset, so you can mix tools.
2. Point the roles at them in `[roles]`. Each preset ends with a suggested `[roles]` block.
   Where you can, give the verifier a tool from a different provider than the worker's
   (SPEC.md 6.8).
3. Pick models if you want to: each preset says where `--model` (or `-m`) goes. Without one,
   the tool uses its default model.
4. Sign in to each tool yourself, in a terminal, the way its docs say. AI Taskyard never signs
   in or accepts a prompt for you.
5. Run `ai-taskyard doctor`. It checks that every runner's tool is installed and answers.

## What each runner may do

Each preset sets the tool's own permission mode (SPEC.md 6.12).

- **`claude`, `codex`, `gemini`** are for the orchestrator, worker, verifier and librarian.
  They may edit files and run commands, but the tool's sandbox lets them write only inside the
  working folder. That folder is a throwaway copy of your project, or the task's worktree. Each
  role writes its answer to a file in the `.task/` folder there, so it needs to write somewhere.
  Nothing waits for an approval, because nobody is there to give one.
- **`*-no-tools`** are for the splitter, which only reads the text it is given and answers
  (SPEC.md 6.12). They have no tools at all where the tool allows it (Claude Code), or a
  read-only mode where it doesn't (Codex, Gemini CLI).

Each tool's sandbox has its own needs:

| Tool | Sandbox |
|------|---------|
| Claude Code | macOS, Linux (needs `bubblewrap` and `socat`), WSL2. Not native Windows: there, the preset stops at startup rather than run commands unsandboxed. |
| Codex CLI | Built in on macOS and Windows; needs `bubblewrap` on Linux. |
| Gemini CLI | Built in on macOS and Windows; Docker or Podman on Linux, with your project's tools in the image. Gemini CLI also needs you to trust the workspace's `worktrees` folder (see the preset). |

A sandbox that keeps writes inside the worktree also keeps the worker away from the project's
`.git` folder, where a worktree's commits are stored, so the worker can't commit. When a worker
finishes without a commit but has changed files, AI Taskyard commits them on the task branch.
It runs no git hooks for that commit.

Commands in a sandbox may have no network access. If your tests need the network, each preset
says how to allow it.

## Keeping workers away from agent settings

The working folder is a copy of your project, and a worker can write anything into it. To stop a
worker from changing the settings or instructions the next AI run reads, add these to the
project's `forbidden_paths` in `config.toml`. A task branch that touches them then fails the
evidence check before any other AI run sees it:

```toml
forbidden_paths = [".env", "secrets/", ".claude/", ".gemini/", ".codex/", ".mcp.json",
                   "CLAUDE.md", "AGENTS.md", "GEMINI.md"]
```

Leave out the ones your tasks are meant to change.

## Adding a preset

See [CONTRIBUTING.md](../CONTRIBUTING.md). In short:

- one TOML file per tool, named after the tool, with runners named after it;
- the prompt on stdin, or in a file, never as an argument, because on Windows an argument can be
  misread when the tool is started through a `.cmd` or `.bat` file, and other
  accounts on the computer can read a running program's arguments;
- the most restrictive permission mode that still lets the role write its answer, with a
  comment saying what it allows and what it needs;
- a `version_command` so `doctor` and preflight can check the tool;
- say which version of the tool you checked it against.
