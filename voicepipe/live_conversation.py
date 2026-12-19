"""Live 3 conversation core: Fish Duplex session + OpenClaw, transport-agnostic.

Fish Audio's Live 3 listens, decides when the caller's turn is over, and
speaks; OpenClaw stays the brain. This module is the glue between them and
knows nothing about where audio comes from or goes to — a transport (the
ESP32 bridge, the local mic/speaker client) feeds caller PCM in and receives
events through a LiveSink.

Per turn:
  turn.committed {text}  -> stream the text to OpenClaw
  OpenClaw text deltas   -> reply.text frames (Fish speaks as text arrives)
  audio frames           -> sink.on_audio (continuous, silence included)
  reply.interrupted      -> the caller talked over the reply: stop the agent
                            request, tell the sink to drop queued audio
  reply.progress         -> how much of the text has been voiced, and where
                            in the audio stream (for transports that play late)
  reply.done             -> metrics; remember what was actually heard

If the agent is slow to produce its first words (tool work), the configured
acknowledgment phrase is spoken first, on the same reply, so the wait is
never silent.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .config import Config, redact_text
from .fish_duplex import DuplexError, FishDuplexSession, split_utf8
from .metrics import LIVE3_PROVIDER, TurnMetrics, append_metrics, append_record, live3_session_record
from .openclaw_client import OpenClawClient

log = logging.getLogger("voicepipe.live")

# Speak the ack phrase if the agent has produced nothing after this long
ACK_DELAY_SECONDS = 1.5
# reply.text frames are capped at 4,096 bytes of text; stay clear of it
MAX_TEXT_BYTES = 3500
AGENT_FAILURE_PHRASE = "Sorry, I could not get an answer from the agent."
# A reply.progress event reports text that was voiced about this long before
# the event arrived (measured against the audio stream: 0.4-0.5 s). Allowing
# for a little less than that keeps "what was heard" on the cautious side.
PROGRESS_LAG_SECONDS = 0.4


class LiveSink:
    """Transport callbacks. Subclass and override what the transport needs;
    every method is awaited inline on the event loop, so keep them quick."""

    async def on_audio(self, pcm: bytes) -> None:
        """Agent audio: s16le mono at the session's output rate, continuous."""

    async def on_activity(self) -> None:
        """The caller is (probably) speaking — a turn is in progress."""

    async def on_turn_committed(self, turn_id: str, text: str) -> None:
        """The caller's turn is over; `text` is what they said."""

    async def on_reply_started(self, reply_id: str) -> None:
        """Fish started speaking this reply."""

    async def on_reply_text(self, reply_id: str, text: str) -> None:
        """The agent finished writing this reply; `text` is all of it. Only
        called for a reply whose turn has committed, after on_turn_committed."""

    async def on_interrupted(self, reply_id: str, by: str) -> None:
        """The reply was cut short ('caller', 'client' or 'replaced'):
        drop any of its audio that has not been played yet."""

    async def on_reply_done(self, reply_id: str, status: str, event: dict[str, Any]) -> None:
        """Fish finished with this reply (completed, interrupted, failed...)."""


@dataclass
class _Reply:
    reply_id: str
    turn_text: str  # what the caller said
    user_text: str  # what is sent to the agent (may carry an interruption note)
    for_: str | None = None  # eager_id while speculative
    # The interruption note this request was built with (None = there was none)
    heard_note: str | None = None
    eager_id: str | None = None
    turn_id: str | None = None  # the caller turn a speculative reply is for
    committed_at: float | None = None
    first_token_at: float | None = None
    started_at: float | None = None  # reply.started (first audio)
    text: str = ""  # the agent's reply so far (without the ack phrase)
    spoken: str = ""  # everything submitted to Fish for this reply, ack phrase included
    # Where the voicing of `spoken` had got to: (position in the output audio
    # stream, in bytes; characters voiced by then). From reply.progress/done.
    marks: list[tuple[int, int]] = field(default_factory=list)
    final_chars: int | None = None  # Fish completed the reply: characters voiced in all
    cut_noted: bool = False  # the transport has said how much of it was really played
    sent_any: bool = False
    ack_sent: bool = False
    task: asyncio.Task | None = None
    approved: asyncio.Event = field(default_factory=asyncio.Event)


class LiveConversation:
    def __init__(
        self,
        config: Config,
        http: aiohttp.ClientSession,
        sink: LiveSink,
        *,
        input_rate: int = 16000,
        output_rate: int | None = None,
        playback_delay_ms: int = 0,
        openclaw: OpenClawClient | None = None,
    ):
        self._cfg = config
        self._sink = sink
        self._openclaw = openclaw or OpenClawClient(config, http)
        self.session = FishDuplexSession(
            config,
            http,
            input_rate=input_rate,
            output_rate=output_rate,
            playback_delay_ms=playback_delay_ms,
            interim=True,  # interim transcripts double as "caller is speaking"
            eager=config.live3_eager,
        )
        self._reply: _Reply | None = None  # the committed turn's reply
        self._spec: _Reply | None = None  # speculative reply for a turn.eager
        # The last reply Fish finished with, kept until the next turn commits:
        # a transport that plays late may still cut its playback short.
        self._last: _Reply | None = None
        self._out_bytes = 0  # output audio received so far
        self._interrupt_seen: set[str] = set()
        # What the caller heard of a reply they cut off, to pass on with the
        # next turn. None = nothing to pass on; "" = they cut it off before
        # hearing any of it, which the agent needs to know just as much.
        self._heard_note: str | None = None
        self._turns = 0
        self._closed = False

    # -- lifecycle ------------------------------------------------------------

    async def connect(self) -> None:
        await self.session.connect()

    def feed_audio(self, pcm: bytes) -> None:
        self.session.feed_audio(pcm)

    @property
    def output_rate(self) -> int:
        return self.session.output_rate

    @property
    def ready(self) -> bool:
        """The Fish session is up: caller audio is being heard."""
        return self.session.ready

    @property
    def output_position(self) -> int:
        """Bytes of output audio received so far. The audio is one continuous
        stream from the start of the session, so this is a position in it;
        every on_audio call advances it by the length of its data."""
        return self._out_bytes

    @property
    def reply_active(self) -> bool:
        """A reply is being written or spoken for the current turn."""
        return self._reply is not None

    async def run(self) -> None:
        """Process session events until the session ends. Raises DuplexError
        if the server ended it abnormally."""
        try:
            async for event in self.session.events():
                await self._dispatch(event)
        finally:
            self._cancel_task(self._reply)
            self._cancel_task(self._spec)

    async def interrupt(self, *, played_to: int | None = None) -> None:
        """Stop the current reply from our side (e.g. the wake word was said
        again while the device was still speaking).

        played_to: for a transport that plays audio later than it arrives
        (the ESP32 bridge plays a whole piece at a time): the position in the
        output stream, as counted by `output_position`, up to which the caller
        really heard the audio. The agent is then told how much of its reply
        that was — also when Fish finished streaming the reply long ago, and
        instead of Fish's own figure, which is about what it has streamed.
        Leave it out when audio is played as it arrives: Fish's figure is
        right then, and a reply it has completed was heard in full."""
        if played_to is not None:
            self._note_playback_cut(self._reply or self._last, played_to)
        for reply in (self._reply, self._spec):
            if reply is None:
                continue
            self._cancel_task(reply)
            try:
                await self.session.cancel_reply(reply.reply_id)
            except DuplexError:
                pass
        self._spec = None

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_task(self._reply)
        self._cancel_task(self._spec)
        await self.session.close()
        if self.session.session_id:
            append_record(
                live3_session_record(self.session.session_id, self.session.billed_seconds, self._turns)
            )

    def _note_playback_cut(self, reply: _Reply | None, played_to: int) -> None:
        if reply is None or reply.committed_at is None or not reply.text.strip():
            return  # the agent wrote nothing that could have been half-heard
        chars = max((c for position, c in reply.marks if position <= played_to), default=0)
        if reply.final_chars is not None and chars >= reply.final_chars:
            return  # the whole reply had been played after all
        reply.cut_noted = True  # reply.done, if still to come, must not overrule this
        self._heard_note = self._heard_of_reply(reply, reply.spoken[:chars])
        log.info(
            "reply %s cut by the transport after %d of %d chars", reply.reply_id, chars, len(reply.spoken)
        )

    def _lag_bytes(self) -> int:
        return int(PROGRESS_LAG_SECONDS * self.session.output_rate) * 2

    @staticmethod
    def _cancel_task(reply: _Reply | None) -> None:
        if reply is not None and reply.task is not None and not reply.task.done():
            reply.task.cancel()

    # -- events -----------------------------------------------------------------

    async def _dispatch(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "audio":
            data = event.get("data")
            if data:
                self._out_bytes += len(data)
                await self._sink.on_audio(data)
        elif kind in ("turn.interim", "turn.speech_started"):
            await self._sink.on_activity()
        elif kind == "turn.eager":
            await self._sink.on_activity()
            if self._cfg.live3_eager:
                await self._on_eager(event)
        elif kind == "turn.resumed":
            await self._sink.on_activity()
            await self._on_resumed(event)
        elif kind == "turn.committed":
            await self._on_committed(event)
        elif kind == "turn.dropped":
            await self._on_dropped(event)
        elif kind == "reply.started":
            reply = self._find(event.get("reply_id"))
            if reply is not None and reply.started_at is None:
                reply.started_at = time.perf_counter()
            await self._sink.on_reply_started(str(event.get("reply_id")))
        elif kind == "reply.progress":
            reply = self._find(event.get("reply_id"))
            chars = event.get("spoken_chars")
            if reply is not None and isinstance(chars, int):
                reply.marks.append((self._out_bytes - self._lag_bytes(), chars))
        elif kind == "reply.interrupted":
            await self._on_interrupted(event)
        elif kind == "reply.done":
            await self._on_done(event)
        elif kind == "session.ending":
            log.warning("Live 3 session reaches its time limit in %ss", event.get("in_s"))
        elif kind == "error":
            message = f"Fish Duplex error {event.get('code')}: {event.get('message')}"
            if event.get("recoverable", True):
                log.warning(message)
            else:
                raise DuplexError(message, code=str(event.get("code", "")))
        else:
            log.debug("duplex event %s", kind)

    def _find(self, reply_id: Any) -> _Reply | None:
        for reply in (self._reply, self._spec):
            if reply is not None and reply.reply_id == reply_id:
                return reply
        return None

    async def _on_eager(self, event: dict[str, Any]) -> None:
        text = (event.get("text") or "").strip()
        eager_id = event.get("eager_id")
        if not text or not eager_id:
            return
        await self._drop_speculation()
        self._spec = self._start_reply(
            reply_id=f"r-{eager_id}", turn_text=text, for_=str(eager_id), eager_id=str(eager_id)
        )
        turn_id = event.get("turn_id")
        self._spec.turn_id = str(turn_id) if turn_id is not None else None

    async def _on_resumed(self, event: dict[str, Any]) -> None:
        if self._spec is not None and self._spec.eager_id == event.get("eager_id"):
            log.info("caller kept talking; dropping the speculative reply")
            await self._drop_speculation()

    async def _on_dropped(self, event: dict[str, Any]) -> None:
        """Fish decided the sound was not a caller turn after all (noise,
        echo, a filler). A turn.eager for the same sound may already have an
        agent request running; it must not go on to run tools and write
        history for a turn that never happened."""
        turn_id = event.get("turn_id")
        log.info("turn %s dropped (%s)", turn_id, event.get("reason"))
        if self._spec is not None and turn_id is not None and self._spec.turn_id == str(turn_id):
            log.info("dropping the speculative reply for the dropped turn")
            await self._drop_speculation()

    async def _drop_speculation(self) -> None:
        spec, self._spec = self._spec, None
        if spec is None:
            return
        self._cancel_task(spec)
        try:
            await self.session.cancel_reply(spec.reply_id)
        except DuplexError:
            pass

    async def _on_committed(self, event: dict[str, Any]) -> None:
        turn_id = str(event.get("turn_id"))
        text = (event.get("text") or "").strip()
        if event.get("kind", "turn") != "turn" or not text:
            if text:
                log.info("turn %s is an aside, not answering: %s", turn_id, redact_text(text))
            else:
                log.info("turn %s committed without text; ignoring", turn_id)
            # The turn is over and will not be answered, so neither will a
            # reply that was being prepared for it on a turn.eager.
            await self._drop_speculation()
            return
        log.info("caller: %s", redact_text(text))  # text only with LOG_TRANSCRIPTS=true
        self._turns += 1

        approved = event.get("approved_eager_id")
        spec = self._spec
        # The speculative request is only usable if it was told about any
        # pending interruption; one that started before the note existed
        # (the old reply's reply.done can land after turn.eager) is redone.
        reusable = (
            spec is not None
            and bool(approved)
            and spec.eager_id == approved
            and (self._heard_note is None or spec.heard_note == self._heard_note)
        )
        if reusable:
            # Fish releases the reply we were already preparing
            self._cancel_task(self._reply)
            self._reply, self._spec = self._spec, None
            self._reply.turn_text = text
            self._reply.committed_at = time.perf_counter()
            if not self._reply.sent_any:
                # The turn committed before the agent produced anything, so no
                # frame has carried `for` yet. Sending it now would submit the
                # text as a held speculative reply to an eager turn that is
                # already resolved; the Duplex guide says to omit it and send
                # the reply normally.
                self._reply.for_ = None
        else:
            await self._drop_speculation()
            # A new reply_id pre-empts whatever Fish is still speaking
            self._cancel_task(self._reply)
            self._reply = self._start_reply(reply_id=f"r-{turn_id}", turn_text=text)
            self._reply.committed_at = time.perf_counter()
        # Either way the request answering this turn carried the note, so it
        # is delivered. Only a committed turn consumes it: a speculation that
        # is dropped leaves it queued for the next attempt.
        self._heard_note = None
        self._last = None  # the previous reply is history now, whatever became of it
        reply = self._reply
        await self._sink.on_turn_committed(turn_id, text)
        # Released only now, so the sink always hears of the turn before it
        # hears of the reply to it (on_reply_text waits for this).
        reply.approved.set()

    def _start_reply(
        self, *, reply_id: str, turn_text: str, for_: str | None = None, eager_id: str | None = None
    ) -> _Reply:
        user_text = turn_text
        note = self._heard_note
        if note is not None:
            # OpenClaw keeps its own history, which holds the whole previous
            # reply even though the caller cut it off part-way. Speculative
            # requests carry this too; _on_committed decides when it is spent.
            heard = f'They heard only this much of it: "{note}"' if note else "They heard none of it."
            user_text = (
                "[Voice context: the user interrupted your previous spoken reply. "
                f"{heard}]\n{turn_text}"
            )
        reply = _Reply(
            reply_id=reply_id, turn_text=turn_text, user_text=user_text,
            for_=for_, eager_id=eager_id, heard_note=note,
        )
        reply.task = asyncio.create_task(self._stream_reply(reply))
        return reply

    def _system_suffix(self) -> str:
        """Fish's spoken-text rules for this session, phrased for the agent."""
        rules = self.session.text_rules
        parts: list[str] = []
        if rules.get("numbers") == "spoken":
            parts.append("Spell numbers out as spoken words.")
        avoid = [str(item).replace("_", " ") for item in rules.get("avoid") or []]
        if avoid:
            parts.append(f"Do not use these in your reply: {', '.join(avoid)}.")
        return " ".join(parts)

    async def _send_text(self, reply: _Reply, text: str, *, flush: bool = False, last: bool = False) -> None:
        for_ = reply.for_ if not reply.sent_any else None  # first frame only
        reply.sent_any = True
        reply.spoken += text
        await self.session.reply_text(reply.reply_id, text, for_=for_, flush=flush, last=last)

    async def _ack_later(self, reply: _Reply) -> None:
        """Cover a slow agent with the ack phrase — only once the turn is
        confirmed, and only if the agent still has not said anything."""
        await reply.approved.wait()
        await asyncio.sleep(ACK_DELAY_SECONDS)
        if reply.first_token_at is None and not reply.ack_sent:
            reply.ack_sent = True
            log.info("agent still thinking; speaking the ack phrase")
            await self._send_text(reply, self._cfg.bridge_ack_phrase.strip() + " ", flush=True)

    async def _stream_reply(self, reply: _Reply) -> None:
        ack_task = None
        if self._cfg.bridge_ack_phrase.strip():
            ack_task = asyncio.create_task(self._ack_later(reply))
        try:
            async for delta in self._openclaw.chat_stream(reply.user_text, self._system_suffix()):
                if reply.first_token_at is None:
                    reply.first_token_at = time.perf_counter()
                reply.text += delta
                for piece in split_utf8(delta, MAX_TEXT_BYTES):
                    await self._send_text(reply, piece)
            if not reply.text.strip():
                raise RuntimeError("OpenClaw returned an empty reply")
            await self._send_text(reply, "", last=True)
            # A fast agent can finish while the reply is still speculative.
            # Fish holds the text until the turn commits; the transport must
            # not hear of it before then either, because a reply dropped on
            # turn.resumed cannot be taken back. Dropping it cancels this task.
            await reply.approved.wait()
            await self._sink.on_reply_text(reply.reply_id, reply.text)
        except asyncio.CancelledError:
            raise
        except DuplexError as exc:
            log.warning("could not send reply text: %s", exc)
        except Exception:  # noqa: BLE001 — the agent failed; say so rather than go silent
            log.exception("OpenClaw request failed")
            try:
                await self._send_text(reply, " " + AGENT_FAILURE_PHRASE, last=True)
            except DuplexError:
                pass
        finally:
            if ack_task is not None:
                ack_task.cancel()

    async def _on_interrupted(self, event: dict[str, Any]) -> None:
        reply_id = str(event.get("reply_id"))
        by = str(event.get("by") or "caller")
        reply = self._find(reply_id)
        if reply is not None and by != "replaced":
            self._cancel_task(reply)  # stop paying the agent for words nobody will hear
        if reply_id in self._interrupt_seen:
            return  # the second (final) notice for the same cut
        self._interrupt_seen.add(reply_id)
        log.info("reply %s interrupted by %s", reply_id, by)
        await self._sink.on_interrupted(reply_id, by)

    async def _on_done(self, event: dict[str, Any]) -> None:
        reply_id = str(event.get("reply_id"))
        status = str(event.get("status") or "")
        heard = event.get("heard_text") or ""
        now = time.perf_counter()
        reply = self._find(reply_id)
        if reply is not None:
            self._cancel_task(reply)
            if reply is self._reply:
                self._reply = None
                self._last = reply
            else:
                self._spec = None
            # The receipt is the last and exact progress mark: this much text
            # was voiced, and the reply's audio ended at audio_end_ms.
            heard_chars = event.get("heard_chars")
            if not isinstance(heard_chars, int):
                heard_chars = len(heard)
            end_ms = event.get("audio_end_ms")
            end = int(end_ms * self.session.output_rate / 1000) * 2 if isinstance(end_ms, int) else self._out_bytes
            reply.marks.append((end, heard_chars))
            if status == "completed":
                reply.final_chars = heard_chars
            if reply.cut_noted:
                pass  # the transport already said how much was really played
            elif (
                status in ("interrupted", "partial")
                # "caller": they talked over it. "client": we cancelled it for
                # them (interrupt(), e.g. the wake word said again). Either
                # way the caller cut it short. A cancelled speculation is also
                # "client", but it was never committed and never played.
                and event.get("by") in ("caller", "client")
                and reply.committed_at is not None
                and reply.text.strip()
            ):
                # The agent wrote a reply the caller did not hear in full, and
                # its own history still holds all of it. An empty heard_text
                # is the extreme case, not a reason to say nothing. (If the
                # agent had written nothing yet there is nothing to correct.)
                self._heard_note = self._heard_of_reply(reply, heard)
            if reply.committed_at is not None:
                self._record_turn(reply, status, now)
        log.info("reply %s %s (heard %d chars)", reply_id, status, len(heard))
        await self._sink.on_reply_done(reply_id, status, event)

    def _heard_of_reply(self, reply: _Reply, heard: str) -> str:
        """The part of the agent's own reply the caller heard: Fish's
        heard_text without the bridge's ack phrase, which the agent never wrote."""
        heard = heard.strip()
        ack = self._cfg.bridge_ack_phrase.strip()
        if reply.ack_sent and ack:
            if heard.casefold().startswith(ack.casefold()):
                heard = heard[len(ack):].strip()
            elif ack.casefold().startswith(heard.casefold()):
                heard = ""  # cut off inside the ack phrase
        return heard

    def _record_turn(self, reply: _Reply, status: str, done_at: float) -> None:
        metrics = TurnMetrics(
            phase="live3",
            stt_provider=LIVE3_PROVIDER,
            tts_provider=LIVE3_PROVIDER,
            transcript=reply.turn_text,
            reply_chars=len(reply.text),
        )
        started = reply.started_at or done_at
        metrics.stages["commit to first audio"] = max(0.0, started - reply.committed_at)
        metrics.stages["speaking"] = max(0.0, done_at - started)
        metrics.extra["reply_status"] = status
        metrics.extra["ack_spoken"] = reply.ack_sent
        if reply.first_token_at is not None:
            metrics.extra["agent_first_token_seconds"] = round(
                max(0.0, reply.first_token_at - reply.committed_at), 4
            )
        append_metrics(metrics)
