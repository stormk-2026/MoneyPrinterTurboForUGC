"""Exercise authenticated Studio paths with two workspaces and offline providers."""

import base64
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from app.models.ugc_schema import UGCTaskResult, UGCVariantResult
from app.services.ugc import agent_planner, rbac
from app.services.ugc.actors import save_custom_actor
from app.services.ugc.dedup import generate_dedup_recipes
from app.services.ugc.pipeline import UGCPipeline
from webui import ugc_studio


@pytest.fixture
def teams(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_SERVER_MODE", "1")
    monkeypatch.setenv("UGC_OWNER_USERNAME", "owner")
    monkeypatch.setenv("UGC_OWNER_PASSWORD", "test-password")
    monkeypatch.delenv("MPT_DESKTOP", raising=False)
    owner = rbac.authenticate_user("owner", "test-password")
    assert owner
    first = rbac.create_user(
        owner,
        username="manager",
        display_name="Manager",
        password="test-password",
        role="admin",
        auto_create_workspace_name="First",
    )["created_workspace_id"]
    manager = rbac.authenticate_user("manager", "test-password")
    second = rbac.create_workspace(manager, "Second").workspace_id
    other = rbac.create_workspace(owner, "Other business").workspace_id
    rbac.create_user(
        manager,
        username="operator",
        display_name="Operator",
        password="test-password",
        role="member",
        workspace_ids=[first, second],
    )
    for name, group in [
        ("Global", ""),
        ("First", first),
        ("Second", second),
        ("Other", other),
    ]:
        agent_planner.save_product_profile(name, name, workspace_id=group)
    portrait = BytesIO()
    Image.new("RGB", (16, 24), "blue").save(portrait, "PNG")
    save_custom_actor(
        "Shared Actor", "photo.png", portrait.getvalue(), actor_id="shared"
    )
    return first, second, other, portrait.getvalue()


def open_mode(account, mode):
    principal = rbac.authenticate_user(account, "test-password")
    assert principal
    page = AppTest.from_file(Path(ugc_studio.__file__), default_timeout=30)
    page.session_state["ugc_auth_user"] = principal
    page.session_state["ui_mode"] = mode
    page.run()
    assert not page.exception and not page.error
    return page


@pytest.mark.parametrize("account", ["operator", "manager", "owner"])
def test_shared_roster_and_management(teams, account):
    page = open_mode(account, "pro")
    assert "shared" in page.session_state["actors"]
    assert any(
        "Shared Actor" in option for option in page.selectbox(key="actor").options
    )
    buttons = {item.key for item in page.sidebar.button}
    assert ("rbac_create_user_btn" in buttons) == (account != "operator")
    for key in (
        "add_actor",
        "save_actor_voice",
        "delete_actor",
        "generate_reusable_hook",
    ):
        assert (key in buttons) == (account == "owner")
    assert any(item.key == "service" for item in page.sidebar.selectbox) == (
        account == "owner"
    )
    page.button(key="server_logout").click().run()
    for key in ("ugc_auth_user", "actors", "ugc_result_owner", "ugc_scope"):
        assert key not in page.session_state


def test_planner_only_receives_current_cards_and_drafts(teams, monkeypatch):
    first, second, other, _ = teams
    calls = []

    def plan(message, **kwargs):
        calls.append(kwargs)
        return agent_planner.AgentPlan(
            reply_zh="本组方案", product_name="Private draft"
        )

    monkeypatch.setattr(agent_planner, "plan_ugc_from_chat", plan)
    page = open_mode("operator", "beginner")

    def send():
        page.text_area(key="agent_prompt_input").set_value("Plan an ad")
        page.button(key="agent_send").click().run()
        assert not page.exception and not page.error
        return {p.product_name for p in calls[-1]["saved_products"]}

    assert page.session_state["ugc_active_workspace"] == first
    assert send() == {"Global", "First"}
    assert "shared" in {actor["actor_id"] for actor in calls[-1]["available_actors"]}
    assert len(page.session_state["agent_chat"]) == 2
    page.selectbox(key="ugc_workspace_choice").set_value(second).run()
    assert "agent_plan" not in page.session_state
    assert send() == {"Global", "Second"}
    assert calls[-1]["history"] == [] and calls[-1]["current_plan"] is None
    page.session_state["ugc_active_workspace"] = other
    page.run()
    assert page.session_state["ugc_active_workspace"] == first
    assert "agent_plan" not in page.session_state
    assert send() == {"Global", "First"}

    rbac.update_user(
        rbac.authenticate_user("owner", "test-password"), "operator", workspace_ids=[]
    )
    page.run()
    assert "agent_plan" not in page.session_state
    assert send() == {"Global"}


def test_temporary_portrait_and_results_stay_with_requester(
    teams, tmp_path, monkeypatch
):
    first, second, _, portrait = teams
    media = b"private-variant-content"
    foreign = tmp_path / "another-task.mp4"
    foreign.write_bytes(b"other-variant-content")

    def render(self, request, *, task_id, on_progress):
        folder = self.task_directory(task_id)
        assert Path(request.actor_image_path).parent == folder / "tmp"
        assert Path(request.actor_image_path).read_bytes() == portrait
        assert request.actor_id is None
        (folder / "variant_1.mp4").write_bytes(media)
        (folder / "cost_report.json").write_text(
            '{"total_cost_usd_est": 0, "result": {"video_path":"/private/internal"}}'
        )
        return UGCTaskResult(
            task_id=task_id,
            status="completed",
            cost_report_path=str(foreign),
            variants=[
                UGCVariantResult(
                    variant_index=1,
                    video_path=str(foreign),
                    file_md5="0" * 32,
                    total_duration_sec=6.0,
                    hook_duration_sec=3.0,
                    body_cta_duration_sec=3.0,
                    dedup_recipe=generate_dedup_recipes(1)[0],
                    cost_usd_est=0.0,
                    stage_timings_sec={},
                )
            ],
        )

    monkeypatch.setattr(UGCPipeline, "run", render)
    page = open_mode("operator", "pro")
    page.selectbox(key="actor").set_value("temp").run()
    page.file_uploader(key="portrait").upload("selfie.png", portrait, "image/png")
    page.file_uploader(key="product_clips_upload").upload(
        "recording.mp4", b"mock MP4", "video/mp4"
    )
    page.text_input(key="product_name_input").set_value("Private draft")
    page.text_input(key="pain_point_input").set_value("Private pain point")
    page.button(key="generate").click().run()
    assert not page.exception and not page.error
    result, _ = page.session_state["ugc_last"]
    assert page.session_state["ugc_result_owner"] == (
        ("operator", "member", first),
        result.task_id,
    )
    assert not page.get("video") and not page.get("download_button")
    assert page.json and "internal" not in page.json[-1].value
    button_key = f"private_video_{result.task_id}_1"
    page.button(key=button_key).click().run()
    frames = [item.proto.srcdoc for item in page.get("iframe")]
    assert any(base64.b64encode(media).decode() in frame for frame in frames)
    assert all(
        base64.b64encode(foreign.read_bytes()).decode() not in frame for frame in frames
    )
    page.selectbox(key="ugc_workspace_choice").set_value(second).run()
    assert "ugc_last" not in page.session_state and not page.get("iframe")

    other_page = open_mode("manager", "pro")
    other_page.session_state["ugc_last"] = (result, False)
    other_page.run()
    assert all(item.key != button_key for item in other_page.button)
    assert not other_page.get("iframe") and not other_page.json


def test_permission_checked_at_job_boundaries(teams, monkeypatch):
    member = rbac.authenticate_user("operator", "test-password")
    owner = rbac.authenticate_user("owner", "test-password")
    assert member and owner
    monkeypatch.setattr(ugc_studio.st, "session_state", {"ugc_auth_user": member})
    ugc_studio._sync_server_scope(member)
    with pytest.raises(ValueError, match="上传照片"):
        ugc_studio._run({"actor_image_path": "/some/previous/task/photo.png"}, [])

    def render(self, request, *, task_id, on_progress):
        rbac.update_user(owner, "operator", active=False)
        return UGCTaskResult(task_id=task_id, status="completed")

    monkeypatch.setattr(UGCPipeline, "run", render)
    with pytest.raises(PermissionError):
        ugc_studio._run(
            {"product_name": "App", "pain_point": "Problem"}, [BytesIO(b"recording")]
        )
    assert "ugc_result_owner" not in ugc_studio.st.session_state
    monkeypatch.setattr(
        UGCPipeline, "create_task", lambda self: pytest.fail("unexpected new job")
    )
    with pytest.raises(PermissionError):
        ugc_studio._run({}, [])
