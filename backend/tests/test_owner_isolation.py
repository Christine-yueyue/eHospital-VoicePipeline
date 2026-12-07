import pytest
from fastapi.testclient import TestClient

import app as backend
from auth import issue_access_token


@pytest.fixture
def owners(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SESSION_SECRET", "test-session-secret-with-more-than-32-bytes")
    monkeypatch.setenv("VOICE_FEEDBACK_DB_PATH", str(tmp_path / "feedback.sqlite3"))
    monkeypatch.setenv("INBOX_DB_PATH", str(tmp_path / "inbox.sqlite3"))
    monkeypatch.setenv("VOICE_FEEDBACK_AUDIO_DIR", str(tmp_path / "audio"))
    return {
        "doctor-1": {
            "Authorization": f"Bearer {issue_access_token('doctor-1', '+14165550123')}"
        },
        "doctor-2": {
            "Authorization": f"Bearer {issue_access_token('doctor-2', '+14165550124')}"
        },
    }


def test_contacts_and_consent_are_isolated_by_signed_owner(owners):
    with TestClient(backend.app) as client:
        first = client.post(
            "/api/whatsapp/contacts",
            headers=owners["doctor-1"],
            json={"name": "First doctor patient", "phone": "+14165550999"},
        )
        second = client.post(
            "/api/whatsapp/contacts",
            headers=owners["doctor-2"],
            json={"name": "Second doctor patient", "phone": "+14165550999"},
        )
        assert first.status_code == second.status_code == 200
        first_contact = first.json()["contact"]
        second_contact = second.json()["contact"]
        assert first_contact["id"] != second_contact["id"]

        first_list = client.get(
            "/api/whatsapp/contacts", headers=owners["doctor-1"]
        ).json()["contacts"]
        second_list = client.get(
            "/api/whatsapp/contacts", headers=owners["doctor-2"]
        ).json()["contacts"]
        assert [contact["name"] for contact in first_list] == [
            "First doctor patient"
        ]
        assert [contact["name"] for contact in second_list] == [
            "Second doctor patient"
        ]

        cross_owner_update = client.post(
            "/api/whatsapp/contacts/consent",
            headers=owners["doctor-2"],
            json={
                "id": first_contact["id"],
                "consent": "granted",
                "source": "Explicit test permission",
            },
        )
        assert cross_owner_update.status_code == 404
        refreshed = client.get(
            "/api/whatsapp/contacts", headers=owners["doctor-1"]
        ).json()["contacts"]
        assert refreshed[0]["consent"] == "unknown"
