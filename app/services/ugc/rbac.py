"""Three-tier RBAC (owner / admin / member) and workspace isolation for UGC Studio Server Mode."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app import paths

Role = Literal["owner", "admin", "member"]
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
_WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{8,16}$")
_store_lock = threading.Lock()


class Workspace(BaseModel):
    model_config = ConfigDict(extra="ignore")
    workspace_id: str
    name: str = Field(min_length=1, max_length=60)
    owner_username: str = Field(min_length=2, max_length=32)
    created_at: str = ""


class UserRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")
    username: str
    display_name: str = Field(min_length=1, max_length=60)
    role: Literal["admin", "member"]
    password_hash: str = Field(repr=False)
    workspace_ids: list[str] = Field(default_factory=list)
    managed_by: str = ""
    active: bool = True
    created_at: str = ""


class AuthUser(BaseModel):
    """Authenticated session principal (never carries password hashes)."""

    model_config = ConfigDict(frozen=True)
    username: str
    display_name: str
    role: Role
    workspace_ids: tuple[str, ...] = ()
    managed_by: str = ""


class _RBACStore(BaseModel):
    model_config = ConfigDict(extra="ignore")
    version: int = 1
    workspaces: list[Workspace] = Field(default_factory=list)
    users: list[UserRecord] = Field(default_factory=list)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _store_path() -> Path:
    return paths.runtime_root() / "resource" / "ugc_users.json"


def owner_username() -> str:
    raw = os.getenv("UGC_OWNER_USERNAME", "stormg").strip().lower()
    return raw if _USERNAME_RE.fullmatch(raw) else "stormg"


def owner_password() -> str:
    return (
        os.getenv("UGC_OWNER_PASSWORD", "").strip()
        or os.getenv("UGC_ADMIN_PASSWORD", "").strip()
    )


def owner_configured() -> bool:
    return bool(owner_password())


def _hash_password(password: str) -> str:
    if len(password) < 4:
        raise ValueError("密码至少需要 4 位字符。")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${derived.hex()}"


def _verify_password_hash(password: str, stored: str) -> bool:
    parts = stored.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return hmac.compare_digest(actual, expected)


def _normalize_username(username: str) -> str:
    clean = username.strip().lower()
    if not _USERNAME_RE.fullmatch(clean):
        raise ValueError("账号名需为 2–32 位小写字母、数字或 ._-，且以字母或数字开头。")
    return clean


def _load_store_unlocked() -> _RBACStore:
    path = _store_path()
    if not path.is_file():
        return _RBACStore()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _RBACStore.model_validate(data)
    except (OSError, ValueError):
        return _RBACStore()


def _save_store_unlocked(store: _RBACStore) -> Path:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(store.model_dump(), ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".rbac-", suffix=".tmp")
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return path


def authenticate_user(username: str, password: str) -> AuthUser | None:
    """Authenticate an owner, admin, or team member account."""
    clean_user = username.strip().lower()
    secret = password.strip()
    if not clean_user or not secret:
        return None

    # 1. Owner account from server environment (highest authority, immutable via UI).
    env_owner = owner_username()
    env_owner_pw = owner_password()
    if env_owner_pw and clean_user == env_owner and hmac.compare_digest(secret, env_owner_pw):
        with _store_lock:
            store = _load_store_unlocked()
            all_ws = tuple(ws.workspace_id for ws in store.workspaces)
        return AuthUser(
            username=env_owner,
            display_name=f"{env_owner}（所有者）",
            role="owner",
            workspace_ids=all_ws,
        )

    # 2. Managed admin / member accounts in ugc_users.json.
    with _store_lock:
        store = _load_store_unlocked()
        for record in store.users:
            if record.username == clean_user:
                if not record.active:
                    return None
                if not _verify_password_hash(secret, record.password_hash):
                    return None
                if record.role == "admin":
                    ws_ids = tuple(
                        ws.workspace_id
                        for ws in store.workspaces
                        if ws.owner_username == record.username
                    )
                else:
                    valid_ws = {ws.workspace_id for ws in store.workspaces}
                    ws_ids = tuple(w for w in record.workspace_ids if w in valid_ws)
                return AuthUser(
                    username=record.username,
                    display_name=record.display_name,
                    role=record.role,
                    workspace_ids=ws_ids,
                    managed_by=record.managed_by,
                )
    return None


def refresh_auth_user(actor: AuthUser) -> AuthUser | None:
    """Re-read live role/workspace bindings so revocations take effect immediately."""
    if actor.role == "owner":
        if not owner_configured() or actor.username != owner_username():
            return None
        with _store_lock:
            store = _load_store_unlocked()
            all_ws = tuple(ws.workspace_id for ws in store.workspaces)
        return AuthUser(
            username=actor.username,
            display_name=actor.display_name,
            role="owner",
            workspace_ids=all_ws,
        )
    with _store_lock:
        store = _load_store_unlocked()
        for record in store.users:
            if record.username == actor.username:
                if not record.active:
                    return None
                if record.role == "admin":
                    ws_ids = tuple(
                        ws.workspace_id
                        for ws in store.workspaces
                        if ws.owner_username == record.username
                    )
                else:
                    valid_ws = {ws.workspace_id for ws in store.workspaces}
                    ws_ids = tuple(w for w in record.workspace_ids if w in valid_ws)
                return AuthUser(
                    username=record.username,
                    display_name=record.display_name,
                    role=record.role,
                    workspace_ids=ws_ids,
                    managed_by=record.managed_by,
                )
    return None


def list_visible_workspaces(actor: AuthUser) -> list[Workspace]:
    with _store_lock:
        store = _load_store_unlocked()
        if actor.role == "owner":
            return list(store.workspaces)
        if actor.role == "admin":
            return [ws for ws in store.workspaces if ws.owner_username == actor.username]
        allowed = set(actor.workspace_ids)
        return [ws for ws in store.workspaces if ws.workspace_id in allowed]


def list_visible_users(actor: AuthUser) -> list[dict]:
    """Return redacted user dicts visible to the caller (never exposes password hashes)."""
    with _store_lock:
        store = _load_store_unlocked()
        ws_names = {ws.workspace_id: ws.name for ws in store.workspaces}
        admin_ws = {
            ws.workspace_id
            for ws in store.workspaces
            if ws.owner_username == actor.username
        }
        visible: list[UserRecord] = []
        if actor.role == "owner":
            visible = list(store.users)
        elif actor.role == "admin":
            visible = [
                u
                for u in store.users
                if u.role == "member"
                and (
                    u.managed_by == actor.username
                    or (u.workspace_ids and set(u.workspace_ids).issubset(admin_ws))
                )
            ]
        return [
            {
                "username": u.username,
                "display_name": u.display_name,
                "role": u.role,
                "workspace_ids": list(u.workspace_ids),
                "workspace_names": [ws_names.get(w, w) for w in u.workspace_ids],
                "managed_by": u.managed_by,
                "active": u.active,
                "created_at": u.created_at,
            }
            for u in visible
        ]


def create_workspace(
    actor: AuthUser,
    name: str,
    *,
    manager_username: str | None = None,
) -> Workspace:
    if actor.role == "member":
        raise PermissionError("团队成员无权创建工作组。")
    clean_name = " ".join(name.split()).strip()[:60]
    if not clean_name:
        raise ValueError("请填写工作组名称。")

    with _store_lock:
        store = _load_store_unlocked()
        if actor.role == "admin":
            target_manager = actor.username
        else:
            if manager_username and manager_username.strip().lower() != owner_username():
                mgr = _normalize_username(manager_username)
                if not any(u.username == mgr and u.role == "admin" for u in store.users):
                    raise ValueError(f"管理员账号 `{mgr}` 不存在。")
                target_manager = mgr
            else:
                target_manager = actor.username

        if any(
            ws.owner_username == target_manager and ws.name.lower() == clean_name.lower()
            for ws in store.workspaces
        ):
            raise ValueError(f"工作组「{clean_name}」已存在。")

        ws = Workspace(
            workspace_id=f"ws_{uuid4().hex[:10]}",
            name=clean_name,
            owner_username=target_manager,
            created_at=_now_iso(),
        )
        store.workspaces.append(ws)
        _save_store_unlocked(store)
        return ws


def rename_workspace(actor: AuthUser, workspace_id: str, new_name: str) -> Workspace:
    if actor.role == "member":
        raise PermissionError("团队成员无权修改工作组。")
    clean_name = " ".join(new_name.split()).strip()[:60]
    if not clean_name:
        raise ValueError("工作组名称不能为空。")

    with _store_lock:
        store = _load_store_unlocked()
        target = next((w for w in store.workspaces if w.workspace_id == workspace_id), None)
        if target is None:
            raise ValueError("目标工作组不存在。")
        if actor.role == "admin" and target.owner_username != actor.username:
            raise PermissionError("只能修改自己管理的工作组。")
        target.name = clean_name
        _save_store_unlocked(store)
        return target


def delete_workspace(actor: AuthUser, workspace_id: str) -> bool:
    if actor.role == "member":
        raise PermissionError("团队成员无权删除工作组。")
    if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise ValueError("工作组 ID 格式无效。")

    with _store_lock:
        store = _load_store_unlocked()
        target = next((w for w in store.workspaces if w.workspace_id == workspace_id), None)
        if target is None:
            return False
        if actor.role == "admin" and target.owner_username != actor.username:
            raise PermissionError("只能删除自己管理的工作组。")
        store.workspaces = [w for w in store.workspaces if w.workspace_id != workspace_id]
        for user in store.users:
            if workspace_id in user.workspace_ids:
                user.workspace_ids = [w for w in user.workspace_ids if w != workspace_id]
        _save_store_unlocked(store)
        return True


def _validate_workspace_assignment(
    actor: AuthUser,
    store: _RBACStore,
    workspace_ids: list[str],
    *,
    role: Literal["admin", "member"],
) -> list[str]:
    valid_map = {ws.workspace_id: ws for ws in store.workspaces}
    unique = list(dict.fromkeys(w.strip() for w in workspace_ids if w.strip()))
    for wid in unique:
        ws = valid_map.get(wid)
        if ws is None:
            raise ValueError(f"工作组 `{wid}` 不存在。")
        if actor.role == "admin" and ws.owner_username != actor.username:
            raise PermissionError("管理员只能将成员分配到自己名下的工作组。")
    if role == "member" and actor.role == "admin" and not unique:
        raise ValueError("请先创建并至少选择一个你管理的工作组。")
    return unique


def create_user(
    actor: AuthUser,
    *,
    username: str,
    display_name: str,
    password: str,
    role: Literal["admin", "member"],
    workspace_ids: list[str] | None = None,
    auto_create_workspace_name: str = "",
) -> dict:
    if actor.role == "member":
        raise PermissionError("团队成员无权添加账号。")
    if actor.role == "admin" and role != "member":
        raise PermissionError("管理员只能创建团队成员，不能创建其他管理员。")

    clean_user = _normalize_username(username)
    clean_display = " ".join(display_name.split()).strip()[:60] or clean_user
    if clean_user == owner_username():
        raise ValueError("不能与所有者账号重名。")

    pw_hash = _hash_password(password.strip())
    with _store_lock:
        store = _load_store_unlocked()
        if any(u.username == clean_user for u in store.users):
            raise ValueError(f"账号 `{clean_user}` 已存在。")

        assigned = _validate_workspace_assignment(
            actor, store, workspace_ids or [], role=role
        )
        created_ws: Workspace | None = None
        if role == "admin" and auto_create_workspace_name.strip():
            ws_name = " ".join(auto_create_workspace_name.split()).strip()[:60]
            created_ws = Workspace(
                workspace_id=f"ws_{uuid4().hex[:10]}",
                name=ws_name,
                owner_username=clean_user,
                created_at=_now_iso(),
            )
            store.workspaces.append(created_ws)
            assigned = [created_ws.workspace_id]

        record = UserRecord(
            username=clean_user,
            display_name=clean_display,
            role=role,
            password_hash=pw_hash,
            workspace_ids=assigned,
            managed_by=actor.username,
            active=True,
            created_at=_now_iso(),
        )
        store.users.append(record)
        _save_store_unlocked(store)
        return {
            "username": record.username,
            "display_name": record.display_name,
            "role": record.role,
            "workspace_ids": list(record.workspace_ids),
            "created_workspace_id": created_ws.workspace_id if created_ws else None,
        }


def _assert_can_manage_user(actor: AuthUser, target: UserRecord, store: _RBACStore) -> None:
    if actor.role == "owner":
        return
    if actor.role != "admin":
        raise PermissionError("无权管理其他成员账号。")
    if target.role != "member":
        raise PermissionError("管理员不能修改或删除其他管理员账号。")
    admin_ws = {
        ws.workspace_id for ws in store.workspaces if ws.owner_username == actor.username
    }
    in_own_scope = target.managed_by == actor.username or (
        bool(target.workspace_ids) and set(target.workspace_ids).issubset(admin_ws)
    )
    if not in_own_scope:
        raise PermissionError("只能管理自己名下工作组的团队成员。")


def update_user(
    actor: AuthUser,
    target_username: str,
    *,
    display_name: str | None = None,
    password: str | None = None,
    workspace_ids: list[str] | None = None,
    active: bool | None = None,
) -> dict:
    clean_target = target_username.strip().lower()
    if clean_target == owner_username():
        raise PermissionError("所有者账号由服务器环境变量控制，不可在此修改。")

    with _store_lock:
        store = _load_store_unlocked()
        target = next((u for u in store.users if u.username == clean_target), None)
        if target is None:
            raise ValueError(f"账号 `{clean_target}` 不存在。")
        _assert_can_manage_user(actor, target, store)

        if display_name is not None:
            clean_name = " ".join(display_name.split()).strip()[:60]
            if clean_name:
                target.display_name = clean_name
        if password is not None and password.strip():
            target.password_hash = _hash_password(password.strip())
        if workspace_ids is not None:
            target.workspace_ids = _validate_workspace_assignment(
                actor, store, workspace_ids, role=target.role
            )
        if active is not None:
            target.active = bool(active)

        _save_store_unlocked(store)
        return {
            "username": target.username,
            "display_name": target.display_name,
            "role": target.role,
            "workspace_ids": list(target.workspace_ids),
            "active": target.active,
        }


def delete_user(actor: AuthUser, target_username: str) -> bool:
    clean_target = target_username.strip().lower()
    if clean_target == owner_username():
        raise PermissionError("不能删除所有者账号。")

    with _store_lock:
        store = _load_store_unlocked()
        target = next((u for u in store.users if u.username == clean_target), None)
        if target is None:
            return False
        _assert_can_manage_user(actor, target, store)
        store.users = [u for u in store.users if u.username != clean_target]
        _save_store_unlocked(store)
        return True
