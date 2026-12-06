"""Spotting things that look like secrets: keys, tokens, passwords (SPEC.md 6.8 and 6.12).

Used by the evidence check (no added line may contain one) and to hide them in logs and reports
copied from the AI tools. It's a best-effort pattern filter, not a guarantee.

Also here: `printable()`, which removes terminal control codes from text an AI tool wrote, so
it can't garble or take over your terminal when AI Taskyard shows it.
"""

from __future__ import annotations

import os
import re

# Each pattern does work in proportion to the text's length: a match may only start where a
# token starts, and runs of token characters are never re-read, so no text can make the filter
# slow.
_KEYWORD = r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)"
# A name ending in a keyword, with any prefix: password, DB_PASSWORD, stripe-api-key.
_PREFIXED = r"(?:[A-Za-z0-9]+[_-])*" + _KEYWORD + r"\b"
_NAME = r"(?<![A-Za-z0-9_-])" + _PREFIXED
# The same for an unquoted value, without "pwd": PWD=/some/folder is the current folder.
_BARE_NAME = r"(?:[A-Za-z0-9]+[_-])*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key)\b"
# An unquoted value: no quotes, brackets or other code around it, and not $VAR or %VAR%.
_BARE_VALUE = r"([^\s\"'$%<{(\[`][^\s\"'()\[\]{}<>;,&`]{7,})"
# Upper-case names, as environment variables and .env files have them (not PWD, the folder).
_ENV_NAME = (
    r"(?<![A-Za-z0-9_-])(?:[A-Z0-9]+_)*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|ACCESS_?KEY)"
)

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
        (
            "JSON web token",
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}+\.eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}",
        ),
        (
            "password or token in quotes",
            r"(?i)" + _NAME + r"[\"']?\s*[:=]\s*[\"']([^\"'\s$<{][^\"'\s]{7,})[\"']",
        ),
        # NAME=value with no spaces: an environment variable or .env line (DB_PASSWORD=...), a
        # command-line option (--password=...), a web address (?token=...) or a line of its own
        # (password=...). Code like `connect(password=password)` is left alone.
        ("password or token after =", _ENV_NAME + "=" + _BARE_VALUE),
        ("password or token after =", r"(?i)(?:--|[?&])" + _BARE_NAME + "=" + _BARE_VALUE),
        (
            "password or token after =",
            r"(?im)^(?:export[ \t]+)?" + _BARE_NAME + "=" + _BARE_VALUE,
        ),
    )
)

REDACTED = "[hidden: looks like a secret]"

# Terminal escape sequences (colours, cursor moves, window titles) and other control
# characters. Tabs and newlines are kept.
_ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b[@-Z\\-_]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
LONGEST_LINE = 300  # longer lines of tool output are cut when shown in a message


KNOWN_SECRET_MIN = 8  # shorter values are too likely to be ordinary words to hide everywhere

# Environment variables whose values AI Taskyard knows are secret: the mailbox password and
# each project's required_env. Their values are hidden wherever they appear.
_SECRET_ENV: set[str] = set()


def secret_env(*names: str) -> None:
    """Hide the values of these environment variables wherever they appear."""
    _SECRET_ENV.update(name.upper() for name in names if name)


def _known_values() -> list[str]:
    values = {
        value
        for name, value in os.environ.items()
        if name.upper() in _SECRET_ENV and len(value) >= KNOWN_SECRET_MIN
    }
    return sorted(values, key=len, reverse=True)


def find_secrets(text: str) -> list[str]:
    """The kinds of secret that `text` seems to contain, without repeats."""
    found = []
    for name, pattern in SECRET_PATTERNS:
        if name not in found and pattern.search(text):
            found.append(name)
    if any(value in text for value in _known_values()):
        found.append("the value of a secret environment variable")
    return found


def redact(text: str) -> str:
    """`text` with anything that looks like a secret replaced.

    Where a pattern captures just the secret (the value after `password =`), only that part is
    replaced, so you can still see what it was.
    """
    for value in _known_values():
        text = text.replace(value, REDACTED)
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
