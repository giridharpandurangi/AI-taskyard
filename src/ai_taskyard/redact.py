"""Spotting things that look like secrets: keys, tokens, passwords (SPEC.md 6.8 and 6.12).

Used by the evidence check (no added line may contain one) and to hide them in logs and reports
copied from the AI tools. It's a best-effort pattern filter, not a guarantee.

Also here: `printable()`, which removes terminal control codes from text an AI tool wrote, so
it can't garble or take over your terminal when AI Taskyard shows it.
"""

from __future__ import annotations

import re

# (name, pattern). Names are shown to you; the secret itself never is.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        # The whole block, up to its END line or, if that's missing, the end of the text.
        (
            "private key",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        ),
        ("AWS access key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
        ("Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        ("API key (sk-...)", r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),
        ("Google API key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
        ("JSON web token", r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
        (
            "password or token in quotes",
            r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\b"
            r"[\"']?\s*[:=]\s*[\"']([^\"'\s$<{][^\"'\s]{7,})[\"']",
        ),
    )
)

REDACTED = "[hidden: looks like a secret]"

# Terminal escape sequences (colours, cursor moves, window titles) and other control
# characters. Tabs and newlines are kept.
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
LONGEST_LINE = 300  # longer lines of tool output are cut when shown in a message


def find_secrets(text: str) -> list[str]:
    """The kinds of secret that `text` seems to contain, without repeats."""
    found = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text) and name not in found:
            found.append(name)
    return found


def redact(text: str) -> str:
    """`text` with anything that looks like a secret replaced.

    Where a pattern captures just the secret (the value after `password =`), only that part is
    replaced, so you can still see what it was.
    """
    for _, pattern in SECRET_PATTERNS:
        text = pattern.sub(_hide, text)
    return text


def printable(text: str) -> str:
    """`text` without terminal escape codes or control characters (tabs and newlines stay)."""
    text = _ESCAPES.sub("", text.replace("\r\n", "\n"))
    return _CONTROL.sub("", text)


def short_lines(text: str, longest: int = LONGEST_LINE) -> str:
    """`text` with each line cut to `longest` characters, for a message rather than a log."""
    lines = []
    for line in text.splitlines():
        line = line.rstrip()
        if len(line) > longest:
            line = line[:longest].rstrip() + " ..."
        lines.append(line)
    return "\n".join(lines)


def _hide(match: re.Match[str]) -> str:
    if not match.re.groups:
        return REDACTED
    start, end = match.span(1)
    whole = match.group(0)
    offset = match.start()
    return whole[: start - offset] + REDACTED + whole[end - offset :]
