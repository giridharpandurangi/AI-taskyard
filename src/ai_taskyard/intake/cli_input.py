"""The command-line adapter: `ai-taskyard add "Title" --project NAME [--file FILE] [--risk LEVEL]`.

Input typed on the command line is never split (SPEC.md 6.1).
"""

from __future__ import annotations

from pathlib import Path

from ai_taskyard.config import Config
from ai_taskyard.intake.base import IncomingItem, accept
from ai_taskyard.intake.read import READERS, is_supported, read_file
from ai_taskyard.models import Task
from ai_taskyard.store import Store

ADAPTER = "cli"


class AddError(ValueError):
    """The command line asked for something that can't be added."""


def add_from_cli(
    store: Store,
    config: Config,
    *,
    title: str,
    project: str,
    file: Path | None = None,
    risk: str | None = None,
) -> Task:
    if not title.strip():
        raise AddError("the title is empty")
    if project not in config.projects:
        known = ", ".join(sorted(config.projects)) or "none yet"
        raise AddError(
            f"project {project!r} is not in config.toml (projects: {known}). "
            "Add it under [projects.NAME] first."
        )
    if file is not None:
        if not file.is_file():
            raise AddError(f"no such file: {file}")
        if not is_supported(file):
            supported = ", ".join(sorted(READERS))
            raise AddError(f"can't read {file.suffix or 'that'} files (supported: {supported})")
        result = read_file(file)
        if not result.readable:
            raise AddError(f"can't read {file.name}: {result.note}")

    source_id = store.new_source(ADAPTER, original_name=file.name if file else "")
    item = IncomingItem(
        adapter=ADAPTER,
        source_id=source_id,
        trusted=config.cli_trusted,
        file=file,
        typed_text=title.strip(),
        title=title,
        project=project,
        risk=risk,
    )
    [task] = accept(store, config, item)
    store.finish_source(source_id)
    return task
