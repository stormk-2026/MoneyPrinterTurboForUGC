"""Exercise the local operator controls without a paid API or opening a GUI."""

import io
import json
from pathlib import Path

import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from app.models.ugc_schema import UGCTaskResult
from app.services.ugc.pipeline import UGCPipeline
from app.services.ugc.settings import load_settings
from webui import ugc_studio

PAGE = Path(ugc_studio.__file__)


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("MPT_DESKTOP", "1")
    monkeypatch.setenv("MPT_DESKTOP_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.chdir(tmp_path)
    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not page.exception
    assert any("mpt-desktop-ready" in item.body for item in page.get("html"))
    page.button(key="choose_pro_mode").click().run()
    assert not page.exception
    assert any("mpt-desktop-ready" in item.body for item in page.get("html"))
    return page


def find(widgets, label):
    return next(item for item in widgets if item.label == label)


def png():
    buffer = io.BytesIO()
    Image.new("RGB", (16, 32), "salmon").save(buffer, format="PNG")
    return buffer.getvalue()


def test_settings_credential_update_keep_and_clear(ui, monkeypatch):
    monkeypatch.setenv("UGC_TALKING_ACTOR_API_KEY", "env-override")
    ui.selectbox(key="service").set_value("talking_actor").run()
    key = find(ui.sidebar.text_input, "API Key")
    assert key.proto.type == 1 and key.value == ""
    assert any("UGC_TALKING_ACTOR_API_KEY" in item.value for item in ui.sidebar.text)
    assert all("env-override" not in item.value for item in ui.sidebar.text)
    find(ui.sidebar.selectbox, "网关协议").set_value("async_poll")
    find(ui.sidebar.text_input, "提交地址（Endpoint）").set_value(
        "https://example.test/submit"
    )
    find(ui.sidebar.text_input, "查询地址（异步轮询）").set_value(
        "https://example.test/status/{job_id}"
    )
    find(ui.sidebar.text_input, "模型名称").set_value("sample")
    find(ui.sidebar.number_input, "每次调用单价（USD）").set_value(0.4)
    for token in ("first-key", "another-key", ""):
        find(ui.sidebar.text_input, "API Key").set_value(token)
        ui.button(key="save_config").click().run()
        assert not ui.exception and not ui.error
        assert find(ui.sidebar.text_input, "API Key").value == ""
    saved = load_settings(use_env=False)
    assert saved.talking_actor.provider == "async_poll"
    assert (
        saved.talking_actor.api_key == "another-key"
        and saved.talking_actor.model == "sample"
    )
    assert saved.prices.talking_actor_per_call == 0.4
    find(ui.sidebar.checkbox, "清除本机已保存的密钥").check()
    ui.button(key="save_config").click().run()
    assert not ui.exception and not ui.error
    assert not load_settings(use_env=False).talking_actor.api_key
    assert load_settings().talking_actor.api_key == "env-override"


def test_actor_addition_and_temp_photo(ui, monkeypatch):
    ui.checkbox(key="talking").check().run()
    assert ui.selectbox(key="actor").options[0] == "自动轮换演员"
    ui.text_input(key="actor_name").set_value("Mia")
    ui.text_input(key="actor_voice").set_value("en-US-AriaNeural")
    ui.file_uploader(key="actor_media").upload("photo.png", png(), "image/png")
    ui.button(key="add_actor").click().run()
    assert not ui.exception and not ui.error
    assert ui.selectbox(key="actor").value.startswith("actor:")
    assert find(ui.sidebar.selectbox, "预览演员").options == ["Mia"]
    assert any(item.value == "en-US-AriaNeural" for item in ui.sidebar.text)
    ui.selectbox(key="actor").set_value("temp").run()
    ui.file_uploader(key="portrait").upload("selfie.png", png(), "image/png")
    ui.segmented_control(key="layout").set_value("pip_reaction")
    ui.text_input(key="product_name_input").set_value("CleanBoost")
    ui.text_input(key="pain_point_input").set_value("Out of space again?")
    ui.file_uploader(key="product_clips_upload").upload("demo.mp4", b"fake-mp4", "video/mp4")

    def run(self, request, *, task_id, on_progress):
        assert request.dry_run is False
        assert (
            request.hook_mode == "ai_talking_actor"
            and request.layout_mode == "pip_reaction"
        )
        assert not request.actor_id
        directory = self.task_directory(task_id)
        assert Path(request.actor_image_path).parent == directory / "tmp"
        assert Path(request.actor_image_path).read_bytes() == png()
        ledger = directory / "cost_report.json"
        ledger.write_text(
            json.dumps({"layout_mode": "pip_reaction", "talking_actor_fallback": True})
        )
        return UGCTaskResult(
            task_id=task_id, status="completed", cost_report_path=str(ledger)
        )

    monkeypatch.setattr(UGCPipeline, "run", run)
    ui.button(key="generate").click().run()
    assert not ui.exception and not ui.error
    assert any("未生成对口型" in item.value for item in ui.warning)


def test_reject_unsafe_upload_name(ui, tmp_path):
    ui.text_input(key="product_name_input").set_value("CleanBoost")
    ui.text_input(key="pain_point_input").set_value("Out of space again?")
    ui.file_uploader(key="product_clips_upload").upload("demo.mp4", b"fake-mp4", "video/mp4")
    ui.selectbox(key="actor").set_value("temp").run()
    ui.file_uploader(key="portrait").upload("../face.png", png(), "image/png")
    ui.button(key="generate").click().run()
    assert not ui.exception and ui.error
    assert list((tmp_path / "storage" / "ugc_tasks").iterdir()) == []


def test_directory_shortcuts_are_fixed_and_local(ui, monkeypatch, tmp_path):
    assert all(ui.button(key=key) for key in ("ugc_tasks", "ugc_actors", "ugc_hooks"))
    opened = []
    monkeypatch.setattr(
        ugc_studio.subprocess, "run", lambda cmd, **kw: opened.append(cmd[1])
    )
    monkeypatch.setattr(ugc_studio.os, "startfile", opened.append, raising=False)
    ugc_studio._open_directory("ugc_tasks")
    assert opened == [str(tmp_path / "storage" / "ugc_tasks")]
    with pytest.raises(ValueError):
        ugc_studio._open_directory("../private")
    monkeypatch.delenv("MPT_DESKTOP")
    monkeypatch.setattr(ugc_studio.st, "get_option", lambda _: "0.0.0.0")
    with pytest.raises(ValueError):
        ugc_studio._open_directory("ugc_tasks")
    assert len(opened) == 1


@pytest.mark.parametrize(
    "native_used,expect_warning",
    [
        (True, False),
        (False, True),
    ],
)
def test_webui_surfaces_native_audio_status(ui, monkeypatch, tmp_path, native_used, expect_warning):
    ui.text_input(key="product_name_input").set_value("TalkMaker")
    ui.text_input(key="pain_point_input").set_value("Forgot lore again.")
    ui.file_uploader(key="product_clips_upload").upload("demo.mp4", b"fake-mp4", "video/mp4")

    def run(self, request, *, task_id, on_progress):
        directory = self.task_directory(task_id)
        ledger = directory / "cost_report.json"
        ledger.write_text(
            json.dumps(
                {
                    "layout_mode": "hook_then_demo",
                    "talking_actor_fallback": False,
                    "native_audio_requested": True,
                    "native_audio_used": native_used,
                    "variants": [
                        {
                            "variant_index": 1,
                            "native_audio_requested": True,
                            "native_audio_used": native_used,
                        }
                    ],
                }
            )
        )
        return UGCTaskResult(
            task_id=task_id, status="completed", cost_report_path=str(ledger)
        )

    monkeypatch.setattr(UGCPipeline, "run", run)
    ui.button(key="generate").click().run()
    assert not ui.exception and not ui.error
    if expect_warning:
        assert any("不含音轨" in item.value for item in ui.warning)
    else:
        assert any("保留小云雀原生人声" in item.value for item in ui.info)


def test_webui_team_token_export_and_import(ui, tmp_path, monkeypatch):
    from app.services.ugc.settings import save_ugc_settings

    save_ugc_settings(
        {
            "llm": {"model": "team-llm", "api_key": "k-team-llm"},
            "tts": {"provider": "volcengine", "voice": "v-team", "api_key": "k-team-tts"},
            "talking_actor": {
                "provider": "xyq_cli",
                "model": "Seedance_2.5",
                "api_key": "k-team-xyq",
            },
        }
    )
    ui.button(key="export_team_token").click().run()
    assert not ui.exception and not ui.error
    token = ui.session_state["exported_team_token"]
    assert token.startswith("UGC-SETUP-v1.")

    # Switch to a fresh teammate home and paste the token in 1 click.
    teammate_home = tmp_path / "fresh_teammate"
    monkeypatch.setenv("MPT_HOME", str(teammate_home))
    ui.text_area(key="team_token_input").set_value(token)
    ui.button(key="import_team_token").click().run()
    assert not ui.exception and not ui.error
    saved = load_settings(use_env=False)
    assert saved.llm.model == "team-llm"
    assert saved.llm.api_key == "k-team-llm"
    assert saved.tts.provider == "volcengine"
    assert saved.talking_actor.model == "Seedance_2.5"
    assert any("已一键导入并保存" in item.value for item in ui.success)
    # Default export (checkbox unchecked) keeps teammate's talking/subtitle untouched.
    assert ui.checkbox(key="talking").value is False
    assert ui.selectbox(key="sub_preset").value == "default"

    # Now check optional studio UI defaults bundle and export again.
    ui.checkbox(key="export_include_studio_defaults").check().run()
    assert ui.checkbox(key="export_studio_talking").value is True
    assert ui.selectbox(key="export_studio_sub_preset").value == "auto_rotate"
    ui.selectbox(key="export_studio_language").set_value("es")
    ui.number_input(key="export_studio_batch").set_value(3)
    ui.button(key="export_team_token").click().run()
    token_with_ui = ui.session_state["exported_team_token"]

    teammate_home_2 = tmp_path / "fresh_teammate_2"
    monkeypatch.setenv("MPT_HOME", str(teammate_home_2))
    ui.text_area(key="team_token_input").set_value(token_with_ui)
    ui.button(key="import_team_token").click().run()
    assert not ui.exception and not ui.error
    assert ui.checkbox(key="talking").value is True
    assert ui.selectbox(key="sub_preset").value == "auto_rotate"
    assert ui.selectbox(key="language").value == "es"
    assert ui.slider(key="batch").value == 3
    saved2 = load_settings(use_env=False)
    assert saved2.studio.talking_actor_enabled is True
    assert saved2.studio.subtitle_preset == "auto_rotate"
    assert saved2.studio.language == "es"
    assert saved2.studio.batch_count == 3


def test_webui_delete_and_clear_actors(ui):
    ui.text_input(key="actor_name").set_value("Mia")
    ui.file_uploader(key="actor_media").upload("mia.png", png(), "image/png")
    ui.button(key="add_actor").click().run()
    assert not ui.exception and not ui.error
    assert find(ui.sidebar.selectbox, "预览演员").options == ["Mia"]

    ui.text_input(key="actor_name").set_value("Noah")
    ui.file_uploader(key="actor_media").upload("noah.png", png(), "image/png")
    ui.button(key="add_actor").click().run()
    assert not ui.exception and not ui.error
    assert len(find(ui.sidebar.selectbox, "预览演员").options) == 2

    ui.button(key="delete_actor").click().run()
    assert not ui.exception and not ui.error
    assert len(find(ui.sidebar.selectbox, "预览演员").options) == 1

    ui.button(key="delete_actor").click().run()
    assert not ui.exception and not ui.error
    assert any("演员库为空" in c.value for c in ui.sidebar.caption)


def test_webui_edit_actor_voice_and_gender(ui):
    from app.services.ugc.actors import list_actors

    ui.text_input(key="actor_name").set_value("Alex")
    ui.file_uploader(key="actor_media").upload("alex.png", png(), "image/png")
    ui.button(key="add_actor").click().run()
    assert not ui.exception and not ui.error

    actor = list_actors()[0]
    aid = actor.profile.actor_id
    assert actor.profile.default_voice is None

    ui.selectbox(key=f"edit_actor_gender_{aid}").set_value("male")
    ui.text_input(key=f"edit_actor_voice_{aid}").set_value("en_male_tim_uranus_bigtts")
    ui.button(key="save_actor_voice").click().run()
    assert not ui.exception and not ui.error

    updated = list_actors()[0]
    assert updated.profile.gender == "male"
    assert updated.profile.default_voice == "en_male_tim_uranus_bigtts"
    assert updated.portrait_image and updated.portrait_image.is_file()

    # Selecting a built-in Doubao 3.0 voice preset populates the input and saves cleanly.
    ui.selectbox(key=f"edit_actor_preset_{aid}").set_value(
        "multi_male_jamie_v3_uranus_bigtts"
    ).run()
    ui.button(key="save_actor_voice").click().run()
    assert not ui.exception and not ui.error
    assert list_actors()[0].profile.default_voice == "multi_male_jamie_v3_uranus_bigtts"
