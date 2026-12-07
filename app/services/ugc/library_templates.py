"""Shared production presets, containing only reusable UGCTaskRequest settings."""

import json
import os
import re
import tempfile
from pathlib import Path, PureWindowsPath

from app import paths
from app.models.ugc_schema import UGCTaskRequest

from . import library_assets as library

MAX_TEMPLATE_BYTES = 64 * 1024
_FIELDS = {
    "layout_mode",
    "language",
    "hook_mode",
    "hook_emotion",
    "batch_count",
    "talking_actor_duration_sec",
    "body_duration_sec",
    "bgm_enabled",
    "subtitle_enabled",
    "subtitle_style",
}


def template_name(name: str) -> str:
    if (
        not re.fullmatch(r"[\w][\w .-]{0,79}\.json", name)
        or ".." in name
        or PureWindowsPath(name).is_reserved()
    ):
        raise ValueError("Use a short .json filename without directory components.")
    return name


def validate_template(payload: bytes) -> dict:
    if not 0 < len(payload) <= MAX_TEMPLATE_BYTES:
        raise ValueError("Template must be a JSON file of at most 64 KiB.")
    raw = json.loads(payload.decode("utf-8"))
    if not isinstance(raw, dict) or not raw or set(raw) - _FIELDS:
        raise ValueError("Template contains unsupported production fields.")
    style = raw.get("subtitle_style", {})
    if not isinstance(style, dict) or set(style) - {"preset"}:
        raise ValueError("Templates support subtitle_style.preset.")
    if any(value is None for value in raw.values()):
        raise ValueError("Template fields must have values.")
    request = UGCTaskRequest(
        product_name="Template", pain_point="Validation", product_clips=["clip"], **raw
    )
    return request.model_dump(include=set(raw), exclude_unset=True)


def _root() -> Path:
    directory = paths.runtime_root().resolve() / "resource" / "ugc_templates"
    if directory.resolve() != directory:
        raise ValueError("Invalid template library.")
    return directory


def list_templates() -> list[str]:
    store = library.get_store()
    if store is not None:
        names = [
            k.removeprefix("library/templates/")
            for k in store.keys("library/templates/")
        ]
    else:
        root = _root()
        names = (
            [p.name for p in root.iterdir() if p.is_file() and not p.is_symlink()]
            if root.is_dir()
            else []
        )
    result = []
    for name in names:
        try:
            result.append(template_name(name))
        except ValueError:
            continue
    return sorted(result)


def load_template(filename: str) -> dict:
    name = template_name(filename)
    store = library.get_store()
    if store is not None:
        source = library.cached_file(
            store, "library/templates/" + name, MAX_TEMPLATE_BYTES
        )
    else:
        source = _root() / name
    if source.is_symlink() or source.stat().st_size > MAX_TEMPLATE_BYTES:
        raise ValueError("Invalid template file.")
    return validate_template(source.read_bytes())


def save_template(filename: str, payload: bytes) -> str:
    name = template_name(filename)
    validate_template(payload)
    store = library.get_store()
    root = None if store is not None else _root()
    if root is not None:
        root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".template-") as tmp:
        staged = Path(tmp) / name
        staged.write_bytes(payload)
        if store is not None:
            with library.edit_lock():
                store.put_file("library/templates/" + name, staged)
        else:
            os.replace(staged, root / name)
    return name


def delete_template(filename: str) -> None:
    name = template_name(filename)
    store = library.get_store()
    if store is not None:
        with library.edit_lock():
            store.delete("library/templates/" + name)
    else:
        (_root() / name).unlink(missing_ok=True)
