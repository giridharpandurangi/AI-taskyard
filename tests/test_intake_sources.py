"""Intake sources (SPEC.md 6.1): the first connection, and every check recorded for health."""

import os
import shutil
import time
from datetime import date

import pytest

from ai_taskyard.cli import main
from ai_taskyard.config import load_config
from ai_taskyard.doctor import WARN, run_doctor
from ai_taskyard.intake.base import MAX_CHECK_WAIT_S, Intake, check_wait
from ai_taskyard.intake.folder import FolderAdapter
from ai_taskyard.store import Store, now

CONFIG = """
[projects.app]
path = "{repo}"

[intake.folder]
enabled = {enabled}
import_existing = {import_existing}
"""


def configure(home, enabled=True, import_existing=False):
    text = CONFIG.format(
        repo=(home.parent / "repo").as_posix(),
        enabled=str(enabled).lower(),
        import_existing=str(import_existing).lower(),
    )
    (home / "config.toml").write_text(text, encoding="utf-8")


@pytest.fixture
def fresh(tmp_path):
    """A workspace whose inbox has never been switched on (made without `init`)."""
    home = tmp_path / "home"
    Store.create(home).close()
    configure(home)
    return home


def drop(home, name, text="Fix the header\n"):
    path = home / "inbox" / name
    path.write_text(text, encoding="utf-8")
    stamp = time.time() - 60
    os.utime(path, (stamp, stamp))


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def checker(store, home, clock=None):
    return Intake(store, load_config(home), settle_seconds=0, clock=clock or Clock())


# --- first connection -------------------------------------------------------------------------


def test_first_connection_skips_what_is_already_there(fresh):
    drop(fresh, "old-1.txt")
    drop(fresh, "old-2.md")
    with Store.open(fresh) as store:
        report = checker(store, fresh).check()
        assert report.tasks == []
        assert report.news == [
            "the inbox folder is switched on for the first time; what was already in it is "
            "skipped (old-1.txt, old-2.md): moved to inbox/skipped/; move a file back into the "
            "inbox to take it in"
        ]
        assert store.is_connected("folder")
    assert sorted(p.name for p in (fresh / "inbox" / "skipped").iterdir()) == [
        "old-1.txt",
        "old-2.md",
    ]
    drop(fresh, "new.txt")  # anything after that is taken in
    with Store.open(fresh) as store:
        report = checker(store, fresh).check()
    assert [task.title for task in report.tasks] == ["Fix the header"]
    assert report.news == []


def test_a_skipped_file_moved_back_is_taken_in(fresh):
    drop(fresh, "old.txt")
    with Store.open(fresh) as store:
        checker(store, fresh).check()
    (fresh / "inbox" / "skipped" / "old.txt").replace(fresh / "inbox" / "old.txt")
    with Store.open(fresh) as store:
        assert len(checker(store, fresh).check().tasks) == 1


def test_skipped_files_with_the_same_name_are_both_kept(fresh):
    skipped = fresh / "inbox" / "skipped"
    skipped.mkdir()
    (skipped / "a.txt").write_text("earlier", encoding="utf-8")
    drop(fresh, "a.txt")
    with Store.open(fresh) as store:
        checker(store, fresh).check()
    assert sorted(p.name for p in skipped.iterdir()) == ["a (2).txt", "a.txt"]


def test_import_existing_takes_everything_in(fresh):
    configure(fresh, import_existing=True)
    drop(fresh, "old.txt")
    with Store.open(fresh) as store:
        report = checker(store, fresh).check()
    assert len(report.tasks) == 1
    assert report.news == [
        "the inbox folder is switched on for the first time; what's already in it becomes "
        "tasks (import_existing = true)"
    ]


def test_init_switches_the_inbox_on(tmp_path):
    """A file dropped in after `init` and before the first `run` isn't skipped."""
    home = tmp_path / "home"
    assert main(["--workspace", str(home), "init"]) == 0
    with Store.open(home) as store:
        assert store.is_connected("folder")


def test_init_with_the_inbox_switched_off_leaves_it_for_later(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    configure(home, enabled=False)
    assert main(["--workspace", str(home), "init"]) == 0  # keeps that config
    drop(home, "early.txt")
    with Store.open(home) as store:
        assert not store.is_connected("folder")
        assert checker(store, home).check().news == []  # switched off: not checked at all
    configure(home, enabled=True)
    with Store.open(home) as store:
        report = checker(store, home).check()
    assert report.tasks == []
    assert (home / "inbox" / "skipped" / "early.txt").is_file()


def test_only_the_first_connection_skips(fresh):
    with Store.open(fresh) as store:
        checker(store, fresh).check()
    configure(fresh, enabled=False)
    with Store.open(fresh) as store:
        checker(store, fresh).check()
    drop(fresh, "while-off.txt")
    configure(fresh, enabled=True)
    with Store.open(fresh) as store:
        assert len(checker(store, fresh).check().tasks) == 1


# --- health ------------------------------------------------------------------------------------


def broken_inbox(home):
    shutil.rmtree(home / "inbox")


def test_every_check_is_recorded(home):
    with Store.open(home) as store:
        intake = checker(store, home)
        intake.check(force=True)
        intake.check(force=True)
        health = store.source_health()["folder"]
        assert (health.failed_in_row, health.healthy, health.last_error) == (0, True, "")
        assert health.last_ok
        assert store.source_checks_on(now().date()) == {"folder": (2, 0)}
        assert store.source_checks_on(date(2000, 1, 1)) == {}


def test_three_failed_checks_in_a_row_make_a_source_unhealthy(home):
    broken_inbox(home)
    with Store.open(home) as store:
        intake = checker(store, home)
        assert intake.check(force=True).news == []
        assert intake.check(force=True).news == []
        news = intake.check(force=True).news
        health = store.source_health()["folder"]
        assert health.failed_in_row == 3
        assert not health.healthy
        assert "inbox folder" in health.last_error and "is missing" in health.last_error
        assert news == [
            f"the inbox folder failed 3 checks in a row ({health.last_error}). It needs you; "
            "AI Taskyard keeps trying, less often"
        ]
        assert intake.check(force=True).news == []  # said once
        assert store.source_checks_on(now().date()) == {"folder": (0, 4)}

        (home / "inbox" / "processed").mkdir(parents=True)
        assert intake.check(force=True).news == ["the inbox folder works again"]
        health = store.source_health()["folder"]
        assert (health.failed_in_row, health.healthy) == (0, True)
        assert store.source_checks_on(now().date()) == {"folder": (1, 4)}


def test_a_failed_check_now_and_then_is_not_unhealthy(home):
    with Store.open(home) as store:
        intake = checker(store, home)
        for _ in range(5):
            broken_inbox(home)
            intake.check(force=True)
            intake.check(force=True)
            (home / "inbox" / "processed").mkdir(parents=True)
            intake.check(force=True)
            assert store.source_health()["folder"].healthy


def test_a_file_that_cant_be_moved_fails_the_check_but_not_the_others(home, monkeypatch):
    drop(home, "a.txt", "First\n")
    drop(home, "locked.txt", "Second\n")
    drop(home, "z.txt", "Third\n")
    real = FolderAdapter._claim

    def claim(self, path):
        if path.name == "locked.txt":
            raise PermissionError("in use by another program")
        return real(self, path)

    monkeypatch.setattr(FolderAdapter, "_claim", claim)
    with Store.open(home) as store:
        report = checker(store, home).check()
        assert [task.title for task in report.tasks] == ["First", "Third"]
        health = store.source_health()["folder"]
        assert health.failed_in_row == 1
        assert (
            health.last_error
            == "can't move locked.txt out of the inbox (in use by another program)"
        )
    assert (home / "inbox" / "locked.txt").is_file()
    monkeypatch.setattr(FolderAdapter, "_claim", real)
    with Store.open(home) as store:
        report = checker(store, home).check()
        assert [task.title for task in report.tasks] == ["Second"]
        assert store.source_health()["folder"].healthy


def test_a_file_that_cant_be_moved_uses_up_no_source_id(home, monkeypatch):
    drop(home, "locked.txt")

    def stuck(self, target):
        raise PermissionError("in use")

    with Store.open(home) as store:
        monkeypatch.setattr(type(home / "x"), "replace", stuck)
        checker(store, home).check()
        monkeypatch.undo()
        drop(home, "next.txt")
        checker(store, home).check()
        assert [source.id for source in store.unfinished_sources("folder")] == []
        assert store.tasks_for_source("S-0001")  # next.txt got S-0001, or locked.txt did


# --- when sources are checked ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("every", "failed", "wait"),
    [
        (10, 0, 10),
        (10, 1, 20),
        (10, 3, 80),
        (10, 9, MAX_CHECK_WAIT_S),
        (10, 500, MAX_CHECK_WAIT_S),
        (300, 1, 600),
        (300, 4, MAX_CHECK_WAIT_S),
        (3600, 2, 3600),  # a source checked hourly isn't checked more often than that
    ],
)
def test_check_wait(every, failed, wait):
    assert check_wait(every, failed) == wait


def test_sources_are_checked_when_due_and_less_often_while_failing(home):
    clock = Clock()
    with Store.open(home) as store:
        intake = checker(store, home, clock)
        intake.check()
        drop(home, "a.txt")
        clock.now += 9
        assert intake.check().tasks == []  # not due yet
        clock.now += 1
        assert len(intake.check().tasks) == 1  # due after 10 seconds

        broken_inbox(home)
        clock.now += 10
        intake.check()  # failed once: next check in 20 seconds
        clock.now += 19
        intake.check()
        assert store.source_health()["folder"].failed_in_row == 1
        clock.now += 1
        intake.check()
        assert store.source_health()["folder"].failed_in_row == 2


# --- where you see it --------------------------------------------------------------------------


def test_doctor_and_run_once_show_an_unhealthy_source(home, run):
    broken_inbox(home)
    with Store.open(home) as store:
        intake = checker(store, home)
        for _ in range(3):
            intake.check(force=True)
    warnings = [f.message for s in run_doctor(home) for f in s.findings if f.level == WARN]
    assert any(
        w.startswith("inbox folder: unhealthy since ") and "3 failed checks in a row" in w
        for w in warnings
    )
    code, out, _ = run("run", "--once")
    assert code == 0
    assert "the inbox folder failed" not in out  # already said; it's now a 4th failure
    assert "Intake sources that need you (AI Taskyard keeps trying them):" in out
    assert "  the inbox folder: 4 failed checks in a row; last error: " in out
