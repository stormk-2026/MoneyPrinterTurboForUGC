"""Desktop startup, wheel assets and rendering outside a source checkout."""

import hashlib
import shutil
import tomllib
from fractions import Fraction
from pathlib import Path

import pytest

from app import paths
from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc.demo import recording
from app.services.ugc.media import ffprobe
from app.services.ugc.pipeline import UGCPipeline
from app.services.ugc.settings import (
    TEAM_TOKEN_PREFIX,
    env_overrides,
    export_team_setup_token,
    format_team_setup_txt,
    import_team_setup_token,
    load_settings,
    save_ugc_settings,
)
from app.services.ugc.talking_actor import find_xyq_cli
from desktop.backend import resolve_desktop_entry

LIBRARIES = ("ugc_hooks", "ugc_actors")


def test_desktop_entry(monkeypatch):
    webui = paths.SOURCE_ROOT / "webui"
    monkeypatch.delenv("MPT_DESKTOP_UI", raising=False)
    assert resolve_desktop_entry() == webui / "ugc_studio.py"
    monkeypatch.setenv("MPT_DESKTOP_UI", "classic")
    assert resolve_desktop_entry() == webui / "Main.py"
    assert resolve_desktop_entry({}) == webui / "ugc_studio.py"
    assert (
        resolve_desktop_entry({"MPT_DESKTOP_UI": "../other.py"})
        == webui / "ugc_studio.py"
    )


@pytest.fixture
def installation(tmp_path, monkeypatch):
    """Seed a temporary site-packages from the actual build whitelist."""
    repo = paths.SOURCE_ROOT
    project = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    build = project["tool"]["hatch"]["build"]["targets"]
    wheel, sdist = build["wheel"]["force-include"], build["sdist"]["include"]
    site = tmp_path / "site-packages"
    files = ["config.example.toml", "resource/fonts/BeVietnamPro-Bold.ttf"]
    for name in LIBRARIES:
        prefix = f"resource/{name}"
        guide = f"{prefix}/README.txt"
        assert [f for f in wheel if f.startswith(prefix)] == [guide]
        assert [f for f in sdist if f.startswith("/" + prefix)] == ["/" + guide]
        files.append(guide)
    for file in files:
        target = site / wheel[file]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / file, target)
    home = tmp_path / "Application Support"
    cwd = tmp_path / "unrelated directory"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(paths, "SOURCE_ROOT", site)
    monkeypatch.setattr(paths, "BUNDLED_ROOT", site / "app" / "_assets")
    monkeypatch.setenv("MPT_DESKTOP", "1")
    monkeypatch.setenv("MPT_HOME", str(home))
    monkeypatch.setenv("MPT_DESKTOP_STORAGE_DIR", str(tmp_path / "Documents"))
    for key in env_overrides():
        monkeypatch.delenv(key)
    assert not paths.is_source_checkout()
    yield home
    assert not list(cwd.iterdir())


def test_installed_settings_and_libraries(installation, monkeypatch):
    assert resolve_desktop_entry({}) == paths.SOURCE_ROOT / "webui" / "ugc_studio.py"
    template = paths.config_template().read_bytes()
    location = save_ugc_settings({"llm": {"model": "desktop-model"}})
    assert location == installation / "config.toml"
    original = tomllib.loads(template.decode("utf-8"))
    edited = tomllib.loads(location.read_text(encoding="utf-8"))
    assert edited.pop("ugc")["llm"]["model"] == "desktop-model"
    original.pop("ugc")
    assert original == edited
    assert paths.config_template().read_bytes() == template
    monkeypatch.setenv("UGC_LLM_MODEL", "env-model")
    assert load_settings().llm.model == "env-model"
    assert load_settings(use_env=False).llm.model == "desktop-model"
    for name in LIBRARIES:
        directory = paths.resource_directory(name)
        assert directory == installation / "resource" / name
        guide = directory / "README.txt"
        assert (
            guide.read_bytes()
            == (paths.BUNDLED_ROOT / "resource" / name / guide.name).read_bytes()
        )
        guide.write_text("my notes", encoding="utf-8")
        assert (paths.resource_directory(name) / guide.name).read_text(
            encoding="utf-8"
        ) == "my notes"


def test_installed_offline_render(installation, tmp_path):
    console_key = "offline-test-value"
    save_ugc_settings({"llm": {"api_key": console_key}})
    pipeline = UGCPipeline()
    job = pipeline.create_task()
    clip = recording(job / "tmp" / "phone.mp4", portrait=True)
    request = UGCTaskRequest(
        product_name="CleanBoost",
        pain_point="My storage is full",
        product_clips=[str(clip)],
        dry_run=True,
        bgm_enabled=False,
    )
    result = pipeline.run(request, task_id=job.name)
    assert result.status == "completed", result.error
    assert job == tmp_path / "Documents" / "ugc_tasks" / result.task_id
    assert not (job / "tmp").exists()
    assert (installation / "resource/fonts/BeVietnamPro-Bold.ttf").is_file()
    ledger = Path(result.cost_report_path).read_text(encoding="utf-8")
    assert result.total_cost_usd_est == 0 and console_key not in ledger
    (variant,) = result.variants
    output = Path(variant.video_path)
    assert output.parent == job
    with output.open("rb") as f:
        assert hashlib.file_digest(f, "md5").hexdigest() == variant.file_md5
    streams = ffprobe("-show_streams", output)["streams"]
    (video,) = [s for s in streams if s["codec_type"] == "video"]
    (audio,) = [s for s in streams if s["codec_type"] == "audio"]
    assert (video["width"], video["height"], video["codec_name"], video["pix_fmt"]) == (
        1080,
        1920,
        "h264",
        "yuv420p",
    )
    assert Fraction(video["avg_frame_rate"]) == 30
    assert (audio["codec_name"], audio["sample_rate"], audio["channels"]) == (
        "aac",
        "44100",
        2,
    )
    assert abs(float(video["duration"]) - float(audio["duration"])) < 0.35


def test_bundled_preset_actors_and_hooks_seed_without_overwriting(installation):
    preset_actor = paths.BUNDLED_ROOT / "resource/ugc_presets/actors/emily"
    preset_actor.mkdir(parents=True)
    (preset_actor / "actor.json").write_text('{"actor_id":"emily","display_name":"Emily"}', encoding="utf-8")
    (preset_actor / "portrait.png").write_bytes(b"png-bytes")

    preset_hook = paths.BUNDLED_ROOT / "resource/ugc_presets/hooks/frustrated"
    preset_hook.mkdir(parents=True)
    (preset_hook / "hook_01.mp4").write_bytes(b"mp4-bytes")

    actors_dir = paths.resource_directory("ugc_actors")
    hooks_dir = paths.resource_directory("ugc_hooks")
    assert (actors_dir / "emily" / "portrait.png").read_bytes() == b"png-bytes"
    assert (hooks_dir / "frustrated" / "hook_01.mp4").read_bytes() == b"mp4-bytes"

    # Existing teammate edits are never overwritten on subsequent launches.
    (actors_dir / "emily" / "portrait.png").write_bytes(b"custom-user-edit")
    paths.resource_directory("ugc_actors")
    assert (actors_dir / "emily" / "portrait.png").read_bytes() == b"custom-user-edit"


def test_preset_seeding_ignores_links_into_or_out_of_the_actor_library(installation):
    presets = paths.BUNDLED_ROOT / "resource/ugc_presets/actors"
    actors = paths.resource_directory("ugc_actors")
    outside = installation / "private"
    outside.mkdir()
    secret = outside / "private.png"
    secret.write_bytes(b"private bytes")
    (presets / "one").mkdir(parents=True)
    (presets / "one/portrait.png").symlink_to(secret)
    (presets / "two").mkdir()
    (presets / "two/actor.json").write_text("{}", encoding="utf-8")
    (actors / "two").symlink_to(outside, target_is_directory=True)

    paths.resource_directory("ugc_actors")
    assert not (actors / "one/portrait.png").exists()
    assert not (outside / "actor.json").exists()


def test_find_xyq_cli_prefers_bundled_tools_directory(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    bundled = tools / "pippit-tool-cli"
    bundled.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bundled.chmod(0o755)
    monkeypatch.setenv("UGC_BUNDLED_TOOLS_DIR", str(tools))
    monkeypatch.delenv("UGC_XYQ_CLI_PATH", raising=False)
    assert find_xyq_cli() == str(bundled.resolve())


def test_team_setup_token_roundtrip_and_redaction(tmp_path, monkeypatch):
    src_home = tmp_path / "admin"
    dst_home = tmp_path / "teammate"
    monkeypatch.setenv("MPT_HOME", str(src_home))
    save_ugc_settings(
        {
            "llm": {
                "base_url": "https://api.example.test/v1",
                "model": "gpt-test",
                "api_key": "llm-secret-123",
            },
            "tts": {
                "provider": "volcengine",
                "model": "doubao-seed-tts-3.0",
                "voice": "demo_voice",
                "api_key": "tts-secret-456",
            },
            "talking_actor": {
                "provider": "xyq_cli",
                "endpoint": "/opt/homebrew/bin/pippit-tool-cli",
                "model": "Seedance_2.5",
                "resolution": "480p",
                "keep_native_audio": True,
                "api_key": "xyq-secret-789",
            },
        }
    )
    token = export_team_setup_token()
    assert token.startswith(TEAM_TOKEN_PREFIX)
    txt = format_team_setup_txt(token)

    monkeypatch.setenv("MPT_HOME", str(dst_home))
    result = import_team_setup_token(txt)
    assert "llm-secret-123" not in str(result)
    assert "tts-secret-456" not in str(result)
    assert "xyq-secret-789" not in str(result)

    imported = load_settings(use_env=False)
    assert imported.llm.api_key == "llm-secret-123"
    assert imported.llm.model == "gpt-test"
    assert imported.tts.provider == "volcengine"
    assert imported.tts.api_key == "tts-secret-456"
    assert imported.talking_actor.provider == "xyq_cli"
    assert imported.talking_actor.model == "Seedance_2.5"
    assert imported.talking_actor.api_key == "xyq-secret-789"
    # Machine-local CLI path is stripped on export so teammate auto-detects bundled CLI.
    assert imported.talking_actor.endpoint == ""

    with pytest.raises(ValueError, match="无效"):
        import_team_setup_token("UGC-SETUP-v1.not-valid-base64!!!")
