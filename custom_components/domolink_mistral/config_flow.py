"""Config flow Multi-IA pour l'intégration DomoLink-Mistral IA (v4.1.0).

Étape 1 : Saisie et validation d'1 à 8 fournisseurs IA
  (Mistral AI, Anthropic Claude, Google Gemini, OpenAI/ChatGPT, DeepSeek, Groq, OpenRouter, Ollama local)
Étape 2 : Choix du mode (IA Unique ou Multi-IA Concurrence/Consensus), modèles et planification
"""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

try:
    from homeassistant.config_entries import ConfigFlowResult, OptionsFlowResult
except ImportError:
    ConfigFlowResult = config_entries.FlowResult
    OptionsFlowResult = config_entries.FlowResult

from .ai_providers import validate_provider_key
from .const import (
    AI_MODES,
    AI_MODE_ARENA,
    AI_MODE_SINGLE,
    AI_PROVIDERS,
    CLAUDE_MODELS,
    CONF_AI_MODE,
    CONF_API_KEY,
    CONF_CLAUDE_API_KEY,
    CONF_CLAUDE_MODEL,
    CONF_DEEPSEEK_API_KEY,
    CONF_DEEPSEEK_MODEL,
    CONF_FORCE_FULL_BACKUP,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_GROQ_API_KEY,
    CONF_GROQ_MODEL,
    CONF_MODEL,
    CONF_OLLAMA_MODEL,
    CONF_OLLAMA_URL,
    CONF_OPENAI_API_KEY,
    CONF_OPENAI_MODEL,
    CONF_OPENROUTER_API_KEY,
    CONF_OPENROUTER_MODEL,
    CONF_PRIMARY_PROVIDER,
    CONF_SCAN_FREQUENCY,
    CONF_SCAN_MODE,
    CONF_SHOW_SIDEBAR_PANEL,
    DEEPSEEK_MODELS,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GROQ_MODEL,
    DEFAULT_MODEL,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    DEFAULT_SHOW_SIDEBAR_PANEL,
    DOMAIN,
    GEMINI_MODELS,
    GROQ_MODELS,
    MODELS,
    OPENAI_MODELS,
    OPENROUTER_MODELS,
    PROVIDER_CLAUDE,
    PROVIDER_DEEPSEEK,
    PROVIDER_GEMINI,
    PROVIDER_GROQ,
    PROVIDER_MISTRAL,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENROUTER,
    SCAN_MODES,
)

_LOGGER = logging.getLogger(__name__)

_PROVIDER_KEY_FIELDS: tuple[tuple[str, str], ...] = (
    (CONF_API_KEY, PROVIDER_MISTRAL),
    (CONF_CLAUDE_API_KEY, PROVIDER_CLAUDE),
    (CONF_GEMINI_API_KEY, PROVIDER_GEMINI),
    (CONF_OPENAI_API_KEY, PROVIDER_OPENAI),
    (CONF_DEEPSEEK_API_KEY, PROVIDER_DEEPSEEK),
    (CONF_GROQ_API_KEY, PROVIDER_GROQ),
    (CONF_OPENROUTER_API_KEY, PROVIDER_OPENROUTER),
    (CONF_OLLAMA_URL, PROVIDER_OLLAMA),
)


async def validate_api_key(hass: HomeAssistant, api_key: str) -> None:
    """Compatibilité rétroactive : valide une clé API Mistral."""
    status = await validate_provider_key(hass, PROVIDER_MISTRAL, api_key)
    if status == "invalid_auth":
        raise InvalidAuth
    if status != "ok":
        raise CannotConnect


class DomolinkMistralConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Gère le flux de configuration Multi-IA de DomoLink-Mistral."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialisation."""
        self.api_keys: dict[str, str] = {field: "" for field, _ in _PROVIDER_KEY_FIELDS}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Étape 1 : Saisie des clés API / URL locale (au moins 1 fournisseur)."""
        errors: dict[str, str] = {}

        await self.async_set_unique_id("domolink_mistral")
        self._abort_if_unique_id_configured()

        if user_input is not None:
            submitted = {
                field: str(user_input.get(field, "")).strip()
                for field, _ in _PROVIDER_KEY_FIELDS
            }
            if not any(submitted.values()):
                errors["base"] = "no_api_key"
            else:
                for field_name, provider in _PROVIDER_KEY_FIELDS:
                    key_val = submitted[field_name]
                    if not key_val:
                        continue
                    try:
                        st = await validate_provider_key(self.hass, provider, key_val)
                        if st == "invalid_auth":
                            errors[field_name] = "invalid_auth"
                        elif st != "ok":
                            errors[field_name] = "cannot_connect"
                    except Exception:
                        _LOGGER.exception(
                            "Erreur inattendue lors de la validation du fournisseur %s",
                            provider,
                        )
                        errors[field_name] = "unknown"

                if not errors:
                    self.api_keys = submitted
                    return await self.async_step_settings()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Optional(field, default=""): str for field, _ in _PROVIDER_KEY_FIELDS}
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Étape 2 : Choix du mode (Unique vs Multi-IA Concurrence), modèles et scan."""
        configured_providers = [
            prov for field, prov in _PROVIDER_KEY_FIELDS if self.api_keys.get(field)
        ] or [PROVIDER_MISTRAL]

        if user_input is not None:
            return self.async_create_entry(
                title="DomoLink-Mistral IA",
                data=dict(self.api_keys),
                options=user_input,
            )

        default_mode = AI_MODE_ARENA if len(configured_providers) > 1 else AI_MODE_SINGLE
        provider_choices = {p: AI_PROVIDERS[p] for p in configured_providers}

        schema_dict: dict[Any, Any] = {
            vol.Required(CONF_AI_MODE, default=default_mode): vol.In(AI_MODES),
            vol.Required(CONF_PRIMARY_PROVIDER, default=configured_providers[0]): vol.In(provider_choices),
        }
        if self.api_keys.get(CONF_API_KEY):
            schema_dict[vol.Required(CONF_MODEL, default=DEFAULT_MODEL)] = vol.In(MODELS)
        if self.api_keys.get(CONF_CLAUDE_API_KEY):
            schema_dict[vol.Optional(CONF_CLAUDE_MODEL, default=DEFAULT_CLAUDE_MODEL)] = vol.In(CLAUDE_MODELS)
        if self.api_keys.get(CONF_GEMINI_API_KEY):
            schema_dict[vol.Optional(CONF_GEMINI_MODEL, default=DEFAULT_GEMINI_MODEL)] = vol.In(GEMINI_MODELS)
        if self.api_keys.get(CONF_OPENAI_API_KEY):
            schema_dict[vol.Optional(CONF_OPENAI_MODEL, default=DEFAULT_OPENAI_MODEL)] = vol.In(OPENAI_MODELS)
        if self.api_keys.get(CONF_DEEPSEEK_API_KEY):
            schema_dict[vol.Optional(CONF_DEEPSEEK_MODEL, default=DEFAULT_DEEPSEEK_MODEL)] = vol.In(DEEPSEEK_MODELS)
        if self.api_keys.get(CONF_GROQ_API_KEY):
            schema_dict[vol.Optional(CONF_GROQ_MODEL, default=DEFAULT_GROQ_MODEL)] = vol.In(GROQ_MODELS)
        if self.api_keys.get(CONF_OPENROUTER_API_KEY):
            schema_dict[vol.Optional(CONF_OPENROUTER_MODEL, default=DEFAULT_OPENROUTER_MODEL)] = vol.In(OPENROUTER_MODELS)
        if self.api_keys.get(CONF_OLLAMA_URL):
            schema_dict[vol.Optional(CONF_OLLAMA_MODEL, default=DEFAULT_OLLAMA_MODEL)] = str

        schema_dict.update(
            {
                vol.Required(CONF_SCAN_MODE, default="live"): vol.In(list(SCAN_MODES.keys())),
                vol.Optional(CONF_SCAN_FREQUENCY, default=1): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=24)
                ),
                vol.Optional(CONF_FORCE_FULL_BACKUP, default=False): bool,
            }
        )

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(schema_dict),
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Déclenche la réauthentification suite à une clé révoquée ou invalide."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirme la nouvelle clé API lors de la réauthentification."""
        errors: dict[str, str] = {}
        if user_input is not None:
            new_key = str(user_input.get(CONF_API_KEY, "")).strip()
            try:
                await validate_api_key(self.hass, new_key)
                entry = self.hass.config_entries.async_get_entry(self.context.get("entry_id"))
                if entry:
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={**entry.data, CONF_API_KEY: new_key},
                    )
                    await self.hass.config_entries.async_reload(entry.entry_id)
                    return self.async_abort(reason="reauth_successful")
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): str}),
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Crée le gestionnaire d'options."""
        return DomolinkMistralOptionsFlowHandler(config_entry)


class DomolinkMistralOptionsFlowHandler(config_entries.OptionsFlow):
    """Gère la modification des paramètres et des clés Multi-IA post-installation."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialise le gestionnaire d'options."""
        self._config_entry = config_entry

    @property
    def config_entry(self) -> config_entries.ConfigEntry:
        """Retourne la configuration actuelle."""
        return self._config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> OptionsFlowResult:
        """Gère les options modifiables (clés API, mode Unique/Arène, modèles, backup)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            new_data = dict(self.config_entry.data)
            data_changed = False

            for field_name, provider in _PROVIDER_KEY_FIELDS:
                new_val = str(user_input.pop(field_name, "")).strip()
                if new_val and new_val != new_data.get(field_name, ""):
                    st = await validate_provider_key(self.hass, provider, new_val)
                    if st == "invalid_auth":
                        errors[field_name] = "invalid_auth"
                    elif st != "ok":
                        errors[field_name] = "cannot_connect"
                    else:
                        new_data[field_name] = new_val
                        data_changed = True

            if not errors:
                if data_changed:
                    self.hass.config_entries.async_update_entry(self.config_entry, data=new_data)
                return self.async_create_entry(title="", data=user_input)

        current_options = self.config_entry.options

        def _pick(key: str, allowed: list[str], default: str) -> str:
            v = current_options.get(key, default)
            return v if v in allowed else default

        current_ai_mode = current_options.get(CONF_AI_MODE, AI_MODE_SINGLE)
        current_primary = current_options.get(CONF_PRIMARY_PROVIDER, PROVIDER_MISTRAL)
        if current_primary not in AI_PROVIDERS:
            current_primary = PROVIDER_MISTRAL
        current_mode = current_options.get(CONF_SCAN_MODE, "live")
        current_freq = current_options.get(CONF_SCAN_FREQUENCY, 1)
        current_force_backup = bool(current_options.get(CONF_FORCE_FULL_BACKUP, False))
        current_show_sidebar = bool(
            current_options.get(
                CONF_SHOW_SIDEBAR_PANEL,
                self.config_entry.data.get(CONF_SHOW_SIDEBAR_PANEL, DEFAULT_SHOW_SIDEBAR_PANEL),
            )
        )

        schema_dict: dict[Any, Any] = {
            vol.Optional(field, default=""): str for field, _ in _PROVIDER_KEY_FIELDS
        }
        schema_dict.update(
            {
                vol.Required(CONF_AI_MODE, default=current_ai_mode): vol.In(AI_MODES),
                vol.Required(CONF_PRIMARY_PROVIDER, default=current_primary): vol.In(AI_PROVIDERS),
                vol.Required(CONF_MODEL, default=_pick(CONF_MODEL, MODELS, DEFAULT_MODEL)): vol.In(MODELS),
                vol.Optional(CONF_CLAUDE_MODEL, default=_pick(CONF_CLAUDE_MODEL, CLAUDE_MODELS, DEFAULT_CLAUDE_MODEL)): vol.In(CLAUDE_MODELS),
                vol.Optional(CONF_GEMINI_MODEL, default=_pick(CONF_GEMINI_MODEL, GEMINI_MODELS, DEFAULT_GEMINI_MODEL)): vol.In(GEMINI_MODELS),
                vol.Optional(CONF_OPENAI_MODEL, default=_pick(CONF_OPENAI_MODEL, OPENAI_MODELS, DEFAULT_OPENAI_MODEL)): vol.In(OPENAI_MODELS),
                vol.Optional(CONF_DEEPSEEK_MODEL, default=_pick(CONF_DEEPSEEK_MODEL, DEEPSEEK_MODELS, DEFAULT_DEEPSEEK_MODEL)): vol.In(DEEPSEEK_MODELS),
                vol.Optional(CONF_GROQ_MODEL, default=_pick(CONF_GROQ_MODEL, GROQ_MODELS, DEFAULT_GROQ_MODEL)): vol.In(GROQ_MODELS),
                vol.Optional(CONF_OPENROUTER_MODEL, default=_pick(CONF_OPENROUTER_MODEL, OPENROUTER_MODELS, DEFAULT_OPENROUTER_MODEL)): vol.In(OPENROUTER_MODELS),
                vol.Optional(CONF_OLLAMA_MODEL, default=str(current_options.get(CONF_OLLAMA_MODEL, DEFAULT_OLLAMA_MODEL))): str,
                vol.Required(CONF_SCAN_MODE, default=current_mode): vol.In(list(SCAN_MODES.keys())),
                vol.Optional(CONF_SCAN_FREQUENCY, default=current_freq): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=24)
                ),
                vol.Optional(CONF_FORCE_FULL_BACKUP, default=current_force_backup): bool,
                vol.Optional(CONF_SHOW_SIDEBAR_PANEL, default=current_show_sidebar): bool,
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema_dict),
            errors=errors,
        )


class InvalidAuth(HomeAssistantError):
    """Erreur : clé API invalide."""


class CannotConnect(HomeAssistantError):
    """Erreur : impossible de se connecter à l'API IA."""
