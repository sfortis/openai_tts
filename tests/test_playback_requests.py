"""Tests for telling requested playback from a resumed queue."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

import pytest
from playback_requests import may_concern, starts_playback

OWN = ["media_player.a", "media_player.b"]


@pytest.mark.parametrize("service", ["play_media", "media_play", "select_source"])
def test_calls_that_start_playback(service):
    assert starts_playback(service, {})


def test_an_announcement_is_not_a_request():
    assert not starts_playback("play_media", {"announce": True})


@pytest.mark.parametrize("service", ["media_pause", "media_stop", "volume_set", "turn_on"])
def test_other_calls(service):
    assert not starts_playback(service, {})


def test_call_that_names_the_speaker():
    assert may_concern({"entity_id": "media_player.a"}, "media_player.a", OWN)
    assert may_concern(
        {"entity_id": "media_player.b, media_player.a"}, "media_player.a", OWN
    )


def test_resume_of_another_own_speaker_does_not_count():
    assert not may_concern({"entity_id": ["media_player.b"]}, "media_player.a", OWN)


def test_possible_group_or_area_counts():
    assert may_concern({"entity_id": "media_player.group"}, "media_player.a", OWN)
    assert may_concern({"area_id": "kitchen"}, "media_player.a", OWN)
