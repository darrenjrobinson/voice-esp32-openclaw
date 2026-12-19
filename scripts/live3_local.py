"""Talk to OpenClaw through Fish Audio Live 3 from this computer — full duplex.

Mic in, speaker out, both at once: you can talk over a reply and it stops.
This is what Live 3 does when the audio hardware allows it. The ESP32-S3-BOX-3
on stock firmware does not (see README, "Live 3 mode"), so this script is the
way to hear true duplex with your own agent today.

USE A HEADSET. There is no echo cancellation here: on open speakers the mic
hears the reply and Live 3 treats it as you interrupting.

Usage:
  python scripts/live3_local.py
  python scripts/live3_local.py --list-devices
  python scripts/live3_local.py --input-device 1 --output-device 3

Needs FISHAUDIO_API_KEY and the OPENCLAW_* settings in .env. Costs $1.00 per
session hour while it is running, silence included. Ctrl+C to stop.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import threading
from pathlib import Path
from typing import Any

import aiohttp
import sounddevice as sd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from voicepipe.config import load_config
from voicepipe.live_conversation import LiveConversation, LiveSink

MIC_RATE = 16000
MIC_BLOCK = 320  # 20 ms
# Speaker-side buffer: Fish recommends 240-300 ms, and is told this number so
# it can work out what you had actually heard when you interrupt
PLAYBACK_DELAY_MS = 260


class SpeakerBuffer:
    """Jitter buffer between the event loop (writer) and the audio callback
    (reader, on sounddevice's own thread)."""

    def __init__(self, rate: int, delay_ms: int):
        self._lock = threading.Lock()
        self._data = bytearray()
        self._prebuffer = int(rate * delay_ms / 1000) * 2
        self._ceiling = self._prebuffer + rate * 2  # never run more than 1 s late
        self._primed = False

    def write(self, pcm: bytes) -> None:
        with self._lock:
            self._data.extend(pcm)
            if len(self._data) > self._ceiling:
                del self._data[: len(self._data) - self._prebuffer]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._primed = False

    def read(self, size: int) -> bytes:
        with self._lock:
            if not self._primed:
                if len(self._data) < self._prebuffer:
                    return bytes(size)
                self._primed = True
            chunk = bytes(self._data[:size])
            del self._data[:size]
            if len(chunk) < size:  # ran dry: refill before playing again
                self._primed = False
                chunk += bytes(size - len(chunk))
            return chunk


class LocalSink(LiveSink):
    def __init__(self) -> None:
        self.speaker: SpeakerBuffer | None = None

    async def on_audio(self, pcm: bytes) -> None:
        if self.speaker is not None:
            self.speaker.write(pcm)

    async def on_turn_committed(self, turn_id: str, text: str) -> None:
        print(f"\nYou:   {text}")

    async def on_reply_text(self, reply_id: str, text: str) -> None:
        print(f"Agent: {text.strip()}")

    async def on_interrupted(self, reply_id: str, by: str) -> None:
        if self.speaker is not None:
            self.speaker.clear()  # stop at once — do not finish the sentence
        print(f"       (interrupted by {by})")

    async def on_reply_done(self, reply_id: str, status: str, event: dict[str, Any]) -> None:
        if status in ("interrupted", "partial"):
            print(f"       (you heard: {event.get('heard_text', '')!r})")


async def run(args: argparse.Namespace) -> None:
    cfg = load_config(require_xai_key=False)
    if not cfg.fishaudio_api_key:
        raise SystemExit("FISHAUDIO_API_KEY is not set.")
    loop = asyncio.get_running_loop()

    async with aiohttp.ClientSession() as http:
        sink = LocalSink()
        conv = LiveConversation(
            cfg,
            http,
            sink,
            input_rate=MIC_RATE,
            output_rate=args.output_rate,
            playback_delay_ms=PLAYBACK_DELAY_MS,
        )

        def mic_callback(indata, frames, time_info, status) -> None:
            loop.call_soon_threadsafe(conv.feed_audio, bytes(indata))

        def speaker_callback(outdata, frames, time_info, status) -> None:
            outdata[:] = sink.speaker.read(len(outdata))

        # Everything from connect() on sits inside the try: once the session
        # is open it is being billed, so it must be closed (and its cost
        # recorded) even if an audio device then fails to open.
        try:
            await conv.connect()
            sink.speaker = SpeakerBuffer(conv.output_rate, PLAYBACK_DELAY_MS)
            with contextlib.ExitStack() as audio:

                def open_stream(stream) -> None:
                    # Register the close as soon as the stream exists, before
                    # starting it: a failure starting this stream, or creating
                    # the next one, then still closes everything opened so far.
                    audio.callback(stream.close)
                    stream.start()

                open_stream(
                    sd.RawInputStream(
                        samplerate=MIC_RATE, channels=1, dtype="int16", blocksize=MIC_BLOCK,
                        device=args.input_device, callback=mic_callback,
                    )
                )
                open_stream(
                    sd.RawOutputStream(
                        samplerate=conv.output_rate, channels=1, dtype="int16",
                        device=args.output_device, callback=speaker_callback,
                    )
                )
                print("Live 3 is listening. Speak; talk over a reply to interrupt it. Ctrl+C to stop.")
                await conv.run()
                print("The session ended.")
        finally:
            await conv.close()
            seconds = conv.session.billed_seconds
            if seconds:
                print(f"\nSession: {seconds:.0f}s, about ${seconds / 3600:.4f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Full-duplex Live 3 + OpenClaw on this computer")
    parser.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    parser.add_argument("--input-device", type=int, default=None, help="microphone device index")
    parser.add_argument("--output-device", type=int, default=None, help="speaker device index")
    parser.add_argument("--output-rate", type=int, default=24000, help="reply audio sample rate")
    args = parser.parse_args()
    if args.list_devices:
        print(sd.query_devices())
        return
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
