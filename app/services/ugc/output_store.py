"""Private, expiring task media. Object names are derived from validated local task IDs."""

import json
import math
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .object_store import ObjectStoreError, get_store

MANIFEST = "oss_outputs.json"
RETENTION_SECONDS = 48 * 3600
_NAME = re.compile(r"(?:variant|clean_hook)_[1-5]\.mp4")


class OutputExpired(ValueError):
    pass


def _key(folder: Path, name: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", folder.name) or not _NAME.fullmatch(name):
        raise ValueError("Invalid task media.")
    return f"outputs/{folder.name}/{name}"


def _manifest(folder: Path):
    path = folder / MANIFEST
    if folder.is_symlink() or path.is_symlink():
        raise ValueError("Invalid task storage.")
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError("Invalid task manifest.")
    for name in data["files"]:
        _key(folder, name)
    if not math.isfinite(data["completed_at"]):
        raise ValueError("Invalid completion time.")
    return data


def _store():
    store = get_store()
    if store is None:
        raise ObjectStoreError("Private output storage is unavailable.")
    return store


def publish(folder: Path, variants) -> None:
    store = get_store()
    if store is None:
        return
    names = []
    for variant in variants:
        names.append(f"variant_{variant.variant_index}.mp4")
        if variant.clean_hook_path:
            names.append(f"clean_hook_{variant.variant_index}.mp4")
    for name in names:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing verified task media.")
        store.put_file(_key(folder, name), path)
    # Start the retention clock after every object has been verified by OSS.
    data = {"completed_at": time.time(), "files": names}
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as pending:
        json.dump(data, pending)
    Path(pending.name).replace(folder / MANIFEST)
    for name in names:
        (folder / name).unlink(missing_ok=True)


def _remaining(data) -> int:
    seconds = math.floor(data["completed_at"] + RETENTION_SECONDS - time.time())
    if seconds < 1:
        raise OutputExpired("成片已满 48 小时，下载已关闭。")
    return seconds


def signed_video(folder: Path, index: int) -> str | None:
    data = _manifest(folder)
    if data is None:
        return None
    name = f"variant_{index}.mp4"
    if name not in data["files"]:
        raise FileNotFoundError("Variant unavailable.")
    ttl = min(900, _remaining(data))
    return _store().signed_get_url(_key(folder, name), ttl)


@contextmanager
def clean_hook_source(folder: Path, index: int):
    """Materialize only the selected clean opening during promotion into the library."""
    name = f"clean_hook_{index}.mp4"
    key = _key(folder, name)
    data = _manifest(folder)
    if data is None:
        path = folder / name
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError("Opening unavailable.")
        yield path
        return
    _remaining(data)
    if name not in data["files"]:
        raise FileNotFoundError("Opening unavailable.")
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        yield _store().download_file(key, Path(scratch) / name)


def purge_if_expired(folder: Path) -> bool:
    """Delete only this task's media. Keep the manifest for retry on any OSS error."""
    data = _manifest(folder)
    if data is None or time.time() < data["completed_at"] + RETENTION_SECONDS:
        return False
    store = _store()
    for name in data["files"]:
        store.delete(_key(folder, name))
    return True
