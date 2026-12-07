import base64
import json

import pytest
from fastapi.testclient import TestClient

import app as backend
import whatsapp_signup
from auth import issue_access_token, store_whatsapp_account, whatsapp_account


@pytest.fixture
def signup_env(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SESSION_SECRET", "test-session-secret-with-more-than-32-bytes")
    monkeypatch.setenv("VOICE_FEEDBACK_DB_PATH", str(tmp_path / "feedback.sqlite3"))
    monkeypatch.setenv("WHATSAPP_APP_ID", "test-app-id")
    monkeypatch.setenv("WHATSAPP_APP_SECRET", "test-app-secret")
    monkeypatch.setenv("WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID", "test-config-id")
    monkeypatch.setenv("WHATSAPP_GRAPH_VERSION", "v99.0")
    monkeypatch.setenv(
        "WHATSAPP_TOKEN_ENCRYPTION_KEY",
        base64.urlsafe_b64encode(b"k" * 32).decode().rstrip("="),
    )
    backend.auth.initialize()


def _headers(phone="+14165550123"):
    return {"Authorization": f"Bearer {issue_access_token('doctor-1', phone)}"}


def test_signup_completion_binds_encrypted_token_to_state_owner(
    signup_env, monkeypatch
):
    async def exchange(code, _settings):
        assert code == "single-use-code"
        return "meta-business-token"

    async def validate(phone_number_id, waba_id, token, _settings):
        assert (phone_number_id, waba_id, token) == (
            "123456789",
            "987654321",
            "meta-business-token",
        )
        return "+1 416 555 0123"

    monkeypatch.setattr(whatsapp_signup, "_exchange_code", exchange)
    monkeypatch.setattr(whatsapp_signup, "_validate_assets", validate)

    with TestClient(backend.app) as client:
        started = client.post(
            "/api/whatsapp/signup/session", headers=_headers()
        )
        assert started.status_code == 200
        signup_url = started.json()["signup_url"]
        assert "/connect/whatsapp#state=" in signup_url
        state = signup_url.split("#state=", 1)[1]
        assert len(state) >= 32

        completed = client.post(
            "/api/whatsapp/signup/complete",
            json={
                "state": state,
                "code": "single-use-code",
                "phone_number_id": "123456789",
                "waba_id": "987654321",
            },
        )
        assert completed.status_code == 200
        assert completed.json() == {
            "success": True,
            "display_phone_number": "+1 416 555 0123",
        }

        account = whatsapp_account("doctor-1")
        assert account is not None
        assert account["access_token"] == "meta-business-token"
        assert account["phone_number_id"] == "123456789"

        other_doctor = client.get(
            "/api/whatsapp/account",
            headers={
                "Authorization": f"Bearer {issue_access_token('doctor-2', '+14165550124')}"
            },
        )
        assert other_doctor.status_code == 200
        assert other_doctor.json() == {"connected": False}

        replay = client.post(
            "/api/whatsapp/signup/complete",
            json={
                "state": state,
                "code": "single-use-code",
                "phone_number_id": "123456789",
                "waba_id": "987654321",
            },
        )
        assert replay.status_code == 400

        details = client.get("/api/whatsapp/account", headers=_headers())
        assert details.status_code == 200
        assert details.json() == {
            "connected": True,
            "display_phone_number": "+1 416 555 0123",
            "phone_number_id": "123456789",
            "waba_id": "987654321",
        }
        assert "meta-business-token" not in json.dumps(details.json())


def test_signup_completion_cannot_be_used_without_a_valid_state(signup_env):
    with TestClient(backend.app) as client:
        response = client.post(
            "/api/whatsapp/signup/complete",
            json={
                "state": "not-a-valid-state-with-enough-length",
                "code": "unused",
                "phone_number_id": "123456789",
                "waba_id": "987654321",
            },
        )
    assert response.status_code == 400


def test_disconnect_only_affects_current_owner(signup_env):
    store_whatsapp_account(
        "doctor-1",
        phone_number_id="123456789",
        waba_id="987654321",
        access_token="token",
    )
    with TestClient(backend.app) as client:
        response = client.post(
            "/api/whatsapp/account/disconnect", headers=_headers()
        )
    assert response.status_code == 200
    assert whatsapp_account("doctor-1") is None


def test_embedded_signup_page_does_not_expose_meta_secret(signup_env):
    with TestClient(backend.app) as client:
        response = client.get("/connect/whatsapp")
    assert response.status_code == 200
    assert "test-app-id" in response.text
    assert "test-app-secret" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_signup_link_preserves_reverse_proxy_root_path(signup_env):
    with TestClient(backend.app, root_path="/voice") as client:
        response = client.post(
            "/api/whatsapp/signup/session", headers=_headers()
        )
    assert response.status_code == 200
    assert "/voice/connect/whatsapp#state=" in response.json()["signup_url"]
