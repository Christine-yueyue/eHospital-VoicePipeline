# Voice Notes v3 — iOS + Meta WhatsApp Cloud API

v3 is a separate copy of the v2 Flutter + FastAPI app. It keeps file upload, English/French translation, and live microphone modes, and adds a generated iOS/Xcode project, a protected server connection screen, a WhatsApp voice-message inbox, Meta webhook signature verification, WABA/phone-number filtering, authenticated media checks, a durable SQLite queue, retries, crash recovery, 24-hour retention, and delete actions.

The app never contains OpenAI or Meta credentials. Doctors sign in with a phone number and a short-lived OTP session; the backend derives each doctor's owner ID from that session. `APP_ACCESS_TOKEN` remains only as an optional legacy credential for data assigned to the `legacy` owner.

v3.3 adds a global WhatsApp assistant from a floating chat button in the lower right on existing screens. The assistant can find/create contacts, prepare and send a confirmed follow-up invitation, and show incoming replies in the conversation. Outbound sending requires a Meta-approved `WHATSAPP_FOLLOWUP_TEMPLATE_NAME` with English and French variants configured in the WABA. The app will not send until a contact's permission is recorded and the operator confirms the invitation.

For a complete, copyable setup on a fresh machine—including the local app, Meta account, WABA subscription, and public webhook—follow the [local and Meta setup guide](docs/LOCAL_META_SETUP.md). The steps below are a shorter reference for an existing checkout.

## Requirements

- Python 3.11 or newer. The backend uses `asyncio.timeout`, which is available from Python 3.11.
- Flutter with Dart 3.10 or newer, as declared in `frontend/pubspec.yaml`.
- FFmpeg on `PATH` for the OGG/Opus conversion path. On macOS, the backend error message recommends `brew install ffmpeg`; on other systems, install FFmpeg using the platform's package manager and verify with `ffmpeg -version`.
- An OpenAI Platform API key for transcription and translation.
- A Meta app and WhatsApp Cloud API test number to use the WhatsApp inbox.

## Quick start from a fresh clone

Clone this repository and, while the webhook work is on its own unmerged branch, select that branch:

```bash
git clone https://github.com/Christine-yueyue/eHospital-VoicePipeline.git voice-text-project
cd voice-text-project
git switch --track origin/feature/webhook-debugging
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python ../scripts/init_env.py
```

Edit the private `backend/.env` locally and set an active `OPENAI_API_KEY`. The init script generates the session-signing secret, WhatsApp token-encryption key, legacy app token, and webhook verify token; it does not overwrite an existing `.env`. Configure `DOCTOR_ALLOWED_PHONES` and the approved WhatsApp OTP template before enabling sign-in. For per-doctor WhatsApp numbers, configure Meta Embedded Signup and the iOS Universal Link settings described in the [local and Meta setup guide](docs/LOCAL_META_SETUP.md#doctor-login-and-per-doctor-whatsapp). Do not commit `.env`, paste credentials into issues or chat, or put backend secrets in Flutter `--dart-define` arguments.

Start the backend from `backend/`:

```bash
python -m uvicorn app:app --host 127.0.0.1 --port 8003 --no-access-log
```

In a second terminal, start the web frontend from `frontend/`:

```bash
flutter pub get
flutter run -d web-server --web-hostname 127.0.0.1 --web-port 5174
```

Open `http://127.0.0.1:5174`. Sign in with an allowlisted phone number; OTP delivery uses the configured Meta WhatsApp sender. For the deployed backend, the app defaults to `https://ehospitalbackend.com/voice`; the `/voice` path is supported and preserved for API and WebSocket requests. Check `http://127.0.0.1:8003/health` if the local app cannot connect. Upload and live microphone features need the OpenAI key; per-doctor WhatsApp linking additionally needs approved Meta Embedded Signup access and public HTTPS Universal Link configuration. Stop each program with Ctrl+C in its terminal.

## Local backend setup

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python ../scripts/init_env.py
```

The helper creates `backend/.env` with mode `0600` and generates separate values for `APP_SESSION_SECRET`, `WHATSAPP_TOKEN_ENCRYPTION_KEY`, the legacy-only `APP_ACCESS_TOKEN`, and `WHATSAPP_VERIFY_TOKEN` without printing them. Then edit `backend/.env` locally: set `OPENAI_API_KEY`, `DOCTOR_ALLOWED_PHONES`, and the Meta values listed below. The helper exits without changing an existing `.env`.

To start from the example file instead, use `cp .env.example .env` and fill the required values locally. Generate separate random values for `APP_SESSION_SECRET` (at least 32 characters) and the 32-byte URL-safe base64 `WHATSAPP_TOKEN_ENCRYPTION_KEY`; never reuse a provider token for these settings. `APP_ACCESS_TOKEN` is not used for doctor sign-in. Do not commit `.env` or paste its values into the app or chat.

`OPENAI_API_KEY` is a separate OpenAI Platform API key. `APP_SESSION_SECRET` signs doctor sessions, `WHATSAPP_TOKEN_ENCRYPTION_KEY` encrypts each doctor's Meta token at rest, and `WHATSAPP_ACCESS_TOKEN` is the clinic sender used for OTP/legacy flows; none can transcribe or translate audio.

If this checkout sits beside the older project and its `.env` is one directory above the checkout, the helper can copy only the existing OpenAI key and model settings:

```bash
python ../scripts/init_env.py --reuse-v2-openai
```

Start the backend on port 8003:

```bash
uvicorn app:app --reload --host 127.0.0.1 --port 8003 --no-access-log
```

`uvicorn` loads `backend/.env` when it starts. If a value is already exported in the shell, `python-dotenv` does not override it; clear stale exported values before starting the backend. For example, run `unset APP_ACCESS_TOKEN` if that variable is set in the shell. Restart FastAPI after changing `.env` so it loads the new settings.

If live translation or file transcription reports that OpenAI rejected the key, replace `OPENAI_API_KEY` with an active key from the OpenAI Platform and restart FastAPI. A WhatsApp Cloud API token cannot be used for these two features.

Live microphone mode uses two server-side Realtime sessions: the translation session and a companion transcription session for the original-language captions. The defaults are `REALTIME_TRANSCRIPTION_SESSION_MODEL=gpt-realtime` and `REALTIME_TRANSCRIPTION_MODEL=gpt-live-transcribe`; override them in `.env` only if your OpenAI project uses different model access.

When the target is English and the speaker is already speaking English, the app mirrors the original transcript into the English translation panel because the translation endpoint can correctly omit a no-op translation event.

The backend keeps its WhatsApp worker queue in `backend/data/inbox.sqlite3`. Persisted voice feedback uses `backend/data/voice_feedback.db`; uploaded and WhatsApp audio is stored under `backend/data/audio/`. Completed Live Translate sessions save their original-language transcript and translation, but not the live audio. The SQLite schemas and audio directory are created automatically as the app uses them; there is no separate migration command. These paths are relative to the backend project, and `backend/data/` is excluded from Git. Data stays on the machine running FastAPI; it is not automatically synced to the iPhone. The `voice_feedback` table does not use or modify the legacy `patient_feedback` table or collection.

The page has one **Save to Database** switch shared by WhatsApp, Upload, and Speak Live. When enabled, uploads and WhatsApp messages save their original audio plus transcript; completed live sessions save their transcript and translation. Each row records its `source`. When disabled, transcription and the temporary WhatsApp inbox still work, but new items are not written to `voice_feedback`. The setting is stored in the same local database and defaults to enabled on first initialization. Upload uses **Upload & transcribe** and a generated server-side filename. A transcription failure retains saved audio and marks its row `failed`.

The Meta webhook continues to verify the GET challenge and validate `X-Hub-Signature-256` before accepting a POST. Configure Meta's callback URL as `https://<backend-host>/webhooks/whatsapp`, subscribe the app to the WhatsApp Business Account and its `messages` webhook field, and put the same verify token and app secret in the backend configuration. With saving enabled, the worker acknowledges after queueing, downloads media from trusted Meta hosts, copies original bytes to `backend/data/audio/`, creates a pending `voice_feedback` row, and transcribes it. `source_message_id` is unique when present, so webhook retries reuse the same record. Queue/result retention does not automatically delete rows or audio from `voice_feedback`.

The frontend language menu switches the current pages between English, French, and Arabic; Arabic uses right-to-left layout. Shared page copy is in `frontend/lib/app_strings.dart` so translations can be extended for additional pages.

To initialize local storage, install the normal backend requirements and run FastAPI as described above. The database and audio directory are created automatically on the first upload or WhatsApp audio message. Tests use temporary database/audio locations and mocked external providers. FFmpeg is still needed for the existing OGG/Opus transcription path.

## Run the Flutter app

```bash
cd frontend
export PATH="/path/to/flutter/bin:$PATH"
flutter pub get
flutter run -d chrome --web-port 5174
```

If Chrome is not available as a Flutter device, use `flutter run -d web-server --web-port 5174 --web-hostname 127.0.0.1` and open `http://127.0.0.1:5174` in a browser. In **Connection settings**, the default server address is `https://ehospitalbackend.com/voice`; use `http://127.0.0.1:8003` and the local `APP_ACCESS_TOKEN` from `backend/.env` for local development. The token is held in memory for this prototype and cleared when you disconnect or close the app. Release builds require an HTTPS backend.

On a physical iPhone during a debug run, start the backend with `--host 0.0.0.0` on a trusted private LAN and use the Mac's private LAN address in the app, for example `http://192.168.1.20:8003`. Keep the phone and Mac on the same Wi-Fi network and allow incoming connections to Python when macOS asks. `127.0.0.1` on a physical iPhone means the iPhone itself, not the Mac.

The iOS project includes microphone and local-network permission strings. To run on a simulator or iPhone, install the full Xcode app, select it with `xcode-select`, then run:

```bash
export PATH="/path/to/flutter/bin:$PATH"
flutter doctor
flutter run -d ios
```

For a physical device, choose an Apple signing team in Xcode. A production deployment also needs an HTTPS backend whose certificate is trusted by iOS. Flutter's official guide covers Xcode signing, TestFlight, and `flutter build ipa`: [Flutter iOS deployment guide](https://docs.flutter.dev/deployment/ios).

## Configure Meta WhatsApp Cloud API

Set these values in `backend/.env`:

```text
OPENAI_API_KEY
APP_SESSION_SECRET
DOCTOR_ALLOWED_PHONES
WHATSAPP_TOKEN_ENCRYPTION_KEY
WHATSAPP_ACCESS_TOKEN
WHATSAPP_PHONE_NUMBER_ID
WHATSAPP_WABA_ID
WHATSAPP_APP_SECRET
WHATSAPP_VERIFY_TOKEN
WHATSAPP_GRAPH_VERSION
WHATSAPP_OTP_TEMPLATE_NAME
WHATSAPP_OTP_TEMPLATE_LANGUAGE
WHATSAPP_APP_ID
WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID
WHATSAPP_TARGET_LANGUAGE
WHATSAPP_FOLLOWUP_TEMPLATE_NAME
WHATSAPP_ALLOWED_SENDERS
ASSISTANT_MODEL
```

`WHATSAPP_GRAPH_VERSION` must use the version shown in Meta API Setup (for example, the `vNN.N` format). `WHATSAPP_TARGET_LANGUAGE` defaults to `fr`. Set `WHATSAPP_ALLOWED_SENDERS` to the personal/test sender number as country code plus digits, without `+`, spaces, or hyphens. This allowlist is optional in code, but leaving it empty accepts any sender whose message arrives for the configured WABA and phone number. Keep `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_APP_SECRET`, and `WHATSAPP_VERIFY_TOKEN` private. The verify token in Meta must exactly match the value in `backend/.env`.

Doctor login requires an approved WhatsApp Authentication template and allowlisted E.164 phone numbers. After login, **Connect My WhatsApp Business** uses Meta Embedded Signup to connect each doctor's own number. The Meta token stays on the backend, encrypted with `WHATSAPP_TOKEN_ENCRYPTION_KEY`; the iOS Universal Link additionally requires the Apple Team ID, domain association file, and Meta Tech Provider permissions. See [the setup guide](docs/LOCAL_META_SETUP.md#doctor-login-and-per-doctor-whatsapp). Old shared clinic records stay under the `legacy` owner.

The v3.3 assistant also requires `ASSISTANT_MODEL` (defaults to `gpt-4.1-mini`) and an approved WhatsApp template in `WHATSAPP_FOLLOWUP_TEMPLATE_NAME`. The sending phone, WABA ID, and approved template must all belong to the same Meta account. The assistant checks the exact language and approved template, supports a static text body or a single `{{1}}` contact-name parameter, and previews the approved text before asking for confirmation. The contact's permission and optional sender allowlist must also permit sending.

### Schedule an approved WhatsApp template (backend MVP)

The authenticated backend provides `GET /api/whatsapp/schedules/templates?language=en`, `POST /api/whatsapp/schedules`, and `GET /api/whatsapp/schedules`. Scheduling runs in the FastAPI process and stores recipient rows and shared schedule IDs in the existing `voice_feedback.db`. Scheduling requires existing contacts with recorded permission. Meta's actual approved template and language must be used; the backend verifies approval and required body parameters before storing a schedule. The Postman collection and request steps are in [docs/postman-scheduled-messages.md](docs/postman-scheduled-messages.md).

Third-party server integrations can use the separate read-only voice-feedback API with `THIRD_PARTY_API_TOKEN`. It supports paginated record reads and saved-audio downloads; see [docs/THIRD_PARTY_API.md](docs/THIRD_PARTY_API.md) for AWS secret configuration, authentication, endpoints, and examples. It does not grant write or delete access.

Import [docs/postman-third-party-api.collection.json](docs/postman-third-party-api.collection.json) into Postman for read, filter, pagination, audio, and authentication-boundary requests. Setup and run-order guidance is in [docs/postman-third-party-api.md](docs/postman-third-party-api.md).

Keep FastAPI running for the local MVP. Pending schedules survive restarts. A row interrupted during a send is changed to `unknown` for manual checking and is never blindly resent. `submitted` means Meta accepted the request, not that a message was delivered. This scheduler assumes one FastAPI process; production with multiple instances needs a dedicated scheduler worker or equivalent coordination.

Expose the webhook through a public HTTPS endpoint and set Meta's callback URL to `https://<public-host>/webhooks/whatsapp`. This repository does not include a tunnel or reverse-proxy configuration. Forward the webhook to `http://127.0.0.1:8003/webhooks/whatsapp`. A Cloudflare Quick Tunnel forwards the whole local backend and is intended here only for development; restrict public routes when setting up a lasting deployment. Subscribe the WhatsApp Business Account to the `messages` webhook field. Meta calls `GET /webhooks/whatsapp` with `hub.mode`, `hub.verify_token`, and `hub.challenge`; the backend validates the token and returns the challenge. Incoming `POST` events must carry a valid `X-Hub-Signature-256`, checked with the app secret before any payload is parsed or queued.

Callback verification, the `messages` field subscription, and subscribing the app to the correct WABA are separate checks. This backend does not create or inspect Meta subscriptions. In Meta Developers, verify the `messages` subscription for the `whatsapp_business_account` object. With an appropriately authorized token in Meta's Graph API Explorer, inspect `GET /<WABA_ID>/subscribed_apps` and confirm it lists the intended app; inspect `GET /<WABA_ID>/phone_numbers` to confirm the configured phone-number ID belongs to that WABA. Check any callback override on the WABA subscription as well as the app's callback URL.

Check the app's Development/Live or publication status and the test-number restrictions shown in your current Meta dashboard, including authorized test recipients and any required app roles or permissions. Local configuration cannot establish whether Meta permits delivery for this app/sender; do not infer a universal publication requirement from a missing terminal log. A successful test-template send tests outbound sending; a successful dashboard test or GET callback verification does not prove real inbound message delivery.

The handler accepts audio messages after checking the WABA ID, `metadata.phone_number_id`, message type, sender allowlist, and message age. It queues the media ID and acknowledges quickly. Signed text replies and Meta delivery/read receipts are also linked to known contacts in the assistant. `queued: 0` can mean there was no audio, an audio event did not match the filters, or it was already queued. A worker retrieves the media URL with the bearer token, downloads only trusted HTTPS Meta media hosts, verifies the advertised hash, transcribes the temporary file, and translates it. Meta's collection documents the media-ID to URL lookup, short-lived URL, bearer token, and supported audio types: [Meta Cloud API media reference](https://www.postman.com/meta/whatsapp-business-platform/request/fpj02x0/retrieve-media-url) and [media collection](https://www.postman.com/meta/whatsapp-business-platform/folder/13382743-ecb27be5-4d27-4763-bbee-6a8002c04bf3).

For a privacy-safe local run, keep Uvicorn access logging disabled: Meta's GET verification request includes the verify token in its query string. At Uvicorn's default INFO level, the dedicated `uvicorn.error.whatsapp` logger records POST arrival, signature verification, HTTP response status, matching-audio/queued counts, and worker processing stages. It does not record request URLs, bodies, headers, message content, sender numbers, media IDs, or credentials. After updating the code, manually restart the backend to load these diagnostics if auto-reload is disabled.

Saved upload and Speak Live records include sanitized `client_platform` and app-version metadata (`ios`, `android`, `macos`, or `web`). On mobile, they may also include the OS version, device model, and a simulator flag. The backend does not collect device identifiers, phone numbers, or serial numbers. Existing databases add these nullable columns automatically on startup.

For a bounded delivery test, use the dashboard's `messages` test once, then send one fresh voice note from an allowed test sender to the exact test number in API Setup. `POST reached` proves arrival; `status=403 signature=failed` points to the signing app secret; `status=503 signature=not_checked` points to incomplete backend settings. `status=200 signature=passed` with zero matching audio means the event was received but did not pass the audio/WABA/phone/sender/age filters (text and status events are acknowledged without being queued). Matching audio with zero newly queued can be a duplicate. `processing started` confirms the worker claimed a queued message. If no POST arrival appears after confirming the new logs are active, inspect Meta's subscriptions and delivery errors and confirm that its callback uses the current tunnel hostname.

## Troubleshooting

- `401` from `/api/` means the app access token in Connection settings does not match the backend's `APP_ACCESS_TOKEN`.
- `503` from `/api/` or an incomplete WhatsApp status means a required backend setting is missing or invalid. Restart FastAPI after editing `.env`.
- `403` during GET webhook verification means Meta's verify token does not match `WHATSAPP_VERIFY_TOKEN`. A `403` on POST means the request signature does not match `WHATSAPP_APP_SECRET`.
- A successful webhook response with `queued: 0` does not prove that an audio job was queued. Check the WABA ID, phone number ID, `messages` field, audio message type, sender allowlist, and whether Meta is redelivering a duplicate.
- If Meta's dashboard shows a delivery but the local queue stays empty, confirm the app-to-WABA and `messages` subscriptions, the current public callback, and the WABA/phone/sender filters. Check any development-mode or test-number restrictions shown by Meta for your account.
- If media download fails, check that `WHATSAPP_ACCESS_TOKEN` is active and has access to the configured WhatsApp number. If transcription fails, check the separate `OPENAI_API_KEY` and the selected model access.
- Meta media lookup returning `401` or Graph error code `190` means `WHATSAPP_ACCESS_TOKEN` was rejected (for example, expired or invalid). Generate an active access token for the intended app and WhatsApp account in Meta, update only `WHATSAPP_ACCESS_TOKEN` in `backend/.env`, restart FastAPI, then tap **Retry** on the failed inbox item. This is separate from the app's login token and webhook App Secret. Authentication/permission failures stop automatic retries and show a specific message; transient provider errors still use the bounded retry queue.
- If OGG/Opus processing reports that FFmpeg is missing, install FFmpeg and confirm `ffmpeg -version` works in the backend shell.

## Verification

```bash
cd backend
.venv/bin/python -m pytest -q

cd ../frontend
export PATH="/path/to/flutter/bin:$PATH"
flutter analyze
flutter test
flutter build web --release
```

The v3 backend suite covers app behavior, webhook verification, signature checks, queue deduplication, WABA filtering, retries, stale leases, retention, media integrity, local audio persistence, transcription outcomes, and app authentication.

## Security design and regression checks

See the [security design](docs/SECURITY_DESIGN.md) for the threat model, implemented controls, verification status, and production requirements. The backend now bounds authenticated request bodies before multipart/JSON parsing, limits HTTP concurrency and body-read time, and restricts database and new audio file permissions. Additional adversarial tests cover API admission, WebSocket authentication, prompt injection, consent, outbound send guards, and media SSRF.

Contacts created through the AI assistant start with permission **unknown**. Use **Record permission** to review the contact, choose a permission status, and supply its source when granting it. Permission changes are saved through a separate authenticated action. Then create a fresh follow-up, review the verified template, and select **Confirm and send**. Model output and chat history cannot authorize permission changes.

Tests disable private dotenv loading and use temporary storage and mocked external services. The security CI definition runs backend regressions and dependency auditing when pushed; its results still need to be checked. The shared app token remains a single-owner prototype credential. Persisted audio/feedback and follow-up records do not inherit the inbox's 24-hour retention policy. Multi-user authorization, complete deletion/retention, encryption, and deployment limits remain required before production use with sensitive data.

The native iOS Simulator build has been verified with the `test` simulator. A signed device build, TestFlight upload, and App Store release still require selecting an Apple Developer Team and completing signing in Xcode.
