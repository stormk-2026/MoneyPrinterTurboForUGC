from pathlib import Path

from streamlit.testing.v1 import AppTest

from app.models.ugc_schema import UGCScript, UGCTaskResult
from app.services.ugc.media import ffmpeg
from app.services.ugc.pipeline import UGCPipeline

PAGE = Path(__file__).resolve().parents[1] / "webui" / "ugc_studio.py"


def _open_pro_studio(timeout: int = 30) -> AppTest:
    studio = AppTest.from_file(PAGE, default_timeout=timeout).run()
    assert not studio.exception
    studio.button(key="choose_pro_mode").click().run()
    assert not studio.exception
    return studio


def test_studio_modes_and_required_inputs():
    studio = _open_pro_studio(30)
    assert studio.title[0].value == "UGC Studio"
    assert all(t.label != "离线演示" for t in studio.toggle)
    assert all(b.key != "demo" for b in studio.button)
    assert len(studio.selectbox(key="language").options) == 6
    assert len(studio.selectbox(key="hook_select").options) == 3
    assert studio.file_uploader(key="product_clips_upload").accept_multiple_files
    studio.button(key="generate").click().run()
    assert "产品名称" in studio.error[0].value
    studio.text_input(key="product_name_input").set_value("Sample")
    studio.text_input(key="pain_point_input").set_value("Too slow")
    studio.button(key="generate").click().run()
    assert "1–3" in studio.error[0].value
    studio.file_uploader(key="product_clips_upload").set_value(
        [("clip.mp4", b"", "video/mp4")] * 4
    )
    studio.button(key="generate").click().run()
    assert "1–3" in studio.error[0].value
    assert not studio.exception


def test_uploaded_video_and_results_survive_reruns(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.storage_root", lambda: tmp_path)
    orig_run = UGCPipeline.run

    def offline_run(self, request, **kwargs):
        assert request.dry_run is False
        return orig_run(self, request.model_copy(update={"dry_run": True}), **kwargs)

    monkeypatch.setattr(UGCPipeline, "run", offline_run)
    mp4 = tmp_path / "source.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:size=144x256:r=30:d=0.2",
        "-c:v",
        "libx264",
        mp4,
    )
    studio = _open_pro_studio(180)
    studio.text_input(key="product_name_input").set_value("Example")
    studio.text_input(key="pain_point_input").set_value("Lost time again?")
    studio.toggle[0].set_value(False)
    studio.file_uploader(key="product_clips_upload").upload(
        "../../bad name.mp4", mp4.read_bytes(), "video/mp4"
    )
    studio.button(key="generate").click().run()
    assert not studio.exception and not studio.error
    result, dry = studio.session_state["ugc_last"]
    assert dry is False and result.status == "completed"
    assert "Example" in result.script.body_text
    assert not (tmp_path / "ugc_tasks" / "bad name.mp4").exists()
    assert not (tmp_path / "ugc_tasks" / result.task_id / "tmp").exists()
    studio.slider[0].set_value(2).run()
    assert not studio.exception and len(studio.get("video")) == 1
    assert len(studio.get("download_button")) == 1
    assert studio.session_state["ugc_last"][0].task_id == result.task_id
    assert any(result.variants[0].file_md5[:8] in row.value for row in studio.caption)
    assert len(studio.json) == 1


def test_polish_and_translate_brief_and_script_in_webui(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.storage_root", lambda: tmp_path)

    def fake_polish(name, intro, language):
        assert name == "TalkMaker"
        assert "角色扮演" in intro
        assert language == "en"
        return {
            "pain_point": "My AI chatbot forgot my lore again.",
            "selling_points": [
                "Build custom OCs with memory",
                "Generate fake text stories fast",
            ],
            "pain_point_zh": "我的 AI 聊天角色又忘设定了。",
            "selling_points_zh": ["创建带记忆的原创角色", "快速生成假聊天故事"],
            "recommended_emotion": "frustrated",
        }

    def fake_translate(fields):
        if "hook_text" in fields:
            return {
                "hook_text": "我的聊天机器人又忘设定了。",
                "body_text": "所以我试了 TalkMaker，角色一直不 OOC。",
                "cta_text": "马上去试试 TalkMaker 吧。",
            }
        return {
            "pain_point": "自定义翻译后的中文痛点",
            "selling_points": "中文卖点一\n中文卖点二",
        }

    def fake_run(self, request, *, task_id, on_progress):
        assert request.dry_run is False
        assert request.product_name == "TalkMaker"
        assert request.pain_point == "My AI chatbot forgot my lore again."
        on_progress("script", 0, 0.0)
        return UGCTaskResult(
            task_id=task_id,
            status="completed",
            script=UGCScript(
                hook_text="My chatbot forgot my lore again.",
                body_text="So I tried TalkMaker and she stayed in character.",
                cta_text="Try TalkMaker right now.",
                hook_visual_prompt="Vertical selfie of frustrated user holding smartphone indoors.",
            ),
        )

    monkeypatch.setattr("app.services.ugc.script_gen.polish_product_brief", fake_polish)
    monkeypatch.setattr("app.services.ugc.script_gen.translate_to_chinese", fake_translate)
    monkeypatch.setattr(UGCPipeline, "run", fake_run)

    studio = _open_pro_studio(30)
    studio.text_input(key="product_name_input").set_value("TalkMaker")
    studio.text_area(key="product_intro_input").set_value("免费 AI 角色扮演聊天 App，不失忆")
    studio.button(key="polish_brief").click().run()
    assert not studio.exception and not studio.error
    assert studio.text_input(key="pain_point_input").value == "My AI chatbot forgot my lore again."
    assert "Build custom OCs with memory" in studio.text_area(key="selling_points_input").value
    assert any("又忘设定了" in m.value for m in studio.markdown)

    studio.button(key="translate_brief").click().run()
    assert not studio.exception and not studio.error
    assert any("自定义翻译后的中文痛点" in m.value for m in studio.markdown)

    studio.file_uploader(key="product_clips_upload").upload(
        "demo.mp4", b"fake-mp4", "video/mp4"
    )
    studio.button(key="generate").click().run()
    assert not studio.exception and not studio.error
    task_id = studio.session_state["ugc_last"][0].task_id
    studio.button(key=f"translate_script_{task_id}").click().run()
    assert not studio.exception and not studio.error
    assert any("马上去试试 TalkMaker 吧" in t.value for t in studio.text)


def test_subtitle_customization_and_auto_rotate_in_webui(tmp_path, monkeypatch):
    monkeypatch.setattr("app.paths.storage_root", lambda: tmp_path)
    captured = []

    def fake_run(self, request, *, task_id, on_progress):
        captured.append(request.subtitle_style)
        return UGCTaskResult(task_id=task_id, status="completed")

    monkeypatch.setattr(UGCPipeline, "run", fake_run)

    studio = _open_pro_studio(30)
    assert studio.selectbox(key="sub_preset").value == "default"

    # Picking white_box preset syncs background box and colors; tweaking size/position works.
    studio.selectbox(key="sub_preset").set_value("white_box").run()
    assert studio.checkbox(key="sub_bg_enabled").value is True
    assert studio.color_picker(key="sub_text_color").value.upper() == "#111111"
    studio.slider(key="sub_font_size").set_value(68)
    studio.selectbox(key="sub_position").set_value("center")
    studio.checkbox(key="sub_uppercase").check()
    studio.text_input(key="product_name_input").set_value("TalkMaker")
    studio.text_input(key="pain_point_input").set_value("Forgot lore again.")
    studio.file_uploader(key="product_clips_upload").upload(
        "demo.mp4", b"fake-mp4", "video/mp4"
    )
    studio.button(key="generate").click().run()
    assert not studio.exception and not studio.error
    assert captured[-1].preset == "white_box"
    assert captured[-1].font_size == 68
    assert captured[-1].position == "center"
    assert captured[-1].uppercase is True
    assert captured[-1].background_enabled is True

    # Fast test preset automatically turns on batch subtitle rotation.
    studio.button(key="preset_fast_test").click().run()
    assert studio.selectbox(key="sub_preset").value == "auto_rotate"
    studio.button(key="generate").click().run()
    assert not studio.exception and not studio.error
    assert captured[-1].preset == "auto_rotate"
