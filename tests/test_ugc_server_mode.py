"""Tests for 3-tier RBAC (owner/admin/member), workspace isolation, queue, and TTL pruning."""

import os
import threading
import time
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from app.services.ugc.agent_planner import list_product_profiles, save_product_profile
from app.services.ugc.rbac import (
    authenticate_user,
    create_user,
    create_workspace,
    delete_user,
    delete_workspace,
    list_visible_users,
    list_visible_workspaces,
    rename_workspace,
    update_user,
)
from app.services.ugc.server_runtime import (
    prune_expired_tasks,
    render_queue_snapshot,
    render_slot,
)
from webui import ugc_studio

PAGE = Path(ugc_studio.__file__)


def test_three_tier_rbac_and_workspace_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_OWNER_USERNAME", "stormg")
    monkeypatch.setenv("UGC_OWNER_PASSWORD", "owner-top-secret")

    # 1) Owner authenticates and creates two isolated admins (boss_a & boss_b).
    assert authenticate_user("stormg", "wrong") is None
    owner = authenticate_user("stormg", "owner-top-secret")
    assert owner is not None and owner.role == "owner"

    res_a = create_user(
        owner,
        username="boss_a",
        display_name="王总",
        password="boss-a-pass",
        role="admin",
        auto_create_workspace_name="王总北美组",
    )
    res_b = create_user(
        owner,
        username="boss_b",
        display_name="李总",
        password="boss-b-pass",
        role="admin",
        auto_create_workspace_name="李总拉美组",
    )
    ws_a1 = res_a["created_workspace_id"]
    ws_b1 = res_b["created_workspace_id"]
    assert ws_a1 and ws_b1

    # Plaintext passwords are never stored in ugc_users.json.
    raw_store = (tmp_path / "resource" / "ugc_users.json").read_text(encoding="utf-8")
    assert "boss-a-pass" not in raw_store
    assert "owner-top-secret" not in raw_store
    assert "scrypt$" in raw_store

    # 2) boss_a manages own workspaces & own team members freely.
    boss_a = authenticate_user("boss_a", "boss-a-pass")
    boss_b = authenticate_user("boss_b", "boss-b-pass")
    assert boss_a and boss_a.role == "admin"
    assert boss_b and boss_b.role == "admin"

    ws_a2 = create_workspace(boss_a, "王总测款组")
    rename_workspace(boss_a, ws_a2.workspace_id, "王总欧洲组")
    assert {w.workspace_id for w in list_visible_workspaces(boss_a)} == {
        ws_a1,
        ws_a2.workspace_id,
    }
    assert {w.workspace_id for w in list_visible_workspaces(boss_b)} == {ws_b1}

    create_user(
        boss_a,
        username="alice",
        display_name="运营小爱",
        password="alice-pass-1",
        role="member",
        workspace_ids=[ws_a1, ws_a2.workspace_id],
    )
    create_user(
        boss_b,
        username="bob",
        display_name="运营小博",
        password="bob-pass-1",
        role="member",
        workspace_ids=[ws_b1],
    )
    assert [u["username"] for u in list_visible_users(boss_a)] == ["alice"]
    assert [u["username"] for u in list_visible_users(boss_b)] == ["bob"]

    # 3) Strict cross-admin & privilege escalation boundaries.
    with pytest.raises(PermissionError):
        create_user(
            boss_a,
            username="rogue_admin",
            display_name="非法管理员",
            password="pass-1234",
            role="admin",
        )
    with pytest.raises(PermissionError):
        rename_workspace(boss_a, ws_b1, "篡改")
    with pytest.raises(PermissionError):
        delete_workspace(boss_a, ws_b1)
    with pytest.raises(PermissionError):
        update_user(boss_a, "bob", password="hacked-pass")
    with pytest.raises(PermissionError):
        delete_user(boss_a, "bob")
    with pytest.raises(PermissionError):
        delete_user(boss_a, "boss_b")
    with pytest.raises(PermissionError):
        delete_user(boss_a, "stormg")

    # 4) Member cannot mutate any users or workspaces.
    alice = authenticate_user("alice", "alice-pass-1")
    assert alice is not None and alice.role == "member"
    assert list_visible_users(alice) == []
    with pytest.raises(PermissionError):
        create_workspace(alice, "越权工作组")
    with pytest.raises(PermissionError):
        delete_user(alice, "bob")

    # 5) Workspace-scoped product knowledge cards stay isolated between boss_a and boss_b.
    save_product_profile("GlobalApp", "共享产品", workspace_id="")
    save_product_profile("BossAApp", "王总专属", workspace_id=ws_a1)
    save_product_profile("BossBApp", "李总专属", workspace_id=ws_b1)
    assert {p.product_name for p in list_product_profiles(workspace_id=ws_a1)} == {
        "GlobalApp",
        "BossAApp",
    }
    assert {p.product_name for p in list_product_profiles(workspace_id=ws_b1)} == {
        "GlobalApp",
        "BossBApp",
    }

    # 6) boss_a updates/disables/deletes own member & deletes own workspace.
    update_user(boss_a, "alice", password="alice-pass-2", active=False)
    assert authenticate_user("alice", "alice-pass-2") is None
    update_user(boss_a, "alice", active=True)
    assert authenticate_user("alice", "alice-pass-2") is not None
    assert delete_user(boss_a, "alice") is True
    assert delete_workspace(boss_a, ws_a2.workspace_id) is True

    # 7) Owner sees and can remove everyone else (admins & members).
    assert {u["username"] for u in list_visible_users(owner)} == {
        "boss_a",
        "boss_b",
        "bob",
    }
    assert delete_user(owner, "boss_b") is True
    assert delete_user(owner, "bob") is True
    assert [u["username"] for u in list_visible_users(owner)] == ["boss_a"]


def test_prune_expired_tasks_preserves_recent_protected_and_non_tasks(tmp_path):
    old_id = "a" * 32
    keep_id = "b" * 32
    fresh_id = "c" * 32
    for name in (old_id, keep_id, fresh_id, "not-a-task-id"):
        d = tmp_path / name
        d.mkdir()
        (d / "variant_1.mp4").write_bytes(b"mp4")

    old_ts = time.time() - 72 * 3600
    os.utime(tmp_path / old_id, (old_ts, old_ts))
    os.utime(tmp_path / keep_id, (old_ts, old_ts))
    os.utime(tmp_path / "not-a-task-id", (old_ts, old_ts))

    removed = prune_expired_tasks(tmp_path, ttl_hours=48.0, keep_task_id=keep_id)
    assert removed == 1
    assert not (tmp_path / old_id).exists()
    assert (tmp_path / keep_id).exists()
    assert (tmp_path / fresh_id).exists()
    assert (tmp_path / "not-a-task-id").exists()


def test_render_slot_serializes_concurrent_workers(monkeypatch):
    monkeypatch.setenv("UGC_SERVER_MODE", "1")
    monkeypatch.setenv("UGC_MAX_CONCURRENT_JOBS", "1")
    active_now = 0
    max_seen = 0
    guard = threading.Lock()

    def worker(idx: int):
        nonlocal active_now, max_seen
        with render_slot(f"task-{idx}"):
            with guard:
                active_now += 1
                max_seen = max(max_seen, active_now)
            time.sleep(0.08)
            with guard:
                active_now -= 1

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert max_seen == 1
    snap = render_queue_snapshot()
    assert snap["active"] == 0 and snap["waiting"] == 0 and snap["limit"] == 1


def test_webui_three_tier_rbac_and_live_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_SERVER_MODE", "1")
    monkeypatch.delenv("MPT_DESKTOP", raising=False)
    monkeypatch.delenv("UGC_OWNER_PASSWORD", raising=False)
    monkeypatch.delenv("UGC_ADMIN_PASSWORD", raising=False)

    # 1) Fail closed when UGC_OWNER_PASSWORD is not configured.
    locked = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not locked.exception
    assert any("尚未配置" in e.value for e in locked.error)
    assert all(b.key != "generate" for b in locked.button)

    # 2) Owner logs in -> sees API key settings + full RBAC panel.
    monkeypatch.setenv("UGC_OWNER_USERNAME", "stormg")
    monkeypatch.setenv("UGC_OWNER_PASSWORD", "owner-pass")
    owner = authenticate_user("stormg", "owner-pass")
    assert owner is not None
    boss_info = create_user(
        owner,
        username="boss",
        display_name="老板",
        password="boss-pass",
        role="admin",
        auto_create_workspace_name="老板投放组",
    )
    boss = authenticate_user("boss", "boss-pass")
    assert boss is not None
    create_user(
        boss,
        username="alice",
        display_name="小爱",
        password="alice-pass",
        role="member",
        workspace_ids=[boss_info["created_workspace_id"]],
    )

    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert all(b.key != "generate" for b in page.button)
    # Login page stays minimal and never exposes owner / 3-tier hierarchy text.
    assert all("所有者" not in c.value and "三级权限" not in c.value for c in page.caption)
    assert "所有者" not in (page.text_input(key="server_login_username").proto.placeholder or "")
    assert "stormg" not in (page.text_input(key="server_login_username").proto.placeholder or "")

    # Owner login -> mode chooser -> Pro mode sees API key settings + full RBAC panel.
    page.text_input(key="server_login_username").set_value("stormg")
    page.text_input(key="server_login_password").set_value("owner-pass")
    page.button(key="server_login_submit").click().run()
    assert not page.exception and not page.error
    assert page.session_state["ugc_auth_user"].role == "owner"
    # Mode chooser hides sidebar completely until mode is picked.
    assert len(page.sidebar.selectbox) == 0
    page.button(key="choose_pro_mode").click().run()
    assert not page.exception and not page.error
    assert any(s.key == "service" for s in page.sidebar.selectbox)
    assert any(b.key == "rbac_create_user_btn" for b in page.sidebar.button)
    assert all(b.key != "ugc_tasks" for b in page.sidebar.button)

    # Boss (admin) login -> Pro mode can manage own team/workspaces, CANNOT see API keys!
    page.button(key="server_logout").click().run()
    page.text_input(key="server_login_username").set_value("boss")
    page.text_input(key="server_login_password").set_value("boss-pass")
    page.button(key="server_login_submit").click().run()
    page.button(key="choose_pro_mode").click().run()
    assert not page.exception and not page.error
    assert page.session_state["ugc_auth_user"].role == "admin"
    assert any(b.key == "rbac_create_user_btn" for b in page.sidebar.button)
    assert any(b.key == "rbac_create_ws_btn" for b in page.sidebar.button)
    assert all(s.key != "service" for s in page.sidebar.selectbox)
    assert all(b.key != "export_team_token" for b in page.sidebar.button)
    # Admin UI never hints that an owner role sits above admin.
    assert all("所有者" not in c.value for c in page.sidebar.caption)

    # Member (alice) login -> Beginner Mode hides sidebar completely; Pro mode still hides admin/API!
    page.button(key="server_logout").click().run()
    page.text_input(key="server_login_username").set_value("alice")
    page.text_input(key="server_login_password").set_value("alice-pass")
    page.button(key="server_login_submit").click().run()
    assert not page.exception and not page.error
    assert page.session_state["ugc_auth_user"].role == "member"
    page.button(key="choose_beginner_mode").click().run()
    assert not page.exception and not page.error
    assert any(b.key == "agent_send" for b in page.button)
    assert len(page.sidebar.selectbox) == 0
    assert len(page.sidebar.button) == 0

    # Switch to Pro Mode as member -> still NO API keys and NO RBAC panels.
    page.button(key="switch_to_pro").click().run()
    assert not page.exception and not page.error
    assert any(b.key == "generate" for b in page.button)
    assert all(s.key != "service" for s in page.sidebar.selectbox)
    assert all(b.key != "rbac_create_user_btn" for b in page.sidebar.button)

    # Live revocation: once boss deletes alice, alice is immediately kicked out on rerun.
    delete_user(boss, "alice")
    page.run()
    assert "ugc_auth_user" not in page.session_state
    assert all(b.key != "generate" for b in page.button)
