from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os

os.environ.setdefault("DEV_MODE", "true")
os.environ.setdefault("MONDAY_SIGNING_SECRET", "signing-secret-for-tests")
os.environ.setdefault("MONDAY_CLIENT_SECRET", "client-secret-for-tests")

import jwt
import pytest
from fastapi.testclient import TestClient

from app import storage
from app.config import get_settings
from app.main import app
from app.phone import normalize_msisdn, normalize_recipients
from app.security import delivery_token
from app.services.nimba import extract_message_ids, normalize_sender_names

SIGNING_SECRET = "signing-secret-for-tests"
CLIENT_SECRET = "client-secret-for-tests"
ACCOUNT_ID = 1825529


@pytest.fixture(autouse=True)
def _fresh_storage():
    storage.reset_backend(storage._InMemoryBackend())
    yield
    storage.reset_backend(None)


@pytest.fixture
def client():
    return TestClient(app)


def integration_token(**overrides):
    claims = {
        "accountId": ACCOUNT_ID,
        "userId": 4012689,
        "shortLivedToken": "short-lived",
        "exp": 9999999999,
    }
    claims.update(overrides)
    return jwt.encode(claims, SIGNING_SECRET, algorithm="HS256")


def session_token(is_admin=True):
    claims = {
        "dat": {"account_id": ACCOUNT_ID, "user_id": 4012689, "is_admin": is_admin},
        "exp": 9999999999,
    }
    return jwt.encode(claims, CLIENT_SECRET, algorithm="HS256")


# --- normalisation des numeros -------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("+224 622 00 00 00", "224622000000"),
        ("00224622000000", "224622000000"),
        ("622-00-00-00", "224622000000"),
        ("(224) 622000000", "224622000000"),
        ("0622000000", "224622000000"),
    ],
)
def test_normalize_msisdn(raw, expected):
    assert normalize_msisdn(raw) == expected


def test_normalize_recipients_dedupes_and_reports_rejects():
    valid, rejected = normalize_recipients("+224622000000, 622000000\nabc")
    assert valid == ["224622000000"]
    assert rejected == ["abc"]


# --- parsing des reponses Nimba ------------------------------------------


def test_sender_names_filters_unapproved():
    payload = {"results": [{"name": "NIMBA", "status": "accepted"}, {"name": "TEST", "status": "pending"}]}
    assert normalize_sender_names(payload) == ["NIMBA"]


def test_extract_message_ids_from_nested_payload():
    assert extract_message_ids({"data": {"messageid": "abc-123"}}) == ["abc-123"]


# --- securite -------------------------------------------------------------


def test_health_is_public(client):
    assert client.get("/health").status_code == 200


def test_action_rejects_missing_token(client):
    response = client.post("/monday/action/send-sms", json={"payload": {}})
    assert response.status_code == 401


def test_action_rejects_forged_token(client):
    forged = jwt.encode({"accountId": ACCOUNT_ID, "exp": 9999999999}, "wrong", algorithm="HS256")
    response = client.post(
        "/monday/action/send-sms",
        json={"payload": {}},
        headers={"Authorization": forged},
    )
    assert response.status_code == 401


def test_credentials_require_admin(client):
    response = client.put(
        "/api/credentials",
        json={"sid": "x", "secret": "y"},
        headers={"Authorization": session_token(is_admin=False)},
    )
    assert response.status_code == 403


# --- bloc d'action --------------------------------------------------------


def test_action_reports_missing_credentials(client):
    response = client.post(
        "/monday/action/send-sms",
        json={"payload": {"inputFields": {"messageText": "Bonjour", "recipient": "622000000"}}},
        headers={"Authorization": integration_token()},
    )
    assert response.status_code == 400
    assert response.json()["notificationErrorTitle"] == "Nimba SMS n'est pas connecte"


def test_action_reads_input_fields_and_sends(client, monkeypatch):
    storage._get_backend().put(
        f"nimba_credentials:{ACCOUNT_ID}",
        {"sid": "sid", "secret": "secret", "default_sender": "NIMBA"},
    )
    captured = {}

    async def fake_send(self, recipients, message, sender_name=None, callback_url=None):
        captured.update(recipients=recipients, message=message, sender_name=sender_name)
        return {"messageid": "msg-1"}

    monkeypatch.setattr("app.services.nimba.NimbaClient.send_sms", fake_send)

    response = client.post(
        "/monday/action/send-sms",
        json={
            "payload": {
                "inputFields": {
                    "messageText": "Votre colis est arrive",
                    "recipient": "+224 622 00 00 00",
                    "senderName": "NIMBA",
                }
            }
        },
        headers={"Authorization": integration_token()},
    )

    assert response.status_code == 200
    assert response.json()["outputFields"]["recipientCount"] == 1
    assert captured["recipients"] == ["224622000000"]
    assert captured["sender_name"] == "NIMBA"


def test_action_falls_back_to_inbound_field_values(client, monkeypatch):
    storage._get_backend().put(
        f"nimba_credentials:{ACCOUNT_ID}", {"sid": "s", "secret": "x", "default_sender": ""}
    )

    async def fake_send(self, recipients, message, sender_name=None, callback_url=None):
        return {"messageid": "msg-2"}

    monkeypatch.setattr("app.services.nimba.NimbaClient.send_sms", fake_send)

    response = client.post(
        "/monday/action/send-sms",
        json={
            "payload": {
                "inboundFieldValues": {"messageText": "Rappel", "recipient": "622000001"}
            }
        },
        headers={"Authorization": integration_token()},
    )
    assert response.status_code == 200


def test_action_rejects_empty_message(client):
    storage._get_backend().put(
        f"nimba_credentials:{ACCOUNT_ID}", {"sid": "s", "secret": "x", "default_sender": ""}
    )
    response = client.post(
        "/monday/action/send-sms",
        json={"payload": {"inputFields": {"recipient": "622000000"}}},
        headers={"Authorization": integration_token()},
    )
    assert response.status_code == 400
    assert response.json()["severityCode"] == 4000


def test_action_surfaces_permanent_nimba_error_without_retry(client, monkeypatch):
    from app.services.nimba import NimbaError

    storage._get_backend().put(
        f"nimba_credentials:{ACCOUNT_ID}", {"sid": "s", "secret": "x", "default_sender": ""}
    )

    async def fake_send(self, recipients, message, sender_name=None, callback_url=None):
        raise NimbaError("Identifiants Nimba SMS refuses.", status_code=401, permanent=True)

    monkeypatch.setattr("app.services.nimba.NimbaClient.send_sms", fake_send)

    response = client.post(
        "/monday/action/send-sms",
        json={"payload": {"inputFields": {"messageText": "Hi", "recipient": "622000000"}}},
        headers={"Authorization": integration_token()},
    )
    assert response.status_code == 400
    assert response.json()["severityCode"] == 4000


def test_cors_allows_monday_origin(client):
    response = client.options(
        "/api/credentials",
        headers={
            "Origin": "https://acme.monday.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.headers.get("access-control-allow-origin") == "https://acme.monday.com"


# --- envoi manuel depuis la vue -------------------------------------------


def test_manual_send_requires_credentials(client):
    response = client.post(
        "/api/send",
        json={"message": "Bonjour", "recipients": ["622000000"]},
        headers={"Authorization": session_token()},
    )
    assert response.status_code == 409


def test_manual_send_normalizes_and_reports_rejects(client, monkeypatch):
    storage._get_backend().put(
        f"nimba_credentials:{ACCOUNT_ID}",
        {"sid": "sid", "secret": "secret", "default_sender": "NIMBA"},
    )

    async def fake_send(self, recipients, message, sender_name=None, callback_url=None):
        return {"messageid": "msg-9"}

    monkeypatch.setattr("app.services.nimba.NimbaClient.send_sms", fake_send)

    response = client.post(
        "/api/send",
        json={"message": "Bonjour", "recipients": ["+224622000000", "622000000", "oops"]},
        headers={"Authorization": session_token()},
    )
    body = response.json()
    assert response.status_code == 200
    assert body["sent_count"] == 1
    assert body["rejected"] == ["oops"]
    assert body["message_ids"] == ["msg-9"]


def test_manual_send_rejects_view_only_user(client):
    token = jwt.encode(
        {
            "dat": {"account_id": ACCOUNT_ID, "user_id": 1, "is_view_only": True},
            "exp": 9999999999,
        },
        CLIENT_SECRET,
        algorithm="HS256",
    )
    response = client.post(
        "/api/send",
        json={"message": "Bonjour", "recipients": ["622000000"]},
        headers={"Authorization": token},
    )
    assert response.status_code == 403


# --- rapports de livraison et cycle de vie --------------------------------


def lifecycle_token(secret=CLIENT_SECRET, **claims):
    return jwt.encode({"accountId": ACCOUNT_ID, "exp": 9999999999} | claims, secret, algorithm="HS256")


def uninstall(client, token, account_id=ACCOUNT_ID):
    return client.post(
        "/monday/lifecycle",
        json={"type": "uninstall", "data": {"account_id": account_id}},
        headers={"Authorization": token},
    )


def store_message(message_id, **data):
    asyncio.run(storage.record_message(ACCOUNT_ID, message_id, {"status": "sent"} | data))


def dlr_url(account_id=ACCOUNT_ID, token=None):
    return f"/nimba/dlr/{account_id}/{token or delivery_token(ACCOUNT_ID)}"


def test_dlr_ignores_payload_without_identifiers(client):
    response = client.post(dlr_url(), json={"status": "received"})
    assert response.json()["status"] == "ignored"


def test_dlr_probe_answers_only_with_valid_token(client):
    assert client.get(dlr_url()).status_code == 200
    assert client.get(dlr_url(token="0" * 64)).status_code == 404


@pytest.mark.parametrize(
    "url", ["/nimba/dlr", dlr_url(token="0" * 64), dlr_url(token="é"), dlr_url(account_id=42)]
)
def test_dlr_rejects_forged_url(client, url):
    store_message("msg-1")
    response = client.post(url, json={"messageid": "msg-1", "status": "failed"})
    assert response.status_code == 404
    assert asyncio.run(storage.get_message(ACCOUNT_ID, "msg-1"))["status"] == "sent"


def test_dlr_never_creates_unknown_message(client):
    response = client.post(dlr_url(), json={"messageid": "ghost", "status": "received"})
    assert response.json()["status"] == "ignored"
    assert asyncio.run(storage.get_message(ACCOUNT_ID, "ghost")) is None


def test_dlr_records_status_without_contact(client):
    store_message("msg-1", board_id="1", item_id="2", dlr_column_id="status")
    response = client.post(
        dlr_url(),
        json={"messageid": "msg-1", "contact": "+224622000000", "status": "received"},
    )
    assert response.json() == {"status": "recorded", "board_updated": "no"}
    stored = asyncio.run(storage.get_message(ACCOUNT_ID, "msg-1"))
    assert stored["status"] == "delivered"
    assert "622000000" not in str(stored)


def test_dlr_writes_back_to_board_when_authorized(client, monkeypatch):
    storage._get_backend().put(
        f"monday_access_token:{ACCOUNT_ID}", {"access_token": "oauth-token"}
    )
    store_message("msg-2", board_id="10", item_id="20", dlr_column_id="statut")
    captured = {}

    async def fake_set_status(self, board_id, item_id, column_id, label):
        captured.update(board_id=board_id, item_id=item_id, column_id=column_id, label=label)

    monkeypatch.setattr("app.services.monday_api.MondayClient.set_status", fake_set_status)

    response = client.post(dlr_url(), json={"messageid": "msg-2", "status": "failed"})
    assert response.json()["board_updated"] == "yes"
    assert captured["label"] == "Echec"
    assert captured["column_id"] == "statut"


def test_lifecycle_purges_everything_on_uninstall(client):
    backend = storage._get_backend()
    backend.put(f"nimba_credentials:{ACCOUNT_ID}", {"sid": "s", "secret": "x"})
    backend.put(f"monday_access_token:{ACCOUNT_ID}", {"access_token": "t"})
    backend.put("nimba_credentials:42", {"sid": "other", "secret": "y"})
    store_message("msg-1")

    assert uninstall(client, lifecycle_token()).json()["status"] == "purged"
    assert list(backend._data) == ["nimba_credentials:42"]


def test_lifecycle_rejects_other_account(client):
    storage._get_backend().put("nimba_credentials:42", {"sid": "s", "secret": "x"})
    assert uninstall(client, lifecycle_token(), account_id=42).status_code == 403
    assert storage._get_backend().get("nimba_credentials:42")


@pytest.mark.parametrize(
    "token",
    [
        session_token(),
        session_token(is_admin=False),
        lifecycle_token(secret=SIGNING_SECRET),
        lifecycle_token(accountId=None),
        lifecycle_token(exp=1),
    ],
)
def test_lifecycle_rejects_untrusted_token(client, token):
    assert uninstall(client, token).status_code == 401


def test_lifecycle_requires_token_and_json(client):
    assert client.post("/monday/lifecycle", json={}).status_code == 401
    response = client.post(
        "/monday/lifecycle", content="{", headers={"Authorization": lifecycle_token()}
    )
    assert response.status_code == 400


def test_tracked_messages_are_bounded(monkeypatch):
    monkeypatch.setattr(storage, "MAX_TRACKED_MESSAGES", 2)
    for number in range(3):
        store_message(f"m{number}")
    assert asyncio.run(storage.get_message(ACCOUNT_ID, "m0")) is None
    assert asyncio.run(storage.get_message(ACCOUNT_ID, "m2"))


# --- secrets absents ------------------------------------------------------


@pytest.fixture
def no_secrets(monkeypatch):
    monkeypatch.setattr(get_settings(), "monday_client_secret", "")
    monkeypatch.setattr(get_settings(), "monday_signing_secret", "")


def forged_with_empty_key():
    parts = [{"alg": "HS256", "typ": "JWT"}, {"accountId": ACCOUNT_ID, "exp": 9999999999}]
    encoded = [base64.urlsafe_b64encode(json.dumps(p).encode()).rstrip(b"=") for p in parts]
    signature = hmac.new(b"", b".".join(encoded), hashlib.sha256).digest()
    return b".".join([*encoded, base64.urlsafe_b64encode(signature).rstrip(b"=")]).decode()


def test_empty_secret_never_authenticates(client, no_secrets):
    forged = forged_with_empty_key()
    assert uninstall(client, forged).status_code == 500
    assert client.get("/oauth/install", params={"token": forged}).status_code == 500
    response = client.get("/oauth/callback", params={"code": "c", "state": forged})
    assert response.status_code == 500
    assert client.get(dlr_url(token="x")).status_code == 500


def test_startup_fails_without_secrets(no_secrets, monkeypatch):
    monkeypatch.setattr(get_settings(), "dev_mode", False)
    with pytest.raises(RuntimeError, match="MONDAY_CLIENT_SECRET"):
        with TestClient(app):
            pass


def test_startup_succeeds_with_secrets(monkeypatch):
    monkeypatch.setattr(get_settings(), "dev_mode", False)
    with TestClient(app) as started:
        assert started.get("/health").status_code == 200


# --- url de webhook -------------------------------------------------------


@pytest.mark.parametrize("is_admin", [True, False])
def test_webhook_path_is_admin_only(client, monkeypatch, is_admin):
    async def fake_names(self):
        return ["NIMBA"]

    monkeypatch.setattr("app.services.nimba.NimbaClient.list_sender_names", fake_names)
    storage._get_backend().put(f"nimba_credentials:{ACCOUNT_ID}", {"sid": "s", "secret": "x"})
    response = client.get("/api/credentials", headers={"Authorization": session_token(is_admin)})
    assert response.json()["webhook_path"] == (dlr_url() if is_admin else None)


def test_security_headers_present(client):
    response = client.get("/health")
    assert response.headers["Strict-Transport-Security"].startswith("max-age=31536000")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
