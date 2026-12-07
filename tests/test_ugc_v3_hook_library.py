"""Tests for V3 IAA two-tier presets, emotion hook library, and hook archiving."""

import json
from pathlib import Path

import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc import pipeline, tts_align
from app.services.ugc.actors import save_custom_actor
from app.services.ugc.hook_library import (
    count_hook_clips,
    generate_reusable_emotion_hook,
    infer_emotion,
    list_hook_clips,
    save_hook_clip_from_path,
    save_uploaded_hook_clip,
)
from app.services.ugc.media import ffmpeg
from app.services.ugc.script_gen import generate_script
from app.services.ugc.settings import Settings
from webui import ugc_studio

PAGE = Path(ugc_studio.__file__)


def _make_clip(path: Path, color: str = "blue", duration: float = 0.4) -> Path:
    ffmpeg("-f", "lavfi", "-i", f"color={color}:s=90x160:r=30:d={duration}", path)
    return path


def _make_png(path: Path, color: str = "red") -> Path:
    Image.new("RGB", (90, 160), color).save(path, format="PNG")
    return path


def test_infer_emotion_buckets():
    assert infer_emotion("My phone storage is full again!", "keeps crashing") == "frustrated"
    assert infer_emotion("I wish I knew this secret hack sooner!", "free instant tool") == "surprised"
    assert infer_emotion("Checking my daily notes on the couch.", "simple routine") == "casual"


def test_emotion_hook_routing_and_security(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    red_clip = _make_clip(tmp_path / "red.mp4", "red")
    green_clip = _make_clip(tmp_path / "green.mp4", "green")

    with pytest.raises(ValueError):
        save_uploaded_hook_clip("../escape.mp4", red_clip.read_bytes(), "frustrated")

    saved_frustrated = save_uploaded_hook_clip(
        "angry.mp4", red_clip.read_bytes(), "frustrated", label="angry_car"
    )
    saved_surprised = save_uploaded_hook_clip(
        "wow.mp4", green_clip.read_bytes(), "surprised", label="wow_desk"
    )
    counts = count_hook_clips()
    assert counts["frustrated"] == 1
    assert counts["surprised"] == 1
    assert counts["casual"] == 0
    assert counts["total"] == 2

    assert list_hook_clips("frustrated") == [saved_frustrated]
    assert list_hook_clips("surprised") == [saved_surprised]
    # Casual bucket is empty -> gracefully falls back to available clips.
    assert set(list_hook_clips("casual")) == {saved_frustrated, saved_surprised}


def test_pipeline_preserves_clean_hook_and_archives_for_reuse(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    fake_cli = tmp_path / "pippit-tool-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    sample_clip = _make_clip(tmp_path / "sample.mp4", "blue", 0.3)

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
    req_seed = UGCTaskRequest(
        product_name="CleanBoost",
        pain_point="My phone storage is full again.",
        product_clips=[str(sample_clip)],
        dry_run=True,
    )
    script = generate_script(req_seed)
    monkeypatch.setattr(pipeline, "generate_script", lambda req, **kw: script)

    async def fake_voice(text, selected_voice, rate, path):
        seconds = 0.3 if text == script.hook_text else 0.5
        ffmpeg("-f", "lavfi", "-i", f"sine=duration={seconds}", path)
        return []

    monkeypatch.setattr(tts_align, "_edge", fake_voice)
    monkeypatch.setattr("app.services.ugc.talking_actor.XYQ_POLL_INTERVAL", 0)

    class DummyProc:
        def __init__(self, stdout):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_exec(cmd, env=None, timeout=None):
        if cmd[1] == "generate-video":
            return DummyProc(json.dumps({"thread_id": "t1", "run_id": "r1"}))
        dl = Path(cmd[cmd.index("--download-dir") + 1])
        out = dl / "out.mp4"
        out.write_bytes(sample_clip.read_bytes())
        return DummyProc(json.dumps({"completed": True, "videos": [{"output_path": str(out)}]}))

    monkeypatch.setattr("app.services.ugc.talking_actor._exec_subprocess", fake_exec)

    actor_img = _make_png(tmp_path / "face.png")
    actor = save_custom_actor("Mia", "face.png", actor_img.read_bytes(), actor_id="mia")
    req = UGCTaskRequest(
        product_name="CleanBoost",
        pain_point="My phone storage is full again.",
        hook_mode="ai_talking_actor",
        layout_mode="hook_then_demo",
        product_clips=[str(sample_clip)],
        actor_id=actor.profile.actor_id,
        bgm_enabled=False,
        subtitle_enabled=False,
    )
    result = pipeline.UGCPipeline().run(req)
    assert result.status == "completed", result.error
    clean_path = result.variants[0].clean_hook_path
    assert clean_path and Path(clean_path).is_file()

    archived = save_hook_clip_from_path(Path(clean_path), "frustrated", label="mia_hook")
    assert archived.is_file()
    assert list_hook_clips("frustrated") == [archived]

    # Also test direct silent reusable hook generator.
    gen_saved = generate_reusable_emotion_hook(actor.portrait_image, "surprised", config)
    assert gen_saved.is_file()
    assert list_hook_clips("surprised") == [gen_saved]


def test_webui_iaa_presets_and_advanced_service_toggle(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("MPT_DESKTOP", "1")
    monkeypatch.setenv("MPT_DESKTOP_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.chdir(tmp_path)

    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not page.exception
    page.button(key="choose_pro_mode").click().run()
    assert not page.exception

    # Default sidebar hides image and i2v behind advanced toggle.
    service_box = page.selectbox(key="service")
    assert len(service_box.options) == 3
    page.checkbox(key="show_advanced_services").check().run()
    assert len(page.selectbox(key="service").options) == 5

    # Fast test preset switches to local_clips + batch=3 + talking=False.
    page.button(key="preset_fast_test").click().run()
    assert not page.exception
    assert page.checkbox(key="talking").value is False
    assert page.selectbox(key="hook_select").value == "local_clips"
    assert page.slider(key="batch").value == 3

    # Hero lipsync preset switches to talking=True + batch=1 + hook_then_demo.
    page.button(key="preset_hero_lipsync").click().run()
    assert not page.exception
    assert page.checkbox(key="talking").value is True
    assert page.slider(key="batch").value == 1
