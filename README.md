# AI Taskyard

A small kit for running AI coding agents on tasks, with any AI tool or provider.
Tasks come in from the command line, a folder or email. A lead agent plans them,
worker agents do them in isolated git worktrees, and an independent verifier checks
the result before anything counts as done. What was learned is saved for next time,
and a daily log records what happened.

> **Status:** design phase. There is nothing to install yet. See [SPEC.md](SPEC.md).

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
