# voice-esp32-openclaw

[![ClawHub](https://img.shields.io/badge/%F0%9F%A6%9E_ClawHub-esp32--voice--assistant-E5533D)](https://clawhub.ai/darrenjrobinson/skills/esp32-voice-assistant)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A hardware voice assistant with **no Home Assistant in the voice path**: an ESP32-S3-BOX-3 running stock ESPHome firmware talks directly to a Python bridge that uses **xAI Grok Voice**, **ElevenLabs**, or **FishAudio** for speech-to-text and text-to-speech (independently switchable — mix and match), and **OpenClaw** as the agent brain.

```
"Yo Marvin"  (wake word, on-device)
     │
ESP32-S3-BOX-3 ──── ESPHome native API (TCP 6053) ────┐
     ▲                                                 │ mic audio (16 kHz PCM)
     │ fetches reply audio (HTTP :10400, FLAC)         ▼
     └───────────────────────────────────── esphome-bridge (Docker)
                                                 │  1. VAD end-of-speech
                                                 │  2. STT   (xAI, ElevenLabs, or FishAudio)
                                                 │  3. spoken ack ("give me a moment")
                                                 │  4. OpenClaw  (/v1/chat/completions)
                                                 │  5. TTS   (xAI, ElevenLabs, or FishAudio, streamed)
                                                 └─ sentence-chunked playback
```

**Install via ClawHub:** this integration is published as [an OpenClaw skill](https://clawhub.ai/darrenjrobinson/skills/esp32-voice-assistant) — `clawhub install esp32-voice-assistant` gives your agent the setup and operating instructions; the skill source lives in [`skill/esp32-voice-assistant/`](skill/esp32-voice-assistant/). The deployment itself is still this repo (clone + `docker compose`), as described below.

**The key insight:** the ESP32 is the TCP *server* in the ESPHome native API — Home Assistant is just a client that subscribes as the voice-assistant peer. This bridge impersonates that client with [aioesphomeapi](https://pypi.org/project/aioesphomeapi/), so **the stock firmware needs zero changes** — no reflash, no YAML edits. Point it at the device and HA is out of the loop.

## Privacy: what leaves your network

This is **not** a local-only assistant. On every turn:

- **Your recorded speech** (the audio captured after the wake word) is uploaded to the STT provider you select — xAI, ElevenLabs, or FishAudio.
- **The transcript** is sent to your OpenClaw endpoint, together with the session key (`OPENCLAW_SESSION_KEY`). OpenClaw then sends it to whatever model provider your agent uses.
- **The agent's reply text** is sent to the TTS provider you select.

In [Live 3 mode](#live-3-mode) (`VOICE_MODE=live3`) both of those go to FishAudio instead, and the microphone is streamed for longer: from the wake word until the turn ends, and again during each follow-up listening window (up to `LIVE3_FOLLOWUP_SECONDS` of whatever the room sounds like, since no wake word gates it). Set `LIVE3_FOLLOWUP=false` to stream only after a wake word.

Each provider's own retention and training terms apply. Wake-word detection runs on the device, so nothing is sent until the wake word fires. Calls to the providers use HTTPS. The OpenClaw call is plain HTTP by default (`OPENCLAW_URL`); keep it on the same host or LAN, or point it at an HTTPS endpoint. Locally, no audio is stored. Per-turn metrics (timings, character counts, durations, providers, cost) are written to `out/metrics.jsonl`, a tmpfs inside the container that is cleared when it restarts. Transcripts are **not** written to the metrics or the container logs unless you set `LOG_TRANSCRIPTS=true`; by default only their length is recorded.

## Features

- **Switchable STT/TTS providers** — `STT_PROVIDER` and `TTS_PROVIDER` select xAI, ElevenLabs, or FishAudio independently, so you can run everything on one provider or split them (e.g. cheap xAI STT + a FishAudio custom voice for TTS).
- **Live 3 mode (optional)** — `VOICE_MODE=live3` hands listening and speaking to [Fish Audio Live 3](https://fish.ai/live3/): model-based turn detection instead of an energy VAD, the Live 3 voice, and follow-up turns without repeating the wake word. See [Live 3 mode](#live-3-mode).
- **Direct ESP32 ↔ agent pipeline** — no Home Assistant dependency; HA can coexist for the device's non-voice entities.
- **Sentence-chunked playback** — the first sentence speaks while the rest is still synthesizing; chunk N+1 synthesizes during chunk N's playback.
- **Spoken acknowledgment** — a cached phrase ("Fine, give me a moment.") plays right after transcription, so long agent turns (tool calls can take 60 s+) never feel dead. In Live 3 mode it only plays when the agent is slower than `LIVE3_ACK_DELAY_SECONDS`.
- **Voice-style brevity prompt** — replies are steered to 1–3 spoken sentences via a system message (fully configurable).
- **Loudness handling** — peak normalization of quiet TTS PCM plus per-reply device volume.
- **Self-healing playback** — wedged announcements are detected and cleared remotely; duration-sized timeouts mean a bad turn can't hang the assistant.
- **Auto-configuration** — the bridge reads the device's supported audio format (e.g. FLAC/48 kHz/mono on the BOX-3) from the media player entity at connect.
- **Custom voices** — 26 xAI built-in voices plus xAI voice cloning (`scripts/custom_voice.py`) where enabled, any voice in your ElevenLabs account including cloned ones (`scripts/elevenlabs_voices.py` lists the IDs), or a custom/cloned FishAudio voice (`scripts/fishaudio_voices.py` lists the reference IDs).

## What you need

| Component | Notes |
|---|---|
| **ESP32-S3-BOX-3** | Running an ESPHome voice-assistant firmware with on-device wake word (e.g. the stock [wake-word-voice-assistants](https://github.com/esphome/wake-word-voice-assistants) config or a derivative). Other ESPHome voice devices should work — the bridge adapts to the advertised media format. |
| **xAI, ElevenLabs, and/or FishAudio API key** | One key per provider you select. xAI ([console.x.ai](https://console.x.ai), 2026-07: TTS $15/1M chars, STT $0.10/hr — ~$0.003–0.006/query). ElevenLabs ([elevenlabs.io](https://elevenlabs.io)) — the free tier works (~10 min of Flash TTS/month, attribution required); custom/cloned voices use your account's voice IDs. FishAudio ([fish.audio](https://fish.audio), 2026-07: TTS $15/1M UTF-8 bytes, STT $0.36/hr) — custom/cloned voices use the voice's `reference_id`. |
| **OpenClaw** | With the OpenAI-compatible `/v1/chat/completions` endpoint enabled, reachable from the bridge. Any OpenAI-compatible chat endpoint should also work. |
| **Docker host on the LAN** | The device must be able to reach the bridge's HTTP port (default 10400) to fetch reply audio. |

## Deploy

### 1. Prepare the device

- Note the device's IP and, if its `api:` block has an `encryption: key:`, that key (base64). A bare `api:` block means plaintext — leave the key empty.
- **Disconnect Home Assistant's voice subscription** for this device: disable the ESPHome integration entry (or just its *assist satellite* entity). The protocol allows **one** voice-assistant subscriber — two subscribers means the wake word silently does nothing.

### 2. Configure and start the bridge

```bash
git clone https://github.com/darrenjrobinson/voice-esp32-openclaw.git
cd voice-esp32-openclaw
git checkout v1.3.0     # a tagged release; see Releases for the latest
cp .env.example .env    # then edit:
```

Build from a tagged [release](https://github.com/darrenjrobinson/voice-esp32-openclaw/releases) rather than `main`. Each release notes its commit, and the ClawHub skill pins the exact commit it was published with.

Required `.env` values:

| Variable | Example | Purpose |
|---|---|---|
| `STT_PROVIDER` / `TTS_PROVIDER` | `xai` | `xai`, `elevenlabs`, or `fishaudio`, independently — any mix works |
| `XAI_API_KEY` | `xai-…` | Required when either provider is `xai` |
| `ELEVENLABS_API_KEY` | `sk_…` | Required when either provider is `elevenlabs` |
| `ELEVENLABS_VOICE_ID` | `21m00T…` | Required when `TTS_PROVIDER=elevenlabs` — list yours with `python scripts/elevenlabs_voices.py` |
| `FISHAUDIO_API_KEY` | `…` | Required when either provider is `fishaudio` |
| `FISHAUDIO_VOICE_ID` | `51caaafea0…` | The voice's `reference_id` for `TTS_PROVIDER=fishaudio` (empty = Fish Audio's default voice); list yours with `python scripts/fishaudio_voices.py`. `FISHAUDIO_REFERENCE_ID` is accepted as an alias |
| `OPENCLAW_URL` | `http://host.docker.internal:18789` | Chat completions endpoint. The compose default reaches an OpenClaw on the Docker host. If the gateway listens on loopback only (e.g. behind Tailscale Serve), see [Loopback-only OpenClaw](#loopback-only-openclaw) |
| `OPENCLAW_API_KEY` | `…` | Bearer token if the endpoint requires auth |
| `ESP32_HOST` | `192.168.4.123` | Device IP or `.local` name |
| `ESP32_NOISE_PSK` | *(empty)* | Only if the device's API is encrypted |
| `BRIDGE_ADVERTISE_HOST` | `192.168.6.40` | **LAN IP of the Docker host** — the device fetches reply audio from here; container autodetection returns the wrong (container) IP |

```bash
docker compose --profile bridge up -d --build
docker compose logs -f voice-bridge
# expect: "Connected to <device> (…, ESPHome …)" and "device announcement format: flac @ 48000 Hz"
```

Say the wake word. Done.

### 3. Tune (all optional, in `.env`)

| Variable | Default | Purpose |
|---|---|---|
| `XAI_VOICE` | `eve` | xAI TTS voice: any of the 26 built-in voices (`altair`, `ara`, `atlas`, …) or a custom voice ID |
| `ELEVENLABS_TTS_MODEL` | `eleven_flash_v2_5` | Lowest-latency, half-price model — right for a voice assistant. `eleven_turbo_v2_5` or `eleven_multilingual_v2` trade latency/cost for quality |
| `ELEVENLABS_STT_MODEL` | `scribe_v1` | ElevenLabs transcription model |
| `ELEVENLABS_OUTPUT_RATE` | `24000` | PCM rate requested from the API (free tier caps at 24000; 44100 needs Pro). Resampled locally to the device's rate — no quality knob to worry about |
| `FISHAUDIO_TTS_MODEL` | `s1` | FishAudio TTS model (`s1`, `s2-pro`, `s2.1-pro`, or the free `s2.1-pro-free`). `FISHAUDIO_MODEL` is accepted as an alias |
| `FISHAUDIO_LATENCY` | *(empty)* | `balanced` (lowest time-to-first-audio) or `normal` (best quality). Empty = `balanced` when streaming, `normal` for batch |
| `FISHAUDIO_OUTPUT_RATE` | `44100` | PCM rate requested from the API. Resampled locally to the device's rate |
| `BRIDGE_VOLUME` | `1.0` | Device volume set before each reply (`0` = leave alone) |
| `BRIDGE_ACK_PHRASE` | `On it.` | Spoken while the agent thinks; empty disables. Synthesized once, cached |
| `BRIDGE_CHUNKED` | `true` | Sentence-chunked playback |
| `LOG_TRANSCRIPTS` | `false` | `true` writes transcripts to the container logs and `out/metrics.jsonl`. Off by default: only their length is recorded |
| `OPENCLAW_SYSTEM_PROMPT` | *(spoken-brevity prompt)* | System message steering reply length/register |
| `OPENCLAW_SESSION_KEY` | `agent:main:voice` | Session identity sent to OpenClaw (via the `user` field; `OPENCLAW_SESSION_MODE=header` sends `X-Session-Key` instead) |
| `VAD_THRESHOLD` | `500` | Mean-\|amplitude\| speech gate. The BOX-3 mic runs quiet — `60` worked here (speech peaks 130–350, ambient 10–30). Per-turn level stats are logged for tuning |
| `VAD_SILENCE_SECONDS` / `VAD_MAX_SECONDS` | `0.8` / `10` | End-of-utterance silence, and the capture cap |
| `TTS_STREAMING` | `true` | Stream synthesis from the TTS provider (batch fallback is automatic) |

### Provider notes

- **Any combination works.** `STT_PROVIDER=xai` + `TTS_PROVIDER=elevenlabs` (or `fishaudio`) is the cost-conscious way to get a custom voice: xAI transcription is billed per hour of audio while every ElevenLabs character costs credits and every FishAudio character costs a per-byte rate.
- **ElevenLabs free tier**: roughly 10 minutes of Flash TTS per month, max 2 concurrent requests (the bridge never exceeds this), and [attribution is required](https://elevenlabs.io/pricing) when you publish anything made with it.
- **ElevenLabs audio path**: the API serves PCM at `ELEVENLABS_OUTPUT_RATE` (24 kHz on free tier); the bridge resamples to the device's advertised rate (48 kHz FLAC on the BOX-3) transparently, so no firmware or format concerns apply.
- **FishAudio audio path**: the API serves PCM at `FISHAUDIO_OUTPUT_RATE` (44.1 kHz by default); resampled the same way as ElevenLabs. `FISHAUDIO_VOICE_ID` is the `reference_id` shown in a Fish Audio voice's share link (`fish.audio/app/text-to-speech/?modelId=<reference_id>`).
- **Language**: `XAI_TTS_LANGUAGE` sets the spoken language for all three providers. It defaults to `en`, but you can set any language code your providers support (for example `de`, `fr`, `ja`). `auto` drops the language hint from STT requests so the provider detects the spoken language.

## Live 3 mode

[Live 3](https://fish.ai/live3/) is Fish Audio's full-duplex speech model, reached through their [Duplex API](https://docs.fish.audio/features/duplex-api): one WebSocket per conversation that takes the microphone stream, decides when you have finished speaking, transcribes it, and speaks whatever reply text it is given. With `VOICE_MODE=live3` the bridge uses it in place of the VAD, STT and TTS stages. **OpenClaw still writes every reply** — Live 3 is the ears and the voice, not the brain.

```
VOICE_MODE=live3
FISHAUDIO_API_KEY=…          # scoped keys need the realtime:write scope
```

```
"Yo Marvin" ─► mic stream ─► Live 3 ── turn committed {text} ──► OpenClaw (streamed)
                              ▲                                      │ reply text, as it is written
   speaker ◄─ announcements ◄─┴────────── reply audio ◄──────────────┘
      └─ then the mic reopens by itself for a follow-up (no wake word)
```

What changes compared with the classic pipeline:

- **Turn detection is Live 3's**, not the `VAD_*` energy gate — no threshold to tune for a quiet mic, and a pause mid-sentence does not cut you off.
- **Follow-up turns need no wake word.** After each reply the device listens again; if nothing is said for `LIVE3_FOLLOWUP_SECONDS` the conversation ends and the device goes back to waiting for the wake word. Saying the wake word between two parts of a long reply cuts the reply short. The agent is then told how much of its reply the device had actually played.
- **The reply is streamed.** OpenClaw's text goes to Live 3 as it is written, and the speech comes back as one continuous stream that the bridge cuts at natural pauses and plays piece by piece (the device can only play complete files).
- **The ack phrase is spoken by Live 3**, and only when the agent has produced nothing for `LIVE3_ACK_DELAY_SECONDS` (default 1.5 s) after you finish, instead of on every turn. See [Tuning the delays](#tuning-the-delays).
- `STT_PROVIDER`, `TTS_PROVIDER` and the `VAD_*` settings are ignored in this mode.

### It is half-duplex on the device — and why

Live 3 can listen while it speaks, and stop when you talk over it. **A stock-firmware ESPHome device cannot give it the chance**: the `voice_assistant` component closes the microphone for as long as the speaker is playing (deliberately — with no echo cancellation the device would hear and answer itself), and ESPHome has no echo cancellation to make an open mic usable. No YAML change alters that; talking over a reply on the BOX-3 needs different firmware with acoustic echo cancellation. So on the device this mode is *conversational* — natural turn-taking and no wake word between turns — but you wait for a reply to finish.

To hear real full duplex with your own agent today, run the same Live 3 + OpenClaw conversation on a computer:

```bash
python scripts/live3_local.py            # use a headset — there is no echo cancellation here either
```

Mic and speaker are both live; talk over a reply and it stops, and the agent is told how much of its answer you actually heard.

### Settings

| Variable | Default | Purpose |
|---|---|---|
| `VOICE_MODE` | `pipeline` | `live3` enables this mode |
| `FISHAUDIO_LIVE_VOICE_ID` | *(empty)* | Live 3 voice `reference_id`. Empty uses `FISHAUDIO_VOICE_ID`, and Fish's default voice if that is empty too |
| `LIVE3_LANGUAGE` | *(follows `XAI_TTS_LANGUAGE`)* | `en`, `zh`, `ja`, `es`, `pt`, `fr`, `de` or `ko` |
| `LIVE3_FOLLOWUP` | `true` | Listen again after each reply without the wake word. Needs firmware that advertises `start_conversation` (the bridge warns at connect if it does not); set `false` to require the wake word every turn |
| `LIVE3_FOLLOWUP_SECONDS` | `8` | Silence after which listening stops and the conversation (and its billing) ends |
| `LIVE3_ACK_DELAY_SECONDS` | `1.5` | Speak `BRIDGE_ACK_PHRASE` if the agent has said nothing this long after you finish. Agents with tools often take 2–4 s to start, so the ack plays on most turns at the default; raise it to skip the ack on fast answers |
| `LIVE3_EAGER` | `false` | Start the agent on Live 3's *predicted* end of turn for a faster reply. If you keep talking the request is cancelled — but an agent with tools may already have acted on the half-finished sentence, hence off by default |
| `LIVE3_NOISE_CANCELLATION` | `true` | Fish-side noise cancellation on the mic audio |
| `LIVE3_OWN_SPEECH` | `quiet` | `natural` lets Live 3 add breaths and small fillers of its own |

### Tuning the delays

Three settings decide how long Live 3 waits at different points in a conversation:

| Setting | Default | What it waits for | When to change it |
|---|---|---|---|
| `LIVE3_ACK_DELAY_SECONDS` | `1.5` | How long after you finish speaking the agent may stay silent before `BRIDGE_ACK_PHRASE` ("Fine, give me a moment.") is spoken. If the agent starts replying first, the ack is skipped | An agent with tools often takes 2–4 s to produce its first words, so at the default the ack plays on most turns. Raise it (4 s worked well in testing on a BOX-3) to skip the ack on quick answers while still covering slow ones. Lower it if you want the acknowledgment sooner |
| `LIVE3_FOLLOWUP_SECONDS` | `8` | Silence after a reply before the conversation closes and the device goes back to waiting for the wake word | Shorter saves billing time; longer gives you more time to think of a follow-up. Billing runs for the whole window |
| `LIVE3_EAGER` | `false` | Whether the agent starts on Live 3's *predicted* end of turn instead of the confirmed one | Faster replies, but see the warning in the table above: an agent with tools may act on a half-finished sentence |

To see how long your agent really takes, look at `out/metrics.jsonl`: each Live 3 turn records `agent_first_token_seconds` (agent response time) and `ack_spoken` (whether the ack played). Set `LIVE3_ACK_DELAY_SECONDS` a little above your typical `agent_first_token_seconds` and the ack will only appear on genuinely slow turns.

Reply audio is cut into pieces at natural pauses and each piece is fetched and played by the device as a complete file, so on the BOX-3 you may hear short gaps between the pieces of a longer reply.

### Cost

The Duplex API is billed **$1.00 per session hour**, per second, from the moment the session starts until it closes — silence and the agent's thinking time included. The bridge opens a session at the wake word and closes it when the conversation ends, so nothing is billed while the device is idle. A single question with a 10-second answer and the 8-second follow-up window is about 25 s, roughly **$0.007**; each further turn in the same conversation adds its own duration. Sessions are capped at 30 minutes by Fish. Every session is logged to `out/metrics.jsonl` (`"phase": "live3-session"`) with its billed seconds and cost, alongside the per-turn records — see [Cost analysis](#cost-analysis) for where that file lives. As in the classic pipeline, what was said is only written to logs and metrics with `LOG_TRANSCRIPTS=true`.

### Applying `.env` changes to a running deployment

Compose reads the `.env` sitting **next to `docker-compose.yml`**, so always run it from the repo directory:

```bash
cd <repo dir>
docker compose --profile bridge up -d        # recreates only containers whose config changed
```

No `--build` is needed for env-only changes. Notes:

- If it reports nothing to recreate but you know `.env` changed, you probably edited a different copy or ran from the wrong directory; `--force-recreate` settles it either way.
- Verify what a container is actually running with:
  ```bash
  docker inspect voice-bridge --format '{{range .Config.Env}}{{println .}}{{end}}' | grep PROVIDER
  ```
- Containers only read `.env` at creation — editing the file does nothing until they are recreated (`restart` is not enough).

### Container security

Both containers run as a non-root user (UID 10001) with a read-only root filesystem, all Linux capabilities dropped and `no-new-privileges` set. Only `/tmp` and `out/` are writable (tmpfs). The base image is pinned by digest and Python dependencies are installed from `requirements-server.lock` with `--require-hashes`. To refresh the pins, regenerate the lockfile with `pip-compile --generate-hashes requirements-server.txt -o requirements-server.lock` and update the `FROM` digest in the `Dockerfile`.

### Loopback-only OpenClaw

If your OpenClaw gateway listens only on `127.0.0.1` (for example with `gateway.tailscale.mode=serve`), the bridge can't reach it from Docker's default network. Run the bridge with host networking through a local `docker-compose.override.yml`, which Compose loads automatically and `.gitignore` excludes:

```yaml
services:
  voice-bridge:
    network_mode: host
    ports: !reset []
    extra_hosts: !reset []
    environment:
      - OPENCLAW_URL=http://127.0.0.1:18789
```

Host networking removes the container's network isolation, so only use it when you need it.

## Device quirks this bridge already handles

Everything below was discovered by live debugging against a real BOX-3 — each one silently broke playback until handled:

| Device behavior | What the bridge does |
|---|---|
| The HTTP audio client rejects `Transfer-Encoding: chunked` (closes + refetches in a tight loop) | Serves complete audio with an exact `Content-Length` |
| The media player decodes **only its advertised format** (BOX-3: FLAC/48 kHz/mono); WAV wedges the announcement pipeline | Probes the media player entity at connect; encodes FLAC with [pyflac](https://pypi.org/project/pyFLAC/) |
| The firmware's own `tts_end` URL playback stalls silently | Plays replies via direct `media_player_command(announcement=True)`; `tts_end` still fires (without URL) for the display |
| The voice-assistant run **owns the speaker until `RUN_END`** — mid-run announcements stall in `PLAYING` | Sends `RUN_END` before any playback |
| Wedged announcements survive soft resets | A remote `STOP (announcement)` clears them — applied automatically before each chunk and on overrun |
| Announce-await API only works from the voice-subscribed client | Playback completion is tracked via `subscribe_states` (PLAYING → IDLE) with duration-sized timeouts |
| xAI TTS PCM is low-level; `volume` combined with `media_url` in one command is ignored | Peak-normalizes to ~90 % full scale (boost-only, so healthy ElevenLabs audio passes through untouched); sends volume as its own command |

Also: xAI's `/v1/tts` returns **raw audio** by default (base64-JSON only with `with_timestamps=true`), and its streamed WAVs carry placeholder RIFF sizes — durations must come from actual PCM length.

## Cost analysis

Per-turn metrics (with providers, USD, and ElevenLabs credits) are appended to `out/metrics.jsonl` inside the container on every turn. Read them with:

```bash
docker exec voice-bridge cat out/metrics.jsonl
```

`out/` is a tmpfs, so the file starts empty whenever the container restarts or is recreated. To keep a running history (for example to track a monthly credit allowance), mount a host directory in a local `docker-compose.override.yml`:

```yaml
services:
  voice-bridge:
    tmpfs: !override
      - /tmp             # drop the default out/ tmpfs
    volumes:
      - ./out:/app/out   # host directory must be writable by UID 10001
```

Rates the cost model uses (confirmed 2026-07):

| Stage | xAI | ElevenLabs | FishAudio |
|---|---|---|---|
| STT | $0.10 / hour of audio | $0.22 / hour (Scribe) | $0.36 / hour (transcribe-1) |
| TTS | $15 / 1M chars ($0.015 / 1k) | 0.5 credits/char on Flash & Turbo, 1 credit/char on other models. API billing ≈ $0.10 / 1k credits (Flash ≈ $0.05 / 1k chars); subscription tiers draw from the plan's monthly credit allowance instead | $15 / 1M UTF-8 bytes ($0.015 / 1k, ≈1 byte/char for ASCII text); free on the `s2.1-pro-free` model |

A typical turn (a ~4 s question, ~300-char spoken reply):

| Combo | STT | TTS | Total |
|---|---|---|---|
| xAI + xAI | ~$0.0001 | ~$0.0045 | **~$0.005** |
| xAI STT + ElevenLabs Flash TTS | ~$0.0001 | 150 credits (≈$0.015) | **~$0.015** |
| ElevenLabs both | ~$0.0002 | 150 credits (≈$0.015) | **~$0.015** |
| xAI STT + FishAudio TTS | ~$0.0001 | ~$0.0045 | **~$0.005** |
| FishAudio both | ~$0.0004 | ~$0.0045 | **~$0.005** |

Practical notes:

- **The ElevenLabs free tier's 10k credits/month ≈ 65–70 such turns** on Flash (about 10 minutes of speech). The `tts_credits` field in `metrics.jsonl` lets you track burn (persist `out/` as shown above to keep a full month).
- STT is cheap on any provider — the split combo (xAI STT + ElevenLabs/FishAudio TTS) saves a fraction of a cent per turn over using the same provider for both, so choose STT by accuracy/latency preference rather than cost; TTS is where the money goes (except on FishAudio's free `s2.1-pro-free` model, which has none).
- The ack phrase is synthesized once per container start (~23 chars), then cached.
- Agent (OpenClaw) costs are whatever your agent burns — not counted here.
- [Live 3 mode](#live-3-mode) is billed differently — by session time, not by audio or characters — and replaces both columns above.

## Latency expectations

For a typical turn: ~1 s STT + **agent time** + ~2–4 s to first audio. Agent time dominates — 3–7 s for simple questions, 60 s+ when the agent does real tool work; the ack phrase covers that gap. The voice pipeline itself contributes well under 10 s end-to-end, and Wyoming/HTTP transport overhead is negligible (measured ~7 ms).

In [Live 3 mode](#live-3-mode) there is no separate STT stage and no end-of-speech silence wait: in testing on a BOX-3, the ack (or the first reply audio) started about 1.7–2 s after the end of the caller's turn. Agent time still dominates. See [Tuning the delays](#tuning-the-delays).

## Also in this repo

- **`server/tts_server.py`** — a Wyoming-protocol TTS server (port 10200, started by the default compose profile) that registers in Home Assistant exactly like Piper, with the same streaming/normalization stack and the same provider selection. Useful as an HA-integrated fallback or if you only want this TTS inside HA: add the *Wyoming Protocol* integration pointing at the host, then select `grok-voice` (or `elevenlabs-tts`/`fishaudio-tts`) as the pipeline TTS.
- **`server/pipeline_server.py` + `satellite/simulate_satellite.py`** — a Wyoming pipeline server and satellite emulator used to validate the STT→agent→TTS core without hardware.
- **`scripts/live3_local.py`** — full-duplex Live 3 + OpenClaw conversation on this computer's mic and speaker (headset recommended); see [Live 3 mode](#live-3-mode). `python -m voicepipe.fish_duplex --wav audio/simple_query.wav` is the no-hardware smoke test of the Duplex API itself.
- **`scripts/phase0a_roundtrip.py`** — bare-API round trip (WAV → STT → chat → TTS) with per-stage latency and cost reporting; every turn also appends metrics to `out/metrics.jsonl`.
- **`scripts/test_tts_server.py`** — HA-mimicking Wyoming TTS client that measures time-to-first-audio.
- **`scripts/custom_voice.py`** — list/preview/create/delete xAI voices, including custom voice cloning from a ≤120 s reference recording (`--create` requires the feature enabled on your xAI team; the console offers up to 30 free where available).
- **`scripts/elevenlabs_voices.py`** — list the ElevenLabs voices on your account (including cloned ones) to find the `ELEVENLABS_VOICE_ID` for `.env`.
- **`scripts/fishaudio_voices.py`** — list the FishAudio voice models on your account (including cloned ones) to find the `FISHAUDIO_VOICE_ID` for `.env`.
- **`scripts/record_test_wav.py`** — 16 kHz mono test recordings on Windows.

## Development (without Docker)

```powershell
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env    # fill in
python -m server.esphome_bridge      # never alongside the container — one subscriber only
```

## Rollback

Stop the bridge and re-enable the ESPHome integration in Home Assistant — the device reverts to the HA Assist pipeline immediately. Nothing on the device was ever modified.
