"""A fake IMAP server for the email adapter's tests (SPEC.md section 10): no network.

`FakeMailServer` holds mail folders. Its `connect` hands out `FakeImap` connections that answer
the calls the adapter makes the way `imaplib.IMAP4_SSL` does, IMAP's quirks included, and record
every command, so tests can check the adapter never changes the mailbox.
"""

from __future__ import annotations

import imaplib
import re
from dataclasses import dataclass, field
from email.message import EmailMessage

USER = "bot@example.com"
PASSWORD = "app-password-for-tests"
FOLDER = "agent-tasks"
LOGIN_ENV = {"AI_TASKYARD_IMAP_USER": USER, "AI_TASKYARD_IMAP_PASSWORD": PASSWORD}
PASSED = (
    "mx.example.net; dkim=pass header.d=example.com; spf=pass; dmarc=pass header.from=example.com"
)
FAILED = "mx.example.net; dkim=none; spf=softfail; dmarc=fail header.from=example.com"

# Commands that would change the mailbox: the adapter must never send them.
CHANGING = ("STORE", "COPY", "MOVE", "EXPUNGE", "APPEND", "DELETE", "CREATE", "RENAME")


@dataclass
class FakeFolder:
    uidvalidity: int = 1001
    messages: dict[int, bytes] = field(default_factory=dict)
    next_uid: int = 1


class FakeMailServer:
    def __init__(self) -> None:
        self.logins = {USER: PASSWORD}
        self.folders = {FOLDER: FakeFolder()}
        self.commands: list[str] = []
        self.connect_error: BaseException | None = None
        self.break_on = ""  # the connection drops when a command starting with this is sent
        self.refuse = ""  # the server answers BAD to a command starting with this
        self.size_after_literal = False  # some servers send RFC822.SIZE after the content
        self.noise = False  # an unrelated FETCH reply (another email's flags) comes first
        self.addresses: list[tuple[str, int]] = []
        self.open_connections = 0

    def connect(self, host: str, port: int) -> FakeImap:
        self.addresses.append((host, port))
        if self.connect_error is not None:
            raise self.connect_error
        self.open_connections += 1
        return FakeImap(self)

    def deliver(self, raw: bytes, folder: str = FOLDER) -> int:
        box = self.folders[folder]
        uid = box.next_uid
        box.messages[uid] = raw
        box.next_uid += 1
        return uid

    def reset_folder(self, folder: str = FOLDER) -> None:
        """What a server does when it rebuilds a folder: new UIDVALIDITY, UIDs from 1."""
        box = self.folders[folder]
        messages = list(box.messages.values())
        self.folders[folder] = FakeFolder(uidvalidity=box.uidvalidity + 1)
        for raw in messages:
            self.deliver(raw, folder)

    def sent(self, prefix: str) -> list[str]:
        return [command for command in self.commands if command.startswith(prefix)]

    def changed_anything(self) -> bool:
        """A command that changes the mailbox, a folder opened for writing, or a FETCH that
        marks an email as read (BODY[] or RFC822 without .PEEK) was sent."""
        for command in self.commands:
            words = command.split()
            if words[0] == "SELECT" or words[:2][-1] in CHANGING:
                return True
            if words[:2] == ["UID", "FETCH"]:
                items = command.split(" ", 3)[-1]
                if re.search(r"\bBODY\[|\bRFC822\b(?!\.SIZE)", items):
                    return True
        return False


class FakeImap:
    def __init__(self, server: FakeMailServer):
        self.server = server
        self.folder: FakeFolder | None = None
        self.untagged: dict[str, list] = {}

    def _send(self, command: str) -> None:
        self.server.commands.append(command)
        if self.server.break_on and command.startswith(self.server.break_on):
            raise imaplib.IMAP4.abort("socket error: EOF occurred in violation of protocol")
        if self.server.refuse and command.startswith(self.server.refuse):
            raise imaplib.IMAP4.error("UID command error: BAD [b'Error in IMAP command']")

    def login(self, user: str, password: str) -> tuple[str, list]:
        self._send("LOGIN")
        user.encode("ascii")  # as imaplib does, before anything is sent
        password.encode("ascii")
        if self.server.logins.get(user) != password:
            raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
        return "OK", [b"LOGIN completed"]

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list]:
        self._send(f"{'EXAMINE' if readonly else 'SELECT'} {mailbox}")
        name = mailbox
        if name.startswith('"') and name.endswith('"'):
            name = re.sub(r"\\(.)", r"\1", name[1:-1])
        box = self.server.folders.get(name)
        if box is None:
            return "NO", [f"[NONEXISTENT] Unknown Mailbox: {name} (Failure)".encode()]
        self.folder = box
        self.untagged["UIDVALIDITY"] = [str(box.uidvalidity).encode()]
        return "OK", [str(len(box.messages)).encode()]

    def response(self, code: str) -> tuple[str, list]:
        return code, self.untagged.pop(code, [None])

    def uid(self, command: str, *args: str) -> tuple[str, list]:
        self._send(f"UID {command} {' '.join(args)}")
        assert self.folder is not None, "no folder selected"
        if command == "SEARCH":
            return self._search(*args)
        if command == "FETCH":
            return self._fetch(*args)
        return "OK", [None]

    def _search(self, *args: str) -> tuple[str, list]:
        assert args[0] == "UID", args
        start = int(args[1].split(":")[0])
        uids = sorted(self.folder.messages)
        found = [uid for uid in uids if uid >= start]
        if not found and uids:  # "n:*" with n above every UID still matches the newest
            found = [uids[-1]]
        return "OK", [" ".join(map(str, found)).encode()]

    def _fetch(self, uid_text: str, what: str) -> tuple[str, list]:
        uid = int(uid_text)
        raw = self.folder.messages.get(uid)
        if raw is None:
            return "OK", [None]
        sequence = sorted(self.folder.messages).index(uid) + 1
        size = f"RFC822.SIZE {len(raw)}" if "RFC822.SIZE" in what else ""
        if "HEADER.FIELDS" in what:
            key, literal = "BODY[HEADER.FIELDS (FROM SUBJECT)]", _header_fields(raw)
        elif "BODY" in what:
            key, literal = "BODY[]", raw
        else:
            return "OK", [f"{sequence} (UID {uid} {size})".encode()]
        before = f"UID {uid}" + ("" if self.server.size_after_literal or not size else f" {size}")
        after = f" {size})" if self.server.size_after_literal and size else ")"
        reply: list = [(f"{sequence} ({before} {key} {{{len(literal)}}}".encode(), literal)]
        reply.append(after.encode())
        if self.server.noise:
            reply.insert(0, b"1 (FLAGS (\\Seen))")
        return "OK", reply

    def logout(self) -> tuple[str, list]:
        self.server.commands.append("LOGOUT")
        self.server.open_connections -= 1
        return "BYE", [b"LOGOUT Requested"]


def _header_fields(raw: bytes) -> bytes:
    head = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
    kept: list[bytes] = []
    keep = False
    for line in head.splitlines():
        if line[:1] in (b" ", b"\t"):
            if keep:
                kept.append(line)
            continue
        keep = line.split(b":", 1)[0].strip().lower() in (b"from", b"subject")
        if keep:
            kept.append(line)
    return b"\r\n".join(kept) + b"\r\n\r\n"


def make_email(
    subject: str = "Fix the header",
    body: str = "The header overlaps the logo on phones.",
    *,
    sender: str = "Owner <you@example.com>",
    auth: str | None = PASSED,
    html: str | None = None,
    attachments: tuple[tuple[str, bytes, str], ...] = (),  # (name, data, "type/subtype")
    forwarded: bytes | None = None,
) -> bytes:
    message = EmailMessage()
    if auth is not None:
        message["Authentication-Results"] = auth
    message["From"] = sender
    message["To"] = USER
    message["Subject"] = subject
    message["Date"] = "Thu, 03 Dec 2026 10:00:00 +0000"
    if body or html is None:
        message.set_content(body)
        if html is not None:
            message.add_alternative(html, subtype="html")
    else:
        message.set_content(html, subtype="html")
    for name, data, kind in attachments:
        maintype, subtype = kind.split("/")
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    if forwarded is not None:
        from email import policy
        from email.parser import BytesParser

        inner = BytesParser(policy=policy.default).parsebytes(forwarded)
        message.add_attachment(inner)
    return message.as_bytes()
