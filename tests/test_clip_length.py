"""Tests for the estimated clip length."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

import pytest
from clip_length import estimate_duration_ms


def test_never_zero_because_zero_means_failed():
    assert estimate_duration_ms("") > 0
    assert estimate_duration_ms("Hi") > 0


def test_grows_with_the_text_and_with_a_slow_speed():
    text = "The washing machine has finished. " * 5
    normal = estimate_duration_ms(text)
    assert 10_000 < normal < 20_000
    assert estimate_duration_ms(text, 2.0) == normal  # Some providers ignore it.
    assert estimate_duration_ms(text, 0.5) > normal


def test_chinese_takes_longer_per_character():
    assert estimate_duration_ms("洗衣机已经洗完了" * 7) > 13_000


@pytest.mark.parametrize("speed", [None, 0, -1, "fast"])
def test_unusable_speed_counts_as_normal(speed):
    assert estimate_duration_ms("Hello there", speed) == estimate_duration_ms("Hello there")
