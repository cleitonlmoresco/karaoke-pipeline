"""Persistencia do estado de trabalho por projeto (arquivo unico no app data).

O estado nunca e gravado dentro da pasta do projeto: apenas em
``application_data_root()/workspace.json``.  Escrita atomica, comparacao de
bytes para nao subir mtime sem mudanca e leitura tolerante a JSON invalido.
"""

from __future__ import annotations

import codecs
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

from .platform_paths import application_data_root

WORKSPACE_FILENAME = "workspace.json"
SCHEMA_VERSION = 1


def workspace_path(path: str | Path | None = None) -> Path:
    """Workspace file location (override for tests via env or argument)."""
    if path is not None:
        return Path(path)
    override = os.environ.get("LYRICS_ALIGNER_WORKSPACE_PATH")
    if override:
        return Path(override)
    return application_data_root() / WORKSPACE_FILENAME


def default_workspace() -> dict[str, Any]:
    return {
        "version": SCHEMA_VERSION,
        "last_project": None,
        "active_tab": 0,
        "projects": {},
    }


def load_workspace(path: str | Path | None = None) -> dict[str, Any]:
    """Read the workspace, returning a safe default on any problem."""
    target = workspace_path(path)
    try:
        raw = target.read_bytes()
    except OSError:
        return default_workspace()
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeError):
        return default_workspace()
    if not isinstance(data, dict):
        return default_workspace()
    default = default_workspace()
    if not isinstance(data.get("projects"), dict):
        data["projects"] = {}
    if not isinstance(data.get("last_project"), (str, type(None))):
        data["last_project"] = None
    try:
        data["active_tab"] = max(0, int(data.get("active_tab", 0)))
    except (TypeError, ValueError):
        data["active_tab"] = default["active_tab"]
    data["version"] = SCHEMA_VERSION
    return data


def project_key(path: str | Path) -> str:
    """Stable per-project key (absolute path)."""
    return str(Path(path).expanduser().resolve())


def save_workspace(
    state: Mapping[str, Any], path: str | Path | None = None
) -> Path:
    """Atomically write the workspace; no-op when bytes are unchanged."""
    target = workspace_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state)
    payload["version"] = SCHEMA_VERSION
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    data = text.encode("utf-8")
    try:
        old = target.read_bytes()
    except OSError:
        old = None
    if old == data:
        return target
    bom = bool(old and old.startswith(codecs.BOM_UTF8))
    if bom:
        data = codecs.BOM_UTF8 + data
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return target
