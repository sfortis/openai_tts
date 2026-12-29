"""Decide which provider preset belongs to an endpoint address.

This module imports nothing from Home Assistant, so the rules can be
unit tested without a Home Assistant installation.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


def is_websocket_url(url: str | None) -> bool:
    """Return True when ``url`` is a WebSocket address.

    Only the Realtime engine can talk to one, whatever preset the entry
    was created with.
    """
    return (url or "").strip().lower().startswith(("ws://", "wss://"))


def _host(url: str | None) -> str:
    return (urlsplit(url or "").hostname or "").lower()


def provider_after_move(
    provider_key: str | None,
    presets: Mapping[str, Mapping[str, Any]],
    new_url: str,
) -> str | None:
    """Return the preset key an entry keeps when its address changes.

    ``None`` means that the preset no longer applies and the entry
    follows the new address instead.

    A hosted preset describes one address, so it is dropped when the
    entry moves away from it. The address of a self-hosted preset is only
    a suggestion, because every user runs the server somewhere else, so
    the preset stays. It changes only when the new address is the one
    another preset suggests, and it is dropped when the address belongs to
    a hosted provider or is a WebSocket address.
    """
    preset = presets.get(provider_key or "")
    if preset is None:
        return None
    own_url = preset.get("url")
    if not own_url or new_url == own_url:
        return provider_key
    if not preset.get("self_hosted") or is_websocket_url(new_url):
        return None
    for key, other in presets.items():
        if other.get("self_hosted") and other.get("url") == new_url:
            return key
    hosted = {
        _host(other.get("url"))
        for other in presets.values()
        if other.get("url") and not other.get("self_hosted")
    }
    return None if _host(new_url) in hosted else provider_key
