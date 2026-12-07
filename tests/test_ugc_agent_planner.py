"""Unit and WebUI tests for UGC Studio Agent Mode v0.1.0."""

import json
from pathlib import Path

from streamlit.testing.v1 import AppTest

from app.models.ugc_schema import UGCTaskRequest, UGCTaskResult
from app.services.ugc.agent_planner import (
    AgentPlan,
    delete_product_profile,
    list_product_profiles,
    plan_to_request_options,
    plan_ugc_from_chat,
    save_product_profile,
)
from app.services.ugc.pipeline import UGCPipeline
from app.services.ugc.script_gen import Completion
from webui import ugc_studio

PAGE = Path(ugc_studio.__file__)


class _FakeAdapter:
    def __init__(self, *responses: str):
        self._responses = list(responses)
        self.calls: list[list[dict[str, str]]] = []

    def complete(self, messages: list[dict[str, str]]) -> Completion:
        self.calls.append(messages)
        return Completion(self._responses.pop(0), 100, 80)


def test_product_profile_crud(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    assert list_product_profiles() == []

    saved = save_product_profile(
        "TalkMaker", "AI 角色聊天 App，长期不失忆，可发动态", default_language="en"
    )
    assert saved.product_name == "TalkMaker"
    assert len(list_product_profiles()) == 1

    # Case-insensitive update replaces rather than duplicates.
    save_product_profile("talkmaker", "新版介绍", default_language="es")
    profiles = list_product_profiles()
    assert len(profiles) == 1
    assert profiles[0].intro == "新版介绍"
    assert profiles[0].default_language == "es"

    assert delete_product_profile("TalkMaker") is True
    assert list_product_profiles() == []


def test_plan_ugc_from_chat_fast_test_actor_matching_and_options(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    actors = [
        {
            "actor_id": "a111",
            "display_name": "欧美染发女",
            "has_portrait": True,
            "has_video": False,
        },
        {
            "actor_id": "a222",
            "display_name": "亚裔男青年",
            "has_portrait": True,
            "has_video": False,
        },
    ]
    payload = json.dumps(
        {
            "reply_zh": "已按省钱测款模式为你规划 3 条美国 TikTok 去重素材，使用欧美染发女与自动轮换字幕。",
            "ready_to_generate": True,
            "product_name": "TalkMaker",
            "pain_point": "My AI chatbot forgot my whole OC lore again.",
            "pain_point_zh": "我的 AI 聊天角色又把我的原创设定全忘了。",
            "selling_points": [
                "Remembers your backstory across chats",
                "Characters post updates on their own feed",
                "Generate realistic fake text stories fast",
            ],
            "selling_points_zh": [
                "跨对话长期记住原创人设",
                "角色会在动态流自动更新",
                "快速生成逼真假聊天故事",
            ],
            "language": "en",
            "strategy": "fast_test",
            "hook_mode": "local_clips",
            "hook_emotion": "frustrated",
            "layout_mode": "hook_then_demo",
            "actor_id": "欧美染发女",
            "batch_count": 3,
            "subtitle_preset": "auto_rotate",
            "bgm_enabled": True,
            "subtitle_enabled": True,
        },
        ensure_ascii=False,
    )
    plan = plan_ugc_from_chat(
        "给 TalkMaker 做 3 条美国 TikTok 省钱测款，用欧美染发女",
        available_actors=actors,
        hook_counts={"frustrated": 1, "surprised": 0, "casual": 1, "general": 0, "total": 2},
        adapter=_FakeAdapter(payload),
    )
    assert plan.ready_to_generate is True
    assert plan.strategy == "fast_test"
    assert plan.hook_mode == "local_clips"
    assert plan.actor_id == "a111"
    assert plan.actor_display_name == "欧美染发女"
    assert plan.batch_count == 3
    assert plan.subtitle_preset == "auto_rotate"
    assert "0 生视频积分" in plan.cost_warning_zh

    opts = plan_to_request_options(plan)
    req = UGCTaskRequest(**opts, product_clips=["demo.mp4"])
    assert req.product_name == "TalkMaker"
    assert req.subtitle_style.preset == "auto_rotate"
    assert req.actor_id == "a111"
    assert req.batch_count == 3


def test_plan_ugc_from_chat_retries_banned_phrase_and_handles_hero_lipsync(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    bad = json.dumps(
        {
            "reply_zh": "规划完成",
            "ready_to_generate": True,
            "product_name": "TalkMaker",
            "pain_point": "Are you tired of chatbots forgetting your story?",
            "selling_points": ["Stay in character"],
            "language": "en",
            "strategy": "hero_lipsync",
            "batch_count": 1,
        }
    )
    good = json.dumps(
        {
            "reply_zh": "已切为 1 条爆款精修 4 秒真人开口版。",
            "ready_to_generate": True,
            "product_name": "TalkMaker",
            "pain_point": "My chatbot broke character right at the plot twist.",
            "pain_point_zh": "剧情刚到反转，我的聊天机器人直接 OOC 了。",
            "selling_points": ["Stays in character with full lore memory"],
            "selling_points_zh": ["完整记忆设定不 OOC"],
            "language": "en",
            "strategy": "hero_lipsync",
            "hook_mode": "ai_talking_actor",
            "batch_count": 1,
            "subtitle_preset": "neon_green",
        },
        ensure_ascii=False,
    )
    adapter = _FakeAdapter(bad, good)
    plan = plan_ugc_from_chat("做 1 条爆款精修 4 秒开口版", adapter=adapter)
    assert len(adapter.calls) == 2
    assert plan.strategy == "hero_lipsync"
    assert plan.hook_mode == "ai_talking_actor"
    assert plan.subtitle_preset == "neon_green"
    assert "消耗小云雀积分" in plan.cost_warning_zh


def test_plan_ugc_from_chat_asks_clarifying_question_when_missing_product(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    clarify = json.dumps(
        {
            "reply_zh": "请问你要推广哪款 App，以及它的 1–2 个核心卖点是什么？",
            "ready_to_generate": False,
        },
        ensure_ascii=False,
    )
    plan = plan_ugc_from_chat("帮我做个视频", adapter=_FakeAdapter(clarify))
    assert plan.ready_to_generate is False
    assert "App" in plan.reply_zh


def test_webui_agent_mode_plan_sync_save_and_generate(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("MPT_DESKTOP", "1")
    monkeypatch.setenv("MPT_DESKTOP_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.chdir(tmp_path)

    mocked_plan = AgentPlan(
        reply_zh="已按极速测款为你配好 3 条英语去重方案，请确认下方参数。",
        ready_to_generate=True,
        product_name="TalkMaker",
        pain_point="My AI chatbot forgot my lore again.",
        pain_point_zh="我的 AI 聊天角色又忘设定了。",
        selling_points=["Remembers OC backstory", "Instant fake text stories"],
        selling_points_zh=["记住角色设定", "一键假聊天故事"],
        language="en",
        strategy="fast_test",
        hook_mode="local_clips",
        hook_emotion="frustrated",
        layout_mode="hook_then_demo",
        batch_count=3,
        subtitle_preset="auto_rotate",
        cost_warning_zh="0 生视频积分（复用本地母片）。",
    )

    captured_requests: list[UGCTaskRequest] = []

    def fake_planner(msg, **kwargs):
        assert "TalkMaker" in msg
        return mocked_plan

    def fake_run(self, request, *, task_id, on_progress):
        captured_requests.append(request)
        return UGCTaskResult(task_id=task_id, status="completed")

    monkeypatch.setattr("app.services.ugc.agent_planner.plan_ugc_from_chat", fake_planner)
    monkeypatch.setattr(UGCPipeline, "run", fake_run)

    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not page.exception

    # 1) Send plain Chinese chat prompt -> confirmation card renders.
    page.text_area(key="agent_prompt_input").set_value(
        "给 TalkMaker 做 3 条美国 TikTok 省钱测款视频"
    )
    page.button(key="agent_send").click().run()
    assert not page.exception and not page.error
    assert page.session_state["agent_plan"].product_name == "TalkMaker"
    assert any("又忘设定了" in m.value for m in page.markdown)

    # 2) Clicking confirm without screen recording warns clearly.
    page.button(key="agent_confirm_generate").click().run()
    assert any("上传 1–3 个 MP4" in e.value for e in page.error)

    # 3) Save product card works.
    page.button(key="agent_save_product").click().run()
    assert not page.exception
    assert any(p.product_name == "TalkMaker" for p in list_product_profiles())

    # 4) Sync into Pro Form populates Tab 2 widgets cleanly.
    page.button(key="agent_apply_to_form").click().run()
    assert not page.exception and not page.error
    assert page.text_input(key="product_name_input").value == "TalkMaker"
    assert page.text_input(key="pain_point_input").value == "My AI chatbot forgot my lore again."
    assert page.slider(key="batch").value == 3
    assert page.selectbox(key="sub_preset").value == "auto_rotate"

    # 5) Upload recording and click confirm generate -> runs UGCPipeline with planned options.
    page.file_uploader(key="agent_clips_upload").upload("rec.mp4", b"fake-mp4", "video/mp4")
    page.button(key="agent_confirm_generate").click().run()
    assert not page.exception and not page.error
    assert len(captured_requests) == 1
    assert captured_requests[0].product_name == "TalkMaker"
    assert captured_requests[0].batch_count == 3
    assert captured_requests[0].subtitle_style.preset == "auto_rotate"
    assert captured_requests[0].hook_mode == "local_clips"
