"""Tests for the preset an entry keeps when its address changes."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "openai_tts"))

from endpoint_rules import is_websocket_url, provider_after_move

PRESETS = {
    "openai": {"url": "https://api.openai.com/v1/audio/speech", "self_hosted": False},
    "groq": {"url": "https://api.groq.com/openai/v1/audio/speech", "self_hosted": False},
    "kokoro": {"url": "http://localhost:8880/v1/audio/speech", "self_hosted": True},
    "chatterbox": {"url": "http://localhost:8004/v1/audio/speech", "self_hosted": True},
    "realtime": {"url": "wss://api.openai.com/v1/realtime", "self_hosted": False},
    "custom": {"url": "", "self_hosted": False},
}


def _move(key, url):
    return provider_after_move(key, PRESETS, url)


def test_self_hosted_preset_survives_a_new_address():
    assert _move("kokoro", "http://192.168.1.50:8880/v1/audio/speech") == "kokoro"
    assert _move("kokoro", "https://tts.example.org/v1/audio/speech") == "kokoro"


def test_self_hosted_preset_is_dropped_on_a_hosted_provider():
    assert _move("kokoro", "https://api.groq.com/openai/v1/audio/speech") is None
    assert _move("kokoro", "wss://proxy.example.org/realtime") is None


def test_address_suggested_by_another_self_hosted_preset_selects_it():
    assert _move("kokoro", PRESETS["chatterbox"]["url"]) == "chatterbox"


def test_hosted_preset_is_dropped_when_the_entry_moves_away():
    assert _move("groq", "http://192.168.1.50:8880/v1/audio/speech") is None
    assert _move("openai", "wss://api.openai.com/v1/realtime") is None


def test_unchanged_address_custom_and_unknown_presets():
    assert _move("groq", PRESETS["groq"]["url"]) == "groq"
    assert _move("custom", "http://10.0.0.2/v1/audio/speech") == "custom"
    assert _move(None, "http://10.0.0.2/v1/audio/speech") is None
    assert _move("gone", "http://10.0.0.2/v1/audio/speech") is None


def test_websocket_addresses():
    assert is_websocket_url(" WSS://api.openai.com/v1/realtime")
    assert is_websocket_url("ws://10.0.0.2/realtime")
    assert not is_websocket_url("https://api.openai.com/v1/audio/speech")
    assert not is_websocket_url(None)
