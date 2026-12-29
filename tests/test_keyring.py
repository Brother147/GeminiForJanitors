from flask import Flask

import gfjproxy.routes.keyring as keyring_module


def _allow_keyring_request(monkeypatch):
    monkeypatch.setattr(keyring_module, "allow_request", lambda *args: (True, 0))


def test_keyring_busy_rejects_before_reading_request_body(monkeypatch):
    app = Flask(__name__)
    _allow_keyring_request(monkeypatch)
    monkeypatch.setattr(keyring_module, "acquire_capacity_slot", lambda *args: None)

    with app.test_request_context(
        "/keyring/api", method="POST", data=b"{}", content_type="application/json"
    ):
        current_request = keyring_module.request._get_current_object()

        def fail_if_read():
            raise AssertionError("body should not be read when no slot is available")

        monkeypatch.setattr(current_request, "get_data", fail_if_read)
        result, status = keyring_module.api()

    assert status == 429
    assert result["error"] == "Keyring is busy. Please retry shortly."


def test_keyring_releases_capacity_after_oversized_request(monkeypatch):
    app = Flask(__name__)
    released = []
    _allow_keyring_request(monkeypatch)
    monkeypatch.setattr(
        keyring_module,
        "acquire_capacity_slot",
        lambda *args: lambda: released.append(True),
    )
    body = b"x" * (keyring_module.KEYRING_MAX_REQUEST_BYTES + 1)

    with app.test_request_context(
        "/keyring/api", method="POST", data=body, content_type="application/json"
    ):
        result, status = keyring_module.api()

    assert status == 413
    assert result["error"] == "Keyring request body is too large."
    assert released == [True]


def test_google_subject_validation_checks_google_claims(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "iss": "https://accounts.google.com",
                "aud": keyring_module.CLIENT_ID,
                "sub": "google-subject-123",
                "exp": 4_102_444_800,
            }

    monkeypatch.setattr(keyring_module.http_client, "get", lambda *args, **kwargs: FakeResponse())

    assert keyring_module._verified_google_subject("signed.id.token") == "google-subject-123"


def test_google_subject_validation_rejects_wrong_audience(monkeypatch):
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "iss": "https://accounts.google.com",
                "aud": "attacker-client-id",
                "sub": "google-subject-123",
                "exp": 4_102_444_800,
            }

    monkeypatch.setattr(keyring_module.http_client, "get", lambda *args, **kwargs: FakeResponse())

    import pytest

    with pytest.raises(ValueError, match="different OAuth client"):
        keyring_module._verified_google_subject("signed.id.token")


def test_keyring_revocation_refuses_to_race_an_active_generation(monkeypatch):
    from flask import Flask

    class FakeStorage:
        unlock_calls = 0

        def lock(self, xuid):
            return False

        def unlock(self, xuid):
            self.unlock_calls += 1

    app = Flask(__name__)
    _allow_keyring_request(monkeypatch)
    storage = FakeStorage()
    monkeypatch.setattr(keyring_module, "storage", storage)

    with app.test_request_context(
        "/keyring/revoke",
        method="POST",
        headers={"Authorization": "Bearer gfjproxy.gemini_cli.example"},
    ):
        payload, status = keyring_module.revoke()

    assert status == 409
    assert "currently in use" in payload["error"]
    assert storage.unlock_calls == 0
