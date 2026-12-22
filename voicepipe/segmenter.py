"""Cut a continuous speech stream into playable segments at its pauses.

Live 3 streams reply audio as one continuous real-time PCM stream (digital
silence between and after replies). The ESP32-S3-BOX-3 cannot play a stream:
its media player needs a complete file per announcement. So the bridge cuts
the stream at natural pauses and plays each piece as its own announcement —
the streamed equivalent of the sentence chunking the classic pipeline does
on text.

The segmenter is pull-based so it balances itself: while one segment plays,
audio keeps accumulating, and the next pop() takes everything up to the most
recent pause. Short first segment (fast first audio), longer ones after.
"""
from __future__ import annotations


class SpeechSegmenter:
    def __init__(
        self,
        rate: int,
        *,
        window_seconds: float = 0.02,
        gap_seconds: float = 0.25,
        long_gap_seconds: float = 0.8,
        max_seconds: float = 10.0,
        silence_level: float = 40.0,
    ):
        """
        gap_seconds:      a pause this long is a place a segment may end
        long_gap_seconds: a pause this long releases even a short segment
                          (e.g. a brief acknowledgment before a long wait)
        max_seconds:      with no pause at all, force a cut at the quietest
                          recent moment once this much has accumulated
        silence_level:    mean |amplitude| (s16) below which a window is silent
        """
        self._rate = rate
        self._window_seconds = window_seconds
        self._window_bytes = int(rate * window_seconds) * 2
        self._gap_windows = max(2, round(gap_seconds / window_seconds))
        self._long_gap_seconds = long_gap_seconds
        self._max_windows = round(max_seconds / window_seconds)
        self._silence_level = silence_level

        self._carry = b""  # partial window awaiting more bytes
        self._windows: list[bytes] = []  # current segment so far (starts on speech)
        self._levels: list[float] = []  # mean |amplitude| per window
        self._ends: list[int] = []  # where each kept window ends in the fed stream
        self._position = 0  # bytes of the fed stream consumed so far
        self._popped_position = 0
        self._cut: int | None = None  # window index of the latest usable pause
        self._silent_run = 0  # consecutive silent windows at the stream head
        self._finished = False

    # -- input ----------------------------------------------------------------

    def feed(self, pcm: bytes) -> None:
        import numpy as np

        data = self._carry + pcm
        usable = len(data) - (len(data) % self._window_bytes)
        self._carry = data[usable:]
        for offset in range(0, usable, self._window_bytes):
            window = data[offset : offset + self._window_bytes]
            self._position += self._window_bytes
            level = float(np.abs(np.frombuffer(window, dtype=np.int16).astype(np.int32)).mean())
            if level >= self._silence_level:
                self._silent_run = 0
                self._keep(window, level)
                continue
            self._silent_run += 1
            if not self._windows:
                continue  # leading silence: nothing to play yet
            if self._silent_run <= self._gap_windows:
                # Keep the pause itself (up to one gap) so speech keeps its rhythm
                self._keep(window, level)
                if self._silent_run == self._gap_windows:
                    # Cut in the middle of the pause: half stays as this
                    # segment's tail, half is dropped as the next one's lead-in
                    self._cut = len(self._windows) - self._gap_windows // 2

    def _keep(self, window: bytes, level: float) -> None:
        self._windows.append(window)
        self._levels.append(level)
        self._ends.append(self._position)

    def finish(self) -> None:
        """No more speech belongs to this stretch: release what is left."""
        self._finished = True

    def reset(self) -> None:
        self._position += len(self._carry)  # discarded, but still part of the stream
        self._carry = b""
        self._windows.clear()
        self._levels.clear()
        self._ends.clear()
        self._cut = None
        self._silent_run = 0
        self._finished = False

    # -- output ---------------------------------------------------------------

    @property
    def buffered_seconds(self) -> float:
        return len(self._windows) * self._window_seconds

    @property
    def popped_position(self) -> int:
        """How far into the fed stream the segments handed out so far reach:
        the byte offset just after the last segment pop() returned (0 before
        the first). Lets a player relate "this segment has been played" to a
        position in the original stream."""
        return self._popped_position

    @property
    def trailing_silence_seconds(self) -> float:
        return self._silent_run * self._window_seconds

    @property
    def has_speech(self) -> bool:
        return any(level >= self._silence_level for level in self._levels)

    @property
    def exhausted(self) -> bool:
        """finish() was called and every segment has been popped."""
        return self._finished and not self.has_speech

    def pop(self, min_seconds: float = 1.5) -> bytes | None:
        """Return the next complete segment, or None if nothing is ready."""
        if not self.has_speech:
            if self._finished:
                self._windows.clear()
                self._levels.clear()
                self._ends.clear()
                self._cut = None
            return None

        if self._finished:
            return self._take(len(self._windows))

        if self._cut is not None:
            long_enough = self._cut * self._window_seconds >= min_seconds
            paused = self.trailing_silence_seconds >= self._long_gap_seconds
            if long_enough or paused:
                return self._take(self._cut)
            # A pause too early to use must not block the forced cut below:
            # if no later pause ever comes, that cut is the only way out.

        if len(self._windows) >= self._max_windows:
            # No pause in max_seconds of speech — cut at the quietest window
            # of the last two seconds rather than mid-word at the very end.
            lookback = round(2.0 / self._window_seconds)
            start = max(1, len(self._windows) - lookback)
            quietest = min(range(start, len(self._windows)), key=self._levels.__getitem__)
            return self._take(quietest)
        return None

    def _take(self, count: int) -> bytes:
        segment = b"".join(self._windows[:count])
        if count:
            self._popped_position = self._ends[count - 1]
        rest_windows = self._windows[count:]
        rest_levels = self._levels[count:]
        # The remainder must start on speech, like any other segment
        skip = 0
        while skip < len(rest_levels) and rest_levels[skip] < self._silence_level:
            skip += 1
        self._windows = rest_windows[skip:]
        self._levels = rest_levels[skip:]
        self._ends = self._ends[count + skip :]
        self._cut = None
        return segment
