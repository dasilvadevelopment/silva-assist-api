"""Shared test setup.

Every endpoint except /health and /api/auth/login needs a bearer token.
Most tests are about other things, so they run as an already logged-in
user (the token check is overridden). Tests marked ``real_auth`` use the
real check (see test_auth).
"""

from __future__ import annotations

import pytest

from app.api.deps import require_token
from app.main import app
from app.models.auth import ApiToken
from app.services import auth


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "real_auth: run with the real bearer-token check")


@pytest.fixture(autouse=True)
def _logged_in(request: pytest.FixtureRequest):
    auth.login_limiter.reset()
    if request.node.get_closest_marker("real_auth"):
        yield
        return
    app.dependency_overrides[require_token] = lambda: ApiToken(device="tests")
    yield
    app.dependency_overrides.pop(require_token, None)
