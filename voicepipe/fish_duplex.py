"""Fish Audio Duplex API client — the transport for the Live 3 speech model.

Protocol (docs.fish.audio/features/duplex-api, 2026-12):
  - One WebSocket per conversation: wss://api.fish.audio/v1/duplex/converse,
    authenticated on the upgrade with `Authorization: Bearer <api_key>`
    (scoped keys need `realtime:write`).
  - Every frame, both ways, is a binary WebSocket frame holding one
    MessagePack map. Audio is raw bytes inside the map, not base64.
  - The client sends `session.start` first, waits for `session.started`,
    then streams caller audio CONTINUOUSLY in 20-100 ms frames, silence
    included — the server's clock runs on it, and more than 30 s without
    audio closes the call (4408). The pacer here fills gaps with silence.
  - Fish does turn detection and transcription and reports `turn.*` events.
    The client answers with its own LLM's text as `reply.text` frames and
    Fish speaks it, streaming s16le mono PCM back as `audio` frames.
  - Billing is per session second from `session.started` to close, silence
    included ($1.00 / session hour), so sessions are opened per conversation
    and never left idle. Hard cap 1,800 s per session.

Smoke test (no hardware — streams a WAV as the caller, speaks a fixed reply):
  python -m voicepipe.fish_duplex --wav audio/test_query.wav
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

import aiohttp
import msgpack

from .config import Config

log = logging.getLogger("voicepipe.fishduplex")

DUPLEX_PATH = "/v1/duplex/converse"

# HTTP statuses the server can answer the WebSocket upgrade with
_UPGRADE_ERRORS = {
    401: "API key missing or invalid",
    402: "no credit left, or the account spend limit is reached",
    403: "API key lacks the realtime:write scope",
    429: "concurrency or capacity limit reached; retry later",
}

_CLOSE_REASONS = {
    1002: "protocol error",
    1009: "message too large",
    1012: "server restarting",
    4002: "spend limit reached",
    4400: "invalid message (bad session.start?)",
    4408: "startup or idle timeout (no audio for 30 s)",
    4409: "client not reading fast enough",
    4413: "session time limit reached",
    4429: "server busy",
    4500: "internal or speech-recognition failure",
}


class DuplexError(RuntimeError):
    """The Duplex session failed or was closed abnormally by the server."""

    def __init__(self, message: str, code: str = "", close_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.close_code = close_code


class FishDuplexSession:
    """One Duplex API conversation.

    Usage:
        session = FishDuplexSession(cfg, http, input_rate=16000, output_rate=48000)
        await session.connect()
        session.feed_audio(pcm)              # any time, any chunk size
        async for event in session.events(): # dicts keyed by "type"
            ...
        await session.close()
    """

    FRAME_SECONDS = 0.02  # pacer tick and minimum frame
    MAX_FRAME_SECONDS = 0.1  # protocol maximum per audio frame
    # Send silence once the caller audio is this far behind real time
    SILENCE_AFTER_SECONDS = 0.2

    def __init__(
        self,
        config: Config,
        http: aiohttp.ClientSession,
        *,
        input_rate: int = 16000,
        output_rate: int | None = None,
        playback_delay_ms: int = 0,
        interim: bool = False,
        eager: bool = False,
        silence_fill: bool = True,
    ):
        self._cfg = config
        self._http = http
        self._input_rate = input_rate
        self._requested_output_rate = output_rate
        self._playback_delay_ms = max(0, min(2000, int(playback_delay_ms)))
        self._interim = interim
        self._eager = eager
        self._silence_fill = silence_fill

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._send_lock = asyncio.Lock()
        self._pending = bytearray()  # caller PCM not yet sent
        self._pacer_task: asyncio.Task | None = None
        self._paused = False
        self._closing = False
        self._started_at: float | None = None
        self._ended_at: float | None = None

        self.session_id = ""
        self.output_rate = output_rate or input_rate
        self.limits: dict[str, Any] = {}
        self.text_rules: dict[str, Any] = {}
        self.started: dict[str, Any] = {}  # the raw session.started frame

    # -- lifecycle ------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    @property
    def ready(self) -> bool:
        """session.started has been received and the session is still open:
        caller audio is flowing and turn events can arrive."""
        return self._started_at is not None and self._ended_at is None and self.connected

    @property
    def billed_seconds(self) -> float:
        """Seconds from session.started until close (or now) — what Fish bills."""
        if self._started_at is None:
            return 0.0
        return (self._ended_at or time.monotonic()) - self._started_at

    def _session_start_frame(self) -> dict[str, Any]:
        audio: dict[str, Any] = {
            "encoding": "pcm_s16le",
            "sample_rate": self._input_rate,
            "noise_cancellation": self._cfg.live3_noise_cancellation,
        }
        if self._requested_output_rate:
            audio["output_sample_rate"] = self._requested_output_rate
        frame: dict[str, Any] = {
            "type": "session.start",
            "language": self._cfg.live3_language,
            "audio": audio,
            "turns": {"eager": self._eager, "interim": self._interim, "backchannel": False},
            "own_speech": self._cfg.live3_own_speech,
            "playback": {"delay_ms": self._playback_delay_ms},
            "session_ending": True,
        }
        if self._cfg.fishaudio_live_voice_id:
            frame["voice"] = {"reference_id": self._cfg.fishaudio_live_voice_id}
        return frame

    async def connect(self, timeout: float = 30.0) -> None:
        if not self._cfg.fishaudio_api_key:
            raise DuplexError("FISHAUDIO_API_KEY is not set", code="no_api_key")
        base = self._cfg.fishaudio_base_url.rstrip("/")
        url = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + DUPLEX_PATH
        try:
            self._ws = await asyncio.wait_for(
                self._http.ws_connect(
                    url,
                    headers={"Authorization": f"Bearer {self._cfg.fishaudio_api_key}"},
                    max_msg_size=0,  # server frames are bounded by its own limits
                ),
                timeout=timeout,
            )
        except aiohttp.WSServerHandshakeError as exc:
            reason = _UPGRADE_ERRORS.get(exc.status, exc.message)
            raise DuplexError(
                f"Fish Duplex refused the connection (HTTP {exc.status}): {reason}",
                code=f"http_{exc.status}",
            ) from exc

        # session.start must be the first frame, within 5 s of connecting
        await self._send(self._session_start_frame())
        try:
            async with asyncio.timeout(timeout):
                while True:
                    frame = await self._receive()
                    if frame is None:
                        raise self._close_error("closed before session.started")
                    if frame.get("type") == "session.started":
                        break
                    if frame.get("type") == "error":
                        raise DuplexError(
                            f"Fish Duplex error {frame.get('code')}: {frame.get('message')}",
                            code=str(frame.get("code", "")),
                        )
        except BaseException:
            await self.close()
            raise

        self._started_at = time.monotonic()
        self.started = frame
        self.session_id = str(frame.get("session_id", ""))
        self.limits = frame.get("limits") or {}
        self.text_rules = frame.get("text_rules") or {}
        negotiated = frame.get("audio") or {}
        self.output_rate = int(negotiated.get("output_sample_rate") or self.output_rate)
        log.info(
            "Live 3 session %s started (in %d Hz, out %d Hz, max %ss)",
            self.session_id, self._input_rate, self.output_rate,
            self.limits.get("max_session_s", "?"),
        )
        self._pacer_task = asyncio.create_task(self._pace_audio())

    async def close(self) -> None:
        self._closing = True
        if self._pacer_task is not None:
            self._pacer_task.cancel()
            try:
                await self._pacer_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._pacer_task = None
        if self._ws is not None and not self._ws.closed:
            try:
                await asyncio.wait_for(self._ws.close(), timeout=5)
            except (asyncio.TimeoutError, aiohttp.ClientError):
                pass
        if self._started_at is not None and self._ended_at is None:
            self._ended_at = time.monotonic()
            log.info("Live 3 session %s closed after %.1fs", self.session_id, self.billed_seconds)

    # -- wire -------------------------------------------------------------------

    async def _send(self, frame: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            raise DuplexError("Duplex session is not connected", code="not_connected")
        data = msgpack.packb(frame, use_bin_type=True)
        async with self._send_lock:  # the pacer and reply text share the socket
            await ws.send_bytes(data)

    async def _receive(self) -> dict[str, Any] | None:
        """Next decoded frame, or None once the socket is closed."""
        ws = self._ws
        if ws is None:
            return None
        while True:
            msg = await ws.receive()
            if msg.type == aiohttp.WSMsgType.BINARY:
                frame = msgpack.unpackb(msg.data, raw=False)
                if isinstance(frame, dict):
                    return frame
                log.warning("ignoring non-map Duplex frame: %r", type(frame))
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                return None
            # TEXT / PING / PONG: nothing in this protocol uses them

    def _close_error(self, context: str) -> DuplexError:
        code = self._ws.close_code if self._ws is not None else None
        reason = _CLOSE_REASONS.get(code or 0, "connection lost")
        return DuplexError(f"Fish Duplex session {context}: {reason} (close code {code})", close_code=code)

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Yield server frames until the session ends. Raises DuplexError if
        the server closed it abnormally; returns quietly after close()."""
        while True:
            frame = await self._receive()
            if frame is None:
                break
            yield frame
        if self._ended_at is None and self._started_at is not None:
            self._ended_at = time.monotonic()
        code = self._ws.close_code if self._ws is not None else None
        if not self._closing and code not in (None, 1000):
            raise self._close_error("ended")

    # -- caller audio -----------------------------------------------------------

    def feed_audio(self, pcm: bytes) -> None:
        """Queue caller PCM (s16le mono at input_rate). Safe before connect():
        audio queued while connecting is sent first once the session starts."""
        self._pending.extend(pcm)

    def clear_audio(self) -> None:
        self._pending.clear()

    async def _pace_audio(self) -> None:
        """Send queued caller audio as it arrives, and silence when there is
        none, so the server always sees a continuous real-time stream."""
        bytes_per_second = self._input_rate * 2
        min_frame = int(bytes_per_second * self.FRAME_SECONDS) & ~1
        max_frame = int(bytes_per_second * self.MAX_FRAME_SECONDS) & ~1
        loop = asyncio.get_running_loop()
        clock_start = loop.time()
        sent_seconds = 0.0
        next_tick = clock_start
        try:
            while True:
                next_tick += self.FRAME_SECONDS
                await asyncio.sleep(max(0.0, next_tick - loop.time()))

                while len(self._pending) >= min_frame:
                    size = min(len(self._pending), max_frame) & ~1
                    chunk = bytes(self._pending[:size])
                    del self._pending[:size]
                    await self._send({"type": "audio", "data": chunk})
                    sent_seconds += size / bytes_per_second

                behind = (loop.time() - clock_start) - sent_seconds
                if self._paused or not self._silence_fill:
                    # No fill while paused; re-anchor so resuming does not owe a burst
                    if behind > 0:
                        clock_start += behind
                    continue
                if behind > 2.0:
                    # The event loop stalled — do not replay the gap as silence
                    clock_start += behind - self.SILENCE_AFTER_SECONDS
                    behind = self.SILENCE_AFTER_SECONDS
                if behind >= self.SILENCE_AFTER_SECONDS:
                    owed = behind - self.SILENCE_AFTER_SECONDS / 2
                    while owed > 0:
                        size = min(int(owed * bytes_per_second), max_frame) & ~1
                        if size < min_frame:
                            break
                        await self._send({"type": "audio", "data": bytes(size)})
                        sent_seconds += size / bytes_per_second
                        owed -= size / bytes_per_second
        except asyncio.CancelledError:
            raise
        except (DuplexError, aiohttp.ClientError, ConnectionError) as exc:
            if not self._closing:
                log.warning("Duplex audio pacer stopped: %s", exc)

    # -- replies ----------------------------------------------------------------

    async def reply_text(
        self,
        reply_id: str,
        text: str,
        *,
        for_: str | None = None,
        flush: bool = False,
        last: bool = False,
    ) -> None:
        """Send reply text for Fish to speak. Text accumulates per reply_id;
        `flush` speaks what is buffered without ending the reply, `last`
        ends it. `for_` (first frame only) ties the reply to an eager_id or
        turn_id. A new reply_id pre-empts the one currently speaking."""
        frame: dict[str, Any] = {"type": "reply.text", "reply_id": reply_id, "text": text}
        if for_:
            frame["for"] = for_
        if flush:
            frame["flush"] = True
        if last:
            frame["last"] = True
        await self._send(frame)

    async def cancel_reply(self, reply_id: str) -> None:
        await self._send({"type": "reply.cancel", "reply_id": reply_id})

    async def pause_listening(self) -> None:
        """Mute caller input (idle timeout becomes 300 s). Still billed."""
        self._paused = True
        await self._send({"type": "listen.pause"})

    async def resume_listening(self) -> None:
        self._paused = False
        await self._send({"type": "listen.resume"})


def split_utf8(text: str, max_bytes: int) -> list[str]:
    """Split text into pieces of at most max_bytes UTF-8 bytes each, never
    inside a character (reply.text frames are capped at 4,096 bytes)."""
    pieces: list[str] = []
    current = ""
    size = 0
    for ch in text:
        ch_size = len(ch.encode("utf-8"))
        if size + ch_size > max_bytes and current:
            pieces.append(current)
            current, size = "", 0
        current += ch
        size += ch_size
    if current:
        pieces.append(current)
    return pieces


async def _smoke() -> None:
    import argparse
    from pathlib import Path

    import numpy as np

    from .audio import PcmAudio, build_wav_bytes, read_wav_file, resample_pcm
    from .config import load_config

    parser = argparse.ArgumentParser(description="Fish Duplex (Live 3) smoke test")
    parser.add_argument("--wav", required=True, help="caller audio (WAV, 16-bit mono)")
    parser.add_argument(
        "--text",
        default="Hello from the Live 3 smoke test. The round trip works.",
        help="reply text Fish should speak after the turn commits",
    )
    parser.add_argument("--output-rate", type=int, default=24000)
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args()

    cfg = load_config(require_xai_key=False)
    caller = read_wav_file(args.wav)
    if caller.width != 2 or caller.channels != 1:
        raise SystemExit("--wav must be 16-bit mono")
    caller = resample_pcm(caller, 16000)

    t0 = time.monotonic()

    def stamp() -> str:
        return f"[{time.monotonic() - t0:6.2f}s]"

    async with aiohttp.ClientSession() as http:
        session = FishDuplexSession(
            cfg, http, input_rate=16000, output_rate=args.output_rate, interim=True
        )
        await session.connect()
        print(stamp(), "session.started:", {k: v for k, v in session.started.items() if k != "seq"})

        async def play_caller() -> None:
            step = 640  # 20 ms at 16 kHz
            for i in range(0, len(caller.pcm), step):
                session.feed_audio(caller.pcm[i : i + step])
                await asyncio.sleep(0.02)
            print(stamp(), "caller audio finished; pacer now sends silence")

        feeder = asyncio.create_task(play_caller())
        reply_pcm = bytearray()
        audio_frames = audio_bytes = 0
        collecting = False
        reply_started_at = first_voiced_at = None
        try:
            async with asyncio.timeout(args.timeout):
                async for event in session.events():
                    kind = event.get("type")
                    if kind == "audio":
                        data = event.get("data") or b""
                        audio_frames += 1
                        audio_bytes += len(data)
                        if collecting:
                            reply_pcm.extend(data)
                            if first_voiced_at is None and data:
                                level = float(np.abs(np.frombuffer(data[: len(data) & ~1], dtype=np.int16)).mean())
                                if level > 100:
                                    first_voiced_at = time.monotonic()
                        continue
                    print(stamp(), kind, {k: v for k, v in event.items() if k not in ("type", "seq")})
                    if kind == "turn.committed" and event.get("kind", "turn") == "turn":
                        await session.reply_text(f"r-{event.get('turn_id')}", args.text, last=True)
                        collecting = True
                    elif kind == "reply.started":
                        reply_started_at = time.monotonic()
                    elif kind == "reply.done":
                        await asyncio.sleep(0.5)  # let trailing audio frames land
                        break
        except TimeoutError:
            print(stamp(), "timed out waiting for the reply")
        finally:
            feeder.cancel()
            await session.close()

    elapsed = session.billed_seconds
    out_seconds = audio_bytes / (session.output_rate * 2)
    print(
        f"\nserver audio: {audio_frames} frames, {out_seconds:.1f}s of PCM in "
        f"{elapsed:.1f}s of session ({out_seconds / elapsed:.2f}x real time)"
    )
    if reply_started_at and first_voiced_at:
        print(f"reply.started -> first voiced audio frame: {first_voiced_at - reply_started_at:+.2f}s")
    if reply_pcm:
        samples = np.abs(np.frombuffer(bytes(reply_pcm[: len(reply_pcm) & ~1]), dtype=np.int16))
        window = session.output_rate // 50
        levels = [float(samples[i : i + window].mean()) for i in range(0, len(samples) - window, window)]
        quiet = sorted(levels)[: max(1, len(levels) // 10)]
        print(
            f"reply window levels: min {min(levels):.1f}, quietest-10% mean "
            f"{sum(quiet) / len(quiet):.1f}, max {max(levels):.0f}"
        )
        out = Path("out")
        out.mkdir(exist_ok=True)
        path = out / "smoke_live3.wav"
        path.write_bytes(
            build_wav_bytes(PcmAudio(pcm=bytes(reply_pcm), rate=session.output_rate, width=2, channels=1))
        )
        print(f"Saved {len(reply_pcm):,} bytes of reply audio to {path}")
    print(f"Billed: {elapsed:.1f}s = ${elapsed / 3600:.5f}")


if __name__ == "__main__":
    asyncio.run(_smoke())
