"""Multi-user server mode: password auth, concurrency queue, and task TTL cleanup."""

from __future__ import annotations

import hmac
import logging
import os
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from .output_store import MANIFEST, purge_if_expired

log = logging.getLogger(__name__)

AuthRole = Literal["admin", "team"]
_TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_lock = threading.Lock()
_sem_limit: int = 0
_semaphore: threading.BoundedSemaphore | None = None
_active_jobs: int = 0
_waiting_jobs: int = 0
_active_task_ids: set[str] = set()


def server_mode_enabled() -> bool:
    """Return True when running as a shared multi-user web server behind HTTPS."""
    return os.getenv("UGC_SERVER_MODE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def auth_configured() -> bool:
    """Require owner credentials (or legacy passwords) in server mode (fail closed)."""
    return bool(
        os.getenv("UGC_OWNER_PASSWORD", "").strip()
        or os.getenv("UGC_ADMIN_PASSWORD", "").strip()
        or os.getenv("UGC_TEAM_PASSWORD", "").strip()
    )


def verify_access_password(candidate: str) -> AuthRole | None:
    """Validate login password in constant time and return role ('admin' or 'team')."""
    secret = candidate.strip()
    if not secret:
        return None
    admin_pw = os.getenv("UGC_ADMIN_PASSWORD", "").strip()
    if admin_pw and hmac.compare_digest(secret, admin_pw):
        return "admin"
    team_pw = os.getenv("UGC_TEAM_PASSWORD", "").strip()
    if team_pw and hmac.compare_digest(secret, team_pw):
        return "team"
    return None


def max_concurrent_jobs() -> int:
    """Cap concurrent FFmpeg renders on small 2C4G servers."""
    default = 1 if server_mode_enabled() else 2
    raw = os.getenv("UGC_MAX_CONCURRENT_JOBS", "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, min(4, value))


def task_ttl_hours() -> float:
    """Retention window for generated task folders; 0 disables auto-pruning."""
    default = 48.0 if server_mode_enabled() else 0.0
    raw = os.getenv("UGC_TASK_TTL_HOURS", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(0.0, value)


def _get_semaphore() -> tuple[threading.BoundedSemaphore, int]:
    global _sem_limit, _semaphore
    limit = max_concurrent_jobs()
    with _lock:
        if _semaphore is None or (_sem_limit != limit and _active_jobs == 0 and _waiting_jobs == 0):
            _sem_limit = limit
            _semaphore = threading.BoundedSemaphore(limit)
        return _semaphore, _sem_limit


def render_queue_snapshot() -> dict[str, int]:
    """Current render slot utilization for UI status indicators."""
    _, limit = _get_semaphore()
    with _lock:
        return {
            "active": _active_jobs,
            "waiting": _waiting_jobs,
            "limit": limit,
        }


@contextmanager
def render_slot(task_id: str = ""):
    """Serialize heavy rendering according to UGC_MAX_CONCURRENT_JOBS."""
    global _active_jobs, _waiting_jobs
    sem, _ = _get_semaphore()
    with _lock:
        _waiting_jobs += 1
    acquired = False
    try:
        sem.acquire()
        acquired = True
        with _lock:
            _waiting_jobs = max(0, _waiting_jobs - 1)
            _active_jobs += 1
            if task_id:
                _active_task_ids.add(task_id)
        yield
    finally:
        with _lock:
            if acquired:
                _active_jobs = max(0, _active_jobs - 1)
            else:
                _waiting_jobs = max(0, _waiting_jobs - 1)
            if task_id:
                _active_task_ids.discard(task_id)
        if acquired:
            sem.release()


def prune_expired_tasks(
    tasks_root: Path,
    *,
    ttl_hours: float | None = None,
    keep_task_id: str = "",
    include_oss: bool = False,
) -> int:
    """Remove old generated task folders to protect limited server disk space."""
    effective_ttl = task_ttl_hours() if ttl_hours is None else max(0.0, ttl_hours)
    if (effective_ttl <= 0 and not include_oss) or not tasks_root.is_dir():
        return 0
    cutoff = time.time() - effective_ttl * 3600.0
    removed = 0
    failures = 0
    with _lock:
        protected = set(_active_task_ids)
    if keep_task_id:
        protected.add(keep_task_id)
    for entry in tasks_root.iterdir():
        if (
            entry.name in protected
            or not _TASK_ID_RE.fullmatch(entry.name)
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            continue
        try:
            if (entry / MANIFEST).exists():
                if not include_oss or not purge_if_expired(entry):
                    continue
            else:
                if effective_ttl <= 0 or entry.stat().st_mtime >= cutoff:
                    continue
                if sys.platform.startswith("linux") and (entry / "tmp" / ".claimed").exists():
                    # The timer runs in a separate process. A live render holds
                    # this advisory lock, including time spent waiting in queue.
                    import fcntl
                    try:
                        with (entry / "tmp" / ".claimed").open("rb") as claim:
                            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except (BlockingIOError, FileNotFoundError):
                        continue
            shutil.rmtree(entry)
            removed += 1
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError, ValueError) as exc:
            failures += 1
            log.warning("Failed to prune UGC task %s (%s)", entry.name, type(exc).__name__)
    if failures and include_oss:
        raise RuntimeError(f"Cleanup will retry {failures} task(s).")
    return removed


def main() -> None:
    from app import paths

    count = prune_expired_tasks(paths.storage_root() / "ugc_tasks", include_oss=True)
    print(f"Expired task folders removed: {count}")


if __name__ == "__main__":
    main()
