"""Read-only IMAP access and message parsing.

Everything here is synchronous (imaplib) and runs in a thread. Silva
never changes anything on the server: mailboxes are opened read-only and
bodies are fetched with ``BODY.PEEK[]`` so nothing gets marked as read.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import re
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage, Message
from typing import Any, Protocol

from app.services.web import html_to_text

#: Folder names used for "everything" when the server doesn't flag one \\All.
ALL_MAIL_NAMES = ("[Gmail]/All Mail", "[Google Mail]/All Mail", "All Mail", "Archive", "INBOX")
#: Attachment types filed like uploads (the rest stays with the mail).
DOCUMENT_TYPES = {"application/pdf", "image/jpeg", "image/png", "image/heic"}
#: Images smaller than this are logos/signatures, not scans.
MIN_IMAGE_BYTES = 40_000
MAX_BODY_CHARS = 100_000


class MailboxError(Exception):
    pass


@dataclass
class AccountConfig:
    name: str
    host: str
    username: str
    password: str
    address: str | None = None
    port: int = 993
    #: ssl (993) | starttls (143, Proton Bridge) | plain
    security: str = "ssl"
    verify_tls: bool = True
    folder: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccountConfig:
        missing = [k for k in ("name", "host", "username", "password") if not data.get(k)]
        if missing:
            raise MailboxError(f"Mail account {data.get('name')!r} misses {', '.join(missing)}")
        security = str(data.get("security") or "ssl").lower()
        if security not in ("ssl", "starttls", "plain"):
            raise MailboxError(f"Mail account {data['name']!r}: security must be ssl, starttls or plain")
        port = int(data.get("port") or (993 if security == "ssl" else 143))
        return cls(
            name=str(data["name"])[:50],
            host=str(data["host"]),
            username=str(data["username"]),
            password=str(data["password"]),
            address=(str(data.get("address") or data["username"]) or None),
            port=port,
            security=security,
            verify_tls=bool(data.get("verify_tls", True)),
            folder=data.get("folder") or None,
        )


@dataclass
class FetchedMessage:
    uid: int
    flags: tuple[str, ...]
    raw: bytes


class MailSource(Protocol):
    """What the sync needs from a mailbox (IMAP, or a fake in tests)."""

    def open(self) -> tuple[str, int, int]:
        """Select the all-mail folder → (folder, uidvalidity, message count)."""
        ...

    def uids(self) -> list[int]: ...

    def fetch(self, uids: list[int]) -> list[FetchedMessage]: ...

    def close(self) -> None: ...


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$')
_UID_RE = re.compile(rb"UID (\d+)")
_FLAGS_RE = re.compile(rb"FLAGS \(([^)]*)\)")


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


class ImapSource:
    def __init__(self, config: AccountConfig, timeout: float = 60) -> None:
        self.config = config
        self.timeout = timeout
        self.conn: imaplib.IMAP4 | None = None

    def _context(self) -> ssl.SSLContext:
        context = ssl.create_default_context()
        if not self.config.verify_tls:
            # Proton Bridge uses a self-signed certificate on the LAN.
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    def _connect(self) -> imaplib.IMAP4:
        config = self.config
        try:
            if config.security == "ssl":
                conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(
                    config.host, config.port, ssl_context=self._context(), timeout=self.timeout
                )
            else:
                conn = imaplib.IMAP4(config.host, config.port, timeout=self.timeout)
                if config.security == "starttls":
                    conn.starttls(ssl_context=self._context())
            conn.login(config.username, config.password)
        except (OSError, imaplib.IMAP4.error, ssl.SSLError) as exc:
            raise MailboxError(f"{config.name}: can't log in to {config.host}: {exc}") from exc
        return conn

    def _all_mail_folder(self, conn: imaplib.IMAP4) -> str:
        if self.config.folder:
            return self.config.folder
        status, lines = conn.list()
        if status != "OK":
            return "INBOX"
        names: list[str] = []
        for line in lines or []:
            if not isinstance(line, bytes):
                continue
            match = _LIST_RE.match(line)
            if not match:
                continue
            # Keep IMAP's modified UTF-7 as-is: SELECT needs the same bytes back.
            name = match["name"].decode("ascii", errors="replace").strip()
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"')
            if b"\\All" in match["flags"]:
                return name
            names.append(name)
        for candidate in ALL_MAIL_NAMES:
            if candidate in names:
                return candidate
        return "INBOX"

    def open(self) -> tuple[str, int, int]:
        conn = self._connect()
        self.conn = conn
        folder = self._all_mail_folder(conn)
        status, data = conn.select(_quote(folder), readonly=True)
        if status != "OK":
            raise MailboxError(f"{self.config.name}: can't open folder {folder!r}")
        count = int((data or [b"0"])[0] or 0)
        _, validity = conn.response("UIDVALIDITY")
        uidvalidity = int((validity or [b"0"])[0] or 0)
        return folder, uidvalidity, count

    def uids(self) -> list[int]:
        assert self.conn is not None
        status, data = self.conn.uid("SEARCH", None, "ALL")
        if status != "OK":
            raise MailboxError(f"{self.config.name}: UID SEARCH failed")
        return sorted(int(u) for u in (data[0] or b"").split())

    def fetch(self, uids: list[int]) -> list[FetchedMessage]:
        assert self.conn is not None
        if not uids:
            return []
        status, data = self.conn.uid(
            "FETCH", ",".join(str(u) for u in uids), "(UID FLAGS BODY.PEEK[])"
        )
        if status != "OK":
            raise MailboxError(f"{self.config.name}: FETCH failed")
        messages: list[FetchedMessage] = []
        for item in data or []:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            header, raw = item[0], item[1]
            uid_match = _UID_RE.search(header)
            if not uid_match:
                continue
            flags_match = _FLAGS_RE.search(header)
            flags = tuple(flags_match[1].decode().split()) if flags_match else ()
            messages.append(FetchedMessage(uid=int(uid_match[1]), flags=flags, raw=raw))
        return messages

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
            self.conn = None


# --- parsing -------------------------------------------------------------------


@dataclass
class Attachment:
    filename: str
    mime: str
    size: int
    data: bytes = field(repr=False)

    @property
    def is_document(self) -> bool:
        if self.mime not in DOCUMENT_TYPES:
            return False
        return self.mime == "application/pdf" or self.size >= MIN_IMAGE_BYTES


@dataclass
class ParsedMessage:
    message_id: str | None
    from_name: str | None
    from_address: str | None
    to: str | None
    cc: str | None
    subject: str | None
    date: datetime | None
    body: str
    attachments: list[Attachment]

    @property
    def snippet(self) -> str:
        return " ".join(self.body.split())[:300]


def _header(message: Message, name: str) -> str | None:
    try:
        value = message.get(name)
    except Exception:  # noqa: BLE001 — malformed header
        return None
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _decode_part(part: Message) -> str:
    try:
        content = part.get_content()  # type: ignore[attr-defined]
        if isinstance(content, str):
            return content
    except Exception:  # noqa: BLE001, S110
        pass
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _body(message: Message) -> str:
    part: Message | None = None
    if isinstance(message, EmailMessage):
        try:
            part = message.get_body(preferencelist=("plain", "html"))
        except Exception:  # noqa: BLE001
            part = None
    if part is None:
        for candidate in message.walk():
            if candidate.get_content_maintype() == "text" and not candidate.get_filename():
                part = candidate
                break
    if part is None:
        return ""
    text = _decode_part(part)
    if part.get_content_subtype() == "html":
        text = html_to_text(text)[1]
    return text.replace("\r\n", "\n").strip()[:MAX_BODY_CHARS]


def _attachments(message: Message) -> list[Attachment]:
    found: list[Attachment] = []
    parts = (
        message.iter_attachments()  # type: ignore[attr-defined]
        if isinstance(message, EmailMessage)
        else (p for p in message.walk() if p.get_filename())
    )
    for part in parts:
        try:
            filename = part.get_filename()
            if not filename or part.is_multipart():
                continue
            data = part.get_payload(decode=True) or b""
        except Exception:  # noqa: BLE001, S112
            continue
        mime = part.get_content_type().lower()
        if mime == "application/octet-stream" and filename.lower().endswith(".pdf"):
            mime = "application/pdf"
        found.append(Attachment(filename=filename[:255], mime=mime, size=len(data), data=data))
    return found


def parse_message(raw: bytes) -> ParsedMessage:
    try:
        message: Message = email.message_from_bytes(raw, policy=email.policy.default)
        # Touch the headers once: a broken one raises here, not later.
        _ = message.get("subject")
    except Exception:  # noqa: BLE001
        message = email.message_from_bytes(raw, policy=email.policy.compat32)
    try:
        sender = email.utils.getaddresses([_header(message, "from") or ""])
    except Exception:  # noqa: BLE001
        sender = []
    from_name, from_address = sender[0] if sender else ("", "")
    date_value = None
    raw_date = _header(message, "date")
    if raw_date:
        try:
            date_value = email.utils.parsedate_to_datetime(raw_date)
            if date_value.tzinfo is None:
                date_value = date_value.replace(tzinfo=UTC)
        except (TypeError, ValueError, IndexError):
            date_value = None
    message_id = _header(message, "message-id")
    return ParsedMessage(
        message_id=message_id.strip("<>")[:998] if message_id else None,
        from_name=(from_name or None) and from_name[:255],
        from_address=(from_address or "").lower()[:320] or None,
        to=_header(message, "to"),
        cc=_header(message, "cc"),
        subject=_header(message, "subject"),
        date=date_value,
        body=_body(message),
        attachments=_attachments(message),
    )
