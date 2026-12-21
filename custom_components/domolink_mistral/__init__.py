"""Intégration DomoLink-Mistral pour Home Assistant.

Point d'entrée principal. Gère :
- L'initialisation et le déchargement de l'intégration
- L'enregistrement du panneau frontend (sidebar)
- La déclaration de tous les services (analyze, fix, ignore, all-auto)
- La planification des analyses (Live / Boot / Manuel)
- Le stockage persistant des erreurs ignorées
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.util import dt as dt_util
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store

from .const import (
    AI_MODE_SINGLE,
    CLAUDE_MODELS,
    CONF_AI_MODE,
    CONF_API_KEY,
    CONF_CLAUDE_API_KEY,
    CONF_CLAUDE_MODEL,
    CONF_FORCE_FULL_BACKUP,
    CONF_GEMINI_API_KEY,
    CONF_GEMINI_MODEL,
    CONF_MODEL,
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
    MODE_BOOT,
    MODE_LIVE,
    MODE_MANUAL,
    STORAGE_KEY,
    STORAGE_VERSION,
    VERSION,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "button", "switch", "conversation"]


@callback
def async_sync_sidebar_panel(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Enregistre ou retire le panneau latéral DomoLink-Mistral selon les options."""
    from homeassistant.components.frontend import (
        async_register_built_in_panel,
        async_remove_panel,
    )

    show_panel = bool(
        entry.options.get(
            CONF_SHOW_SIDEBAR_PANEL,
            entry.data.get(CONF_SHOW_SIDEBAR_PANEL, DEFAULT_SHOW_SIDEBAR_PANEL),
        )
    )
    if not show_panel:
        try:
            async_remove_panel(hass, "domolink_mistral")
        except Exception:
            pass
        return

    data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    mtime = data.get("panel_mtime", 0)
    try:
        async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="DomoLink-Mistral IA",
            sidebar_icon="mdi:brain",
            frontend_url_path="domolink_mistral",
            config={
                "_panel_custom": {
                    "name": "domolink-mistral-panel",
                    "module_url": f"/domolink_mistral_frontend/domolink-mistral-panel.js?v={VERSION}&t={mtime}",
                }
            },
            require_admin=True,
            update=True,
        )
    except Exception:
        pass

# ── Schémas de validation pour les services ──
# Définition explicite de extra=vol.ALLOW_EXTRA pour la compatibilité Home Assistant Core 2024.10+ / 2025+

SCHEMA_EMPTY = vol.Schema({}, extra=vol.ALLOW_EXTRA)

APPLY_FIX_SCHEMA = vol.Schema({
    vol.Required("fix_script"): vol.Any(str, list, dict),
    vol.Optional("issue_id"): cv.string,
}, extra=vol.ALLOW_EXTRA)

ISSUE_ID_SCHEMA = vol.Schema({
    vol.Required("issue_id"): cv.string,
}, extra=vol.ALLOW_EXTRA)

GENERATE_AUTOMATION_SCHEMA = vol.Schema({
    vol.Required("prompt"): cv.string,
}, extra=vol.ALLOW_EXTRA)

ANALYZE_IMAGE_SCHEMA = vol.Schema({
    vol.Optional("camera_entity_id"): cv.string,
    vol.Optional("image_path"): cv.string,
    vol.Optional("prompt"): cv.string,
    vol.Optional("model"): cv.string,
}, extra=vol.ALLOW_EXTRA)

DAILY_BRIEFING_SCHEMA = vol.Schema({
    vol.Optional("time_of_day", default="auto"): cv.string,
    vol.Optional("custom_instruction"): cv.string,
}, extra=vol.ALLOW_EXTRA)


async def _persist_state(data: dict) -> None:
    """Sauvegarde sur disque les anomalies, le score de santé, l'arène Multi-IA et l'historique des réparations."""
    try:
        await data["store"].async_save(
            {
                "ignored_ids": data.get("ignored_ids", []),
                "last_issues": [i for i in data.get("last_issues", []) if isinstance(i, dict)],
                "last_analysis": data.get("last_analysis"),
                "health_score": data.get("health_score", 100),
                "health_history": (data.get("health_history") or [])[-30:],
                "arena_summary": data.get("arena_summary", []),
                "repair_history": (data.get("repair_history") or [])[-50:],
            }
        )
    except Exception as err:  # pragma: no cover
        _LOGGER.warning("DomoLink-Mistral: Sauvegarde de l'état impossible: %s", err)


class _DomoLinkMistralStore(Store):
    """Store Home Assistant avec migration transparente v1 -> v2 (évite NotImplementedError)."""

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict,
    ) -> dict:
        """Migre le fichier de stockage v1 vers le schéma v2 sans perte de données."""
        _LOGGER.info(
            "DomoLink-Mistral IA: Migration du stockage v%s.%s -> v%s",
            old_major_version,
            old_minor_version,
            STORAGE_VERSION,
        )
        data = dict(old_data) if isinstance(old_data, dict) else {}
        data.setdefault("ignored_ids", [])
        data.setdefault("last_issues", [])
        data.setdefault("last_analysis", None)
        data.setdefault("health_score", 100)
        data.setdefault("health_history", [])
        data.setdefault("arena_summary", [])
        data.setdefault("repair_history", [])
        return data


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Configure DomoLink-Mistral depuis une entrée de configuration."""

    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})

    # ── Stockage persistant (migration transparente v1 -> v2) ──
    store = _DomoLinkMistralStore(hass, STORAGE_VERSION, STORAGE_KEY)
    stored_data = await store.async_load()
    ignored_ids: list[str] = stored_data.get("ignored_ids", []) if stored_data else []
    restored_issues: list = [
        i for i in (stored_data.get("last_issues", []) if stored_data else []) if isinstance(i, dict)
    ]
    restored_analysis = stored_data.get("last_analysis") if stored_data else None
    restored_health_score = int(stored_data.get("health_score", 100)) if stored_data else 100
    restored_health_history = stored_data.get("health_history", []) if stored_data else []
    restored_arena_summary = stored_data.get("arena_summary", []) if stored_data else []
    restored_repair_history = stored_data.get("repair_history", []) if stored_data else []

    cancel_listeners: list = []
    analysis_lock = asyncio.Lock()

    # ── Migration automatique des anciens modèles retirés ou incompatibles (Mistral, Gemini, Claude) ──
    options = dict(entry.options)
    options_changed = False
    for opt_key, allowed_models, fallback_model in (
        (CONF_MODEL, MODELS, DEFAULT_MODEL),
        (CONF_GEMINI_MODEL, GEMINI_MODELS, DEFAULT_GEMINI_MODEL),
        (CONF_CLAUDE_MODEL, CLAUDE_MODELS, DEFAULT_CLAUDE_MODEL),
    ):
        cur_val = options.get(opt_key)
        if cur_val and cur_val not in allowed_models:
            _LOGGER.warning(
                "DomoLink-Mistral IA: Le modèle '%s' (%s) n'est plus supporté. Migration automatique vers '%s'.",
                cur_val,
                opt_key,
                fallback_model,
            )
            options[opt_key] = fallback_model
            options_changed = True
    if options_changed:
        hass.config_entries.async_update_entry(entry, options=options)

    # ── Données de l'intégration ──
    hass.data[DOMAIN][entry.entry_id] = {
        "api_key": entry.data.get(CONF_API_KEY, ""),
        "gemini_api_key": entry.data.get(CONF_GEMINI_API_KEY, ""),
        "claude_api_key": entry.data.get(CONF_CLAUDE_API_KEY, ""),
        "options": options,
        "sensor": None,  # Sera peuplé par sensor.py
        "store": store,
        "ignored_ids": ignored_ids,
        "last_issues": restored_issues,
        "last_analysis": restored_analysis,
        "health_score": restored_health_score,
        "health_history": restored_health_history,
        "arena_summary": restored_arena_summary,
        "repair_history": restored_repair_history,
        "last_report_cache": {"timestamp": 0, "logs": ""},
        "cancel_listeners": cancel_listeners,
        "analysis_lock": analysis_lock,
    }

    _LOGGER.info(
        "DomoLink-Mistral IA initialisé — version: %s, modèle: %s, mode: %s",
        VERSION,
        options.get(CONF_MODEL, DEFAULT_MODEL),
        options.get(CONF_SCAN_MODE, "live"),
    )

    # ── Enregistrement du panneau frontend (sidebar) ──
    try:
        from homeassistant.components.http import StaticPathConfig
        have_static_path_config = True
    except ImportError:
        have_static_path_config = False

    from homeassistant.components.frontend import async_register_built_in_panel
    import os

    frontend_dir = os.path.join(os.path.dirname(__file__), "frontend")
    if hasattr(hass.http, "async_register_static_paths") and have_static_path_config:
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    "/domolink_mistral_frontend",
                    frontend_dir,
                    cache_headers=False,
                )
            ]
        )
    else:
        hass.http.register_static_path(
            "/domolink_mistral_frontend",
            frontend_dir,
            cache_headers=False,
        )

    panel_file = os.path.join(frontend_dir, "domolink-mistral-panel.js")
    def _get_mtime():
        return int(os.path.getmtime(panel_file)) if os.path.exists(panel_file) else 0

    mtime = await hass.async_add_executor_job(_get_mtime)
    hass.data[DOMAIN][entry.entry_id]["panel_mtime"] = mtime
    async_sync_sidebar_panel(hass, entry)

    # ── Commande WebSocket pour fournir l'intégralité des anomalies sans limite de taille recorder ──
    try:
        from homeassistant.components import websocket_api
        import voluptuous as vol

        ws_cmd_type = "domolink_mistral/get_issues"

        @websocket_api.websocket_command({
            vol.Required("type"): ws_cmd_type,
        })
        @websocket_api.require_admin
        @websocket_api.async_response
        async def ws_get_issues(
            hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
        ) -> None:
            """Retourne la liste complète des anomalies, le score de santé, le résumé Multi-IA et l'historique."""
            from .ai_providers import get_configured_providers

            data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
            all_issues = data.get("last_issues", [])
            ignored_ids = set(data.get("ignored_ids", []))
            active = [i for i in all_issues if isinstance(i, dict) and i.get("id") not in ignored_ids]
            ignored = [i for i in all_issues if isinstance(i, dict) and i.get("id") in ignored_ids]
            configured = [p for p, _, _ in get_configured_providers(data)]
            connection.send_result(
                msg["id"],
                {
                    "issues": active,
                    "ignored_issues": ignored,
                    "health_score": data.get("health_score", 100),
                    "health_history": data.get("health_history", []),
                    "arena_summary": data.get("arena_summary", []),
                    "ai_mode": (data.get("options") or {}).get(CONF_AI_MODE, AI_MODE_SINGLE),
                    "configured_providers": configured,
                    "repair_history": data.get("repair_history", []),
                },
            )

        @websocket_api.websocket_command({
            vol.Required("type"): "domolink_mistral/preview_fix",
            vol.Required("fix_script"): vol.Any(str, list, dict),
        })
        @websocket_api.require_admin
        @websocket_api.async_response
        async def ws_preview_fix(
            hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
        ) -> None:
            """Dry-Run et prévisualisation diff YAML avant exécution d'un correctif."""
            from .reparator import preview_fix

            res = await preview_fix(hass, msg["fix_script"])
            connection.send_result(msg["id"], res)

        @websocket_api.websocket_command({
            vol.Required("type"): "domolink_mistral/rollback_fix",
            vol.Required("backup_id"): str,
        })
        @websocket_api.require_admin
        @websocket_api.async_response
        async def ws_rollback_fix(
            hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
        ) -> None:
            """Restaure un fichier YAML depuis un backup_id (Undo 1 clic)."""
            from .reparator import rollback_fix

            res = await rollback_fix(hass, msg["backup_id"])
            connection.send_result(msg["id"], res)

        websocket_api.async_register_command(hass, ws_get_issues)
        websocket_api.async_register_command(hass, ws_preview_fix)
        websocket_api.async_register_command(hass, ws_rollback_fix)
    except Exception as ws_err:
        _LOGGER.warning("DomoLink-Mistral: Erreur enregistrement commande WS get_issues: %s", ws_err)

    # ── Écouteur de mise à jour des options (rechargement à chaud) ──
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # ═══════════════════════════════════════════════════════
    # SERVICES
    # ═══════════════════════════════════════════════════════

    async def _run_analysis():
        """Logique commune d'analyse utilisée par tous les déclencheurs (protégée par verrou)."""
        from .ai_providers import analyze_with_ai_orchestrator, get_configured_providers
        from .analyzer import get_recent_logs
        from .static_auditor import compute_health_score, run_static_audit
        import time

        if analysis_lock.locked():
            _LOGGER.warning("DomoLink-Mistral: Une analyse est déjà en cours. Requête ignorée.")
            return

        async with analysis_lock:
            sensor = hass.data[DOMAIN][entry.entry_id].get("sensor")
            start_time = time.monotonic()

            try:
                # ── Étape 1 : Collecte des données ──
                _LOGGER.info("DomoLink-Mistral: ═══ DÉBUT DE L'ANALYSE ═══")
                if sensor:
                    sensor.set_status("📊 [1/3] Collecte des données système, logs, automations, scripts...")

                entry_data = hass.data[DOMAIN][entry.entry_id]
                cache = entry_data.get("last_report_cache", {})
                now_ts = time.monotonic()
                if cache.get("logs") and (now_ts - cache.get("timestamp", 0) < 90):
                    _LOGGER.info("DomoLink-Mistral: Réutilisation du rapport récent (< 90s) pour garantir la reproductibilité parfaite.")
                    logs = cache["logs"]
                else:
                    logs = await get_recent_logs(hass)
                    if logs:
                        entry_data["last_report_cache"] = {"timestamp": now_ts, "logs": logs}

                if not logs:
                    _LOGGER.info("DomoLink-Mistral: Aucune donnée à analyser (système sain).")
                    if sensor:
                        sensor.update_issues([], hass.data[DOMAIN][entry.entry_id]["ignored_ids"])
                    return

                elapsed = round(time.monotonic() - start_time, 1)
                _LOGGER.info(
                    "DomoLink-Mistral: Collecte terminée en %ss — %s caractères récupérés.",
                    elapsed, len(logs),
                )

                # ── Étape 2 : Pré-audit statique déterministe + Envoi Multi-IA ──
                entry_data = hass.data[DOMAIN][entry.entry_id]
                static_res = await run_static_audit(hass)
                configured = get_configured_providers(entry_data)
                providers_label = " + ".join(p.capitalize() for p, _, _ in configured) or "Mistral"

                if sensor:
                    sensor.set_status(
                        f"🧠 [2/3] Analyse IA ({providers_label})... "
                        f"({len(logs)} caractères, peut prendre 20-60s)"
                    )

                _LOGGER.info(
                    "DomoLink-Mistral: Envoi de %s caractères vers %s...",
                    len(logs),
                    providers_label,
                )

                result = await analyze_with_ai_orchestrator(
                    hass, entry_data, logs, static_findings=static_res.findings
                )

                elapsed = round(time.monotonic() - start_time, 1)

                # ── Vérification des erreurs API (ex: 429 Too Many Requests, 401 Auth) ──
                if not result.get("success", True) or result.get("error"):
                    error_msg = result.get("error", "Erreur lors de l'appel à Mistral AI.")
                    error_type = result.get("error_type", "unknown")
                    _LOGGER.error("DomoLink-Mistral: Analyse échouée en %ss — %s", elapsed, error_msg)

                    if sensor:
                        sensor.set_error(error_msg)

                    if error_type == "rate_limit":
                        notif_title = "🚫 DomoLink-Mistral — Quota / Limite Dépassée (HTTP 429)"
                        notif_body = (
                            f"**Mistral AI a refusé la requête (HTTP 429 : Too Many Requests) :**\n\n"
                            f"{error_msg}\n\n"
                            f"💡 **Comment résoudre :**\n"
                            f"- Votre palier de requêtes par minute est atteint ou vos crédits API sont temporairement épuisés.\n"
                            f"- Vérifiez vos quotas et votre plan sur le portail officiel [console.mistral.ai](https://console.mistral.ai).\n"
                            f"- Patientez 1 à 2 minutes avant de relancer l'audit."
                        )
                    elif error_type == "auth_error":
                        notif_title = "🔑 DomoLink-Mistral — Clé API Invalide (HTTP 401)"
                        notif_body = (
                            f"**Authentification échouée auprès de Mistral AI :**\n\n"
                            f"{error_msg}\n\n"
                            f"💡 Rendez-vous dans *Paramètres > Appareils et Services > DomoLink-Mistral IA* pour mettre à jour votre clé API."
                        )
                    elif error_type in ("bad_request", "forbidden"):
                        notif_title = "⚙️ DomoLink-Mistral — Modèle incompatible ou accès refusé"
                        notif_body = (
                            f"**Erreur liée au modèle Mistral AI :**\n\n"
                            f"{error_msg}\n\n"
                            f"💡 **Solution :**\n"
                            f"- Rendez-vous dans *Paramètres > Appareils et Services > DomoLink-Mistral IA > Configurer*.\n"
                            f"- Sélectionnez un modèle actif recommandé comme **mistral-small-latest** ou **ministral-8b-latest**."
                        )
                    else:
                        notif_title = "⚠️ DomoLink-Mistral — Erreur d'analyse"
                        notif_body = f"**L'analyse IA n'a pas pu être finalisée :**\n\n{error_msg}"

                    await hass.services.async_call(
                        "persistent_notification",
                        "create",
                        {
                            "title": notif_title,
                            "message": notif_body,
                            "notification_id": "domolink_mistral_alert",
                        },
                    )
                    hass.bus.async_fire("domolink_mistral_analysis_error", {"error": error_msg, "error_type": error_type})
                    return

                _LOGGER.info("DomoLink-Mistral: Réponse Mistral reçue en %ss.", elapsed)

                # ── Étape 3 : Traitement des résultats ──
                if sensor:
                    sensor.set_status("📋 [3/3] Traitement et classement des résultats...")

                raw_issues = result.get("issues", []) if isinstance(result, dict) else []
                if isinstance(raw_issues, dict):
                    raw_issues = [raw_issues] if "id" in raw_issues else list(raw_issues.values())
                elif not isinstance(raw_issues, list):
                    raw_issues = []
                issues = [i for i in raw_issues if isinstance(i, dict)]

                # Stocker les résultats bruts + score de santé + résumé Arène Multi-IA
                now_iso = dt_util.now().isoformat()
                health_score = compute_health_score(issues)
                entry_bucket = hass.data[DOMAIN][entry.entry_id]
                entry_bucket["last_issues"] = issues
                entry_bucket["last_analysis"] = now_iso
                entry_bucket["health_score"] = health_score
                entry_bucket["arena_summary"] = result.get("arena_summary", [])
                history = list(entry_bucket.get("health_history") or [])
                history.append({"ts": now_iso, "score": health_score, "issues": len(issues)})
                entry_bucket["health_history"] = history[-30:]
                await _persist_state(entry_bucket)

                # Mettre à jour le capteur (avec filtre des ignorés)
                ignored = hass.data[DOMAIN][entry.entry_id]["ignored_ids"]
                if sensor:
                    sensor.update_issues(issues, ignored)

                # ── Résumé final ──
                elapsed = round(time.monotonic() - start_time, 1)
                high_count = sum(1 for i in issues if isinstance(i, dict) and i.get("severity") == "high")
                medium_count = sum(1 for i in issues if isinstance(i, dict) and i.get("severity") == "medium")
                low_count = sum(1 for i in issues if isinstance(i, dict) and i.get("severity") == "low")

                summary = (
                    f"✅ Analyse terminée en {elapsed}s — "
                    f"{len(issues)} problème(s) : "
                    f"🔴 {high_count} critique(s), "
                    f"🟠 {medium_count} moyen(s), "
                    f"🟢 {low_count} faible(s)"
                )

                _LOGGER.info("DomoLink-Mistral: %s", summary)

                if sensor:
                    sensor.set_status(summary)

                # Notification persistante avec résumé uniquement s'il y a des problèmes détectés
                if issues:
                    await hass.services.async_call(
                        "persistent_notification",
                        "create",
                        {
                            "title": "🧠 DomoLink-Mistral — Analyse terminée",
                            "message": (
                                f"**{len(issues)} problème(s)** détecté(s) en {elapsed}s :\n\n"
                                f"- 🔴 **{high_count}** critique(s)\n"
                                f"- 🟠 **{medium_count}** moyen(s)\n"
                                f"- 🟢 **{low_count}** faible(s)\n\n"
                                "Ouvrez le panneau **Mistral AI** dans la barre latérale."
                            ),
                            "notification_id": "domolink_mistral_alert",
                        },
                    )
                else:
                    _LOGGER.info("DomoLink-Mistral: Analyse terminée en %ss — aucun problème détecté.", elapsed)

            except Exception as e:
                elapsed = round(time.monotonic() - start_time, 1)
                error_msg = f"Erreur lors de l'analyse après {elapsed}s : {e}"
                _LOGGER.error("DomoLink-Mistral: %s", error_msg)
                if sensor:
                    sensor.set_status(f"❌ {error_msg}")

    async def handle_analyze_now(call):
        """Service : domolink_mistral.analyze_now (Non bloquant via tâche asynchrone)."""
        hass.async_create_task(_run_analysis())
        return {"status": "started"}

    async def handle_apply_fix(call):
        """Service : domolink_mistral.apply_fix"""
        from .reparator import trigger_backup, apply_fix

        fix_payload = call.data.get("fix_script")
        issue_id = call.data.get("issue_id")

        if not fix_payload:
            _LOGGER.error("DomoLink-Mistral: Aucun script de réparation fourni.")
            return

        sensor = hass.data[DOMAIN][entry.entry_id].get("sensor")
        if sensor:
            sensor.set_status("⏳ Application du correctif en cours...")

        data = hass.data[DOMAIN][entry.entry_id]
        force_full_backup = bool((data.get("options") or {}).get(CONF_FORCE_FULL_BACKUP, False))
        backup_ok = await trigger_backup(hass) if force_full_backup else True
        if backup_ok:
            # Récupérer le critère de vérification post-fix s'il existe sur l'issue
            v_hint = None
            if issue_id:
                for item in data.get("last_issues", []):
                    if isinstance(item, dict) and item.get("id") == issue_id:
                        v_hint = item.get("verification_hint")
                        break

            result = await apply_fix(hass, fix_payload, verification_hint=v_hint)
            _LOGGER.info("DomoLink-Mistral: Résultat du fix — %s", result)

            # Enregistrer dans l'historique persistant des réparations
            rep_hist = list(data.get("repair_history") or [])
            rep_hist.append(
                {
                    "ts": dt_util.now().isoformat(),
                    "issue_id": issue_id or "manual",
                    "success": bool(result.get("success")),
                    "verified": result.get("verified"),
                    "applied": result.get("applied", 0),
                    "skipped": result.get("skipped", 0),
                    "rollback_ids": result.get("rollback_ids", []),
                    "details": result.get("details", []),
                }
            )
            data["repair_history"] = rep_hist[-50:]

            # Si succès (et non contredit par la vérification post-fix), retirer l'issue résolue
            if result.get("success"):
                data["last_report_cache"] = {"timestamp": 0, "logs": ""}
            if result.get("success") and result.get("verified") is not False and issue_id and data.get("last_issues"):
                data["last_issues"] = [i for i in data["last_issues"] if isinstance(i, dict) and i.get("id") != issue_id]
                await _persist_state(data)
                if sensor:
                    sensor.update_issues(data["last_issues"], data["ignored_ids"])
                    verif_txt = " (vérifié ✅)" if result.get("verified") is True else ""
                    sensor.set_status(f"✅ Correctif appliqué avec succès ({result.get('applied')} action(s)){verif_txt}.")
            else:
                await _persist_state(data)
                if sensor:
                    sensor.set_status(f"Résultat: {result.get('applied')} appliqué(s), {result.get('skipped')} ignoré(s).")

            # Notification
            await hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": "🧠 DomoLink-Mistral — Correctif appliqué",
                    "message": (
                        f"**Résultat du correctif :**\n"
                        f"- Appliqué(s) : {result.get('applied')}\n"
                        f"- Ignoré(s) : {result.get('skipped')}\n\n"
                        f"Détails : {', '.join(result.get('details', [])) or 'OK'}"
                    ),
                    "notification_id": "domolink_mistral_fix_result",
                },
            )
        else:
            _LOGGER.error("DomoLink-Mistral: Sauvegarde échouée, réparation annulée.")
            if sensor:
                sensor.set_status("❌ Échec de la sauvegarde, réparation annulée.")

    async def handle_ignore_issue(call):
        """Service : domolink_mistral.ignore_issue"""
        issue_id = call.data.get("issue_id")
        if not issue_id:
            return

        data = hass.data[DOMAIN][entry.entry_id]
        data["last_report_cache"] = {"timestamp": 0, "logs": ""}
        if issue_id not in data["ignored_ids"]:
            data["ignored_ids"].append(issue_id)
            await _persist_state(data)

        # Rafraîchir le capteur
        sensor = data.get("sensor")
        if sensor and data.get("last_issues"):
            sensor.update_issues(data.get("last_issues", []), data["ignored_ids"])

        _LOGGER.info("DomoLink-Mistral: Erreur '%s' ignorée.", issue_id)

    async def handle_unignore_issue(call):
        """Service : domolink_mistral.unignore_issue"""
        issue_id = call.data.get("issue_id")
        if not issue_id:
            return

        data = hass.data[DOMAIN][entry.entry_id]
        data["last_report_cache"] = {"timestamp": 0, "logs": ""}
        if issue_id in data["ignored_ids"]:
            data["ignored_ids"].remove(issue_id)
            await _persist_state(data)

        sensor = data.get("sensor")
        if sensor and data.get("last_issues"):
            sensor.update_issues(data.get("last_issues", []), data["ignored_ids"])

        _LOGGER.info("DomoLink-Mistral: Erreur '%s' réactivée.", issue_id)

    async def handle_apply_all_fixes(call):
        """Service : domolink_mistral.apply_all_fixes"""
        from .reparator import trigger_backup, apply_fix

        data = hass.data[DOMAIN][entry.entry_id]
        issues = data.get("last_issues", [])
        ignored = data["ignored_ids"]
        sensor = data.get("sensor")

        # Filtrer les issues actives avec un auto_fix_script non-vide
        fixable = [
            i
            for i in issues
            if isinstance(i, dict)
            and i.get("id") not in ignored
            and i.get("auto_fix_script")
            and i["auto_fix_script"] != []
        ]

        if not fixable:
            _LOGGER.info("DomoLink-Mistral: Aucune correction automatique disponible.")
            if sensor:
                sensor.set_status("ℹ️ Aucune correction automatique disponible.")
            return

        if sensor:
            sensor.set_status(f"⏳ All Auto : Application de {len(fixable)} correctif(s)...")

        # Sauvegarde complète uniquement si activée dans les options (sinon snapshots instantanés)
        force_full_backup = bool((data.get("options") or {}).get(CONF_FORCE_FULL_BACKUP, False))
        backup_ok = await trigger_backup(hass) if force_full_backup else True
        if not backup_ok:
            _LOGGER.error("DomoLink-Mistral: Sauvegarde échouée, All Auto annulé.")
            if sensor:
                sensor.set_status("❌ Échec de la sauvegarde préalable, All Auto annulé.")
            return

        total_applied = 0
        total_skipped = 0
        all_details = []
        fixed_ids = set()

        for issue in fixable:
            result = await apply_fix(
                hass,
                issue["auto_fix_script"],
                verification_hint=issue.get("verification_hint"),
                only_safe=True,
            )
            total_applied += result["applied"]
            total_skipped += result["skipped"]
            all_details.extend(result.get("details", []))
            if result.get("success"):
                fixed_ids.add(issue.get("id"))

        # Retirer les issues résolues et invalider le cache de rapport
        data["last_report_cache"] = {"timestamp": 0, "logs": ""}
        data["last_issues"] = [i for i in data.get("last_issues", []) if isinstance(i, dict) and i.get("id") not in fixed_ids]
        await _persist_state(data)
        if sensor:
            sensor.update_issues(data["last_issues"], data["ignored_ids"])
            sensor.set_status(f"⚡ All Auto terminé : {total_applied} appliqué(s), {total_skipped} ignoré(s).")

        # Notification
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "🧠 DomoLink-Mistral — All Auto terminé",
                "message": (
                    f"**{total_applied} correctif(s) appliqué(s)** avec succès.\n"
                    f"{total_skipped} ignoré(s).\n\n"
                    f"Détails : {', '.join(all_details) or 'Terminé'}"
                ),
                "notification_id": "domolink_mistral_all_auto_result",
            },
        )

    async def handle_generate_automation(call):
        """Service : domolink_mistral.generate_automation"""
        from .mistral_api import generate_automation_with_mistral

        prompt = call.data.get("prompt", "").strip()
        if not prompt:
            _LOGGER.error("DomoLink-Mistral: Prompt vide pour la génération d'automation.")
            return {"success": False, "error": "Prompt vide"}

        api_key = hass.data[DOMAIN][entry.entry_id]["api_key"]
        model = hass.data[DOMAIN][entry.entry_id]["options"].get(
            "model", DEFAULT_MODEL
        )

        sensor = hass.data[DOMAIN][entry.entry_id].get("sensor")
        if sensor:
            sensor.set_status("✨ Génération de l'automation en cours par Mistral...")

        result = await generate_automation_with_mistral(hass, api_key, model, prompt)
        
        if result.get("success"):
            data = result.get("data", {})
            hass.data[DOMAIN][entry.entry_id]["last_generated_automation"] = data
            if sensor:
                sensor.set_status(f"✅ Automation '{data.get('title', 'Nouvelle automation')}' générée avec succès !")
            # Déclencher un event HA pour notifier le frontend
            hass.bus.async_fire("domolink_mistral_automation_generated", data)
            return data
        else:
            err = result.get("error", "Erreur inconnue")
            if sensor:
                sensor.set_status(f"❌ Échec génération automation : {err}")
            return {"success": False, "error": err}

    async def handle_analyze_image(call):
        """Service : domolink_mistral.analyze_image (Vision par Pixtral)."""
        import base64
        from .mistral_api import analyze_image_with_pixtral, PIXTRAL_DEFAULT_MODEL

        camera_entity_id = call.data.get("camera_entity_id")
        image_path = call.data.get("image_path")
        prompt = call.data.get(
            "prompt",
            "Décris précisément ce que tu vois sur cette image. Détecte les personnes, véhicules, colis, ouvertures ou anomalies.",
        )
        model = call.data.get("model", PIXTRAL_DEFAULT_MODEL)

        image_bytes = None
        mime_type = "image/jpeg"

        # Cas 1 : Capture directe depuis une caméra Home Assistant
        if camera_entity_id:
            try:
                from homeassistant.components import camera
                image = await camera.async_get_image(hass, camera_entity_id)
                image_bytes = image.content
                mime_type = image.content_type or "image/jpeg"
            except Exception as e:
                _LOGGER.error("DomoLink-Mistral Vision: Échec capture caméra %s: %s", camera_entity_id, e)
                return {"success": False, "error": f"Échec capture caméra : {e}"}

        # Cas 2 : Fichier image local
        elif image_path:
            if not hass.config.is_allowed_path(image_path):
                _LOGGER.error("DomoLink-Mistral Vision: Chemin d'accès interdit: %s", image_path)
                return {"success": False, "error": "Chemin de fichier non autorisé"}

            ext = os.path.splitext(image_path)[1].lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                _LOGGER.error("DomoLink-Mistral Vision: Format non supporté: %s", ext)
                return {"success": False, "error": "Format d'image non supporté (.jpg, .jpeg, .png, .webp uniquement)"}

            def _read_file():
                if os.path.getsize(image_path) > 10 * 1024 * 1024:
                    raise ValueError("Fichier trop volumineux (max 10 Mo)")
                with open(image_path, "rb") as f:
                    return f.read()

            try:
                image_bytes = await hass.async_add_executor_job(_read_file)
                if ext == ".png":
                    mime_type = "image/png"
                elif ext == ".webp":
                    mime_type = "image/webp"
                else:
                    mime_type = "image/jpeg"
            except Exception as e:
                _LOGGER.error("DomoLink-Mistral Vision: Échec lecture fichier %s: %s", image_path, e)
                return {"success": False, "error": f"Échec lecture fichier : {e}"}

        if not image_bytes:
            return {"success": False, "error": "Aucune source d'image fournie (camera_entity_id ou image_path requis)"}

        b64_str = base64.b64encode(image_bytes).decode("utf-8")
        api_key = hass.data[DOMAIN][entry.entry_id]["api_key"]

        sensor = hass.data[DOMAIN][entry.entry_id].get("sensor")
        if sensor:
            sensor.set_status("👁️ Analyse de l'image de caméra via Pixtral...")

        res = await analyze_image_with_pixtral(
            hass, api_key=api_key, base64_image=b64_str, prompt=prompt, model=model, mime_type=mime_type
        )

        if res.get("success"):
            data = res.get("data", {})
            if sensor:
                sensor.set_status(f"👁️ Analyse caméra : {data.get('summary', 'Terminée')}")
            hass.bus.async_fire("domolink_mistral_image_analyzed", data)
            return data
        else:
            err = res.get("error", "Erreur inconnue")
            if sensor:
                sensor.set_status(f"❌ Échec analyse image : {err}")
            return {"success": False, "error": err}

    async def handle_generate_daily_briefing(call):
        """Service : domolink_mistral.generate_daily_briefing (Briefing matinal/soirée)."""
        from .analyzer import sanitize_logs
        from .mistral_api import generate_daily_briefing_with_mistral

        time_of_day = call.data.get("time_of_day", "auto")
        custom_instruction = call.data.get("custom_instruction", "")

        if time_of_day == "auto":
            from homeassistant.util import dt as dt_util
            hour = dt_util.now().hour
            time_of_day = "morning" if hour < 14 else "evening"

        # Collecte synthétique des données
        summary_lines = []
        
        # Météo
        weather_states = [s for s in hass.states.async_all("weather")]
        if weather_states:
            w = weather_states[0]
            summary_lines.append(f"Météo actuelle : {w.state}, Température : {w.attributes.get('temperature')}°C, Humidité : {w.attributes.get('humidity')}%")

        # Lumières allumées
        lights_on = [s.attributes.get("friendly_name", s.entity_id) for s in hass.states.async_all("light") if s.state == "on"]
        if lights_on:
            summary_lines.append(f"Lumières allumées ({len(lights_on)}) : {', '.join(lights_on[:10])}")
        else:
            summary_lines.append("Toutes les lumières sont éteintes.")

        # Portes / Fenêtres ouvertes
        openings = [s.attributes.get("friendly_name", s.entity_id) for s in hass.states.async_all("binary_sensor") if s.attributes.get("device_class") in ("door", "window", "garage_door", "opening") and s.state == "on"]
        if openings:
            summary_lines.append(f"⚠️ Ouvertures ouvertes ({len(openings)}) : {', '.join(openings)}")
        else:
            summary_lines.append("Toutes les portes et fenêtres sont fermées.")

        # Batteries faibles (<20%)
        low_batteries = [
            f"{s.attributes.get('friendly_name', s.entity_id)} ({s.state}%)"
            for s in hass.states.async_all("sensor")
            if s.attributes.get("device_class") == "battery" and s.state.replace(".", "", 1).isdigit() and float(s.state) < 20
        ]
        if low_batteries:
            summary_lines.append(f"⚠️ Batteries faibles : {', '.join(low_batteries)}")

        system_data = sanitize_logs("\n".join(summary_lines))
        api_key = hass.data[DOMAIN][entry.entry_id]["api_key"]
        model = hass.data[DOMAIN][entry.entry_id]["options"].get("model", DEFAULT_MODEL)

        sensor = hass.data[DOMAIN][entry.entry_id].get("sensor")
        if sensor:
            sensor.set_status("📰 Génération du Smart Briefing en cours...")

        res = await generate_daily_briefing_with_mistral(
            hass, api_key=api_key, model=model, system_data=system_data, time_of_day=time_of_day, custom_instruction=custom_instruction
        )

        if res.get("success"):
            data = res.get("data", {})
            if sensor:
                sensor.set_status("✅ Briefing généré avec succès !")
            hass.bus.async_fire("domolink_mistral_daily_briefing_generated", data)
            return data
        else:
            err = res.get("error", "Erreur inconnue")
            if sensor:
                sensor.set_status(f"❌ Échec briefing : {err}")
            return {"success": False, "error": err}

    # ── Enregistrement des services ──
    from homeassistant.helpers.service import async_register_admin_service

    # Services d'administration (exécution de correctifs et analyses)
    async_register_admin_service(hass, DOMAIN, "apply_fix", handle_apply_fix, schema=APPLY_FIX_SCHEMA)
    async_register_admin_service(hass, DOMAIN, "apply_all_fixes", handle_apply_all_fixes, schema=SCHEMA_EMPTY)

    # Services de diagnostic et d'assistance IA (réservés aux administrateurs pour protéger le quota et les accès système)
    async_register_admin_service(hass, DOMAIN, "analyze_now", handle_analyze_now, schema=SCHEMA_EMPTY)
    async_register_admin_service(hass, DOMAIN, "ignore_issue", handle_ignore_issue, schema=ISSUE_ID_SCHEMA)
    async_register_admin_service(hass, DOMAIN, "unignore_issue", handle_unignore_issue, schema=ISSUE_ID_SCHEMA)
    async_register_admin_service(
        hass, DOMAIN, "generate_automation", handle_generate_automation,
        schema=GENERATE_AUTOMATION_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    async_register_admin_service(
        hass, DOMAIN, "analyze_image", handle_analyze_image,
        schema=ANALYZE_IMAGE_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    async_register_admin_service(
        hass, DOMAIN, "generate_daily_briefing", handle_generate_daily_briefing,
        schema=DAILY_BRIEFING_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )

    # ═══════════════════════════════════════════════════════
    # PLANIFICATION DES ANALYSES (Live / Boot / Manuel)
    # ═══════════════════════════════════════════════════════

    scan_mode = entry.options.get(CONF_SCAN_MODE, MODE_MANUAL)

    if scan_mode == MODE_LIVE:
        frequency = entry.options.get(CONF_SCAN_FREQUENCY, 1)
        interval_hours = max(1, 24 // frequency)
        _LOGGER.info(
            "DomoLink-Mistral: Mode Live activé — analyse toutes les %sh.", interval_hours
        )

        async def _live_callback(_now):
            await _run_analysis()

        cancel = async_track_time_interval(
            hass, _live_callback, timedelta(hours=interval_hours)
        )
        cancel_listeners.append(cancel)

    elif scan_mode == MODE_BOOT:
        _LOGGER.info("DomoLink-Mistral: Mode Boot activé — analyse 3 min après démarrage.")

        async def _at_started(hass):
            async def _delayed_analysis(_now):
                await _run_analysis()

            cancel = async_call_later(hass, 180, _delayed_analysis)
            cancel_listeners.append(cancel)

        cancel_started = async_at_started(hass, _at_started)
        cancel_listeners.append(cancel_started)

    else:
        _LOGGER.info("DomoLink-Mistral: Mode Manuel — analyse uniquement à la demande.")

    # ── Charger d'abord la plateforme sensor ──
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])

    # ── Charger les autres plateformes dépendantes ──
    remaining_platforms = [p for p in PLATFORMS if p != "sensor"]
    if remaining_platforms:
        await hass.config_entries.async_forward_entry_setups(entry, remaining_platforms)

    return True


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Recharge l'intégration lorsque les options sont modifiées."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Décharge proprement l'intégration."""
    # Annuler tous les timers/listeners
    data = hass.data[DOMAIN].get(entry.entry_id, {})
    for cancel in data.get("cancel_listeners", []):
        try:
            cancel()
        except Exception:
            pass

    # Désenregistrer les services
    for service_name in [
        "analyze_now",
        "apply_fix",
        "ignore_issue",
        "unignore_issue",
        "apply_all_fixes",
        "generate_automation",
        "analyze_image",
        "generate_daily_briefing",
    ]:
        hass.services.async_remove(DOMAIN, service_name)

    # Supprimer le panneau latéral
    try:
        from homeassistant.components.frontend import async_remove_panel
        async_remove_panel(hass, "domolink_mistral")
    except Exception:
        pass

    # Décharger les plateformes
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unload_ok
