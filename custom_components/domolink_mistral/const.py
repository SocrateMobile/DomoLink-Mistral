"""Constantes pour l'intégration DomoLink-Mistral IA (v4.0.1 Multi-IA)."""
from __future__ import annotations

DOMAIN = "domolink_mistral"
VERSION = "4.0.1"

CONF_SHOW_SIDEBAR_PANEL = "show_sidebar_panel"
DEFAULT_SHOW_SIDEBAR_PANEL = True

# Clés API Multi-IA (Mistral, Google Gemini, Anthropic Claude)
CONF_API_KEY = "api_key"
CONF_GEMINI_API_KEY = "gemini_api_key"
CONF_CLAUDE_API_KEY = "claude_api_key"

# Modes IA & Modèles
CONF_AI_MODE = "ai_mode"
AI_MODE_SINGLE = "single"
AI_MODE_ARENA = "arena"  # Mise en concurrence / consensus (2 ou 3 IA)

AI_MODES = {
    AI_MODE_SINGLE: "IA Unique (1 fournisseur principal)",
    AI_MODE_ARENA: "Multi-IA Concurrence / Consensus (1, 2 ou 3 IA)",
}

CONF_PRIMARY_PROVIDER = "primary_provider"
PROVIDER_MISTRAL = "mistral"
PROVIDER_GEMINI = "gemini"
PROVIDER_CLAUDE = "claude"

AI_PROVIDERS = {
    PROVIDER_MISTRAL: "Mistral AI",
    PROVIDER_GEMINI: "Google Gemini",
    PROVIDER_CLAUDE: "Anthropic Claude",
}

CONF_MODEL = "model"
CONF_GEMINI_MODEL = "gemini_model"
CONF_CLAUDE_MODEL = "claude_model"

CONF_SCAN_MODE = "scan_mode"
CONF_SCAN_FREQUENCY = "scan_frequency"
CONF_WATCHDOG_ENABLED = "watchdog_enabled"
CONF_FORCE_FULL_BACKUP = "force_full_backup"

MODE_LIVE = "live"
MODE_BOOT = "boot"
MODE_MANUAL = "manual"

DEFAULT_MODEL = "mistral-small-latest"
DEFAULT_GEMINI_MODEL = "gemini-4-neon"
DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"

MODELS = [
    "mistral-small-latest",   # Recommandé (Mistral Small 4 — Rapide, multimodal & raisonnement)
    "mistral-large-latest",   # Flagship haute précision (Mistral Large 4)
    "codestral-latest",       # Spécialisé YAML, Jinja2 & Code
    "ministral-14b-latest",   # Ministral 3 14B (Vision caméras & raisonnement)
    "ministral-8b-latest",    # Ministral 3 8B (Léger & rapide)
    "ministral-3b-latest",    # Ministral 3 3B (Ultra rapide / économique)
]

GEMINI_MODELS = [
    "gemini-4-neon",          # Recommandé (Frontier rapide, code/YAML & workflows complexes)
    "gemini-4-carbon",        # Flagship raisonnement maximal / diagnostics complexes
    "gemini-4-hydrogen",      # Rapide & efficace au quotidien
    "gemini-helium",          # Haute efficacité / économique
    "gemini-3.8-flash",       # Ultra rapide (génération 3.8)
    "gemini-3.5-flash-lite",  # Économique / haute cadence
    "gemini-3.1-pro-preview", # Raisonnement avancé 3.1
]

CLAUDE_MODELS = [
    "claude-sonnet-5-5",      # Recommandé (Meilleur équilibre vitesse / intelligence)
    "claude-opus-5-5",        # Analyse complexe & agentique
    "claude-haiku-5-5",       # Ultra rapide & économique
    "claude-fable-5-2",       # Raisonnement frontier avancé
]

SCAN_MODES = {
    MODE_LIVE: "Live (Analyse périodique)",
    MODE_BOOT: "Boot (3 min après démarrage)",
    MODE_MANUAL: "Manuel (Uniquement à la demande)",
}

# Liste blanche des domaines autorisés pour l'auto-fix (appareils et helpers domestiques)
ALLOWED_FIX_DOMAINS = {
    "automation", "script", "input_boolean", "input_number",
    "input_select", "input_text", "input_datetime",
    "light", "switch", "cover", "fan", "climate", "media_player",
    "scene", "group", "timer", "counter", "number", "select",
    "button", "text", "date", "time", "notify",
}

# Domaines autorisés pour le rechargement à chaud non destructif (reload_domain)
ALLOWED_RELOAD_DOMAINS = {
    "automation", "script", "scene", "group", "template",
    "input_boolean", "input_number", "input_select", "input_text",
    "input_datetime", "timer", "counter", "homeassistant",
}

# Services explicitement interdits (même si le domaine est autorisé)
BLOCKED_SERVICES = {
    "homeassistant.stop",
    "homeassistant.restart",
    "hassio.host_shutdown",
    "hassio.host_reboot",
    "hassio.addon_stop",
}

STORAGE_KEY = "domolink_mistral.ignored_issues"
STORAGE_VERSION = 2
BACKUP_DIR_NAME = ".domolink_mistral_backups"
MAX_YAML_BACKUPS = 30
