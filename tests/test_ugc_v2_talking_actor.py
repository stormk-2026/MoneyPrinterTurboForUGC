"""Talking actor media and accounting tests. No network or paid services."""

import base64
import json
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc import pipeline, tts_align
from app.services.ugc.actors import list_actors, save_custom_actor, save_task_portrait
from app.services.ugc.cost_tracker import CostTracker, Usage
from app.services.ugc.dedup import generate_dedup_recipes
from app.services.ugc.hook_provider import get_hook_provider
from app.services.ugc.media import ffmpeg, ffprobe
from app.services.ugc.script_gen import generate_script
from app.services.ugc.settings import Prices, Settings
from app.services.ugc.tts_align import measure_audio_ms, synthesize_voice


def request(**options):
    return UGCTaskRequest(
        product_name="Leaf",
        pain_point="Which plant is this?",
        product_clips=["unused.mp4"],
        dry_run=True,
        **options,
    )


def test_segments_available_and_v1_defaults(tmp_path):
    req = request()
    assert req.layout_mode == "hook_then_demo"
    assert req.actor_image_path is req.actor_id is None
    track = synthesize_voice(
        generate_script(req), req, generate_dedup_recipes(1)[0], tmp_path
    )
    assert track.hook_audio == tmp_path / "hook.mp3"
    assert track.body_cta_audio == tmp_path / "body_cta.mp3"
    assert measure_audio_ms(track.hook_audio) == track.hook_duration_ms
    assert measure_audio_ms(track.body_cta_audio) == track.body_cta_duration_ms
    assert track.visual_switch_ms == track.hook_duration_ms + 120


@pytest.mark.parametrize("dry_run", [False, True])
def test_actor_charges_are_per_call(dry_run):
    tracker = CostTracker(2, Prices(talking_actor_per_call=0.27), dry_run)
    tracker.variants[1]["usage"].talking_actor = 1
    ledger = tracker.report()
    assert ledger["usage"]["talking_actor"] == 1
    assert ledger["variants"][1]["cost_usd_est"] == 0
    assert ledger["total_cost_usd_est"] == (0 if dry_run else 0.27)


def image_bytes(color):
    data = BytesIO()
    Image.new("RGB", (90, 160), color).save(data, "PNG")
    return data.getvalue()


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "sample.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=90x160:r=30:d=0.2", path)
    return path


def intercept_http(monkeypatch, handler):
    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)


def multipart_fields(message):
    content_type = message.headers["Content-Type"]
    assert content_type.startswith("multipart/form-data;")
    body = ("Content-Type: " + content_type + "\r\n\r\n").encode() + message.read()
    parsed = BytesParser(policy=policy.default).parsebytes(body)
    return {
        part.get_param("name", header="content-disposition"): part.get_payload(
            decode=True
        )
        for part in parsed.iter_parts()
    }


def test_actor_registration_is_private_and_rejects_traversal(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    portrait = image_bytes("red")
    for name in ("../other.png", r"..\other.png"):
        with pytest.raises(ValueError):
            save_custom_actor("Alex", name, portrait)
    actor = save_custom_actor("Alex", "selfie.png", portrait)
    assert actor.portrait_image.is_relative_to(tmp_path / "resource" / "ugc_actors")
    assert list_actors() == [actor]


@pytest.mark.parametrize(
    "protocol,layout",
    [
        ("gateway", "hook_then_demo"),
        ("async_poll", "hook_then_demo"),
        ("missing_key", "hook_then_demo"),
        ("gateway", "split_screen"),
        ("async_poll", "pip_reaction"),
    ],
)
def test_talking_task_uploads_measured_hook_and_reports_usage(
    monkeypatch, tmp_path, clip, protocol, layout, caplog
):
    """Short offline LLM/TTS doubles. Exercise real multipart, FFmpeg and ledger."""
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    missing = protocol == "missing_key"
    config = Settings(
        talking_actor={
            "provider": "gateway" if missing else protocol,
            "api_key": "" if missing else "test-only-secret",
            "endpoint": "https://actors.example/jobs",
            "status_endpoint": "https://actors.example/jobs/{job_id}",
            "model": "model-local",
        },
        prices={"talking_actor_per_call": 0.27},
    )
    monkeypatch.setattr(pipeline, "load_settings", lambda: config)
    script = generate_script(request())
    monkeypatch.setattr(pipeline, "generate_script", lambda req, **kwargs: script)
    names = []
    takes = {}

    async def voice(text, selected_voice, rate, path):
        names.append(selected_voice)
        seconds = 0.28 if text == script.hook_text else 0.6
        ffmpeg("-f", "lavfi", "-i", f"sine=duration={seconds}", path)
        takes[path.name] = path.read_bytes()
        return []

    monkeypatch.setattr(tts_align, "_edge", voice)
    task = pipeline.UGCPipeline()
    folder = task.create_task()
    override = protocol == "gateway"
    actor = save_custom_actor(
        "Alex",
        "portrait.png" if override else "reaction.mp4",
        image_bytes("red") if override else clip.read_bytes(),
        actor_id="alex",
        default_voice="en-US-AvaNeural",
    )
    # Use distinguishable images to verify the one-off portrait takes priority.
    portrait = (
        save_task_portrait(folder / "tmp", "one-off.png", image_bytes("green"))
        if override
        else None
    )
    req = UGCTaskRequest(
        product_name="Leaf",
        pain_point="Which plant is this?",
        hook_mode="ai_talking_actor",
        layout_mode=layout,
        product_clips=[str(clip)],
        actor_id=actor.profile.actor_id,
        actor_image_path=str(portrait) if portrait else None,
        voice_name="en-US-AndrewNeural" if override else None,
        bgm_enabled=False,
        subtitle_enabled=False,
    )
    calls = []

    def handler(message):
        calls.append((message.method, str(message.url)))
        assert not missing
        assert message.headers["Authorization"] == "Bearer test-only-secret"
        if message.method == "POST":
            fields = multipart_fields(message)
            assert fields["model"] == b"model-local"
            assert fields["prompt"].decode() == script.hook_visual_prompt
            if layout == "hook_then_demo":
                assert float(fields["duration_sec"]) == pytest.approx(0.28, abs=0.001)
                assert fields["audio"] == takes["hook.mp3"]
            else:
                assert float(fields["duration_sec"]) == pytest.approx(1.0, abs=0.001)
                assert (
                    fields["audio"]
                    == (folder / "tmp" / "1" / "full_voice.mp3").read_bytes()
                )
            if override:
                assert fields["image"] == portrait.read_bytes()
                assert "video" not in fields
                return httpx.Response(200, content=clip.read_bytes())
            assert fields["video"] == clip.read_bytes()
            assert "image" not in fields
            return httpx.Response(202, json={"job_id": "a-007"})
        if len(calls) == 2:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "video_base64": base64.b64encode(clip.read_bytes()).decode(),
            },
        )

    def mock_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("app.services.ugc.talking_actor.AsyncClient", mock_client)
    monkeypatch.setattr("app.services.ugc.talking_actor.POLL_INTERVAL", 0)
    result = task.run(req, task_id=folder.name)
    assert result.status == "completed", result.error
    assert names == [req.voice_name or actor.profile.default_voice] * 2
    assert result.variants[0].total_duration_sec == pytest.approx(1.0)
    raw = Path(result.cost_report_path).read_text(encoding="utf-8")
    assert "test-only-secret" not in raw + caplog.text
    report = json.loads(raw)
    bill = report["variants"][0]
    assert bill["actor_id"] == "alex"
    assert report["talking_actor_fallback"] is bill["talking_actor_fallback"] is missing
    assert (
        bill["usage"]["talking_actor"]
        == report["usage"]["talking_actor"]
        == int(not missing)
    )
    assert (
        result.total_cost_usd_est
        == bill["stage_cost_usd_est"]["hook"]
        == (0 if missing else 0.27)
    )
    if missing:
        assert "lip-sync" in caplog.text.lower() and calls == []
        first = tmp_path / "first.png"
        ffmpeg("-i", result.variants[0].video_path, "-frames:v", "1", first)
        with Image.open(first) as frame:
            red, green, blue = frame.getpixel((540, 960))
            assert blue > 230 and red + green < 40  # blue reference video
    else:
        expected = [("POST", "https://actors.example/jobs")]
        if protocol == "async_poll":
            expected.extend([("GET", "https://actors.example/jobs/a-007")] * 2)
        assert calls == expected


@pytest.mark.parametrize("mode", ["original", "audio", "audio_image"])
def test_i2v_enrichment_is_optional(monkeypatch, clip, tmp_path, mode):
    settings = Settings(
        i2v={
            "endpoint": "https://video.example/generate",
            "api_key": "fake",
            "send_audio": mode == "audio",
        }
    )
    voice = tmp_path / "hook.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=duration=0.18", voice)
    portrait = save_task_portrait(tmp_path, "upload.png", image_bytes("red"))

    def handler(message):
        payload = json.loads(message.read())
        if mode != "original":
            assert base64.b64decode(payload.pop("audio_base64")) == voice.read_bytes()
        if mode == "audio_image":
            assert (
                base64.b64decode(payload.pop("image_base64")) == portrait.read_bytes()
            )
        assert payload == {
            "prompt": "scene",
            "duration_sec": 0.30,
            "aspect_ratio": "9:16",
        }
        return httpx.Response(200, content=clip.read_bytes())

    intercept_http(monkeypatch, handler)
    usage = Usage()
    provider = get_hook_provider(
        "external_i2v",
        settings,
        usage,
        audio=voice,
        portrait=portrait if mode == "audio_image" else None,
    )
    out = provider.render_hook(
        "scene", 0.30, generate_dedup_recipes(1)[0], tmp_path / "out.mp4", False
    )
    assert ffprobe("-show_streams", out)["streams"][0]["nb_frames"] == "9"
    assert usage.i2v == 1 and usage.talking_actor == 0


@pytest.mark.parametrize(
    "actor_kind,extract_frame,resolution",
    [
        ("image", True, "480p"),
        ("video", True, "480p"),
        ("video", False, "720p"),
    ],
)
def test_xyq_cli_talking_actor_pipeline(
    monkeypatch, tmp_path, clip, actor_kind, extract_frame, resolution, caplog
):
    """Exercise xyq_cli end-to-end with mocked pippit-tool-cli subprocesses."""
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    fake_cli = tmp_path / "pippit-tool-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    config = Settings(
        talking_actor={
            "provider": "xyq_cli",
            "endpoint": str(fake_cli),
            "api_key": "xyq-secret-token",
            "model": "Seedance_2.0_mini_lite",
            "resolution": resolution,
            "extract_frame_for_video": extract_frame,
            "timeout_sec": 60,
        },
        prices={"talking_actor_per_call": 0.12},
    )
    monkeypatch.setattr(pipeline, "load_settings", lambda: config)
    script = generate_script(request())
    monkeypatch.setattr(pipeline, "generate_script", lambda req, **kwargs: script)

    async def voice(text, selected_voice, rate, path):
        seconds = 0.28 if text == script.hook_text else 0.6
        ffmpeg("-f", "lavfi", "-i", f"sine=duration={seconds}", path)
        return []

    monkeypatch.setattr(tts_align, "_edge", voice)
    monkeypatch.setattr("app.services.ugc.talking_actor.XYQ_POLL_INTERVAL", 0)

    invocations = []
    polls = 0

    class DummyProc:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, env=None, capture_output=True, text=True, timeout=None, check=False):
        nonlocal polls
        invocations.append((cmd, env))
        assert cmd[0] == str(fake_cli.resolve())
        assert env["XYQ_ACCESS_KEY"] == "xyq-secret-token"
        assert "xyq-secret-token" not in " ".join(cmd)
        subcmd = cmd[1]
        if subcmd == "generate-video":
            assert "--ratio" in cmd and cmd[cmd.index("--ratio") + 1] == "9:16"
            assert "--resolution" in cmd and cmd[cmd.index("--resolution") + 1] == resolution
            assert "--duration" in cmd and cmd[cmd.index("--duration") + 1] == "4"
            assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "Seedance_2.0_mini_lite"
            assert "--audio" in cmd
            prompt_val = cmd[cmd.index("--prompt") + 1]
            assert script.hook_text in prompt_val
            expected_flag = "--video" if (actor_kind == "video" and not extract_frame) else "--image"
            assert expected_flag in cmd
            return DummyProc(
                0,
                json.dumps(
                    {
                        "thread_id": "thr_001",
                        "run_id": "run_001",
                        "web_thread_link": "https://xyq.jianying.com/thread/thr_001",
                    }
                ),
            )
        if subcmd == "query-result":
            polls += 1
            download_dir = Path(cmd[cmd.index("--download-dir") + 1])
            if polls == 1:
                return DummyProc(0, json.dumps({"completed": False}))
            out_video = download_dir / "xyq_result.mp4"
            out_video.write_bytes(clip.read_bytes())
            return DummyProc(
                0,
                json.dumps(
                    {
                        "completed": True,
                        "videos": [{"output_path": str(out_video)}],
                    }
                ),
            )
        raise AssertionError(f"Unexpected subcommand: {subcmd}")

    monkeypatch.setattr("app.services.ugc.talking_actor._exec_subprocess", fake_run)

    actor = save_custom_actor(
        "Emily",
        "emily.png" if actor_kind == "image" else "emily.mp4",
        image_bytes("green") if actor_kind == "image" else clip.read_bytes(),
        actor_id="emily",
    )
    req = UGCTaskRequest(
        product_name="Leaf",
        pain_point="Which plant is this?",
        hook_mode="ai_talking_actor",
        layout_mode="hook_then_demo",
        product_clips=[str(clip)],
        actor_id=actor.profile.actor_id,
        bgm_enabled=False,
        subtitle_enabled=False,
    )
    task = pipeline.UGCPipeline()
    result = task.run(req)
    assert result.status == "completed", result.error
    assert len(invocations) == 3  # 1 generate-video + 2 query-result
    raw = Path(result.cost_report_path).read_text(encoding="utf-8")
    assert "xyq-secret-token" not in raw + caplog.text
    report = json.loads(raw)
    assert report["talking_actor_fallback"] is False
    assert report["native_audio_requested"] is True
    assert report["native_audio_used"] is False
    assert report["variants"][0]["native_audio_requested"] is True
    assert report["variants"][0]["native_audio_used"] is False
    assert result.variants[0].native_audio_requested is True
    assert result.variants[0].native_audio_used is False
    assert report["usage"]["talking_actor"] == 1
    assert result.total_cost_usd_est == pytest.approx(0.12)


def test_xyq_cli_keep_native_audio_rebuilds_voice_and_timing(monkeypatch, tmp_path, clip):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    fake_cli = tmp_path / "pippit-tool-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    # Create a mocked Seedance video containing its own 1.2s native audio stream.
    native_clip = tmp_path / "native_seedance.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=green:s=90x160:r=30:d=1.2",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=520:sample_rate=44100:duration=1.2",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        native_clip,
    )

    config = Settings(
        talking_actor={
            "provider": "xyq_cli",
            "endpoint": str(fake_cli),
            "api_key": "xyq-secret-native",
            "model": "Seedance_2.0_mini",
            "resolution": "480p",
            "keep_native_audio": True,
            "timeout_sec": 60,
        }
    )
    monkeypatch.setattr(pipeline, "load_settings", lambda: config)
    script = generate_script(request())
    monkeypatch.setattr(pipeline, "generate_script", lambda req, **kwargs: script)

    async def voice(text, selected_voice, rate, path):
        seconds = 0.4 if text == script.hook_text else 0.8
        ffmpeg("-f", "lavfi", "-i", f"sine=duration={seconds}", path)
        return []

    monkeypatch.setattr(tts_align, "_edge", voice)
    monkeypatch.setattr("app.services.ugc.talking_actor.XYQ_POLL_INTERVAL", 0)

    class DummyProc:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, env=None, timeout=None):
        if cmd[1] == "generate-video":
            # Scheme 1: still pass TTS hook.mp3 as timbre reference while keeping native audio.
            assert "--audio" in cmd
            prompt_val = cmd[cmd.index("--prompt") + 1]
            assert "voice timbre" in prompt_val
            assert script.hook_text in prompt_val
            return DummyProc(0, json.dumps({"thread_id": "t1", "run_id": "r1"}))
        download_dir = Path(cmd[cmd.index("--download-dir") + 1])
        out_video = download_dir / "native.mp4"
        out_video.write_bytes(native_clip.read_bytes())
        return DummyProc(
            0,
            json.dumps({"completed": True, "videos": [{"output_path": str(out_video)}]}),
        )

    monkeypatch.setattr("app.services.ugc.talking_actor._exec_subprocess", fake_run)
    actor = save_custom_actor("Nina", "nina.png", image_bytes("red"), actor_id="nina")
    req = UGCTaskRequest(
        product_name="Leaf",
        pain_point="Which plant is this?",
        hook_mode="ai_talking_actor",
        layout_mode="hook_then_demo",
        product_clips=[str(clip)],
        actor_id=actor.profile.actor_id,
        bgm_enabled=False,
        subtitle_enabled=True,
    )
    result = pipeline.UGCPipeline().run(req)
    assert result.status == "completed", result.error
    # Hook duration updated from 0.4s TTS to ~1.2s Seedance native audio.
    assert result.variants[0].hook_duration_sec == pytest.approx(1.2, abs=0.1)
    assert result.variants[0].total_duration_sec == pytest.approx(2.12, abs=0.15)
    assert result.variants[0].native_audio_requested is True
    assert result.variants[0].native_audio_used is True
    report = json.loads(Path(result.cost_report_path).read_text(encoding="utf-8"))
    assert report["native_audio_requested"] is True
    assert report["native_audio_used"] is True
    assert report["variants"][0]["native_audio_requested"] is True
    assert report["variants"][0]["native_audio_used"] is True


def test_xyq_cli_falls_back_when_missing_cli_or_credentials(monkeypatch, tmp_path, clip):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.delenv("XYQ_ACCESS_KEY", raising=False)
    monkeypatch.setattr("app.services.ugc.talking_actor.find_xyq_cli", lambda _="": None)

    settings = Settings(talking_actor={"provider": "xyq_cli", "api_key": "k"})
    voice = tmp_path / "hook.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=duration=0.2", voice)
    portrait = save_task_portrait(tmp_path, "upload.png", image_bytes("red"))
    usage = Usage()
    provider = get_hook_provider(
        "ai_talking_actor", settings, usage, audio=voice, portrait=portrait
    )
    out = provider.render_hook(
        "scene", 0.2, generate_dedup_recipes(1)[0], tmp_path / "out.mp4", False
    )
    assert out.is_file()
    assert provider.talking_actor_fallback is True
    assert usage.talking_actor == 0


def test_xyq_cli_redacts_secret_on_error(monkeypatch, tmp_path, clip):
    fake_cli = tmp_path / "pippit-tool-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    voice = tmp_path / "hook.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=duration=0.2", voice)
    portrait = save_task_portrait(tmp_path, "upload.png", image_bytes("red"))

    class DummyProc:
        returncode = 1
        stdout = json.dumps({"error_message": "invalid key xyq-super-secret"})
        stderr = ""

    monkeypatch.setattr(
        "app.services.ugc.talking_actor._exec_subprocess", lambda *a, **kw: DummyProc()
    )
    settings = Settings(
        talking_actor={
            "provider": "xyq_cli",
            "endpoint": str(fake_cli),
            "api_key": "xyq-super-secret",
        }
    )
    provider = get_hook_provider(
        "ai_talking_actor", settings, Usage(), audio=voice, portrait=portrait
    )
    with pytest.raises(RuntimeError) as excinfo:
        provider.render_hook(
            "scene", 0.2, generate_dedup_recipes(1)[0], tmp_path / "out.mp4", False
        )
    assert "xyq-super-secret" not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)
