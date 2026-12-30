"""Tests for the audio filter chain.

Every decision about whether ffmpeg runs at all, on the atomic and the
streaming path alike, comes from ``build_audio_filter``, so a mistake
here either filters audio nobody asked to change or silently drops a
gain the user set.
"""
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

from audio_filters import (
    GAIN_DB_MAX,
    GAIN_DB_MIN,
    LIGHT_LOUDNESS_FILTER,
    LOUDNESS_FILTER,
    NORMALIZE_LEVELS,
    build_audio_filter,
    clamp_gain_db,
    normalize_level,
    normalize_setting,
)


def test_nothing_to_apply_returns_none():
    """No filter means the provider's bytes are passed through untouched."""
    assert build_audio_filter(False, 0.0) is None
    assert build_audio_filter(False) is None


def test_normalisation_alone_is_unchanged():
    """A profile without a gain must sound exactly as it did before."""
    assert build_audio_filter(True, 0.0) == LOUDNESS_FILTER


def test_gain_comes_after_normalisation():
    """Placed first, dynaudnorm would level the gain away again."""
    chain = build_audio_filter(True, 6.0)
    assert chain is not None
    assert chain.startswith(LOUDNESS_FILTER + ",volume=6dB,")


def test_positive_gain_is_limited():
    chain = build_audio_filter(False, 6.0)
    assert chain is not None
    assert chain.startswith("volume=6dB,")
    assert "alimiter=" in chain
    # Without this alimiter scales its output back up to full scale.
    assert "level=disabled" in chain


def test_negative_gain_needs_no_limiter():
    assert build_audio_filter(False, -3.5) == "volume=-3.5dB"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 0.0),
        ("", 0.0),
        ("loud", 0.0),
        (math.nan, 0.0),
        ("4.5", 4.5),
        (99, GAIN_DB_MAX),
        (-99, GAIN_DB_MIN),
    ],
)
def test_clamp_gain_db(value, expected):
    """A missing or unreadable stored value counts as no gain."""
    assert clamp_gain_db(value) == expected


def test_out_of_range_gain_is_clamped_in_the_chain():
    assert build_audio_filter(False, 40).startswith(f"volume={GAIN_DB_MAX:g}dB,")


def test_the_levels_select_their_own_filter():
    assert build_audio_filter("off") is None
    assert build_audio_filter("light") == LIGHT_LOUDNESS_FILTER
    assert build_audio_filter("full") == LOUDNESS_FILTER


def test_the_light_level_has_no_compressor():
    assert "acompressor" not in LIGHT_LOUDNESS_FILTER


def test_the_gain_follows_the_light_level():
    assert build_audio_filter("light", 6.0).startswith(
        LIGHT_LOUDNESS_FILTER + ",volume=6dB,"
    )


def test_a_stored_switch_keeps_its_meaning():
    assert normalize_level(True) == "full"
    assert normalize_level(False) == "off"
    assert normalize_level(None) == "off"


def test_full_and_off_keep_the_stored_boolean():
    """A new spelling would change every cache key and bill again."""
    assert normalize_setting("full") is True
    assert normalize_setting("off") is False
    assert normalize_setting(True) is True
    assert normalize_setting(False) is False
    assert normalize_setting("light") == "light"


def test_every_level_survives_storing():
    for level in NORMALIZE_LEVELS:
        assert normalize_level(normalize_setting(level)) == level


def test_an_unknown_level_counts_as_the_old_switch():
    assert normalize_level("loud") == "full"
    assert normalize_level(" Light ") == "light"
