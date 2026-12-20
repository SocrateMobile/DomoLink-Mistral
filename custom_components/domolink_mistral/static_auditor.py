"""Moteur d'audit statique déterministe pour DomoLink-Mistral IA (v4.0.0).

Exécute des vérifications 100 % factuelles (0 token LLM, 0 hallucination) :
- Résolution complète de tous les !include (sur l'intégralité des fichiers, sans troncature)
- Détection des entités orphelines référencées dans automations/scripts/scenes
- Collecte des réparations natives Home Assistant (issue_registry)
- Regroupement intelligent des entités indisponibles par appareil / intégration
- Détection des conflits potentiels entre automations ciblant la même entité
- Santé de la base de données Recorder (taille DB SQLite)
- Calcul d'un score de santé global (0-100)
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import glob
import logging
import os
import re
from typing import Any

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_ENTITY_ID_RE = re.compile(
    r"\b((?:automation|binary_sensor|button|camera|climate|cover|fan|group|"
    r"input_boolean|input_datetime|input_number|input_select|input_text|"
    r"light|lock|media_player|number|person|scene|script|select|sensor|"
    r"switch|timer|vacuum|water_heater|weather)\.[a-z0-9_]+)\b"
)
_INCLUDE_RE = re.compile(
    r"!include(?:_dir_list|_dir_named|_dir_merge_list|_dir_merge_named)?\s+([^\s\n#]+)"
)


@dataclass
class StaticAuditResult:
    """Résultat structuré de l'audit statique déterministe."""

    findings: list[dict[str, Any]] = field(default_factory=list)
    ha_repairs_text: str = ""
    unavailable_grouped_text: str = ""
    orphan_entities_text: str = ""
    conflicts_text: str = ""
    recorder_health_text: str = ""
    health_score: int = 100


def _strip_yaml_comments(content: str) -> list[tuple[int, str]]:
    """Retourne les lignes (1-based) non commentées d'un fichier YAML."""
    out: list[tuple[int, str]] = []
    for idx, raw in enumerate(content.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        code_part = raw.split("#", 1)[0]
        if code_part.strip():
            out.append((idx, code_part))
    return out


def discover_all_yaml_files(config_dir: str) -> tuple[list[str], list[str]]:
    """Résout récursivement configuration.yaml et tous ses !include sur fichier COMPLET.

    Retourne (existing_files, missing_includes).
    Protégé contre le path traversal via os.path.realpath.
    """
    real_root = os.path.realpath(config_dir)
    discovered: list[str] = []
    seen: set[str] = set()
    missing: list[str] = []

    queue: list[str] = [os.path.join(real_root, "configuration.yaml")]
    for std_name in (
        "automations.yaml",
        "automation.yaml",
        "scripts.yaml",
        "script.yaml",
        "scenes.yaml",
        "scene.yaml",
    ):
        p = os.path.join(real_root, std_name)
        if os.path.exists(p) and p not in queue:
            queue.append(p)

    while queue:
        cur = queue.pop(0)
        real_cur = os.path.realpath(cur)
        # Protection path traversal stricte
        if not (real_cur == real_root or real_cur.startswith(real_root + os.sep)):
            continue
        if real_cur in seen:
            continue
        seen.add(real_cur)

        if os.path.isdir(real_cur):
            for yf in sorted(glob.glob(os.path.join(real_cur, "**", "*.yaml"), recursive=True)):
                if os.path.realpath(yf) not in seen:
                    queue.append(yf)
            continue

        if not os.path.exists(real_cur):
            missing.append(os.path.relpath(real_cur, real_root))
            continue

        discovered.append(real_cur)
        if os.path.basename(real_cur) == "secrets.yaml":
            continue

        try:
            with open(real_cur, "r", encoding="utf-8", errors="replace") as fh:
                full_content = fh.read()
        except OSError:
            continue

        for _, line in _strip_yaml_comments(full_content):
            for match in _INCLUDE_RE.finditer(line):
                inc = match.group(1).strip("'\"")
                if not inc:
                    continue
                target = os.path.normpath(os.path.join(os.path.dirname(real_cur), inc))
                real_target = os.path.realpath(target)
                if real_target.startswith(real_root + os.sep) and real_target not in seen:
                    queue.append(real_target)

    return discovered, missing


def find_orphan_entities_in_yaml(
    config_dir: str,
    yaml_files: list[str],
    known_entity_ids: set[str],
) -> list[dict[str, Any]]:
    """Scanne 100 % des lignes non commentées des automations/scripts/scenes pour trouver les entités orphelines."""
    real_root = os.path.realpath(config_dir)
    orphans: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    target_basenames = {
        "automations.yaml",
        "automation.yaml",
        "scripts.yaml",
        "script.yaml",
        "scenes.yaml",
        "scene.yaml",
    }

    for path in yaml_files:
        base = os.path.basename(path)
        if base in ("secrets.yaml", "secrets.yml"):
            continue
        rel = os.path.relpath(path, real_root)
        # Ignorer les fichiers ESPHome (qui utilisent des IDs locaux, pas des entity_id HA)
        if rel.lower().startswith("esphome" + os.sep) or base.startswith("."):
            continue

        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue

        for line_no, code_line in _strip_yaml_comments(content):
            # Ignorer les exemples Jinja ou placeholders évidents
            if "{{" in code_line or "{%" in code_line:
                continue
            for m in _ENTITY_ID_RE.finditer(code_line):
                ent_id = m.group(1)
                if ent_id.endswith("_example") or ".example_" in ent_id or ".xyz" in ent_id:
                    continue
                if ent_id not in known_entity_ids:
                    pair = (rel, ent_id)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        orphans.append(
                            {
                                "file": rel,
                                "line": line_no,
                                "entity_id": ent_id,
                            }
                        )

    return orphans[:40]


def detect_automation_conflicts(config_dir: str, yaml_files: list[str]) -> list[dict[str, Any]]:
    """Détecte les automations distinctes qui pilotent la même entité (risque de conflit)."""
    import yaml

    class _SafeHaLoader(yaml.SafeLoader):
        pass

    def _dummy(loader: Any, _suffix: Any, node: Any) -> Any:
        if isinstance(node, yaml.ScalarNode):
            return loader.construct_scalar(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node)
        return None

    _SafeHaLoader.add_multi_constructor("!", _dummy)

    entity_to_autos: dict[str, set[str]] = defaultdict(set)
    for path in yaml_files:
        if "automation" not in os.path.basename(path).lower():
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                parsed = yaml.load(fh.read(), Loader=_SafeHaLoader)
        except Exception:
            continue
        if not isinstance(parsed, list):
            continue
        for auto in parsed:
            if not isinstance(auto, dict):
                continue
            alias = str(auto.get("alias") or auto.get("id") or "Automation sans nom")
            actions = auto.get("actions") or auto.get("action") or []
            blob = str(actions)
            for m in _ENTITY_ID_RE.finditer(blob):
                ent = m.group(1)
                if ent.startswith(("light.", "switch.", "climate.", "cover.", "fan.")):
                    entity_to_autos[ent].add(alias)

    conflicts: list[dict[str, Any]] = []
    for ent, autos in sorted(entity_to_autos.items()):
        if len(autos) >= 3:
            conflicts.append({"entity_id": ent, "automations": sorted(autos)[:6], "count": len(autos)})
    return conflicts[:10]


def _collect_ha_repairs(hass: HomeAssistant) -> tuple[list[dict[str, Any]], str]:
    """Collecte les réparations natives de Home Assistant (issue_registry)."""
    try:
        from homeassistant.helpers import issue_registry as ir

        registry = ir.async_get(hass)
        issues_map = getattr(registry, "issues", {}) or {}
    except Exception:
        return [], ""

    items: list[dict[str, Any]] = []
    lines: list[str] = []
    for (_domain, _issue_id), issue in list(issues_map.items()):
        if getattr(issue, "ignored", False):
            continue
        domain = getattr(issue, "domain", "unknown")
        issue_id = getattr(issue, "issue_id", "unknown")
        severity = str(getattr(issue, "severity", "warning")).lower()
        sev_norm = "high" if severity in ("critical", "error") else ("medium" if severity == "warning" else "low")
        trans_key = getattr(issue, "translation_key", issue_id)
        lines.append(f"  🔧 [{sev_norm.upper()}] {domain}/{issue_id} ({trans_key})")
        items.append(
            {
                "id": f"ha_repair_{domain}_{issue_id}".lower(),
                "severity": sev_norm,
                "category": "integration",
                "source": "static",
                "confidence": "high",
                "risk_level": "safe",
                "title": f"Réparation native HA : {domain} ({trans_key})",
                "description": f"Home Assistant signale une réparation native active pour '{domain}' (clé '{issue_id}').",
                "root_cause_evidence": f"issue_registry:{domain}/{issue_id}",
                "manual_fix": "Ouvrez Paramètres > Système > Réparations dans Home Assistant pour appliquer le correctif officiel.",
                "auto_fix_script": [],
            }
        )

    if not lines:
        return [], ""
    return items, f"Réparations natives HA actives ({len(lines)}) :\n" + "\n".join(lines[:20])


def _group_unavailable_by_device(hass: HomeAssistant) -> str:
    """Regroupe les entités indisponibles par intégration / appareil pour éviter le bruit."""
    try:
        from homeassistant.helpers import device_registry as dr, entity_registry as er

        ent_reg = er.async_get(hass)
        dev_reg = dr.async_get(hass)
    except Exception:
        ent_reg = None
        dev_reg = None

    groups: dict[str, list[str]] = defaultdict(list)
    unknown_count = 0
    unavail_count = 0

    for state in sorted(hass.states.async_all(), key=lambda s: s.entity_id):
        if state.entity_id.startswith(("persistent_notification.", "zone.", "sun.", "weather.")):
            continue
        if state.state not in ("unavailable", "unknown"):
            continue

        if state.state == "unavailable":
            unavail_count += 1
        else:
            unknown_count += 1

        group_label = state.domain
        if ent_reg is not None:
            ent_entry = ent_reg.async_get(state.entity_id)
            if ent_entry is not None:
                if getattr(ent_entry, "disabled_by", None):
                    continue
                plat = getattr(ent_entry, "platform", "") or state.domain
                dev_id = getattr(ent_entry, "device_id", None)
                if dev_id and dev_reg is not None:
                    dev_entry = dev_reg.async_get(dev_id)
                    if dev_entry is not None:
                        dname = getattr(dev_entry, "name_by_user", None) or getattr(dev_entry, "name", None) or dev_id
                        group_label = f"{plat} / {dname}"
                    else:
                        group_label = plat
                else:
                    group_label = plat
        groups[group_label].append(f"{state.entity_id} ({state.state})")

    if not groups:
        return "Toutes les entités actives sont disponibles."

    sorted_groups = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    lines = [
        f"Entités indisponibles: {unavail_count}, inconnues: {unknown_count} (regroupées en {len(sorted_groups)} équipement(s)/intégration(s))"
    ]
    for grp, ents in sorted_groups[:20]:
        sample = ", ".join(ents[:4])
        extra = f" (+{len(ents) - 4} autres)" if len(ents) > 4 else ""
        lines.append(f"  🔴 {grp} ({len(ents)} entités) : {sample}{extra}")
    return "\n".join(lines)


def _check_recorder_db_size(config_dir: str) -> tuple[list[dict[str, Any]], str]:
    """Vérifie la taille de la base de données SQLite home-assistant_v2.db."""
    db_path = os.path.join(config_dir, "home-assistant_v2.db")
    if not os.path.exists(db_path):
        return [], ""
    try:
        size_mb = round(os.path.getsize(db_path) / (1024 * 1024), 1)
    except OSError:
        return [], ""

    findings: list[dict[str, Any]] = []
    status = f"Base Recorder SQLite (home-assistant_v2.db) : {size_mb} Mo"
    if size_mb >= 2000:
        findings.append(
            {
                "id": "recorder_db_very_large",
                "severity": "medium",
                "category": "optimization",
                "source": "static",
                "confidence": "high",
                "risk_level": "moderate",
                "title": f"Base de données Recorder volumineuse ({size_mb} Mo)",
                "description": f"La base home-assistant_v2.db atteint {size_mb} Mo, ce qui peut ralentir les sauvegardes et l'interface.",
                "root_cause_evidence": f"home-assistant_v2.db = {size_mb} Mo",
                "manual_fix": "Réduisez purge_keep_days dans recorder: (ex. 7 ou 10 jours) et excluez les capteurs très bavards via recorder.exclude.",
                "auto_fix_script": [],
            }
        )
    return findings, status


def compute_health_score(issues: list[dict[str, Any]]) -> int:
    """Calcule un score de santé HA normalisé sur 100 (déterministe)."""
    score = 100
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        sev = str(issue.get("severity", "medium")).lower()
        if sev == "high":
            score -= 12
        elif sev == "medium":
            score -= 5
        else:
            score -= 2
    return max(0, min(100, score))


async def run_static_audit(hass: HomeAssistant) -> StaticAuditResult:
    """Exécute l'ensemble des vérifications statiques déterministes sans bloquer l'event loop."""
    result = StaticAuditResult()
    config_dir = hass.config.config_dir

    # Collecter l'ensemble des entity_id connus (states + entity_registry)
    known_ids: set[str] = {s.entity_id for s in hass.states.async_all()}
    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        for ent_id in getattr(ent_reg, "entities", {}) or {}:
            known_ids.add(str(ent_id))
    except Exception:
        pass

    def _blocking_fs_audit() -> tuple[list[str], list[str], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
        yaml_files, missing_inc = discover_all_yaml_files(config_dir)
        orphans = find_orphan_entities_in_yaml(config_dir, yaml_files, known_ids)
        conflicts = detect_automation_conflicts(config_dir, yaml_files)
        db_findings, db_txt = _check_recorder_db_size(config_dir)
        return yaml_files, missing_inc, orphans, conflicts, db_findings, db_txt

    yaml_files, missing_inc, orphans, conflicts, db_findings, db_txt = await hass.async_add_executor_job(
        _blocking_fs_audit
    )

    # 1. Includes manquants
    if missing_inc:
        result.findings.append(
            {
                "id": "static_yaml_missing_includes",
                "severity": "high",
                "category": "yaml_syntax",
                "source": "static",
                "confidence": "high",
                "risk_level": "moderate",
                "title": f"{len(missing_inc)} fichier(s) !include introuvable(s)",
                "description": f"Des directives !include pointent vers des fichiers absents : {', '.join(missing_inc[:5])}.",
                "root_cause_evidence": ", ".join(missing_inc[:5]),
                "manual_fix": "Créez les fichiers manquants ou commentez les directives !include correspondantes dans configuration.yaml.",
                "auto_fix_script": [],
            }
        )

    # 2. Entités orphelines détectées dans 100 % des fichiers YAML
    if orphans:
        sample = [f"{o['entity_id']} ({o['file']}:L{o['line']})" for o in orphans[:8]]
        result.orphan_entities_text = (
            f"Entités orphelines référencées dans les fichiers YAML ({len(orphans)}) :\n"
            + "\n".join(f"  ⚠️ {s}" for s in sample)
        )
        result.findings.append(
            {
                "id": "static_orphan_entities_yaml",
                "severity": "medium",
                "category": "automation",
                "source": "static",
                "confidence": "high",
                "risk_level": "moderate",
                "title": f"{len(orphans)} entité(s) orpheline(s) dans vos automations/scripts",
                "description": f"Des fichiers YAML référencent des entités inexistantes : {', '.join(sample[:4])}.",
                "root_cause_evidence": "; ".join(sample[:4]),
                "manual_fix": "Remplacez ou supprimez ces entity_id obsolètes dans les fichiers YAML indiqués, puis rechargez les automations.",
                "auto_fix_script": [],
            }
        )

    # 3. Conflits potentiels d'automations
    if conflicts:
        c_lines = [
            f"  ⚡ {c['entity_id']} pilotée par {c['count']} automations : {', '.join(c['automations'][:3])}"
            for c in conflicts
        ]
        result.conflicts_text = "Entités pilotées par plusieurs automations (conflits potentiels) :\n" + "\n".join(c_lines)

    # 4. Réparations natives HA
    repair_findings, repairs_text = _collect_ha_repairs(hass)
    result.ha_repairs_text = repairs_text
    result.findings.extend(repair_findings)

    # 5. Entités indisponibles regroupées
    result.unavailable_grouped_text = _group_unavailable_by_device(hass)

    # 6. Recorder DB
    result.recorder_health_text = db_txt
    result.findings.extend(db_findings)

    # 7. Intégrations en erreur -> proposer reload_integration safe !
    try:
        from homeassistant.config_entries import ConfigEntryState

        error_states = {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY}
        for entry in hass.config_entries.async_entries():
            if getattr(entry, "disabled_by", None) or str(getattr(entry, "source", "")).lower() == "ignore":
                continue
            if getattr(entry, "state", None) in error_states:
                domain = getattr(entry, "domain", "unknown")
                title = getattr(entry, "title", domain)
                eid = getattr(entry, "entry_id", "")
                result.findings.append(
                    {
                        "id": f"static_integration_failed_{domain}_{eid[:8]}".lower(),
                        "severity": "high",
                        "category": "integration",
                        "source": "static",
                        "confidence": "high",
                        "risk_level": "safe",
                        "title": f"Intégration en échec : {title} ({domain})",
                        "description": f"L'intégration '{title}' ({domain}) est dans l'état {getattr(entry, 'state', '')}.",
                        "root_cause_evidence": f"config_entry:{eid} state={getattr(entry, 'state', '')}",
                        "manual_fix": f"Rechargez l'intégration '{title}' depuis Paramètres > Appareils et services, ou vérifiez ses identifiants.",
                        "auto_fix_script": [
                            {
                                "action_type": "reload_integration",
                                "entry_id": eid,
                                "domain": domain,
                                "title": title,
                            }
                        ]
                        if eid
                        else [],
                        "verification_hint": {"type": "integration_loaded", "entry_id": eid},
                    }
                )
    except Exception as err:
        _LOGGER.debug("DomoLink-Mistral static_auditor config_entries: %s", err)

    result.health_score = compute_health_score(result.findings)
    return result
