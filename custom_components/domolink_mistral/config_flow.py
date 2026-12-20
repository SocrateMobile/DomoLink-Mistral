"""Config flow Multi-IA pour l'intégration DomoLink-Mistral IA (v4.0.0).

Étape 1 : Saisie et validation d'1, 2 ou 3 clés API (Mistral AI, Google Gemini, Anthropic Claude)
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
    CONF_FORCE_FULL_BACKUP,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_MODEL,
    CONF_PRIMARY_PROVIDER,
    CONF_SCAN_FREQUENCY,
    CONF_SCAN_MODE,
    CONF_SHOW_SIDEBAR_PANEL,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MODEL,
    DEFAULT_SHOW_SIDEBAR_PANEL,
    DOMAIN,
    GEMINI_MODELS,
    MODELS,
    PROVIDER_CLAUDE,
    PROVIDER_GEMINI,
    PROVIDER_MISTRAL,
    SCAN_MODES,
)

_LOGGER = logging.getLogger(__name__)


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
        self.api_key: str = ""
        self.gemini_api_key: str = ""
        self.claude_api_key: str = ""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Étape 1 : Saisie d'1, 2 ou 3 clés API (Mistral, Gemini, Claude)."""
        errors: dict[str, str] = {}

        await self.async_set_unique_id("domolink_mistral")
        self._abort_if_unique_id_configured()

        if user_input is not None:
            m_key = str(user_input.get(CONF_API_KEY, "")).strip()
            g_key = str(user_input.get(CONF_GEMINI_API_KEY, "")).strip()
            c_key = str(user_input.get(CONF_CLAUDE_API_KEY, "")).strip()

            if not m_key and not g_key and not c_key:
                errors["base"] = "no_api_key"
            else:
                # Valider chaque clé fournie sans jamais logger la clé
                for field_name, provider, key_val in (
                    (CONF_API_KEY, PROVIDER_MISTRAL, m_key),
                    (CONF_GEMINI_API_KEY, PROVIDER_GEMINI, g_key),
                    (CONF_CLAUDE_API_KEY, PROVIDER_CLAUDE, c_key),
                ):
                    if not key_val:
                        continue
                    try:
                        st = await validate_provider_key(self.hass, provider, key_val)
                        if st == "invalid_auth":
                            errors[field_name] = "invalid_auth"
                        elif st != "ok":
                            errors[field_name] = "cannot_connect"
                    except Exception:
                        _LOGGER.exception("Erreur inattendue lors de la validation du fournisseur %s", provider)
                        errors[field_name] = "unknown"

                if not errors:
                    self.api_key = m_key
                    self.gemini_api_key = g_key
                    self.claude_api_key = c_key
                    return await self.async_step_settings()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_API_KEY, default=""): str,
                    vol.Optional(CONF_GEMINI_API_KEY, default=""): str,
                    vol.Optional(CONF_CLAUDE_API_KEY, default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Étape 2 : Choix du mode (Unique vs Multi-IA Concurrence), modèles et scan."""
        configured_providers = [
            p
            for p, k in (
                (PROVIDER_MISTRAL, self.api_key),
                (PROVIDER_GEMINI, self.gemini_api_key),
                (PROVIDER_CLAUDE, self.claude_api_key),
            )
            if k
        ] or [PROVIDER_MISTRAL]

        if user_input is not None:
            return self.async_create_entry(
                title="DomoLink-Mistral IA",
                data={
                    CONF_API_KEY: self.api_key,
                    CONF_GEMINI_API_KEY: self.gemini_api_key,
                    CONF_CLAUDE_API_KEY: self.claude_api_key,
                },
                options=user_input,
            )

        default_mode = AI_MODE_ARENA if len(configured_providers) > 1 else AI_MODE_SINGLE
        provider_choices = {p: AI_PROVIDERS[p] for p in configured_providers}

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AI_MODE, default=default_mode): vol.In(AI_MODES),
                    vol.Required(CONF_PRIMARY_PROVIDER, default=configured_providers[0]): vol.In(provider_choices),
                    vol.Required(CONF_MODEL, default=DEFAULT_MODEL): vol.In(MODELS),
                    vol.Optional(CONF_GEMINI_MODEL, default=DEFAULT_GEMINI_MODEL): vol.In(GEMINI_MODELS),
                    vol.Optional(CONF_CLAUDE_MODEL, default=DEFAULT_CLAUDE_MODEL): vol.In(CLAUDE_MODELS),
                    vol.Required(CONF_SCAN_MODE, default="live"): vol.In(list(SCAN_MODES.keys())),
                    vol.Optional(CONF_SCAN_FREQUENCY, default=1): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=24)
                    ),
                    vol.Optional(CONF_FORCE_FULL_BACKUP, default=False): bool,
                }
            ),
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

            for field_name, provider in (
                (CONF_API_KEY, PROVIDER_MISTRAL),
                (CONF_GEMINI_API_KEY, PROVIDER_GEMINI),
                (CONF_CLAUDE_API_KEY, PROVIDER_CLAUDE),
            ):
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
        current_model = current_options.get(CONF_MODEL, DEFAULT_MODEL)
        if current_model not in MODELS:
            current_model = DEFAULT_MODEL
        current_gemini = current_options.get(CONF_GEMINI_MODEL, DEFAULT_GEMINI_MODEL)
        if current_gemini not in GEMINI_MODELS:
            current_gemini = DEFAULT_GEMINI_MODEL
        current_claude = current_options.get(CONF_CLAUDE_MODEL, DEFAULT_CLAUDE_MODEL)
        if current_claude not in CLAUDE_MODELS:
            current_claude = DEFAULT_CLAUDE_MODEL
        current_ai_mode = current_options.get(CONF_AI_MODE, AI_MODE_SINGLE)
        current_primary = current_options.get(CONF_PRIMARY_PROVIDER, PROVIDER_MISTRAL)
        current_mode = current_options.get(CONF_SCAN_MODE, "live")
        current_freq = current_options.get(CONF_SCAN_FREQUENCY, 1)
        current_force_backup = bool(current_options.get(CONF_FORCE_FULL_BACKUP, False))
        current_show_sidebar = bool(
            current_options.get(
                CONF_SHOW_SIDEBAR_PANEL,
                self.config_entry.data.get(CONF_SHOW_SIDEBAR_PANEL, DEFAULT_SHOW_SIDEBAR_PANEL),
            )
        )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_API_KEY, default=""): str,
                    vol.Optional(CONF_GEMINI_API_KEY, default=""): str,
                    vol.Optional(CONF_CLAUDE_API_KEY, default=""): str,
                    vol.Required(CONF_AI_MODE, default=current_ai_mode): vol.In(AI_MODES),
                    vol.Required(CONF_PRIMARY_PROVIDER, default=current_primary): vol.In(AI_PROVIDERS),
                    vol.Required(CONF_MODEL, default=current_model): vol.In(MODELS),
                    vol.Optional(CONF_GEMINI_MODEL, default=current_gemini): vol.In(GEMINI_MODELS),
                    vol.Optional(CONF_CLAUDE_MODEL, default=current_claude): vol.In(CLAUDE_MODELS),
                    vol.Required(CONF_SCAN_MODE, default=current_mode): vol.In(list(SCAN_MODES.keys())),
                    vol.Optional(CONF_SCAN_FREQUENCY, default=current_freq): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=24)
                    ),
                    vol.Optional(CONF_FORCE_FULL_BACKUP, default=current_force_backup): bool,
                    vol.Optional(CONF_SHOW_SIDEBAR_PANEL, default=current_show_sidebar): bool,
                }
            ),
            errors=errors,
        )


class InvalidAuth(HomeAssistantError):
    """Erreur : clé API invalide."""


class CannotConnect(HomeAssistantError):
    """Erreur : impossible de se connecter à l'API IA."""
