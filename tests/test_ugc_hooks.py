import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.models.ugc_schema import DedupRecipe
from app.services.ugc.cost_tracker import Usage
from app.services.ugc.hook_provider import get_hook_provider
from app.services.ugc.media import ffmpeg, ffprobe
from app.services.ugc.settings import Settings


def recipe(direction="zoom_in", index=1):
    return DedupRecipe(
        variant_index=index,
        tts_rate_multiplier=1,
        hook_motion_direction=direction,
        crop_offset_pct=0.01,
        brightness_delta=0,
        contrast_delta=1,
        product_speed=1.15,
        unique_seed="hook",
    )


def check_frames(path):
    (stream,) = ffprobe("-show_streams", path)["streams"]
    assert (stream["width"], stream["height"], stream["codec_name"]) == (
        1080,
        1920,
        "h264",
    )
    assert stream["pix_fmt"] == "yuv420p"
    assert stream["avg_frame_rate"] == "30/1"
    assert stream["sample_aspect_ratio"] == "1:1"
    assert int(stream["nb_frames"]) == 9


@pytest.mark.parametrize(
    ("mode", "motion", "dry_run"),
    [
        ("ai_image_handheld", "zoom_in", False),
        ("local_clips", "zoom_out", False),
        ("external_i2v", "pan_left", False),
        ("external_i2v", "pan_right", True),
    ],
)
def test_fallback_motion_frames_and_offline_isolation(
    tmp_path, monkeypatch, caplog, mode, motion, dry_run
):
    monkeypatch.setattr("app.paths.resource_directory", lambda name: tmp_path / name)
    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: pytest.fail("Expected offline rendering")
    )
    settings = Settings()
    if dry_run:
        settings.image.api_key = settings.i2v.api_key = "fake"
        settings.i2v.endpoint = "https://example.invalid"
    usage = Usage()
    path = tmp_path / "Hook '1'.mp4"
    provider = get_hook_provider(mode, settings, usage)
    assert provider.render_hook("scene", 0.29, recipe(motion), path, dry_run) == path
    check_frames(path)
    assert usage.images == usage.i2v == 0
    if not dry_run:
        assert "demo illustration" in caplog.text
    if mode == "external_i2v" and not dry_run:
        assert "Missing I2V" in caplog.text
    with Image.open(path.with_suffix(".png")) as image:
        assert image.size == (1080, 1920)


def test_local_rotation_ignores_other_files(tmp_path, monkeypatch):
    for name in ("a.MOV", "b.mkv", "notes.txt", ".hidden.mp4"):
        (tmp_path / name).touch()
    monkeypatch.setattr("app.paths.resource_directory", lambda _: tmp_path)
    used = []

    def normalize(source, output, frames):
        assert frames == 9
        used.append(source.name)
        return output

    monkeypatch.setattr(
        "app.services.ugc.hook_provider.normalize_clip_to_portrait", normalize
    )
    provider = get_hook_provider("local_clips", Settings(), Usage())
    for i in range(1, 4):
        provider.render_hook("", 0.3, recipe(index=i), tmp_path / "out.mp4", False)
    assert used == ["a.MOV", "b.mkv", "a.MOV"]


def test_image_provider_accepts_inline_images_only(monkeypatch, tmp_path):
    stream = BytesIO()
    Image.new("RGB", (320, 480), "coral").save(stream, format="PNG")
    responses = iter(
        [
            {"b64_json": base64.b64encode(stream.getvalue()).decode()},
            {"url": "http://localhost/private"},
        ]
    )

    def post(url, headers, json, **kwargs):
        assert url == "https://example.invalid/v1/images/generations"
        assert headers["Authorization"] == "Bearer fake"
        assert "scene" in json["prompt"]
        assert not kwargs["follow_redirects"]
        return httpx.Response(
            200, json={"data": [next(responses)]}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    usage = Usage()
    config = Settings(
        image={"base_url": "https://example.invalid/v1/", "api_key": "fake"}
    )
    provider = get_hook_provider("ai_image_handheld", config, usage)
    check_frames(
        provider.render_hook("scene", 0.3, recipe(), tmp_path / "out.mp4", False)
    )
    assert usage.images == 1
    with pytest.raises(RuntimeError, match="b64_json"):
        provider.render_hook("scene", 0.3, recipe(), tmp_path / "out.mp4", False)


def test_i2v_response_normalized_and_looped(monkeypatch, tmp_path):
    path = tmp_path / "reply.mp4"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=240x320:r=25:d=0.12",
        "-c:v",
        "libx264",
        path,
    )

    def post(url, headers, json, **kwargs):
        assert json == {"prompt": "scene", "duration_sec": 0.3, "aspect_ratio": "9:16"}
        assert not kwargs["follow_redirects"]
        return httpx.Response(
            200, content=path.read_bytes(), request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", post)
    settings = Settings(i2v={"api_key": "fake", "endpoint": "https://example.invalid"})
    usage = Usage()
    provider = get_hook_provider("external_i2v", settings, usage)
    check_frames(
        provider.render_hook("scene", 0.3, recipe(), tmp_path / "out.mp4", False)
    )
    assert usage.i2v == 1 and not usage.images


def test_provider_error_hides_credentials(monkeypatch, tmp_path):
    def reject(url, **kwargs):
        return httpx.Response(
            401, text="invalid key secret", request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(httpx, "post", reject)
    settings = Settings(image={"api_key": "secret"})
    provider = get_hook_provider("ai_image_handheld", settings, Usage())
    with pytest.raises(RuntimeError, match="401") as err:
        provider.render_hook("", 0.3, recipe(), tmp_path / "out.mp4", False)
    assert "secret" not in str(err.value)
