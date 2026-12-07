"""Meta Embedded Signup and per-doctor WhatsApp account management."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

import auth

router = APIRouter(tags=["WhatsApp account"])
SIGNUP_STATE_SECONDS = 10 * 60


def _database_path() -> Path:
    return Path(os.getenv("VOICE_FEEDBACK_DB_PATH", str(
        Path(__file__).resolve().parent / "data/voice_feedback.db"
    )))


def _settings() -> dict[str, str]:
    return {
        "app_id": os.getenv("WHATSAPP_APP_ID", "").strip(),
        "app_secret": os.getenv("WHATSAPP_APP_SECRET", "").strip(),
        "config_id": os.getenv("WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID", "").strip(),
        "graph_version": os.getenv("WHATSAPP_GRAPH_VERSION", "").strip(),
    }


def _require_settings() -> dict[str, str]:
    settings = _settings()
    if not all(settings.values()) or not re.fullmatch(r"v\d+\.\d+", settings["graph_version"]):
        raise HTTPException(503, "Configure the Meta Embedded Signup app, configuration ID, app secret, and Graph API version.")
    return settings


def _script_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")


def _api_base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.post("/api/whatsapp/signup/session")
async def create_signup_session(request: Request):
    settings = _require_settings()
    auth.initialize()
    state = secrets.token_urlsafe(32)
    now = time.time()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        db.execute("DELETE FROM whatsapp_signup_states WHERE expires_at<=?", (now,))
        db.execute(
            "INSERT INTO whatsapp_signup_states(state_hash,owner_id,created_at,expires_at) VALUES(?,?,?,?)",
            (hashlib.sha256(state.encode()).hexdigest(), auth.current_owner_id(),
             now, now + SIGNUP_STATE_SECONDS),
        )
    page_url = f"{_api_base(request)}/connect/whatsapp#state={quote(state)}"
    return {"signup_url": page_url, "expires_in_seconds": SIGNUP_STATE_SECONDS,
            "app_id": settings["app_id"]}


class SignupCompletion(BaseModel):
    state: str = Field(min_length=32, max_length=128)
    code: str = Field(min_length=1, max_length=4096)
    phone_number_id: str = Field(pattern=r"^[0-9]{1,32}$")
    waba_id: str = Field(pattern=r"^[0-9]{1,32}$")


def _consume_signup_state(state: str) -> str:
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    now = time.time()
    with sqlite3.connect(_database_path(), timeout=10) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT owner_id FROM whatsapp_signup_states WHERE state_hash=? AND expires_at>?",
            (state_hash, now),
        ).fetchone()
        db.execute("DELETE FROM whatsapp_signup_states WHERE state_hash=?", (state_hash,))
        if row is None:
            raise HTTPException(400, "The WhatsApp signup session is invalid or expired. Start again in the app.")
        return row[0]


async def _graph_request(method: str, url: str, *, params=None, json_body=None, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.request(method, url, params=params, json=json_body,
                                            headers=headers)
    except httpx.RequestError:
        raise HTTPException(503, "Meta could not be reached. Start a new WhatsApp signup session.") from None
    try:
        body = response.json()
    except ValueError:
        body = {}
    if not response.is_success or not isinstance(body, dict):
        raise HTTPException(502, "Meta rejected the WhatsApp signup. Check the app permissions and try again.")
    return body


async def _exchange_code(code: str, settings: dict[str, str]) -> str:
    url = f"https://graph.facebook.com/{settings['graph_version']}/oauth/access_token"
    params = {
        "client_id": settings["app_id"],
        "client_secret": settings["app_secret"],
        "code": code,
    }
    redirect_uri = os.getenv("WHATSAPP_SIGNUP_REDIRECT_URI", "").strip()
    if redirect_uri:
        params["redirect_uri"] = redirect_uri
    body = await _graph_request("GET", url, params=params)
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise HTTPException(502, "Meta did not return a WhatsApp access token.")
    return token


async def _validate_assets(phone_number_id: str, waba_id: str, token: str,
                           settings: dict[str, str]) -> str:
    root = f"https://graph.facebook.com/{settings['graph_version']}"
    phone = await _graph_request(
        "GET", f"{root}/{phone_number_id}",
        params={"fields": "id,display_phone_number"}, token=token,
    )
    if phone.get("id") != phone_number_id:
        raise HTTPException(400, "Meta returned a phone number that could not be verified.")

    cursor = None
    found = False
    for _ in range(10):
        params = {"fields": "id", "limit": "100"}
        if cursor:
            params["after"] = cursor
        page = await _graph_request(
            "GET", f"{root}/{waba_id}/phone_numbers", params=params, token=token,
        )
        data = page.get("data")
        if not isinstance(data, list):
            raise HTTPException(502, "Meta returned an invalid WhatsApp account response.")
        if any(isinstance(item, dict) and item.get("id") == phone_number_id for item in data):
            found = True
            break
        paging = page.get("paging", {})
        cursor = paging.get("cursors", {}).get("after") if isinstance(paging, dict) else None
        if not cursor or not data:
            break
    if not found:
        raise HTTPException(400, "The selected phone number does not belong to the selected WhatsApp Business Account.")

    await _graph_request("POST", f"{root}/{waba_id}/subscribed_apps", token=token)
    display_number = phone.get("display_phone_number", "")
    return display_number if isinstance(display_number, str) else ""


@router.post("/api/whatsapp/signup/complete")
async def complete_signup(completion: SignupCompletion):
    auth.initialize()
    owner_id = _consume_signup_state(completion.state)
    settings = _require_settings()
    token = await _exchange_code(completion.code, settings)
    display_number = await _validate_assets(
        completion.phone_number_id, completion.waba_id, token, settings,
    )
    auth.store_whatsapp_account(
        owner_id, phone_number_id=completion.phone_number_id,
        waba_id=completion.waba_id, access_token=token,
        display_phone_number=display_number,
    )
    return {"success": True, "display_phone_number": display_number}


@router.get("/api/whatsapp/account")
async def get_whatsapp_account():
    account = auth.whatsapp_account()
    if not account:
        return {"connected": False}
    return {"connected": True, "display_phone_number": account["display_phone_number"],
            "phone_number_id": account["phone_number_id"], "waba_id": account["waba_id"]}


@router.post("/api/whatsapp/account/disconnect")
async def disconnect_whatsapp_account():
    auth.disconnect_whatsapp_account()
    return {"success": True}


@router.get("/connect/whatsapp", response_class=HTMLResponse)
async def embedded_signup_page(request: Request):
    settings = _require_settings()
    base = _script_json(_api_base(request))
    app_id = _script_json(settings["app_id"])
    config_id = _script_json(settings["config_id"])
    callback = _script_json(os.getenv(
        "IOS_APP_UNIVERSAL_LINK",
        "https://ehospitalbackend.com/voice/whatsapp/callback",
    ).strip())
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Connect WhatsApp Business</title>
<style>body{{font:16px -apple-system,BlinkMacSystemFont,sans-serif;max-width:38rem;margin:12vh auto;padding:1.5rem;color:#17221f}}button{{background:#1877f2;border:0;border-radius:6px;color:white;font-size:1rem;font-weight:600;padding:14px 20px}}#status{{margin-top:1rem;white-space:pre-wrap}}</style></head>
<body><h1>Connect your WhatsApp Business number</h1>
<p>Continue with Meta to connect the WhatsApp Business account you manage. Your access token is sent directly to the Voice Notes server and is not shown in this page.</p>
<button id="start" type="button">Continue with Meta</button><p id="status" role="status"></p>
<script>
const apiBase={base}, appId={app_id}, configId={config_id}, appLink={callback};
const statusNode=document.getElementById('status');
let signupState=new URLSearchParams(location.hash.slice(1)).get('state');
let signupInfo=null, authCode=null, submitted=false;
const allowedOrigins=new Set(['https://www.facebook.com','https://business.facebook.com']);
const show=(text)=>{{statusNode.textContent=text;}};
async function finishSignup(){{
  if(submitted||!signupState||!signupInfo||!authCode)return;
  if(!['FINISH','FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING'].includes(signupInfo.event)){{show('Signup was not completed. Return to the app and try again.');return;}}
  submitted=true; show('Verifying your WhatsApp account with Meta…');
  try{{
    const response=await fetch(apiBase+'/api/whatsapp/signup/complete',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{state:signupState,code:authCode,phone_number_id:signupInfo.data.phone_number_id,waba_id:signupInfo.data.waba_id}})}});
    const result=await response.json();
    if(!response.ok)throw new Error(result.error||'WhatsApp signup failed.');
    show('WhatsApp Business is connected. Returning to Voice Notes…');
    const destination=new URL(appLink); destination.searchParams.set('signup','complete'); location.href=destination.toString();
  }}catch(error){{submitted=false;show(error.message||'Could not finish signup. Return to the app and try again.');}}
}}
window.addEventListener('message',(event)=>{{
  if(!allowedOrigins.has(event.origin))return;
  let message=event.data;
  if(typeof message==='string'){{try{{message=JSON.parse(message);}}catch{{return;}}}}
  if(!message||message.type!=='WA_EMBEDDED_SIGNUP'||typeof message.data!=='object')return;
  signupInfo=message; finishSignup();
}});
function fbLoginCallback(response){{
  const code=response&&response.authResponse&&response.authResponse.code;
  if(!code){{show('Meta signup was cancelled or did not return a code. Return to the app to try again.');return;}}
  authCode=code; finishSignup();
}}
function launchSignup(){{
  if(!signupState){{show('This signup session is missing or expired. Return to the app and start again.');return;}}
  if(!window.FB){{show('Meta signup is not available. Check your internet connection and try again.');return;}}
  FB.login(fbLoginCallback,{{config_id:configId,response_type:'code',override_default_response_type:true,extras:{{setup:{{}}}}}});
}}
document.getElementById('start').addEventListener('click',launchSignup);
window.fbAsyncInit=function(){{FB.init({{appId:appId,autoLogAppEvents:true,xfbml:false,version:{_script_json(settings['graph_version'])}}});}};
</script><script async defer crossorigin="anonymous" src="https://connect.facebook.net/en_US/sdk.js"></script>
</body></html>"""
    response = HTMLResponse(page, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline' https://connect.facebook.net; connect-src 'self' https://connect.facebook.net https://www.facebook.com https://graph.facebook.com; frame-src https://www.facebook.com https://web.facebook.com https://business.facebook.com; style-src 'self' 'unsafe-inline'; base-uri 'none'; form-action 'none';",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    })
    return response


@router.get("/.well-known/apple-app-site-association")
async def apple_app_site_association():
    team_id = os.getenv("IOS_APP_TEAM_ID", "").strip()
    if not team_id or not re.fullmatch(r"[A-Z0-9]{5,20}", team_id):
        raise HTTPException(503, "Configure IOS_APP_TEAM_ID to enable Universal Links.")
    return JSONResponse({
        "applinks": {
            "apps": [],
            "details": [{
                "appID": f"{team_id}.com.christine.voiceNotes",
                "paths": ["/voice/whatsapp/callback"],
            }],
        },
    }, headers={"Cache-Control": "public, max-age=300"})


@router.get("/whatsapp/callback", response_class=HTMLResponse)
@router.get("/voice/whatsapp/callback", response_class=HTMLResponse)
async def universal_link_fallback():
    return HTMLResponse(
        "<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>WhatsApp connected</title><p>WhatsApp signup is complete. You can return to Voice Notes.</p></html>",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
