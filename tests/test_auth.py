"""Login, logout, the token check, the login rate limit and signed links.

Runs against the dedicated ``silva_test`` database (see test_db_ingest);
skipped when PostgreSQL is unreachable, except the pure unit tests.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.services import auth
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

PASSWORD = "correct horse battery staple"

db_only = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")
pytestmark = pytest.mark.real_auth


@pytest.fixture
def configured(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "auth_username", "kevin")
    monkeypatch.setattr(settings, "auth_password_hash", auth.hash_password(PASSWORD))
    monkeypatch.setattr(settings, "auth_login_max_attempts", 3)
    monkeypatch.setattr(settings, "auth_login_window_seconds", 300)
    monkeypatch.setattr(settings, "auth_signing_key", None)


# --- unit -------------------------------------------------------------------


class TestCredentials:
    def test_right_and_wrong(self, configured) -> None:
        assert auth.check_credentials("kevin", PASSWORD)
        assert auth.check_credentials("  Kevin ", PASSWORD)  # username is case-insensitive
        assert not auth.check_credentials("kevin", "wrong")
        assert not auth.check_credentials("someone", PASSWORD)

    def test_nothing_configured_never_matches(self, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "auth_password_hash", "")
        assert not auth.login_configured()
        assert not auth.check_credentials("", "")

    def test_garbage_hash_does_not_crash(self, configured, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "auth_password_hash", "not-a-hash")
        assert not auth.check_credentials("kevin", PASSWORD)

    def test_tokens_are_random_and_stored_hashed(self) -> None:
        a, b = auth.new_token(), auth.new_token()
        assert a != b and a.startswith("silva_") and len(a) > 40
        assert auth.hash_token(a) != a and len(auth.hash_token(a)) == 64


class TestRateLimiter:
    def test_blocks_after_max_failures_until_the_window_passes(self, configured) -> None:
        limiter = auth.LoginRateLimiter()
        for t in (0, 10, 20):
            assert limiter.retry_after("ip", now=t) is None
            limiter.failed("ip", now=t)
        assert limiter.retry_after("ip", now=30) == 271
        assert limiter.retry_after("other-ip", now=30) is None
        # The first failure leaves the window at t=300.
        assert limiter.retry_after("ip", now=300.5) is None

    def test_success_clears_the_failures(self, configured) -> None:
        limiter = auth.LoginRateLimiter()
        limiter.failed("ip", now=0)
        limiter.failed("ip", now=1)
        limiter.succeeded("ip")
        limiter.failed("ip", now=2)
        assert limiter.retry_after("ip", now=3) is None


class TestSignedLinks:
    def test_valid_until_it_expires(self, configured) -> None:
        file_id = str(uuid.uuid4())
        path = auth.content_path(file_id, now=1_000_000)
        query = dict(part.split("=") for part in path.split("?")[1].split("&"))
        expires, sig = int(query["expires"]), query["sig"]
        assert expires > 1_000_000 + 3600  # at least one full period left
        assert auth.verify_content_signature(file_id, expires, sig, now=1_000_000)
        assert not auth.verify_content_signature(file_id, expires, sig, now=expires + 1)
        assert not auth.verify_content_signature(str(uuid.uuid4()), expires, sig, now=1_000_000)
        assert not auth.verify_content_signature(file_id, expires + 1, sig, now=1_000_000)

    def test_stable_within_a_period_for_image_caches(self, configured) -> None:
        file_id = str(uuid.uuid4())
        assert auth.content_path(file_id, now=3600 * 10 + 5) == auth.content_path(
            file_id, now=3600 * 10 + 3000
        )

    def test_changing_the_password_invalidates_links(self, configured, monkeypatch) -> None:
        file_id = str(uuid.uuid4())
        expires = auth.content_link_expiry()
        sig = auth.content_path(file_id).split("sig=")[1]
        monkeypatch.setattr(get_settings(), "auth_password_hash", auth.hash_password("other"))
        assert not auth.verify_content_signature(file_id, expires, sig)


# --- API --------------------------------------------------------------------

PROTECTED = [
    ("GET", "/api/files"),
    ("GET", "/api/files/facets"),
    ("GET", "/api/files/browse"),
    ("GET", f"/api/files/{uuid.uuid4()}"),
    ("POST", "/api/files"),
    ("GET", "/api/categories"),
    ("GET", "/api/search?q=x"),
    ("GET", "/api/llm/models"),
    ("POST", "/api/llm/chat"),
    ("GET", "/api/auth/me"),
    ("POST", "/api/auth/logout"),
]


@db_only
@pytest.mark.parametrize(("method", "path"), PROTECTED)
async def test_protected_endpoints_need_a_token(
    api_client, configured, method: str, path: str
) -> None:
    response = await api_client.request(method, path)
    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == "Bearer"
    bad = await api_client.request(method, path, headers={"Authorization": "Bearer silva_nope"})
    assert bad.status_code == 401


def test_health_is_open() -> None:
    assert TestClient(app).get("/health").status_code == 200


def test_login_without_configuration_is_503(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "auth_password_hash", "")
    response = TestClient(app).post(
        "/api/auth/login", json={"username": "kevin", "password": PASSWORD}
    )
    assert response.status_code == 503


@db_only
class TestLoginFlow:
    async def test_login_use_logout(self, api_client, configured) -> None:
        response = await api_client.post(
            "/api/auth/login",
            json={"username": "kevin", "password": PASSWORD, "device": "Fold 5"},
        )
        assert response.status_code == 200, response.text
        token = response.json()["token"]
        headers = {"Authorization": f"Bearer {token}"}

        me = await api_client.get("/api/auth/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["username"] == "kevin" and me.json()["device"] == "Fold 5"
        assert (await api_client.get("/api/files", headers=headers)).status_code == 200

        # A second device gets its own token; logging one out keeps the other.
        other = (
            await api_client.post(
                "/api/auth/login", json={"username": "kevin", "password": PASSWORD}
            )
        ).json()["token"]
        assert (await api_client.post("/api/auth/logout", headers=headers)).status_code == 204
        assert (await api_client.get("/api/files", headers=headers)).status_code == 401
        other_headers = {"Authorization": f"Bearer {other}"}
        assert (await api_client.get("/api/files", headers=other_headers)).status_code == 200

    async def test_wrong_password_then_rate_limited(self, api_client, configured) -> None:
        for _ in range(3):
            response = await api_client.post(
                "/api/auth/login", json={"username": "kevin", "password": "nope"}
            )
            assert response.status_code == 401
        blocked = await api_client.post(
            "/api/auth/login", json={"username": "kevin", "password": PASSWORD}
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0

    async def test_content_needs_a_token_or_a_signed_link(
        self, api_client, session_factory, configured, tmp_path
    ) -> None:
        from app.models.files import File, FileStatus

        (tmp_path / "_inbox").mkdir()
        (tmp_path / "_inbox" / "a.txt").write_text("hello")
        async with session_factory() as session:
            record = File(
                original_filename="a.txt",
                stored_path="_inbox/a.txt",
                mime_type="text/plain",
                size=5,
                sha256=uuid.uuid4().hex,
                status=FileStatus.DONE.value,
                tags=[],
            )
            session.add(record)
            await session.commit()
            file_id = str(record.id)

        plain = f"/api/files/{file_id}/content"
        assert (await api_client.get(plain)).status_code == 401
        assert (await api_client.get(plain + "?expires=99999999999&sig=forged")).status_code == 401

        token = (
            await api_client.post(
                "/api/auth/login", json={"username": "kevin", "password": PASSWORD}
            )
        ).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        assert (await api_client.get(plain, headers=headers)).text == "hello"

        record_json = (await api_client.get(f"/api/files/{file_id}", headers=headers)).json()
        signed = await api_client.get(record_json["content_url"])
        assert signed.status_code == 200 and signed.text == "hello"
