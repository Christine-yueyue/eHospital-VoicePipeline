"""Relay Flutter PCM audio to a dedicated OpenAI translation session."""

import asyncio
import base64
import json
import os
import ssl
from contextlib import suppress
from urllib.parse import urlencode

import certifi
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from services import api_key, check_source_language, check_target
from auth import authenticate_socket, reset_current_owner, set_current_owner
import voice_feedback

live_router = APIRouter()
MAX_SESSION_SECONDS = 600
DEFAULT_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174,http://localhost:8000,http://127.0.0.1:8000,http://localhost:8003,http://127.0.0.1:8003"


def upstream_error(event: dict) -> HTTPException:
    code = event.get("error", {}).get("code", "")
    if code in {"insufficient_quota", "rate_limit_exceeded"}:
        return HTTPException(429, "Live translation reached an API usage limit. Check billing or retry later.")
    if code in {"invalid_api_key", "authentication_error"}:
        return HTTPException(503, "OpenAI rejected OPENAI_API_KEY. Replace it in backend/.env and restart FastAPI.")
    if code in {"model_not_found", "permission_denied"}:
        return HTTPException(503, "The OpenAI live translation model is unavailable for this project. Check model access and permissions.")
    return HTTPException(502, "Live translation is unavailable. Check API key access, target language and REALTIME_TRANSLATION_MODEL on the backend.")


def closed_error(exc: ConnectionClosed) -> str:
    """Turn provider close reasons into an actionable, safe client message."""
    received = getattr(exc, "rcvd", None)
    reason = getattr(received, "reason", "") or ""
    details = f"{reason} {received or ''} {exc}"
    if "invalid_api_key" in details or "authentication" in details:
        return "OpenAI rejected OPENAI_API_KEY. Replace it in backend/.env and restart FastAPI."
    if "permission" in details or "model_not_found" in details:
        return "The OpenAI live translation model is unavailable for this project. Check model access and permissions."
    return "Could not connect to live translation. Check the backend connection, API billing and model access."


def client_metadata(value: str | None) -> str | None:
    value = (value or '').strip()
    return value[:100] or None


async def _wait_for_session_update(upstream) -> None:
    """Wait until a newly opened provider session accepts its configuration."""
    async with asyncio.timeout(15):
        while True:
            event = json.loads(await upstream.recv())
            if event.get("type") == "error":
                raise upstream_error(event)
            if event.get("type") == "session.updated":
                return


async def relay(websocket: WebSocket, translation_upstream, transcription_upstream,
                target_language: str | None = None, client_platform: str | None = None,
                client_os_version: str | None = None,
                client_app_version: str | None = None,
                client_device_model: str | None = None,
                client_is_simulator: bool | None = None) -> None:
    """Relay one microphone stream to translation and source-transcription sessions."""
    stop_requested = asyncio.Event()
    final_transcript = ''
    translated_text = ''

    def audio_event(chunk: bytes) -> str:
        return json.dumps({
            "type": "session.input_audio_buffer.append",
            "audio": base64.b64encode(chunk).decode("ascii"),
        })

    def transcription_audio_event(chunk: bytes) -> str:
        return json.dumps({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(chunk).decode("ascii"),
        })

    async def from_microphone():
        total = 0
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            chunk = message.get("bytes")
            if chunk is not None:
                if not chunk or len(chunk) > 48_000 or len(chunk) % 2:
                    raise HTTPException(400, "Invalid audio frame. Expected mono 24 kHz PCM16.")
                total += len(chunk)
                if total > MAX_SESSION_SECONDS * 48_000:
                    raise HTTPException(400, "The 10-minute demo limit was reached. Start a new session.")
                if translation_upstream is not None:
                    await translation_upstream.send(audio_event(chunk))
                await transcription_upstream.send(transcription_audio_event(chunk))
            elif message.get("text"):
                if len(message['text'].encode('utf-8')) > 256:
                    raise HTTPException(400, "Live audio control message is too large.")
                try:
                    control = json.loads(message["text"])
                except (ValueError, TypeError):
                    raise HTTPException(400, "Invalid live audio control message.") from None
                if control != {"type": "stop"}:
                    raise HTTPException(400, "Unsupported live audio message.")
                stop_requested.set()
                if translation_upstream is not None:
                    await translation_upstream.send(json.dumps({"type": "session.close"}))
                await transcription_upstream.send(json.dumps({"type": "input_audio_buffer.commit"}))
                return
            else:
                raise HTTPException(400, "Unsupported live audio message.")

    async def from_provider():
        nonlocal translated_text
        async for raw in translation_upstream:
            event = json.loads(raw)
            kind = event.get("type")
            if kind == "error":
                raise upstream_error(event)
            if kind in {"session.input_transcript.delta", "session.output_transcript.delta"}:
                if kind == 'session.output_transcript.delta':
                    translated_text += event.get('delta', '')
                await websocket.send_json({
                    "type": "source.delta" if kind == "session.input_transcript.delta" else "translation.delta",
                    "delta": event.get("delta", ""),
                })
            elif kind == "session.closed":
                if not stop_requested.is_set():
                    raise HTTPException(502, "The translation session closed before Stop. Please start again.")
                return
            # This text-caption demo does not play the provider's translated audio.
        raise HTTPException(502, "The live service disconnected before finishing. Please start again.")

    async def from_transcriber():
        nonlocal final_transcript
        async for raw in transcription_upstream:
            event = json.loads(raw)
            kind = event.get("type")
            if kind == "error":
                raise upstream_error(event)
            if kind == "conversation.item.input_audio_transcription.delta":
                await websocket.send_json({
                    "type": "source.delta",
                    "delta": event.get("delta", ""),
                })
            elif kind == "conversation.item.input_audio_transcription.completed":
                # A final event can correct earlier partial words. The Flutter
                # controller replaces its incremental value with this complete
                # transcript when it arrives.
                transcript = event.get("transcript", "")
                if transcript:
                    final_transcript = transcript
                    await websocket.send_json({
                        "type": "source.final",
                        "transcript": transcript,
                    })
                return
        raise HTTPException(502, "The source transcription disconnected before finishing. Please start again.")

    send_task = asyncio.create_task(from_microphone())
    translation_task = asyncio.create_task(from_provider()) if translation_upstream is not None else None
    transcription_task = asyncio.create_task(from_transcriber())
    tasks = {send_task, transcription_task}
    if translation_task is not None:
        tasks.add(translation_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if send_task in done:
            await send_task
            completion_tasks = [transcription_task]
            if translation_task is not None:
                completion_tasks.append(translation_task)
            await asyncio.wait_for(
                asyncio.gather(*completion_tasks),
                timeout=30,
            )
            if final_transcript.strip():
                voice_feedback.save_live_feedback(
                    final_transcript.strip(),
                    translated_text.strip() or (
                        final_transcript.strip() if target_language == 'en' else ''
                    ),
                    target_language,
                    client_platform, client_os_version, client_app_version,
                    client_device_model, client_is_simulator,
                )
            await websocket.send_json({"type": "done"})
        else:
            # Surface provider errors immediately instead of waiting for the
            # microphone to be stopped by the user.
            for task in done:
                await task
            await send_task
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@live_router.websocket("/api/live")
async def live(websocket: WebSocket):
    # CORS middleware does not protect WebSockets. Check browser origins here.
    origins = {v.strip() for v in os.getenv("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")}
    origin = websocket.headers.get("origin")
    if origin and origin not in origins:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    if not await authenticate_socket(websocket):
        return
    owner_context = set_current_owner(websocket.state.owner_id)
    try:
        source_language = websocket.query_params.get("source_language", "") or None
        if source_language:
            check_source_language(source_language)
        target = websocket.query_params.get("target_language", "") or None
        if target:
            check_target(target)
        client_platform = client_metadata(websocket.query_params.get("client_platform"))
        client_os_version = client_metadata(websocket.query_params.get("client_os_version"))
        client_app_version = client_metadata(websocket.query_params.get("client_app_version"))
        client_device_model = client_metadata(websocket.query_params.get("client_device_model"))
        simulator_value = websocket.query_params.get("client_is_simulator", "")
        if simulator_value not in {"", "true", "false"}:
            raise HTTPException(400, "Invalid simulator metadata.")
        client_is_simulator = simulator_value == "true" if simulator_value else None
        key = api_key()
        translation_context = None
        if target:
            query = urlencode({"model": os.getenv("REALTIME_TRANSLATION_MODEL", "gpt-realtime-translate")})
            translation_context = connect(
                f"wss://api.openai.com/v1/realtime/translations?{query}",
                additional_headers={"Authorization": f"Bearer {key}"},
                ssl=ssl.create_default_context(cafile=certifi.where()),
                open_timeout=15, close_timeout=5, max_size=2**22,
            )
        async with asyncio.timeout(MAX_SESSION_SECONDS):
            if translation_context is None:
                await _run_transcription_session(
                    websocket, key, target, source_language, client_platform, client_os_version,
                    client_app_version, client_device_model, client_is_simulator,
                )
            else:
                async with translation_context as upstream:
                    await upstream.send(json.dumps({
                        "type": "session.update", "session": {"audio": {"output": {"language": target}}},
                    }))
                    await _wait_for_session_update(upstream)
                    await _run_transcription_with_translation(
                        websocket, upstream, key, target, source_language, client_platform,
                        client_os_version, client_app_version, client_device_model,
                        client_is_simulator,
                    )
    except WebSocketDisconnect:
        pass
    except HTTPException as exc:
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": str(exc.detail)})
    except TimeoutError:
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": "Live session timed out. Your displayed text is kept; start a new session."})
    except ssl.SSLCertVerificationError:
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": "The backend could not verify the API server certificate. Update certifi in the Python environment; check any network proxy certificate setup."})
    except ConnectionClosed as exc:
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": closed_error(exc)})
    except (InvalidStatus, OSError):
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": "Could not connect to live translation. Check the backend connection, API billing and model access."})
    except Exception:
        with suppress(Exception):
            await websocket.send_json({"type": "error", "message": "Live translation failed. Please start a new session."})
    finally:
        with suppress(Exception):
            await websocket.close()
        reset_current_owner(owner_context)


async def _run_transcription_with_translation(websocket, upstream, key, target,
                                              source_language,
                                              client_platform, client_os_version,
                                              client_app_version, client_device_model,
                                              client_is_simulator):
    transcription_query = urlencode({
        "model": os.getenv("REALTIME_TRANSCRIPTION_SESSION_MODEL", "gpt-realtime"),
    })
    async with connect(
        f"wss://api.openai.com/v1/realtime?{transcription_query}",
        additional_headers={"Authorization": f"Bearer {key}"},
        ssl=ssl.create_default_context(cafile=certifi.where()),
        open_timeout=15, close_timeout=5, max_size=2**22,
    ) as transcription_upstream:
        await _configure_transcription(transcription_upstream, source_language)
        await websocket.send_json({"type": "ready", "sample_rate": 24000})
        await relay(websocket, upstream, transcription_upstream, target,
                    client_platform, client_os_version, client_app_version,
                    client_device_model, client_is_simulator)


async def _run_transcription_session(websocket, key, target, source_language, client_platform,
                                     client_os_version, client_app_version,
                                     client_device_model, client_is_simulator):
    transcription_query = urlencode({
        "model": os.getenv("REALTIME_TRANSCRIPTION_SESSION_MODEL", "gpt-realtime"),
    })
    async with connect(
        f"wss://api.openai.com/v1/realtime?{transcription_query}",
        additional_headers={"Authorization": f"Bearer {key}"},
        ssl=ssl.create_default_context(cafile=certifi.where()),
        open_timeout=15, close_timeout=5, max_size=2**22,
    ) as transcription_upstream:
        await _configure_transcription(transcription_upstream, source_language)
        await websocket.send_json({"type": "ready", "sample_rate": 24000})
        await relay(websocket, None, transcription_upstream, target,
                    client_platform, client_os_version, client_app_version,
                    client_device_model, client_is_simulator)


async def _configure_transcription(transcription_upstream, source_language):
    await transcription_upstream.send(json.dumps({
        "type": "session.update",
        "session": {
            "type": "realtime",
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {
                        "model": os.getenv("REALTIME_TRANSCRIPTION_MODEL", "gpt-live-transcribe"),
                        "languages": [source_language] if source_language else ["en", "fr"],
                        "delay": "low",
                    },
                    "turn_detection": None,
                },
            },
        },
    }))
    await _wait_for_session_update(transcription_upstream)
