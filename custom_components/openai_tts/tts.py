"""TTS entity for the OpenAI TTS integration.

The entity implements the streaming ``async_stream_tts_audio`` contract
introduced in HA 2025.7. The minimum supported version is 2026.9.1, the
oldest one this release was tested on (see ``hacs.json``). The legacy ``async_get_tts_audio`` contract is deliberately
absent: Home Assistant only falls back to it when an entity does not
override the streaming method, so on every supported version it was
unreachable code.

Audio bytes are validated against magic-byte signatures before they are
returned to Home Assistant, so a failed API call can never poison the HA
TTS cache (issue #64).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from functools import partial
from typing import Any, AsyncGenerator, AsyncIterable

from homeassistant.components.tts import (
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    Voice,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_loaded_integration
from homeassistant.util import slugify

from .api_health import OpenAITTSHealthTracker, health_tracker_for
from .audio_filters import (
    DEFAULT_GAIN_DB,
    build_audio_filter,
    clamp_gain_db,
    normalize_setting,
)
from .cache import MessageDurationCache
from .chimes import USER_CHIME_DIR, chime_path
from .clip_length import estimate_duration_ms
from .const import (
    CONF_API_KEY,
    CONF_AUDIO_FORMAT,
    CONF_CHIME_ENABLE,
    CONF_CHIME_SOUND,
    CONF_EXTRA_PAYLOAD,
    CONF_GAIN_DB,
    CONF_INSTRUCTIONS,
    CONF_MODEL,
    CONF_NORMALIZE_AUDIO,
    CONF_PLAYBACK_FORMAT,
    CONF_PROFILE_NAME,
    CONF_PROVIDER,
    CONF_REQUEST_TIMEOUT,
    CONF_SEND_VOICE,
    CONF_SPEED,
    CONF_SPLIT_COMPLETE,
    CONF_STREAM_AUDIO,
    CONF_STREAM_PIPELINING,
    CONF_URL,
    CONF_VOICE,
    DEFAULT_AUDIO_FORMAT,
    DEFAULT_SEND_VOICE,
    DEFAULT_STREAM_AUDIO,
    DOMAIN,
    ENGINE_REALTIME,
    OPTION_WHOLE_CLIP,
    PROVIDER_CUSTOM,
    PROVIDER_OPENAI,
    PROVIDER_PRESETS,
    SUPPORTED_LANGUAGES_WITH_REGIONS,
    UNIQUE_ID,
    effective_provider,
    is_openai_endpoint,
    preset_for,
    voice_may_be_omitted,
    voices_for_model,
)
from .entity_helpers import is_subentry, sanitize_profile_name
from .exceptions import (
    OpenAIAuthError,
    OpenAIInvalidResponseError,
    OpenAIQuotaExceededError,
    OpenAIRateLimitError,
    OpenAITTSError,
    OpenAIVoiceDeletedError,
)
from .loudness import can_filter_stream, filter_stream
from .openaitts_engine import OpenAITTSEngine
from .pcm_wav import delivery_format, pcm_as_wav, preferred_format
from .realtime_engine import OpenAIRealtimeEngine
from .repairs import create_voice_deleted_issue
from .streaming import (
    PIPELINEABLE_FORMATS,
    SELF_DESCRIBING_LENGTH_FORMATS,
    pipelined_audio_stream,
)
from .utils import (
    is_valid_audio,
    measure_audio_duration,
    process_audio,
    resolve_ffmpeg_paths,
)
from .voice_listing import CATALOGUE_TTL_S, async_fetch_voice_options

_LOGGER = logging.getLogger(__name__)

SUBENTRY_TYPE_PROFILE = "profile"
# Entities here never poll: the TTS entity is driven by service calls
# and the health tracker pushes its own updates. Declaring this keeps
# Home Assistant from serialising entity updates it does not need to.
PARALLEL_UPDATES = 0

STORAGE_VERSION = 1
STORAGE_KEY = "openai_tts_state"

# Stream as soon as we have anything to say. The previous 60-char floor
# was meant to avoid streaming overhead for trivially short clips, but in
# practice every TTS response (>= ~2s of audio) benefits from streaming -
# atomic mode adds 5+ seconds of silence before playback starts. We keep
# the threshold variable instead of removing the check so behaviour stays
# easy to tune from one place.
MIN_STREAMING_TEXT_LENGTH = 1

# How much longer than the engine the entity waits for a blocking request.
_BLOCKING_WAIT_MARGIN_S = 5


def _create_engine(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    voice: str,
    model: str,
    speed: float,
) -> OpenAITTSEngine | OpenAIRealtimeEngine:
    """Return the engine for the endpoint of ``config_entry``.

    The preset decides, and so does a WebSocket URL. Reconfiguring an
    entry to another URL drops its preset, for example when a Realtime
    entry is pointed at a proxy, and the speech engine cannot post to a
    ``wss://`` address. An entry without a provider and with an HTTP URL
    was created before the presets existed and uses the speech endpoint.
    """
    api_key = config_entry.data.get(CONF_API_KEY)
    url = config_entry.data.get(CONF_URL) or ""
    preset = preset_for(effective_provider(config_entry.data))
    if preset.get("engine") == ENGINE_REALTIME:
        return OpenAIRealtimeEngine(api_key, voice, model, speed, url, hass=hass)
    return OpenAITTSEngine(
        api_key, voice, model, speed, url,
        hass=hass,
        request_timeout=config_entry.data.get(CONF_REQUEST_TIMEOUT),
    )


def _resolve_health_tracker(
    hass: HomeAssistant, parent_entry_id: str | None
) -> OpenAITTSHealthTracker | None:
    """Look up the parent entry's health tracker, if it has one."""
    if not parent_entry_id:
        return None
    return health_tracker_for(
        hass.config_entries.async_get_entry(parent_entry_id)
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up OpenAI TTS entities for a config entry."""
    _LOGGER.debug("Setting up OpenAI TTS for config entry %s", config_entry.entry_id)

    entity_registry = er.async_get(hass)

    is_legacy = (
        (config_entry.data.get(CONF_MODEL) is not None
         or config_entry.data.get(CONF_VOICE) is not None)
        and (config_entry.version < 2
             or (config_entry.version == 2 and config_entry.minor_version < 1))
    )
    has_subentries = bool(getattr(config_entry, "subentries", None))

    if is_legacy:
        _LOGGER.info("Creating TTS entity for legacy entry: %s", config_entry.title)
        model = config_entry.options.get(CONF_MODEL, config_entry.data.get(CONF_MODEL))
        voice = config_entry.options.get(CONF_VOICE, config_entry.data.get(CONF_VOICE))
        speed = config_entry.options.get(CONF_SPEED, config_entry.data.get(CONF_SPEED, 1.0))

        engine = _create_engine(hass, config_entry, voice, model, speed)
        async_add_entities([OpenAITTSEntity(hass, config_entry, engine)])

    if not has_subentries:
        if not is_legacy:
            _LOGGER.info("Modern parent entry with no subentries; no entities created")
        return

    _LOGGER.info(
        "Processing %d subentries for %s entry %s",
        len(config_entry.subentries),
        "legacy" if is_legacy else "parent",
        config_entry.entry_id,
    )

    for subentry_id, subentry in config_entry.subentries.items():
        if getattr(subentry, "subentry_type", None) != SUBENTRY_TYPE_PROFILE:
            continue

        model = subentry.data.get(CONF_MODEL, "tts-1")
        voice = subentry.data.get(CONF_VOICE, "shimmer")
        speed = subentry.data.get(CONF_SPEED, 1.0)

        unique_id = subentry.data.get(UNIQUE_ID)
        if unique_id:
            existing = [
                eid for eid, entity in entity_registry.entities.items()
                if entity.unique_id == unique_id and entity.platform == DOMAIN
            ]
            if existing:
                _LOGGER.debug(
                    "Found %d existing entities with unique_id %s, will be replaced",
                    len(existing), unique_id,
                )

        engine = _create_engine(hass, config_entry, voice, model, speed)
        entity = OpenAITTSEntity(hass, subentry, engine, config_entry)
        async_add_entities([entity], config_subentry_id=subentry_id)


class OpenAITTSEntity(TextToSpeechEntity, RestoreEntity):
    """Home Assistant TTS entity backed by the OpenAI TTS API."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    # Attributes the recorder should not keep. The voice catalogue and
    # the ``current_*`` fields describe configuration, not history: the
    # catalogue is answered properly by ``async_get_supported_voices``,
    # and the ``current_*`` fields exist only so ``volume_restore`` can
    # rebuild a cache key from the live state machine, which never reads
    # history. ``failure_cache_size`` is a counter that changes with
    # almost every announcement, and it is that churn which made each
    # new attribute set carry another copy of everything else.
    #
    # ``media_duration`` is deliberately still recorded: the measured
    # length of what was spoken is the one value here worth charting.
    _unrecorded_attributes = frozenset({
        "available_voices",
        "failure_cache_size",
        "current_voice",
        "current_model",
        "current_speed",
        "current_instructions",
        "current_chime_enable",
        "current_chime_sound",
        "current_extra_payload",
    })

    def __init__(
        self,
        hass: HomeAssistant,
        config: ConfigEntry,
        engine: OpenAITTSEngine | OpenAIRealtimeEngine,
        parent_entry: ConfigEntry | None = None,
    ) -> None:
        self.hass = hass
        self._engine = engine
        self._config = config
        self._parent_entry = parent_entry

        self._attr_unique_id = config.data.get(UNIQUE_ID)
        if not self._attr_unique_id:
            import hashlib
            config_str = (
                f"{config.data.get(CONF_URL)}_{config.data.get(CONF_MODEL)}"
                f"_{config.data.get(CONF_VOICE)}"
            )
            self._attr_unique_id = hashlib.sha256(config_str.encode()).hexdigest()[:32]

        if hasattr(config, "subentry_id"):
            self._attr_config_entry_id = config.subentry_id
        elif hasattr(config, "entry_id"):
            self._attr_config_entry_id = config.entry_id
        else:
            self._attr_config_entry_id = parent_entry.entry_id if parent_entry else None

        self._configure_entity_id_and_name()

        # Last computed audio duration in ms. No longer used for restore
        # timing (volume_restore drives off speaker state events) but
        # kept as an extra_state_attribute for UI/debug visibility.
        self._last_duration_ms: int | None = None
        # Keyed on the unique id, not the entity id. The entity id here
        # is only this class's suggestion, which drifts from the
        # registered one and is not unique: two profiles whose names
        # reduce to the same fragment shared a single state file.
        self._store = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY}_{self._attr_unique_id}"
        )
        self._stored_data: dict = {}
        # Key the duration cache on ``unique_id`` (stable across user-initiated
        # entity renames), NOT ``entity_id`` (which is whatever the user has
        # in the registry and can drift from the profile-derived entity_id we
        # compute internally). volume_restore looks up by unique_id for the
        # same reason.
        self._duration_cache = MessageDurationCache(hass, self._attr_unique_id)

        # Voices reported by the backend, for providers that can list
        # them. ``None`` means nothing has been fetched yet, which is
        # different from an empty list.
        self._voice_catalogue: list[dict[str, str]] | None = None
        self._voice_catalogue_at: float = 0.0
        self._voice_refresh_running = False

        # The health tracker lives on the parent entry. Subentries inherit it
        # via parent_entry; legacy entries are their own parent.
        parent_entry_id = (
            parent_entry.entry_id if parent_entry is not None
            else getattr(config, "entry_id", None)
        )
        self._health_tracker = _resolve_health_tracker(hass, parent_entry_id)

        _LOGGER.info(
            "OpenAI TTS entity created: %s (engine speed: %s)",
            self.entity_id, self._engine._speed,
        )

    def _configure_entity_id_and_name(self) -> None:
        """Suggest the entity id and set the display name.

        Every branch produces a valid entity id. Home Assistant only
        takes the id as a suggestion, and it keeps whatever is already
        registered against this unique id, so the ids below are what a
        newly created entity gets, not a rename of an existing one.
        """
        if is_subentry(self._config):
            profile_name = self._config.data.get(CONF_PROFILE_NAME, "profile")
            safe = sanitize_profile_name(profile_name)
            self.entity_id = f"tts.openai_tts_{safe}" if safe else "tts.openai_tts"
            # The friendly name is the profile name alone. With
            # has_entity_name the entity name was appended to the device
            # name, giving "Mistral TTS OpenAI TTS Mistral TTS". A name of
            # None is not possible instead, because the tts component
            # refuses an engine without a name ("TTS engine name is not
            # set"), so the entity names itself.
            self._attr_has_entity_name = False
            self._attr_name = profile_name
            return

        model = self._config.data.get(CONF_MODEL)
        if model:
            # Model names are free text for self-hosted backends, so they
            # arrive with capitals and slashes in them ("XTTS-v2",
            # "Kokoro/v1.0"). Slugify for the same reason as the profile
            # name: the id Home Assistant derives is unchanged, the
            # invalid suggestion is not made.
            model_suffix = slugify(model.replace("-", "_").replace(".", "_"))
            self.entity_id = (
                f"tts.openai_tts_{model_suffix}" if model_suffix
                else "tts.openai_tts"
            )
            self._attr_name = f"OpenAI TTS ({model})"
            return

        self.entity_id = "tts.openai_tts"
        self._attr_name = "OpenAI TTS"

    def _legacy_store_key(self) -> str:
        """Reproduce the storage key this entity used before 3.9b1.

        The per-entity store was keyed on the entity id this class
        computed, which the two changes above alter for names that were
        not already valid. Migration reads this key once so a profile
        called "Living Room - Main" keeps the durations it had measured.
        Deliberately duplicates the old string building rather than
        calling the shared helpers, which no longer produce it.
        """
        if is_subentry(self._config):
            name = self._config.data.get(CONF_PROFILE_NAME, "profile")
            lowered = name.lower().replace(" ", "_").replace("-", "_")
            safe = "".join(c for c in lowered if c.isalnum() or c == "_")
            old_entity_id = f"tts.openai_tts_{safe}"
        else:
            model = self._config.data.get(CONF_MODEL)
            old_entity_id = (
                f"tts.openai_tts_{model.replace('-', '_').replace('.', '_')}"
                if model else "tts.openai_tts"
            )
        return f"{STORAGE_KEY}_{old_entity_id}"

    # --- Persistent state --------------------------------------------------

    @property
    def available(self) -> bool:
        """False while the API is refusing every request.

        The health tracker blocks on a revoked key or an exhausted
        quota, and every call made in that state fails before it
        reaches the provider. Reporting the entity as available
        throughout, which is what this used to do, left the user with a
        speaker that silently said nothing and a working-looking entity.

        The block ages out on its own, so availability comes back
        without a reload once the underlying problem is fixed.
        """
        tracker = self._health_tracker
        return tracker is None or not tracker.blocks_requests()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await self._restore_persisted_state()
        if self._supports_voice_listing():
            # In the background: a backend that takes the whole timeout
            # would otherwise hold up setup for every profile.
            self._schedule_voice_refresh()
        if self._health_tracker is not None:
            # Availability is derived from the tracker, so the entity has
            # to re-render when the tracker changes. Without this the
            # state only catches up on the next write from elsewhere.
            self.async_on_remove(
                self._health_tracker.async_add_listener(self.async_write_ha_state)
            )
        _LOGGER.info("TTS entity %s registered with Home Assistant", self.entity_id)

    async def async_will_remove_from_hass(self) -> None:
        _LOGGER.debug("TTS entity %s being removed from hass", self.entity_id)
        await self._save_persisted_state()
        await super().async_will_remove_from_hass()

    async def _restore_persisted_state(self) -> None:
        try:
            stored = await self._store.async_load()
            if not stored:
                stored = await self._adopt_legacy_store()
            if not stored:
                return
            self._stored_data = stored
            if "last_duration_ms" in stored:
                self._last_duration_ms = stored["last_duration_ms"]
                self.async_write_ha_state()
            if "message_duration_cache" in stored:
                self._duration_cache.restore(stored["message_duration_cache"])
        except Exception as e:
            _LOGGER.error("Failed to restore persisted state: %s", e)

    async def _adopt_legacy_store(self) -> dict | None:
        """Move state written under the old entity-id key, once.

        Runs only when the unique-id key holds nothing, which is true on
        the first start after the upgrade and on a genuinely new entity.
        The old file is removed after a successful copy so it does not
        sit in ``.storage`` forever.
        """
        legacy_key = self._legacy_store_key()
        if legacy_key == f"{STORAGE_KEY}_{self._attr_unique_id}":
            return None
        legacy_store = Store(self.hass, STORAGE_VERSION, legacy_key)
        try:
            stored = await legacy_store.async_load()
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Could not read %s: %s", legacy_key, err)
            return None
        if not stored:
            return None
        _LOGGER.info(
            "Migrating stored state for %s from %s to the unique-id key",
            self.entity_id, legacy_key,
        )
        await self._store.async_save(stored)
        try:
            await legacy_store.async_remove()
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Could not remove %s: %s", legacy_key, err)
        return stored

    async def _save_persisted_state(self) -> None:
        try:
            data = {
                "last_duration_ms": self._last_duration_ms,
                "last_updated": datetime.now().isoformat(),
                "message_duration_cache": self._duration_cache.snapshot,
            }
            await self._store.async_save(data)
        except Exception as e:
            _LOGGER.error("Failed to save persisted state: %s", e)

    # --- Entity properties -------------------------------------------------

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # NOTE: every ``current_*`` field below is part of the duration
        # cache key. volume_restore reads them when an option is omitted
        # from the service call so its lookup hash matches what tts.py
        # used at store time. Removing one breaks cache lookups and
        # forces fallback timing.
        return {
            "media_duration": self._last_duration_ms,
            "failure_cache_size": self._duration_cache.size,
            "available_voices": self._available_voice_ids(),
            "current_voice": self._get_config_value(CONF_VOICE) or self._engine._voice,
            "current_model": self._get_config_value(CONF_MODEL) or self._engine._model,
            "current_speed": self._get_config_value(CONF_SPEED) or self._engine._speed,
            "current_instructions": self._get_config_value(CONF_INSTRUCTIONS),
            "current_chime_enable": self._get_config_value(CONF_CHIME_ENABLE) or False,
            "current_chime_sound": self._get_config_value(CONF_CHIME_SOUND),
            "current_normalize_audio": normalize_setting(
                self._get_config_value(CONF_NORMALIZE_AUDIO, True)
            ),
            "current_gain_db": clamp_gain_db(
                self._get_config_value(CONF_GAIN_DB, DEFAULT_GAIN_DB)
            ),
            "current_extra_payload": self._get_config_value(CONF_EXTRA_PAYLOAD),
        }

    @property
    def default_language(self) -> str:
        return "en"

    @property
    def supported_languages(self) -> list[str]:
        return SUPPORTED_LANGUAGES_WITH_REGIONS

    def _available_voice_ids(self) -> list[str]:
        """Voice names for the attribute, matching what the entity offers.

        The same answer ``async_get_supported_voices`` gives, reduced to
        plain ids. It used to be the whole static table regardless of
        provider or model, so a profile on a self-hosted backend
        advertised thirteen OpenAI voices it could not speak, and a
        profile on ``tts-1`` advertised four its model rejects.
        """
        voices = self.async_get_supported_voices(self.default_language)
        return [voice.voice_id for voice in voices or []]

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """Return the voices to offer for this entity.

        This fills the voice dropdown Home Assistant shows for a TTS
        engine, on the voice assistant screens and in the developer
        tools. Home Assistant calls it synchronously, so it can only
        read what has already been fetched; the fetch runs in the
        background from ``async_added_to_hass`` and is refreshed from
        here once it has gone stale.

        Which answer is right depends on the provider. OpenAI publishes
        no voices endpoint, so its catalogue is the static table, and it
        is filtered by the profile's model because ``tts-1`` and
        ``tts-1-hd`` reject the newer voices. Everything else is asked
        directly, since a Mistral account's voices are cloned by its
        owner and a Kokoro server's are whatever is installed there.
        """
        if not self._supports_voice_listing():
            model = self._get_config_value(CONF_MODEL) or self._engine._model
            return [
                Voice(voice_id=name, name=name.capitalize())
                for name in voices_for_model(model)
            ]

        if self._voice_catalogue is None:
            # Nothing fetched yet. Offering the configured voice alone
            # beats an empty dropdown, and the background refresh will
            # fill it in.
            current = self._get_config_value(CONF_VOICE) or self._engine._voice
            return [Voice(voice_id=current, name=current)] if current else None

        if self.hass.loop.time() - self._voice_catalogue_at > CATALOGUE_TTL_S:
            self._schedule_voice_refresh()

        return [
            Voice(voice_id=option["value"], name=option["label"])
            for option in self._voice_catalogue
        ] or None

    def _supports_voice_listing(self) -> bool:
        """True when this profile's provider can be asked for its voices.

        Asking is the default. Only OpenAI opts out, and it does so
        because it demonstrably has no such endpoint.
        """
        provider = self._provider_key()
        if provider:
            return (
                preset_for(provider).get("supports_voice_listing", True) is not False
            )
        # No provider recorded, which is every entry created before the
        # presets existed. ``preset_for(None)`` answers OpenAI, so asking
        # it here would silence discovery for exactly the self-hosted
        # entries that need it. Decide by the endpoint instead, the same
        # way the config flow does when the key is missing.
        return not is_openai_endpoint(self._speech_url())

    def _speech_url(self) -> str | None:
        """The configured speech endpoint, from wherever it is stored."""
        parent = self._parent_entry or self._config
        return self._config.data.get(CONF_URL) or (
            parent.data.get(CONF_URL) if parent is not None else None
        )

    @callback
    def _schedule_voice_refresh(self) -> None:
        """Fetch the catalogue in the background, one fetch at a time."""
        if self._voice_refresh_running:
            return
        entry = self._parent_entry or self._config
        creator = getattr(entry, "async_create_background_task", None)
        if creator is None:
            return
        self._voice_refresh_running = True
        creator(
            self.hass,
            self._async_refresh_voice_catalogue(),
            f"openai_tts voice catalogue {self.entity_id}",
        )

    async def _async_refresh_voice_catalogue(self) -> None:
        """Ask the backend for its voices and remember the answer."""
        try:
            speech_url = self._speech_url()
            if not speech_url:
                return
            parent = self._parent_entry or self._config
            api_key = parent.data.get(CONF_API_KEY) if parent is not None else None
            provider = parent.data.get(CONF_PROVIDER) if parent is not None else None
            # OpenRouter's voices depend on the model, so the profile's
            # model goes along. Every other source ignores it.
            options = await async_fetch_voice_options(
                self.hass,
                speech_url,
                api_key,
                model=self._get_config_value(CONF_MODEL) or self._engine._model,
                source=preset_for(provider).get("catalogue_source"),
            )
            if options is None:
                # Keep whatever was there. A backend that is briefly
                # unreachable should not empty the dropdown.
                _LOGGER.debug(
                    "No voice catalogue from %s; keeping the %d cached",
                    speech_url, len(self._voice_catalogue or []),
                )
                return
            self._voice_catalogue = options
            self._voice_catalogue_at = self.hass.loop.time()
            _LOGGER.debug(
                "Voice catalogue for %s: %d voices", self.entity_id, len(options)
            )
        finally:
            self._voice_refresh_running = False

    @property
    def supported_options(self) -> list[str]:
        # ``preferred_format`` MUST be declared here even though we never
        # read it from service options ourselves: HA core only honours it
        # for URL extension and ffmpeg conversion when the entity claims
        # support for it (otherwise it is popped from options and the URL
        # defaults to .mp3, breaking opus/wav/etc. delivery to Cast).
        return [
            CONF_VOICE,
            CONF_MODEL,
            CONF_SPEED,
            CONF_CHIME_ENABLE,
            CONF_CHIME_SOUND,
            CONF_NORMALIZE_AUDIO,
            CONF_GAIN_DB,
            CONF_INSTRUCTIONS,
            CONF_EXTRA_PAYLOAD,
            CONF_AUDIO_FORMAT,
            OPTION_WHOLE_CLIP,
            "preferred_format",
        ]

    @property
    def default_options(self) -> dict[str, Any]:
        """Default option values that participate in the HA TTS cache key.

        Every key in here ends up in HA's TTS-cache hash, so anything
        that materially changes the produced audio MUST be listed -
        otherwise editing the profile (e.g. swapping
        ``instructions`` or ``extra_payload``) leaves stale cached
        audio playable for the same text.

        ``preferred_format`` is HA's own key (``ATTR_PREFERRED_FORMAT``):
        it controls both the proxy URL extension (``<token>.<ext>``) and
        the optional ffmpeg conversion before the audio reaches the
        media player. Without it the URL falls back to ``.mp3`` while
        we may be streaming opus / wav / etc., and Cast targets reject
        the content-type / extension mismatch.

        The profile's playback format sets it to another format when the
        player needs one, and Home Assistant then converts. With the
        default it names the delivered format, so the key and the audio
        stay as they were before the setting existed. A caller that
        passes its own ``preferred_format``, as a voice satellite does,
        overrides it.
        """
        audio_format = self._get_config_value(CONF_AUDIO_FORMAT, DEFAULT_AUDIO_FORMAT)
        options = {
            CONF_VOICE: self._get_config_value(CONF_VOICE) or self._engine._voice,
            CONF_MODEL: self._get_config_value(CONF_MODEL) or self._engine._model,
            CONF_SPEED: self._get_config_value(CONF_SPEED) or self._engine._speed,
            CONF_CHIME_ENABLE: self._get_config_value(CONF_CHIME_ENABLE, False),
            CONF_CHIME_SOUND: self._get_config_value(CONF_CHIME_SOUND, "threetone.mp3"),
            CONF_NORMALIZE_AUDIO: normalize_setting(
                self._get_config_value(CONF_NORMALIZE_AUDIO, True)
            ),
            CONF_INSTRUCTIONS: self._get_config_value(CONF_INSTRUCTIONS),
            CONF_EXTRA_PAYLOAD: self._get_config_value(CONF_EXTRA_PAYLOAD),
            CONF_AUDIO_FORMAT: audio_format,
            "preferred_format": preferred_format(
                audio_format, self._get_config_value(CONF_PLAYBACK_FORMAT)
            ),
        }
        # The gain joins the key only when it changes the audio. Home
        # Assistant hashes every key it is given, so listing a gain of
        # zero would give every profile a new key on the upgrade from
        # 3.9, and every message cached until then would be synthesised
        # and billed again.
        gain_db = clamp_gain_db(self._get_config_value(CONF_GAIN_DB, DEFAULT_GAIN_DB))
        if gain_db:
            options[CONF_GAIN_DB] = gain_db
        return options

    @property
    def device_info(self) -> dict[str, Any]:
        if is_subentry(self._config):
            device_unique_id = (
                self._config.data.get(UNIQUE_ID)
                or f"{self._config.data.get(CONF_PROFILE_NAME, 'profile')}"
                   f"_{self._config.data.get(CONF_MODEL, 'tts-1')}"
            )
        else:
            device_unique_id = (
                self._config.data.get(UNIQUE_ID)
                or self._config.data.get(CONF_URL, "openai_tts")
            )

        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, device_unique_id)},
            "manufacturer": self._provider_title_name(),
            "sw_version": str(async_get_loaded_integration(self.hass, DOMAIN).version),
        }

        if is_subentry(self._config):
            # The voice stays out of the name and the model. Mistral
            # voices are UUIDs, and the device was shown as
            # "Mistral TTS (voxtral-mini-tts-latest-e3596645-...)".
            info["name"] = self._config.data.get(CONF_PROFILE_NAME, "default")
            info["model"] = self._config.data.get(CONF_MODEL, "tts-1")
        else:
            info["name"] = "OpenAI TTS"
            info["model"] = self._config.data.get(CONF_MODEL, "TTS API")

        return info

    def _get_config_value(self, key: str, default: Any = None) -> Any:
        if is_subentry(self._config):
            return self._config.data.get(key, default)
        if hasattr(self._config, "options"):
            options_value = self._config.options.get(key)
            if options_value is not None:
                return options_value
        data_value = self._config.data.get(key)
        return data_value if data_value is not None else default

    def _provider_title_name(self) -> str:
        """Short provider name for the device, as used in entry titles.

        An entry without a recorded provider is named after its
        endpoint, the same way the config flow resolves it, instead of
        being called OpenAI whatever it points at.
        """
        provider = self._provider_key()
        if provider:
            return preset_for(provider)["title_name"]
        parent = self._parent_entry or self._config
        url = parent.data.get(CONF_URL) if parent is not None else None
        key = PROVIDER_OPENAI if is_openai_endpoint(url) else PROVIDER_CUSTOM
        return PROVIDER_PRESETS[key]["title_name"]

    def _provider_key(self) -> str | None:
        """The provider preset that applies to the parent entry, if any.

        Entries created before the presets existed have none, and
        ``preset_for(None)`` answers OpenAI, so callers that must not
        treat those entries as OpenAI check for ``None`` themselves.
        """
        parent = self._parent_entry or self._config
        return effective_provider(parent.data) if parent is not None else None

    # --- TTS generation ----------------------------------------------------

    async def _get_audio_duration(
        self, audio_data: bytes, audio_format: str | None = None
    ) -> int:
        """Return audio duration in milliseconds via ffprobe.

        The temporary file that ffprobe needs is written and deleted
        inside the executor along with the probe itself, so none of the
        three blocking steps runs on the event loop.
        """
        _, ffprobe = resolve_ffmpeg_paths(self.hass)
        duration_seconds = await self.hass.async_add_executor_job(
            partial(
                measure_audio_duration,
                audio_data,
                ffprobe=ffprobe,
                audio_format=audio_format,
            )
        )
        return int(duration_seconds * 1000)

    async def _measured_or_estimated_ms(
        self, text: str, audio: bytes, resolved: dict[str, Any] | None
    ) -> int:
        """Return the clip length to record, which is never zero.

        Zero is ``DURATION_FAILED_SENTINEL``. Recording it for a clip
        that could not be measured told ``openai_tts.say`` that nothing
        was generated, so it reported an error and restored the volume
        while the announcement was playing.
        """
        r = resolved or {}
        measured = await self._get_audio_duration(audio, r.get("audio_format"))
        if measured > 0:
            return measured
        estimate = estimate_duration_ms(text, r.get("speed"))
        _LOGGER.warning(
            "The length of the clip could not be measured, using an estimate "
            "of %d ms. Check that ffprobe is installed", estimate,
        )
        return estimate

    @staticmethod
    def _audio_filter(resolved: dict[str, Any]) -> str | None:
        """The ffmpeg filter chain this request needs, or ``None``.

        Every decision about filtering goes through here, on both the
        atomic and the streaming path, so the two cannot disagree about
        whether normalisation or a gain applies.
        """
        return build_audio_filter(
            resolved.get("normalize_audio"),
            resolved.get("gain_db", DEFAULT_GAIN_DB),
        )

    def _filter_blocks_streaming(
        self, options: dict, audio_format: str
    ) -> bool:
        """True when a filter is wanted that this format cannot take on a pipe.

        Such a request belongs on the atomic path, where the filter runs
        against a finished file.
        """
        return (
            self._audio_filter(self._resolve_options(options)) is not None
            and not can_filter_stream(audio_format)
        )

    def _will_filter_stream(
        self, resolved: dict[str, Any], audio_format: str
    ) -> bool:
        """Whether a filter chain goes in front of this stream."""
        return (
            self._audio_filter(resolved) is not None
            and can_filter_stream(audio_format)
        )

    def _apply_audio_filter(
        self,
        source: AsyncGenerator[bytes, None],
        resolved: dict[str, Any],
        audio_format: str,
    ) -> AsyncGenerator[bytes, None]:
        """Put the filter chain in front of a stream when one is needed.

        Returns ``source`` untouched when nothing is to be done, so
        callers can wrap unconditionally.
        """
        audio_filter = self._audio_filter(resolved)
        if audio_filter is None or not can_filter_stream(audio_format):
            return source
        ffmpeg_bin, _ = resolve_ffmpeg_paths(self.hass)
        return filter_stream(source, audio_format, ffmpeg_bin, audio_filter)

    def _can_use_streaming(
        self, text: str, options: dict, audio_format: str
    ) -> bool:
        # A chime has to be attached to finished audio, so it still
        # forces the atomic path. Normalisation and gain no longer do:
        # the filter chain runs on a pipe, for the formats
        # ``can_filter_stream`` accepts.
        if options.get(CONF_CHIME_ENABLE):
            return False
        if self._filter_blocks_streaming(options, audio_format):
            return False
        if audio_format in SELF_DESCRIBING_LENGTH_FORMATS:
            # The header would have to state a length that is not known
            # until the audio ends. The atomic path can go back and
            # correct it; a stream cannot.
            return False
        # Some backends (older self-hosted servers, pocket-tts variants
        # that don't speak chunked HTTP cleanly) deliver corrupted audio
        # via the streaming path even when a single blocking read works.
        # Turning this off per profile sends the request down the atomic
        # branch of ``async_stream_tts_audio``: one blocking fetch,
        # validate, then yield the whole clip.
        #
        # There is a preset flag for the same thing, kept because a
        # provider known to be broken should not need every user to
        # discover the switch. It is the profile setting that anyone can
        # actually reach.
        if not self._get_config_value(CONF_STREAM_AUDIO, DEFAULT_STREAM_AUDIO):
            return False
        if not preset_for(self._provider_key()).get("supports_streaming", True):
            return False
        return len(text) >= MIN_STREAMING_TEXT_LENGTH

    def _pipelining_allowed(self, options: dict, audio_format: str) -> bool:
        """True when this request may synthesise sentence by sentence.

        Deliberately does not look at the text: the whole point is to
        decide before the text has been read. Whether pipelining
        actually happens still depends on the text arriving gradually,
        which ``pipelined_audio_stream`` works out for itself. A plain
        ``openai_tts.say`` message reaches it as one chunk and collapses
        to a single request.
        """
        if not self._get_config_value(CONF_STREAM_PIPELINING):
            return False
        if not self._get_config_value(CONF_STREAM_AUDIO, DEFAULT_STREAM_AUDIO):
            # The same escape hatch ``_can_use_streaming`` honours. A
            # backend that hands back undecodable audio on a streamed
            # read does it here too, and pipelining reads it the same
            # way, so the switch has to cover both or it covers nothing.
            return False
        if audio_format not in PIPELINEABLE_FORMATS:
            # mp3 and friends would need several container headers in one
            # stream. See the note in streaming.py.
            _LOGGER.debug(
                "Pipelining is enabled but format %s cannot be joined; "
                "falling back to a single request", audio_format,
            )
            return False
        if options.get(CONF_CHIME_ENABLE):
            # A chime is attached to finished audio, so there is nothing
            # to gain from producing that audio in pieces.
            return False
        if self._filter_blocks_streaming(options, audio_format):
            # The filter chain itself streams, but not in every container.
            # A format it cannot filter on a pipe belongs on the atomic
            # path, where the filter runs against a finished file.
            return False
        return bool(
            preset_for(self._provider_key()).get("supports_streaming", True)
        )

    def _split_complete_allowed(self, options: dict) -> bool:
        """True when a reply that arrived complete is still split (#83).

        ``openai_tts.say`` marks its requests with ``OPTION_WHOLE_CLIP``
        on profiles that have the switch on, because its volume hold
        needs a clip whose length is recorded, and a split run records
        none.
        """
        if options.get(OPTION_WHOLE_CLIP):
            return False
        return bool(self._get_config_value(CONF_SPLIT_COMPLETE, False))

    async def _pipelined_stream(
        self,
        message_gen: AsyncIterable[str],
        resolved: dict[str, Any],
        audio_format: str,
        split_when_complete: bool = False,
    ) -> AsyncGenerator[bytes, None]:
        """Bridge the pipelining helper to this entity's engine.

        Whether a duration gets recorded depends on how the run went.

        When the text arrived complete and went out as one request, the
        emitted bytes are a whole clip and its duration is recorded
        exactly as the non-pipelined path does. That case matters more
        than it looks: ``openai_tts.say`` always lands there, and
        ``volume_restore`` waits up to a minute for that cache entry
        before falling back. Skipping the write cost the service call 77
        seconds instead of 9.

        When the reply was synthesised in pieces, no duration is
        written. The total was never known in one place, and a wrong
        figure would mis-size a volume hold, whereas a missing one makes
        the restorer fall back cleanly.
        """

        async def _synthesize(text: str) -> AsyncGenerator[bytes, None]:
            first = True
            async for chunk in self._engine.async_get_tts_stream(
                text=text,
                response_format=audio_format,
                voice=resolved["voice"],
                model=resolved["model"],
                speed=resolved["speed"],
                instructions=resolved["instructions"],
                extra_payload=resolved["extra_payload"],
                send_voice=resolved["send_voice"],
            ):
                if first:
                    # Same guard as the single-request path: a backend
                    # serving a JSON error body with HTTP 200 must not
                    # reach the cache (issue #64).
                    if not is_valid_audio(chunk, expected_format=audio_format):
                        raise OpenAIInvalidResponseError(
                            "First pipelined chunk is not valid audio"
                        )
                    first = False
                yield chunk

        def _spawn(coro: Any, name: str) -> Any:
            return self.hass.async_create_background_task(coro, name)

        stats: dict[str, Any] = {}
        collected: list[bytes] = []
        try:
            source = pipelined_audio_stream(
                message_gen, _synthesize, audio_format, _spawn, stats,
                split_when_complete=split_when_complete,
            )
            async for chunk in self._apply_audio_filter(
                source, resolved, audio_format
            ):
                collected.append(chunk)
                yield chunk
            if stats.get("requests") and not any(collected):
                # The same guard as in ``_stream_with_validation``. One
                # sentence without audio is let through, because the rest
                # of the reply is still worth hearing.
                raise OpenAIInvalidResponseError(
                    "The TTS server answered without any audio"
                )
        except OpenAITTSError as err:
            # Only the single request run has a message to key the cache
            # on, and it is set before synthesis starts, so it is already
            # there when this fires. That run is the one
            # ``openai_tts.say`` takes, and the sentinel is what stops
            # ``volume_restore`` holding the speaker for audio that is
            # never coming. A genuinely pipelined run has no single
            # message and nothing waiting on its duration.
            self._mark_failed_pipelined(stats, resolved)
            await self._handle_engine_error(err)
            raise
        except Exception as err:
            # Anything the engine did not raise itself, ffmpeg through
            # ``_apply_audio_filter`` most likely. Without this the health
            # sensor never hears about it.
            self._mark_failed_pipelined(stats, resolved)
            if self._health_tracker is not None:
                self._health_tracker.record_error(err)
            raise
        else:
            if self._health_tracker is not None:
                self._health_tracker.record_success()
            if stats.get("single_request") and collected:
                await self._record_duration(
                    stats.get("raw_text", ""), b"".join(collected), resolved
                )

    def _resolve_send_voice(self, opts: dict) -> bool:
        """Whether this request carries the ``voice`` key.

        The profile form offers the switch only on presets that can do
        without a voice, but a profile may still hold ``False`` from a
        provider it used before. Sending no voice to a provider that
        requires one fails every request, so the stored value is
        overruled there.
        """
        send_voice = (
            opts[CONF_SEND_VOICE]
            if CONF_SEND_VOICE in opts
            else self._get_config_value(CONF_SEND_VOICE, DEFAULT_SEND_VOICE)
        )
        if send_voice is False and not voice_may_be_omitted(self._provider_key()):
            _LOGGER.debug(
                "%s requires a voice, sending it although the profile "
                "says not to", self._provider_key(),
            )
            return True
        return bool(send_voice)

    def _resolve_options(self, options: dict | None) -> dict[str, Any]:
        """Merge service-call options with entity defaults."""
        opts = options or {}
        speed = opts.get(CONF_SPEED)
        if speed is None:
            speed = self._get_config_value(CONF_SPEED)
        if speed is None:
            speed = 1.0

        service_instructions = opts.get(CONF_INSTRUCTIONS)
        config_instructions = self._get_config_value(CONF_INSTRUCTIONS)
        instructions = (
            service_instructions
            if service_instructions is not None
            else config_instructions
        )

        # Booleans: only fall back to config when the option is *absent*,
        # so an explicit `False` from the service call wins over an `True`
        # in config (former bug: chime override was impossible to disable).
        chime_enable = (
            opts[CONF_CHIME_ENABLE]
            if CONF_CHIME_ENABLE in opts
            else (self._get_config_value(CONF_CHIME_ENABLE) or False)
        )
        normalize_audio = (
            opts[CONF_NORMALIZE_AUDIO]
            if CONF_NORMALIZE_AUDIO in opts
            else self._get_config_value(CONF_NORMALIZE_AUDIO, True)
        )
        gain_db = clamp_gain_db(
            opts[CONF_GAIN_DB]
            if CONF_GAIN_DB in opts
            else self._get_config_value(CONF_GAIN_DB, DEFAULT_GAIN_DB)
        )

        return {
            "voice": (
                opts.get(CONF_VOICE)
                or self._get_config_value(CONF_VOICE)
                or self._engine._voice
            ),
            "model": (
                opts.get(CONF_MODEL)
                or self._get_config_value(CONF_MODEL)
                or self._engine._model
            ),
            "speed": speed,
            "instructions": instructions,
            "extra_payload": (
                opts.get(CONF_EXTRA_PAYLOAD)
                or self._get_config_value(CONF_EXTRA_PAYLOAD)
            ),
            "chime_enable": chime_enable,
            "chime_sound": (
                opts.get(CONF_CHIME_SOUND)
                or self._get_config_value(CONF_CHIME_SOUND)
            ),
            "normalize_audio": normalize_audio,
            "gain_db": gain_db,
            "send_voice": self._resolve_send_voice(opts),
            "audio_format": (
                opts.get(CONF_AUDIO_FORMAT)
                or self._get_config_value(CONF_AUDIO_FORMAT)
                or DEFAULT_AUDIO_FORMAT
            ),
        }

    async def _engine_get_blocking(
        self, text: str, resolved: dict[str, Any]
    ) -> bytes:
        """Run the blocking engine in an executor and return the raw audio.

        The whole HTTP body is read INSIDE the executor (the engine no
        longer offers a lazy variant), so the event loop never blocks
        on socket I/O.
        """
        audio_task = self.hass.async_add_executor_job(
            partial(
                self._engine.get_tts,
                text,
                speed=resolved["speed"],
                voice=resolved["voice"],
                model=resolved["model"],
                instructions=resolved["instructions"],
                extra_payload=resolved["extra_payload"],
                send_voice=resolved["send_voice"],
                response_format=resolved.get("audio_format", DEFAULT_AUDIO_FORMAT),
            )
        )
        audio_response = await asyncio.wait_for(
            audio_task,
            # A little longer than the engine's own limit, so that the
            # engine reports the timeout as a network error. With equal
            # limits this wait could end first, and the failure was then
            # recorded as an unknown error.
            timeout=self._engine.blocking_timeout_s(text)
            + _BLOCKING_WAIT_MARGIN_S,
        )

        if not audio_response or not audio_response.content:
            raise OpenAIInvalidResponseError("Empty audio response")
        return audio_response.content

    async def _maybe_post_process(
        self, audio_data: bytes, resolved: dict[str, Any]
    ) -> bytes:
        """Apply the chime and the filter chain, and repair a declared length.

        When there is nothing to apply the engine bytes are returned
        unchanged, and delivery is left to the streaming path or to
        Home Assistant's own ``preferred_format`` layer.

        Formats that state a total length in a header are the exception.
        A provider producing one as a stream cannot know that length, so
        it writes a placeholder: wav writes 0xFFFFFFFF, flac writes zero
        samples. Lenient decoders ignore the field, strict ones believe
        it, and the same clip then reads as 1.1 seconds under ffmpeg and
        as 89478 seconds under a decoder that honours the header. That
        is the difference between an announcement that plays on Chrome
        and one that does not on Safari or iOS (issue #68).

        Here the whole clip is in hand, so ffmpeg can write the real
        length. It costs a transcode, on the two formats nobody picks
        for speed.
        """
        chime_enable = resolved["chime_enable"]
        audio_filter = self._audio_filter(resolved)
        requested_format = resolved.get("audio_format", DEFAULT_AUDIO_FORMAT)
        repair_length = requested_format in SELF_DESCRIBING_LENGTH_FORMATS

        if not (chime_enable or audio_filter or repair_length):
            return audio_data

        chime_file = None
        if chime_enable and resolved["chime_sound"]:
            chime_file = await self.hass.async_add_executor_job(
                chime_path,
                resolved["chime_sound"],
                self.hass.config.path(USER_CHIME_DIR),
            )
            if chime_file is None:
                _LOGGER.warning(
                    "Chime %r not found in %s or among the built-in sounds",
                    resolved["chime_sound"],
                    self.hass.config.path(USER_CHIME_DIR),
                )

        _, processed_audio, _ = await process_audio(
            self.hass,
            audio_data,
            chime_enabled=chime_enable,
            chime_path=chime_file,
            audio_filter=audio_filter,
            input_format=requested_format,
        )
        if not processed_audio:
            _LOGGER.warning("Audio processing failed, using original audio")
            return audio_data
        return processed_audio

    async def _record_duration(
        self,
        message: str,
        audio_data: bytes,
        resolved: dict[str, Any] | None = None,
    ) -> int:
        duration_ms = await self._measured_or_estimated_ms(
            message, audio_data, resolved
        )
        self._last_duration_ms = duration_ms
        # Persist measured duration so volume_restore can look it up
        # even on subsequent HA-cache hits where the engine doesn't run.
        r = resolved or {}
        self._duration_cache.store_duration(
            message, duration_ms,
            voice=r.get("voice"), model=r.get("model"), speed=r.get("speed"),
            instructions=r.get("instructions"),
            chime=r.get("chime_enable"), chime_sound=r.get("chime_sound"),
            extra_payload=r.get("extra_payload"),
        )
        self.async_write_ha_state()
        await self._save_persisted_state()
        if self._health_tracker is not None:
            self._health_tracker.record_success()
        return duration_ms

    def _mark_failed_with_resolved(
        self,
        message: str,
        resolved: dict[str, Any] | None,
    ) -> None:
        """Stamp a failure sentinel on the cache key derived from ``resolved``."""
        r = resolved or {}
        self._duration_cache.mark_failed(
            message,
            voice=r.get("voice"), model=r.get("model"), speed=r.get("speed"),
            instructions=r.get("instructions"),
            chime=r.get("chime_enable"), chime_sound=r.get("chime_sound"),
            extra_payload=r.get("extra_payload"),
        )

    def _clear_failure_sentinel(
        self,
        message: str,
        resolved: dict[str, Any] | None,
    ) -> None:
        """Drop any stale failure sentinel for the given resolved key.

        Called at the START of every engine invocation so a retry
        doesn't inherit the previous attempt's failure flag.
        """
        r = resolved or {}
        self._duration_cache.clear_failure(
            message,
            voice=r.get("voice"), model=r.get("model"), speed=r.get("speed"),
            instructions=r.get("instructions"),
            chime=r.get("chime_enable"), chime_sound=r.get("chime_sound"),
            extra_payload=r.get("extra_payload"),
        )

    def _mark_failed_pipelined(
        self,
        stats: dict[str, Any],
        resolved: dict[str, Any] | None,
    ) -> None:
        """Stamp a failure sentinel for a pipelined run, when it has a key.

        ``raw_text`` is only present when the whole text went out as one
        request. A run that really was split has no single message to
        hash, so there is nothing to mark and nothing waiting on it.
        """
        raw_text = stats.get("raw_text") or ""
        if raw_text:
            self._mark_failed_with_resolved(raw_text, resolved)

    def _record_failure(
        self,
        message: str,
        error: BaseException,
        resolved: dict[str, Any] | None = None,
    ) -> None:
        """Centralised bookkeeping for any TTS failure path.

        Marks the message as failed so volume_restore skips the playback
        wait (no audio is coming) AND surfaces the error to the health
        tracker so the API-status sensor reflects reality.
        """
        self._mark_failed_with_resolved(message, resolved)
        if self._health_tracker is not None:
            self._health_tracker.record_error(error)

    async def _handle_engine_error(self, err: BaseException) -> None:
        """Translate engine errors into the right HA-side reaction."""
        if self._health_tracker is not None:
            self._health_tracker.record_error(err)
        if isinstance(err, OpenAIAuthError):
            _LOGGER.error(
                "OpenAI TTS auth failed for %s, asking the user to "
                "reauthenticate: %s",
                self.entity_id, err,
            )
            self._start_reauth()
            return
        if isinstance(err, OpenAIVoiceDeletedError):
            self._raise_voice_deleted_repair(err)
            return
        if isinstance(err, OpenAIQuotaExceededError):
            _LOGGER.error(
                "OpenAI TTS quota exhausted for %s: %s. "
                "Returning no audio so HA will NOT cache; cached entries are unaffected.",
                self.entity_id, err,
            )
            return
        if isinstance(err, OpenAIRateLimitError):
            _LOGGER.warning(
                "OpenAI TTS rate-limited for %s: %s", self.entity_id, err
            )
            return
        if isinstance(err, OpenAITTSError):
            _LOGGER.error("OpenAI TTS error for %s: %s", self.entity_id, err)
            return

    def _start_reauth(self) -> None:
        """Ask Home Assistant to show the reauthentication card.

        This used to raise ``ConfigEntryAuthFailed`` instead. Home
        Assistant only turns that exception into a reauth flow when it
        comes out of entry setup or a coordinator refresh, never from an
        entity method, so on a revoked key the user saw a raw exception
        out of ``tts.speak`` and the whole reauth step in the config flow
        was unreachable.

        The flow is started on the entry that actually holds the
        credentials. For a profile that is a subentry, that is its
        parent. Starting a flow while one is already in progress is a
        no-op in Home Assistant, so a burst of failed announcements
        produces a single card.
        """
        entry = self._parent_entry or self._config
        starter = getattr(entry, "async_start_reauth", None)
        if starter is None:
            # A subentry with no parent recorded. Nothing here can carry
            # a reauth flow, so the error has already been logged and
            # the health tracker has it.
            _LOGGER.debug(
                "No config entry available to start reauth for %s",
                self.entity_id,
            )
            return
        starter(self.hass)

    def _raise_voice_deleted_repair(self, err: "OpenAIVoiceDeletedError") -> None:
        """Surface a Repairs panel issue for an upstream-deleted voice.

        Raised when we have no static catalogue that could have caught
        the bad voice at configuration time. Two cases qualify:
        providers whose catalogue changes between sessions (Mistral's
        user-cloned voices, Kokoro's installed voicepacks) and
        self-hosted backends, where the voice is free text and only the
        backend knows what is valid.

        Skipped for providers with a static catalogue (OpenAI's 13
        built-ins, Groq's 6 Orpheus voices, Lemonfox's Kokoro list).
        There the config flow already offered the valid names, so the
        same error really means the user typed something incompatible.
        That is a config mistake, not an external state change, and a
        Repairs notice on top of a typo is noise.

        Best-effort: needs both the parent entry id (to scope the
        issue correctly) and the subentry id (one issue per profile).
        Legacy entries that don't carry a subentry id silently fall
        back to plain logging.

        A voice that came with the call and differs from the profile's
        own says nothing about the profile, so it raises no repair.
        """
        _LOGGER.error(
            "OpenAI TTS voice %s rejected upstream for %s: %s",
            err.voice, self.entity_id, err,
        )
        if err.voice and err.voice != self._get_config_value(CONF_VOICE):
            _LOGGER.debug(
                "Not raising a repair for %s: the rejected voice was set by "
                "the call, not by the profile", self.entity_id,
            )
            return

        parent_entry = self._parent_entry or self._config
        preset = preset_for(self._provider_key())
        endpoint_url = (
            parent_entry.data.get(CONF_URL) if parent_entry is not None else None
        )
        # A static catalogue exists either as an explicit preset list or,
        # for OpenAI itself, as the built-in ``VOICES`` the picker is
        # locked to. Note the endpoint check rather than the preset name:
        # an entry predating the provider wizard resolves to the OpenAI
        # preset even when it points at a self-hosted backend, and those
        # users do need the notice.
        has_static_catalog = (
            bool(preset.get("voice_catalog"))
            or is_openai_endpoint(endpoint_url)
        )
        if has_static_catalog and not preset.get("supports_voice_listing"):
            _LOGGER.debug(
                "Not raising a repair for %s: provider has a static voice "
                "catalogue, so the rejected voice is a configuration typo",
                self.entity_id,
            )
            return

        parent_entry_id = (
            self._parent_entry.entry_id if self._parent_entry else None
        )
        subentry_id = getattr(self._config, "subentry_id", None)
        profile_name = self._config.data.get(CONF_PROFILE_NAME) or self.entity_id
        if parent_entry_id and subentry_id:
            create_voice_deleted_issue(
                self.hass,
                parent_entry_id,
                subentry_id,
                profile_name,
                err.voice,
            )

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Modern streaming TTS contract.

        Strategy depends on whether post-processing (chime / normalization)
        is required:

        * **No post-processing** -> stream-with-first-chunk-validation.
          Chunks are yielded as they arrive from OpenAI for low first-byte
          latency. The first ~1 KB is validated against MP3 magic bytes
          BEFORE being yielded; if it fails (e.g. JSON error body served
          with HTTP 200 by a misbehaving backend) we raise immediately so
          HA discards the half-written cache file.

        * **Post-processing required** -> atomic mode. Chime/normalize need
          the complete audio anyway, so we collect-then-validate-then-yield.

        On a true mid-stream network drop the engine raises and HA discards
        the partial file (HA's TTS cache only commits after the generator
        completes successfully).
        """
        _LOGGER.info("async_stream_tts_audio called for entity %s", self.entity_id)

        options = request.options or {}
        resolved = self._resolve_options(options)

        # Decide on pipelining BEFORE touching the generator: draining it
        # is exactly the thing that makes early synthesis impossible.
        pipeline_format = resolved.get("audio_format", DEFAULT_AUDIO_FORMAT)
        if self._pipelining_allowed(options, pipeline_format):
            _LOGGER.info(
                "Streaming TTS - voice: %s, model: %s, format: %s, "
                "mode: sentence-pipelined",
                resolved["voice"], resolved["model"], pipeline_format,
            )
            return self._response(
                pipeline_format,
                self._pipelined_stream(
                    request.message_gen, resolved, pipeline_format,
                    split_when_complete=self._split_complete_allowed(options),
                ),
            )

        full_text = ""
        async for text_chunk in request.message_gen:
            full_text += text_chunk

        # Drop any failure sentinel from a previous attempt with the
        # same key BEFORE volume_restore can read it. Otherwise a
        # retry sees the stale 0 immediately after tts.speak returns
        # and triggers an immediate-restore + raise even though the
        # current stream is still in flight and may succeed.
        self._clear_failure_sentinel(full_text, resolved)
        audio_format = resolved.get("audio_format", DEFAULT_AUDIO_FORMAT)
        can_stream = self._can_use_streaming(full_text, options, audio_format)

        _LOGGER.info(
            "Streaming TTS - voice: %s, model: %s, speed: %s, format: %s, "
            "mode: %s",
            resolved["voice"], resolved["model"], resolved["speed"],
            audio_format, "stream+validate" if can_stream else "atomic+postprocess",
        )

        if can_stream:
            return self._response(
                audio_format,
                self._validated_stream(full_text, resolved, audio_format),
            )

        # Atomic path: chime / normalize need the complete audio first.
        try:
            audio_data = await self._engine_get_blocking(full_text, resolved)
        except asyncio.TimeoutError as err:
            _LOGGER.error("TTS atomic generation timed out")
            self._record_failure(full_text, err, resolved)
            return self._empty_response(audio_format)
        except OpenAITTSError as err:
            # See note in _stream_with_validation: mark_failed must
            # run before _handle_engine_error or auth failures bypass
            # the sentinel write.
            self._mark_failed_with_resolved(full_text, resolved)
            await self._handle_engine_error(err)
            return self._empty_response(audio_format)
        except Exception as err:
            _LOGGER.exception("Atomic TTS unexpected error: %s", err)
            self._record_failure(full_text, err, resolved)
            return self._empty_response(audio_format)

        # Validate the raw engine response BEFORE post-processing.
        # Post-processing re-encodes, so a bad payload could come out the
        # far side wearing valid magic bytes for the requested format and
        # slip into the cache.
        if not is_valid_audio(audio_data, expected_format=audio_format):
            _LOGGER.error(
                "Atomic TTS response failed audio validation (size=%d). "
                "Refusing cache to prevent corruption (issue #64).",
                len(audio_data),
            )
            err = OpenAIInvalidResponseError(
                f"Invalid atomic audio (size={len(audio_data)})"
            )
            self._record_failure(full_text, err, resolved)
            return self._empty_response(audio_format)

        try:
            audio_data = await self._maybe_post_process(audio_data, resolved)
        except Exception as err:
            _LOGGER.exception("Atomic TTS post-processing failed: %s", err)
            self._record_failure(full_text, err, resolved)
            return self._empty_response(audio_format)

        # Post-processing stays in the requested format end to end. The
        # ``filter_complex`` graph in ``build_ffmpeg_command`` re-samples
        # both the chime and the TTS input to a common PCM layout before
        # concat and picks the right encoder for the output. HA still has
        # its ``preferred_format`` ffmpeg layer as a safety net if the
        # downstream player needs a different container.
        delivered_format = audio_format

        # The audio is finished and valid at this point, so a failure to
        # measure it must not lose it. ffprobe missing or broken is the
        # realistic cause, and the clip still plays without a recorded
        # length; the restorer simply falls back to its own timing.
        try:
            duration_ms = await self._record_duration(
                full_text, audio_data, resolved
            )
        except Exception:
            _LOGGER.exception(
                "Could not measure the finished clip; delivering it "
                "without a recorded duration"
            )
            duration_ms = 0
        _LOGGER.info(
            "Atomic audio ready: %d bytes, %d ms (delivered as %s)",
            len(audio_data), duration_ms, delivered_format,
        )

        return self._response(
            delivered_format,
            self._yield_in_chunks(audio_data),
            data_size=len(audio_data),
        )

    async def _stream_with_validation(
        self,
        text: str,
        resolved: dict[str, Any],
        audio_format: str,
        record_success: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        """Stream chunks as they arrive; validate the first chunk before yielding.

        Engine guarantees the first yielded chunk is at least
        ``INITIAL_BUFFER_BYTES`` (1 KB) of buffered data, which is plenty to
        check magic bytes. Subsequent chunks pass through untouched.
        """
        all_chunks: list[bytes] = []
        first_yielded = False

        try:
            async for chunk in self._engine.async_get_tts_stream(
                text=text,
                response_format=audio_format,
                voice=resolved["voice"],
                model=resolved["model"],
                speed=resolved["speed"],
                instructions=resolved["instructions"],
                extra_payload=resolved["extra_payload"],
                send_voice=resolved["send_voice"],
            ):
                all_chunks.append(chunk)

                if not first_yielded:
                    if not is_valid_audio(chunk, expected_format=audio_format):
                        _LOGGER.error(
                            "First streamed chunk failed audio validation "
                            "(size=%d). Aborting to prevent cache poisoning "
                            "(issue #64).",
                            len(chunk),
                        )
                        raise OpenAIInvalidResponseError(
                            "First chunk is not valid audio"
                        )
                    first_yielded = True
                    _LOGGER.debug(
                        "First chunk passed validation (%d bytes), streaming",
                        len(chunk),
                    )

                yield chunk

            if not all_chunks:
                # HTTP 200 with an empty body. Ending normally here made
                # Home Assistant cache the silence and replay it for the
                # same text from then on (issue #64).
                raise OpenAIInvalidResponseError(
                    "The TTS server answered without any audio"
                )

        except OpenAITTSError as err:
            # Mark the cache BEFORE delegating to _handle_engine_error.
            # The sentinel is what tells volume_restore that no audio is
            # coming; writing it first means the signal is already in
            # place whatever that helper decides to do with the error.
            self._mark_failed_with_resolved(text, resolved)
            await self._handle_engine_error(err)
            raise
        except Exception as err:
            self._record_failure(text, err, resolved)
            raise

        if record_success and all_chunks:
            await self._record_stream_success(
                text, b"".join(all_chunks), resolved
            )

    async def _record_stream_success(
        self, text: str, audio: bytes, resolved: dict[str, Any]
    ) -> None:
        """Record a finished stream: duration, state, health.

        Takes the audio as an argument rather than reading it from the
        producing generator, because when a filter sits in front of the
        consumer the bytes that play are the filtered ones, and those
        are what the duration has to describe.
        """
        duration_ms = await self._measured_or_estimated_ms(text, audio, resolved)
        self._last_duration_ms = duration_ms
        r = resolved or {}
        self._duration_cache.store_duration(
            text, duration_ms,
            voice=r.get("voice"), model=r.get("model"), speed=r.get("speed"),
            instructions=r.get("instructions"),
            chime=r.get("chime_enable"), chime_sound=r.get("chime_sound"),
            extra_payload=r.get("extra_payload"),
        )
        self.async_write_ha_state()
        await self._save_persisted_state()
        if self._health_tracker is not None:
            self._health_tracker.record_success()
        _LOGGER.info(
            "Streaming complete: %d bytes, %d ms", len(audio), duration_ms,
        )

    async def _validated_stream(
        self, text: str, resolved: dict[str, Any], audio_format: str
    ) -> AsyncGenerator[bytes, None]:
        """Validated provider stream, filtered when asked.

        When nothing is put in front of the provider, the inner
        generator does its own bookkeeping and this adds no buffering.

        When the filter chain is in front, the bookkeeping moves out
        here, because the inner generator finishes as soon as the last
        provider byte is read, which is before ffmpeg has produced,
        or failed to produce, anything. Recording success there marked
        the call successful for a clip that never arrived, and left no
        failure sentinel for ``volume_restore`` to find.
        """
        if not self._will_filter_stream(resolved, audio_format):
            # Nothing goes in front, so let the inner generator keep its
            # own bookkeeping and avoid a second copy of the audio.
            async for chunk in self._stream_with_validation(
                text, resolved, audio_format
            ):
                yield chunk
            return

        filtered = self._apply_audio_filter(
            self._stream_with_validation(
                text, resolved, audio_format, record_success=False
            ),
            resolved,
            audio_format,
        )
        collected: list[bytes] = []
        try:
            async for chunk in filtered:
                collected.append(chunk)
                yield chunk
        except Exception as err:
            # The filter failed after the provider had already finished,
            # so nothing else has written the sentinel volume_restore
            # needs in order to stop waiting for audio.
            self._record_failure(text, err, resolved)
            raise
        if collected:
            await self._record_stream_success(
                text, b"".join(collected), resolved
            )

    @staticmethod
    async def _yield_in_chunks(
        audio_data: bytes, chunk_size: int = 8192
    ) -> AsyncGenerator[bytes, None]:
        for i in range(0, len(audio_data), chunk_size):
            yield audio_data[i : i + chunk_size]

    @staticmethod
    def _response(
        audio_format: str,
        data_gen: AsyncGenerator[bytes, None],
        data_size: int | None = None,
    ) -> TTSAudioResponse:
        """Wrap ``data_gen`` for HA in a format its ffmpeg can read; see ``pcm_wav``.

        ``data_size`` is the clip's length when known, for a pcm WAV
        header; streams leave it out.
        """
        if audio_format == "pcm":
            data_gen = pcm_as_wav(data_gen, data_size)
        return TTSAudioResponse(
            extension=delivery_format(audio_format), data_gen=data_gen
        )

    @staticmethod
    def _empty_response(audio_format: str) -> TTSAudioResponse:
        """Return a generator that raises so HA refuses to cache the failure.

        HA persists the bytes from ``data_gen`` to disk under
        ``<cache_key>.<extension>``. A previous version of this helper
        returned an empty generator, which made HA happily store a
        0-byte file - then on the next request with the same cache_key
        HA served those 0 bytes and ffmpeg blew up with "Invalid data
        found when processing input" (issue #64 cache poisoning, opus
        edition). Raising inside the generator triggers HA's
        ``_load_data_into_cache`` exception path, which discards the
        mem-cache entry and skips the disk write.
        """

        async def _fail() -> AsyncGenerator[bytes, None]:
            raise OpenAIInvalidResponseError(
                "TTS engine returned no audio for this request"
            )
            yield b""  # pragma: no cover - keeps this an async generator

        return TTSAudioResponse(
            extension=delivery_format(audio_format), data_gen=_fail()
        )
