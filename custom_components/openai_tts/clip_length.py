"""Estimate how long a text takes to speak.

Used when the finished clip could not be measured, for example because
``ffprobe`` is missing. The estimate errs on the long side, because
holding the volume a little too long is better than restoring it while
the announcement still plays. This module imports nothing from Home
Assistant.
"""
from __future__ import annotations

import unicodedata

# Speech in an alphabet runs at about 14 to 17 characters per second. A
# Chinese or Japanese character stands for a whole syllable or more.
_CHARS_PER_SECOND = 13.0
_WIDE_CHARS_PER_SECOND = 4.0
_BASE_MS = 1500


def estimate_duration_ms(text: str, speed: float | None = None) -> int:
    """Return an estimated clip length for ``text``, never zero.

    A speed above normal is ignored, because some providers accept the
    value and speak at normal speed.
    """
    try:
        factor = float(speed) if speed else 1.0
    except (TypeError, ValueError):
        factor = 1.0
    factor = min(factor, 1.0) if factor > 0 else 1.0
    text = text.strip()
    wide = sum(unicodedata.east_asian_width(char) in "WF" for char in text)
    seconds = (
        wide / _WIDE_CHARS_PER_SECOND + (len(text) - wide) / _CHARS_PER_SECOND
    )
    return int(_BASE_MS + seconds / factor * 1000)
