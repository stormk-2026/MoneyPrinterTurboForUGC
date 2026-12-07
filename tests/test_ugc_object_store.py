"""Offline tests through the real SDK serializer, signer, paginator and HTTP response reader."""

import base64
import hashlib
import io
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import requests

from app.services.ugc import object_store as storage


class FakeOSS:
    def __init__(self):
        self.data = {}
        self.calls = []
        self.head_sha_override = None
        self.get_body_override = None
        self.deny = False

    def request(self, method, url, *, headers, data, **kwargs):
        uri = urlsplit(url)
        assert uri.hostname == "studio-test.oss-cn-hangzhou-internal.aliyuncs.com"
        assert uri.scheme == "https"
        key = unquote(uri.path.lstrip("/"))
        self.calls.append((method, key))
        response = requests.Response()
        response.status_code = 200
        response.reason = "OK"
        response.headers["date"] = "Mon, 07 Dec 2026 00:00:00 GMT"
        body = b""
        query = parse_qs(uri.query)
        if self.deny:
            response.status_code = 403
            body = b"<Error><Code>AccessDenied</Code><Message>dummy-private-error-text</Message></Error>"
        elif method == "GET" and "list-type" in query:
            prefix = query["prefix"][0]
            offset = int(query.get("continuation-token", ["0"])[0])
            items = sorted(k for k in self.data if k.startswith(prefix))
            page = items[offset:offset + 1]
            more = "true" if offset + 1 < len(items) else "false"
            contents = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in page)
            body = (f"<ListBucketResult><IsTruncated>{more}</IsTruncated>{contents}"
                    f"<NextContinuationToken>{offset + 1}</NextContinuationToken></ListBucketResult>").encode()
        elif method == "PUT":
            payload = data.read() if hasattr(data, "read") else b"".join(data)
            assert base64.b64decode(headers["Content-MD5"]) == hashlib.md5(payload).digest()
            assert int(headers["Content-Length"]) == len(payload)
            assert "x-oss-object-acl" not in headers
            self.data[key] = (payload, headers["x-oss-meta-sha256"])
        elif method == "DELETE":
            self.data.pop(key, None)
            response.status_code = 204
        elif key not in self.data:
            response.status_code = 404
            response.reason = "Not Found"
        else:
            payload, sha = self.data[key]
            if method == "HEAD" and self.head_sha_override is not None:
                sha = self.head_sha_override
            response.headers["content-length"] = str(len(payload))
            response.headers["x-oss-meta-sha256"] = sha
            if method == "GET":
                body = payload if self.get_body_override is None else self.get_body_override
        response.raw = io.BytesIO(body)
        return response


@pytest.fixture
def backend(monkeypatch):
    storage._build_store.cache_clear()
    monkeypatch.setenv("UGC_OSS_BUCKET", "studio-test")
    monkeypatch.delenv("UGC_OSS_REGION", raising=False)
    monkeypatch.delenv("UGC_OSS_PUBLIC_DOMAIN", raising=False)
    monkeypatch.delenv("UGC_OSS_DOWNLOAD_ORIGIN", raising=False)
    monkeypatch.setenv("OSS_ACCESS_KEY_ID", "offline-example")
    monkeypatch.setenv("OSS_ACCESS_KEY_SECRET", "offline-example")
    monkeypatch.setenv("OSS_SECURITY_TOKEN", "offline-token")
    service = FakeOSS()
    monkeypatch.setattr(requests.Session, "request", lambda _, *a, **kw: service.request(*a, **kw))
    yield service
    storage._build_store.cache_clear()


def test_verified_round_trip_paginated_listing_and_delete(backend, tmp_path):
    store = storage.get_store()
    source = tmp_path / "local.mp4"
    source.write_bytes(b"example mp4 data")
    first, second = "library/游戏/a b.mp4", "library/游戏/z.mp4"
    info = store.put_file(first, source)
    expected = storage.ObjectStat(source.stat().st_size, hashlib.sha256(source.read_bytes()).hexdigest())
    assert info == expected == store.stat(first)
    assert store.put_file(second, source) == info
    backend.data["library/游戏/"] = (b"", "")
    assert list(store.keys("library/游戏/")) == [first, second]
    dest = tmp_path / "cache" / "video"
    assert store.download_file(first, dest) == dest
    assert dest.read_bytes() == source.read_bytes()
    store.delete(first)
    with pytest.raises(FileNotFoundError):
        store.stat(first)


@pytest.mark.parametrize("domain", ["", "assets.example.org"])
def test_signer_uses_public_host_and_short_lifetime(backend, monkeypatch, domain):
    monkeypatch.setenv("UGC_OSS_PUBLIC_DOMAIN", domain)
    store = storage.get_store()
    signed = urlsplit(store.signed_get_url("outputs/final/变体 1.mp4", 600))
    assert not backend.calls
    assert signed.scheme == "https"
    assert signed.hostname == (domain or "studio-test.oss-cn-hangzhou.aliyuncs.com")
    assert unquote(signed.path) == "/outputs/final/变体 1.mp4"
    query = parse_qs(signed.query)
    assert 599 <= int(query["x-oss-expires"][0]) <= 600
    assert query["x-oss-security-token"] == ["offline-token"]
    assert query["x-oss-signature-version"] == ["OSS4-HMAC-SHA256"]
    assert query["x-oss-signature"]


def test_relay_preserves_the_exact_internal_presign_path_and_query(backend, monkeypatch):
    monkeypatch.setenv("UGC_OSS_DOWNLOAD_ORIGIN", "https://studio.example.org")
    store = storage.get_store()
    signed = []
    presign = store._internal.presign

    def capture(*args, **kwargs):
        result = presign(*args, **kwargs)
        signed.append(urlsplit(result.url))
        return result

    monkeypatch.setattr(store._internal, "presign", capture)
    task = "a" * 32
    url = urlsplit(store.signed_get_url(f"outputs/{task}/variant_5.mp4", 600))
    assert signed[0].hostname == "studio-test.oss-cn-hangzhou-internal.aliyuncs.com"
    assert (url.scheme, url.netloc, url.path, url.query) == (
        "https", "studio.example.org", "/_ugc-media" + signed[0].path, signed[0].query)
    for key in ("library/clip.mp4", "outputs/report.json", "outputs/not-a-task/variant_1.mp4",
                f"outputs/{task}/variant_6.mp4", f"outputs/{task}/variant_1.mp4/extra"):
        with pytest.raises(ValueError, match="final video"):
            store.signed_get_url(key, 600)
    assert len(signed) == 1


@pytest.mark.parametrize("bad", ["", "private/config.toml", "/library/x", "library/", "outputs/./x",
                                  "library/../outside", "library/weird\\file", "outputs//x", "library/x\n",
                                  "outputs/a/b:bad", "outputs/source.", "library/CON.txt", "outputs/" + "兔" * 342])
def test_unsafe_keys_never_reach_sdk(backend, tmp_path, bad):
    store = storage.get_store()
    for op in (lambda: store.put_file(bad, tmp_path), lambda: store.download_file(bad, tmp_path),
               lambda: store.delete(bad), lambda: store.stat(bad), lambda: store.signed_get_url(bad, 60)):
        with pytest.raises(ValueError):
            op()
    if bad != "library/":
        with pytest.raises(ValueError):
            list(store.keys(bad))
    assert not backend.calls


@pytest.mark.parametrize("ttl", [0, 604801, True, 0.5])
def test_invalid_lifetime(backend, ttl):
    with pytest.raises(ValueError):
        storage.get_store().signed_get_url("outputs/x.mp4", ttl)
    assert not backend.calls


@pytest.mark.parametrize("corruption", [b"wrong", b"new"])
def test_atomic_download_preserves_previous_on_corrupt_data(backend, tmp_path, corruption):
    original = b"old"
    key = "outputs/main.mp4"
    backend.data[key] = (original, hashlib.sha256(original).hexdigest())
    backend.get_body_override = corruption
    destination = tmp_path / "cache"
    destination.write_bytes(b"previous")
    with pytest.raises(storage.ObjectStoreError, match="verification"):
        storage.get_store().download_file(key, destination)
    assert destination.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("wrong_hash", ["bad-metadata", "0" * 64])
def test_upload_verifies_server_metadata(backend, tmp_path, wrong_hash):
    source = tmp_path / "file"
    source.write_bytes(b"test")
    backend.head_sha_override = wrong_hash
    with pytest.raises(storage.ObjectStoreError, match="SHA-256"):
        storage.get_store().put_file("outputs/result.mp4", source)
    assert [method for method, _ in backend.calls] == ["PUT", "HEAD"]


def test_sdk_permission_error_is_redacted(backend):
    backend.deny = True
    with pytest.raises(storage.ObjectStoreError, match=r"^OSS HEAD failed \(HTTP 403\)$"):
        storage.get_store().stat("outputs/video.mp4")


def test_optional_config_and_credential_chain(backend, monkeypatch):
    monkeypatch.delenv("UGC_OSS_BUCKET")
    assert storage.get_store() is None
    monkeypatch.setenv("UGC_OSS_BUCKET", "studio-test")
    monkeypatch.delenv("OSS_ACCESS_KEY_SECRET")
    with pytest.raises(storage.ObjectStoreError, match="Incomplete"):
        storage.get_store()
    monkeypatch.delenv("OSS_ACCESS_KEY_ID")
    monkeypatch.delenv("OSS_SECURITY_TOKEN")
    monkeypatch.delenv("OSS_SESSION_TOKEN", raising=False)
    import alibabacloud_credentials.client as credentials

    token = SimpleNamespace(access_key_id="example", access_key_secret="example", security_token="temporary")
    chain = SimpleNamespace(get_credential=lambda: token)
    monkeypatch.setattr(credentials, "Client", lambda: chain)
    store = storage.get_store()
    params = parse_qs(urlsplit(store.signed_get_url("library/actors/test/actor.json", 60)).query)
    assert params["x-oss-security-token"] == ["temporary"]


@pytest.mark.parametrize(("name", "value"), [("UGC_OSS_BUCKET", "bucket/user@example.com"),
                                               ("UGC_OSS_REGION", "cn-hangzhou/redirect"),
                                               ("UGC_OSS_PUBLIC_DOMAIN", "https://host/path?secret"),
                                               ("UGC_OSS_PUBLIC_DOMAIN", "bad.-host.com"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "http://studio.example.org"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "https://studio.example.org:443"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "https://user@studio.example.org"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "https://studio.example.org/"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "https://studio.example.org?x"),
                                               ("UGC_OSS_DOWNLOAD_ORIGIN", "https://studio.example.org#x")])
def test_endpoint_configuration_rejects_paths(backend, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(storage.ObjectStoreError):
        storage.get_store()
    assert not backend.calls
