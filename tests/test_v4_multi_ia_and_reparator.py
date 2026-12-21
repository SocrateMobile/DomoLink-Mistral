"""Unit tests for DomoLink-Mistral IA v4.0.0 (Static Auditor, YAML Patcher, Reparator v2, Multi-IA Arena & AppSec)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tests"))

import ha_mock  # noqa: F401,E402  (registers homeassistant mocks)

from custom_components.domolink_mistral import analyzer, const, reparator, static_auditor, yaml_patcher  # noqa: E402
from custom_components.domolink_mistral.ai_providers import (  # noqa: E402
    GEMINI_GENERATE_URL,
    GEMINI_MODELS_URL,
    merge_arena_results,
)


def test_version_and_translations_parity() -> None:
    """Version 4.0.0 matches manifest and strings/fr/en JSON keys are 100% identical."""
    comp = REPO_ROOT / "custom_components" / "domolink_mistral"
    manifest = json.loads((comp / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == const.VERSION == "4.0.1"

    def flat_keys(d: dict, prefix: str = "") -> set[str]:
        out: set[str] = set()
        for k, v in d.items():
            p = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out |= flat_keys(v, p)
            else:
                out.add(p)
        return out

    ks = flat_keys(json.loads((comp / "strings.json").read_text(encoding="utf-8")))
    kf = flat_keys(json.loads((comp / "translations" / "fr.json").read_text(encoding="utf-8")))
    ke = flat_keys(json.loads((comp / "translations" / "en.json").read_text(encoding="utf-8")))
    assert ks == kf == ke
    assert "config.step.user.data.gemini_api_key" in ks
    assert "config.step.user.data.claude_api_key" in ks


def test_static_auditor_full_file_includes_and_orphans(tmp_path: Path) -> None:
    """Static auditor must resolve !include beyond line 60 and detect orphan entities while ignoring comments."""
    # Put > 65 lines before !include in configuration.yaml
    padding = "\n".join(f"# comment line {i}" for i in range(70))
    (tmp_path / "configuration.yaml").write_text(
        f"{padding}\nautomation: !include extra_autos.yaml\n",
        encoding="utf-8",
    )
    (tmp_path / "extra_autos.yaml").write_text(
        "- alias: Test Auto\n"
        "  trigger:\n"
        "    - platform: state\n"
        "      entity_id: light.ghost_lamp\n"
        "  # entity_id: light.commented_should_ignore\n"
        "  action:\n"
        "    - service: light.turn_on\n"
        "      target:\n"
        "        entity_id: light.real_lamp\n",
        encoding="utf-8",
    )

    files, missing = static_auditor.discover_all_yaml_files(str(tmp_path))
    assert not missing
    assert any(f.endswith("extra_autos.yaml") for f in files)

    orphans = static_auditor.find_orphan_entities_in_yaml(
        str(tmp_path), files, {"light.real_lamp"}
    )
    orphan_ids = {o["entity_id"] for o in orphans}
    assert "light.ghost_lamp" in orphan_ids
    assert "light.real_lamp" not in orphan_ids
    assert "light.commented_should_ignore" not in orphan_ids


def test_yaml_patcher_security_and_rollback(tmp_path: Path) -> None:
    """YAML patcher must block path traversal/secrets, validate syntax, patch cleanly, and rollback byte-for-byte."""
    (tmp_path / "secrets.yaml").write_text("api_key: supersecret\n", encoding="utf-8")
    auto_file = tmp_path / "automations.yaml"
    original = "- alias: Salon\n  action:\n    - service: light.turn_on\n      entity_id: light.old_bulb\n"
    auto_file.write_text(original, encoding="utf-8")

    # 1. Security blocks
    assert not yaml_patcher.preview_yaml_patch(str(tmp_path), "secrets.yaml", "api_key", "x").valid
    assert not yaml_patcher.preview_yaml_patch(str(tmp_path), "../secrets.yaml", "api_key", "x").valid
    assert not yaml_patcher.preview_yaml_patch(str(tmp_path), "automations.yaml", "light.old_bulb", ":::invalid: [yaml").valid

    # 2. Valid preview & diff
    prev = yaml_patcher.preview_yaml_patch(str(tmp_path), "automations.yaml", "light.old_bulb", "light.new_bulb")
    assert prev.valid
    assert "-      entity_id: light.old_bulb" in prev.diff
    assert "+      entity_id: light.new_bulb" in prev.diff

    # 3. Apply + Rollback
    fake_hass = SimpleNamespace(
        config=SimpleNamespace(config_dir=str(tmp_path)),
        async_add_executor_job=AsyncMock(side_effect=lambda fn, *a: fn(*a)),
    )
    applied = asyncio.run(yaml_patcher.apply_yaml_patch(fake_hass, "automations.yaml", "light.old_bulb", "light.new_bulb"))
    assert applied["success"] is True
    assert "light.new_bulb" in auto_file.read_text(encoding="utf-8")

    rolled = asyncio.run(yaml_patcher.rollback_yaml_patch(fake_hass, applied["backup_id"]))
    assert rolled["success"] is True
    assert auto_file.read_text(encoding="utf-8") == original


def test_reparator_v2_safe_only_and_reload_integration() -> None:
    """Reparator v2 supports reload_integration and enforces only_safe=True in All Auto."""
    entry_obj = SimpleNamespace(entry_id="abc123", title="Tuya OEM", state="loaded")
    fake_hass = SimpleNamespace(
        config=SimpleNamespace(config_dir="/tmp"),
        config_entries=SimpleNamespace(
            async_get_entry=lambda eid: entry_obj if eid == "abc123" else None,
            async_reload=AsyncMock(return_value=True),
        ),
        services=SimpleNamespace(
            has_service=lambda d, s: (d, s) == ("automation", "turn_on"),
            async_call=AsyncMock(),
        ),
        states=SimpleNamespace(get=lambda eid: SimpleNamespace(state="off") if eid == "automation.test" else None),
    )

    # reload_integration is safe -> executes and verifies LOADED
    res = asyncio.run(
        reparator.apply_fix(
            fake_hass,
            [{"action_type": "reload_integration", "entry_id": "abc123"}],
            verification_hint={"type": "integration_loaded", "entry_id": "abc123"},
            only_safe=True,
        )
    )
    assert res["success"] is True
    assert res["verified"] is True
    fake_hass.config_entries.async_reload.assert_awaited_once_with("abc123")

    # moderate service_call skipped when only_safe=True
    res2 = asyncio.run(
        reparator.apply_fix(
            fake_hass,
            [{"domain": "automation", "service": "turn_on", "service_data": {"entity_id": "automation.test"}}],
            only_safe=True,
        )
    )
    assert res2["applied"] == 0 and res2["skipped"] == 1


def test_multi_ia_arena_consensus_and_zero_leak() -> None:
    """Multi-IA arena ranks consensus issues highest, strips hallucinated fixes, and keeps keys out of URLs."""
    # Zero-leak: Gemini URLs must NEVER embed ?key=
    assert "key=" not in GEMINI_MODELS_URL
    assert "key=" not in GEMINI_GENERATE_URL

    # Sanitizer redacts Mistral, Anthropic Claude, and Google Gemini keys
    sample = "sk-ant-api03-1234567890abcdefghij123456 AIzaSyD1234567890abcdefghijklmnopqrs"
    cleaned = analyzer.sanitize_logs(sample)
    assert "sk-ant-" not in cleaned
    assert "AIzaSy" not in cleaned

    fake_hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_get_entry=lambda eid: None),
        services=SimpleNamespace(has_service=lambda d, s: (d, s) == ("automation", "reload")),
        states=SimpleNamespace(get=lambda eid: None),
    )

    provider_outputs = {
        "mistral": [
            {
                "id": "esphome_dallas_dep",
                "severity": "medium",
                "category": "esphome",
                "title": "Plateforme dallas dépréciée dans ESPHome",
                "description": "Le capteur utilise dallas au lieu de one_wire.",
                "root_cause_evidence": "esphome/salon.yaml: dallas:",
                "manual_fix": "Remplacer dallas: par one_wire: dans esphome/salon.yaml.",
                "auto_fix_script": [{"domain": "fake_hallucinated", "service": "boom", "service_data": {}}],
            }
        ],
        "gemini": [
            {
                "id": "esphome_dallas_dep",
                "severity": "medium",
                "category": "esphome",
                "title": "Plateforme dallas dépréciée dans ESPHome",
                "description": "Le fichier esphome/salon.yaml utilise la plateforme dallas obsolète.",
                "root_cause_evidence": "esphome/salon.yaml:L12 dallas:",
                "confidence": "high",
                "manual_fix": "Migrer vers one_wire: dans esphome/salon.yaml et recompiler.",
                "auto_fix_script": [{"action_type": "reload_domain", "domain": "automation", "service": "reload"}],
            }
        ],
        "claude": [
            {
                "id": "esphome_dallas_dep",
                "severity": "medium",
                "category": "esphome",
                "title": "Plateforme dallas dépréciée dans ESPHome",
                "description": "Plateforme dallas retirée dans les versions récentes d'ESPHome.",
                "root_cause_evidence": "esphome/salon.yaml: dallas:",
                "manual_fix": "Utiliser one_wire: à la place de dallas:.",
                "auto_fix_script": [],
            }
        ],
    }

    merged = merge_arena_results(fake_hass, provider_outputs)
    assert len(merged) == 1
    win = merged[0]
    assert win["consensus_label"] == "3/3 IA"
    assert win["winning_provider"] == "gemini"  # won because high confidence + valid reload_domain fix
    assert len(win["auto_fix_script"]) == 1  # hallucinated service from mistral was stripped!


def test_models_catalog_up_to_date_and_no_retired_ids() -> None:
    """Verify all proposed Mistral, Gemini, and Claude models are active and defaults belong to their lists."""
    from custom_components.domolink_mistral import const

    assert const.DEFAULT_MODEL in const.MODELS
    assert const.DEFAULT_GEMINI_MODEL in const.GEMINI_MODELS
    assert const.DEFAULT_CLAUDE_MODEL in const.CLAUDE_MODELS

    retired = {
        "open-mistral-nemo",
        "pixtral-12b-2409",
        "gemini-2.0-flash",
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "claude-3-7-sonnet-latest",
        "claude-3-5-haiku-latest",
    }
    all_models = set(const.MODELS) | set(const.GEMINI_MODELS) | set(const.CLAUDE_MODELS)
    assert all_models.isdisjoint(retired)

