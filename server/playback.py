"""What the device's media player reported for one announcement.

The bridge cannot hear the speaker. The only evidence that a clip was played
is the media player's state: it goes PLAYING when the audio starts and leaves
PLAYING when it is over. Time since the command was sent proves nothing (the
device may still be fetching the file), so "was it heard?" is answered from
this record and nothing else.
"""
from __future__ import annotations

from dataclasses import dataclass

# The player must have been PLAYING for at least this share of the clip's
# length. One that flips to PLAYING and straight back (a failed fetch or
# decode) has not played the clip, whatever its state says afterwards.
MIN_PLAYED_FRACTION = 0.5


@dataclass
class Playback:
    seconds: float  # length of the clip
    started_at: float | None = None  # the player reported PLAYING (time.monotonic)
    ended_at: float | None = None  # ...and then left PLAYING again
    failed: bool = False  # it never started, or wedged and had to be stopped

    @property
    def playing_seconds(self) -> float:
        if self.started_at is None or self.ended_at is None:
            return 0.0
        return self.ended_at - self.started_at

    @property
    def completed(self) -> bool:
        """The player started, ran for about the clip's length and stopped by
        itself: the clip was played. False while it is still pending."""
        return (
            not self.failed
            and self.ended_at is not None
            and self.playing_seconds >= self.seconds * MIN_PLAYED_FRACTION
        )
