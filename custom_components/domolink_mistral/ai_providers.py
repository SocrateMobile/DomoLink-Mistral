"""Orchestrateur Multi-IA (Mistral AI, Google Gemini, Anthropic Claude) — Mode Unique & Arène Consensus (v4.0.0).

Garanties AppSec :
- Toutes les clés API transitent EXCLUSIVEMENT dans des en-têtes HTTP (Bearer / x-goog-api-key / x-api-key),
  JAMAIS dans les paramètres d'URL (?key=...).
- Aucune clé API n'est jamais journalisée ni exposée dans les messages d'erreur.
- TLS strict via async_get_clientsession(hass) avec timeout explicite et retry backoff sur 429/5xx.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    AI_MODE_ARENA,
    AI_MODE_SINGLE,
    ALLOWED_FIX_DOMAINS,
    ALLOWED_RELOAD_DOMAINS,
    BLOCKED_SERVICES,
    DEFAULT_CLAUDE_MODEL,
    DEFAULT_DEEPSEEK_MODEL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GROQ_MODEL,
    DEFAULT_MODEL,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    PROVIDER_CLAUDE,
    PROVIDER_DEEPSEEK,
    PROVIDER_GEMINI,
    PROVIDER_GROQ,
    PROVIDER_MISTRAL,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENROUTER,
)
from .mistral_api import (
    API_TIMEOUT,
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    _safe_json_loads,
    analyze_with_mistral,
)

_LOGGER = logging.getLogger(__name__)

MISTRAL_MODELS_URL = "https://api.mistral.ai/v1/models"
GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
CLAUDE_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_MODELS_URL = "https://api.anthropic.com/v1/models"
CLAUDE_API_VERSION = "2023-06-01"

OPENAI_COMPAT_ENDPOINTS: dict[str, tuple[str, str, str]] = {
    PROVIDER_OPENAI: (
        "https://api.openai.com/v1/models",
        "https://api.openai.com/v1/chat/completions",
        "OpenAI (ChatGPT)",
    ),
    PROVIDER_DEEPSEEK: (
        "https://api.deepseek.com/v1/models",
        "https://api.deepseek.com/v1/chat/completions",
        "DeepSeek",
    ),
    PROVIDER_GROQ: (
        "https://api.groq.com/openai/v1/models",
        "https://api.groq.com/openai/v1/chat/completions",
        "Groq",
    ),
    PROVIDER_OPENROUTER: (
        "https://openrouter.ai/api/v1/models",
        "https://openrouter.ai/api/v1/chat/completions",
        "OpenRouter",
    ),
}

_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_RETRYABLE_STATUSES = {429, 502, 503, 504}


async def validate_provider_key(hass: HomeAssistant, provider: str, api_key: str) -> str:
    """Valide une clé API (ou URL Ollama locale) pour tous les fournisseurs IA supportés.

    Retourne "ok", "invalid_auth" ou "cannot_connect".
    Aucune clé n'est placée dans l'URL (en-têtes HTTP uniquement).
    """
    key = (api_key or "").strip()
    if not key:
        return "invalid_auth"

    session = async_get_clientsession(hass)
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        if provider == PROVIDER_MISTRAL:
            url = MISTRAL_MODELS_URL
            headers = {"Authorization": f"Bearer {key}"}
        elif provider == PROVIDER_GEMINI:
            url = GEMINI_MODELS_URL
            headers = {"x-goog-api-key": key}
        elif provider == PROVIDER_CLAUDE:
            url = CLAUDE_MODELS_URL
            headers = {"x-api-key": key, "anthropic-version": CLAUDE_API_VERSION}
        elif provider in OPENAI_COMPAT_ENDPOINTS:
            url = OPENAI_COMPAT_ENDPOINTS[provider][0]
            headers = {"Authorization": f"Bearer {key}"}
        elif provider == PROVIDER_OLLAMA:
            base = key.rstrip("/")
            if not base.startswith(("http://", "https://")):
                return "cannot_connect"
            url = f"{base}/api/tags" if not base.endswith("/v1") else f"{base}/models"
            headers = {}
        else:
            return "invalid_auth"

        async with session.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status == 200:
                return "ok"
            if resp.status in (401, 403):
                return "invalid_auth"
            return "cannot_connect"
    except (aiohttp.ClientError, TimeoutError):
        return "cannot_connect"


async def _analyze_with_openai_compat(
    hass: HomeAssistant,
    provider: str,
    api_key_or_url: str,
    model: str,
    logs: str,
) -> dict[str, Any]:
    """Appelle un fournisseur compatible OpenAI Chat Completions (OpenAI, DeepSeek, Groq, OpenRouter, Ollama)."""
    session = async_get_clientsession(hass)
    headers: dict[str, str] = {"Content-Type": "application/json"}

    if provider == PROVIDER_OLLAMA:
        base = api_key_or_url.rstrip("/")
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        label = "Ollama (Local)"
        default_mdl = DEFAULT_OLLAMA_MODEL
    else:
        _, url, label = OPENAI_COMPAT_ENDPOINTS[provider]
        headers["Authorization"] = f"Bearer {api_key_or_url}"
        if provider == PROVIDER_OPENROUTER:
            headers["HTTP-Referer"] = "https://domolink.eu"
            headers["X-Title"] = "DomoLink IA for Home Assistant"
        default_mdl = {
            PROVIDER_OPENAI: DEFAULT_OPENAI_MODEL,
            PROVIDER_DEEPSEEK: DEFAULT_DEEPSEEK_MODEL,
            PROVIDER_GROQ: DEFAULT_GROQ_MODEL,
            PROVIDER_OPENROUTER: DEFAULT_OPENROUTER_MODEL,
        }.get(provider, DEFAULT_OPENAI_MODEL)

    payload: dict[str, Any] = {
        "model": model or default_mdl,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": USER_PROMPT_TEMPLATE.format(logs=logs)},
        ],
    }
    if provider != PROVIDER_OLLAMA:
        payload["response_format"] = {"type": "json_object"}

    last_err = f"Erreur {label} inconnue"
    for attempt in range(3):
        try:
            async with session.post(url, headers=headers, json=payload, timeout=API_TIMEOUT) as resp:
                if resp.status in _RETRYABLE_STATUSES and attempt < 2:
                    await asyncio.sleep(1.5 * (2**attempt))
                    continue
                if resp.status != 200:
                    if resp.status in (401, 403):
                        return {"success": False, "error": f"Clé API {label} invalide ou refusée.", "error_type": "auth_error", "issues": []}
                    if resp.status == 429:
                        return {"success": False, "error": f"Quota {label} dépassé (HTTP 429).", "error_type": "rate_limit", "issues": []}
                    return {"success": False, "error": f"Erreur API {label} (HTTP {resp.status}).", "error_type": "http_error", "issues": []}
                data = await resp.json()
                choices = data.get("choices") or []
                text = str(choices[0].get("message", {}).get("content", "")) if choices else ""
                parsed = _safe_json_loads(text)
                issues = [i for i in parsed.get("issues", []) if isinstance(i, dict)]
                return {"success": True, "issues": issues}
        except TimeoutError:
            last_err = f"Délai dépassé {label} (120s)."
        except Exception as err:
            last_err = f"Erreur {label}: {err}"
            break

    return {"success": False, "error": last_err, "error_type": "unknown", "issues": []}


async def _analyze_with_gemini(
    hass: HomeAssistant, api_key: str, model: str, logs: str
) -> dict[str, Any]:
    """Appelle Google Gemini via en-tête x-goog-api-key (jamais en query param) avec retry backoff."""
    session = async_get_clientsession(hass)
    safe_model = re.sub(r"[^a-zA-Z0-9._-]", "", model or DEFAULT_GEMINI_MODEL)
    url = GEMINI_GENERATE_URL.format(model=safe_model)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [
            {"role": "user", "parts": [{"text": USER_PROMPT_TEMPLATE.format(logs=logs)}]}
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }

    last_err = "Erreur Gemini inconnue"
    for attempt in range(3):
        try:
            async with session.post(url, headers=headers, json=payload, timeout=API_TIMEOUT) as resp:
                if resp.status in _RETRYABLE_STATUSES and attempt < 2:
                    await asyncio.sleep(1.5 * (2**attempt))
                    continue
                if resp.status != 200:
                    if resp.status in (401, 403):
                        return {"success": False, "error": "Clé API Gemini invalide ou refusée.", "error_type": "auth_error", "issues": []}
                    if resp.status == 429:
                        return {"success": False, "error": "Quota Google Gemini dépassé (HTTP 429).", "error_type": "rate_limit", "issues": []}
                    return {"success": False, "error": f"Erreur API Gemini (HTTP {resp.status}).", "error_type": "http_error", "issues": []}
                data = await resp.json()
                candidates = data.get("candidates") or []
                parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
                text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
                parsed = _safe_json_loads(text)
                issues = [i for i in parsed.get("issues", []) if isinstance(i, dict)]
                return {"success": True, "issues": issues}
        except TimeoutError:
            last_err = "Délai dépassé Gemini (120s)."
        except Exception as err:
            last_err = f"Erreur Gemini: {err}"
            break

    return {"success": False, "error": last_err, "error_type": "unknown", "issues": []}


async def _analyze_with_claude(
    hass: HomeAssistant, api_key: str, model: str, logs: str
) -> dict[str, Any]:
    """Appelle Anthropic Claude via en-tête x-api-key avec retry backoff."""
    session = async_get_clientsession(hass)
    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": CLAUDE_API_VERSION,
    }
    payload = {
        "model": model or DEFAULT_CLAUDE_MODEL,
        "max_tokens": 8192,
        "temperature": 0.1,
        "system": SYSTEM_PROMPT,
        "messages": [
            {"role": "user", "content": USER_PROMPT_TEMPLATE.format(logs=logs)},
        ],
    }

    last_err = "Erreur Claude inconnue"
    for attempt in range(3):
        try:
            async with session.post(CLAUDE_MESSAGES_URL, headers=headers, json=payload, timeout=API_TIMEOUT) as resp:
                if resp.status in _RETRYABLE_STATUSES and attempt < 2:
                    await asyncio.sleep(1.5 * (2**attempt))
                    continue
                if resp.status != 200:
                    if resp.status in (401, 403):
                        return {"success": False, "error": "Clé API Claude invalide ou refusée.", "error_type": "auth_error", "issues": []}
                    if resp.status == 429:
                        return {"success": False, "error": "Quota Anthropic Claude dépassé (HTTP 429).", "error_type": "rate_limit", "issues": []}
                    return {"success": False, "error": f"Erreur API Claude (HTTP {resp.status}).", "error_type": "http_error", "issues": []}
                data = await resp.json()
                blocks = data.get("content") or []
                text = "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
                parsed = _safe_json_loads(text)
                issues = [i for i in parsed.get("issues", []) if isinstance(i, dict)]
                return {"success": True, "issues": issues}
        except TimeoutError:
            last_err = "Délai dépassé Claude (120s)."
        except Exception as err:
            last_err = f"Erreur Claude: {err}"
            break

    return {"success": False, "error": last_err, "error_type": "unknown", "issues": []}


def _issue_tokens(issue: dict[str, Any]) -> set[str]:
    """Tokens normalisés pour comparer deux anomalies entre fournisseurs IA."""
    raw = f"{issue.get('title', '')} {issue.get('root_cause_evidence', '')} {issue.get('file', '')}"
    return {t for t in re.sub(r"[^\w]+", " ", raw.lower()).split() if len(t) > 3}


def _sanitize_issue_autofix(hass: HomeAssistant, issue: dict[str, Any]) -> dict[str, Any]:
    """Valide post-LLM les actions auto_fix_script contre les vrais services/entités HA."""
    cleaned = dict(issue)
    raw_script = cleaned.get("auto_fix_script")
    if not isinstance(raw_script, list):
        cleaned["auto_fix_script"] = []
        return cleaned

    valid_actions: list[dict[str, Any]] = []
    for act in raw_script:
        if not isinstance(act, dict):
            continue
        atype = str(act.get("action_type", "")).lower()
        if atype == "reload_integration":
            eid = str(act.get("entry_id", "")).strip()
            if eid and hass.config_entries.async_get_entry(eid) is not None:
                valid_actions.append(act)
            continue
        if atype == "reload_domain":
            dom = str(act.get("domain", "")).strip().lower()
            svc = str(act.get("service", "reload")).strip().lower()
            if dom in ALLOWED_RELOAD_DOMAINS and hass.services.has_service(dom, svc):
                valid_actions.append(act)
            continue
        if atype in ("yaml_patch", "yaml_edit"):
            if act.get("file") and act.get("old_block") and act.get("new_block") is not None:
                valid_actions.append(act)
            continue

        dom = str(act.get("domain", "")).strip().lower()
        svc = str(act.get("service", "")).strip().lower()
        sdata = act.get("service_data") or {}
        if not dom or not svc or f"{dom}.{svc}" in BLOCKED_SERVICES or dom not in ALLOWED_FIX_DOMAINS:
            continue
        if not hass.services.has_service(dom, svc):
            continue
        if isinstance(sdata, dict):
            ent = sdata.get("entity_id")
            if ent == "all" or ent == ["all"]:
                continue
            if isinstance(ent, str) and ent and hass.states.get(ent) is None:
                continue
        valid_actions.append(act)

    cleaned["auto_fix_script"] = valid_actions
    return cleaned


def _score_candidate_issue(issue: dict[str, Any], providers_count: int) -> float:
    """Évalue la qualité d'une anomalie (consensus, preuve concrète, actionnabilité, clarté)."""
    score = float(providers_count * 35)
    if issue.get("source") == "static":
        score += 40.0
    if issue.get("root_cause_evidence"):
        score += 20.0
    if issue.get("auto_fix_script"):
        score += 18.0
    manual = str(issue.get("manual_fix") or "").strip()
    if len(manual) >= 25:
        score += 10.0
    desc = str(issue.get("description") or "").strip()
    if len(desc) >= 20:
        score += 5.0
    if str(issue.get("confidence", "")).lower() == "high":
        score += 8.0
    return score


def merge_arena_results(
    hass: HomeAssistant,
    provider_outputs: dict[str, list[dict[str, Any]]],
    static_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Met en concurrence les analyses de 1, 2 ou 3 IA (+ constats statiques) et choisit la meilleure réponse."""
    total_providers = max(1, len(provider_outputs))
    clusters: list[dict[str, Any]] = []

    def _add_to_cluster(provider_name: str, raw_issue: dict[str, Any]) -> None:
        issue = _sanitize_issue_autofix(hass, raw_issue)
        iid = str(issue.get("id", "")).strip().lower()
        cat = str(issue.get("category", "optimization")).strip().lower()
        toks = _issue_tokens(issue)

        matched_cluster = None
        for cl in clusters:
            if iid and iid in cl["ids"]:
                matched_cluster = cl
                break
            if cl["category"] == cat and toks and cl["tokens"]:
                overlap = len(toks & cl["tokens"]) / max(1, len(toks | cl["tokens"]))
                if overlap >= 0.45:
                    matched_cluster = cl
                    break

        if matched_cluster is None:
            clusters.append(
                {
                    "category": cat,
                    "ids": {iid} if iid else set(),
                    "tokens": set(toks),
                    "providers": {provider_name},
                    "candidates": [(provider_name, issue)],
                }
            )
        else:
            if iid:
                matched_cluster["ids"].add(iid)
            matched_cluster["tokens"].update(toks)
            matched_cluster["providers"].add(provider_name)
            matched_cluster["candidates"].append((provider_name, issue))

    for sf in static_findings or []:
        if isinstance(sf, dict):
            _add_to_cluster("static", sf)

    for prov, issues in provider_outputs.items():
        for iss in issues:
            if isinstance(iss, dict):
                _add_to_cluster(prov, iss)

    final_issues: list[dict[str, Any]] = []
    for cl in clusters:
        ai_providers = sorted(p for p in cl["providers"] if p != "static")
        # Sélectionner le meilleur candidat du cluster
        best_prov, best_issue = max(
            cl["candidates"],
            key=lambda pair: _score_candidate_issue(pair[1], len(cl["providers"])),
        )
        winner = dict(best_issue)
        winner["winning_provider"] = best_prov
        winner["providers_agreed"] = sorted(cl["providers"])
        winner["consensus_score"] = round(_score_candidate_issue(winner, len(cl["providers"])), 1)
        if ai_providers:
            winner["consensus_label"] = f"{len(ai_providers)}/{total_providers} IA"
        else:
            winner["consensus_label"] = "Audit local"
        final_issues.append(winner)

    final_issues.sort(
        key=lambda i: (
            _SEVERITY_ORDER.get(str(i.get("severity", "medium")).lower(), 1),
            -float(i.get("consensus_score", 0.0)),
        )
    )
    return final_issues


def get_configured_providers(entry_data: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Retourne la liste des (provider, api_key_or_url, model) configurés et actifs."""
    opts = entry_data.get("options") or {}
    providers: list[tuple[str, str, str]] = []

    for prov, key_field, model_field, default_mdl in (
        (PROVIDER_MISTRAL, "api_key", "model", DEFAULT_MODEL),
        (PROVIDER_CLAUDE, "claude_api_key", "claude_model", DEFAULT_CLAUDE_MODEL),
        (PROVIDER_GEMINI, "gemini_api_key", "gemini_model", DEFAULT_GEMINI_MODEL),
        (PROVIDER_OPENAI, "openai_api_key", "openai_model", DEFAULT_OPENAI_MODEL),
        (PROVIDER_DEEPSEEK, "deepseek_api_key", "deepseek_model", DEFAULT_DEEPSEEK_MODEL),
        (PROVIDER_GROQ, "groq_api_key", "groq_model", DEFAULT_GROQ_MODEL),
        (PROVIDER_OPENROUTER, "openrouter_api_key", "openrouter_model", DEFAULT_OPENROUTER_MODEL),
        (PROVIDER_OLLAMA, "ollama_url", "ollama_model", DEFAULT_OLLAMA_MODEL),
    ):
        val = str(entry_data.get(key_field) or "").strip()
        if val:
            providers.append((prov, val, str(opts.get(model_field) or default_mdl)))

    return providers


async def analyze_with_ai_orchestrator(
    hass: HomeAssistant,
    entry_data: dict[str, Any],
    logs: str,
    static_findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Point d'entrée unifié : Mode Unique (1 IA + fallback) ou Mode Arène (Multi-IA en concurrence)."""
    configured = get_configured_providers(entry_data)
    if not configured:
        return {
            "success": False,
            "error": "Aucune clé API IA configurée (Mistral, Claude, Gemini, OpenAI, DeepSeek, Groq, OpenRouter ou Ollama).",
            "error_type": "auth_error",
            "issues": [],
        }

    opts = entry_data.get("options") or {}
    ai_mode = str(opts.get("ai_mode") or (AI_MODE_ARENA if len(configured) > 1 else AI_MODE_SINGLE))
    primary = str(opts.get("primary_provider") or configured[0][0])

    async def _run_one(prov: str, key: str, mdl: str) -> tuple[str, dict[str, Any], float]:
        t0 = time.monotonic()
        if prov == PROVIDER_MISTRAL:
            res = await analyze_with_mistral(hass, key, mdl, logs)
        elif prov == PROVIDER_GEMINI:
            res = await _analyze_with_gemini(hass, key, mdl, logs)
        elif prov == PROVIDER_CLAUDE:
            res = await _analyze_with_claude(hass, key, mdl, logs)
        else:
            res = await _analyze_with_openai_compat(hass, prov, key, mdl, logs)
        return prov, res, round(time.monotonic() - t0, 1)

    # Sélection des fournisseurs à interroger
    if ai_mode == AI_MODE_SINGLE or len(configured) == 1:
        ordered = sorted(configured, key=lambda item: 0 if item[0] == primary else 1)
        last_err: dict[str, Any] | None = None
        for prov, key, mdl in ordered:
            p_name, res, dur = await _run_one(prov, key, mdl)
            if res.get("success") and not res.get("error"):
                merged = merge_arena_results(hass, {p_name: res.get("issues", [])}, static_findings)
                return {
                    "success": True,
                    "issues": merged,
                    "ai_mode": AI_MODE_SINGLE,
                    "arena_summary": [
                        {"provider": p_name, "model": mdl, "status": "ok", "issues": len(res.get("issues", [])), "duration_s": dur}
                    ],
                }
            last_err = res
            _LOGGER.warning("DomoLink-Mistral: Fournisseur '%s' en échec (%s), tentative de secours...", p_name, res.get("error"))
        return last_err or {"success": False, "error": "Tous les fournisseurs IA ont échoué.", "error_type": "unknown", "issues": []}

    # Mode Arène Multi-IA : exécution en parallèle + mise en concurrence / consensus
    _LOGGER.info(
        "DomoLink-Mistral: Mode Arène Multi-IA activé (%s).",
        ", ".join(f"{p}:{m}" for p, _, m in configured),
    )
    raw_results = await asyncio.gather(
        *[_run_one(p, k, m) for p, k, m in configured],
        return_exceptions=True,
    )

    provider_outputs: dict[str, list[dict[str, Any]]] = {}
    arena_summary: list[dict[str, Any]] = []
    first_error: dict[str, Any] | None = None

    for idx, item in enumerate(raw_results):
        prov, _, mdl = configured[idx]
        if isinstance(item, Exception):
            arena_summary.append({"provider": prov, "model": mdl, "status": "error", "error": str(item), "issues": 0, "duration_s": 0.0})
            if first_error is None:
                first_error = {"success": False, "error": str(item), "error_type": "unknown", "issues": []}
            continue
        p_name, res, dur = item
        if res.get("success") and not res.get("error"):
            iss = res.get("issues", [])
            provider_outputs[p_name] = iss
            arena_summary.append({"provider": p_name, "model": mdl, "status": "ok", "issues": len(iss), "duration_s": dur})
        else:
            arena_summary.append({"provider": p_name, "model": mdl, "status": "error", "error": res.get("error"), "issues": 0, "duration_s": dur})
            if first_error is None:
                first_error = res

    if not provider_outputs:
        return first_error or {"success": False, "error": "Aucune IA n'a répondu.", "error_type": "unknown", "issues": []}

    merged = merge_arena_results(hass, provider_outputs, static_findings)
    return {
        "success": True,
        "issues": merged,
        "ai_mode": AI_MODE_ARENA,
        "arena_summary": arena_summary,
    }
