"""The email adapter (SPEC.md 6.1 and 10), against the fake IMAP server: no network."""

import shutil
import ssl
from pathlib import Path

import pytest

from ai_taskyard.config import ConfigError, load_config
from ai_taskyard.intake import email_imap
from ai_taskyard.intake.base import Intake
from ai_taskyard.intake.email_imap import (
    CHECK_EVERY_S,
    MAX_ATTACHMENTS_READ,
    EmailAdapter,
    email_text,
    html_to_text,
    mailbox_name,
    title_and_project,
)
from ai_taskyard.intake.read import read_file
from ai_taskyard.models import Task
from ai_taskyard.store import Store
from fakeimap import (
    FAILED,
    FOLDER,
    LOGIN_ENV,
    PASSED,
    PASSWORD,
    USER,
    FakeMailServer,
    make_email,
)

FIXTURES = Path(__file__).parent / "fixtures"
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

CONFIG = """
{projects}
[intake.folder]
enabled = false

[intake.email]
enabled = true
trusted = {trusted}
import_existing = {import_existing}
host = "imap.example.com"
folder = "{folder}"
allow_senders = ["You@Example.com"]
"""


def configure(home, *, trusted=False, import_existing=False, projects=("shop",), folder=FOLDER):
    repo = (home.parent / "repo").as_posix()
    listed = "".join(f'[projects.{name}]\npath = "{repo}"\n' for name in projects)
    text = CONFIG.format(
        projects=listed,
        trusted=str(trusted).lower(),
        import_existing=str(import_existing).lower(),
        folder=folder,
    )
    (home / "config.toml").write_text(text, encoding="utf-8")


@pytest.fixture
def ws(tmp_path):
    home = tmp_path / "home"
    Store.create(home).close()
    configure(home)
    return home


@pytest.fixture
def mail(monkeypatch):
    server = FakeMailServer()
    monkeypatch.setattr(email_imap, "connect_imap", server.connect)
    for name, value in LOGIN_ENV.items():
        monkeypatch.setenv(name, value)
    return server


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def check(home):
    with Store.open(home) as store:
        return Intake(store, load_config(home), settle_seconds=0, clock=Clock()).check(force=True)


def read_task(home, task_id) -> Task:
    return Task.from_markdown((home / "tasks" / task_id / "task.md").read_text(encoding="utf-8"))


def notes(home, task_id) -> list[str]:
    with Store.open(home) as store:
        return [event.message for event in store.events(task_id)]


def health(home):
    with Store.open(home) as store:
        return store.source_health()["email"]


def connected(home):
    """Switch the mailbox on while the folder is empty, so new emails are taken."""
    assert check(home).tasks == []


# --- taking emails -----------------------------------------------------------------------------


def test_first_connection_skips_what_is_in_the_folder(ws, mail):
    mail.deliver(make_email("Old one"))
    mail.deliver(make_email("Old two"))
    report = check(ws)
    assert report.tasks == []
    assert report.news == [
        "the mailbox is switched on for the first time; what was already in it is skipped "
        "(2 emails): they stay in the mail folder 'agent-tasks', untouched; to take one in "
        "after all, move it out of the folder and back, or forward it again"
    ]
    mail.deliver(make_email())
    report = check(ws)
    assert [task.title for task in report.tasks] == ["Fix the header"]
    assert report.states == {"T-0001": "awaiting_approval"}
    assert report.waiting_because == {"T-0001": "email is not a trusted source"}
    assert check(ws).tasks == []  # each email is taken once
    assert mail.addresses[0] == ("imap.example.com", 993)
    assert mail.sent("EXAMINE")  # read-only
    assert not mail.changed_anything()
    assert mail.open_connections == 0  # always logged out


def test_email_becomes_a_task_with_its_text_and_the_original(ws, mail):
    connected(ws)
    raw = make_email("Re: Fix the header", "The header overlaps the logo on phones.\n\nThanks!")
    mail.deliver(raw)
    [task] = check(ws).tasks
    saved = read_task(ws, task.id)
    assert saved.title == "Fix the header"
    assert saved.what == "The header overlaps the logo on phones.\n\nThanks!"
    assert (saved.source, saved.trust, saved.risk, saved.project) == (
        "email",
        "needs-approval",
        "normal",  # never low from an untrusted source
        "shop",  # the only project
    )
    kept = ws / "tasks" / task.id / "source" / "Re-Fix-the-header.eml"
    assert kept.read_bytes() == raw
    assert (ws / "inbox" / "processed" / "S-0001-Re-Fix-the-header.eml").is_file()
    said = notes(ws, task.id)
    assert said[0] == "from email (Re-Fix-the-header.eml)"
    assert "sent by Owner <you@example.com> on Thu, 03 Dec 2026 10:00:00 +0000" in said
    assert (
        "the mail server's sender check (mx.example.net): DMARC pass, DKIM pass, SPF pass" in said
    )
    with Store.open(ws) as store:
        assert store.split_waiting(task.id)  # split once you approve it


def test_import_existing_takes_what_is_there(ws, mail):
    configure(ws, import_existing=True)
    mail.deliver(make_email("One"))
    mail.deliver(make_email("Two"))
    report = check(ws)
    assert [task.title for task in report.tasks] == ["One", "Two"]
    assert report.news[0].endswith("becomes tasks (import_existing = true)")


def test_only_allowed_senders(ws, mail):
    connected(ws)
    mail.deliver(make_email("Buy now", sender="Offers <offers@spam.example>"))
    mail.deliver(make_email("Looks like you", sender='"you@example.com" <attacker@evil.example>'))
    mail.deliver(make_email("Two senders", sender="you@example.com, other@example.com"))
    mail.deliver(make_email("Fine", sender="YOU@example.COM"))
    report = check(ws)
    assert [task.title for task in report.tasks] == ["Fine"]
    assert len(report.news) == 3
    assert report.news[0] == (
        "skipped an email from Offers <offers@spam.example> (Buy now): its sender isn't in "
        "allow_senders"
    )
    assert "attacker@evil.example" in report.news[1]
    assert "(Two senders): its sender isn't in allow_senders" in report.news[2]
    # Only the sender and subject of a skipped email are downloaded, never its content.
    assert mail.sent("UID FETCH 4 (BODY.PEEK[])")
    assert not [c for c in mail.sent("UID FETCH") if "BODY.PEEK[]" in c and " 4 " not in c]
    assert check(ws).news == []  # you're told once


def test_sender_too_broken_to_read_is_skipped(ws, mail):
    connected(ws)
    mail.deliver(b"From: <<<@>>> ,,;\r\nSubject: Odd\r\n\r\nHello\r\n")
    report = check(ws)
    assert report.tasks == []
    assert report.news[0].endswith("(Odd): its sender isn't in allow_senders")
    assert health(ws).healthy


def test_too_big_email_is_skipped(ws, mail, monkeypatch):
    monkeypatch.setattr(email_imap, "MAX_EMAIL_BYTES", 2000)
    mail.size_after_literal = True  # some servers send the size after the headers
    connected(ws)
    mail.deliver(make_email("Huge", "x" * 3000))
    report = check(ws)
    assert report.tasks == []
    assert report.news == [
        "skipped an email from Owner <you@example.com> (Huge): it's too big (0 MB; the limit "
        "is 0 MB)"
    ]


def test_replies_shaped_like_other_servers(ws, mail):
    mail.size_after_literal = True
    mail.noise = True  # another email's flags come first in the reply
    connected(ws)
    mail.deliver(make_email())
    assert [task.title for task in check(ws).tasks] == ["Fix the header"]


def test_many_new_emails_are_taken_a_few_at_a_time(ws, mail, monkeypatch):
    monkeypatch.setattr(email_imap, "MAX_PER_CHECK", 2)
    clock = Clock()
    with Store.open(ws) as store:
        intake = Intake(store, load_config(ws), settle_seconds=0, clock=clock)
        intake.check()  # switched on
        for number in range(3):
            mail.deliver(make_email(f"Task {number}"))
        assert intake.check().tasks == []  # not due for 5 minutes
        clock.now += CHECK_EVERY_S
        assert [task.title for task in intake.check().tasks] == ["Task 0", "Task 1"]
        assert [task.title for task in intake.check().tasks] == ["Task 2"]  # straight after
        assert intake.check().tasks == []  # then every 5 minutes again


def test_folder_reset_on_the_server(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    assert len(check(ws).tasks) == 1
    mail.reset_folder()
    mail.deliver(make_email("Two"))
    report = check(ws)
    assert report.tasks == []
    assert "'agent-tasks' was reset on the mail server (its UIDVALIDITY changed)" in report.news[0]
    assert "The 2 emails in it now are skipped" in report.news[0]
    mail.deliver(make_email("Three"))
    assert [task.title for task in check(ws).tasks] == ["Three"]


def test_folder_name_with_other_letters(ws, mail):
    configure(ws, folder="Aufträge")
    mail.folders = {"Auftr&AOQ-ge": mail.folders[FOLDER]}  # how IMAP spells it
    connected(ws)
    mail.deliver(make_email(), folder="Auftr&AOQ-ge")
    assert len(check(ws).tasks) == 1
    assert mail.sent('EXAMINE "Auftr&AOQ-ge"')


# --- what the task says ------------------------------------------------------------------------


def test_html_email(ws, mail):
    connected(ws)
    html = (
        "<html><head><style>p {color: red}</style></head><body><p>Please fix the "
        "<b>header</b>.</p><ul><li>Logo overlaps</li><li>See <a href='https://example.com/b/1'>"
        "the bug</a></li></ul><script>alert(1)</script></body></html>"
    )
    mail.deliver(make_email(body="", html=html))
    [task] = check(ws).tasks
    assert read_task(ws, task.id).what == (
        "Please fix the header.\n\n- Logo overlaps\n- See the bug (https://example.com/b/1)"
    )


def test_plain_text_is_used_when_there_is_html_too(ws, mail):
    connected(ws)
    mail.deliver(make_email(body="Plain words.", html="<p>HTML words.</p>"))
    [task] = check(ws).tasks
    assert read_task(ws, task.id).what == "Plain words."


def test_attachments_are_read_into_the_task(ws, mail):
    connected(ws)
    word = (FIXTURES / "two-changes.docx").read_bytes()
    attachments = (
        ("notes.txt", b"Use the blue logo.\n", "text/plain"),
        ("changes.docx", word, WORD),
        ("../../screenshot.png", b"\x89PNG\r\n", "image/png"),
    )
    mail.deliver(make_email(body="Details attached.", attachments=attachments))
    [task] = check(ws).tasks
    word_text = read_file(FIXTURES / "two-changes.docx").text.strip()
    what = read_task(ws, task.id).what
    assert what.startswith(
        "Details attached.\n\n### Attachment: notes.txt\n\nUse the blue logo.\n\n"
        "### Attachment: changes.docx\n\n"
    )
    assert word_text.splitlines()[-1] in what
    said = notes(ws, task.id)
    assert (
        "screenshot.png is kept in the email, but can't be read: .png files can't be read" in said
    )
    assert [p.name for p in (ws / "tasks" / task.id / "source").iterdir()] == ["Fix-the-header.eml"]


def test_task_file_written_in_an_email_keeps_its_attachments(ws, mail):
    connected(ws)
    body = "## What\nFix the header.\n\n## Done when\n- It no longer overlaps the logo."
    attachments = (("notes.txt", b"Use the blue logo.", "text/plain"),)
    mail.deliver(make_email("Header", body, attachments=attachments))
    [task] = check(ws).tasks
    saved = read_task(ws, task.id)
    assert saved.what == "Fix the header.\n\n### Attachment: notes.txt\n\nUse the blue logo."
    assert saved.done_when == "- It no longer overlaps the logo."
    with Store.open(ws) as store:
        assert not store.split_waiting(task.id)  # written as one task


def test_forwarded_email(ws, mail):
    connected(ws)
    inner = make_email(
        "Website is down", "The site shows an error 500.", sender="Client <c@customer.example>"
    )
    mail.deliver(make_email("Fwd: Website is down", "Can you look at this?", forwarded=inner))
    [task] = check(ws).tasks
    saved = read_task(ws, task.id)
    assert saved.title == "Website is down"
    assert saved.what == (
        "Can you look at this?\n\n### Forwarded email: Website is down\n\n"
        "From: Client <c@customer.example>\nDate: Thu, 03 Dec 2026 10:00:00 +0000\n"
        "Subject: Website is down\n\nThe site shows an error 500."
    )


def test_subject_tag_picks_the_project(ws, mail):
    configure(ws, projects=("shop", "blog"))
    connected(ws)
    mail.deliver(make_email("[Blog] Fix the header"))
    mail.deliver(make_email("Re: [shop] Fwd: New logo"))
    mail.deliver(make_email("[shpo] Typo"))
    mail.deliver(make_email("No tag"))
    mail.deliver(make_email("In the body", "---\nproject: blog\n---\nFix the footer."))
    tasks = check(ws).tasks
    assert [(task.title, task.project) for task in tasks] == [
        ("Fix the header", "blog"),
        ("New logo", "shop"),
        ("[shpo] Typo", ""),
        ("No tag", ""),
        ("In the body", "blog"),
    ]
    assert notes(ws, "T-0003")[-1] == (
        "needs a look: no project given: [shpo] at the start of the subject isn't a project in "
        "config.toml (projects: shop, blog)"
    )
    assert notes(ws, "T-0004")[-1] == (
        "needs a look: no project given: start the email's subject with the project's name in "
        "brackets, like [shop]"
    )


def test_no_subject(ws, mail):
    connected(ws)
    mail.deliver(make_email("", "Fix the header\nIt overlaps the logo."))
    [task] = check(ws).tasks
    assert task.title == "Fix the header"


def test_long_email_is_cut(ws, mail, monkeypatch):
    monkeypatch.setattr(email_imap, "MAX_TEXT_CHARS", 20)
    connected(ws)
    mail.deliver(make_email(body="a" * 50))
    [task] = check(ws).tasks
    assert read_task(ws, task.id).what == "a" * 20
    assert (
        "only the email's first 20 characters are used; the whole email is kept with the task"
        in notes(ws, task.id)
    )


def test_an_email_that_cant_be_read_still_becomes_a_task(ws, mail, monkeypatch):
    def broken(message, depth=0):
        raise ValueError("bad MIME structure")

    monkeypatch.setattr(email_imap, "email_text", broken)
    configure(ws, trusted=True)
    connected(ws)
    mail.deliver(make_email("Odd one"))
    report = check(ws)
    assert report.states == {"T-0001": "awaiting_approval"}
    assert report.waiting_because == {"T-0001": "its text couldn't be read"}
    assert "the email couldn't be read (bad MIME structure); it's kept with the task" in notes(
        ws, "T-0001"
    )


# --- the sender check --------------------------------------------------------------------------


def test_sender_check_notes(ws, mail):
    connected(ws)
    mail.deliver(make_email("Passed"))
    mail.deliver(make_email("Failed", auth=FAILED))
    mail.deliver(make_email("Unchecked", auth=None))
    # A header the sender wrote themselves comes below the one your mail server added.
    forged = make_email("Forged", auth="evil.example; dmarc=pass")
    mail.deliver(b"Authentication-Results: mx.example.net; dmarc=fail\r\n" + forged)
    report = check(ws)
    assert "the mail server's sender check (mx.example.net): DMARC pass, DKIM pass, SPF pass" in (
        notes(ws, "T-0001")
    )
    # A failed check is also said when the task waits for you.
    assert report.waiting_because == {
        "T-0001": "email is not a trusted source",
        "T-0002": "email is not a trusted source; the mail server's sender check failed",
        "T-0003": "email is not a trusted source",
        "T-0004": "email is not a trusted source; the mail server's sender check failed",
    }
    assert (
        "the mail server's sender check FAILED (mx.example.net): DMARC fail, DKIM none, SPF "
        "softfail. This email may not be from who it says" in notes(ws, "T-0002")
    )
    assert (
        "the mail server's sender check: none (no Authentication-Results header), so the From "
        "address isn't confirmed" in notes(ws, "T-0003")
    )
    assert any("sender check FAILED (mx.example.net): DMARC fail" in n for n in notes(ws, "T-0004"))


def test_trusted_email_still_waits_when_the_sender_isnt_confirmed(ws, mail):
    configure(ws, trusted=True)
    connected(ws)
    mail.deliver(make_email("Confirmed"))
    mail.deliver(make_email("Unconfirmed", auth=None))
    mail.deliver(make_email("Failed", auth=FAILED))
    report = check(ws)
    assert report.states == {
        "T-0001": "queued",
        "T-0002": "awaiting_approval",
        "T-0003": "awaiting_approval",
    }
    assert report.waiting_because == {
        "T-0002": "the mail server didn't confirm who sent it",
        "T-0003": "the mail server's sender check failed",
    }
    assert read_task(ws, "T-0001").trust == "trusted"
    assert (read_task(ws, "T-0002").trust, read_task(ws, "T-0002").risk) == (
        "needs-approval",
        "normal",
    )


# --- when the mailbox can't be checked ---------------------------------------------------------


def test_login_refused(ws, mail):
    mail.logins[USER] = "a-different-password"
    with Store.open(ws) as store:
        intake = Intake(store, load_config(ws), settle_seconds=0, clock=Clock())
        for _ in range(3):
            report = intake.check(force=True)
        assert not store.is_connected("email")  # switched on once it works
    state = health(ws)
    assert (state.failed_in_row, state.healthy) == (3, False)
    assert state.last_error == (
        "imap.example.com:993 refused the login in AI_TASKYARD_IMAP_USER / "
        "AI_TASKYARD_IMAP_PASSWORD: [AUTHENTICATIONFAILED] Invalid credentials (Failure)"
    )
    assert PASSWORD not in state.last_error
    assert report.news == [
        f"the mailbox failed 3 checks in a row ({state.last_error}). It needs you; AI Taskyard "
        "keeps trying, less often"
    ]
    assert mail.open_connections == 0


def test_login_details_missing(ws, mail, monkeypatch):
    monkeypatch.delenv("AI_TASKYARD_IMAP_PASSWORD")
    check(ws)
    assert health(ws).last_error == (
        "AI_TASKYARD_IMAP_PASSWORD is not set: put the mailbox's user name and password in "
        "these environment variables (an app password, if your provider offers them)"
    )
    assert mail.addresses == []  # it didn't even connect


def test_login_details_under_other_names(ws, mail, monkeypatch):
    text = (ws / "config.toml").read_text(encoding="utf-8")
    text = text.replace('host = "', 'username_env = "MY_MAIL_USER"\nhost = "')
    (ws / "config.toml").write_text(text, encoding="utf-8")
    monkeypatch.delenv("AI_TASKYARD_IMAP_USER")
    monkeypatch.setenv("MY_MAIL_USER", USER)
    check(ws)
    assert health(ws).healthy and health(ws).last_ok


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            ConnectionRefusedError(111, "Connection refused"),
            "can't connect to imap.example.com:993: Connection refused",
        ),
        (TimeoutError("timed out"), "can't connect to imap.example.com:993: timed out"),
    ],
)
def test_server_unreachable(ws, mail, error, expected):
    mail.connect_error = error
    check(ws)
    assert health(ws).last_error == expected


def test_certificate_that_doesnt_check_out(ws, mail):
    error = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] verify failed")
    error.verify_message = "certificate has expired"
    mail.connect_error = error
    check(ws)
    assert health(ws).last_error == (
        "can't confirm the mail server is imap.example.com: its TLS certificate didn't check out "
        "(certificate has expired)"
    )


def test_missing_mail_folder(ws, mail):
    mail.folders = {}
    check(ws)
    assert health(ws).last_error == (
        "the mail folder 'agent-tasks' can't be opened: [NONEXISTENT] Unknown Mailbox: "
        "agent-tasks (Failure)"
    )


def test_connection_lost_part_way(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    mail.deliver(make_email("Two"))
    mail.break_on = "UID FETCH 2"
    report = check(ws)
    assert [task.title for task in report.tasks] == ["One"]  # what was saved still counts
    assert health(ws).last_error == (
        "lost the connection to imap.example.com:993: socket error: EOF occurred in violation "
        "of protocol"
    )
    mail.break_on = ""
    assert [task.title for task in check(ws).tasks] == ["Two"]
    assert health(ws).healthy


def test_server_error(ws, mail):
    connected(ws)
    mail.refuse = "UID SEARCH"
    check(ws)
    assert health(ws).last_error == (
        "imap.example.com:993 answered with an error: UID command error: BAD "
        "[b'Error in IMAP command']"
    )


def test_news_is_kept_when_the_check_fails(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    with Store.open(ws) as store:
        [item] = EmailAdapter(store, load_config(ws)).poll()
    item.file.unlink()
    mail.logins.clear()
    report = check(ws)
    assert report.news == [
        "the saved copy of an email (S-0001-One.eml) is missing, so it wasn't taken in; forward "
        "it again to take it in"
    ]
    assert health(ws).failed_in_row == 1  # and the check counts as failed


def test_email_that_cant_be_saved_is_taken_later(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    processed = ws / "inbox" / "processed"
    shutil.rmtree(processed)
    processed.write_text("not a folder", encoding="utf-8")
    assert check(ws).tasks == []
    assert health(ws).last_error.startswith("can't save an email in ")
    processed.unlink()
    processed.mkdir()
    [task] = check(ws).tasks
    assert (task.title, task.source_id) == ("One", "S-0001")


def test_saved_email_becomes_a_task_after_a_crash(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    with Store.open(ws) as store:
        [item] = EmailAdapter(store, load_config(ws)).poll()  # saved, then AI Taskyard stops
    mail.commands.clear()
    [task] = check(ws).tasks
    assert (task.title, task.source_id) == ("One", item.source_id)
    assert not [c for c in mail.sent("UID FETCH") if "BODY.PEEK[]" in c]  # not downloaded again
    assert check(ws).tasks == []


def test_saved_copy_missing_after_a_crash(ws, mail):
    connected(ws)
    mail.deliver(make_email("One"))
    with Store.open(ws) as store:
        [item] = EmailAdapter(store, load_config(ws)).poll()
    item.file.unlink()
    report = check(ws)
    assert report.tasks == []
    assert report.news == [
        "the saved copy of an email (S-0001-One.eml) is missing, so it wasn't taken in; forward "
        "it again to take it in"
    ]


# --- running ---------------------------------------------------------------------------------

EMAIL_SECTION = """
[intake.email]
enabled = true
host = "imap.example.com"
folder = "agent-tasks"
allow_senders = ["you@example.com"]
"""


def test_run_once_takes_email(run, home, mail):
    with (home / "config.toml").open("a", encoding="utf-8") as config:
        config.write(EMAIL_SECTION)
    mail.deliver(make_email("Old"))
    code, out, _ = run("run", "--once")
    assert code == 0
    assert (
        "the mailbox is switched on for the first time; what was already in it is skipped " in out
    )
    mail.deliver(make_email("[example-app] Fix the header"))
    code, out, _ = run("run", "--once")
    assert (
        "T-0001  new from the mailbox: Fix the header (awaiting_approval: email is not a trusted "
        "source)" in out
    )
    assert "ai-taskyard approve T-0001 or reject T-0001" in out


# --- settings ----------------------------------------------------------------------------------


def test_email_is_off_and_untrusted_by_default(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("", encoding="utf-8")
    email = load_config(home).email
    assert (email.enabled, email.trusted, email.import_existing, email.port) == (
        False,
        False,
        False,
        993,
    )
    assert (email.username_env, email.password_env) == (
        "AI_TASKYARD_IMAP_USER",
        "AI_TASKYARD_IMAP_PASSWORD",
    )


def test_email_settings(ws):
    email = load_config(ws).email
    assert (email.host, email.folder, email.allow_senders) == (
        "imap.example.com",
        "agent-tasks",
        ["you@example.com"],
    )


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ("enabled = true", "[intake.email] is switched on but has no host, folder, allow_senders"),
        ('allow_senders = ["you"]', "[intake.email] allow_senders: 'you' isn't an email address"),
        ('password = "hunter2"', "[intake.email] has unknown settings: password"),
        ("port = 0", "[intake.email] port must be a whole number from 1 to 65535"),
        ('port = "993"', "[intake.email] port must be a whole number from 1 to 65535"),
        (
            'password_env = "hunter2 secret"',
            "[intake.email] password_env must be the name of an environment variable",
        ),
    ],
)
def test_email_setting_mistakes(tmp_path, section, message):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text(f"[intake.email]\n{section}\n", encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        load_config(home)
    assert message in str(caught.value)
    assert "hunter2" not in str(caught.value)  # a value put there by mistake is never shown


# --- small parts -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("folder", "sent"),
    [
        ("agent-tasks", '"agent-tasks"'),
        ("Tasks for AI", '"Tasks for AI"'),
        ("R&D", '"R&-D"'),
        ("Entwürfe", '"Entw&APw-rfe"'),
        ("~peter/mail/日本語/台北", '"~peter/mail/&ZeVnLIqe-/&U,BTFw-"'),  # RFC 3501's example
        ('say "hi"', '"say \\"hi\\""'),
    ],
)
def test_mailbox_name(folder, sent):
    assert mailbox_name(folder) == sent


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Fix the header", ("Fix the header", None, "")),
        ("[shop] Fix the header", ("Fix the header", "shop", "")),
        ("RE: Fwd: [SHOP]   Fix the  header", ("Fix the header", "shop", "")),
        ("[External] Fix the header", ("[External] Fix the header", None, "External")),
        ("[shop]", ("", "shop", "")),
    ],
)
def test_title_and_project(subject, expected):
    assert title_and_project(subject, ["blog", "shop"]) == expected


def test_html_to_text():
    html = (
        "<div>First line<br>second line</div><p>A &amp; B &lt;ok&gt;</p>"
        "<pre>keep   these\n  spaces</pre><p>Mail <a href='mailto:you@example.com'>"
        "you@example.com</a></p>"
    )
    assert html_to_text(html) == (
        "First line\nsecond line\n\nA & B <ok>\n\nkeep   these\nspaces\n\nMail you@example.com"
    )


# --- the sender check reads only the server's own results (security audit F-04) ---------------


def _checked(auth: str, sender: str = "Owner <you@example.com>"):
    from email.message import EmailMessage

    from ai_taskyard.intake.email_imap import sender_check

    message = EmailMessage()
    message["Authentication-Results"] = auth
    message["From"] = sender
    return sender_check(message)


@pytest.mark.parametrize(
    "auth",
    [
        "mx.example.net; spf=softfail smtp.mailfrom=dmarc=pass@attacker.example; dmarc=fail "
        "(p=NONE) header.from=example.com",
        'mx.example.net; spf=pass smtp.mailfrom="x;dmarc=pass@attacker.example"; dmarc=fail '
        "header.from=example.com",
        "mx.example.net; spf=pass (dmarc=pass) smtp.mailfrom=a@attacker.example; dmarc=fail "
        "header.from=example.com",
    ],
)
def test_a_dmarc_pass_the_sender_wrote_is_not_read_as_the_servers(auth):
    check = _checked(auth)
    assert not check.confirmed
    assert check.failed
    assert check.verdicts["dmarc"] == "fail"


def test_a_pass_in_an_spf_comment_doesnt_hide_dmarc_none():
    check = _checked(
        "mx.example.net; dkim=none; spf=pass (mx.example.net: domain of "
        "dmarc=pass@attacker.example designates 192.0.2.1 as permitted sender) "
        "smtp.mailfrom=dmarc=pass@attacker.example; dmarc=none header.from=example.com"
    )
    assert not check.confirmed and not check.failed
    assert check.verdicts == {"dmarc": "none", "dkim": "none", "spf": "pass"}


def test_a_dmarc_pass_for_another_domain_doesnt_confirm_the_sender():
    check = _checked("mx.example.net; dmarc=pass header.from=attacker.example")
    assert not check.confirmed and not check.failed
    assert "but for attacker.example, not the From address's domain" in check.note
    assert not _checked("mx.example.net; dmarc=pass").confirmed  # no domain named at all


def test_the_servers_own_pass_confirms_the_sender():
    assert _checked(PASSED).confirmed
    assert _checked("mx.example.net; dmarc = pass header.from = Example.COM.").confirmed
    assert _checked('mx.example.net; dmarc=pass (aligned) header.from="example.com"').confirmed
    assert not _checked(PASSED, sender="Other <someone@other.example>").confirmed


def test_html_to_text_takes_linear_time_on_nested_links():
    """Security audit F-10: each closing link re-read all the text since it opened."""
    import time

    nested = "<a href='https://example.com/x'>" * 1_000_000 + "text" + "</a>" * 1_000_000
    started = time.process_time()
    html_to_text(nested)
    assert time.process_time() - started < 20  # quadratic took hours
    small = "<a href='https://a.example'>x <a href='https://b.example'>y</a></a> done"
    assert html_to_text(small) == "x y (https://b.example) (https://a.example) done"


def test_an_email_full_of_attachments_is_read_only_as_far_as_a_task_takes(monkeypatch):
    """Security audit NV-01: every attachment's text was read and held before the email's text
    was cut, so a 25 MB email of small, tightly packed attachments took gigabytes."""
    from email import message_from_bytes, policy

    from ai_taskyard.intake.read.common import MAX_TEXT_CHARS

    read = []
    monkeypatch.setattr(email_imap, "read_file", lambda path: read.append(path) or read_file(path))

    def text_of(attachments):
        raw = make_email(body="See attached.", attachments=attachments)
        return email_text(message_from_bytes(raw, policy=policy.default))

    big = tuple((f"part{n}.txt", b"x" * 30_000, "text/plain") for n in range(80))
    text, notes = text_of(big)
    assert len(read) == 4  # 4 x 30,000 characters: already more than a task takes
    assert len(text) == MAX_TEXT_CHARS
    assert any(note.startswith("76 more attachments weren't read") for note in notes)

    read.clear()
    small = tuple((f"part{n}.txt", b"y", "text/plain") for n in range(60))
    text, notes = text_of(small)
    assert len(read) == MAX_ATTACHMENTS_READ
    assert any(note.startswith("10 more attachments weren't read") for note in notes)


def test_a_from_header_python_has_to_guess_at_is_no_allowed_sender(ws, mail):
    """Security audit NV-02: `you@example.com <attacker@...>` and similar broken From values
    read as the allowed address. Forms real mail uses still count."""
    connected(ws)
    for n, sender in enumerate(
        (
            "you@example.com <attacker@attacker.example>",
            "<you@example.com>attacker@attacker.example",
            "you@example.com:attacker@attacker.example;",
        )
    ):
        mail.deliver(f"From: {sender}\r\nSubject: Guess {n}\r\n\r\nHello\r\n".encode())
    dotted = make_email("Dotted name")  # a dot in the name, unquoted, as some mail apps send
    mail.deliver(dotted.replace(b"From: Owner <you@", b"From: Some.One <you@"))
    report = check(ws)
    assert [task.title for task in report.tasks] == ["Dotted name"]
    assert len(report.news) == 3
    assert all("its sender isn't in allow_senders" in news for news in report.news)
