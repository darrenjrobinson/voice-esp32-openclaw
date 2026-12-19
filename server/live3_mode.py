"""Live 3 mode for a stock-firmware ESPHome voice device (VOICE_MODE=live3).

Fish Audio's Live 3 replaces the VAD + STT + TTS stages: it decides when the
speaker has finished, transcribes, and speaks OpenClaw's reply. One Duplex
session is opened per conversation and reused for follow-up turns.

This is HALF-duplex, and that is a property of the device, not of Live 3:
stock ESPHome firmware closes the mic while the speaker plays and has no echo
cancellation, so you cannot talk over a reply. What the mode adds over the
classic pipeline is Live 3's turn detection and voice, and follow-up turns
that need no wake word.

Per conversation (wake word is on-device):
  device: pipeline start (+ mic audio)       -> open the Live 3 session
  bridge: RUN_START, STT_START               -> mic audio streams to Fish
  Fish:   turn.committed {text}
  bridge: STT_END {text}, INTENT_START, RUN_END   (mic closes, speaker freed)
  Fish:   reply audio, a continuous real-time stream
  bridge: cuts it at pauses, plays each piece as an announcement
  bridge: a short silent announcement with start_conversation=True
  device: pipeline start again, no wake word -> next turn, same session
  ...until nobody speaks for LIVE3_FOLLOWUP_SECONDS, then the session closes.

Saying the wake word between two pieces of a reply cuts the reply short and
starts listening — the only form of barge-in this firmware allows. The device
plays seconds behind what Fish has streamed (Fish has often finished the
whole reply by then), so the bridge keeps track of how far playback really
got and the agent is told how much of its reply was heard. Only pieces the
device's media player confirmed playing count (see server/playback.py).

This class is a collaborator of VoiceBridge and deliberately reuses its
device plumbing (`_event`, `_publish_pcm`, `_play_and_wait`, ...), so every
device quirk the bridge already handles stays handled in one place.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
from aioesphomeapi import VoiceAssistantEventType as VAEvent

from voicepipe.audio import PcmAudio, normalize_pcm, resample_pcm
from voicepipe.config import Config
from voicepipe.live_conversation import LiveConversation, LiveSink
from voicepipe.segmenter import SpeechSegmenter

from server.playback import Playback

if TYPE_CHECKING:
    from server.esphome_bridge import VoiceBridge

log = logging.getLogger("voicepipe.live3")

MIC_RATE = 16000  # ESPHome voice_assistant mic format: 16 kHz s16le mono
# Output rates the Duplex API can be asked for
DUPLEX_OUTPUT_RATES = (8000, 16000, 24000, 44100, 48000)
# Shortest first piece of a reply (fast first audio), and of later pieces
# (fewer announcements — each one costs the device a fetch and a decoder start)
FIRST_SEGMENT_SECONDS = 1.2
NEXT_SEGMENT_SECONDS = 2.5
# After reply.done, how long to wait for the tail of its audio to arrive
DRAIN_SECONDS = 1.5
# Live 3 audio is already at a healthy level; only ever a gentle boost
MAX_GAIN = 3.0
REOPEN_TIMEOUT_SECONDS = 10.0
REOPEN_CLIP_SECONDS = 0.3
# Do not start another turn this close to the session's hard time limit
SESSION_HEADROOM_SECONDS = 150.0


class Live3DeviceMode(LiveSink):
    def __init__(self, bridge: "VoiceBridge", config: Config, http: aiohttp.ClientSession):
        self._bridge = bridge
        self._cfg = config
        self._http = http
        self._conv: LiveConversation | None = None
        self._conv_task: asyncio.Task | None = None
        self._watchdog: asyncio.Task | None = None
        self._player: asyncio.Task | None = None
        self._listening = False  # device mic is open and streaming to Fish
        self._run_open = False  # RUN_START sent to the device without RUN_END yet
        self._deadline = 0.0  # listening ends if nothing is heard by then
        self._segmenter: SpeechSegmenter | None = None
        self._collecting = False  # reply audio is being cut and played
        self._finishing = False  # reply.done seen; waiting for its last audio
        self._done_at = 0.0
        # Playback progress, as positions in the session's output audio stream
        # (LiveConversation.output_position):
        self._played_to = 0  # the device is confirmed to have played up to here
        # The piece being announced right now: (where it ends, what the
        # device's media player has reported for it so far)
        self._in_flight: tuple[int, Playback] | None = None
        self._restarted = asyncio.Event()  # the device started a pipeline

    # -- device callbacks (called by VoiceBridge) ---------------------------------

    async def pipeline_started(self, wake_word_phrase: str | None) -> None:
        bridge = self._bridge
        self._restarted.set()
        if bridge._media_player_key is None:
            log.error("Live 3 mode needs a media player entity on the device; none found")
            bridge._event(
                VAEvent.VOICE_ASSISTANT_ERROR,
                {"code": "live3-no-media-player", "message": "device has no media player"},
            )
            bridge._event(VAEvent.VOICE_ASSISTANT_RUN_END)
            return

        if self._conv is not None and (self._collecting or self._conv.reply_active):
            log.info("wake word during a reply: stopping the reply")
            await self._stop_reply()

        conv = self._conv
        if conv is None:
            rate = bridge._tts_rate
            conv = self._conv = LiveConversation(
                self._cfg,
                self._http,
                self,
                input_rate=MIC_RATE,
                # Ask for the device's announcement rate so nothing is resampled
                output_rate=rate if rate in DUPLEX_OUTPUT_RATES else 24000,
            )
            self._conv_task = asyncio.create_task(self._run_conversation(conv))
            self._watchdog = asyncio.create_task(self._watch_listening(conv))
            log.info("Live 3 conversation opened (wake=%r)", wake_word_phrase)
        else:
            conv.session.clear_audio()
            if wake_word_phrase:
                log.info("listening again (wake=%r)", wake_word_phrase)
            else:
                log.info("listening for a follow-up (no wake word)")

        self._listening = True
        self._run_open = True
        self._touch()
        bridge._event(VAEvent.VOICE_ASSISTANT_RUN_START)
        bridge._event(VAEvent.VOICE_ASSISTANT_STT_START)

    def mic_audio(self, data: bytes) -> None:
        # Audio that arrives while the session is still connecting is queued
        # by the session and sent first, so the start of the request is kept.
        if self._listening and self._conv is not None:
            self._conv.feed_audio(data)

    async def pipeline_stopped(self, abort: bool) -> None:
        if abort:
            await self._finish("device aborted the run")

    async def shutdown(self) -> None:
        """The device connection dropped: nothing more can be sent to it."""
        self._run_open = False
        await self._finish("device disconnected")

    # -- conversation lifecycle -----------------------------------------------------

    def _touch(self) -> None:
        self._deadline = asyncio.get_running_loop().time() + self._cfg.live3_followup_seconds

    async def _run_conversation(self, conv: LiveConversation) -> None:
        error: Exception | None = None
        try:
            await conv.connect()
            if self._conv is conv and self._listening:
                # Only now can Fish hear the caller (audio queued while
                # connecting is sent first), so the silence window starts here.
                self._touch()
            await conv.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            error = exc
            log.error("Live 3 session failed: %s", exc)
        await self._finish("session ended", error=error, only=conv)

    async def _watch_listening(self, conv: LiveConversation) -> None:
        loop = asyncio.get_running_loop()
        while self._conv is conv:
            await asyncio.sleep(0.25)
            # Silence can only be judged once the session is up: until then no
            # turn event can arrive to show that someone is speaking. A slow
            # connect is bounded by connect()'s own timeout instead.
            if self._listening and conv.ready and loop.time() > self._deadline:
                await self._finish(
                    f"nothing heard for {self._cfg.live3_followup_seconds:.0f}s", only=conv
                )
                return

    async def _finish(
        self,
        reason: str,
        *,
        error: Exception | None = None,
        only: LiveConversation | None = None,
    ) -> None:
        """End the conversation: release the device, close the Fish session.
        Safe to call from any of the mode's own tasks, and more than once."""
        if only is not None and self._conv is not only:
            return
        conv, self._conv = self._conv, None
        if conv is None:
            return
        log.info("Live 3 conversation ended: %s", reason)
        self._listening = False
        self._collecting = False
        self._finishing = False
        current = asyncio.current_task()
        tasks = (self._watchdog, self._player, self._conv_task)
        self._watchdog = self._player = self._conv_task = None
        for task in tasks:
            if task is not None and task is not current and not task.done():
                task.cancel()
        if self._run_open:
            self._run_open = False
            try:
                if error is not None:
                    self._bridge._event(
                        VAEvent.VOICE_ASSISTANT_ERROR,
                        {"code": "live3-error", "message": str(error)},
                    )
                # RUN_END while the mic is streaming stops it and returns the
                # device to wake-word idle
                self._bridge._event(VAEvent.VOICE_ASSISTANT_RUN_END)
            except Exception:  # noqa: BLE001 — the device may already be gone
                log.debug("could not close the device run", exc_info=True)
        await conv.close()

    def _played_position(self) -> int:
        """How far into Fish's output stream the device is confirmed to have
        played: the end of the last piece its media player reported playing
        through, with every piece before it confirmed too. Never inferred
        from time passed or from nothing being left to play — an announcement
        can still be fetching long after its audio "should" be over."""
        if self._in_flight is not None:
            end, playback = self._in_flight
            if playback.completed:
                # The player has reported the end of this piece; the playback
                # task just has not got round to recording it.
                return end
        return self._played_to

    async def _stop_reply(self) -> None:
        played_to = self._played_position()
        self._in_flight = None
        self._collecting = False
        self._finishing = False
        player, self._player = self._player, None
        if player is not None and player is not asyncio.current_task() and not player.done():
            player.cancel()
        if self._segmenter is not None:
            self._segmenter.reset()
        if self._conv is not None:
            # With the playback position: Fish's own idea of what was heard is
            # what it has streamed, which the device may be far behind — and
            # Fish may have finished the reply altogether.
            await self._conv.interrupt(played_to=played_to)

    # -- LiveSink: events from the conversation ---------------------------------------

    async def on_activity(self) -> None:
        if self._listening:
            self._touch()  # someone is talking: keep listening

    async def on_turn_committed(self, turn_id: str, text: str) -> None:
        conv = self._conv
        if conv is None:
            return
        bridge = self._bridge
        self._listening = False
        conv.session.clear_audio()
        bridge._event(VAEvent.VOICE_ASSISTANT_STT_END, {"text": text})  # stops the mic
        bridge._event(VAEvent.VOICE_ASSISTANT_INTENT_START)
        if 0 < self._cfg.bridge_volume <= 1:
            # Separate command — volume combined with media_url is ignored
            bridge._api.media_player_command(bridge._media_player_key, volume=self._cfg.bridge_volume)
        # RUN_END must come BEFORE any playback: the voice-assistant run owns
        # the speaker, and announcements issued mid-run stall (see VoiceBridge).
        bridge._event(VAEvent.VOICE_ASSISTANT_RUN_END)
        self._run_open = False

        # Collect reply audio from here on. Starting fresh also discards any
        # backchannel ("mm-hmm") Live 3 voiced while the caller was talking —
        # the device could not have played it with its mic open.
        if self._player is not None and not self._player.done():
            self._player.cancel()
        segmenter = self._segmenter = SpeechSegmenter(conv.output_rate)
        self._collecting = True
        self._finishing = False
        # The segmenter is fed from here on, so its positions count from here
        base = self._played_to = conv.output_position
        self._in_flight = None
        self._player = asyncio.create_task(self._play_reply(conv, segmenter, base))

    async def on_audio(self, pcm: bytes) -> None:
        if not self._collecting or self._segmenter is None:
            return
        self._segmenter.feed(pcm)
        if self._finishing and self._segmenter.trailing_silence_seconds >= 0.3:
            self._segmenter.finish()

    async def on_reply_text(self, reply_id: str, text: str) -> None:
        # Same events the classic pipeline sends once the reply text is known
        # (after RUN_END, for the device's display).
        bridge = self._bridge
        bridge._event(VAEvent.VOICE_ASSISTANT_INTENT_END)
        bridge._event(VAEvent.VOICE_ASSISTANT_TTS_START, {"text": text})
        bridge._event(VAEvent.VOICE_ASSISTANT_TTS_END, {})

    async def on_reply_done(self, reply_id: str, status: str, event: dict[str, Any]) -> None:
        if not self._collecting or self._conv is None or self._conv.reply_active:
            return  # stopped by us, or an older reply that a newer one replaced
        self._finishing = True
        self._done_at = asyncio.get_running_loop().time()

    # -- playback ---------------------------------------------------------------------

    async def _play_reply(self, conv: LiveConversation, segmenter: SpeechSegmenter, base: int) -> None:
        """Play the reply as it arrives: pop each finished piece of speech and
        announce it. While one piece plays, the next accumulates. `base` is
        the output-stream position the segmenter started at."""
        bridge = self._bridge
        loop = asyncio.get_running_loop()
        count = 0
        intact = True  # every piece so far is confirmed played
        try:
            while True:
                segment = segmenter.pop(FIRST_SEGMENT_SECONDS if count == 0 else NEXT_SEGMENT_SECONDS)
                if segment is None:
                    if self._finishing:
                        if segmenter.exhausted:
                            break
                        if loop.time() - self._done_at > DRAIN_SECONDS:
                            segmenter.finish()  # the audio tail never came; play what there is
                            continue
                    await asyncio.sleep(0.05)
                    continue
                count += 1
                end = base + segmenter.popped_position
                pcm = PcmAudio(pcm=segment, rate=conv.output_rate, width=2, channels=1)
                if pcm.rate != bridge._tts_rate:
                    pcm = resample_pcm(pcm, bridge._tts_rate)
                url, seconds = bridge._publish_pcm(normalize_pcm(pcm, max_gain=MAX_GAIN))
                playback = Playback(seconds)
                self._in_flight = (end, playback) if intact else None
                played = await bridge._play_and_wait(
                    url, seconds, label=f"live3 segment {count}", playback=playback
                )
                self._in_flight = None
                if played and intact:
                    self._played_to = end
                elif intact:
                    # What was heard is a prefix of the reply. Once a piece is
                    # in doubt, later ones cannot extend it even if they play.
                    intact = False
                    log.warning(
                        "segment %d was not confirmed played; it and the rest of this "
                        "reply will not be counted as heard",
                        count,
                    )
            self._collecting = False
            self._finishing = False
            if count:
                log.info("reply played in %d segment(s)", count)
            else:
                log.warning("the reply produced no audio")
            await self._after_reply(conv)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Live 3 playback failed")
            await self._finish("playback failed", only=conv)

    async def _after_reply(self, conv: LiveConversation) -> None:
        if self._conv is not conv:
            return
        if not self._cfg.live3_followup:
            await self._finish("reply played (follow-ups disabled)", only=conv)
            return
        if not self._bridge._can_start_conversation:
            await self._finish("reply played (firmware cannot start a conversation)", only=conv)
            return
        limit = float(conv.session.limits.get("max_session_s") or 1800)
        if conv.session.billed_seconds > limit - SESSION_HEADROOM_SECONDS:
            await self._finish("reply played (session near its time limit)", only=conv)
            return
        if not await self._reopen_mic():
            log.warning(
                "the device did not reopen its mic; ending the conversation "
                "(set LIVE3_FOLLOWUP=false if this keeps happening)"
            )
            await self._finish("could not reopen the mic", only=conv)

    async def _reopen_mic(self) -> bool:
        """Ask the device to listen again without a wake word. The firmware
        only offers this as the tail of an announcement, so announce a short
        silent clip with start_conversation set."""
        import numpy as np

        bridge = self._bridge
        rate = bridge._tts_rate
        # One-LSB noise instead of pure zeros: inaudible, but it encodes to an
        # ordinary FLAC file instead of a ~130-byte one made of constant
        # frames, which is an edge case no device decoder needs to meet here.
        samples = np.random.default_rng(0).integers(-1, 2, int(rate * REOPEN_CLIP_SECONDS), dtype=np.int16)
        silence = PcmAudio(pcm=samples.tobytes(), rate=rate, width=2, channels=1)
        url, _ = bridge._publish_pcm(silence)
        self._restarted.clear()
        try:
            await bridge._ensure_player_idle()
            result = await bridge._api.send_voice_assistant_announcement_await_response(
                url, REOPEN_TIMEOUT_SECONDS, start_conversation=True
            )
            if not result.success:
                return False
            # The device starts the pipeline right after the announcement
            await asyncio.wait_for(self._restarted.wait(), timeout=5)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — timeout or connection error
            log.warning("start_conversation announcement failed: %r", exc)
            return False
