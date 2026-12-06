"""Single-use portrait tokens and private actor metadata on the production app."""

import time
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import asgi
from app.config import config
from app.controllers.v1 import ugc
from app.services.ugc.actors import save_custom_actor
from app.services.ugc.media import ffmpeg
from app.services.ugc.pipeline import UGCPipeline

URL = "/api/v1/ugc"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setitem(config.app, "api_key", "")
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setattr(ugc, "_pipeline", UGCPipeline(tmp_path / "ugc_tasks"))
    return TestClient(asgi.app)


def image(color):
    data = BytesIO()
    Image.new("RGB", (90, 160), color).save(data, "PNG")
    return data.getvalue()


@pytest.fixture
def files(tmp_path):
    clip = tmp_path / "sample.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=90x160:r=30:d=0.2", clip)
    return {
        "files": ("clip.mp4", clip.read_bytes()),
        "actor_image": ("one off.png", image("red")),
    }


def submit(client, tokens, **kwargs):
    return client.post(
        URL + "/tasks",
        json={
            "product_name": "Leaf",
            "pain_point": "Which plant is this?",
            "hook_mode": "ai_talking_actor",
            "dry_run": True,
            "subtitle_enabled": False,
            "bgm_enabled": False,
            **tokens,
            **kwargs,
        },
    )


def test_actor_metadata_protected_and_private(client, monkeypatch, tmp_path):
    monkeypatch.setitem(config.app, "api_key", "test-only")
    save_custom_actor(
        "Alex", "portrait.png", image("green"), actor_id="alex", style_note="private"
    )
    assert client.get(URL + "/actors").status_code == 401
    result = client.get(URL + "/actors", headers={"x-api-key": "test-only"})
    assert result.status_code == 200
    assert result.json() == [
        {
            "actor_id": "alex",
            "display_name": "Alex",
            "language_tags": ["en"],
            "default_voice": None,
            "has_portrait": True,
            "has_reference_video": False,
        }
    ]
    assert str(tmp_path) not in result.text


def test_api_one_off_portrait_overrides_actor_and_stays_private(
    client, files, tmp_path
):
    save_custom_actor("Alex", "head.png", image("green"), actor_id="alex")
    uploaded = client.post(URL + "/uploads", files=files)
    assert uploaded.status_code == 201, uploaded.text
    tokens = uploaded.json()
    task_id = tokens["product_clips"][0].split("/")[0]
    assert tokens["actor_image_path"] == f"{task_id}/portrait.png"
    sent = submit(client, tokens, actor_id="alex", layout_mode="pip_reaction")
    assert sent.status_code == 202 and sent.json()["task_id"] == task_id
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        state = client.get(f"{URL}/tasks/{task_id}").json()
        if state["status"] in {"completed", "failed"}:
            break
        time.sleep(0.1)
    assert state["status"] == "completed", state
    report = client.get(state["cost_report_path"])
    assert report.json()["variants"][0]["actor_id"] == "alex"
    assert report.json()["talking_actor_fallback"] is True
    assert str(tmp_path) not in report.text
    assert not (ugc._pipeline.root / task_id / "tmp").exists()
    frame = tmp_path / "first.png"
    ffmpeg(
        "-i", ugc._pipeline.root / task_id / "variant_1.mp4", "-frames:v", "1", frame
    )
    with Image.open(frame) as first:
        red, green, blue = first.getpixel((220, 420))
        assert red > 230 and green + blue < 40
    assert submit(client, tokens).status_code == 409


def test_reject_foreign_portrait_tokens_and_invalid_actor_id(client, files, tmp_path):
    plain = client.post(URL + "/uploads", files={"files": files["files"]}).json()
    assert set(plain) == {"product_clips"}  # V1 response shape
    tokens = client.post(URL + "/uploads", files=files).json()
    token = tokens["actor_image_path"]
    assert submit(client, plain, actor_image_path=token).status_code == 400
    task_id, name = token.split("/")
    path = ugc._pipeline.root / task_id / "tmp" / name
    for bad in (
        name,
        str(path),
        "../other.png",
        f"{task_id}/../portrait.png",
        "https://example.org/portrait.png",
        f"{task_id}/portrait.jpg",
    ):
        assert submit(client, tokens, actor_image_path=bad).status_code == 400
    for bad in ("../actor", "missing_actor", "D:\\actor"):
        assert submit(client, tokens, actor_id=bad).status_code == 400
    other = tmp_path / "outside.png"
    path.replace(other)
    path.symlink_to(other)
    assert submit(client, tokens).status_code == 400
    assert (path.parent / ".uploaded").is_file()


def test_invalid_portrait_upload_is_rolled_back(client, files, monkeypatch):
    for name, data in (
        ("../portrait.png", image("red")),
        ("bad.png", b"not an image"),
        ("portrait.jpg", image("red")),
        ("video.mp4", files["files"][1]),
    ):
        response = client.post(
            URL + "/uploads", files={**files, "actor_image": (name, data)}
        )
        assert response.status_code == 400
    monkeypatch.setattr(ugc, "MAX_IMAGE_BYTES", 1)
    assert client.post(URL + "/uploads", files=files).status_code == 413
    assert not list(ugc._pipeline.root.iterdir())
