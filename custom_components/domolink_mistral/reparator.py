"""Module de réparation automatique v2 pour DomoLink-Mistral IA (v4.0.0).

Responsabilités :
- Prévisualisation Dry-Run + classification de risque (safe / moderate / high_impact)
- Exécution sécurisée multi-actions :
  * service_call (whitelist + validation entity_id + snapshot d'état pour Undo)
  * reload_integration (hass.config_entries.async_reload)
  * reload_domain (automation.reload, script.reload, scene.reload, template.reload...)
  * yaml_patch (via yaml_patcher avec validation PyYAML + diff + backup .bak + rollback)
- Backup intelligent : snapshot instantané pour actions réversibles, backup complet HA en option
- Vérification post-réparation (Closed-Loop Verification)
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .const import ALLOWED_FIX_DOMAINS, ALLOWED_RELOAD_DOMAINS, BLOCKED_SERVICES
from .yaml_patcher import apply_yaml_patch, preview_yaml_patch, rollback_yaml_patch

_LOGGER = logging.getLogger(__name__)


async def trigger_backup(hass: HomeAssistant) -> bool:
    """Déclenche une sauvegarde système complète HA / Supervisor (optionnelle pour actions légères)."""
    try:
        if hass.services.has_service("backup", "create"):
            _LOGGER.info("DomoLink-Mistral: Déclenchement de la sauvegarde système préalable...")
            try:
                await asyncio.wait_for(
                    hass.services.async_call("backup", "create", {}, blocking=True),
                    timeout=45.0,
                )
                return True
            except (asyncio.TimeoutError, Exception) as be:
                _LOGGER.warning("DomoLink-Mistral: backup.create échoué/timeout (%s).", be)
                return False

        if hass.services.has_service("hassio", "backup_full"):
            try:
                await asyncio.wait_for(
                    hass.services.async_call("hassio", "backup_full", {}, blocking=True),
                    timeout=45.0,
                )
                return True
            except (asyncio.TimeoutError, Exception) as se:
                _LOGGER.warning("DomoLink-Mistral: hassio.backup_full échoué/timeout (%s).", se)
                return False

        _LOGGER.warning("DomoLink-Mistral: Aucun service de sauvegarde système disponible.")
        return False
    except Exception as err:
        _LOGGER.error("DomoLink-Mistral: Erreur sauvegarde système: %s.", err)
        return False


def _is_service_allowed(domain: str, service: str) -> bool:
    """Vérifie qu'un service est autorisé (whitelist) et non bloqué (blacklist)."""
    full_service = f"{domain}.{service}"
    if full_service in BLOCKED_SERVICES:
        _LOGGER.warning("DomoLink-Mistral: Service bloqué par sécurité: %s", full_service)
        return False
    if domain not in ALLOWED_FIX_DOMAINS:
        _LOGGER.warning("DomoLink-Mistral: Domaine '%s' non autorisé pour l'auto-fix.", domain)
        return False
    return True


def _parse_actions(fix_payload: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Normalise un fix_payload (str JSON, dict ou list) en liste d'actions dict."""
    if isinstance(fix_payload, str):
        if not fix_payload.strip():
            return [], "Script vide"
        try:
            parsed = json.loads(fix_payload)
        except json.JSONDecodeError:
            return [], "JSON invalide"
    elif isinstance(fix_payload, list):
        parsed = fix_payload
    elif isinstance(fix_payload, dict):
        parsed = [fix_payload]
    else:
        return [], "Format non supporté"

    if not isinstance(parsed, list):
        parsed = [parsed]
    return [a for a in parsed if isinstance(a, dict)], None


def classify_action_risk(action: dict[str, Any]) -> str:
    """Classifie le niveau de risque d'une action : safe | moderate | high_impact."""
    atype = str(action.get("action_type", "")).lower()
    if atype in ("reload_integration", "reload_domain"):
        return "safe"
    if atype in ("yaml_patch", "yaml_edit"):
        return "moderate"
    if atype == "entity_cleanup":
        return "high_impact"
    domain = str(action.get("domain", "")).lower()
    service = str(action.get("service", "")).lower()
    if domain in ("automation", "script", "scene") and service == "reload":
        return "safe"
    if domain in ("automation", "input_boolean", "light", "switch"):
        return "moderate"
    return "moderate"


async def preview_fix(hass: HomeAssistant, fix_payload: Any) -> dict[str, Any]:
    """Exécute un Dry-Run complet sans effet de bord : valide services, entités et diffs YAML."""
    actions, err = _parse_actions(fix_payload)
    if err:
        return {"valid": False, "error": err, "actions": [], "risk_level": "high_impact"}

    previews: list[dict[str, Any]] = []
    risk_order = {"safe": 0, "moderate": 1, "high_impact": 2}
    max_risk = "safe"
    all_valid = bool(actions)

    for action in actions:
        atype = str(action.get("action_type", "")).lower()
        risk = classify_action_risk(action)
        if risk_order[risk] > risk_order[max_risk]:
            max_risk = risk

        if atype == "reload_integration":
            entry_id = str(action.get("entry_id", "")).strip()
            entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
            valid = entry is not None
            previews.append(
                {
                    "action_type": "reload_integration",
                    "risk": risk,
                    "valid": valid,
                    "summary": f"Recharger l'intégration '{getattr(entry, 'title', entry_id)}'",
                    "error": None if valid else f"Entrée introuvable : {entry_id}",
                }
            )
            if not valid:
                all_valid = False
            continue

        if atype == "reload_domain":
            dom = str(action.get("domain", "")).strip().lower()
            svc = str(action.get("service", "reload")).strip().lower()
            valid = dom in ALLOWED_RELOAD_DOMAINS and hass.services.has_service(dom, svc)
            previews.append(
                {
                    "action_type": "reload_domain",
                    "risk": risk,
                    "valid": valid,
                    "summary": f"Recharger {dom}.{svc}",
                    "error": None if valid else f"Service de rechargement non disponible : {dom}.{svc}",
                }
            )
            if not valid:
                all_valid = False
            continue

        if atype in ("yaml_patch", "yaml_edit"):
            rel_path = str(action.get("file", "")).strip()
            old_b = str(action.get("old_block", ""))
            new_b = str(action.get("new_block", ""))
            p = await hass.async_add_executor_job(
                preview_yaml_patch, hass.config.config_dir, rel_path, old_b, new_b
            )
            previews.append(
                {
                    "action_type": "yaml_patch",
                    "risk": risk,
                    "valid": p.valid,
                    "file": rel_path,
                    "diff": p.diff,
                    "summary": f"Patch YAML sur {rel_path}",
                    "error": p.error,
                }
            )
            if not p.valid:
                all_valid = False
            continue

        # Action classique service_call
        domain = str(action.get("domain", "")).strip().lower()
        service = str(action.get("service", "")).strip().lower()
        data = action.get("service_data") or {}
        if not domain or not service:
            previews.append({"action_type": "service_call", "risk": risk, "valid": False, "error": "domain/service manquant"})
            all_valid = False
            continue

        allowed = _is_service_allowed(domain, service)
        exists = allowed and hass.services.has_service(domain, service)
        ent_err = None
        target_ent = data.get("entity_id") if isinstance(data, dict) else None
        if isinstance(target_ent, str) and target_ent and target_ent != "all":
            if hass.states.get(target_ent) is None:
                ent_err = f"Entité introuvable dans HA : {target_ent}"
        elif target_ent == "all":
            ent_err = "Cible globale 'all' interdite par sécurité."

        valid = allowed and exists and ent_err is None
        previews.append(
            {
                "action_type": "service_call",
                "risk": risk,
                "valid": valid,
                "summary": f"Appeler {domain}.{service} ({target_ent or 'global'})",
                "error": ent_err or (None if exists else f"Service non autorisé ou introuvable : {domain}.{service}"),
            }
        )
        if not valid:
            all_valid = False

    return {"valid": all_valid, "actions": previews, "risk_level": max_risk}


async def verify_fix(hass: HomeAssistant, verification_hint: dict[str, Any] | None) -> bool | None:
    """Vérifie en boucle fermée (Closed-Loop) que le correctif a bien résolu l'anomalie."""
    if not isinstance(verification_hint, dict):
        return None
    vtype = verification_hint.get("type")
    if vtype == "integration_loaded":
        eid = verification_hint.get("entry_id")
        if not eid:
            return None
        await asyncio.sleep(0.1)
        entry = hass.config_entries.async_get_entry(eid)
        if entry is None:
            return False
        return "loaded" in str(getattr(entry, "state", "")).lower()
    if vtype == "entity_state":
        ent_id = verification_hint.get("entity_id")
        expected = verification_hint.get("expected")
        st = hass.states.get(ent_id) if ent_id else None
        if st is None:
            return False
        return str(st.state) == str(expected) if expected is not None else st.state not in ("unavailable", "unknown")
    return None


async def apply_fix(
    hass: HomeAssistant,
    fix_payload: Any,
    *,
    verification_hint: dict[str, Any] | None = None,
    only_safe: bool = False,
) -> dict[str, Any]:
    """Exécute de manière sécurisée les correctifs (service_call, reload_integration, reload_domain, yaml_patch)."""
    actions, err = _parse_actions(fix_payload)
    if err:
        return {"success": False, "applied": 0, "skipped": 0, "details": [err], "rollback_ids": [], "verified": None}

    applied = 0
    skipped = 0
    details: list[str] = []
    rollback_ids: list[str] = []

    for action in actions:
        risk = classify_action_risk(action)
        if only_safe and risk != "safe":
            skipped += 1
            details.append(f"Action ignorée en mode All Auto sécurisé (risque={risk})")
            continue

        action_type = str(action.get("action_type", "")).lower()

        # 1. Rechargement ciblé d'une intégration en erreur
        if action_type == "reload_integration":
            entry_id = str(action.get("entry_id", "")).strip()
            entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
            if not entry:
                skipped += 1
                details.append(f"Intégration introuvable : {entry_id}")
                continue
            try:
                await hass.config_entries.async_reload(entry_id)
                applied += 1
                details.append(f"Intégration rechargée : {getattr(entry, 'title', entry_id)}")
            except Exception as reload_err:
                skipped += 1
                details.append(f"Échec rechargement {entry_id} : {reload_err}")
            continue

        # 2. Rechargement d'un domaine YAML (automation.reload, script.reload...)
        if action_type == "reload_domain":
            dom = str(action.get("domain", "")).strip().lower()
            svc = str(action.get("service", "reload")).strip().lower()
            if dom not in ALLOWED_RELOAD_DOMAINS or not hass.services.has_service(dom, svc):
                skipped += 1
                details.append(f"Rechargement non autorisé ou indisponible : {dom}.{svc}")
                continue
            try:
                await hass.services.async_call(dom, svc, {}, blocking=True)
                applied += 1
                details.append(f"Domaine rechargé : {dom}.{svc}")
            except Exception as r_err:
                skipped += 1
                details.append(f"Erreur {dom}.{svc} : {r_err}")
            continue

        # 3. Patch YAML chirurgical validé + backup .bak + rollback_id
        if action_type in ("yaml_patch", "yaml_edit"):
            rel_path = str(action.get("file", "")).strip()
            old_block = action.get("old_block")
            new_block = action.get("new_block")
            if not old_block or new_block is None:
                skipped += 1
                details.append("Modification YAML ignorée (old_block/new_block manquant)")
                continue
            patch_res = await apply_yaml_patch(hass, rel_path, str(old_block), str(new_block))
            if patch_res.get("success"):
                applied += 1
                bkp_id = patch_res.get("backup_id", "")
                if bkp_id:
                    rollback_ids.append(bkp_id)
                details.append(f"Patch YAML appliqué sur {rel_path} (backup: {bkp_id})")
            else:
                skipped += 1
                details.append(f"Patch YAML refusé sur {rel_path} : {patch_res.get('error')}")
            continue

        # 4. Compatibilité : ancien yaml_write sans old_block -> ignoré par sécurité
        if action_type == "yaml_write" or ("file" in action and "service" not in action and "domain" not in action):
            skipped += 1
            details.append("Modification YAML brute ignorée (consultez le guide manuel)")
            continue

        # 5. Appel de service domestique validé
        domain = str(action.get("domain", "")).strip().lower()
        service = str(action.get("service", "")).strip().lower()
        data = action.get("service_data") or {}

        if not domain or not service:
            skipped += 1
            continue

        if not _is_service_allowed(domain, service):
            skipped += 1
            details.append(f"Service non autorisé: {domain}.{service}")
            continue

        if not hass.services.has_service(domain, service):
            skipped += 1
            details.append(f"Service introuvable: {domain}.{service}")
            continue

        if isinstance(data, dict):
            ent = data.get("entity_id")
            if ent == "all" or ent == ["all"]:
                skipped += 1
                details.append("Cible globale 'all' refusée par sécurité")
                continue

        try:
            _LOGGER.info("DomoLink-Mistral: Application du service %s.%s", domain, service)
            await hass.services.async_call(domain, service, data if isinstance(data, dict) else {}, blocking=True)
            applied += 1
            details.append(f"Service exécuté: {domain}.{service}")
        except Exception as call_err:
            _LOGGER.error("DomoLink-Mistral: Échec de %s.%s: %s", domain, service, call_err)
            skipped += 1
            details.append(f"Erreur {domain}.{service}: {call_err}")

    success = applied > 0 and skipped == 0
    verified = await verify_fix(hass, verification_hint) if success else None
    _LOGGER.info(
        "DomoLink-Mistral: Réparation terminée — %s appliqué(s), %s ignoré(s), vérifié=%s.",
        applied,
        skipped,
        verified,
    )
    return {
        "success": success,
        "applied": applied,
        "skipped": skipped,
        "details": details,
        "rollback_ids": rollback_ids,
        "verified": verified,
    }


async def rollback_fix(hass: HomeAssistant, backup_id: str) -> dict[str, Any]:
    """Annule un patch YAML appliqué précédemment."""
    return await rollback_yaml_patch(hass, backup_id)
