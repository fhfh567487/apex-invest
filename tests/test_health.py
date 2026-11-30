"""Boot and liveness checks.

The web process must answer /healthz even when the database is unreachable,
otherwise Render's port check fails and the service looks dead.
"""

import pytest

from app import app


@pytest.fixture()
def client():
    app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
    with app.test_client() as test_client:
        yield test_client


def test_healthz_answers_without_database(client):
    response = client.get("/healthz")

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "ok"
    assert isinstance(payload["database"], bool)


def test_healthz_is_cheap_repeatable(client):
    for _ in range(3):
        assert client.get("/healthz").status_code == 200
