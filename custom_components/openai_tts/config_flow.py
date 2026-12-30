# config_flow.py
"""
Config flow for OpenAI TTS.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant import data_entry_flow
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import TemplateSelector, selector

from .api_validation import async_ensure_key_not_rejected
from .audio_filters import (
    DEFAULT_GAIN_DB,
    GAIN_DB_MAX,
    GAIN_DB_MIN,
    GAIN_DB_STEP,
    NORMALIZE_LEVELS,
    clamp_gain_db,
    normalize_level,
    normalize_setting,
)
from .catalogue_parsers import voice_picker_allows_typing
from .chimes import USER_CHIME_DIR, chime_options
from .const import (
    CONF_ANNOUNCE_MODE,
    CONF_API_KEY,
    CONF_AUDIO_FORMAT,
    CONF_CHIME_ENABLE,
    CONF_CHIME_SOUND,
    CONF_EXTRA_PAYLOAD,
    CONF_GAIN_DB,
    CONF_INSTRUCTIONS,
    CONF_MODEL,
    CONF_NORMALIZE_AUDIO,
    CONF_PAUSE_PLAYBACK,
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
    CONF_VOLUME_RESTORE,
    DEFAULT_ANNOUNCE_MODE,
    DEFAULT_AUDIO_FORMAT,
    DEFAULT_PROVIDER,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_STREAM_AUDIO,
    DEFAULT_URL,
    DOMAIN,
    ENGINE_REALTIME,
    MODELS,
    PLAYBACK_FORMAT_LABELS,
    PLAYBACK_SAME,
    PROVIDER_CUSTOM,
    PROVIDER_OPENAI,
    PROVIDER_PRESETS,
    REQUEST_TIMEOUT_MAX,
    REQUEST_TIMEOUT_MIN,
    SPEED_MAX,
    SPEED_MIN,
    UNIQUE_ID,
    audio_format_options_for,
    effective_provider,
    is_openai_endpoint,
    model_supports_instructions,
    preset_for,
    voice_options,
    voices_for_model,
)
from .endpoint_rules import is_websocket_url, provider_after_move
from .entry_titles import account_name_from_title, entry_title
from .exceptions import OpenAIAuthError, OpenAITTSError
from .pcm_wav import default_playback_format_for
from .selector_options import ensure_selectable
from .streaming import PIPELINEABLE_FORMATS
from .voice_listing import (
    CATALOGUE_OPENROUTER,
    async_fetch_model_catalogue,
    async_fetch_voice_options,
)

SUBENTRY_TYPE_PROFILE = "profile"


def _with_typed_values(
    flow: Any, schema: vol.Schema, user_input: dict[str, Any] | None
) -> vol.Schema:
    """Fill the form with what the user typed before an error.

    A form that comes back with an error otherwise shows the stored
    values again, and everything the user changed is lost. A text field
    the user emptied is not submitted at all, so it is set to empty here
    instead of returning to its stored value.
    """
    if not user_input:
        return schema
    values = dict(user_input)
    for key in schema.schema:
        description = getattr(key, "description", None)
        if (
            isinstance(description, dict)
            and "suggested_value" in description
            and key.schema not in values
        ):
            values[key.schema] = ""
    return flow.add_suggested_values_to_schema(schema, values)


def _preset_for_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return the preset that applies to an entry's ``data``.

    An entry without a known provider follows its address: OpenAI for
    OpenAI's own, Custom for any other.
    """
    preset = PROVIDER_PRESETS.get(effective_provider(data) or "")
    if preset is not None:
        return preset
    return PROVIDER_PRESETS[
        PROVIDER_OPENAI if is_openai_endpoint(data.get(CONF_URL))
        else PROVIDER_CUSTOM
    ]


def _normalize_selector() -> Any:
    """The loudness normalisation levels shared by all three forms.

    A form shows the level, and ``normalize_setting`` turns the answer
    into the value that is stored.
    """
    return selector({
        "select": {
            "options": list(NORMALIZE_LEVELS),
            "mode": "dropdown",
            "translation_key": "normalize_level",
        }
    })


def _gain_selector() -> Any:
    """The gain slider shared by the create and the reconfigure forms."""
    return selector({
        "number": {
            "min": GAIN_DB_MIN,
            "max": GAIN_DB_MAX,
            "step": GAIN_DB_STEP,
            "unit_of_measurement": "dB",
            "mode": "slider",
        }
    })


def _playback_selector(saved: str | None = None) -> Any:
    """The playback format picker shared by the create and the reconfigure forms.

    ``saved`` is kept selectable when it is not among the options, so a
    reconfigure never rewrites it to whatever the frontend falls back to.
    """
    return selector({
        "select": {
            "options": ensure_selectable(PLAYBACK_FORMAT_LABELS, saved),
            "mode": "dropdown",
            "sort": False,
        }
    })


def _request_timeout_selector() -> Any:
    """The request timeout box shared by the create and the reconfigure forms."""
    return selector({
        "number": {
            "min": REQUEST_TIMEOUT_MIN,
            "max": REQUEST_TIMEOUT_MAX,
            "step": 1,
            "unit_of_measurement": "s",
            "mode": "box",
        }
    })


def _speed_max(preset: dict[str, Any]) -> float:
    """The highest speed the preset's backend accepts."""
    return float(preset.get("speed_max", SPEED_MAX))


def _speed_selector(preset: dict[str, Any]) -> Any:
    """The speed slider shared by the create and the reconfigure forms."""
    return selector({
        "number": {
            "min": SPEED_MIN,
            "max": _speed_max(preset),
            "step": 0.05,
            "mode": "slider",
        }
    })


class _PipeliningConflict(Exception):
    """Internal signal: the submitted combination cannot stream.

    Raised and caught inside the same handler purely to jump out of the
    build-and-save block without falling into its ``except Exception``,
    which would relabel this as an unknown error.
    """


def _pipelining_conflict(user_input: dict[str, Any]) -> str | None:
    """Return an error key when pipelining is on but cannot take effect.

    Settings that silently defeat streaming are refused here rather
    than ignored at playback time, because quietly dropping something
    the user asked for tells them nothing and leaves them believing
    streaming is broken.

    A chime needs the finished audio before anything can be sent. The
    excluded formats cannot have two responses joined. And loudness
    correction, which streams in general, needs a format it can read
    from a pipe, which rules out the one container whose header states
    a length before the length is known.
    """
    if not user_input.get("stream_pipelining"):
        return None
    if user_input.get("chime"):
        return "pipelining_needs_no_chime"
    audio_format = user_input.get("audio_format")
    if audio_format and audio_format not in PIPELINEABLE_FORMATS:
        return "pipelining_needs_joinable_format"
    return None



_LOGGER = logging.getLogger(__name__)

def generate_entry_id() -> str:
    return str(uuid.uuid4())


def validate_user_input(user_input: dict) -> str | None:
    """Return an error translation key for bad input, or None if it is fine.

    Returns a key rather than raising, so the caller can put it straight
    into ``errors`` where the frontend will translate it. Raising a
    ``ValueError`` here meant the message ended up in the error slot as
    untranslatable prose.
    """
    api_url = user_input.get(CONF_URL, DEFAULT_URL)
    api_key = user_input.get(CONF_API_KEY)

    # API key is only required for the default OpenAI endpoint
    if api_url == DEFAULT_URL and not api_key:
        return "api_key_required"
    return None

async def async_get_chime_options(hass) -> list[dict[str, str]]:
    """The built-in chimes and the user's own, as dropdown options."""
    return await hass.async_add_executor_job(
        chime_options, hass.config.path(USER_CHIME_DIR)
    )

class OpenAITTSConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OpenAI TTS."""
    VERSION = 2
    MINOR_VERSION = 1  # Increment for subentry flow support

    def __init__(self) -> None:
        super().__init__()
        # Carries the chosen provider preset across steps so
        # ``async_step_credentials`` can pre-fill the URL and decide
        # whether the API key is required.
        self._provider_key: str = DEFAULT_PROVIDER

    @staticmethod
    def _provider_options() -> list[dict[str, str]]:
        """Build the provider dropdown options from ``PROVIDER_PRESETS``."""
        return [
            {"value": key, "label": preset["label"]}
            for key, preset in PROVIDER_PRESETS.items()
        ]

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: pick the TTS provider preset.

        Only collects the provider key. URL / API key / display name come
        in the follow-up ``credentials`` step, where we already know the
        preset and can pre-fill defaults so the user only types what's
        actually unique to them (the API key in most cases).
        """
        if user_input is not None:
            self._provider_key = user_input.get(
                CONF_PROVIDER, DEFAULT_PROVIDER
            )
            return await self.async_step_credentials()

        schema = vol.Schema({
            vol.Required(CONF_PROVIDER, default=DEFAULT_PROVIDER): selector({
                "select": {
                    "options": self._provider_options(),
                    "mode": "dropdown",
                }
            }),
        })
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: collect credentials for the chosen provider preset.

        URL is pre-filled from the preset (editable for ``custom``).
        For presets where ``requires_api_key`` is True the field is
        marked required; otherwise it's optional (custom endpoints can
        legitimately run without one).
        """
        preset = PROVIDER_PRESETS.get(self._provider_key, PROVIDER_PRESETS[PROVIDER_CUSTOM])
        errors: dict[str, str] = {}

        if user_input is not None:
            # Carry the provider key into the saved entry so reconfigure
            # / future migrations know which preset created this entry.
            user_input[CONF_PROVIDER] = self._provider_key
            try:
                if invalid := validate_user_input(user_input):
                    return self.async_show_form(
                        step_id="credentials",
                        data_schema=self._credentials_schema(preset, user_input),
                        errors={"base": invalid},
                        description_placeholders={"provider": preset["label"]},
                    )

                api_key = user_input.get(CONF_API_KEY, "")
                api_url = (user_input.get(CONF_URL) or "").strip()
                # Self-hosted / Custom presets ship with an empty
                # default URL because we don't know the user's LAN
                # endpoint. If they submitted the form unchanged we'd
                # save an entry that posts to "" at runtime - reject
                # explicitly here so the failure surfaces in the flow,
                # not in the first TTS call. Hosted presets (OpenAI /
                # Mistral / Groq) ship with a working URL so the
                # branch below is hit only when the user blanks it.
                if not api_url:
                    errors["base"] = "url_required"
                    return self.async_show_form(
                        step_id="credentials",
                        data_schema=self._credentials_schema(preset, user_input),
                        errors=errors,
                        description_placeholders={"provider": preset["label"]},
                    )
                user_input[CONF_URL] = api_url
                if is_websocket_url(api_url):
                    # Only the Realtime preset can use such an address.
                    user_input[CONF_PROVIDER] = effective_provider(user_input)
                    preset = _preset_for_data(user_input)

                # Check for duplicate API key (only if API key is provided)
                if api_key:
                    for entry in self._async_current_entries():
                        # Same key at a different endpoint is not a
                        # duplicate. Two self-hosted servers behind one
                        # reverse proxy share a static bearer token, and
                        # rejecting the second one blocked a perfectly
                        # ordinary setup.
                        if (
                            entry.data.get(CONF_API_KEY) == api_key
                            and entry.data.get(CONF_URL) == api_url
                        ):
                            _LOGGER.error("An entry with this API key already exists: %s", entry.title)
                            errors["base"] = "duplicate_api_key"
                            return self.async_show_form(
                                step_id="credentials",
                                data_schema=self._credentials_schema(preset, user_input),
                                errors=errors,
                                description_placeholders={"provider": preset["label"]},
                            )

                # Check the key on every provider. The probe synthesises
                # nothing, see ``api_validation``.
                if api_key:
                    await async_ensure_key_not_rejected(
                        self.hass, api_key, api_url, preset.get("default_model")
                    )

                # Generate unique ID
                import hashlib
                if api_key:
                    # Hash the key together with the endpoint. A hash of
                    # the key alone aborted a second entry that uses the
                    # same key at another endpoint, which the duplicate
                    # check above deliberately allows: one OpenAI key
                    # serves both the speech preset and the Realtime one.
                    # Entries created earlier keep the unique ID they have.
                    api_key_hash = hashlib.sha256(
                        f"{api_key}\n{api_url}".encode()
                    ).hexdigest()[:16]
                    unique_id = f"openai_tts_{api_key_hash}"
                else:
                    # Use URL hash for custom endpoints without API key
                    url_hash = hashlib.sha256(api_url.encode()).hexdigest()[:16]
                    unique_id = f"openai_tts_{url_hash}"

                user_input[UNIQUE_ID] = unique_id
                await self.async_set_unique_id(unique_id)
                # Catches the custom-endpoint-without-API-key duplicate case
                # that the explicit duplicate_api_key check above can't see
                # (no API key to compare).
                self._abort_if_unique_id_configured()
                hostname = urlparse(user_input[CONF_URL]).hostname
                return self.async_create_entry(
                    title=entry_title(preset, user_input.get("name"), hostname),
                    data=user_input,
                )
            except data_entry_flow.AbortFlow:
                return self.async_abort(reason="already_configured")
            except OpenAIAuthError:
                errors["base"] = "invalid_api_key"
            except OpenAITTSError:
                errors["base"] = "cannot_connect"
            except HomeAssistantError:
                # ``errors`` values are translation keys, not prose, so
                # the exception text goes to the log and the user gets a
                # key the frontend can look up.
                _LOGGER.exception("Unexpected Home Assistant error")
                errors["base"] = "unknown_error"
            except ValueError:
                _LOGGER.exception("Invalid value submitted")
                errors["base"] = "unknown_error"
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"

        return self.async_show_form(
            step_id="credentials",
            data_schema=self._credentials_schema(preset, user_input),
            errors=errors,
            description_placeholders={"provider": preset["label"]},
        )

    @staticmethod
    def _credentials_schema(
        preset: dict[str, Any], user_input: dict[str, Any] | None
    ) -> vol.Schema:
        """Build the step-2 schema with preset-driven defaults."""
        url_default = (user_input or {}).get(CONF_URL) or preset.get("url") or ""
        api_key_default = (user_input or {}).get(CONF_API_KEY) or ""
        name_default = (user_input or {}).get("name") or ""

        api_key_field: Any
        if preset.get("requires_api_key"):
            api_key_field = vol.Required(CONF_API_KEY, default=api_key_default)
        else:
            api_key_field = vol.Optional(CONF_API_KEY, default=api_key_default)

        # Hosted presets (OpenAI / Mistral / Groq) ship with a working
        # URL pre-filled, so the field stays Optional - the user only
        # needs to override it for unusual reverse-proxy setups. For
        # presets that ship with an empty URL (Self-hosted / Custom)
        # the field is Required so the form refuses to submit blank.
        if preset.get("url"):
            url_field: Any = vol.Optional(CONF_URL, default=url_default)
        else:
            url_field = vol.Required(CONF_URL, default=url_default)

        fields: dict[Any, Any] = {
            vol.Optional("name", default=name_default): str,
            api_key_field: str,
            url_field: str,
        }
        if preset.get("supports_request_timeout"):
            timeout_default = (user_input or {}).get(
                CONF_REQUEST_TIMEOUT, DEFAULT_REQUEST_TIMEOUT
            )
            fields[
                vol.Optional(CONF_REQUEST_TIMEOUT, default=timeout_default)
            ] = _request_timeout_selector()
        return vol.Schema(fields)

    # Options flow removed - all entries use reconfigure
    
    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the supported subentry types for this integration."""
        # Check if this is a legacy entry (has model/voice in data AND no subentries)
        has_model_voice = config_entry.data.get(CONF_MODEL) is not None or config_entry.data.get(CONF_VOICE) is not None
        has_subentries = hasattr(config_entry, 'subentries') and config_entry.subentries
        
        # Only modern parent entries (no model/voice in data OR has subentries) support subentries
        # Legacy entries (with model/voice but no subentries) do not support subentries
        is_legacy = has_model_voice and not has_subentries
        
        if is_legacy:
            return {}
        
        return {SUBENTRY_TYPE_PROFILE: OpenAITTSProfileSubentryFlow}
    
    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return OpenAITTSOptionsFlow(config_entry)
    
    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        """Return options flow support for this handler."""
        # Check if this is a legacy entry (has model/voice in data AND no subentries)
        has_model_voice = config_entry.data.get(CONF_MODEL) is not None or config_entry.data.get(CONF_VOICE) is not None
        has_subentries = hasattr(config_entry, 'subentries') and config_entry.subentries
        
        # Only legacy entries (with model/voice but no subentries) support options flow
        # Modern parent entries (with subentries) use reconfigure flow instead
        is_legacy = has_model_voice and not has_subentries
        
        return is_legacy

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauthorization flow triggered by auth failure."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context.get("entry_id")
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle reauthorization confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                api_key = user_input.get(CONF_API_KEY)
                api_url = self._reauth_entry.data.get(CONF_URL, "https://api.openai.com/v1/audio/speech")

                # Every provider is checked, the same rule the create and
                # reconfigure steps follow. A backend that has never heard
                # of the probe's model answers 400 after the key check,
                # which counts as accepted, see ``api_validation``.
                api_key = (api_key or "").strip()
                if not api_key:
                    # Reauth exists to replace a key that stopped
                    # working. Saving nothing would replace it with
                    # nothing and then report success, so refuse here.
                    # The parent reconfigure step has its own guard for
                    # this in ``validate_user_input``; reauth does not.
                    errors["base"] = "wrong_api_key"
                else:
                    await async_ensure_key_not_rejected(
                        self.hass, api_key, api_url,
                        preset_for(
                            effective_provider(self._reauth_entry.data)
                        ).get("default_model"),
                    )

                if not errors:
                    # The entry's update listener reloads it, so the flow
                    # only writes. Reloading here as well loaded the
                    # entry twice.
                    return self.async_update_and_abort(
                        self._reauth_entry,
                        data_updates={CONF_API_KEY: api_key},
                        reason="reauth_successful",
                    )

            except OpenAIAuthError:
                errors["base"] = "invalid_api_key"
            except OpenAITTSError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error during reauth")
                errors["base"] = "unknown_error"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required(CONF_API_KEY): str,
            }),
            errors=errors,
            description_placeholders={
                "title": self._reauth_entry.title if self._reauth_entry else "OpenAI TTS"
            },
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle reconfiguration of the parent entry."""
        errors: dict[str, str] = {}
        
        # Get the entry ID from context
        entry_id = self.context.get("entry_id")
        if not entry_id:
            return self.async_abort(reason="unknown_error")
        
        reconfigure_entry = self.hass.config_entries.async_get_entry(entry_id)
        if not reconfigure_entry:
            return self.async_abort(reason="unknown_error")
        
        if user_input is not None:
            try:
                # Ensure cleared optional fields are explicitly empty
                if CONF_API_KEY not in user_input:
                    user_input[CONF_API_KEY] = ""
                if CONF_URL not in user_input:
                    user_input[CONF_URL] = DEFAULT_URL

                if invalid := validate_user_input(user_input):
                    errors["base"] = invalid

                api_key = user_input.get(CONF_API_KEY, "")
                api_url = (user_input.get(CONF_URL) or "").strip()
                if not api_url:
                    # The create step refuses a blank endpoint for the
                    # same reason: an entry saved without one fails at
                    # the first TTS call rather than here. The default
                    # above only fills in a key that is absent, not one
                    # the user cleared.
                    errors["base"] = "url_required"
                api_url = api_url or DEFAULT_URL
                user_input[CONF_URL] = api_url

                # A preset carries capability rules, not just a label:
                # which formats a profile may pick, whether the speed
                # slider appears, whether extra_payload is offered. Those
                # rules stayed attached after the endpoint was pointed
                # somewhere else, so an entry moved from Groq to a
                # self-hosted server kept Groq's wav-only restriction.
                # ``provider_after_move`` says when the preset no longer
                # belongs to the address.
                provider_key = reconfigure_entry.data.get(CONF_PROVIDER)
                if api_url != reconfigure_entry.data.get(CONF_URL):
                    provider_key = provider_after_move(
                        provider_key, PROVIDER_PRESETS, api_url
                    )
                provider_key = effective_provider(
                    {CONF_PROVIDER: provider_key, CONF_URL: api_url}
                )
                new_preset = _preset_for_data(
                    {CONF_PROVIDER: provider_key, CONF_URL: api_url}
                )

                # Check for duplicate API key (exclude current entry)
                if api_key:
                    for entry in self._async_current_entries():
                        if (
                            entry.entry_id != reconfigure_entry.entry_id
                            and entry.data.get(CONF_API_KEY) == api_key
                            and entry.data.get(CONF_URL) == api_url
                        ):
                            _LOGGER.error("An entry with this API key already exists: %s", entry.title)
                            errors["base"] = "duplicate_api_key"
                            break

                # Validate the new API key the same way initial setup does,
                # so reconfigure can't quietly save an invalid key that
                # would only fail at runtime.
                if not errors and api_key:
                    await async_ensure_key_not_rejected(
                        self.hass, api_key, api_url,
                        new_preset.get("default_model"),
                    )

                if not errors:
                    # Update the entry using the recommended helper
                    from urllib.parse import urlparse
                    hostname = urlparse(api_url).hostname

                    # Ensure unique_id doesn't change
                    await self.async_set_unique_id(reconfigure_entry.unique_id)
                    self._abort_if_unique_id_mismatch()

                    if provider_key != reconfigure_entry.data.get(CONF_PROVIDER):
                        _LOGGER.info(
                            "The entry follows its new address and now uses "
                            "the %s preset", new_preset["label"],
                        )
                        user_input[CONF_PROVIDER] = provider_key
                    # The title follows the entry's preset, see
                    # entry_titles.py.
                    # The entry's update listener reloads it. Home
                    # Assistant warns that async_update_reload_and_abort
                    # on an entry with a listener stops working in
                    # 2026.12.
                    return self.async_update_and_abort(
                        reconfigure_entry,
                        data_updates=user_input,
                        title=entry_title(new_preset, user_input.get("name"), hostname),
                    )

            except OpenAIAuthError:
                errors["base"] = "invalid_api_key"
            except OpenAITTSError:
                errors["base"] = "cannot_connect"
            except HomeAssistantError:
                # ``errors`` values are translation keys, not prose, so
                # the exception text goes to the log and the user gets a
                # key the frontend can look up.
                _LOGGER.exception("Unexpected Home Assistant error")
                errors["base"] = "unknown_error"
            except ValueError:
                _LOGGER.exception("Invalid value submitted")
                errors["base"] = "unknown_error"
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"
        
        # Show the form with current values as suggested (not default)
        # Using suggested_value allows users to clear these fields.
        # Pre-fill the name field with the account name read back from
        # the current title, so that reconfiguring keeps it.
        current_data = reconfigure_entry.data
        current_name = account_name_from_title(
            reconfigure_entry.title or "", PROVIDER_PRESETS.values()
        )
        fields: dict[Any, Any] = {
            vol.Optional("name", description={"suggested_value": current_name}): str,
            vol.Optional(CONF_API_KEY, description={"suggested_value": current_data.get(CONF_API_KEY, "")}): str,
            vol.Optional(CONF_URL, description={"suggested_value": current_data.get(CONF_URL, DEFAULT_URL)}): str,
        }
        current_preset = _preset_for_data(current_data)
        if current_preset.get("supports_request_timeout"):
            fields[
                vol.Optional(
                    CONF_REQUEST_TIMEOUT,
                    default=current_data.get(
                        CONF_REQUEST_TIMEOUT, DEFAULT_REQUEST_TIMEOUT
                    ),
                )
            ] = _request_timeout_selector()
        schema = vol.Schema(fields)
        
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_with_typed_values(self, schema, user_input),
            errors=errors,
        )


class OpenAITTSProfileSubentryFlow(ConfigSubentryFlow):
    """Handle a subentry flow for OpenAI TTS profiles."""

    # Carries selections from step 1 (profile name + model) into step 2
    # (voice + audio options) so we can render the voice picker against
    # the chosen model. Reconfigure also reuses ``_step1_model``.
    _step1_profile_name: str = ""
    _step1_model: str = "tts-1"
    _reconfigure_subentry: Any = None

    def _parent_preset(self) -> dict[str, Any]:
        """Return the provider preset attached to the parent entry.

        Entries created before the provider wizard have no
        ``CONF_PROVIDER`` key. For those we infer the preset from the
        endpoint URL rather than assuming OpenAI: an entry pointing at
        a self-hosted backend must land on the Custom preset, whose
        capability flags leave ``extra_payload`` and free-text voices
        enabled. Assuming OpenAI there hid ``extra_payload`` from the
        form, and the reconfigure save path then cleared the stored
        value.
        """
        parent_entry = self._get_entry()
        if parent_entry is None:
            return PROVIDER_PRESETS[PROVIDER_OPENAI]

        return _preset_for_data(parent_entry.data)

    async def _fetch_remote_voices(self) -> list[dict[str, str]] | None:
        """Pull the live voice catalogue from the provider's REST API.

        Returns selector options of the form ``[{"value": <id>,
        "label": <name>}, ...]`` so the dropdown shows human-readable
        names while submitting the voice ID the TTS request needs.

        Mistral is the canonical case: every voice is user-cloned via
        ``POST /v1/audio/voices`` so a static catalogue would always
        be wrong. We hit ``GET /v1/audio/voices`` (sibling of the
        configured speech endpoint) and translate
        ``{"items": [{"id":..,"name":..}], "total": N}``.

        Returns ``None`` on any failure, empty result, or when the
        preset doesn't advertise voice listing - the caller falls
        back to a free-text input so the flow never gets stuck on a
        Mistral account that hasn't cloned any voices yet.
        """
        # Default is to try. A backend that has no listing endpoint
        # answers 404 and the caller falls back to a typed voice name,
        # which is a better trade than never asking the self-hosted
        # servers that most need asking. Only OpenAI opts out, because
        # it is known to have no such endpoint.
        preset = self._parent_preset()
        if preset.get("supports_voice_listing", True) is False:
            return None

        parent_entry = self._get_entry()
        if not parent_entry:
            return None
        speech_url = parent_entry.data.get(CONF_URL)
        if not speech_url:
            return None
        return await async_fetch_voice_options(
            self.hass,
            speech_url,
            parent_entry.data.get(CONF_API_KEY),
            model=self._step1_model,
            source=preset.get("catalogue_source"),
        )

    async def _model_options(self, keep: str | None) -> list[str]:
        """Model ids for the picker, live when the provider publishes them.

        ``keep`` is the value the form will default to. It is appended
        when the list lacks it, because a select whose default is not
        among its own options rewrites the saved value on submit.
        """
        preset = self._parent_preset()
        catalogue: dict[str, list[str]] | None = None
        parent_entry = self._get_entry()
        speech_url = parent_entry.data.get(CONF_URL) if parent_entry else None
        if parent_entry and speech_url:
            catalogue = await async_fetch_model_catalogue(
                self.hass,
                speech_url,
                parent_entry.data.get(CONF_API_KEY),
                preset.get("catalogue_source"),
            )
        options = (
            sorted(catalogue)
            if catalogue
            else list(preset.get("model_catalog") or MODELS)
        )
        if keep and keep not in options:
            options.append(keep)
        return options

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Step 1 of profile creation: profile name + model.

        Splitting the flow into two steps lets us render the voice
        picker in step 2 with options filtered by the model the user
        just chose - guided UX, no chance of picking a voice the model
        rejects (e.g. ``marin`` on ``tts-1``).
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                profile_name = user_input.get(CONF_PROFILE_NAME, "")
                # Reject duplicates here so the user sees the error
                # before investing in step 2.
                parent_entry = self._get_entry()
                existing_subentries = getattr(parent_entry, "subentries", {}) or {}
                duplicate = any(
                    sub.data.get(CONF_PROFILE_NAME) == profile_name
                    for sub in existing_subentries.values()
                )
                if not profile_name:
                    errors["base"] = "profile_name_required"
                elif duplicate:
                    errors["base"] = "already_exists"
                else:
                    # Stash step-1 selections on the flow so step 2 can
                    # read them and show the right voice list.
                    self._step1_profile_name = profile_name
                    self._step1_model = user_input.get(CONF_MODEL, "tts-1")
                    return await self.async_step_voice_audio()

            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"

        preset = self._parent_preset()
        # Non-OpenAI presets (Mistral, Groq, self-hosted, custom) default
        # to the model name baked into the preset so users don't have to
        # remember the exact slug. OpenAI / unknown presets keep "tts-1".
        default_model = preset.get("default_model") or "tts-1"
        # Model catalogue mirrors voice_catalog: a provider that
        # publishes its models (OpenRouter) is asked, presets that know
        # their model list (Mistral, Groq) provide it, and otherwise the
        # OpenAI default ``MODELS`` is used. ``custom_value`` is on so
        # self-hosted users can still type their own model name.
        model_options = await self._model_options(keep=default_model)
        step1_schema = vol.Schema({
            vol.Required(CONF_PROFILE_NAME): str,
            vol.Required(CONF_MODEL, default=default_model): selector({
                "select": {
                    "options": model_options,
                    "mode": "dropdown",
                    "sort": True,
                    "custom_value": True,
                }
            }),
        })

        return self.async_show_form(
            step_id="user",
            data_schema=_with_typed_values(self, step1_schema, user_input),
            errors=errors,
        )

    async def async_step_voice_audio(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Step 2 of profile creation: voice + audio options.

        Renders the voice picker with options filtered by the model
        chosen in step 1. For non-OpenAI endpoints (custom backends
        like Chatterbox), falls back to a free-text voice input
        because we have no idea what the backend's voice catalogue
        looks like.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                key_mapping = {
                    "chime": CONF_CHIME_ENABLE,
                    "chime_sound": CONF_CHIME_SOUND,
                    "normalize_audio": CONF_NORMALIZE_AUDIO,
                    "instructions": CONF_INSTRUCTIONS,
                    "extra_payload": CONF_EXTRA_PAYLOAD,
                    "audio_format": CONF_AUDIO_FORMAT,
                    "send_voice": CONF_SEND_VOICE,
                    "stream_pipelining": CONF_STREAM_PIPELINING,
                    "stream_audio": CONF_STREAM_AUDIO,
                }
                mapped_input: dict[str, Any] = {
                    CONF_PROFILE_NAME: self._step1_profile_name,
                    CONF_MODEL: self._step1_model,
                }
                for key, value in user_input.items():
                    mapped_key = key_mapping.get(key, key)
                    if key in ("instructions", "extra_payload") and value == "":
                        mapped_input[mapped_key] = None
                    elif key == "normalize_audio":
                        mapped_input[mapped_key] = normalize_setting(value)
                    else:
                        mapped_input[mapped_key] = value

                if conflict := _pipelining_conflict(user_input):
                    errors["base"] = conflict
                    raise _PipeliningConflict

                mapped_input[UNIQUE_ID] = generate_entry_id()
                return self.async_create_entry(
                    title=self._step1_profile_name,
                    data=mapped_input,
                )
            except _PipeliningConflict:
                pass
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"

        chime_opts = await async_get_chime_options(self.hass)
        parent_entry = self._get_entry()
        endpoint_url = parent_entry.data.get(CONF_URL) if parent_entry else None
        preset = self._parent_preset()
        # A Realtime entry behind a proxy has another address and the
        # same voices.
        is_openai = (
            is_openai_endpoint(endpoint_url)
            or preset.get("engine") == ENGINE_REALTIME
        )
        preset_voices = preset.get("voice_catalog")
        # Try a live fetch when the preset advertises ``supports_voice_listing``
        # (Mistral). Falls through to the free-text branch when the
        # backend returns 0 voices, errors out, or the preset doesn't
        # support listing - so a brand-new Mistral account never gets
        # stuck on an empty dropdown.
        remote_voices: list[dict[str, str]] | None = None
        if not is_openai and not preset_voices:
            remote_voices = await self._fetch_remote_voices()
        allowed_voices = voices_for_model(self._step1_model)
        default_voice = "shimmer" if "shimmer" in allowed_voices else allowed_voices[0]

        if is_openai:
            # ``custom_value`` is OFF on OpenAI endpoints so the picker
            # cannot accept a voice the model rejects. Custom backends
            # below get a free-text input instead.
            voice_field: Any = selector({
                "select": {
                    "options": voice_options(allowed_voices),
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": False,
                }
            })
        elif preset_voices:
            # Known non-OpenAI preset (Groq Orpheus, ...) - render the
            # preset's static catalogue as a dropdown but keep
            # ``custom_value`` ON so users can still type a name the
            # catalogue is missing (e.g. an Arabic Saudi voice when
            # the user switched the Groq model to
            # ``canopylabs/orpheus-arabic-saudi``).
            voice_field = selector({
                "select": {
                    "options": list(preset_voices),
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": True,
                }
            })
            default_voice = preset_voices[0]
        elif remote_voices:
            # Live catalogue from the provider. Submit the voice ID,
            # show the label. ``custom_value`` is on only when every
            # label is its own value, see ``voice_picker_allows_typing``.
            voice_field = selector({
                "select": {
                    "options": remote_voices,
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": voice_picker_allows_typing(remote_voices),
                }
            })
            default_voice = remote_voices[0]["value"]
        else:
            # Self-hosted / custom backend with no published catalogue,
            # or Mistral account with no cloned voices yet - let the
            # user type whatever the backend understands.
            voice_field = selector({"text": {}})
            # OpenRouter's voices belong to the model, and this branch
            # means the catalogue had none for it, either because the
            # listing failed or because the model was typed. OpenAI's
            # voice is no better a guess than any other there, and one
            # submit of it would fail every call, so the field starts
            # empty and the user has to type one.
            if preset.get("catalogue_source") == CATALOGUE_OPENROUTER:
                default_voice = None

        step2_fields: dict[Any, Any] = {
            (
                vol.Required(CONF_VOICE)
                if default_voice is None
                else vol.Required(CONF_VOICE, default=default_voice)
            ): voice_field,
        }
        # ``speed`` is OpenAI-style (0.25-4.0). Mistral hard-rejects
        # any non-default value with HTTP 422 ``extra_forbidden``;
        # Groq Orpheus accepts the field but silently ignores it.
        # Either way the slider is misleading on those backends, so
        # the preset gates it.
        if preset.get("supports_speed", True):
            step2_fields[vol.Optional(CONF_SPEED, default=1.0)] = _speed_selector(preset)
        # ``instructions`` only goes on the wire for models that
        # actually accept it (gpt-4o-mini-tts today). Hiding the field
        # for the others keeps the form honest - and stops users
        # filling in styling text the backend will silently ignore.
        if model_supports_instructions(self._step1_model):
            step2_fields[
                vol.Optional("instructions", description={"suggested_value": ""})
            ] = TemplateSelector()
        step2_fields.update({
            vol.Optional("chime", default=False): selector({"boolean": {}}),
            vol.Optional("chime_sound", default="threetone.mp3"): selector({
                "select": {"options": chime_opts}
            }),
            vol.Optional("normalize_audio", default=normalize_level(True)): _normalize_selector(),
            vol.Optional(CONF_GAIN_DB, default=DEFAULT_GAIN_DB): _gain_selector(),
        })
        # ``extra_payload`` is the value-add of self-hosted / custom
        # presets (e.g. Chatterbox ``seed``, TTS Web UI speaker_id).
        # Hosted providers have a fixed schema and would only reject
        # the extra fields, so the preset gates it.
        if preset.get("supports_extra_payload", False):
            step2_fields[
                vol.Optional("extra_payload", description={"suggested_value": ""})
            ] = TemplateSelector()
        # The ``voice`` key itself. Every hosted provider expects it, so
        # the toggle is only offered where it can be needed: audio.cpp
        # serving Chatterbox or VoxCPM2 rejects the request when the key
        # is present and rejects a null value too, leaving no way to
        # suppress it (#71).
        if not is_openai and preset.get("voice_optional", False):
            step2_fields[
                vol.Optional("send_voice", default=True)
            ] = selector({"boolean": {}})
        # ``audio_format`` is always surfaced. OpenAI handles all values
        # natively, so users can switch to wav/opus without breaking the
        # request. For custom backends (issue #61: pocket-tts) it's the
        # only way to negotiate around servers that reject mp3. The
        # preset's ``default_format`` wins when the backend is picky
        # (e.g. Groq Orpheus only emits WAV) and the dropdown is
        # filtered to the preset's allowed list so users can't save a
        # combo the backend will reject.
        default_audio_format = preset.get("default_format") or DEFAULT_AUDIO_FORMAT
        step2_fields[
            vol.Optional("audio_format", default=default_audio_format)
        ] = selector({
            "select": {
                "options": audio_format_options_for(preset),
                "mode": "dropdown",
                "sort": False,
            }
        })
        step2_fields[
            vol.Optional(
                CONF_PLAYBACK_FORMAT, default=default_playback_format_for(preset)
            )
        ] = _playback_selector()
        # Sentence pipelining. Offered on every streaming-capable preset,
        # because the format it depends on is chosen on this same form
        # and so cannot gate a field rendered alongside it. An
        # incompatible combination is rejected on submit by
        # ``_pipelining_conflict`` rather than being silently accepted.
        # The runtime fallback in ``tts.py`` still exists for profiles
        # saved before that validation was added.
        if preset.get("supports_streaming", True):
            step2_fields[
                vol.Optional("stream_audio", default=DEFAULT_STREAM_AUDIO)
            ] = selector({"boolean": {}})
            step2_fields[
                vol.Optional("stream_pipelining", default=False)
            ] = selector({"boolean": {}})
            step2_fields[
                vol.Optional(CONF_SPLIT_COMPLETE, default=False)
            ] = selector({"boolean": {}})
        step2_schema = vol.Schema(step2_fields)

        return self.async_show_form(
            step_id="voice_audio",
            data_schema=_with_typed_values(self, step2_schema, user_input),
            errors=errors,
            description_placeholders={"model": self._step1_model},
        )
    
    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Reconfigure step 1: pick the model.

        Mirrors create flow: model first (so step 2 can filter the
        voice picker by it), audio settings second. Lets the user
        switch from tts-1 → gpt-4o-mini-tts and immediately see the
        marin/cedar/ballad/verse voices that the new model unlocks.
        """
        errors: dict[str, str] = {}

        try:
            subentry = self._get_reconfigure_subentry()
        except Exception as e:
            _LOGGER.error("Failed to get reconfigure subentry: %s", e)
            return self.async_abort(reason="subentry_not_found")

        if not subentry:
            _LOGGER.error("Reconfigure subentry is None")
            return self.async_abort(reason="subentry_not_found")

        self._reconfigure_subentry = subentry
        existing_data = subentry.data
        _LOGGER.debug(
            "Reconfiguring subentry: %s (profile: %s)",
            subentry.title,
            existing_data.get(CONF_PROFILE_NAME, "unknown"),
        )

        if user_input is not None:
            try:
                self._step1_model = user_input.get(CONF_MODEL, "tts-1")
                return await self.async_step_reconfigure_voice()
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"

        existing_model = existing_data.get(CONF_MODEL, "tts-1")
        preset = self._parent_preset()
        if (
            preset.get("engine") == ENGINE_REALTIME
            and existing_model not in preset["model_catalog"]
            and not existing_model.startswith("gpt-realtime")
        ):
            # A profile whose entry was moved from the speech endpoint to
            # the Realtime API. Its speech model cannot work there.
            existing_model = preset["default_model"]
        # The saved model is kept selectable so an entry that was
        # created before the preset's catalogue existed (or whose model
        # was renamed or withdrawn upstream) still loads cleanly.
        model_options = await self._model_options(keep=existing_model)
        step1_schema = vol.Schema({
            vol.Required(CONF_MODEL, default=existing_model): selector({
                "select": {
                    "options": model_options,
                    "mode": "dropdown",
                    "sort": True,
                    "custom_value": True,
                }
            }),
        })

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=step1_schema,
            errors=errors,
        )

    async def async_step_reconfigure_voice(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Reconfigure step 2: voice + audio settings.

        Voice picker is filtered by the model chosen in step 1, so
        the user only sees voices the model can actually render.
        """
        errors: dict[str, str] = {}
        subentry = self._reconfigure_subentry
        existing_data = subentry.data

        if user_input is not None:
            try:
                key_mapping = {
                    "chime": CONF_CHIME_ENABLE,
                    "chime_sound": CONF_CHIME_SOUND,
                    "normalize_audio": CONF_NORMALIZE_AUDIO,
                    "instructions": CONF_INSTRUCTIONS,
                    "extra_payload": CONF_EXTRA_PAYLOAD,
                    "audio_format": CONF_AUDIO_FORMAT,
                    "send_voice": CONF_SEND_VOICE,
                    "stream_pipelining": CONF_STREAM_PIPELINING,
                    "stream_audio": CONF_STREAM_AUDIO,
                }
                mapped_input: dict[str, Any] = {CONF_MODEL: self._step1_model}
                for key, value in user_input.items():
                    mapped_key = key_mapping.get(key, key)
                    if key in ("instructions", "extra_payload") and value == "":
                        mapped_input[mapped_key] = None
                    elif key == "normalize_audio":
                        mapped_input[mapped_key] = normalize_setting(value)
                    else:
                        mapped_input[mapped_key] = value
                # Empty optional text fields aren't submitted by HA, so
                # explicitly clear them to drop any stale value on the
                # subentry.
                #
                # Only clear the fields this form actually rendered.
                # ``instructions`` is gated on the model and
                # ``extra_payload`` on the provider preset, so a field
                # the user never saw is absent from ``user_input`` for
                # a completely different reason than "the user emptied
                # it". Clearing those wiped a stored value on every
                # unrelated reconfigure - the profile keeps it instead.
                clearable: list[tuple[str, str]] = []
                if model_supports_instructions(self._step1_model):
                    clearable.append(("instructions", CONF_INSTRUCTIONS))
                if self._parent_preset().get("supports_extra_payload", False):
                    clearable.append(("extra_payload", CONF_EXTRA_PAYLOAD))
                for field, const in clearable:
                    if field not in user_input:
                        mapped_input[const] = None

                if conflict := _pipelining_conflict(user_input):
                    errors["base"] = conflict
                    raise _PipeliningConflict

                updated_data = {**existing_data, **mapped_input}
                entry_id = getattr(subentry, "entry_id", getattr(subentry, "subentry_id", "unknown"))
                _LOGGER.info("Updating subentry %s with data: %s", entry_id, updated_data)
                return self.async_update_and_abort(
                    self._get_entry(),
                    subentry,
                    data=updated_data,
                )
            except _PipeliningConflict:
                pass
            except Exception:
                _LOGGER.exception("Unexpected error")
                errors["base"] = "unknown_error"

        chime_opts = await async_get_chime_options(self.hass)
        parent_entry = self._get_entry()
        endpoint_url = parent_entry.data.get(CONF_URL) if parent_entry else None
        preset = self._parent_preset()
        # A Realtime entry behind a proxy has another address and the
        # same voices.
        is_openai = (
            is_openai_endpoint(endpoint_url)
            or preset.get("engine") == ENGINE_REALTIME
        )
        preset_voices = preset.get("voice_catalog")
        remote_voices: list[dict[str, str]] | None = None
        if not is_openai and not preset_voices:
            remote_voices = await self._fetch_remote_voices()
        allowed_voices = voices_for_model(self._step1_model)
        existing_voice = existing_data.get(CONF_VOICE, "shimmer")
        # For OpenAI endpoints, fall back to a compatible voice when
        # the saved one isn't in the model's allowed list. For custom
        # endpoints the field is a free-text input and the saved voice
        # is whatever the backend understands (Mistral slugs, custom
        # cloned voice ids, etc.); don't second-guess it.
        if is_openai:
            default_voice = (
                existing_voice if existing_voice in allowed_voices
                else allowed_voices[0]
            )
        else:
            default_voice = existing_voice

        if is_openai:
            # See note in async_step_voice_audio: lock the picker so
            # users can't save an incompatible voice.
            voice_field: Any = selector({
                "select": {
                    "options": voice_options(allowed_voices),
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": False,
                }
            })
        elif preset_voices:
            # Known preset (Groq Orpheus, ...) - dropdown of catalogue
            # voices but custom_value stays ON so an existing free-text
            # voice (older entries, Arabic Saudi voices on Groq, ...)
            # still loads cleanly.
            voice_field = selector({
                "select": {
                    "options": list(preset_voices),
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": True,
                }
            })
        elif remote_voices:
            # Live catalogue from the provider (Mistral). The saved
            # value is appended when missing so an existing entry
            # whose voice was deleted upstream still loads instead of
            # tripping the schema; user can then pick a current one.
            # ``custom_value`` follows ``voice_picker_allows_typing``,
            # decided before the ``(saved)`` row is added, because that
            # row's label differs from its value on purpose.
            #
            # A model change keeps the saved voice too, such as a typed
            # Kokoro voice mix, except on a provider whose voices
            # depend on the model (OpenRouter). There a voice saved
            # under the previous model is simply wrong for the new one,
            # and defaulting to it lets one careless submit break the
            # profile, so the new model's first voice is the default.
            options = list(remote_voices)
            allows_typing = voice_picker_allows_typing(options)
            if not any(opt["value"] == existing_voice for opt in options):
                if existing_voice and (
                    self._step1_model == existing_data.get(CONF_MODEL)
                    or preset.get("catalogue_source") != CATALOGUE_OPENROUTER
                ):
                    options.append({
                        "value": existing_voice,
                        "label": f"{existing_voice} (saved)",
                    })
                else:
                    default_voice = options[0]["value"]
            voice_field = selector({
                "select": {
                    "options": options,
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": allows_typing,
                }
            })
        else:
            voice_field = selector({"text": {}})
            # The same rule as the dropdown above, for a model that
            # lists no voices: when voices depend on the model, the
            # saved one belongs to the previous model, and the field is
            # left empty so the user has to type one for the new model.
            if (
                preset.get("catalogue_source") == CATALOGUE_OPENROUTER
                and self._step1_model != existing_data.get(CONF_MODEL)
            ):
                default_voice = None

        voice_key = (
            vol.Required(CONF_VOICE)
            if default_voice is None
            else vol.Required(CONF_VOICE, default=default_voice)
        )
        step2_fields: dict[Any, Any] = {voice_key: voice_field}
        # ``speed`` and ``extra_payload`` are gated by the preset
        # capability flags (see notes in async_step_voice_audio).
        # Saved values on profiles that switched to a non-supporting
        # provider remain in the entry data but stop being rendered;
        # harmless on the request side because the engine drops
        # ``speed=1.0`` from the payload anyway.
        if preset.get("supports_speed", True):
            # A saved speed above the preset's maximum is shown at the
            # maximum, which is also what the engine sends.
            speed_default = min(
                float(existing_data.get(CONF_SPEED, 1.0)), _speed_max(preset)
            )
            step2_fields[
                vol.Optional(CONF_SPEED, default=speed_default)
            ] = _speed_selector(preset)
        if model_supports_instructions(self._step1_model):
            step2_fields[
                vol.Optional(
                    "instructions",
                    description={
                        "suggested_value": existing_data.get(CONF_INSTRUCTIONS) or ""
                    },
                )
            ] = TemplateSelector()
        # Keep the saved chime selectable even when the file is gone
        # from the chime folder, the same way the model, voice and
        # format fields do. Otherwise the form opens on a value that is
        # not in its own option list and the submit rewrites it.
        #
        # ``chime_opts`` holds ``{"value": ..., "label": ...}`` entries,
        # so the saved name has to be compared against the values and
        # appended in the same shape. Comparing the bare string against
        # the dictionaries was always unequal, so every reconfigure
        # appended a string to a list of dictionaries and the selector
        # refused the mixed list, which broke the form outright.
        existing_chime = existing_data.get(CONF_CHIME_SOUND, "threetone.mp3")
        chime_options = ensure_selectable(chime_opts, existing_chime)

        step2_fields.update({
            vol.Optional("chime", default=existing_data.get(CONF_CHIME_ENABLE, False)): selector({"boolean": {}}),
            vol.Optional("chime_sound", default=existing_chime): selector({
                "select": {"options": chime_options}
            }),
            vol.Optional(
                "normalize_audio",
                default=normalize_level(existing_data.get(CONF_NORMALIZE_AUDIO, True)),
            ): _normalize_selector(),
            vol.Optional(
                CONF_GAIN_DB,
                default=clamp_gain_db(existing_data.get(CONF_GAIN_DB, DEFAULT_GAIN_DB)),
            ): _gain_selector(),
        })
        if preset.get("supports_extra_payload", False):
            step2_fields[
                vol.Optional(
                    "extra_payload",
                    description={
                        "suggested_value": existing_data.get(CONF_EXTRA_PAYLOAD) or ""
                    },
                )
            ] = TemplateSelector()
        # The ``voice`` key itself. Every hosted provider expects it, so
        # the toggle is only offered where it can be needed: audio.cpp
        # serving Chatterbox or VoxCPM2 rejects the request when the key
        # is present and rejects a null value too, leaving no way to
        # suppress it (#71).
        if not is_openai and preset.get("voice_optional", False):
            step2_fields[
                vol.Optional(
                    "send_voice",
                    default=existing_data.get(CONF_SEND_VOICE, True),
                )
            ] = selector({"boolean": {}})
        # Always surface audio_format in reconfigure too (see create-flow note).
        # The dropdown is filtered to the preset's ``allowed_formats``
        # for the same reason as in the create flow. The saved value is
        # forced into the list so an older entry with a now-disallowed
        # format (e.g. Groq+mp3 from a pre-Orpheus build) still loads and
        # the user can pick a valid one.
        format_options = list(audio_format_options_for(preset))
        existing_format = existing_data.get(CONF_AUDIO_FORMAT, DEFAULT_AUDIO_FORMAT)
        # A profile saved before the setting existed has none, and plays
        # unconverted, so that is what the form shows for it.
        existing_playback = existing_data.get(CONF_PLAYBACK_FORMAT) or PLAYBACK_SAME
        if (
            preset.get("engine") == ENGINE_REALTIME
            and existing_format != preset["default_format"]
        ):
            # The same case as the model in step 1: the Realtime API has
            # no other format, so a saved mp3 is not worth offering.
            existing_format = preset["default_format"]
            existing_playback = default_playback_format_for(preset)
        if not any(opt["value"] == existing_format for opt in format_options):
            format_options.append({
                "value": existing_format,
                "label": f"{existing_format} (saved value)",
            })
        step2_fields[
            vol.Optional(
                "audio_format",
                default=existing_format,
            )
        ] = selector({
            "select": {
                "options": format_options,
                "mode": "dropdown",
                "sort": False,
            }
        })
        step2_fields[
            vol.Optional(CONF_PLAYBACK_FORMAT, default=existing_playback)
        ] = _playback_selector(existing_playback)
        if preset.get("supports_streaming", True):
            step2_fields[
                vol.Optional(
                    "stream_audio",
                    default=existing_data.get(
                        CONF_STREAM_AUDIO, DEFAULT_STREAM_AUDIO
                    ),
                )
            ] = selector({"boolean": {}})
            step2_fields[
                vol.Optional(
                    "stream_pipelining",
                    default=existing_data.get(CONF_STREAM_PIPELINING, False),
                )
            ] = selector({"boolean": {}})
            step2_fields[
                vol.Optional(
                    CONF_SPLIT_COMPLETE,
                    default=existing_data.get(CONF_SPLIT_COMPLETE, False),
                )
            ] = selector({"boolean": {}})
        step2_schema = vol.Schema(step2_fields)

        return self.async_show_form(
            step_id="reconfigure_voice",
            data_schema=_with_typed_values(self, step2_schema, user_input),
            errors=errors,
            description_placeholders={"model": self._step1_model},
        )


class OpenAITTSOptionsFlow(OptionsFlow):
    """Handle options flow for OpenAI TTS."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        # Check if this is a profile (subentry) or main entry
        is_profile = hasattr(self._config_entry, 'subentry_type') and self._config_entry.subentry_type == SUBENTRY_TYPE_PROFILE
        
        # Check if this is a legacy entry (has model/voice in data)
        is_legacy = self._config_entry.data.get(CONF_MODEL) is not None or self._config_entry.data.get(CONF_VOICE) is not None
        
        # Modern parent entries and subentries should not have options flow
        if not is_legacy or is_profile:
            _LOGGER.warning("Options flow accessed for non-legacy entry %s, aborting", self._config_entry.entry_id)
            return self.async_abort(reason="not_supported")
        
        _LOGGER.debug("OptionsFlow init - is_profile: %s, is_legacy: %s, entry_id: %s", 
                     is_profile, is_legacy, self._config_entry.entry_id)
        _LOGGER.debug("Current options: %s", self._config_entry.options)
        _LOGGER.debug("Current data: %s", {k: v for k, v in self._config_entry.data.items() if k != CONF_API_KEY})
        
        if user_input is not None:
            # Map string keys to constants
            key_mapping = {
                "model": CONF_MODEL,
                "voice": CONF_VOICE,
                "speed": CONF_SPEED,
                "instructions": CONF_INSTRUCTIONS,
                "chime": CONF_CHIME_ENABLE,
                "chime_sound": CONF_CHIME_SOUND,
                "normalize_audio": CONF_NORMALIZE_AUDIO,
                "volume_restore": CONF_VOLUME_RESTORE,
                "announce_mode": CONF_ANNOUNCE_MODE,
                "pause_playback": CONF_PAUSE_PLAYBACK,
            }
            
            # Process the input to handle empty strings and map keys
            processed_data = {}
            for key, value in user_input.items():
                mapped_key = key_mapping.get(key, key)
                
                # Convert empty strings to None for instructions field
                if key == "instructions":
                    # If instructions is empty or contains only whitespace, set to None
                    if value is None or (isinstance(value, str) and value.strip() == ""):
                        processed_data[mapped_key] = None
                        _LOGGER.debug("Setting instructions to None (empty/whitespace value)")
                    else:
                        processed_data[mapped_key] = value.strip() if isinstance(value, str) else value
                        _LOGGER.debug("Setting instructions to: %s", processed_data[mapped_key])
                elif key == "normalize_audio":
                    processed_data[mapped_key] = normalize_setting(value)
                else:
                    processed_data[mapped_key] = value
            
            _LOGGER.info("Saving options for entry %s: %s", self._config_entry.entry_id, processed_data)
            _LOGGER.debug("Processed options data: %s", processed_data)
            return self.async_create_entry(title="", data=processed_data)

        chime_opts = await async_get_chime_options(self.hass)
        
        # Get current instructions value
        current_instructions = self._config_entry.options.get(CONF_INSTRUCTIONS, self._config_entry.data.get(CONF_INSTRUCTIONS, ""))
        
        _LOGGER.debug("Current instructions value: %s", current_instructions)
        
        # Build schema based on whether this is a profile or main entry
        schema_dict = {}
        
        # Check if this is a legacy entry (has model/voice in data)
        is_legacy = self._config_entry.data.get(CONF_MODEL) is not None or self._config_entry.data.get(CONF_VOICE) is not None
        
        # If this is a profile or legacy entry, include voice, model, and speed options
        if is_profile or is_legacy:
            current_model = self._config_entry.options.get(
                CONF_MODEL, self._config_entry.data.get(CONF_MODEL, "tts-1")
            )
            schema_dict[vol.Optional(
                "model",
                default=current_model,
            )] = selector({
                "select": {
                    "options": MODELS,
                    "mode": "dropdown",
                    "sort": True,
                    "custom_value": True,
                }
            })

            # Voice picker filtered by the current model and locked to
            # that set so legacy entries can't save marin/cedar/etc on
            # a tts-1 profile and hit a runtime API failure.
            allowed_legacy_voices = voices_for_model(current_model)
            current_voice = self._config_entry.options.get(
                CONF_VOICE, self._config_entry.data.get(CONF_VOICE, "shimmer")
            )
            voice_default = (
                current_voice
                if current_voice in allowed_legacy_voices
                else allowed_legacy_voices[0]
            )
            schema_dict[vol.Optional(
                "voice",
                default=voice_default,
            )] = selector({
                "select": {
                    "options": voice_options(allowed_legacy_voices),
                    "mode": "dropdown",
                    "sort": False,
                    "custom_value": False,
                }
            })

            # Instructions field - multiline text
            schema_dict[vol.Optional(
                "instructions",  # Multiline text field
                description={
                    "suggested_value": current_instructions if current_instructions else ""
                },
            )] = selector({
                "text": {
                    "multiline": True,
                    "type": "text"
                }
            })
            
            schema_dict[vol.Optional(
                "speed",
                default=self._config_entry.options.get(CONF_SPEED, self._config_entry.data.get(CONF_SPEED, 1.0)),
            )] = selector({
                "number": {"min": 0.25, "max": 4.0, "step": 0.05, "mode": "slider"}
            })
        
        # Only show TTS-specific options for legacy entries and profiles
        if is_profile or is_legacy:
            # These options only make sense for entries that create TTS entities
            schema_dict[vol.Optional(
                "chime",  # Use strings directly here, not constants
                default=self._config_entry.options.get(CONF_CHIME_ENABLE, self._config_entry.data.get(CONF_CHIME_ENABLE, False)),
            )] = selector({"boolean": {}})

            # Same protection the profile form has: a chime file that
            # is no longer in the folder must stay selectable, or the
            # form opens on a value outside its own option list and any
            # submit rewrites it.
            legacy_chime = self._config_entry.options.get(
                CONF_CHIME_SOUND,
                self._config_entry.data.get(CONF_CHIME_SOUND, "threetone.mp3"),
            )
            legacy_chime_options = ensure_selectable(chime_opts, legacy_chime)
            schema_dict[vol.Optional(
                "chime_sound",  # Use strings directly
                default=legacy_chime,
            )] = selector({"select": {"options": legacy_chime_options}})

            schema_dict[vol.Optional(
                "normalize_audio",  # Use strings directly
                default=normalize_level(
                    self._config_entry.options.get(
                        CONF_NORMALIZE_AUDIO,
                        self._config_entry.data.get(CONF_NORMALIZE_AUDIO, True),
                    )
                ),
            )] = _normalize_selector()

            # Instructions fields moved above after voice

            schema_dict[vol.Optional(
                "volume_restore",  # Use strings directly
                default=self._config_entry.options.get(CONF_VOLUME_RESTORE, self._config_entry.data.get(CONF_VOLUME_RESTORE, False)),
            )] = selector({"boolean": {}})
            
            # Announcement mode: the modern toggle. Defaults to on, but
            # an entry that already carried a ``pause_playback`` choice
            # was seeded from it during setup, so the value shown here
            # is the user's own preference rather than a blanket True.
            schema_dict[vol.Optional(
                "announce_mode",  # Must match exactly with translation key
                default=self._config_entry.options.get(
                    CONF_ANNOUNCE_MODE,
                    self._config_entry.data.get(
                        CONF_ANNOUNCE_MODE, DEFAULT_ANNOUNCE_MODE
                    ),
                ),
            )] = selector({"boolean": {}})

            # Legacy force-pause toggle, kept with its original
            # meaning. It only adds pausing on top of whatever
            # announcement mode decides.
            schema_dict[vol.Optional(
                "pause_playback",  # Must match exactly with translation key
                default=self._config_entry.options.get(CONF_PAUSE_PLAYBACK, self._config_entry.data.get(CONF_PAUSE_PLAYBACK, False)),
            )] = selector({"boolean": {}})
        
        options_schema = vol.Schema(schema_dict)

        return self.async_show_form(step_id="init", data_schema=options_schema)


__all__ = ["OpenAITTSConfigFlow", "OpenAITTSProfileSubentryFlow"]