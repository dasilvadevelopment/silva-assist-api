"""Mail: parsing, the resumable download (new mail first, then the
backlog), sender categories, notifications, attachments → files, search
and the API. A fake mailbox stands in for IMAP."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.files import File
from app.models.mail import MailAccount, MailMessage, MailSender
from app.services import ingest, mail, mailbox
from app.services.tools import ToolContext
from app.services.tools import get as get_tool
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

PDF = b"%PDF-1.4\n" + b"0" * 2000


def raw_mail(
    sender: str,
    subject: str,
    body: str = "Hello",
    *,
    when: datetime | None = None,
    html: bool = False,
    pdf: str | None = None,
    message_id: str | None = None,
) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "kevin@example.com"
    message["Subject"] = subject
    message["Date"] = format_datetime(when or datetime.now(UTC))
    message["Message-ID"] = f"<{message_id or subject.replace(' ', '.')}@example.com>"
    if html:
        message.set_content(f"<html><body><p>{body}</p><script>x()</script></body></html>", subtype="html")
    else:
        message.set_content(body)
    if pdf:
        message.add_attachment(PDF + pdf.encode(), maintype="application", subtype="pdf", filename=pdf)
    return message.as_bytes()


class FakeSource:
    """An IMAP mailbox in memory."""

    def __init__(self, messages: dict[int, bytes], uidvalidity: int = 1) -> None:
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.fetched: list[list[int]] = []
        self.closed = 0

    def open(self):
        return "[Gmail]/All Mail", self.uidvalidity, len(self.messages)

    def uids(self):
        return sorted(self.messages)

    def fetch(self, uids):
        self.fetched.append(list(uids))
        return [mailbox.FetchedMessage(uid=u, flags=("\\Seen",), raw=self.messages[u]) for u in uids]

    def close(self):
        self.closed += 1


CONFIG = mailbox.AccountConfig(name="gmail", host="imap.example.com", username="k", password="p", address="k@example.com")


class TestParsing:
    def test_plain_html_and_attachment(self) -> None:
        parsed = mailbox.parse_message(raw_mail("Eneco <factuur@eneco.nl>", "Je factuur", "Bedrag € 80", pdf="factuur.pdf"))
        assert (parsed.from_name, parsed.from_address) == ("Eneco", "factuur@eneco.nl")
        assert parsed.subject == "Je factuur" and parsed.message_id == "Je.factuur@example.com"
        assert parsed.body == "Bedrag € 80"
        assert [(a.filename, a.mime, a.is_document) for a in parsed.attachments] == [("factuur.pdf", "application/pdf", True)]
        html = mailbox.parse_message(raw_mail("a@b.nl", "Hi", "Visible text", html=True))
        assert "Visible text" in html.body and "x()" not in html.body

    def test_broken_date_and_small_images(self) -> None:
        message = EmailMessage()
        message["From"] = "x@y.nl"
        message["Date"] = "not a date"
        message.set_content("body")
        message.add_attachment(b"\x89PNG" + b"0" * 500, maintype="image", subtype="png", filename="logo.png")
        parsed = mailbox.parse_message(message.as_bytes())
        assert parsed.date is None
        assert parsed.attachments[0].is_document is False  # logo, not a scan

    def test_account_config(self) -> None:
        proton = mailbox.AccountConfig.from_dict(
            {"name": "proton", "host": "10.0.0.5", "security": "starttls", "username": "u", "password": "p", "verify_tls": False}
        )
        assert proton.port == 143 and proton.verify_tls is False and proton.address == "u"
        with pytest.raises(mailbox.MailboxError, match="password"):
            mailbox.AccountConfig.from_dict({"name": "x", "host": "h", "username": "u"})


pytestmark_db = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


@pytest.fixture
def mail_env(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "files"))
    monkeypatch.setattr(settings, "mail_dir", str(tmp_path / "mail"))
    monkeypatch.setattr(settings, "mail_accounts", [{"name": "gmail", "host": "h", "username": "k", "password": "p"}])
    queued: list[str] = []
    monkeypatch.setattr(ingest.queue, "enqueue", queued.append)
    sent: list = []

    async def fake_notify(factory, notification):
        sent.append(notification)
        return True

    monkeypatch.setattr(mail.push, "notify", fake_notify)

    categories = {"eneco.nl": ("bills", True), "shop.nl": ("promotions", False), "friend.nl": ("personal", True)}

    async def fake_chat(messages, *, model, response_format=None):
        senders = json.loads(messages[-1]["content"])
        answer = []
        for item in senders:
            domain = item["address"].split("@")[-1]
            if domain in categories:
                category, important = categories[domain]
                answer.append({"n": item["n"], "category": category, "important": important})
        return json.dumps({"senders": answer})

    monkeypatch.setattr(mail, "chat_completion", fake_chat)
    return {"queued": queued, "sent": sent, "tmp": tmp_path}


def _inbox() -> dict[int, bytes]:
    old = datetime.now(UTC) - timedelta(days=400)
    return {
        3: raw_mail("Eneco <factuur@eneco.nl>", "Factuur januari", when=old, pdf="jan.pdf"),
        5: raw_mail("Shop <deals@shop.nl>", "50% korting", when=old),
        8: raw_mail("Eneco <factuur@eneco.nl>", "Factuur februari", when=old, pdf="feb.pdf"),
        9: raw_mail("Anna <anna@friend.nl>", "Etentje?", "Zin in eten zaterdag?", when=old),
        12: raw_mail("Shop <deals@shop.nl>", "Black friday", when=old),
    }


async def _count(factory) -> int:
    async with factory() as session:
        return (await session.execute(select(func.count(MailMessage.id)))).scalar_one()


@pytestmark_db
class TestSync:
    async def test_newest_first_then_backlog_then_new_mail(self, session_factory, mail_env) -> None:
        source = FakeSource(_inbox())
        first = await mail.sync_account(session_factory, CONFIG, source, batch_size=2)
        assert first == {"new": 2, "backfill": 2}  # 9, 12 then 5, 8
        assert await _count(session_factory) == 4
        second = await mail.sync_account(session_factory, CONFIG, source, batch_size=2)
        assert second == {"new": 0, "backfill": 1}
        async with session_factory() as session:
            account = await session.get(MailAccount, "gmail")
            assert account.backfill_done and account.newest_uid == 12 and account.oldest_uid == 3
            assert not (await session.execute(select(MailMessage).where(MailMessage.live.is_(True)))).scalars().all()
        # Nothing downloaded twice.
        assert await mail.sync_account(session_factory, CONFIG, source, batch_size=2) == {"new": 0, "backfill": 0}
        # New mail is "live" (may notify).
        source.messages[20] = raw_mail("Anna <anna@friend.nl>", "Ben je er?")
        assert (await mail.sync_account(session_factory, CONFIG, source, batch_size=2))["new"] == 1
        async with session_factory() as session:
            live = (await session.execute(select(MailMessage).where(MailMessage.live.is_(True)))).scalars().all()
            assert [m.subject for m in live] == ["Ben je er?"]
            assert (mail_env["tmp"] / "mail" / live[0].raw_path).exists()
            anna = (await session.execute(select(MailSender).where(MailSender.address == "anna@friend.nl"))).scalar_one()
            assert anna.message_count == 2
        assert source.closed == 4

    async def test_uidvalidity_change_doesnt_duplicate(self, session_factory, mail_env) -> None:
        inbox = _inbox()
        await mail.sync_account(session_factory, CONFIG, FakeSource(inbox), batch_size=10)
        renumbered = {uid + 100: raw for uid, raw in inbox.items()}
        await mail.sync_account(session_factory, CONFIG, FakeSource(renumbered, uidvalidity=2), batch_size=10)
        assert await _count(session_factory) == 5

    async def test_login_error_is_recorded(self, session_factory, mail_env) -> None:
        class Broken(FakeSource):
            def open(self):
                raise mailbox.MailboxError("gmail: can't log in")

        await mail.sync_account(session_factory, CONFIG, Broken({}))
        async with session_factory() as session:
            assert (await session.get(MailAccount, "gmail")).last_error == "gmail: can't log in"


@pytestmark_db
class TestOrganizing:
    async def test_categories_notifications_and_attachments(self, session_factory, mail_env) -> None:
        source = FakeSource(_inbox())
        await mail.sync_account(session_factory, CONFIG, source, batch_size=10)
        source.messages[30] = raw_mail("Anna <anna@friend.nl>", "Bel je me?")
        source.messages[31] = raw_mail("Shop <deals@shop.nl>", "Nog meer korting")
        source.messages[32] = raw_mail("Eneco <factuur@eneco.nl>", "Factuur maart", pdf="mrt.pdf")
        await mail.sync_account(session_factory, CONFIG, source, batch_size=10)

        assert await mail.categorize_senders(session_factory) == 3
        assert await mail.notify_new_mail(session_factory) == 2
        titles = sorted((n.title, n.body) for n in mail_env["sent"])
        assert titles == [("✉ Anna", "Bel je me?"), ("✉ Eneco", "Factuur maart")]
        assert all(n.channel == "Mail" and n.url.startswith("silva://mail?id=") for n in mail_env["sent"])
        assert await mail.notify_new_mail(session_factory) == 0  # only once

        filed = await mail.file_attachments(session_factory)
        assert filed == 3 and len(mail_env["queued"]) == 3
        async with session_factory() as session:
            files = (await session.execute(select(File).order_by(File.original_filename))).scalars().all()
            assert [f.original_filename for f in files] == ["feb.pdf", "jan.pdf", "mrt.pdf"]
            assert files[0].caption.startswith("From mail: Factuur februari — Eneco")
            message = (await session.execute(select(MailMessage).where(MailMessage.subject == "Factuur maart"))).scalar_one()
            assert message.attachments[0]["file_id"] == str(files[2].id)
        # Same PDF again (forwarded): no second file.
        source.messages[40] = raw_mail("Eneco <factuur@eneco.nl>", "Fwd: factuur", pdf="mrt.pdf", message_id="fwd")
        await mail.sync_account(session_factory, CONFIG, source, batch_size=10)
        assert await mail.file_attachments(session_factory) == 0

    async def test_model_down_waits_and_user_choice_wins(self, session_factory, mail_env, monkeypatch) -> None:
        source = FakeSource({})
        await mail.sync_account(session_factory, CONFIG, source)
        source.messages[1] = raw_mail("Shop <deals@shop.nl>", "Sale")

        async def down(*args, **kwargs):
            raise mail.LLMUpstreamError("down")

        monkeypatch.setattr(mail, "chat_completion", down)
        await mail.sync_account(session_factory, CONFIG, source)
        assert await mail.categorize_senders(session_factory) == 0
        assert await mail.notify_new_mail(session_factory) == 0  # waits for the category
        async with session_factory() as session:
            await mail.update_sender(session, "deals@shop.nl", "orders", True)
        assert await mail.notify_new_mail(session_factory) == 1


@pytestmark_db
class TestReading:
    async def test_search_overview_tools_and_api(self, session_factory, mail_env, api_client) -> None:
        await mail.sync_account(session_factory, CONFIG, FakeSource(_inbox()), batch_size=10)
        await mail.categorize_senders(session_factory)
        async with session_factory() as session:
            found = await mail.search_messages(session, "eten zaterdag")
            assert found[0]["subject"] == "Etentje?" and found[0]["category"] == "personal"
            bills = await mail.list_messages(session, category="bills")
            assert {m["subject"] for m in bills} == {"Factuur januari", "Factuur februari"}
            unimportant = await mail.list_messages(session, important=False)
            assert {m["category"] for m in unimportant} == {"promotions"}
            info = await mail.overview(session)
        assert info["accounts"][0]["stored"] == 5 and info["accounts"][0]["complete"]
        assert info["categories"] == {"bills": 2, "promotions": 2, "personal": 1}
        assert info["top_senders"][0]["message_count"] == 2

        ctx = ToolContext(session_factory=session_factory)
        hit = (await get_tool("search_mail").run(ctx, {"query": "factuur", "category": "bills"}))["messages"][0]
        full = await get_tool("read_mail").run(ctx, {"id": hit["id"]})
        assert full["attachments"][0]["filename"].endswith(".pdf") and "to" in full
        assert not get_tool("set_mail_sender").needs_confirmation()

        listed = (await api_client.get("/api/mail/messages", params={"category": "personal"})).json()
        assert listed[0]["from_name"] == "Anna"
        one = (await api_client.get(f"/api/mail/messages/{listed[0]['id']}")).json()
        assert one["body"] == "Zin in eten zaterdag?"
        senders = (await api_client.get("/api/mail/senders", params={"category": "promotions"})).json()
        patched = await api_client.patch(f"/api/mail/senders/{senders[0]['id']}", json={"important": True})
        assert patched.json()["important"] is True and patched.json()["decided_by"] == "user"
        overview = (await api_client.get("/api/mail/overview")).json()
        assert "personal" in overview["category_names"]
        assert (await api_client.get("/api/mail/messages/999999")).status_code == 404
