import json
from types import SimpleNamespace

import pytest

from app.services.ugc import output_store as media
from app.services.ugc.server_runtime import prune_expired_tasks


class Store:
    def __init__(self):
        self.files = {}
        self.fail = False

    def put_file(self, key, path):
        self.files[key] = path.read_bytes()

    def signed_get_url(self, key, ttl):
        assert key in self.files
        return f"signed:{key}:{ttl}"

    def delete(self, key):
        if self.fail:
            raise RuntimeError("Temporary error")
        self.files.pop(key, None)

    def download_file(self, key, path):
        path.write_bytes(self.files[key])
        return path


@pytest.fixture()
def published(monkeypatch, tmp_path):
    clock = [10000.0]
    store = Store()
    monkeypatch.setattr(media, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(media, "get_store", lambda: store)
    folder = tmp_path / ("a" * 32)
    folder.mkdir()
    (folder / "variant_1.mp4").write_bytes(b"full video")
    hook = folder / "clean_hook_1.mp4"
    hook.write_bytes(b"opening")
    media.publish(folder, [SimpleNamespace(variant_index=1, clean_hook_path=str(hook))])
    return folder, clock, store


def test_retention_and_long_term_opening(published):
    folder, clock, store = published
    assert not (folder / "variant_1.mp4").exists()
    assert not (folder / "clean_hook_1.mp4").exists()
    assert media.signed_video(folder, 1).endswith(":900")
    assert "signed:" not in (folder / media.MANIFEST).read_text()
    with media.clean_hook_source(folder, 1) as hook:
        store.put_file("library/hooks/casual/saved.mp4", hook)
    assert not hook.exists()
    clock[0] += media.RETENTION_SECONDS - 7
    assert media.signed_video(folder, 1).endswith(":7")
    assert prune_expired_tasks(folder.parent, include_oss=True, ttl_hours=48) == 0
    clock[0] += 7
    with pytest.raises(media.OutputExpired):
        media.signed_video(folder, 1)
    with pytest.raises(media.OutputExpired), media.clean_hook_source(folder, 1):
        pass
    assert prune_expired_tasks(folder.parent, include_oss=True, ttl_hours=48) == 1
    assert store.files == {"library/hooks/casual/saved.mp4": b"opening"}
    assert not folder.exists()


def test_retry_keeps_manifest(published):
    folder, clock, store = published
    clock[0] += media.RETENTION_SECONDS
    store.fail = True
    with pytest.raises(RuntimeError):
        prune_expired_tasks(folder.parent, include_oss=True, ttl_hours=48)
    assert (folder / media.MANIFEST).exists()
    store.fail = False
    assert prune_expired_tasks(folder.parent, include_oss=True, ttl_hours=48) == 1


def test_cleanup_rejects_other_prefix(published):
    folder, clock, store = published
    clock[0] += media.RETENTION_SECONDS
    path = folder / media.MANIFEST
    data = json.loads(path.read_text())
    data["files"] += ["../../library/hooks/saved.mp4"]
    path.write_text(json.dumps(data))
    original = store.files.copy()
    with pytest.raises(ValueError):
        media.purge_if_expired(folder)
    assert original == store.files


def test_unconfigured_local_outputs_remain_local(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "get_store", lambda: None)
    path = tmp_path / "variant_1.mp4"
    path.write_bytes(b"full video")
    media.publish(tmp_path, [SimpleNamespace(variant_index=1, clean_hook_path=None)])
    assert media.signed_video(tmp_path, 1) is None and path.is_file()
