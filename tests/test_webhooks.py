"""Tests for the signed GitHub webhook endpoint.

We sign a body with the same secret the app uses and check the three cases:
a valid signature is accepted (202), a wrong one is rejected (401), and a
missing one is rejected (401). No Postgres, Redis or network needed.
"""

import hashlib
import hmac

from fastapi.testclient import TestClient

from validationops.api.main import app
from validationops.config import settings

client = TestClient(app)

BODY = b'{"action": "completed", "workflow_run": {"conclusion": "failure"}}'


def _sign(body: bytes) -> str:
    """Produce the header value GitHub would send for this body."""
    digest = hmac.new(settings.github_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_valid_signature_accepted():
    response = client.post(
        "/webhooks/github",
        content=BODY,
        headers={"X-Hub-Signature-256": _sign(BODY)},
    )
    assert response.status_code == 202


def test_bad_signature_rejected():
    response = client.post(
        "/webhooks/github",
        content=BODY,
        headers={"X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert response.status_code == 401


def test_missing_signature_rejected():
    response = client.post("/webhooks/github", content=BODY)
    assert response.status_code == 401


def test_tampered_body_rejected():
    """A valid signature for one body must not validate a different body."""
    response = client.post(
        "/webhooks/github",
        content=b'{"action": "tampered"}',
        headers={"X-Hub-Signature-256": _sign(BODY)},
    )
    assert response.status_code == 401
