"""Local cache for verified long-lived OSS objects. Local libraries stay independent."""

import hashlib
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from filelock import FileLock

from app import paths

from .object_store import get_store as get_store

# Recently returned Paths may still be open or about to be consumed by FFmpeg.
# Bound the cold cache, keeping active files for an hour.
CACHE_BYTES = 512 * 1024**2
CACHE_GRACE_SEC = 3600


def sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _cache_root() -> Path:
    root = paths.storage_root().resolve() / "ugc_library_cache"
    if root.is_symlink():
        raise ValueError("Invalid library cache.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def edit_lock() -> FileLock:
    """Serialize library edits and migration across processes on this installation."""
    return FileLock(str(_cache_root() / ".edit.lock"), timeout=120)


def _prune(root: Path, keep: Path) -> None:
    now = time.time()
    entries = []
    total = 0
    for folder in root.iterdir():
        if not re.fullmatch(r"[a-f0-9]{64}", folder.name) or folder.is_symlink():
            continue
        for entry in folder.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            info = entry.stat()
            total += info.st_size
            entries.append((info.st_mtime, info.st_size, entry))
    for mtime, size, entry in sorted(entries):
        if total <= CACHE_BYTES or now - mtime < CACHE_GRACE_SEC:
            break
        if entry != keep:
            entry.unlink()
            total -= size
            if not any(entry.parent.iterdir()):
                entry.parent.rmdir()


def cached_file(
    store, key: str, max_bytes: int, *, validate=None, source: Path | None = None
) -> Path:
    info = store.stat(key)
    if not 0 < info.size <= max_bytes or not re.fullmatch(r"[a-f0-9]{64}", info.sha256):
        raise ValueError("Invalid library object size or digest.")
    root = _cache_root()
    folder = root / info.sha256
    name = key.rsplit("/", 1)[-1]
    if not name or name.startswith(".") or Path(name).name != name or "\\" in name:
        raise ValueError("Invalid library object filename.")
    target = folder / name
    with FileLock(str(root / ".cache.lock"), timeout=180):
        if target.resolve() != target:
            raise ValueError("Invalid cached library asset.")
        if (
            target.is_file()
            and target.stat().st_size == info.size
            and sha256_file(target) == info.sha256
        ):
            target.touch()
            _prune(root, target)
            return target
        with tempfile.TemporaryDirectory(dir=root, prefix=".fetch-") as tmp:
            staged = Path(tmp) / name
            if source is None:
                store.download_file(key, staged)
            else:
                shutil.copyfile(source, staged)
            if staged.stat().st_size != info.size or sha256_file(staged) != info.sha256:
                raise ValueError("Library object checksum changed during retrieval.")
            if validate:
                validate(staged)
            folder.mkdir(mode=0o700, exist_ok=True)
            os.replace(staged, target)
        _prune(root, target)
        return target


def put_new_or_same(store, key: str, path: Path) -> bool:
    """Resume a partial import while refusing to replace different remote content."""
    try:
        current = store.stat(key)
    except FileNotFoundError:
        current = store.put_file(key, path)
        uploaded = True
    else:
        uploaded = False
    if current.size != path.stat().st_size or current.sha256 != sha256_file(path):
        raise ValueError(f"Different content exists for {key}.")
    return uploaded
