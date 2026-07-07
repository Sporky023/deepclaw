# deepclaw

Call your OpenClaw over the phone using the [Deepgram Voice Agent API](https://developers.deepgram.com/docs/voice-agent).

## Why Deepgram?

| | ElevenLabs | Deepgram |
|---|---|---|
| **Turn detection** | VAD-based | Semantic (Flux) |
| **TTS latency** | ~200ms TTFB | 90ms TTFB |
| **TTS price** | $0.050/1K chars | $0.030/1K chars |
| **Barge-in** | Basic VAD | Native StartOfTurn |

Deepgram Flux understands *when you're done talking* semantically and acoustically—not just when you stop making noise. This means fewer awkward interruptions and faster responses.

## Provider Comparison: Twilio vs Telnyx

| Feature | Twilio | Telnyx |
|---------|--------|--------|
| **Setup Complexity** | Moderate | Easy |
| **Phone Number Cost** | ~$1/month | ~$0.50-$2/month |
| **Call Pricing** | $0.085/min | $0.005-$0.025/min |
| **Media Streaming** | WebSocket + TwiML | WebSocket + REST API |
| **Authentication** | Account SID + Auth Token | API Key + Public Key |
| **Documentation** | Extensive | Growing |
| **Global Coverage** | Excellent | Excellent |

**Recommendation:**
- **Twilio**: Better for production apps with extensive docs and ecosystem
- **Telnyx**: More cost-effective, simpler API, better for experimenting

## How It Works

deepclaw uses the [Deepgram Voice Agent API](https://developers.deepgram.com/docs/voice-agent)—a single WebSocket that handles STT, TTS, turn-taking, and barge-in together.

```
Phone Call → Twilio/Telnyx → deepclaw ←──WebSocket──→ Deepgram Voice Agent API
                                │                      (Flux STT + Aura-2 TTS)
                                │
                                ↓
                           OpenClaw (LLM)
```

1. You call your phone number
2. **Twilio/Telnyx** streams audio to deepclaw via WebSocket
3. deepclaw forwards audio to Deepgram Voice Agent API
4. Flux transcribes with semantic turn detection
5. Deepgram calls your LLM endpoint (OpenClaw via deepclaw proxy)
6. Aura-2 speaks the response, streamed back through your phone provider

**Barge-in support:** Start talking while the assistant is speaking and it stops immediately—handled natively by the Voice Agent API.

## Quick Setup (Let OpenClaw Do It)

The easiest way to set up deepclaw is to let your OpenClaw do it for you:

```bash
# Copy the skill to your OpenClaw
cp -r skills/deepclaw-voice ~/.openclaw/skills/
```

Then tell your OpenClaw: **"I want to call you on the phone"**

OpenClaw will walk you through:
- Creating a Deepgram account (free $200 credit)
- Setting up a Twilio phone number (~$1/month)
- Configuring everything automatically

## Manual Setup

### Prerequisites

- Python 3.10+
- [Deepgram account](https://console.deepgram.com/) (free tier available, $200 credit)
- **Phone Provider** (choose one):
  - [Twilio account](https://www.twilio.com/) with a phone number (~$1/month)
  - [Telnyx account](https://telnyx.com/) with a phone number (~$0.50-$2/month)
- [OpenClaw](https://github.com/openclaw/openclaw) running locally
- [ngrok](https://ngrok.com/) for exposing your local server

### 1. Clone and install

```bash
git clone https://github.com/deepgram/deepclaw.git
cd deepclaw
pip install -e .
```

### 2. Configure environment

```bash
cp .env.example .env
```

Edit `.env` with your credentials:

**For Twilio (default):**
```env
DEEPGRAM_API_KEY=your_deepgram_api_key
VOICE_PROVIDER=twilio
TWILIO_ACCOUNT_SID=your_twilio_account_sid
TWILIO_AUTH_TOKEN=your_twilio_auth_token
OPENCLAW_GATEWAY_URL=http://127.0.0.1:18789
OPENCLAW_GATEWAY_TOKEN=your_openclaw_gateway_token
```

**For Telnyx:**
```env
DEEPGRAM_API_KEY=your_deepgram_api_key
VOICE_PROVIDER=telnyx
TELNYX_API_KEY=your_telnyx_api_key
TELNYX_PUBLIC_KEY=your_telnyx_public_key
OPENCLAW_GATEWAY_URL=http://127.0.0.1:18789
OPENCLAW_GATEWAY_TOKEN=your_openclaw_gateway_token
```

### 3. Configure OpenClaw

Enable the chat completions endpoint in your `openclaw.json`:

```bash
openclaw config set gateway.http.endpoints.chatCompletions.enabled true
```

deepclaw automatically creates a dedicated `voice` agent in OpenClaw that uses a fast model (Claude Haiku 4.5) for low-latency phone conversations. This happens on first `python -m deepclaw` launch. To customize the model:

```bash
# Use a different model for voice (optional)
export OPENCLAW_VOICE_MODEL=anthropic/claude-sonnet-4-5-20250929
```

Or create the agent manually:

```bash
openclaw agents add voice --model anthropic/claude-haiku-4-5-20251001
```

### 4. Start the tunnel

```bash
ngrok http 8000
```

Note your ngrok URL (e.g., `https://abc123.ngrok-free.app`).

### 5. Configure Your Phone Provider

#### Option A: Configure Twilio

1. Go to your [Twilio Console](https://console.twilio.com/)
2. Navigate to Phone Numbers → Manage → Active Numbers
3. Click your number
4. Under "Voice Configuration":
   - Set "A Call Comes In" to **Webhook**
   - URL: `https://your-ngrok-url.ngrok-free.app/twilio/incoming`
   - Method: **POST**
5. Save

#### Option B: Configure Telnyx

1. Go to your [Telnyx Mission Control Portal](https://portal.telnyx.com/)
2. Navigate to **Voice → Programmable Voice**
3. Create a new **Voice API Application**:
   - **Application Name**: `deepclaw-voice`
   - **Webhook URL**: `https://your-ngrok-url.ngrok-free.app/telnyx/webhook`
   - **Webhook API Version**: `API v2` (recommended)
   - **Webhook Failover URL**: (optional) same as webhook URL
4. Click **Create**
5. Go to **Numbers → My Numbers**
6. Click your phone number
7. Under **Voice Settings**:
   - **Connection**: Select your `deepclaw-voice` application
8. Save configuration

#### Getting Telnyx API Keys

1. In Mission Control Portal, go to **API Keys**
2. Create a new API Key or copy existing one
3. For **Public Key**: Go to **Account → Public Key** and copy the key

### 6. Start deepclaw

```bash
python -m deepclaw
```

### 7. Call your number

Pick up the phone and talk to your OpenClaw!

## Architecture

```
┌─────────────┐     ┌──────────────────────────────────────────────────────┐
│   Caller    │     │                   Your Machine                        │
│  (Phone)    │     │                                                       │
└──────┬──────┘     │  ┌───────────┐   ┌───────────┐   ┌───────────────┐   │
       │            │  │ Twilio or │   │ deepclaw  │   │   OpenClaw    │   │
       │ PSTN       │  │  Telnyx   │──▶│  Server   │──▶│   Gateway     │   │
       │            │  │ Webhook   │   └─────┬─────┘   └───────────────┘   │
       ▼            │  └───────────┘         │                              │
┌──────────────┐    │                        │ WebSocket                    │
│   Twilio/    │◀───┼────────────────────────┤                              │
│   Telnyx     │    │                        ▼                              │
│ (SIP/Media)  │    │              ┌───────────────────┐                    │
└──────────────┘    │              │ Deepgram Voice    │                    │
       │            │              │ Agent API         │                    │
       │  Audio     │              │ • Flux (STT)      │                    │
       └────────────┼─────────────▶│ • Aura-2 (TTS)    │                    │
                    │              │ • Turn detection  │                    │
                    │              │ • Barge-in        │                    │
                    │              └───────────────────┘                    │
                    └──────────────────────────────────────────────────────┘
```

The Voice Agent API handles the entire speech pipeline in a single WebSocket connection. deepclaw bridges Twilio's media stream to the Voice Agent API and proxies LLM requests to your local OpenClaw.

## Customizing Voice

deepclaw uses Deepgram Aura-2 TTS with 80+ voices in 7 languages. Edit `voice_agent_server.py`:

```python
"speak": {
    "provider": {
        "type": "deepgram",
        "model": "aura-2-orion-en",  # Change voice here
    },
},
```

**Popular voices:**
| Voice | Style |
|-------|-------|
| `aura-2-thalia-en` | Feminine, American (default) |
| `aura-2-orion-en` | Masculine, American |
| `aura-2-draco-en` | Masculine, British |
| `aura-2-estrella-es` | Feminine, Mexican Spanish |
| `aura-2-fabian-de` | Masculine, German |

See `skills/deepclaw-voice/SKILL.md` for the complete voice list (80+ voices in 7 languages), or test voices at https://playground.deepgram.com/

## Security

deepclaw includes security hardening for production deployments:

### Authentication & Validation

**LLM Proxy Authentication (`LLM_PROXY_TOKEN`)**
- The `/v1/chat/completions` endpoint requires a Bearer token in the Authorization header
- Set `LLM_PROXY_TOKEN` in your `.env` file (generate with `openssl rand -base64 32`)
- If not set, a random token is generated at startup and logged (ephemeral — lost on restart)
- The token is automatically included in the Deepgram Voice Agent configuration

**Twilio Signature Validation (`TWILIO_VALIDATE`)**
- Validates incoming `/twilio/incoming` requests using HMAC-SHA1 signatures
- Uses your existing `TWILIO_AUTH_TOKEN` environment variable
- Enabled by default; set `TWILIO_VALIDATE=false` to disable (for local testing)
- Correctly handles reverse proxy headers (`X-Forwarded-Proto`, `Host`)

**Telnyx Signature Validation (`TELNYX_VALIDATE`)**
- Validates incoming `/telnyx/webhook` requests using Ed25519 signatures
- Requires `TELNYX_PUBLIC_KEY` from your Telnyx Mission Control Portal
- Enabled by default; set `TELNYX_VALIDATE=false` to disable (for local testing)

**WebSocket Per-Call Tokens**
- `/twilio/incoming` and `/telnyx/webhook` generate single-use tokens embedded in the stream URL
- `/twilio/media` and `/telnyx/media` WebSocket endpoints validate and consume the token
- Tokens expire after 5 minutes and can only be used once
- Connections without valid tokens are rejected with code 1008 (policy violation)

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `LLM_PROXY_TOKEN` | Recommended | Bearer token for LLM proxy auth. Auto-generated if unset. |
| `TWILIO_VALIDATE` | No | Set to `false` to skip Twilio signature validation. Default: `true` |
| `TELNYX_VALIDATE` | No | Set to `false` to skip Telnyx signature validation. Default: `true` |
| `TELNYX_PUBLIC_KEY` | For Telnyx | Ed25519 public key from Telnyx Mission Control (base64). |

### Best Practices

**Credentials in `.env` file**
- API keys and tokens are stored in plaintext
- **Mitigation:** The file is gitignored. Set restrictive permissions: `chmod 600 .env`

**ngrok exposes your local machine**
- Your server is accessible from the internet while running
- **Mitigation:** Only run when needed. Use ngrok's IP allowlist on paid plans.

**For production deployments:**
- Always set `LLM_PROXY_TOKEN` to a persistent value
- Keep signature validation enabled (`TWILIO_VALIDATE=true`, `TELNYX_VALIDATE=true`)
- Run behind a reverse proxy with rate limiting
- Use a dedicated server instead of ngrok

## Known Limitations

**OpenClaw streaming latency:** OpenClaw's `/v1/chat/completions` endpoint currently buffers responses for ~5 seconds before streaming begins. This adds latency to LLM responses regardless of which voice provider you use (Deepgram, ElevenLabs, etc.).

The initial greeting is instant (generated by Deepgram), but subsequent responses wait for OpenClaw's buffer.

This is an upstream limitation. OpenClaw's native WebSocket agent endpoint streams properly, but external voice APIs require the OpenAI-compatible chat completions endpoint.

## Coming Soon

- **Local wake-word mode** — Talk to OpenClaw hands-free at your desk, no phone needed
- **One-click desktop installer** — No terminal required
- **Native OpenClaw plugin** — Install with one command

## Getting Help

If you run into issues:

1. **Check existing issues:** Search [GitHub Issues](https://github.com/deepgram/deepclaw/issues) to see if your problem has been reported
2. **Open a new issue:** Include:
   - What you were trying to do
   - What happened instead
   - Server logs (redact any API keys)
   - Your environment (OS, Python version, OpenClaw version)
3. **Deepgram support:** For Deepgram-specific issues, visit [Deepgram's Community](https://discord.gg/deepgram)

## Contributing

Contributions are welcome! Here's how to help:

### Reporting Bugs

Open an issue with:
- Clear description of the bug
- Steps to reproduce
- Expected vs actual behavior
- Logs and environment info

### Suggesting Features

Open an issue describing:
- The problem you're trying to solve
- Your proposed solution
- Any alternatives you've considered

### Pull Requests

1. Fork the repo
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Test thoroughly
5. Commit with clear messages
6. Push to your fork
7. Open a PR against `main`

**Note:** The `main` branch is protected. All changes require a pull request and review.

### Code Style

- Follow existing code patterns
- Add comments for complex logic
- Update documentation for user-facing changes

## License

MIT

## Credits

Built with:
- [Deepgram Voice Agent API](https://developers.deepgram.com/docs/voice-agent-api) — Real-time conversational AI pipeline
- [Deepgram Flux](https://deepgram.com/product/speech-to-text) — Semantic speech recognition
- [Deepgram Aura-2](https://deepgram.com/product/text-to-speech) — Low-latency text-to-speech
- [OpenClaw](https://github.com/openclaw/openclaw) — Open-source AI assistant
- [Twilio](https://www.twilio.com/) — Phone infrastructure
