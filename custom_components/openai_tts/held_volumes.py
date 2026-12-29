"""Remember the real volume of a speaker while announcements change it.

Two announcements can overlap on one speaker when the first one takes
longer than the second one is willing to wait. The second then reads the
announcement volume of the first as the speaker's own level, and
restoring that made it permanent. This registry keeps the level from
before the first announcement until the last one has finished.

This module imports nothing from Home Assistant, so the rules can be
unit tested without a Home Assistant installation.
"""
from __future__ import annotations


class HeldVolumes:
    """The original level of every speaker that is not at it now."""

    def __init__(self) -> None:
        self._levels: dict[str, float] = {}
        self._holders: dict[str, int] = {}

    def original(self, entity_id: str, reported: float | None) -> float | None:
        """Return the level to restore later: the held one, or ``reported``."""
        return self._levels.get(entity_id, reported)

    def hold(self, entity_id: str, original: float) -> None:
        """Note that an announcement is about to change the level."""
        self._levels.setdefault(entity_id, original)
        self._holders[entity_id] = self._holders.get(entity_id, 0) + 1

    def is_held(self, entity_id: str) -> bool:
        """Return True while an announcement has changed the level."""
        return self._holders.get(entity_id, 0) > 0

    def is_shared(self, entity_id: str) -> bool:
        """Return True while more than one announcement holds the level."""
        return self._holders.get(entity_id, 0) > 1

    def release(self, entity_id: str) -> bool:
        """End one hold. Return True when no other announcement has one.

        The level itself stays known until ``forget``, so that a speaker
        that could not be restored is still restored later.
        """
        remaining = self._holders.get(entity_id, 0) - 1
        if remaining > 0:
            self._holders[entity_id] = remaining
            return False
        self._holders.pop(entity_id, None)
        return True

    def forget(self, entity_id: str) -> None:
        """Drop the level of a speaker that is back at it."""
        if not self.is_held(entity_id):
            self._levels.pop(entity_id, None)
