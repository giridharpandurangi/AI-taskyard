"""The email adapter (SPEC.md 6.1): emails in one mail folder become tasks.

AI Taskyard logs in to the mail server over TLS (an encrypted connection; the server's
certificate must check out) with the user name and password from two environment variables,
and opens the folder read-only: it never changes, moves or marks your email. It remembers how
far it got by the folder's IMAP numbers (UIDs), so each email is taken once.

Only emails from an address in `allow_senders` are taken. Others are skipped, and you're told,
without downloading more than their sender and subject. A From address can be faked, so each
task also gets a note with the mail server's own check of the sender (its Authentication-Results
header), and email is not a trusted source by default: its tasks wait for your approval before
any AI reads them. If you make email trusted, an email whose sender the server didn't confirm
still waits for you.

The email is kept with its task as an .eml file. Its text is the body (the plain text version,
or the HTML one turned into text), then the text of each attachment, read with the same readers
as the inbox folder. A subject that starts with a project's name in brackets, like
"[shop] Fix the login page", picks the project.

Each email is first saved to `inbox/processed/` (claimed), and the folder position moves past it
in the same step. If AI Taskyard stops before the task is made, the next check finishes the job.
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import mimetypes
import os
import re
import ssl
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from email import policy
from email.errors import InvalidHeaderDefect
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser
from pathlib import Path
from typing import Protocol

from ai_taskyard.config import Config, EmailSettings
from ai_taskyard.intake.base import IncomingItem, one_line, source_label
from ai_taskyard.intake.read import read_file
from ai_taskyard.intake.read.common import MAX_TEXT_CHARS
from ai_taskyard.redact import printable
from ai_taskyard.store import Store

ADAPTER = "email"
CHECK_EVERY_S = 5 * 60  # SPEC.md section 12
TIMEOUT_S = 30  # to connect to the mail server, and for each of its replies
MAX_EMAIL_BYTES = 25 * 1024 * 1024  # a bigger email is skipped, and you're told
MAX_PER_CHECK = 20  # any more are taken at the next check, straight after
MAX_FORWARD_DEPTH = 3  # forwarded emails inside forwarded emails
MAX_ATTACHMENTS_READ = 50  # per email, forwarded ones in it included; all are kept
LONGEST_REASON = 200  # characters of a mail server's error shown to you


class MailError(OSError):
    """The mailbox can't be checked: no login details, no connection, login refused, ..."""


class _SaveFailed(Exception):
    """An email couldn't be saved here (disk full, say). It's taken at a later check."""


class Mailbox(Protocol):
    """The parts of `imaplib.IMAP4_SSL` this adapter uses (tests use a fake one)."""

    def login(self, user: str, password: str) -> tuple[str, list]: ...

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list]: ...

    def response(self, code: str) -> tuple[str, list]: ...

    def uid(self, command: str, *args: str) -> tuple[str, list]: ...

    def logout(self) -> tuple[str, list]: ...


def connect_imap(host: str, port: int) -> Mailbox:
    """An encrypted connection to the mail server. Its certificate must be valid for `host`."""
    context = ssl.create_default_context()
    return imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=TIMEOUT_S)


@dataclass
class OpenFolder:
    imap: Mailbox
    uidvalidity: int  # changes if the server resets the folder's UIDs
    count: int  # emails in it


def login_details(settings: EmailSettings, env: Mapping[str, str]) -> tuple[str, str]:
    missing = [name for name in (settings.username_env, settings.password_env) if not env.get(name)]
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        raise MailError(
            f"{' and '.join(missing)} {verb} not set: put the mailbox's user name and password "
            "in these environment variables (an app password, if your provider offers them)"
        )
    return env[settings.username_env], env[settings.password_env]


@contextlib.contextmanager
def open_folder(
    settings: EmailSettings,
    env: Mapping[str, str],
    connect: Callable[[str, int], Mailbox],
) -> Iterator[OpenFolder]:
    """Log in and open the mail folder read-only. Any problem is raised as a MailError."""
    user, password = login_details(settings, env)
    where = f"{settings.host}:{settings.port}"
    try:
        imap = connect(settings.host, settings.port)
    except ssl.SSLCertVerificationError as exc:
        raise MailError(
            f"can't confirm the mail server is {settings.host}: its TLS certificate didn't "
            f"check out ({_why(getattr(exc, 'verify_message', '') or exc)})"
        ) from None
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailError(f"can't connect to {where}: {_why(exc)}") from None
    try:
        try:
            imap.login(user, password)
        except imaplib.IMAP4.error as exc:
            raise MailError(
                f"{where} refused the login in {settings.username_env} / "
                f"{settings.password_env}: {_why(exc)}"
            ) from None
        except UnicodeEncodeError:
            raise MailError(
                f"the login in {settings.username_env} / {settings.password_env} has characters "
                "IMAP can't send (only ASCII); use an app password"
            ) from None
        status, data = imap.select(mailbox_name(settings.folder), readonly=True)
        if status != "OK":
            raise MailError(f"the mail folder {settings.folder!r} can't be opened: {_why(data)}")
        uidvalidity = _first_number(imap.response("UIDVALIDITY")[1])
        if uidvalidity is None:
            raise MailError(f"{where} didn't give the folder's UIDVALIDITY")
        yield OpenFolder(imap, uidvalidity, _first_number(data) or 0)
    except MailError:
        raise
    except (OSError, imaplib.IMAP4.abort) as exc:
        raise MailError(f"lost the connection to {where}: {_why(exc)}") from None
    except imaplib.IMAP4.error as exc:
        raise MailError(f"{where} answered with an error: {_why(exc)}") from None
    finally:
        with contextlib.suppress(Exception):
            imap.logout()


def check_mailbox(
    settings: EmailSettings,
    env: Mapping[str, str] | None = None,
    connect: Callable[[str, int], Mailbox] | None = None,
) -> str:
    """For `doctor`: log in and open the folder. Returns what was found; raises MailError."""
    env = os.environ if env is None else env
    with open_folder(settings, env, connect or connect_imap) as folder:
        count = folder.count
    emails = "1 email" if count == 1 else f"{count} emails"
    return f"logged in to {settings.host}; folder {settings.folder!r} opened read-only ({emails})"


class EmailAdapter:
    name = ADAPTER
    label = source_label(ADAPTER)
    check_every_s = CHECK_EVERY_S

    def __init__(
        self,
        store: Store,
        config: Config,
        *,
        env: Mapping[str, str] | None = None,
        connect: Callable[[str, int], Mailbox] | None = None,
    ):
        self.store = store
        self.config = config
        self.settings = config.email
        self.env = os.environ if env is None else env
        self.connect = connect or connect_imap
        self.skip_hint = (
            f"they stay in the mail folder {self.settings.folder!r}, untouched; to take one in "
            "after all, move it out of the folder and back, or forward it again"
        )
        self.problems: list[str] = []
        self.news: list[str] = []
        self.more_waiting = False

    def skip_existing(self) -> list[str]:
        """First connection: note where the folder is now, so only newer emails are taken."""
        with open_folder(self.settings, self.env, self.connect) as folder:
            uids = _uids_after(folder.imap, 0)
            self.store.set_source_position(ADAPTER, _position(folder.uidvalidity, max(uids or [0])))
        return [_emails(len(uids))] if uids else []

    def poll(self) -> list[IncomingItem]:
        """Unfinished emails from before, then new ones from allowed senders."""
        self.problems, self.news, self.more_waiting = [], [], False
        items = self._unfinished()
        try:
            with open_folder(self.settings, self.env, self.connect) as folder:
                self._take_new(folder, items)
        except MailError as exc:
            if not items:
                raise
            self.problems.append(str(exc))  # what was saved before still becomes tasks
            self.more_waiting = False
        return items

    def _take_new(self, folder: OpenFolder, items: list[IncomingItem]) -> None:
        last = self._last_uid(folder)
        uids = [] if last is None else _uids_after(folder.imap, last)
        if len(uids) > MAX_PER_CHECK:
            uids, self.more_waiting = uids[:MAX_PER_CHECK], True
        for uid in uids:
            try:
                item = self._take(folder, uid)
            except _SaveFailed as exc:
                self.problems.append(str(exc))
                self.more_waiting = False
                return
            if item is not None:
                items.append(item)

    # --- where it got to -------------------------------------------------------------------

    def _last_uid(self, folder: OpenFolder) -> int | None:
        """The last UID already looked at, or None if the folder was reset on the server (what
        is in it now is skipped then, as it can't be told apart from what was taken)."""
        position = self.store.source_position(ADAPTER)
        if not position:  # first check with import_existing = true: everything is new
            return 0
        uidvalidity, last = _parse_position(position)
        if uidvalidity == folder.uidvalidity:
            return last
        uids = _uids_after(folder.imap, 0)
        self.store.set_source_position(ADAPTER, _position(folder.uidvalidity, max(uids or [0])))
        self.news.append(
            f"the mail folder {self.settings.folder!r} was reset on the mail server (its "
            "UIDVALIDITY changed), so AI Taskyard can't tell which emails in it were already "
            f"taken. The {_emails(len(uids))} in it now are skipped: {self.skip_hint}"
        )
        return None

    # --- taking one email --------------------------------------------------------------------

    def _take(self, folder: OpenFolder, uid: int) -> IncomingItem | None:
        position = _position(folder.uidvalidity, uid)
        head = _fetch(folder.imap, uid, "(RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
        if head is None:  # deleted since it was listed
            self.store.set_source_position(ADAPTER, position)
            return None
        size_words, header_bytes = head
        headers = BytesParser(policy=policy.default).parsebytes(header_bytes, headersonly=True)
        sender = _sender(headers)
        subject = _header(headers, "subject")
        described = (
            f"an email from {_shown(_header(headers, 'from')) or 'nobody'} "
            f"({_shown(subject) or 'no subject'})"
        )
        size = _size(size_words)
        why_not = ""
        if sender not in self.settings.allow_senders:
            why_not = "its sender isn't in allow_senders"
        elif size > MAX_EMAIL_BYTES:
            why_not = (
                f"it's too big ({_megabytes(size)}; the limit is {_megabytes(MAX_EMAIL_BYTES)})"
            )
        if why_not:
            self.news.append(f"skipped {described}: {why_not}")
            self.store.set_source_position(ADAPTER, position)
            return None
        whole = _fetch(folder.imap, uid, "(BODY.PEEK[])")
        if whole is None:
            self.store.set_source_position(ADAPTER, position)
            return None
        return self._claim(whole[1], subject, position)

    def _claim(self, raw: bytes, subject: str, position: str) -> IncomingItem:
        name = _file_name(subject)
        try:
            with self.store.transaction():
                source_id = self.store.new_source(ADAPTER, original_name=name)
                path = self._claimed_path(source_id, name)
                path.write_bytes(raw)
                self.store.set_source_path(
                    source_id, path.relative_to(self.store.workspace).as_posix()
                )
                self.store.set_source_position(ADAPTER, position)
        except OSError as exc:
            raise _SaveFailed(
                f"can't save an email in {self.store.processed_dir} ({exc})"
            ) from None
        return self._item(source_id, path, name)

    def _unfinished(self) -> list[IncomingItem]:
        items = []
        for source in self.store.unfinished_sources(ADAPTER):
            claimed = self._claimed_path(source.id, source.original_name)
            if self.store.tasks_for_source(source.id):
                self.store.finish_source(source.id)  # only the "done" mark was missing
            elif not claimed.is_file():
                self.store.finish_source(source.id)
                self.news.append(
                    f"the saved copy of an email ({claimed.name}) is missing, so it wasn't "
                    "taken in; forward it again to take it in"
                )
            else:
                items.append(self._item(source.id, claimed, source.original_name))
        return items

    def _claimed_path(self, source_id: str, name: str) -> Path:
        return self.store.processed_dir / f"{source_id}-{name}"

    def _item(self, source_id: str, path: Path, name: str) -> IncomingItem:
        item = IncomingItem(
            adapter=ADAPTER,
            source_id=source_id,
            trusted=self.settings.trusted,
            file=path,
            file_name=name,
            text="",
        )
        try:
            message = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
            item.text, notes = email_text(message)
            subject = _header(message, "subject")
            title, project, tag = title_and_project(subject, list(self.config.projects))
            check = sender_check(message)
            date = _shown(_header(message, "date"))
        except Exception as exc:  # a badly broken email still becomes a task you can look at
            item.text = ""
            item.notes.append(f"the email couldn't be read ({_why(exc)}); it's kept with the task")
            item.untrusted_because = "its text couldn't be read"
            return item
        item.title = title or None
        item.project = project
        item.project_hint = self._project_hint(tag)
        sent = f"sent by {_shown(_header(message, 'from'))}" + (f" on {date}" if date else "")
        item.notes = [sent, check.note, *notes]
        if check.failed:  # said when it waits for you, whether or not email is trusted
            item.untrusted_because = "the mail server's sender check failed"
        elif self.settings.trusted and not check.confirmed:
            item.untrusted_because = "the mail server didn't confirm who sent it"
        return item

    def _project_hint(self, tag: str) -> str:
        names = list(self.config.projects)
        if tag:
            listed = f" (projects: {', '.join(names)})" if names else ""
            return f"[{tag}] at the start of the subject isn't a project in config.toml{listed}"
        example = names[0] if names else "project"
        return f"start the email's subject with the project's name in brackets, like [{example}]"


# --- the email's text ----------------------------------------------------------------------


@dataclass
class _ToRead:
    """What is still to be read of one email, forwarded emails in it included."""

    attachments: int = MAX_ATTACHMENTS_READ
    chars: int = MAX_TEXT_CHARS
    skipped: int = 0  # attachments not read, because the email already had enough


def email_text(
    message: EmailMessage, depth: int = 0, to_read: _ToRead | None = None
) -> tuple[str, list[str]]:
    """The text of an email: its body, then a `## ` section for each attachment (and for each
    forwarded email attached). Also returns notes for you: attachments that can't be read, and
    anything cut short. Attachments are read only until the email has as much text as a task
    takes, so one full of small, tightly packed files can't take all the memory."""
    to_read = to_read or _ToRead()
    notes: list[str] = []
    body = _body(message, notes).strip()
    to_read.chars -= len(body)
    sections = [
        f"## {heading}\n\n{text}".rstrip()
        for heading, text in _attachments(message, notes, depth, to_read)
    ]
    text = "\n\n".join(filter(None, [body, *sections]))
    if depth == 0 and to_read.skipped:
        many = "s weren't" if to_read.skipped > 1 else " wasn't"
        notes.append(
            f"{to_read.skipped} more attachment{many} read: the email already had as much as a "
            "task takes; the whole email is kept with the task"
        )
    if depth == 0 and len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        notes.append(
            f"only the email's first {MAX_TEXT_CHARS:,} characters are used; the whole email is "
            "kept with the task"
        )
    return text, notes


def _body(message: EmailMessage, notes: list[str]) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = _part_text(part, notes)
    return html_to_text(text) if part.get_content_subtype() == "html" else text


def _part_text(part: EmailMessage, notes: list[str]) -> str:
    try:
        return str(part.get_content())
    except (LookupError, UnicodeError):  # an unknown character set
        notes.append("some of the email's text is in an unknown character set; shown as UTF-8")
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""


def _attachments(
    message: EmailMessage, notes: list[str], depth: int, to_read: _ToRead
) -> Iterator[tuple[str, str]]:
    for index, part in enumerate(message.iter_attachments(), 1):
        yield from _attachment(part, index, notes, depth, to_read)


def _attachment(
    part: EmailMessage, index: int, notes: list[str], depth: int, to_read: _ToRead
) -> Iterator[tuple[str, str]]:
    if part.get_content_type() == "message/rfc822":
        inner = part.get_content()
        if not isinstance(inner, EmailMessage):
            return
        subject = _shown(_header(inner, "subject")) or "no subject"
        if depth + 1 >= MAX_FORWARD_DEPTH:
            notes.append(f"the forwarded email {subject!r} is too deeply nested to read")
            return
        text, inner_notes = email_text(inner, depth + 1, to_read)
        notes.extend(inner_notes)
        lines = [f"{key}: {_shown(_header(inner, key))}" for key in ("From", "Date", "Subject")]
        yield f"Forwarded email: {subject}", "\n".join(lines) + "\n\n" + text
        return
    if part.is_multipart():
        for sub_index, sub in enumerate(part.iter_parts(), 1):
            yield from _attachment(sub, index * 100 + sub_index, notes, depth, to_read)
        return
    if part.get_content_disposition() != "attachment" and part.get("content-id"):
        return  # a picture shown inside the email's HTML (a logo, say), not an attachment
    if to_read.attachments <= 0 or to_read.chars <= 0:
        to_read.skipped += 1
        return
    to_read.attachments -= 1
    name = _attachment_name(part, index)
    payload = part.get_payload(decode=True)
    result = _read_bytes(name, payload if isinstance(payload, bytes) else b"")
    to_read.chars -= len(result.text)
    if result.readable:
        if result.note:
            notes.append(f"{name}: {result.note}")
        yield f"Attachment: {name}", result.text
    else:
        notes.append(f"{name} is kept in the email, but can't be read: {result.note}")


def _attachment_name(part: EmailMessage, index: int) -> str:
    name = _shown(part.get_filename() or "")
    name = re.split(r"[\\/]", name)[-1].strip(" .")  # never a folder path
    if name:
        return name
    extension = mimetypes.guess_extension(part.get_content_type()) or ""
    return f"attachment-{index}{extension}"


def _read_bytes(name: str, data: bytes):
    """Read an attachment with the shared file readers, from a temporary copy."""
    suffix = Path(name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = ""
    with tempfile.TemporaryDirectory(prefix="ai-taskyard-") as folder:
        path = Path(folder) / f"attachment{suffix}"
        path.write_bytes(data)
        return read_file(path)


class _HtmlText(HTMLParser):
    """HTML to plain text: the words, a line break for each block, links kept."""

    BLOCKS = frozenset(
        {
            *("address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt"),
            *("footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "ol", "p"),
            *("pre", "section", "table", "tr", "ul"),
        }
    )
    HIDDEN = frozenset({"script", "style", "head", "title", "template"})
    OPEN_LINKS = 10  # links inside links deeper than this are read as plain text
    LINK_TEXT = 500  # characters of a link's text looked at to see if it shows its address

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0
        self.pre = 0
        # Each open link: its address and the start of its text, kept short, so closing a
        # link never re-reads what came before (nested links cost no more than flat ones).
        self.links: list[_Link] = []
        self.deep_links = 0

    def _add(self, text: str) -> None:
        self.parts.append(text)
        for link in self.links:
            if link.size < self.LINK_TEXT:
                piece = text[: self.LINK_TEXT - link.size]
                link.shown.append(piece)
                link.size += len(piece)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag == "li":
            self._add("\n- ")
        elif tag in self.BLOCKS:
            self._add("\n")
        if tag == "pre":
            self.pre += 1
        if tag == "a":
            if len(self.links) < self.OPEN_LINKS:
                self.links.append(_Link(dict(attrs).get("href") or ""))
            else:
                self.deep_links += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BLOCKS and tag not in ("br", "li"):
            self._add("\n")
        if tag == "pre":
            self.pre = max(0, self.pre - 1)
        if tag == "a" and self.deep_links:
            self.deep_links -= 1
        elif tag == "a" and self.links:
            link = self.links.pop()
            href, shown = link.href, "".join(link.shown).strip()
            if (
                href.startswith(("http://", "https://", "mailto:"))
                and href.removeprefix("mailto:") not in shown
            ):
                self._add(f" ({href})")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self._add(data if self.pre else re.sub(r"\s+", " ", data))


class _Link:
    """An open link in HTML: its address and the start of its text."""

    __slots__ = ("href", "shown", "size")

    def __init__(self, href: str) -> None:
        self.href = href
        self.shown: list[str] = []
        self.size = 0


MAX_HTML_CHARS = 20 * MAX_TEXT_CHARS  # HTML read from one email; its text is cut far sooner


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html[:MAX_HTML_CHARS])
    parser.close()
    lines = [line.strip() for line in "".join(parser.parts).splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --- sender, subject and the mail server's sender check ---------------------------------------


DMARC_FAILED = ("fail", "quarantine", "reject")


@dataclass
class SenderCheck:
    confirmed: bool  # the mail server says DMARC passed for the From address
    note: str
    verdicts: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        """The mail server says the From address is not who sent it."""
        return self.verdicts.get("dmarc") in DMARC_FAILED


def sender_check(message: EmailMessage) -> SenderCheck:
    """What the mail server found when it checked the sender (RFC 8601). Only the top
    Authentication-Results header counts: that's the one your own mail server added last."""
    found = message.get_all("authentication-results") or []
    if not found:
        return SenderCheck(
            False,
            "the mail server's sender check: none (no Authentication-Results header), so the "
            "From address isn't confirmed",
        )
    top = " ".join(str(found[0]).split())
    server = one_line(_shown(top.split(";", 1)[0]))[:60] or "unnamed"
    results = _auth_results(top)
    verdicts: dict[str, str] = {}
    for method in ("dmarc", "dkim", "spf"):
        said = [result for name, result, _ in results if name == method]
        failed = [result for result in said if method == "dmarc" and result in DMARC_FAILED]
        if said:
            verdicts[method] = (failed or said)[0]
    shown = ", ".join(f"{method.upper()} {verdict}" for method, verdict in verdicts.items())
    shown = shown or "no DMARC, DKIM or SPF result"
    dmarc = verdicts.get("dmarc", "")
    if dmarc == "pass":
        domain = _sender(message).rpartition("@")[2]
        passed_for = [
            props.get("header.from", "").lower().rstrip(".")
            for name, result, props in results
            if name == "dmarc" and result == "pass"
        ]
        note = f"the mail server's sender check ({server}): {shown}"
        if domain and domain in passed_for:
            return SenderCheck(True, note, verdicts)
        checked = ", ".join(_shown(d) for d in passed_for if d) or "no domain it names"
        return SenderCheck(
            False,
            f"{note}, but for {checked}, not the From address's domain, so the From address "
            "isn't confirmed",
            verdicts,
        )
    if dmarc in DMARC_FAILED:
        note = (
            f"the mail server's sender check FAILED ({server}): {shown}. This email may not be "
            "from who it says"
        )
    else:
        note = (
            f"the mail server's sender check ({server}): {shown}; without a DMARC pass the From "
            "address isn't confirmed"
        )
    return SenderCheck(False, note, verdicts)


_QUOTED = "\0"  # marks a word that was quoted text in the header, which is never a result


def _auth_results(header: str) -> list[tuple[str, str, dict[str, str]]]:
    """The results in an Authentication-Results header, read the way RFC 8601 lays it out:
    `server; method=result property=value ...; method=result ...`. Each is (method, result,
    properties). Comments in brackets are dropped and quoted text is kept as one word, so
    words inside them (an address the sender chose, say) are never read as a result."""
    clauses: list[list[str]] = [[]]
    word = ""
    depth = 0
    quoted = escaped = False
    for char in header:
        if escaped:
            word += "" if depth else char
            escaped = False
        elif char == "\\" and (quoted or depth):
            escaped = True
        elif depth:
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif quoted:
            quoted = char != '"'
            word += char if quoted else ""
        elif char == '"':
            quoted = True
            word = word or _QUOTED
        elif char in "(;" or char.isspace():
            if word:
                clauses[-1].append(word)
                word = ""
            if char == "(":
                depth = 1
            elif char == ";":
                clauses.append([])
        else:
            word += char
    if word:
        clauses[-1].append(word)
    results = []
    for words in clauses[1:]:  # the first is the server's name
        joined: list[str] = []  # "dmarc = pass" is "dmarc=pass"
        for item in words:
            if joined and (item.startswith("=") or joined[-1].endswith("=")):
                joined[-1] += item
            else:
                joined.append(item)
        if not joined or joined[0].startswith(_QUOTED):
            continue
        method, equals, result = joined[0].partition("=")
        if not equals or not re.fullmatch(r"[a-z]+", result.lower()):
            continue  # "none", or not a result
        props = {}
        for item in joined[1:]:
            key, equals, value = item.partition("=")
            if equals and not key.startswith(_QUOTED):
                props[key.lower()] = value.replace(_QUOTED, "")
        results.append((method.split("/", 1)[0].strip().lower(), result.lower(), props))
    return results


def _sender(headers: EmailMessage) -> str:
    """The one From address, in lower case; empty if there isn't exactly one, or Python had
    to guess where it is (as in `you@example.com <someone@else.example>`)."""
    try:
        found = headers.get_all("from") or []
        if any(
            isinstance(defect, InvalidHeaderDefect)
            for value in found
            for defect in getattr(value, "defects", ())
        ):
            return ""
        values = [str(value) for value in found]
        addresses = {address.lower() for _, address in getaddresses(values) if address}
    except Exception:  # a From header too broken to read is no allowed sender
        return ""
    return addresses.pop() if len(addresses) == 1 else ""


def _header(message: EmailMessage, name: str) -> str:
    """A header's text, or an empty string if it's missing or too broken to read."""
    try:
        return str(message.get(name, ""))
    except Exception:
        return ""


_REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fwd?)\s*:\s*)+", re.IGNORECASE)
_PROJECT_TAG = re.compile(r"^\s*\[([^\]]+)\]\s*")


def title_and_project(subject: str, projects: list[str]) -> tuple[str, str | None, str]:
    """The task title from a subject, and the project named in brackets at its start.
    Returns (title, project or None, the tag if it isn't a project)."""
    text = _REPLY_PREFIX.sub("", " ".join(subject.split()))
    match = _PROJECT_TAG.match(text)
    if not match:
        return text.strip(), None, ""
    wanted = match.group(1).strip()
    for name in projects:
        if name.lower() == wanted.lower():
            return _REPLY_PREFIX.sub("", text[match.end() :]).strip(), name, ""
    return text.strip(), None, wanted


# --- small helpers ---------------------------------------------------------------------------


def _uids_after(imap: Mailbox, last: int) -> list[int]:
    """UIDs above `last`, oldest first."""
    status, data = imap.uid("SEARCH", "UID", f"{last + 1}:*")
    if status != "OK":
        raise MailError(f"the mail server couldn't list the folder's emails: {_why(data)}")
    numbers = set()
    for chunk in data:
        if isinstance(chunk, bytes):
            numbers.update(int(word) for word in chunk.split() if word.isdigit())
    # "UID n:*" always includes the newest email, even if its UID is below n.
    return sorted(number for number in numbers if number > last)


_UID = re.compile(rb"\bUID (\d+)")


def _fetch(imap: Mailbox, uid: int, what: str) -> tuple[bytes, bytes] | None:
    """One email's (reply words, content) from a UID FETCH, or None if it's gone."""
    status, data = imap.uid("FETCH", str(uid), what)
    if status != "OK":
        raise MailError(f"the mail server couldn't send email {uid}: {_why(data)}")
    for index, part in enumerate(data):
        if not isinstance(part, tuple):
            continue
        words = part[0]
        after = data[index + 1] if index + 1 < len(data) else b""
        if isinstance(after, bytes):
            words += after
        match = _UID.search(words)
        if match and int(match.group(1)) == uid:
            return words, part[1]
    return None


def _size(words: bytes) -> int:
    match = re.search(rb"RFC822\.SIZE (\d+)", words)
    return int(match.group(1)) if match else 0


def _first_number(data: list) -> int | None:
    for chunk in data or []:
        if isinstance(chunk, bytes) and chunk.strip().isdigit():
            return int(chunk)
    return None


def _position(uidvalidity: int, uid: int) -> str:
    return f"{uidvalidity}:{uid}"


def _parse_position(position: str) -> tuple[int, int]:
    uidvalidity, _, uid = position.partition(":")
    return int(uidvalidity), int(uid)


def mailbox_name(folder: str) -> str:
    """A mail folder's name as IMAP wants it: modified UTF-7 (RFC 3501), in quotes."""
    encoded = _modified_utf7(folder)
    return '"' + encoded.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _modified_utf7(text: str) -> str:
    out: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            data = base64.b64encode("".join(pending).encode("utf-16-be")).decode("ascii")
            out.append("&" + data.rstrip("=").replace("/", ",") + "-")
            pending.clear()

    for char in text:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            pending.append(char)
    flush()
    return "".join(out)


def _file_name(subject: str) -> str:
    words = re.sub(r"[^A-Za-z0-9]+", "-", subject).strip("-")[:50].strip("-")
    return f"{words or 'email'}.eml"


def _shown(value: object) -> str:
    """A header or error as one safe line: no terminal control codes, not too long."""
    return one_line(printable(str(value)))


def _why(value: object) -> str:
    if isinstance(value, OSError) and value.strerror:
        value = value.strerror
    elif isinstance(value, BaseException):
        value = value.args[0] if value.args else type(value).__name__
    if isinstance(value, list):
        value = b" ".join(v for v in value if isinstance(v, bytes))
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = " ".join(printable(str(value)).split())
    if len(text) > LONGEST_REASON:
        text = text[: LONGEST_REASON - 3].rstrip() + "..."
    return text or "no reason given"


def _emails(count: int) -> str:
    return "1 email" if count == 1 else f"{count} emails"


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.0f} MB"
