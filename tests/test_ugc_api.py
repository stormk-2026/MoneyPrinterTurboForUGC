"""HTTP tests use the production ASGI entry point and a private task directory."""

import hashlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import asgi
from app.config import config
from app.controllers.v1 import ugc
from app.services.ugc.media import ffmpeg
from app.services.ugc.pipeline import UGCPipeline

URL = "/api/v1/ugc"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(config.app, "api_key", "")
    monkeypatch.setattr(ugc, "_pipeline", UGCPipeline(tmp_path / "ugc_tasks"))
    return TestClient(asgi.app)


@pytest.fixture
def video(tmp_path):
    src = tmp_path / "screen.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=144x256:d=1", src)
    return src.read_bytes()


def upload(client, data):
    response = client.post(URL + "/uploads", files={"files": ("screen.MP4", data)})
    assert response.status_code == 201, response.text
    return response.json()["product_clips"]


def submit(client, clips):
    return client.post(
        URL + "/tasks",
        json={
            "product_name": "CleanBoost",
            "pain_point": "Out of storage",
            "dry_run": True,
            "bgm_enabled": False,
            "product_clips": clips,
        },
    )


def test_upload_submit_poll_download(client, video, monkeypatch):
    clips = upload(client, video)
    with monkeypatch.context() as ctx:
        ctx.setattr(ugc, "_MAX_PENDING", 0)
        assert submit(client, clips).status_code == 429
    response = submit(client, clips)
    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    task_id = response.json()["task_id"]
    uri = f"{URL}/tasks/{task_id}"
    assert submit(client, clips).status_code == 409
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = client.get(uri).json()
        assert 0 <= status["progress"] <= 1
        if status["status"] in {"completed", "failed"}:
            break
        time.sleep(0.1)
    assert status["status"] == "completed", status
    assert status["progress"] == 1
    assert task_id not in ugc._active
    assert submit(client, clips).status_code == 409
    assert client.get(uri).json() == status
    report = client.get(status["cost_report_path"]).json()
    assert report["task_id"] == task_id
    assert report["total_cost_usd_est"] == 0
    variant = status["variants"][0]
    assert variant["video_path"] == uri + "/videos/1"
    download = client.get(variant["video_path"])
    assert download.status_code == 200
    assert download.headers["content-type"] == "video/mp4"
    assert hashlib.md5(download.content).hexdigest() == variant["file_md5"]
    assert client.get(uri + "/videos/2").status_code == 404
    assert not (ugc._pipeline.root / task_id / "tmp").exists()


def test_existing_api_key_protects_every_ugc_route(client, monkeypatch):
    monkeypatch.setitem(config.app, "api_key", "test-only")
    for method, suffix in [
        ("POST", "/uploads"),
        ("POST", "/tasks"),
        ("GET", "/tasks/123"),
        ("GET", "/tasks/123/report"),
        ("GET", "/tasks/123/videos/1"),
    ]:
        assert client.request(method, URL + suffix).status_code == 401
    assert (
        client.get(URL + "/tasks/123", headers={"x-api-key": "test-only"}).status_code
        == 404
    )


def test_invalid_upload_leaves_no_fragments(client, video, monkeypatch):
    for name, data, code in [
        ("bad.mkv", video, 415),
        ("bad.mp4", b"ffconcat version 1.0", 400),
    ]:
        response = client.post(
            URL + "/uploads",
            files=[("files", ("first.mp4", video)), ("files", (name, data))],
        )
        assert response.status_code == code
    monkeypatch.setattr(ugc, "_MAX_BYTES", 1)
    response = client.post(URL + "/uploads", files={"files": ("large.mp4", video)})
    assert response.status_code == 413
    assert not list(ugc._pipeline.root.iterdir())


def test_submit_only_accepts_files_from_one_upload(client, video, tmp_path):
    clips = upload(client, video)
    another = upload(client, video)
    for invalid in [
        [str(tmp_path / "screen.mp4")],
        ["../private.mp4"],
        ["https://example.org/1.mp4"],
        clips + clips,
        clips + another,
        [clips[0].replace("/1.mp4", "/2.mp4")],
    ]:
        assert submit(client, invalid).status_code == 400
    task_id, name = clips[0].split("/")
    path = ugc._pipeline.task_directory(task_id) / "tmp" / name
    assert path.name == "1.mp4"
    path.unlink()
    path.symlink_to(Path(tmp_path) / "screen.mp4")
    assert submit(client, clips).status_code == 400
