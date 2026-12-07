"""An isolated OSS double exercises the live library paths without provider credentials."""

import hashlib
import json
import os
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from streamlit.testing.v1 import AppTest

from app import asgi
from app.config import config
from app.controllers.v1 import ugc
from app.services.ugc import (
    actors,
    hook_library,
    library_assets,
    library_templates,
    rbac,
)
from app.services.ugc.media import ffmpeg
from app.services.ugc.object_store import ObjectStat
from app.services.ugc.settings import Settings
from scripts.migrate_ugc_library import migrate_library
from webui import ugc_studio


class MemoryStore:
    def __init__(self):
        self.data = {}
        self.reads = []
        self.writes = []

    def stat(self, key):
        if key not in self.data:
            raise FileNotFoundError(key)
        data = self.data[key]
        return ObjectStat(len(data), hashlib.sha256(data).hexdigest())

    def put_file(self, key, path):
        self.data[key] = Path(path).read_bytes()
        self.writes.append(key)
        return self.stat(key)

    def download_file(self, key, path):
        self.reads.append(key)
        Path(path).write_bytes(self.data[key])

    def delete(self, key):
        self.data.pop(key, None)

    def keys(self, prefix):
        return sorted(key for key in self.data if key.startswith(prefix))


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.delenv("UGC_OSS_BUCKET", raising=False)
    store = MemoryStore()
    monkeypatch.setattr(library_assets, "get_store", lambda: store)
    return store


def png():
    buffer = BytesIO()
    Image.new("RGB", (16, 32), "blue").save(buffer, format="PNG")
    return buffer.getvalue()


def make_clip(path):
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=90x160:r=30:d=0.2", path)
    return path


def test_actor_crud_lazy_media_voice_and_cache_repair(remote, tmp_path):
    actor = actors.save_custom_actor(
        "Alex", "sample.png", png(), actor_id="alex", default_voice="voice-1"
    )
    manifest = "library/actors/alex/actor.json"
    image = "library/actors/alex/portrait.png"
    assert remote.writes == [image, manifest]
    assert remote.reads == []
    assert actors.list_actors()[0].profile.default_voice == "voice-1"
    assert image not in remote.reads
    path = actor.portrait_image
    assert path.read_bytes() == png()
    assert not (tmp_path / "resource" / "ugc_actors").exists()
    path.write_bytes(b"!" * len(png()))
    assert actor.portrait_image.read_bytes() == png()
    assert remote.reads.count(image) == 2
    actors.update_actor_profile("alex", default_voice="voice-2", display_name="Alex II")
    assert actors.resolve_actor("alex", 1).profile.default_voice == "voice-2"
    assert remote.writes == [image, manifest, manifest]
    assert image in remote.data
    assert actors.delete_actor("alex") and not actors.delete_actor("alex")
    assert not actors.list_actors() and not remote.data


def test_hooks_archive_persists_selection_and_templates(remote, tmp_path):
    source = make_clip(tmp_path / "clean_hook_1.mp4")
    payload = source.read_bytes()
    archived = hook_library.save_hook_clip_from_path(source, "frustrated", "task1")
    assert archived.read_bytes() == payload
    assert (
        hook_library.save_hook_clip_from_path(source, "frustrated", "task1") == archived
    )
    hook_library.save_uploaded_hook_clip("test.mp4", payload, "surprised", "other")
    assert len(remote.writes) == 2
    source.unlink()
    archived.unlink()
    assert hook_library.count_hook_clips()["total"] == 2
    assert remote.reads == []
    assert hook_library.select_hook_clip("frustrated", 1).read_bytes() == payload
    assert remote.reads == ["library/hooks/frustrated/" + archived.name]
    assert (
        library_templates.save_template("广告.json", b'{"batch_count":2}')
        == "广告.json"
    )
    assert library_templates.list_templates() == ["广告.json"]
    assert library_templates.load_template("广告.json") == {"batch_count": 2}
    for data in [
        b'{"batch_count":8}',
        b'{"product_clips":["example.mp4"]}',
        b'{"actor_image_path":"other"}',
    ]:
        with pytest.raises(ValueError):
            library_templates.save_template("bad.json", data)
    with pytest.raises(ValueError):
        library_templates.save_template("../bad.json", b'{"batch_count":2}')
    library_templates.delete_template("广告.json")
    assert library_templates.list_templates() == []


def test_migration_resumes_conflicts_and_full_readback(remote, tmp_path, monkeypatch):
    monkeypatch.setattr(library_assets, "get_store", lambda: None)
    actor = actors.save_custom_actor(
        "Alex", "portrait.png", png(), actor_id="alex", default_voice="bound-voice"
    )
    hook = hook_library.save_hook_clip_from_path(
        make_clip(tmp_path / "source.mp4"), "casual"
    )
    library_templates.save_template("fast.json", b'{"hook_mode":"local_clips"}')
    resource = tmp_path / "resource"
    originals = {p: p.read_bytes() for p in resource.rglob("*") if p.is_file()}
    put = remote.put_file

    def interrupt(key, path):
        if key.endswith("actor.json"):
            raise RuntimeError("test interrupt")
        return put(key, path)

    monkeypatch.setattr(remote, "put_file", interrupt)
    with pytest.raises(RuntimeError, match="interrupt"):
        migrate_library(resource, remote)
    assert set(remote.data) == {"library/actors/alex/portrait.png"}
    monkeypatch.setattr(remote, "put_file", put)
    resumed = migrate_library(resource, remote)
    assert (
        resumed["objects"] == 4
        and resumed["uploaded"] == 3
        and resumed["verified"] == 1
    )
    replay = migrate_library(resource, remote)
    assert replay["uploaded"] == 0 and replay["verified"] == 4
    check = migrate_library(resource, remote, verify_only=True)
    assert (
        check["manifest_sha256"]
        == replay["manifest_sha256"]
        == resumed["manifest_sha256"]
    )
    assert set(remote.reads) == set(remote.data)
    assert (
        json.loads(remote.data["library/actors/alex/actor.json"])["default_voice"]
        == "bound-voice"
    )
    assert remote.data["library/hooks/casual/" + hook.name] == hook.read_bytes()
    assert all(p.read_bytes() == data for p, data in originals.items())
    print(
        f"fixture objects={check['objects']} bytes={check['bytes']} verified={check['verified']} sha256={check['manifest_sha256']}"
    )
    monkeypatch.setattr(
        remote, "download_file", lambda key, path: path.write_bytes(b"bad")
    )
    with pytest.raises(ValueError, match="verification failed"):
        migrate_library(resource, remote, verify_only=True)
    remote.data["library/actors/alex/portrait.png"] = b"conflict"
    with pytest.raises(ValueError, match="Different content"):
        migrate_library(resource, remote)
    assert (
        actor.portrait_image.read_bytes() == png()
        and remote.data["library/actors/alex/portrait.png"] == b"conflict"
    )


def test_cache_reclaims_cold_entries(remote, tmp_path, monkeypatch):
    monkeypatch.setattr(library_assets, "CACHE_BYTES", 4)
    for name, content in [("a.mp4", b"aaaa"), ("b.mp4", b"bbbb")]:
        key = "library/hooks/" + name
        remote.data[key] = content
        local = library_assets.cached_file(remote, key, 10)
        if name == "a.mp4":
            first = local
            os.utime(first, (100, 100))
    assert not first.exists() and local.read_bytes() == b"bbbb"


def test_generated_hooks_use_durable_archive(remote, tmp_path, monkeypatch):
    portrait = tmp_path / "portrait.png"
    portrait.write_bytes(png())
    source = make_clip(tmp_path / "generated.mp4")
    monkeypatch.setattr(hook_library, "request_lipsync", lambda *args, **kwargs: source)
    out = hook_library.generate_reusable_emotion_hook(
        portrait, "casual", Settings(talking_actor={"provider": "xyq_cli"})
    )
    key = "library/hooks/casual/" + out.name
    assert remote.data[key] == out.read_bytes()
    out.unlink()
    assert hook_library.select_hook_clip("casual", 1).read_bytes() == remote.data[key]


def test_template_owner_member_api_and_webui(remote, monkeypatch):
    monkeypatch.setenv("UGC_SERVER_MODE", "1")
    monkeypatch.setenv("UGC_OWNER_USERNAME", "owner")
    monkeypatch.setenv("UGC_OWNER_PASSWORD", "test-owner")
    monkeypatch.setitem(config.app, "api_key", "")
    owner = rbac.authenticate_user("owner", "test-owner")
    rbac.create_user(
        owner,
        role="member",
        username="member",
        display_name="Member",
        password="test-member",
    )
    owner_auth, member_auth = ("owner", "test-owner"), ("member", "test-member")
    params = {
        "layout_mode": "pip_reaction",
        "batch_count": 2,
        "subtitle_style": {"preset": "neon_green"},
    }
    url = "/api/v1/ugc/templates/fast.json"
    with TestClient(asgi.app) as client:
        assert client.get(url).status_code == 401
        assert client.put(url, json=params, auth=member_auth).status_code == 403
        assert client.put(url, json=params, auth=owner_auth).status_code == 200
        assert client.get(url, auth=member_auth).json() == params
        assert client.get("/api/v1/ugc/templates", auth=member_auth).json() == [
            "fast.json"
        ]
        captured = []

        def submit(request):
            captured.append(request)
            return ugc.TaskView(task_id="example", status="queued")

        monkeypatch.setattr(ugc, "submit", submit)
        response = client.post(
            url + "/tasks",
            json={
                "product_name": "Sample",
                "pain_point": "Slow",
                "product_clips": ["clip"],
                "batch_count": 3,
            },
            auth=member_auth,
        )
        assert response.status_code == 202
        assert (
            captured[-1].batch_count == 3 and captured[-1].layout_mode == "pip_reaction"
        )
        assert client.delete(url, auth=member_auth).status_code == 403
    page = AppTest.from_file(Path(ugc_studio.__file__), default_timeout=30)
    page.session_state["ugc_auth_user"] = rbac.authenticate_user(*member_auth)
    page.session_state["ui_mode"] = "pro"
    page.run()
    page.button(key="template_apply").click().run()
    assert not page.exception and not page.error
    assert (
        page.session_state["layout"] == "pip_reaction"
        and page.session_state["batch"] == 2
    )
    assert page.session_state["sub_preset"] == "neon_green"
    assert all(button.key != "template_save" for button in page.button)

    owner_page = AppTest.from_file(Path(ugc_studio.__file__), default_timeout=30)
    owner_page.session_state["ugc_auth_user"] = owner
    owner_page.session_state["ui_mode"] = "pro"
    owner_page.run()
    owner_page.text_input(key="template_filename").set_value("saved.json")
    owner_page.button(key="template_save").click().run()
    assert not owner_page.exception and not owner_page.error
    assert "library/templates/saved.json" in remote.data


def test_remote_library_outage_leaves_studio_available(remote, monkeypatch):
    from app.services.ugc.object_store import ObjectStoreError

    def unavailable(prefix):
        raise ObjectStoreError("OSS unavailable")

    monkeypatch.setattr(remote, "keys", unavailable)
    monkeypatch.setenv("UGC_SERVER_MODE", "1")
    monkeypatch.setenv("UGC_OWNER_USERNAME", "owner")
    monkeypatch.setenv("UGC_OWNER_PASSWORD", "test-owner")
    page = AppTest.from_file(Path(ugc_studio.__file__), default_timeout=30)
    page.session_state["ugc_auth_user"] = rbac.authenticate_user("owner", "test-owner")
    page.session_state["ui_mode"] = "pro"
    page.run()
    assert not page.exception
    assert any("演员库暂时无法读取" in warning.value for warning in page.warning)
    assert any("母片库暂时无法连接" in warning.value for warning in page.warning)
    assert page.button(key="server_logout") and page.button(key="generate")
