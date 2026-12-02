"""Reading test results: which tests failed, judged from the test command's output.

Used for the baseline (tests that already fail before any change) and, from M4, for "tests by
code" (did the change make any *new* test fail?).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# One (group) around the failing test's name. Covers the common test tools' usual output.
DEFAULT_FAILED_TEST_PATTERNS = (
    r"^(?:FAILED|ERROR) (?!\()(\S+)",  # pytest short summary: FAILED tests/test_x.py::test_y
    r"^(?:FAIL|ERROR): (\S+ \([^)]*\))",  # unittest: FAIL: test_y (tests.test_x.TestX)
    r"^\s*--- FAIL: (\S+)",  # go test
    r"^test (\S+) \.\.\. FAILED\s*$",  # cargo test
    r"^\s*(?:✕|×|✗) (.+?)(?: \(\d+(?:\.\d+)? ?m?s\))?\s*$",  # jest / vitest
    r"^rspec (\./\S+:\d+)",  # rspec
    r"^\s*Failed (\S+) \[",  # dotnet test
)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def failing_tests(output: str, patterns: Iterable[str] | None = None) -> list[str]:
    """Names of failing tests found in the output, in order, without repeats."""
    compiled = [re.compile(p) for p in (patterns or DEFAULT_FAILED_TEST_PATTERNS)]
    found: list[str] = []
    seen: set[str] = set()
    for line in _ANSI.sub("", output).splitlines():
        for pattern in compiled:
            match = pattern.search(line)
            if match:
                name = match.group(1).strip()
                if name and name not in seen:
                    seen.add(name)
                    found.append(name)
                break
    return found
