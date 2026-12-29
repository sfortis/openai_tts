"""Recognise a service call that asks a speaker to play something.

``volume_restore`` stops the playback that a platform resumes after an
announcement on a speaker that was silent before it. Playback that
someone asked for in the same moment looks the same in the state of the
speaker, so the service calls are what tells the two apart.

This module imports nothing from Home Assistant, so the rules can be
unit tested without a Home Assistant installation.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

# Matched by name in any domain, because Music Assistant and Sonos add
# their own actions next to those of ``media_player``.
_STARTING_SERVICES = frozenset({
    "media_next_track",
    "media_play",
    "media_play_pause",
    "media_previous_track",
    "play_media",
    "play_queue",
    "select_source",
    "transfer_queue",
})


def starts_playback(service: str, data: Mapping[str, Any]) -> bool:
    """Return True when the call starts playback that should go on.

    An announcement is a ``play_media`` call as well, and it is not a
    request for music.
    """
    return service in _STARTING_SERVICES and not data.get("announce")


def may_concern(
    data: Mapping[str, Any], entity_id: str, own_entities: Collection[str]
) -> bool:
    """Return True unless the call is certainly about other speakers.

    ``own_entities`` are the speakers of the announcement. Its own resume
    commands name only those, and so does a call that concerns another of
    its speakers. A call that names anything else may be aimed at a group
    that contains ``entity_id``, and a call without entity ids has an
    area, a device or a label as its target. Both count as a request,
    because stopping music that was asked for is worse than leaving a
    resumed queue playing.
    """
    targets = data.get("entity_id")
    if isinstance(targets, str):
        targets = [item.strip() for item in targets.split(",")]
    if not targets:
        return True
    return entity_id in targets or any(
        target not in own_entities for target in targets
    )
