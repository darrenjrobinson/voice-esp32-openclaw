"""Fish Audio API client: STT (POST /v1/asr) and TTS (POST /v1/tts).

API shapes (docs.fish.audio, 2026-07-31):
  - Auth is `Authorization: Bearer <api_key>` on every request; TTS also
    requires a `model` header (s1 | s2-pro | s2.1-pro | s2.1-pro-free) that
    ASR does not use.
  - TTS body: {text, reference_id, format, sample_rate, latency}.
    reference_id is the custom/cloned voice id. format="pcm" returns raw
    s16le mono at `sample_rate` with no header, chunked over HTTP — the same
    endpoint serves both streaming and batch callers, unlike ElevenLabs'
    separate /stream suffix.
  - ASR is multipart/form-data with an `audio` field; the response reports
    `text` and `duration` directly (no local-length fallback needed).
  - Pricing: $15/1M UTF-8 bytes for TTS (free on the s2.1-pro-free model),
    $0.36/audio hour for ASR (see voicepipe/metrics.py).

Smoke tests:
  python -m voicepipe.fishaudio_client --stt audio/test_query.wav
  python -m voicepipe.fishaudio_client --tts "Hello, I am Marvin."
"""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator

import aiohttp

from .audio import PcmAudio, StreamResampler, build_wav_bytes, resample_pcm
from .config import Config, redact_text
from .xai_client import STTResult, TTSResult

log = logging.getLogger("voicepipe.fishaudio")


class FishAudioClient:
    """Drop-in provider with the same stt/tts/tts_stream surface as XAIClient."""

    def __init__(self, config: Config, session: aiohttp.ClientSession):
        self._cfg = config
        self._session = session

    @property
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._cfg.fishaudio_api_key}"}

    async def stt(self, audio_bytes: bytes, filename: str = "query.wav") -> STTResult:
        form = aiohttp.FormData()
        form.add_field("audio", audio_bytes, filename=filename, content_type="audio/wav")
        if self._cfg.xai_tts_language and self._cfg.xai_tts_language != "auto":
            form.add_field("language", self._cfg.xai_tts_language)

        async with self._session.post(
            f"{self._cfg.fishaudio_base_url}/v1/asr",
            headers=self._headers,
            data=form,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(f"FishAudio STT HTTP {resp.status}: {body}")

        result = STTResult(
            text=body.get("text", ""),
            language=self._cfg.xai_tts_language,
            duration_seconds=float(body.get("duration", 0.0)),
            raw=body,
        )
        log.info("STT: %.1fs audio -> %s", result.duration_seconds, redact_text(result.text))
        return result

    async def _tts_request(self, text: str, voice: str | None, stream: bool) -> aiohttp.ClientResponse:
        """POST the synthesis request; one retry on 429 (FishAudio's rate
        limit is concurrency-based per pricing tier)."""
        payload = {
            "text": text,
            "format": "pcm",
            "sample_rate": self._cfg.fishaudio_output_rate,
            "latency": self._cfg.fishaudio_latency or ("balanced" if stream else "normal"),
        }
        reference_id = voice or self._cfg.fishaudio_voice_id
        if reference_id:  # omitted -> Fish Audio's default voice
            payload["reference_id"] = reference_id
        headers = {
            **self._headers,
            "model": self._cfg.fishaudio_tts_model,
            "Content-Type": "application/json",
        }
        for attempt in (1, 2):
            resp = await self._session.post(
                f"{self._cfg.fishaudio_base_url}/v1/tts",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=120),
            )
            if resp.status == 429 and attempt == 1:
                delay = float(resp.headers.get("Retry-After", 1) or 1)
                log.warning("FishAudio TTS 429; retrying in %.1fs", delay)
                resp.release()
                await asyncio.sleep(delay)
                continue
            if resp.status != 200:
                detail = await resp.text()
                resp.release()
                raise RuntimeError(f"FishAudio TTS HTTP {resp.status}: {detail}")
            return resp
        raise AssertionError("unreachable")

    async def tts_stream(
        self,
        text: str,
        codec: str = "pcm",
        sample_rate: int | None = None,
        voice: str | None = None,
    ) -> AsyncIterator[bytes]:
        """Streaming TTS — yields raw s16le mono PCM at the requested rate,
        resampling from FISHAUDIO_OUTPUT_RATE on the fly when they differ."""
        if codec != "pcm":
            raise ValueError(f"FishAudio streaming supports codec='pcm' only, not {codec!r}")
        target = sample_rate or self._cfg.tts_sample_rate
        source = self._cfg.fishaudio_output_rate
        resampler = StreamResampler(source, target) if source != target else None

        resp = await self._tts_request(text, voice, stream=True)
        total = 0
        try:
            async with resp:
                async for chunk in resp.content.iter_any():
                    out = resampler.feed(chunk) if resampler else chunk
                    if out:
                        total += len(out)
                        yield out
            if resampler:
                out = resampler.flush()
                if out:
                    total += len(out)
                    yield out
        finally:
            log.info("TTS stream: %d chars -> %d bytes (pcm @ %d Hz)", len(text), total, target)

    async def tts(
        self,
        text: str,
        codec: str = "wav",
        sample_rate: int | None = None,
        voice: str | None = None,
    ) -> TTSResult:
        target = sample_rate or self._cfg.tts_sample_rate
        source = self._cfg.fishaudio_output_rate

        resp = await self._tts_request(text, voice, stream=False)
        async with resp:
            raw = await resp.read()
        pcm = resample_pcm(PcmAudio(pcm=raw, rate=source, width=2, channels=1), target)

        if codec == "wav":
            audio, content_type = build_wav_bytes(pcm), "audio/wav"
        elif codec == "pcm":
            audio, content_type = pcm.pcm, "audio/L16"
        else:
            raise ValueError(f"FishAudio TTS supports codec 'wav' or 'pcm', not {codec!r}")

        result = TTSResult(
            audio=audio,
            content_type=content_type,
            duration_seconds=pcm.duration_seconds,
        )
        log.info(
            "TTS: %d chars -> %d bytes (%s, %.1fs)",
            len(text), len(result.audio), result.content_type, result.duration_seconds,
        )
        return result


async def _smoke() -> None:
    import argparse

    from .config import load_config

    parser = argparse.ArgumentParser(description="FishAudio client smoke test")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--stt", metavar="WAV", help="transcribe a WAV file")
    group.add_argument("--tts", metavar="TEXT", help="synthesize text to out/smoke_tts_fishaudio.wav")
    parser.add_argument("--rate", type=int, default=None, help="target sample rate (--tts)")
    args = parser.parse_args()

    cfg = load_config()
    async with aiohttp.ClientSession() as session:
        client = FishAudioClient(cfg, session)
        if args.stt:
            with open(args.stt, "rb") as f:
                result = await client.stt(f.read())
            print(f"Transcript ({result.duration_seconds:.1f}s): {result.text}")
        else:
            result = await client.tts(args.tts, sample_rate=args.rate)
            from pathlib import Path

            out = Path("out")
            out.mkdir(exist_ok=True)
            path = out / "smoke_tts_fishaudio.wav"
            path.write_bytes(result.audio)
            print(f"Saved {len(result.audio):,} bytes ({result.content_type}) to {path}")


if __name__ == "__main__":
    asyncio.run(_smoke())
