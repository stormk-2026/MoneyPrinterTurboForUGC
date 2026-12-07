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
    assert "Seedance 2.0" in plan.cost_warning_zh


def test_plan_ugc_simple_mode_forces_seedance_resolution_and_auto_rotate(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    raw = json.dumps(
        {
            "reply_zh": "已为你整理好 TalkMaker 的口播痛点与卖点。",
            "ready_to_generate": True,
            "product_name": "TalkMaker",
            "pain_point": "My AI chatbot forgot our whole story again.",
            "pain_point_zh": "我的 AI 聊天角色又把我们的故事忘光了。",
            "selling_points": ["Remembers your OC lore", "Characters post live updates"],
            "selling_points_zh": ["长期记住原创设定", "角色会发动态"],
            "language": "en",
            "strategy": "fast_test",
            "hook_mode": "local_clips",
            "batch_count": 5,
            "subtitle_preset": "default",
        },
        ensure_ascii=False,
    )
    plan = plan_ugc_from_chat(
        "一款叫 TalkMaker 的 AI 聊天 App，不失忆，能发动态",
        adapter=_FakeAdapter(raw),
        simple_mode=True,
        preferred_resolution="720p",
        preferred_duration_sec=6,
        preferred_batch_count=2,
    )
    assert plan.hook_mode == "ai_talking_actor"
    assert plan.layout_mode == "hook_then_demo"
    assert plan.subtitle_preset == "auto_rotate"
    assert plan.talking_actor_resolution == "720p"
    assert plan.talking_actor_duration_sec == 6
    assert plan.batch_count == 2
    assert plan.actor_id is None
    opts = plan_to_request_options(plan)
    req = UGCTaskRequest(**opts, product_clips=["demo.mp4"])
    assert req.talking_actor_resolution == "720p"
    assert req.talking_actor_duration_sec == 6
    assert req.hook_mode == "ai_talking_actor"
    assert req.subtitle_style.preset == "auto_rotate"
    assert req.batch_count == 2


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
        reply_zh="已为你整理好 TalkMaker 的英语口播文案，核对后直接点确认生成。",
        ready_to_generate=True,
        product_name="TalkMaker",
        pain_point="My AI chatbot forgot my lore again.",
        pain_point_zh="我的 AI 聊天角色又忘设定了。",
        selling_points=["Remembers OC backstory", "Instant fake text stories"],
        selling_points_zh=["记住角色设定", "一键假聊天故事"],
        language="en",
        strategy="hero_lipsync",
        hook_mode="ai_talking_actor",
        hook_emotion="auto",
        layout_mode="hook_then_demo",
        talking_actor_resolution="720p",
        batch_count=2,
        subtitle_preset="auto_rotate",
        cost_warning_zh="将使用已接入的小云雀 Seedance 2.0（720p）生成 2 条。",
    )

    captured_requests: list[UGCTaskRequest] = []

    def fake_planner(msg, **kwargs):
        assert "TalkMaker" in msg
        assert kwargs.get("simple_mode") is True
        assert kwargs.get("preferred_resolution") == "720p"
        assert kwargs.get("preferred_duration_sec") == 6
        assert kwargs.get("preferred_batch_count") == 2
        return mocked_plan

    def fake_run(self, request, *, task_id, on_progress):
        captured_requests.append(request)
        return UGCTaskResult(task_id=task_id, status="completed")

    monkeypatch.setattr("app.services.ugc.agent_planner.plan_ugc_from_chat", fake_planner)
    monkeypatch.setattr(UGCPipeline, "run", fake_run)

    # 0) Landing screen asks Beginner vs Pro Mode and hides sidebar.
    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not page.exception
    assert any(b.key == "choose_beginner_mode" for b in page.button)
    assert any(b.key == "choose_pro_mode" for b in page.button)
    assert len(page.sidebar.selectbox) == 0

    # Enter Beginner Mode -> sidebar stays completely hidden, zero starter clutter.
    page.button(key="choose_beginner_mode").click().run()
    assert not page.exception
    assert len(page.sidebar.selectbox) == 0
    assert len(page.sidebar.button) == 0
    assert all(
        b.key not in {"starter_fast", "starter_hero", "starter_es"} for b in page.button
    )
    assert all(s.key != "agent_product_select" for s in page.selectbox)

    # 1) Pick 720p, 6s hook & 2 videos + enter plain App intro -> confirmation card renders.
    page.segmented_control(key="beginner_resolution").set_value("720p")
    page.segmented_control(key="beginner_hook_duration").set_value(6)
    page.segmented_control(key="beginner_batch").set_value(2)
    page.text_area(key="agent_prompt_input").set_value(
        "一款叫 TalkMaker 的免费 AI 角色聊天 App，不失忆还能发动态"
    )
    page.button(key="agent_send").click().run()
    assert not page.exception and not page.error
    assert page.session_state["agent_plan"].product_name == "TalkMaker"
    assert any("又忘设定了" in m.value for m in page.markdown)

    # 2) Clicking confirm without screen recording warns clearly.
    page.button(key="agent_confirm_generate").click().run()
    assert any("上传 1–3 个 MP4" in e.value for e in page.error)

    # 3) Upload recording and click confirm generate -> runs UGCPipeline with 720p + auto_rotate.
    page.file_uploader(key="agent_clips_upload").upload("rec.mp4", b"fake-mp4", "video/mp4")
    page.button(key="agent_confirm_generate").click().run()
    assert not page.exception and not page.error
    assert len(captured_requests) == 1
    assert captured_requests[0].product_name == "TalkMaker"
    assert captured_requests[0].batch_count == 2
    assert captured_requests[0].talking_actor_resolution == "720p"
    assert captured_requests[0].talking_actor_duration_sec == 6
    assert captured_requests[0].subtitle_style.preset == "auto_rotate"
    assert captured_requests[0].hook_mode == "ai_talking_actor"

    # 4) Clicking "转到专业模式微调" switches to Pro Mode and populates form cleanly.
    page.button(key="agent_apply_to_form").click().run()
    assert not page.exception and not page.error
    assert page.session_state["ui_mode"] == "pro"
    assert page.text_input(key="product_name_input").value == "TalkMaker"
    assert page.text_input(key="pain_point_input").value == "My AI chatbot forgot my lore again."
    assert page.number_input(key="talking_duration").value == 6
    assert page.number_input(key="body_duration").value == 12
    assert "经典 6+12" in page.segmented_control(key="layout").options
    page.number_input(key="body_duration").set_value(18).run()
    assert "经典 6+18" in page.segmented_control(key="layout").options
    assert page.slider(key="batch").value == 2
    assert page.selectbox(key="sub_preset").value == "auto_rotate"


def test_pipeline_resolution_override_and_actor_voice_binding(tmp_path, monkeypatch):
    from PIL import Image

    from app.services.ugc import pipeline, tts_align
    from app.services.ugc.actors import save_custom_actor, update_actor_profile
    from app.services.ugc.media import ffmpeg
    from app.services.ugc.script_gen import generate_script
    from app.services.ugc.settings import Settings

    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    fake_cli = tmp_path / "pippit-tool-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    clip = tmp_path / "sample.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=90x160:r=30:d=0.3", clip)
    img_path = tmp_path / "face.png"
    Image.new("RGB", (90, 160), "teal").save(img_path, format="PNG")
    actor = save_custom_actor("Leo", "face.png", img_path.read_bytes(), actor_id="leo")
    updated = update_actor_profile(
        actor.profile.actor_id, default_voice="en-US-AndrewMultilingualNeural", gender="male"
    )
    assert updated.profile.default_voice == "en-US-AndrewMultilingualNeural"
    assert updated.profile.gender == "male"

    config = Settings(
        talking_actor={
            "provider": "xyq_cli",
            "endpoint": str(fake_cli),
            "api_key": "xyq-key",
            "model": "Seedance_2.0_mini",
            "resolution": "480p",
        }
    )
    monkeypatch.setattr(pipeline, "load_settings", lambda: config)
    seed_req = UGCTaskRequest(
        product_name="TalkMaker",
        pain_point="Forgot my lore again.",
        hook_mode="ai_talking_actor",
        layout_mode="hook_then_demo",
        talking_actor_duration_sec=6,
        body_duration_sec=18,
        product_clips=[str(clip)],
        dry_run=True,
    )
    script = generate_script(seed_req)
    assert len(script.hook_text.split()) >= 12
    assert len(script.body_text.split()) >= 28
    monkeypatch.setattr(pipeline, "generate_script", lambda req, **kw: script)

    seen_voices: list[str] = []

    async def fake_edge(text, selected_voice, rate, path):
        seen_voices.append(selected_voice)
        seconds = 0.3 if text == script.hook_text else 0.5
        ffmpeg("-f", "lavfi", "-i", f"sine=duration={seconds}", path)
        return []

    monkeypatch.setattr(tts_align, "_edge", fake_edge)
    monkeypatch.setattr("app.services.ugc.talking_actor.XYQ_POLL_INTERVAL", 0)

    seen_resolutions: list[str] = []
    seen_durations: list[str] = []

    class DummyProc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_exec(cmd, env=None, timeout=None):
        if cmd[1] == "generate-video":
            seen_resolutions.append(cmd[cmd.index("--resolution") + 1])
            seen_durations.append(cmd[cmd.index("--duration") + 1])
            return DummyProc(json.dumps({"thread_id": "t1", "run_id": "r1"}))
        dl = Path(cmd[cmd.index("--download-dir") + 1])
        out = dl / "out.mp4"
        out.write_bytes(clip.read_bytes())
        return DummyProc(json.dumps({"completed": True, "videos": [{"output_path": str(out)}]}))

    monkeypatch.setattr("app.services.ugc.talking_actor._exec_subprocess", fake_exec)

    req = UGCTaskRequest(
        product_name="TalkMaker",
        pain_point="Forgot my lore again.",
        hook_mode="ai_talking_actor",
        layout_mode="hook_then_demo",
        talking_actor_resolution="720p",
        talking_actor_duration_sec=6,
        product_clips=[str(clip)],
        bgm_enabled=False,
        subtitle_enabled=False,
    )
    res = pipeline.UGCPipeline().run(req)
    assert res.status == "completed", res.error
    assert seen_resolutions == ["720p"]
    assert seen_durations == ["6"]
    assert seen_voices and all(v == "en-US-AndrewMultilingualNeural" for v in seen_voices)
    report = json.loads(Path(res.cost_report_path).read_text(encoding="utf-8"))
    assert report["variants"][0]["actor_name"] == "Leo"
    assert report["variants"][0]["voice_name"] == "en-US-AndrewMultilingualNeural"
    assert report["variants"][0]["talking_actor_resolution"] == "720p"
    assert report["variants"][0]["talking_actor_duration_sec"] == 6
