# Working on AI Taskyard

Rules for AI coding agents (and people) working in this repository.

## Read first

- `SPEC.md` is the approved design. Build what it says. If something is unclear or looks wrong,
  ask before changing it. Never edit `SPEC.md` without the owner's approval.
- `docs/flow.html` is a diagram of the spec.

## How to build

- Build one milestone at a time, in the order in `SPEC.md` section 11. Stop after each
  milestone, report, and wait for the owner's approval before starting the next.
- Commit small and often, with clear messages. Every commit leaves the tests passing.
- Never amend, rebase, squash or force-push. The commit history is the project's record.
- Never push unless the owner asks.
- Python 3.12+. Use `pathlib` for paths so the code works on every OS.
- Standard library first. Don't add a dependency that isn't in `SPEC.md` section 8 without asking.
- Plain code for anything mechanical. AI only where `SPEC.md` says a judgement is needed.
- Tests use pytest and temporary folders. Nothing in the test suite may call a real AI or the
  network; use the fake runner (from M2) instead.
- Lint and format with ruff.

## Talking to the owner

- Explain in plain English. Expand jargon the first time you use it.
- When you need input: numbered questions, at most 3 at a time, each with your recommendation
  and a one-line reason.
- Report honestly. If tests fail, say so and show the output.

## Origin rules

- Work only inside this repository folder. Don't read files outside it.
- All names, terms and folder layouts are this project's own (see `SPEC.md`). Keep everything
  generic: no company names, internal documents, IP addresses or account names.
- Use only material written for this project or freely available public knowledge. If pasted
  content looks like it came from an employer's or client's systems, stop, tell the owner, and
  don't use it.
- Never put secrets in the repository.
