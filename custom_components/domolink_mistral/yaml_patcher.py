"""Moteur de patch YAML chirurgical, validé et réversible pour DomoLink-Mistral IA (v4.0.0).

Garanties de sécurité AppSec :
- Confinement canonique strict dans config_dir (protection path traversal via os.path.realpath)
- Interdiction absolue sur secrets.yaml, .storage/* et tout fichier non .yaml
- Remplacement uniquement si old_block apparaît exactement 1 fois (zéro ambiguïté)
- Validation syntaxique PyYAML (_HaSafeLoader) AVANT toute écriture disque
- Sauvegarde horodatée atomique (.domolink_mistral_backups/) + rollback en 1 clic
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import glob
import logging
import os
from typing import Any

from homeassistant.core import HomeAssistant

from .const import BACKUP_DIR_NAME, MAX_YAML_BACKUPS

_LOGGER = logging.getLogger(__name__)

_FORBIDDEN_BASENAMES = {"secrets.yaml", "secrets.yml"}
_FORBIDDEN_SEGMENTS = {".storage", ".git", "__pycache__", BACKUP_DIR_NAME}


@dataclass
class PatchPreview:
    """Résultat d'une prévisualisation de patch YAML (Dry-Run)."""

    valid: bool
    rel_path: str
    diff: str = ""
    error: str | None = None
    new_content: str = ""


def _validate_yaml_syntax(content: str) -> tuple[bool, str | None]:
    """Valide la syntaxe YAML en tolérant les balises Home Assistant (!include, !secret, !lambda)."""
    try:
        import yaml

        class _HaSafeLoader(yaml.SafeLoader):
            pass

        def _dummy_constructor(loader: Any, _suffix: Any, node: Any) -> Any:
            if isinstance(node, yaml.ScalarNode):
                return loader.construct_scalar(node)
            if isinstance(node, yaml.SequenceNode):
                return loader.construct_sequence(node)
            if isinstance(node, yaml.MappingNode):
                return loader.construct_mapping(node)
            return None

        _HaSafeLoader.add_multi_constructor("!", _dummy_constructor)
        yaml.load(content, Loader=_HaSafeLoader)
        return True, None
    except Exception as err:
        return False, str(err)


def _resolve_safe_yaml_path(config_dir: str, rel_path: str) -> tuple[str | None, str | None]:
    """Résout un chemin relatif en vérifiant le confinement strict et la liste noire."""
    if not rel_path or not isinstance(rel_path, str):
        return None, "Chemin de fichier manquant."

    clean_rel = rel_path.strip().lstrip("/\\")
    if ".." in clean_rel.split("/") or ".." in clean_rel.split("\\"):
        return None, "Chemin refusé (traversal interdit)."

    ext = os.path.splitext(clean_rel)[1].lower()
    if ext not in (".yaml", ".yml"):
        return None, "Seuls les fichiers .yaml/.yml sont autorisés."

    base = os.path.basename(clean_rel).lower()
    if base in _FORBIDDEN_BASENAMES:
        return None, "Modification de secrets.yaml strictement interdite."

    parts = {p.lower() for p in clean_rel.replace("\\", "/").split("/")}
    if parts & _FORBIDDEN_SEGMENTS:
        return None, "Répertoire système protégé interdit."

    real_root = os.path.realpath(config_dir)
    target = os.path.realpath(os.path.join(real_root, clean_rel))
    if not target.startswith(real_root + os.sep):
        return None, "Chemin hors du répertoire de configuration Home Assistant."

    if not os.path.isfile(target):
        return None, f"Fichier introuvable : {clean_rel}"

    return target, None


def preview_yaml_patch(
    config_dir: str, rel_path: str, old_block: str, new_block: str
) -> PatchPreview:
    """Valide un patch YAML sans écrire sur disque et génère son diff unifié."""
    target, err = _resolve_safe_yaml_path(config_dir, rel_path)
    if err or not target:
        return PatchPreview(valid=False, rel_path=rel_path, error=err or "Chemin invalide")

    if not old_block or not isinstance(old_block, str):
        return PatchPreview(valid=False, rel_path=rel_path, error="Bloc source (old_block) vide.")

    try:
        with open(target, "r", encoding="utf-8") as fh:
            original = fh.read()
    except OSError as read_err:
        return PatchPreview(valid=False, rel_path=rel_path, error=f"Lecture impossible : {read_err}")

    occurrences = original.count(old_block)
    if occurrences == 0:
        return PatchPreview(valid=False, rel_path=rel_path, error="Bloc source introuvable dans le fichier.")
    if occurrences > 1:
        return PatchPreview(
            valid=False,
            rel_path=rel_path,
            error=f"Bloc source ambigu ({occurrences} occurrences). Fournissez plus de contexte.",
        )

    patched = original.replace(old_block, new_block, 1)
    ok_yaml, yaml_err = _validate_yaml_syntax(patched)
    if not ok_yaml:
        return PatchPreview(
            valid=False,
            rel_path=rel_path,
            error=f"Le YAML résultant est invalide : {yaml_err}",
        )

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            patched.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=3,
        )
    )
    return PatchPreview(
        valid=True,
        rel_path=rel_path,
        diff="".join(diff_lines),
        new_content=patched,
    )


def _prune_backups(backup_dir: str) -> None:
    """Conserve uniquement les MAX_YAML_BACKUPS plus récents."""
    files = sorted(glob.glob(os.path.join(backup_dir, "*.bak")))
    if len(files) > MAX_YAML_BACKUPS:
        for old_file in files[: len(files) - MAX_YAML_BACKUPS]:
            try:
                os.remove(old_file)
            except OSError:
                pass


async def apply_yaml_patch(
    hass: HomeAssistant, rel_path: str, old_block: str, new_block: str
) -> dict[str, Any]:
    """Applique un patch YAML validé avec sauvegarde .bak atomique et retourne un rollback_id."""
    config_dir = hass.config.config_dir

    def _do_patch() -> dict[str, Any]:
        preview = preview_yaml_patch(config_dir, rel_path, old_block, new_block)
        if not preview.valid:
            return {"success": False, "error": preview.error, "diff": ""}

        target, err = _resolve_safe_yaml_path(config_dir, rel_path)
        if err or not target:
            return {"success": False, "error": err, "diff": ""}

        backup_dir = os.path.join(os.path.realpath(config_dir), BACKUP_DIR_NAME)
        os.makedirs(backup_dir, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe_flat = rel_path.replace("/", "__").replace("\\", "__")
        backup_name = f"{ts}__{safe_flat}.bak"
        backup_path = os.path.join(backup_dir, backup_name)

        with open(target, "r", encoding="utf-8") as src:
            orig = src.read()
        with open(backup_path, "w", encoding="utf-8") as bkp:
            bkp.write(orig)

        tmp_path = f"{target}.domolink.tmp"
        with open(tmp_path, "w", encoding="utf-8") as out:
            out.write(preview.new_content)
        os.replace(tmp_path, target)
        _prune_backups(backup_dir)

        return {
            "success": True,
            "rel_path": rel_path,
            "backup_id": backup_name,
            "diff": preview.diff,
        }

    return await hass.async_add_executor_job(_do_patch)


async def rollback_yaml_patch(hass: HomeAssistant, backup_id: str) -> dict[str, Any]:
    """Restaure un fichier YAML depuis un backup_id créé par apply_yaml_patch."""
    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id or not backup_id.endswith(".bak"):
        return {"success": False, "error": "Identifiant de sauvegarde invalide."}

    config_dir = hass.config.config_dir

    def _do_rollback() -> dict[str, Any]:
        real_root = os.path.realpath(config_dir)
        backup_path = os.path.realpath(os.path.join(real_root, BACKUP_DIR_NAME, backup_id))
        if not backup_path.startswith(os.path.join(real_root, BACKUP_DIR_NAME) + os.sep):
            return {"success": False, "error": "Chemin de sauvegarde non autorisé."}
        if not os.path.isfile(backup_path):
            return {"success": False, "error": "Sauvegarde introuvable."}

        # Extraire rel_path depuis "<ts>__<rel_path_flattened>.bak"
        parts = backup_id[:-4].split("__", 1)
        if len(parts) != 2 or not parts[1]:
            return {"success": False, "error": "Format de nom de sauvegarde invalide."}
        rel_path = parts[1].replace("__", "/")

        target, err = _resolve_safe_yaml_path(config_dir, rel_path)
        if err or not target:
            return {"success": False, "error": err or "Cible invalide."}

        with open(backup_path, "r", encoding="utf-8") as bkp:
            restored = bkp.read()
        tmp_path = f"{target}.domolink.tmp"
        with open(tmp_path, "w", encoding="utf-8") as out:
            out.write(restored)
        os.replace(tmp_path, target)
        return {"success": True, "rel_path": rel_path, "backup_id": backup_id}

    return await hass.async_add_executor_job(_do_rollback)
