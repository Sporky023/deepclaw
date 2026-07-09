"""
Simplified server using Deepgram Voice Agent API with OpenClaw as custom LLM.

Deepgram handles: Flux STT, Aura-2 TTS, turn-taking, barge-in
OpenClaw handles: LLM responses via /v1/chat/completions
This server: bridges Twilio <-> Deepgram Voice Agent API AND proxies LLM requests to OpenClaw
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import Optional
from urllib.parse import unquote_plus

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException, status
from fastapi.responses import Response, StreamingResponse
import websockets
import httpx

# Optional: Ed25519 for Telnyx signature validation
try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.exceptions import InvalidSignature
    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Configuration
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY", "")
OPENCLAW_GATEWAY_URL = os.getenv("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789")
OPENCLAW_GATEWAY_TOKEN = os.getenv("OPENCLAW_GATEWAY_TOKEN", "")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

# Voice Provider Configuration
VOICE_PROVIDER = os.getenv("VOICE_PROVIDER", "twilio").lower()

# Twilio Configuration
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")

# Telnyx Configuration
TELNYX_API_KEY = os.getenv("TELNYX_API_KEY", "")
TELNYX_PUBLIC_KEY = os.getenv("TELNYX_PUBLIC_KEY", "")

# ============================================================================
# Security Configuration
# ============================================================================

# LLM proxy authentication token (Deepgram must include this)
LLM_PROXY_TOKEN = os.getenv("LLM_PROXY_TOKEN", "")
if not LLM_PROXY_TOKEN:
    LLM_PROXY_TOKEN = secrets.token_urlsafe(32)
    logger.warning(
        "LLM_PROXY_TOKEN not set in environment. Generated ephemeral token: %s",
        LLM_PROXY_TOKEN,
    )
    logger.warning(
        "Set LLM_PROXY_TOKEN in your .env file to persist this token across restarts."
    )

# Twilio signature validation (enabled by default)
TWILIO_VALIDATE = os.getenv("TWILIO_VALIDATE", "true").lower() != "false"

# Telnyx signature validation (enabled by default)
TELNYX_VALIDATE = os.getenv("TELNYX_VALIDATE", "true").lower() != "false"

# WebSocket token storage: token -> {expires_at, used}
# Tokens are single-use and expire after 5 minutes
_ws_tokens: dict[str, dict] = {}
WS_TOKEN_EXPIRY_SECONDS = 300  # 5 minutes

# Generate a random proxy secret on startup (Deepgram will send this back to us)
PROXY_SECRET = os.getenv("PROXY_SECRET", secrets.token_hex(16))

DEEPGRAM_AGENT_URL = "wss://agent.deepgram.com/v1/agent/converse"

app = FastAPI(title="deepclaw-voice-agent")

# Map Deepgram caller IP → OpenClaw session key for the active call.
_active_sessions: dict[str, str] = {}

# Store pending WebSocket tokens for Telnyx calls (call_control_id -> ws_token)
_telnyx_pending_tokens: dict[str, str] = {}


# ============================================================================
# Security Helpers
# ============================================================================

def generate_ws_token() -> str:
    """Generate a short-lived, single-use WebSocket token."""
    _cleanup_expired_tokens()
    token = secrets.token_urlsafe(32)
    _ws_tokens[token] = {
        "expires_at": time.time() + WS_TOKEN_EXPIRY_SECONDS,
        "used": False,
    }
    return token


def validate_and_consume_ws_token(token: Optional[str]) -> bool:
    """Validate and consume a WebSocket token. Returns True if valid."""
    if not token:
        return False
    token_data = _ws_tokens.get(token)
    if not token_data:
        return False
    if time.time() > token_data["expires_at"]:
        del _ws_tokens[token]
        return False
    if token_data["used"]:
        return False
    del _ws_tokens[token]
    return True


def _cleanup_expired_tokens():
    """Remove expired tokens from storage."""
    now = time.time()
    expired = [t for t, d in _ws_tokens.items() if now > d["expires_at"]]
    for t in expired:
        del _ws_tokens[t]


def validate_twilio_signature(request: Request, body: bytes) -> bool:
    """Validate Twilio request signature using HMAC-SHA1."""
    if not TWILIO_AUTH_TOKEN:
        logger.error("TWILIO_AUTH_TOKEN not set, cannot validate signature")
        return False
    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        logger.warning("Missing X-Twilio-Signature header")
        return False
    proto = request.headers.get("X-Forwarded-Proto", request.url.scheme)
    host = request.headers.get("Host", request.url.netloc)
    url = f"{proto}://{host}{request.url.path}"
    try:
        params = {}
        if body:
            for pair in body.decode("utf-8").split("&"):
                if "=" in pair:
                    key, value = pair.split("=", 1)
                    params[unquote_plus(key)] = unquote_plus(value)
    except Exception as e:
        logger.error("Failed to parse Twilio POST body: %s", e)
        return False
    data_str = url
    for key in sorted(params.keys()):
        data_str += key + params[key]
    expected_sig = base64.b64encode(
        hmac.new(TWILIO_AUTH_TOKEN.encode("utf-8"), data_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")
    if not hmac.compare_digest(expected_sig, signature):
        logger.warning("Twilio signature mismatch")
        return False
    return True


def validate_telnyx_signature(request: Request, body: bytes) -> bool:
    """Validate Telnyx webhook signature using Ed25519."""
    if not TELNYX_PUBLIC_KEY:
        logger.error("TELNYX_PUBLIC_KEY not set, cannot validate signature")
        return False
    if not HAS_CRYPTOGRAPHY:
        logger.error("cryptography library not installed for Ed25519")
        return False
    signature_b64 = request.headers.get("telnyx-signature-ed25519", "")
    timestamp = request.headers.get("telnyx-timestamp", "")
    if not signature_b64 or not timestamp:
        logger.warning("Missing telnyx-signature-ed25519 or telnyx-timestamp header")
        return False
    try:
        public_key_bytes = base64.b64decode(TELNYX_PUBLIC_KEY)
        public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
        signed_payload = f"{timestamp}|".encode("utf-8") + body
        signature = base64.b64decode(signature_b64)
        public_key.verify(signature, signed_payload)
        return True
    except InvalidSignature:
        logger.warning("Telnyx signature verification failed")
        return False
    except Exception as e:
        logger.error("Error validating Telnyx signature: %s", e)
        return False


async def prewarm_openclaw_session(session_key: str):
    """Fire a throwaway request to OpenClaw to warm the session and prompt cache."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENCLAW_GATEWAY_TOKEN}",
        "X-OpenClaw-Session-Key": session_key,
    }
    body = {
        "model": "openclaw/voice",
        "stream": True,
        "messages": [{"role": "user", "content": "warmup"}],
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            async with client.stream(
                "POST", f"{OPENCLAW_GATEWAY_URL}/v1/chat/completions", json=body, headers=headers,
            ) as response:
                async for _ in response.aiter_bytes():
                    pass
        logger.info("OpenClaw session pre-warmed: %s", session_key)
    except Exception as exc:
        logger.warning("Pre-warm failed (non-fatal): %s", exc)


def strip_markdown(text: str) -> str:
    """Strip markdown formatting for voice output."""
    text = re.sub(r'```[\s\S]*?```', '', text)
    text = re.sub(r'`([^`]+)`', r'\1', text)
    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
    text = re.sub(r'\*([^*]+)\*', r'\1', text)
    text = re.sub(r'__([^_]+)__', r'\1', text)
    text = re.sub(r'_([^_]+)_', r'\1', text)
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^\s*[-*+]\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'^\s*\d+\.\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', '', text)
    text = re.sub(r'^[-*_]{3,}\s*$', '', text, flags=re.MULTILINE)
    text = re.sub(r'^\s*>\s+', '', text, flags=re.MULTILINE)
    text = re.sub(r'[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF\U0001F1E0-\U0001F1FF\U00002702-\U000027B0\U0001F900-\U0001F9FF]+', '', text)
    text = re.sub(r'\n+', ' ', text)
    return text


# ============================================================================
# LLM Proxy - Deepgram calls this, we forward to local OpenClaw
# ============================================================================

@app.post("/v1/chat/completions")
async def proxy_chat_completions(request: Request):
    """Proxy LLM requests from Deepgram Voice Agent to local OpenClaw.
    Requires Authorization header with Bearer token matching LLM_PROXY_TOKEN.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        logger.warning("LLM proxy: missing or invalid Authorization header")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing or invalid Authorization header")
    token = auth_header[7:]
    if not hmac.compare_digest(token, LLM_PROXY_TOKEN):
        logger.warning("LLM proxy: invalid token")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    logger.info("LLM proxy request received (authenticated)")

    body = await request.json()
    body["model"] = "openclaw/voice"
    stream = body.get("stream", False)
    logger.info(f"Proxying chat completion - stream={stream}, messages={len(body.get('messages', []))}")

    session_key = _active_sessions.get("_current")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OPENCLAW_GATEWAY_TOKEN}"}
    if session_key:
        headers["X-OpenClaw-Session-Key"] = session_key
        logger.info(f"Using session key: {session_key}")

    async def stream_response():
        chunk_count = 0
        async with httpx.AsyncClient(timeout=60.0) as client:
            async with client.stream("POST", f"{OPENCLAW_GATEWAY_URL}/v1/chat/completions", json=body, headers=headers) as response:
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    chunk_count += 1
                    if chunk_count == 1:
                        logger.info("First chunk received from OpenClaw")
                    if line.startswith('data: ') and line != 'data: [DONE]':
                        try:
                            data = json.loads(line[6:])
                            if 'choices' in data and data['choices']:
                                delta = data['choices'][0].get('delta', {})
                                if 'content' in delta and delta['content']:
                                    delta['content'] = strip_markdown(delta['content'])
                            yield f"data: {json.dumps(data)}\n\n"
                        except json.JSONDecodeError as exc:
                            logger.warning("Malformed SSE data: %s", exc)
                            yield f"{line}\n\n"
                    elif line.strip():
                        yield f"{line}\n\n"
                logger.info(f"Stream complete: {chunk_count} chunks")

    if stream:
        return StreamingResponse(stream_response(), media_type="text/event-stream")
    else:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(f"{OPENCLAW_GATEWAY_URL}/v1/chat/completions", json=body, headers=headers)
            return Response(content=response.content, status_code=response.status_code, media_type="application/json")


# ============================================================================
# Agent Configuration
# ============================================================================

def get_agent_config(public_url: str) -> dict:
    """Build Deepgram Voice Agent configuration with OpenClaw as custom LLM."""
    llm_url = f"{public_url}/v1/chat/completions"
    return {
        "type": "Settings",
        "audio": {
            "input": {"encoding": "mulaw", "sample_rate": 8000},
            "output": {"encoding": "mulaw", "sample_rate": 8000, "container": "none"},
        },
        "agent": {
            "language": "en",
            "listen": {"provider": {"type": "deepgram", "model": "flux-general-en"}},
            "think": {
                "provider": {"type": "open_ai", "model": "gpt-4o-mini"},
                "endpoint": {"url": llm_url, "headers": {"Authorization": f"Bearer {LLM_PROXY_TOKEN}"}},
                "prompt": "You are a helpful voice assistant on a phone call. Keep responses concise and conversational (1-3 sentences). Never use markdown, bullet points, numbered lists, or emojis - your responses will be spoken aloud.",
            },
            "speak": {"provider": {"type": "deepgram", "model": "aura-2-draco-en"}},
            "greeting": "Hello! How can I help you?",
        },
    }


# ============================================================================
# Twilio Webhook & Media Stream
# ============================================================================

TWIML_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="wss://{host}/twilio/media">
            <Parameter name="token" value="{token}" />
        </Stream>
    </Connect>
</Response>"""


@app.post("/twilio/incoming")
async def twilio_incoming(request: Request):
    """Handle incoming Twilio call - returns TwiML to start media stream."""
    body = await request.body()
    if TWILIO_VALIDATE:
        if not validate_twilio_signature(request, body):
            logger.warning("Twilio signature validation failed")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Twilio signature")
        logger.info("Twilio signature validated")
    else:
        logger.debug("Twilio signature validation disabled")
    host = request.headers.get("host", "localhost:8000")
    ws_token = generate_ws_token()
    twiml = TWIML_TEMPLATE.format(host=host, token=ws_token)
    logger.info(f"Incoming call, connecting to wss://{host}/twilio/media with token")
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/twilio/media")
async def twilio_media_websocket(websocket: WebSocket):
    """Bridge Twilio media stream to Deepgram Voice Agent API.
    
    Token validation happens after accepting the WebSocket because Twilio
    passes custom parameters in the 'start' message, not in query params.
    (Twilio strips query params from Stream URLs per their docs.)
    """
    await websocket.accept()
    logger.info("Twilio WebSocket accepted, awaiting start message for token validation")

    stream_sid: str | None = None
    session_key: str | None = None
    deepgram_ws = None
    sender_task = None
    receiver_task = None
    prewarm_task = None
    audio_buffer = bytearray()
    BUFFER_SIZE = 20 * 160
    token_validated = False

    async def send_to_deepgram():
        nonlocal audio_buffer
        while True:
            if len(audio_buffer) >= BUFFER_SIZE and deepgram_ws:
                chunk = bytes(audio_buffer[:BUFFER_SIZE])
                audio_buffer = audio_buffer[BUFFER_SIZE:]
                try:
                    await deepgram_ws.send(chunk)
                except Exception as e:
                    logger.error(f"Error sending to Deepgram: {e}")
                    break
            await asyncio.sleep(0.01)

    async def receive_from_deepgram():
        nonlocal stream_sid
        while True:
            try:
                message = await deepgram_ws.recv()
                if isinstance(message, bytes):
                    if stream_sid:
                        payload = base64.b64encode(message).decode("utf-8")
                        await websocket.send_json({"event": "media", "streamSid": stream_sid, "media": {"payload": payload}})
                else:
                    event = json.loads(message)
                    event_type = event.get("type", "")
                    if event_type == "Welcome":
                        logger.info("Connected to Deepgram Voice Agent")
                    elif event_type == "SettingsApplied":
                        logger.info("Agent settings applied")
                    elif event_type == "UserStartedSpeaking":
                        logger.debug("User started speaking")
                        if stream_sid:
                            await websocket.send_json({"event": "clear", "streamSid": stream_sid})
                    elif event_type == "AgentStartedSpeaking":
                        logger.debug("Agent started speaking")
                    elif event_type == "ConversationText":
                        logger.info(f"{event.get('role', '').capitalize()}: {event.get('content', '')}")
                    elif event_type == "Error":
                        logger.error(f"Deepgram error: {event}")
            except websockets.exceptions.ConnectionClosed:
                logger.info("Deepgram connection closed")
                break
            except Exception as e:
                logger.error(f"Error receiving from Deepgram: {e}")
                break

    try:
        # Wait for start message and validate token before connecting to Deepgram
        while True:
            message = await websocket.receive_json()
            event = message.get("event")
            if event == "connected":
                logger.info("Twilio media stream connected")
            elif event == "start":
                # Extract token from customParameters (Twilio doesn't support query params on Stream URLs)
                start_data = message.get("start", {})
                custom_params = start_data.get("customParameters", {})
                token = custom_params.get("token")
                
                if not validate_and_consume_ws_token(token):
                    logger.warning("Twilio WebSocket: invalid or missing token in start message")
                    await websocket.close(code=1008, reason="Policy violation: invalid token")
                    return
                
                token_validated = True
                logger.info("Twilio WebSocket token validated from start message")
                
                stream_sid = message.get("streamSid")
                host = websocket.headers.get("host", "localhost:8000")
                public_url = f"https://{host}"
                logger.info(f"Stream started: {stream_sid}")
                session_key = f"agent:voice:call:{stream_sid}"
                _active_sessions[public_url] = session_key
                _active_sessions["_current"] = session_key
                logger.info(f"Session key: {session_key}")
                break
        
        # Only connect to Deepgram after token validation
        deepgram_ws = await websockets.connect(DEEPGRAM_AGENT_URL, additional_headers={"Authorization": f"Token {DEEPGRAM_API_KEY}"})
        logger.info("Connected to Deepgram Voice Agent API")
        
        prewarm_task = asyncio.create_task(prewarm_openclaw_session(session_key))
        config = get_agent_config(public_url)
        await deepgram_ws.send(json.dumps(config))
        logger.info("Sent agent config")
        sender_task = asyncio.create_task(send_to_deepgram())
        receiver_task = asyncio.create_task(receive_from_deepgram())
        while True:
            message = await websocket.receive_json()
            event = message.get("event")
            if event == "media":
                payload = message.get("media", {}).get("payload", "")
                if payload:
                    audio_buffer.extend(base64.b64decode(payload))
            elif event == "stop":
                logger.info("Stream stopped")
                break
    except WebSocketDisconnect:
        logger.info("Twilio WebSocket disconnected")
    except Exception as e:
        logger.error(f"Error in media WebSocket: {e}")
    finally:
        if sender_task:
            sender_task.cancel()
        if receiver_task:
            receiver_task.cancel()
        if prewarm_task:
            prewarm_task.cancel()
        if deepgram_ws:
            await deepgram_ws.close()
        if session_key:
            _active_sessions.pop("_current", None)
            for k, v in list(_active_sessions.items()):
                if v == session_key:
                    del _active_sessions[k]
        logger.info("Cleanup complete")


# ============================================================================
# Telnyx Webhook & Media Stream
# ============================================================================

@app.post("/telnyx/webhook")
async def telnyx_webhook(request: Request):
    """Handle Telnyx webhook events - incoming calls and call control."""
    body = await request.body()
    if TELNYX_VALIDATE:
        if not validate_telnyx_signature(request, body):
            logger.warning("Telnyx signature validation failed")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Telnyx signature")
        logger.info("Telnyx signature validated")
    else:
        logger.debug("Telnyx signature validation disabled")
    body_json = json.loads(body)
    event_type = body_json.get("data", {}).get("event_type", "")
    logger.info(f"Telnyx webhook received: {event_type}")
    if event_type == "call.initiated":
        call_control_id = body_json["data"]["payload"]["call_control_id"]
        host = request.headers.get("host", "localhost:8000")
        ws_token = generate_ws_token()
        _telnyx_pending_tokens[call_control_id] = ws_token
        stream_url = f"wss://{host}/telnyx/media?token={ws_token}"
        answer_data = {"stream_url": stream_url, "stream_track": "both_tracks"}
        headers = {"Authorization": f"Bearer {TELNYX_API_KEY}", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/answer", json=answer_data, headers=headers)
                logger.info(f"Answered Telnyx call: {response.status_code}")
        except Exception as e:
            logger.error(f"Error answering Telnyx call: {e}")
    elif event_type == "call.answered":
        logger.info("Telnyx call answered")
    elif event_type == "call.hangup":
        call_control_id = body_json.get("data", {}).get("payload", {}).get("call_control_id")
        if call_control_id:
            _telnyx_pending_tokens.pop(call_control_id, None)
        logger.info("Telnyx call ended")
    elif event_type == "streaming.started":
        logger.info("Telnyx media streaming started")
    elif event_type == "streaming.stopped":
        logger.info("Telnyx media streaming stopped")
    return {"status": "ok"}


@app.websocket("/telnyx/media")
async def telnyx_media_websocket(websocket: WebSocket):
    """Bridge Telnyx media stream to Deepgram Voice Agent API."""
    token = websocket.query_params.get("token")
    if not validate_and_consume_ws_token(token):
        logger.warning("Telnyx WebSocket: invalid or missing token")
        # Reject before accepting - returns 403 Forbidden
        await websocket.close(code=1008, reason="Policy violation: invalid token")
        return
    await websocket.accept()
    logger.info("Telnyx WebSocket connected (token validated)")

    call_control_id: str | None = None
    stream_id: str | None = None
    session_key: str | None = None
    deepgram_ws = None
    sender_task = None
    receiver_task = None
    prewarm_task = None
    audio_buffer = bytearray()
    BUFFER_SIZE = 20 * 160

    async def send_to_deepgram():
        nonlocal audio_buffer
        while True:
            if len(audio_buffer) >= BUFFER_SIZE and deepgram_ws:
                chunk = bytes(audio_buffer[:BUFFER_SIZE])
                audio_buffer = audio_buffer[BUFFER_SIZE:]
                try:
                    await deepgram_ws.send(chunk)
                except Exception as e:
                    logger.error(f"Error sending to Deepgram: {e}")
                    break
            await asyncio.sleep(0.01)

    async def receive_from_deepgram():
        nonlocal call_control_id
        while True:
            try:
                message = await deepgram_ws.recv()
                if isinstance(message, bytes):
                    if call_control_id:
                        payload = base64.b64encode(message).decode("utf-8")
                        await websocket.send_json({"event": "media", "media": {"payload": payload}})
                else:
                    event = json.loads(message)
                    event_type = event.get("type", "")
                    if event_type == "Welcome":
                        logger.info("Connected to Deepgram Voice Agent")
                    elif event_type == "SettingsApplied":
                        logger.info("Agent settings applied")
                    elif event_type == "UserStartedSpeaking":
                        logger.debug("User started speaking")
                        if call_control_id:
                            await websocket.send_json({"event": "clear"})
                    elif event_type == "AgentStartedSpeaking":
                        logger.debug("Agent started speaking")
                    elif event_type == "ConversationText":
                        logger.info(f"{event.get('role', '').capitalize()}: {event.get('content', '')}")
                    elif event_type == "Error":
                        logger.error(f"Deepgram error: {event}")
            except websockets.exceptions.ConnectionClosed:
                logger.info("Deepgram connection closed")
                break
            except Exception as e:
                logger.error(f"Error receiving from Deepgram: {e}")
                break

    try:
        deepgram_ws = await websockets.connect(DEEPGRAM_AGENT_URL, additional_headers={"Authorization": f"Token {DEEPGRAM_API_KEY}"})
        logger.info("Connected to Deepgram Voice Agent API")
        while True:
            message = await websocket.receive_json()
            event_type = message.get("event")
            if event_type == "connected":
                logger.info("Telnyx media stream connected")
            elif event_type == "start":
                start_data = message.get("start", {})
                call_control_id = start_data.get("call_control_id")
                stream_id = message.get("stream_id")
                host = websocket.headers.get("host", "localhost:8000")
                public_url = f"https://{host}"
                logger.info(f"Telnyx stream started: call_control_id={call_control_id}, stream_id={stream_id}")
                session_key = f"agent:voice:call:telnyx:{call_control_id or stream_id}"
                _active_sessions[public_url] = session_key
                _active_sessions["_current"] = session_key
                logger.info(f"Session key: {session_key}")
                prewarm_task = asyncio.create_task(prewarm_openclaw_session(session_key))
                config = get_agent_config(public_url)
                await deepgram_ws.send(json.dumps(config))
                logger.info("Sent agent config")
                sender_task = asyncio.create_task(send_to_deepgram())
                receiver_task = asyncio.create_task(receive_from_deepgram())
                break
        while True:
            message = await websocket.receive_json()
            event_type = message.get("event")
            if event_type == "media":
                payload = message.get("media", {}).get("payload", "")
                if payload:
                    audio_buffer.extend(base64.b64decode(payload))
            elif event_type == "stop":
                logger.info("Telnyx stream stopped")
                break
            elif event_type == "dtmf":
                logger.info(f"DTMF received: {message.get('dtmf', {}).get('digit', '')}")
            elif event_type == "error":
                logger.error(f"Telnyx error: {message.get('payload', {})}")
    except WebSocketDisconnect:
        logger.info("Telnyx WebSocket disconnected")
    except Exception as e:
        logger.error(f"Error in Telnyx media WebSocket: {e}")
    finally:
        if sender_task:
            sender_task.cancel()
        if receiver_task:
            receiver_task.cancel()
        if prewarm_task:
            prewarm_task.cancel()
        if deepgram_ws:
            await deepgram_ws.close()
        if session_key:
            _active_sessions.pop("_current", None)
            for k, v in list(_active_sessions.items()):
                if v == session_key:
                    del _active_sessions[k]
        logger.info("Telnyx cleanup complete")


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "ok", "service": "deepclaw-voice-agent"}


OPENCLAW_VOICE_MODEL = os.getenv("OPENCLAW_VOICE_MODEL", "anthropic/claude-haiku-4-5-20251001")


def ensure_openclaw_voice_agent():
    """Create the 'voice' OpenClaw agent if it doesn't already exist."""
    openclaw = shutil.which("openclaw")
    if not openclaw:
        logger.warning(
            "openclaw CLI not found on PATH — skipping voice agent provisioning. "
            "Install OpenClaw or create the agent manually: openclaw agents add voice --model %s",
            OPENCLAW_VOICE_MODEL,
        )
        return
    try:
        result = subprocess.run([openclaw, "agents", "list"], capture_output=True, text=True, timeout=10)
        if "voice" in result.stdout.split():
            logger.info("OpenClaw 'voice' agent already exists")
            return
    except Exception as exc:
        logger.warning("Could not list OpenClaw agents: %s", exc)
        return
    logger.info("Creating OpenClaw 'voice' agent with model %s", OPENCLAW_VOICE_MODEL)
    try:
        workspace = os.path.join(os.path.expanduser("~"), ".openclaw", "workspace-voice")
        subprocess.run(
            [openclaw, "agents", "add", "voice", "--model", OPENCLAW_VOICE_MODEL, "--workspace", workspace, "--non-interactive"],
            capture_output=True, text=True, timeout=15, check=True,
        )
        logger.info("OpenClaw 'voice' agent created successfully")
    except subprocess.CalledProcessError as exc:
        logger.warning("Failed to create OpenClaw voice agent: %s\n%s", exc, exc.stderr)


def main():
    """Run the server."""
    import uvicorn
    if not DEEPGRAM_API_KEY:
        logger.error("DEEPGRAM_API_KEY not set. Get one at https://console.deepgram.com/")
        return
    if not OPENCLAW_GATEWAY_TOKEN:
        logger.error("OPENCLAW_GATEWAY_TOKEN not set. Generate with: openssl rand -hex 32")
        return
    if VOICE_PROVIDER == "twilio":
        if not TWILIO_ACCOUNT_SID:
            logger.error("TWILIO_ACCOUNT_SID not set for Twilio provider")
            return
        if not TWILIO_AUTH_TOKEN:
            logger.error("TWILIO_AUTH_TOKEN not set for Twilio provider")
            return
        logger.info("Using Twilio as voice provider")
    elif VOICE_PROVIDER == "telnyx":
        if not TELNYX_API_KEY:
            logger.error("TELNYX_API_KEY not set for Telnyx provider")
            return
        if not TELNYX_PUBLIC_KEY:
            logger.error("TELNYX_PUBLIC_KEY not set for Telnyx provider")
            return
        logger.info("Using Telnyx as voice provider")
    else:
        logger.error(f"Invalid VOICE_PROVIDER: {VOICE_PROVIDER}. Must be 'twilio' or 'telnyx'")
        return
    ensure_openclaw_voice_agent()
    logger.info(f"Starting deepclaw voice agent server on {HOST}:{PORT}")
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()