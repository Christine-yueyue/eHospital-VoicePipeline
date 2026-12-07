import asyncio
import re
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as backend
import auth


@pytest.fixture
def doctor_auth(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SESSION_SECRET", "test-session-secret-with-more-than-32-bytes")
    monkeypatch.setenv("DOCTOR_ALLOWED_PHONES", "+14165550123")
    monkeypatch.setenv("VOICE_FEEDBACK_DB_PATH", str(tmp_path / "feedback.sqlite3"))
    sent_codes = []

    async def send_code(phone, code):
        sent_codes.append((phone, code))

    monkeypatch.setattr(auth, "_send_otp", send_code)
    auth.initialize()
    return sent_codes


def test_otp_creates_stable_doctor_session_and_is_single_use(doctor_auth):
    with TestClient(backend.app) as client:
        sent = client.post(
            "/api/auth/otp/send",
            json={"phone": "+1 (416) 555-0123"},
        )
        assert sent.status_code == 200
        assert sent.json()["success"] is True
        assert len(doctor_auth) == 1
        assert doctor_auth[0][0] == "+14165550123"
        assert re.fullmatch(r"[0-9]{6}", doctor_auth[0][1])
        assert doctor_auth[0][1] not in sent.text

        verified = client.post(
            "/api/auth/otp/verify",
            json={"phone": "+14165550123", "code": doctor_auth[0][1]},
        )
        assert verified.status_code == 200
        token = verified.json()["access_token"]
        owner_id = auth.access_token_owner(token)
        assert owner_id
        assert verified.json()["phone"] == "+14165550123"

        config = client.get(
            "/api/config", headers={"Authorization": f"Bearer {token}"}
        )
        assert config.status_code == 200

        replay = client.post(
            "/api/auth/otp/verify",
            json={"phone": "+14165550123", "code": doctor_auth[0][1]},
        )
        assert replay.status_code == 401


def test_unapproved_phone_does_not_send_code(doctor_auth):
    with TestClient(backend.app) as client:
        response = client.post(
            "/api/auth/otp/send",
            json={"phone": "+14165550124"},
        )
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert "eligible" in response.json()["message"]
    assert doctor_auth == []


def test_otp_resend_cooldown_and_attempt_limit(doctor_auth):
    with TestClient(backend.app) as client:
        first = client.post(
            "/api/auth/otp/send",
            json={"phone": "+14165550123"},
        )
        second = client.post(
            "/api/auth/otp/send",
            json={"phone": "+14165550123"},
        )
        assert first.status_code == 200
        assert second.status_code == 429
        assert len(doctor_auth) == 1

        correct_code = doctor_auth[0][1]
        wrong_code = "000000" if correct_code != "000000" else "000001"
        for _ in range(auth.OTP_MAX_ATTEMPTS):
            rejected = client.post(
                "/api/auth/otp/verify",
                json={"phone": "+14165550123", "code": wrong_code},
            )
            assert rejected.status_code == 401
        rejected = client.post(
            "/api/auth/otp/verify",
            json={"phone": "+14165550123", "code": correct_code},
        )
        assert rejected.status_code == 401


def test_signed_session_expiration_is_enforced(doctor_auth):
    token = auth.issue_access_token("doctor-owner", "+14165550123", now=100)
    assert auth.access_token_owner(token, now=100) == "doctor-owner"
    assert auth.access_token_owner(
        token, now=100 + auth.SESSION_SECONDS
    ) is None


def test_otp_sender_uses_authentication_template_body_and_copy_code_button(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(
        "VOICE_FEEDBACK_DB_PATH", str(tmp_path / "feedback.sqlite3")
    )
    auth.initialize()
    settings = {
        "WHATSAPP_ACCESS_TOKEN": "meta-test-token",
        "WHATSAPP_PHONE_NUMBER_ID": "123456789",
        "WHATSAPP_GRAPH_VERSION": "v99.0",
        "WHATSAPP_OTP_TEMPLATE_NAME": "doctor_login",
        "WHATSAPP_OTP_TEMPLATE_LANGUAGE": "en_US",
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    calls = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, *, json, headers):
            calls.append((url, json, headers))
            return SimpleNamespace(is_success=True)

    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **_kwargs: Client())
    asyncio.run(auth._send_otp("+14165550123", "123456"))

    url, payload, headers = calls[0]
    assert url.endswith("/v99.0/123456789/messages")
    assert headers["Authorization"] == "Bearer meta-test-token"
    assert payload["template"]["name"] == "doctor_login"
    assert payload["template"]["components"] == [
        {
            "type": "body",
            "parameters": [{"type": "text", "text": "123456"}],
        },
        {
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [{"type": "text", "text": "123456"}],
        },
    ]
