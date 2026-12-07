"""Phone OTP authentication and signed, short-lived app sessions."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, HTTPException, WebSocket
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/auth", tags=["authentication"])
LEGACY_OWNER_ID = "legacy"
SESSION_SECONDS = 60 * 60
OTP_SECONDS = 5 * 60
OTP_RESEND_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
MAX_AUTH_FRAME_BYTES = 4096
_current_owner: ContextVar[str] = ContextVar("current_owner", default=LEGACY_OWNER_ID)


def current_owner_id() -> str:
    return _current_owner.get()


def set_current_owner(owner_id: str):
    return _current_owner.set(owner_id)


def reset_current_owner(token) -> None:
    _current_owner.reset(token)


def _database_path() -> Path:
    backend_dir = Path(__file__).resolve().parent
    return Path(os.getenv("VOICE_FEEDBACK_DB_PATH", str(backend_dir / "data/voice_feedback.db")))


def _secret() -> bytes:
    value = os.getenv("APP_SESSION_SECRET", "").strip()
    if len(value) < 32:
        raise HTTPException(503, "Set a random APP_SESSION_SECRET of at least 32 characters.")
    return value.encode()


def initialize() -> None:
    path = _database_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    with sqlite3.connect(path, timeout=10) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS doctor_users (
            owner_id TEXT PRIMARY KEY,
            phone_e164 TEXT NOT NULL UNIQUE,
            created_at REAL NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS otp_challenges (
            phone_e164 TEXT PRIMARY KEY,
            code_hash TEXT NOT NULL,
            expires_at REAL NOT NULL,
            sent_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS doctor_whatsapp_accounts (
            owner_id TEXT PRIMARY KEY,
            phone_number_id TEXT NOT NULL UNIQUE,
            waba_id TEXT NOT NULL,
            encrypted_token BLOB NOT NULL,
            display_phone_number TEXT NOT NULL DEFAULT '',
            connected_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'connected'
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS whatsapp_signup_states (
            state_hash TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        )""")


def _token_cipher() -> AESGCM:
    value = os.getenv("WHATSAPP_TOKEN_ENCRYPTION_KEY", "").strip()
    try:
        key = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        key = b""
    if len(key) != 32:
        raise HTTPException(503, "Configure a 32-byte WHATSAPP_TOKEN_ENCRYPTION_KEY on the backend.")
    return AESGCM(key)


def store_whatsapp_account(owner_id: str, *, phone_number_id: str, waba_id: str,
                           access_token: str, display_phone_number: str = "") -> None:
    if not (phone_number_id.isdigit() and waba_id.isdigit() and access_token):
        raise HTTPException(400, "Meta returned invalid WhatsApp account details.")
    nonce = secrets.token_bytes(12)
    encrypted = nonce + _token_cipher().encrypt(nonce, access_token.encode(), owner_id.encode())
    with sqlite3.connect(_database_path(), timeout=10) as db:
        try:
            db.execute("""INSERT INTO doctor_whatsapp_accounts
                (owner_id,phone_number_id,waba_id,encrypted_token,display_phone_number,connected_at,status)
                VALUES(?,?,?,?,?,?,'connected')
                ON CONFLICT(owner_id) DO UPDATE SET
                phone_number_id=excluded.phone_number_id,waba_id=excluded.waba_id,
                encrypted_token=excluded.encrypted_token,
                display_phone_number=excluded.display_phone_number,
                connected_at=excluded.connected_at,status='connected'""",
                (owner_id, phone_number_id, waba_id, encrypted, display_phone_number, time.time()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This WhatsApp number is already connected to another account.") from None


def whatsapp_account(owner_id: str | None = None) -> dict | None:
    owner_id = owner_id or current_owner_id()
    initialize()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""SELECT * FROM doctor_whatsapp_accounts
            WHERE owner_id=? AND status='connected'""", (owner_id,)).fetchone()
    if row:
        try:
            encrypted = bytes(row["encrypted_token"])
            token = _token_cipher().decrypt(encrypted[:12], encrypted[12:], owner_id.encode()).decode()
        except (ValueError, TypeError, HTTPException):
            raise HTTPException(503, "The connected WhatsApp token could not be decrypted.") from None
        return {"owner_id": owner_id, "phone_number_id": row["phone_number_id"],
                "waba_id": row["waba_id"], "access_token": token,
                "display_phone_number": row["display_phone_number"]}
    if owner_id == LEGACY_OWNER_ID:
        values = {key: os.getenv(key, "").strip() for key in
                  ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
                   "WHATSAPP_WABA_ID", "WHATSAPP_GRAPH_VERSION")}
        if all(values.values()):
            return {"owner_id": owner_id, "access_token": values["WHATSAPP_ACCESS_TOKEN"],
                    "phone_number_id": values["WHATSAPP_PHONE_NUMBER_ID"],
                    "waba_id": values["WHATSAPP_WABA_ID"],
                    "graph_version": values["WHATSAPP_GRAPH_VERSION"],
                    "display_phone_number": ""}
    return None


def owner_for_whatsapp_number(phone_number_id: str, waba_id: str) -> str | None:
    initialize()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        row = db.execute("""SELECT owner_id FROM doctor_whatsapp_accounts
            WHERE phone_number_id=? AND waba_id=? AND status='connected'""",
                         (phone_number_id, waba_id)).fetchone()
    if row:
        return row[0]
    legacy = whatsapp_account(LEGACY_OWNER_ID)
    if legacy and legacy["phone_number_id"] == phone_number_id and legacy["waba_id"] == waba_id:
        return LEGACY_OWNER_ID
    return None


def disconnect_whatsapp_account(owner_id: str | None = None) -> None:
    owner_id = owner_id or current_owner_id()
    initialize()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        db.execute("DELETE FROM doctor_whatsapp_accounts WHERE owner_id=?", (owner_id,))


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        raise HTTPException(400, "Enter a valid phone number with its country code.")
    return f"+{digits}"


def _allowed_phones() -> set[str]:
    return {
        _normalize_phone(value)
        for value in os.getenv("DOCTOR_ALLOWED_PHONES", "").split(",")
        if value.strip()
    }


def _code_hash(phone: str, code: str) -> str:
    return hmac.new(_secret(), f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def issue_access_token(owner_id: str, phone: str, *, now: int | None = None) -> str:
    issued = int(time.time()) if now is None else now
    payload = _b64(json.dumps({
        "sub": owner_id,
        "phone": phone,
        "iat": issued,
        "exp": issued + SESSION_SECONDS,
    }, separators=(",", ":"), sort_keys=True).encode())
    signed = f"v1.{payload}".encode()
    signature = _b64(hmac.new(_secret(), signed, hashlib.sha256).digest())
    return f"v1.{payload}.{signature}"


def access_token_owner(token: str, *, now: int | None = None) -> str | None:
    try:
        version, payload, signature = token.split(".")
        if version != "v1":
            return None
        expected = _b64(hmac.new(_secret(), f"{version}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded)
        current = int(time.time()) if now is None else now
        owner_id = claims.get("sub")
        if (not isinstance(owner_id, str) or not owner_id or not isinstance(claims.get("exp"), int)
                or claims["exp"] <= current or claims.get("iat", current + 1) > current):
            return None
        return owner_id
    except (ValueError, TypeError, json.JSONDecodeError, HTTPException):
        return None


def owner_from_header(header: str) -> str | None:
    value = header.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    legacy = os.getenv("APP_ACCESS_TOKEN", "").strip()
    if legacy and hmac.compare_digest(value.encode(), legacy.encode()):
        return LEGACY_OWNER_ID
    return access_token_owner(value)


async def _send_otp(phone: str, code: str) -> None:
    settings = {
        key: os.getenv(key, "").strip()
        for key in ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
                    "WHATSAPP_GRAPH_VERSION", "WHATSAPP_OTP_TEMPLATE_NAME")
    }
    if not all(settings.values()):
        raise HTTPException(503, "Configure the approved WhatsApp OTP template and sender in the backend.")
    if not re.fullmatch(r"v\d+\.\d+", settings["WHATSAPP_GRAPH_VERSION"]):
        raise HTTPException(503, "Configure a valid WhatsApp Graph API version.")
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": phone.lstrip("+"),
        "type": "template",
        "template": {
            "name": settings["WHATSAPP_OTP_TEMPLATE_NAME"],
            "language": {"code": os.getenv("WHATSAPP_OTP_TEMPLATE_LANGUAGE", "en_US")},
            "components": [{
                "type": "body",
                "parameters": [{"type": "text", "text": code}],
            }, {
                "type": "button",
                "sub_type": "url",
                "index": "0",
                "parameters": [{"type": "text", "text": code}],
            }],
        },
    }
    url = (f"https://graph.facebook.com/{settings['WHATSAPP_GRAPH_VERSION']}/"
           f"{settings['WHATSAPP_PHONE_NUMBER_ID']}/messages")
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            response = await client.post(url, json=payload, headers={
                "Authorization": f"Bearer {settings['WHATSAPP_ACCESS_TOKEN']}",
                "Content-Type": "application/json",
            })
        if not response.is_success:
            raise HTTPException(503, "The WhatsApp verification message could not be sent.")
    except httpx.RequestError:
        raise HTTPException(503, "The WhatsApp verification service is unavailable.") from None


class SendOtpRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=24)


class VerifyOtpRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=24)
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")


@router.post("/otp/send")
async def send_otp(request: SendOtpRequest):
    initialize()
    phone = _normalize_phone(request.phone)
    allowed = _allowed_phones()
    if not allowed:
        raise HTTPException(503, "Configure DOCTOR_ALLOWED_PHONES before enabling doctor sign-in.")
    if phone not in allowed:
        return {"success": True, "message": "If this number is eligible, a verification code will be sent."}
    now = time.time()
    code = f"{secrets.randbelow(900000) + 100000:06d}"
    with sqlite3.connect(_database_path(), timeout=10) as db:
        previous = db.execute(
            "SELECT sent_at FROM otp_challenges WHERE phone_e164=?", (phone,)
        ).fetchone()
        if previous and now - previous[0] < OTP_RESEND_SECONDS:
            raise HTTPException(429, "Wait before requesting another verification code.")
        db.execute("""INSERT INTO otp_challenges(phone_e164,code_hash,expires_at,sent_at,attempts)
            VALUES(?,?,?,?,0) ON CONFLICT(phone_e164) DO UPDATE SET
            code_hash=excluded.code_hash, expires_at=excluded.expires_at,
            sent_at=excluded.sent_at, attempts=0""",
            (phone, _code_hash(phone, code), now + OTP_SECONDS, now))
    try:
        await _send_otp(phone, code)
    except Exception:
        with sqlite3.connect(_database_path(), timeout=10) as db:
            db.execute("DELETE FROM otp_challenges WHERE phone_e164=?", (phone,))
        raise
    return {"success": True, "message": "Verification code sent.", "expires_in_seconds": OTP_SECONDS}


@router.post("/otp/verify")
async def verify_otp(request: VerifyOtpRequest):
    initialize()
    phone = _normalize_phone(request.phone)
    allowed = _allowed_phones()
    if phone not in allowed:
        raise HTTPException(401, "The phone number or verification code is invalid.")
    now = time.time()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        challenge = db.execute(
            "SELECT * FROM otp_challenges WHERE phone_e164=?", (phone,)
        ).fetchone()
        if (not challenge or challenge["expires_at"] <= now
                or challenge["attempts"] >= OTP_MAX_ATTEMPTS):
            db.execute("DELETE FROM otp_challenges WHERE phone_e164=?", (phone,))
            db.commit()
            raise HTTPException(401, "The phone number or verification code is invalid.")
        expected = challenge["code_hash"]
        supplied = _code_hash(phone, request.code)
        if not hmac.compare_digest(expected, supplied):
            attempts = challenge["attempts"] + 1
            if attempts >= OTP_MAX_ATTEMPTS:
                db.execute("DELETE FROM otp_challenges WHERE phone_e164=?", (phone,))
            else:
                db.execute("UPDATE otp_challenges SET attempts=? WHERE phone_e164=?",
                           (attempts, phone))
            db.commit()
            raise HTTPException(401, "The phone number or verification code is invalid.")
        db.execute("DELETE FROM otp_challenges WHERE phone_e164=?", (phone,))
        row = db.execute("SELECT owner_id FROM doctor_users WHERE phone_e164=?", (phone,)).fetchone()
        owner_id = row["owner_id"] if row else str(uuid.uuid4())
        db.execute("""INSERT OR IGNORE INTO doctor_users(owner_id,phone_e164,created_at)
            VALUES(?,?,?)""", (owner_id, phone, now))
        db.commit()
    token = issue_access_token(owner_id, phone)
    return {"success": True, "access_token": token, "token_type": "Bearer",
            "expires_in": SESSION_SECONDS, "phone": phone}


def authorized(header: str) -> bool:
    return owner_from_header(header) is not None


async def authenticate_socket(socket: WebSocket) -> bool:
    header = socket.headers.get("authorization", "")
    owner_id = owner_from_header(header)
    if owner_id is None:
        try:
            async with asyncio.timeout(10):
                message = await socket.receive()
            raw = message.get("text")
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > 4096:
                raise ValueError("Invalid authentication frame")
            event = json.loads(raw)
            if isinstance(event, dict) and event.get("type") == "auth" and isinstance(event.get("token"), str):
                owner_id = owner_from_header(f"Bearer {event['token']}")
        except (TimeoutError, ValueError, json.JSONDecodeError):
            owner_id = None
    if owner_id is None:
        await socket.close(code=1008, reason="App access denied")
        return False
    socket.state.owner_id = owner_id
    return True
