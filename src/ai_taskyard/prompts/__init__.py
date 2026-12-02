"""Prompt templates per role (SPEC.md 9.1), as Markdown with `$name` placeholders."""

from __future__ import annotations

from importlib import resources
from string import Template


def render(role: str, **values: str) -> str:
    """Fill in the template for `role`. Every placeholder must be given a value."""
    text = resources.files("ai_taskyard.prompts").joinpath(f"{role}.md").read_text("utf-8")
    return Template(text).substitute(values)
