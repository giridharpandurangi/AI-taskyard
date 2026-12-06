import os
import time
from pathlib import Path

import pytest

from ai_taskyard.config import load_config
from ai_taskyard.intake.base import accept
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.loop import run_intake
from ai_taskyard.models import Task
from ai_taskyard.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


def drop(home, name: str, content: str | bytes = "Fix the header\n", age: float = 60.0):
    """Put a file in the inbox, last changed `age` seconds ago."""
    path = home / "inbox" / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def read_task(home, task_id: str) -> Task:
    return Task.from_markdown((home / "tasks" / task_id / "task.md").read_text(encoding="utf-8"))


def state(home, task_id: str) -> str:
    with Store.open(home) as store:
        return store.get_task(task_id).state


def intake(home, **kwargs):
    with Store.open(home) as store:
        return run_intake(store, load_config(home), settle_seconds=0, **kwargs)


def test_text_file_becomes_queued_task(home):
    drop(home, "header.txt", "Fix the header\nIt overlaps the logo on phones.\n")
    report = intake(home)
    assert [t.id for t in report.tasks] == ["T-0001"]
    task = read_task(home, "T-0001")
    assert task.title == "Fix the header"
    assert task.source == "folder"
    assert task.trust == "trusted"
    assert task.what == "Fix the header\nIt overlaps the logo on phones."
    assert state(home, "T-0001") == "awaiting_approval"  # two projects in config, none chosen


def test_file_moves_to_processed_and_original_is_kept(home):
    drop(home, "header.txt", "---\nproject: example-app\n---\nFix the header\n")
    intake(home)
    assert not (home / "inbox" / "header.txt").exists()
    assert (home / "inbox" / "processed" / "S-0001-header.txt").is_file()
    kept = home / "tasks" / "T-0001" / "source" / "header.txt"
    assert kept.read_text(encoding="utf-8").endswith("Fix the header\n")
    assert state(home, "T-0001") == "queued"


def test_markdown_task_file_is_read_in_full(home):
    drop(
        home,
        "retries.md",
        "---\ntitle: Add retries to the upload step\nproject: other-app\nrisk: high\n"
        "priority: low\n---\n## What\nRetry on network errors.\n\n## Done when\n- It retries.\n",
    )
    intake(home)
    task = read_task(home, "T-0001")
    assert (task.title, task.project, task.risk, task.priority) == (
        "Add retries to the upload step",
        "other-app",
        "high",
        "low",
    )
    assert task.what == "Retry on network errors."
    assert task.done_when == "- It retries."
    assert state(home, "T-0001") == "queued"


def test_other_sections_of_a_task_file_are_kept(home):
    drop(
        home,
        "retries.md",
        "---\nproject: other-app\n---\n## What\nRetry on network errors.\n\n## Steps\n"
        "1. Wrap the upload.\n\n## Done when\n- It retries.\n\n## Notes\nUse the backoff helper.\n",
    )
    intake(home)
    task = read_task(home, "T-0001")
    assert task.what == (
        "Retry on network errors.\n\n### Steps\n1. Wrap the upload.\n\n### Notes\n"
        "Use the backoff helper."
    )
    assert task.done_when == "- It retries."


def test_title_from_heading(home):
    drop(home, "x.md", "---\nproject: example-app\n---\n# Speed up search\nIt is slow.\n")
    intake(home)
    assert read_task(home, "T-0001").title == "Speed up search"


def test_single_project_is_used_when_none_given(home):
    (home / "config.toml").write_text("[projects.only-app]\npath = '/x'\n", encoding="utf-8")
    drop(home, "a.txt")
    intake(home)
    assert read_task(home, "T-0001").project == "only-app"
    assert state(home, "T-0001") == "queued"


def test_unknown_project_is_held_for_you(home):
    drop(home, "a.md", "---\nproject: mystery\n---\nDo it\n")
    intake(home)
    assert state(home, "T-0001") == "awaiting_approval"
    with Store.open(home) as store:
        assert "project 'mystery' is not in config.toml" in store.events("T-0001")[-1].message


def test_unreadable_file_is_kept_and_you_are_told(home):
    drop(home, "scan.pdf", b"%PDF-1.4 binary")
    intake(home)
    task = read_task(home, "T-0001")
    assert task.title == "scan"
    assert (home / "tasks" / "T-0001" / "source" / "scan.pdf").read_bytes() == b"%PDF-1.4 binary"
    assert state(home, "T-0001") == "awaiting_approval"
    with Store.open(home) as store:
        assert "can't be read" in store.events("T-0001")[-1].message


@pytest.mark.parametrize("name", ["two-changes.pdf", "two-changes.docx"])
def test_pdf_and_word_files_become_tasks(home, name):
    drop(home, name, (FIXTURES / name).read_bytes())
    intake(home)
    task = read_task(home, "T-0001")
    assert task.title == "Changes for the example app"
    assert 'Fix the spelling of "recieve" on the sign-up page.' in task.what
    assert (home / "tasks" / "T-0001" / "source" / name).read_bytes() == (
        FIXTURES / name
    ).read_bytes()


def test_scanned_pdf_waits_for_you_with_the_reason(home):
    drop(home, "scan.pdf", (FIXTURES / "scanned.pdf").read_bytes())
    intake(home)
    assert state(home, "T-0001") == "awaiting_approval"
    with Store.open(home) as store:
        reason = store.events("T-0001")[-1].message
    assert "scan.pdf can't be read: the PDF has no text in it (a scanned image?)" in reason


def test_bad_front_matter_is_noted_not_fatal(home):
    drop(home, "a.md", "---\n: : :\n---\nFix the footer\n")
    report = intake(home)
    assert len(report.tasks) == 1
    with Store.open(home) as store:
        notes = [e.message for e in store.events("T-0001") if e.kind == "note"]
    assert any("front matter ignored" in n for n in notes)


def test_bad_risk_in_front_matter_is_ignored_with_note(home):
    drop(home, "a.md", "---\nproject: example-app\nrisk: extreme\n---\nFix it\n")
    intake(home)
    assert read_task(home, "T-0001").risk is None
    with Store.open(home) as store:
        notes = [e.message for e in store.events("T-0001") if e.kind == "note"]
    assert any("risk 'extreme' ignored" in n for n in notes)


def test_untrusted_folder_waits_and_is_never_low_risk(home):
    config = home / "config.toml"
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace(
            "[intake.folder]\nenabled = true\ntrusted = true", "[intake.folder]\ntrusted = false"
        ),
        encoding="utf-8",
    )
    drop(home, "a.md", "---\nproject: example-app\nrisk: low\n---\nFix it\n")
    intake(home)
    task = read_task(home, "T-0001")
    assert task.trust == "needs-approval"
    assert task.risk == "normal"
    assert state(home, "T-0001") == "awaiting_approval"


def test_skips_hidden_temp_and_folders(home):
    drop(home, ".hidden.txt")
    drop(home, "~$draft.txt")
    drop(home, "copying.txt.part")
    (home / "inbox" / "subfolder").mkdir()
    assert intake(home).tasks == []
    assert (home / "inbox" / ".hidden.txt").exists()


def test_waits_for_files_still_being_written(home):
    drop(home, "fresh.txt", age=0)
    with Store.open(home) as store:
        report = run_intake(store, load_config(home), settle_seconds=5)
    assert report.tasks == []
    assert (home / "inbox" / "fresh.txt").exists()


def test_files_processed_in_name_order(home):
    drop(home, "b.txt", "second\n")
    drop(home, "A.txt", "first\n")
    report = intake(home)
    assert [t.title for t in report.tasks] == ["first", "second"]


def test_same_name_twice_does_not_clash(home):
    drop(home, "fix.txt", "one\n")
    intake(home)
    drop(home, "fix.txt", "two\n")
    intake(home)
    processed = sorted(p.name for p in (home / "inbox" / "processed").iterdir())
    assert processed == ["S-0001-fix.txt", "S-0002-fix.txt"]


def test_nothing_new_twice(home):
    drop(home, "a.txt")
    assert len(intake(home).tasks) == 1
    assert intake(home).tasks == []


def test_folder_switched_off(home):
    (home / "config.toml").write_text("[intake.folder]\nenabled = false\n", encoding="utf-8")
    drop(home, "a.txt")
    report = intake(home)
    assert report.tasks == [] and report.news == []
    assert (home / "inbox" / "a.txt").exists()


def test_claimed_file_is_finished_after_a_crash(home):
    drop(home, "a.txt")
    with Store.open(home) as store:
        config = load_config(home)
        adapter = FolderAdapter(store, config, settle_seconds=0)
        [item] = adapter.poll()  # file claimed (moved), then "crash" before the task is made
    assert not (home / "inbox" / "a.txt").exists()

    report = intake(home)
    assert [t.id for t in report.tasks] == ["T-0001"]
    assert report.tasks[0].source_id == item.source_id
    assert intake(home).tasks == []  # and only once


def test_task_made_but_not_marked_done_is_not_repeated(home):
    drop(home, "a.txt")
    with Store.open(home) as store:
        config = load_config(home)
        [item] = FolderAdapter(store, config, settle_seconds=0).poll()
        accept(store, config, item)  # task made, then "crash" before finish_source
    assert intake(home).tasks == []
    with Store.open(home) as store:
        assert len(store.list_tasks()) == 1


def test_run_once_command(run, home):
    drop(home, "a.md", "---\nproject: example-app\n---\nFix the header\n")
    drop(home, "scan.pdf", b"%PDF")
    code, out, _ = run("run", "--once")
    assert code == 0
    assert "T-0001  new from the inbox folder: Fix the header (queued)" in out
    assert "T-0002  new from the inbox folder: scan (awaiting_approval" in out
    assert "can't be read" in out
    # The test config's repo doesn't exist, so T-0001 stops at preflight; T-0002 waits for you.
    assert "T-0001  preflight: needs_you" in out
    assert "Waiting for you:" in out
    assert "ai-taskyard approve T-0002 or reject T-0002" in out
    code, out, _ = run("run", "--once")
    assert "new from the inbox folder" not in out
    assert "Nothing more to do for now. Tasks: 1 awaiting_approval, 1 needs_you." in out


@pytest.mark.parametrize("encoding", ["cp1252", "latin-1"])
def test_non_utf8_text_still_becomes_a_task(home, encoding):
    drop(home, "a.txt", "Café menu is wrong\n".encode(encoding))
    report = intake(home)
    assert len(report.tasks) == 1
    with Store.open(home) as store:
        notes = [e.message for e in store.events("T-0001") if e.kind == "note"]
    assert any("not valid UTF-8" in n for n in notes)


# --- one bad input never stops intake (security audit F-02, F-03) -------------------------------


def test_impossible_date_in_front_matter_is_noted_not_fatal(home):
    drop(home, "a-request.md", "---\ndue: 2024-13-01\n---\nPlease update the changelog.\n")
    drop(home, "b-good.txt", "Fix the header\n")
    report = intake(home)
    assert [t.title for t in report.tasks] == ["due: 2024-13-01", "Fix the header"]
    with Store.open(home) as store:
        notes = [e.message for e in store.events("T-0001") if e.kind == "note"]
    assert any("front matter ignored" in n for n in notes)


def test_input_that_cant_be_read_for_any_reason_is_held_for_you(home, monkeypatch):
    import ai_taskyard.intake.base as base

    real = base._read

    def breaks_on_a(item):
        if item.name.endswith("a-bad.txt"):
            raise RuntimeError("something unexpected")
        return real(item)

    monkeypatch.setattr(base, "_read", breaks_on_a)
    drop(home, "a-bad.txt")
    drop(home, "b-good.txt", "Fix the footer\n")
    report = intake(home)
    assert [t.title for t in report.tasks] == ["a-bad", "Fix the footer"]
    assert state(home, "T-0001") == "awaiting_approval"
    with Store.open(home) as store:
        why = store.events("T-0001")[-1].message
    assert "can't be read" in why and "RuntimeError: something unexpected" in why


def test_input_that_breaks_intake_is_set_aside_not_tried_again(home, monkeypatch):
    import ai_taskyard.intake.base as base

    real = base.accept

    def breaks_on_a(store, config, item):
        if item.name.endswith("a-bad.txt"):
            raise RuntimeError("something unexpected")
        return real(store, config, item)

    monkeypatch.setattr(base, "accept", breaks_on_a)
    drop(home, "a-bad.txt")
    drop(home, "b-good.txt", "Fix the footer\n")
    report = intake(home)
    assert [t.title for t in report.tasks] == ["Fix the footer"]
    [said] = [n for n in report.news if "a-bad.txt" in n]
    assert "couldn't be turned into a task (RuntimeError: something unexpected)" in said
    assert "won't be tried again" in said and "processed" in said
    again = intake(home)  # a restart doesn't replay it
    assert again.tasks == [] and not [n for n in again.news if "a-bad.txt" in n]


def test_a_source_check_that_fails_unexpectedly_is_recorded_not_fatal(home, monkeypatch):
    from ai_taskyard.intake.folder import FolderAdapter as Folder

    def broken(self):
        raise RuntimeError("the adapter broke")

    monkeypatch.setattr(Folder, "poll", broken)
    assert intake(home).tasks == []
    with Store.open(home) as store:
        health = store.source_health()["folder"]
    assert health.failed_in_row == 1


def _alias_bomb(levels: int) -> str:
    lines = ["---", 'l0: &l0 ["x","x","x","x","x","x","x","x","x","x"]']
    for n in range(1, levels):
        lines.append(f"l{n}: &l{n} [" + ",".join([f"*l{n - 1}"] * 10) + "]")
    lines += [f"title: *l{levels - 1}", f"project: *l{levels - 1}", "---"]
    return "\n".join(lines) + "\nPlease update the changelog.\n"


def test_yaml_aliases_in_front_matter_are_refused(home):
    drop(home, "bomb.md", _alias_bomb(9))  # about 500 bytes; billions of items as text
    report = intake(home)
    assert len(report.tasks) == 1
    with Store.open(home) as store:
        notes = [e.message for e in store.events("T-0001") if e.kind == "note"]
    assert any("front matter ignored" in n and "aliases" in n for n in notes)


def test_only_plain_front_matter_values_are_read(home):
    drop(home, "a.md", "---\ntitle: [one, two]\nproject: {a: b}\nrisk: [high]\n---\nFix it\n")
    intake(home)
    task = read_task(home, "T-0001")
    assert task.title == "Fix it"
    assert task.project == ""
    assert task.risk is None
