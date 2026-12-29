"""Tests for the original volume of overlapping announcements."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

from held_volumes import HeldVolumes

EID = "media_player.a"


def test_single_announcement():
    held = HeldVolumes()
    assert held.original(EID, 0.3) == 0.3
    held.hold(EID, 0.3)
    assert held.is_held(EID)
    assert held.release(EID) is True
    held.forget(EID)
    assert held.original(EID, 0.5) == 0.5


def test_overlap_keeps_the_first_original_until_the_last_release():
    held = HeldVolumes()
    held.hold(EID, 0.3)
    # The second announcement reads the raised level.
    original = held.original(EID, 0.6)
    assert original == 0.3
    held.hold(EID, original)
    assert held.is_shared(EID)
    assert held.release(EID) is False
    assert not held.is_shared(EID)
    held.forget(EID)  # Ignored, the second one still holds it.
    assert held.original(EID, 0.5) == 0.3
    assert held.release(EID) is True


def test_level_of_an_unavailable_speaker_stays_known():
    held = HeldVolumes()
    held.hold(EID, 0.3)
    assert held.release(EID) is True
    assert not held.is_held(EID)
    assert held.original(EID, 0.6) == 0.3


def test_release_without_hold_is_harmless():
    assert HeldVolumes().release(EID) is True
