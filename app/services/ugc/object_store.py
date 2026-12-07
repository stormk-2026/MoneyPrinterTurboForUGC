"""Private OSS storage for durable UGC assets and outputs.

Provision the private bucket, Block Public Access and a scoped RAM role separately.
Only set UGC_OSS_BUCKET on hosts with access to the regional internal endpoint.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
import hashlib
import mimetypes
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit, urlunsplit

import alibabacloud_oss_v2 as oss


class ObjectStoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class ObjectStat:
    size: int
    sha256: str


def _validate_key(key: str, *, prefix: bool = False) -> None:
    if not isinstance(key, str) or not key.startswith(("library/", "outputs/")):
        raise ValueError("Invalid UGC object namespace")
    parts = key.split("/")
    if prefix and not parts[-1]:
        parts.pop()
    if len(key.encode("utf-8")) > 1023 or not key.isprintable():
        raise ValueError("Invalid UGC object key")
    for part in parts:
        if (not part or part.endswith((" ", ".")) or re.search(r'[\\:*?"<>|]', part)
            or re.match(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", part, re.I)):
            raise ValueError("Invalid UGC object key")


@contextmanager
def _sdk_operation(operation: str):
    """Discard raw SDK exception text, which may include request headers/URLs."""
    try:
        yield
    except ObjectStoreError:
        raise
    except Exception as exc:
        cause = exc.unwrap() if isinstance(exc, oss.exceptions.OperationError) else exc
        if isinstance(cause, oss.exceptions.ServiceError):
            if cause.status_code == 404 and cause.code in ("NoSuchKey", "NotFound", "BadErrorResponse", "", None):
                raise FileNotFoundError("OSS object does not exist") from None
            raise ObjectStoreError(f"OSS {operation} failed (HTTP {cause.status_code})") from None
        raise ObjectStoreError(f"OSS {operation} failed") from None


def _stat_from_response(result) -> ObjectStat:
    digest = (result.metadata or {}).get("sha256", "")
    if (not isinstance(result.content_length, int) or result.content_length < 0
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ObjectStoreError("OSS object has invalid length or SHA-256 metadata")
    return ObjectStat(result.content_length, digest)


class OSSStore:
    def __init__(self, bucket: str, internal: oss.Client, signer: oss.Client, download_origin: str = ""):
        self.bucket = bucket
        self._internal = internal
        self._signer = signer
        self._download_origin = download_origin

    def stat(self, key: str) -> ObjectStat:
        _validate_key(key)
        with _sdk_operation("HEAD"):
            result = self._internal.head_object(oss.HeadObjectRequest(bucket=self.bucket, key=key))
        return _stat_from_response(result)

    def put_file(self, key: str, path: Path) -> ObjectStat:
        _validate_key(key)
        with Path(path).open("rb") as src:
            sha = hashlib.sha256()
            md5 = hashlib.md5(usedforsecurity=False)
            for block in iter(lambda: src.read(1024 * 1024), b""):
                sha.update(block)
                md5.update(block)
            expected = ObjectStat(src.tell(), sha.hexdigest())
            src.seek(0)
            request = oss.PutObjectRequest(
                bucket=self.bucket, key=key, body=src, content_length=expected.size,
                metadata={"sha256": expected.sha256},
                content_md5=base64.b64encode(md5.digest()).decode("ascii"),
                content_type=mimetypes.guess_type(key)[0] or "application/octet-stream",
            )
            with _sdk_operation("PUT"):
                self._internal.put_object(request)
        if self.stat(key) != expected:
            raise ObjectStoreError("Uploaded object failed length or SHA-256 verification")
        return expected

    def download_file(self, key: str, path: Path) -> Path:
        _validate_key(key)
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            staged = Path(handle.name)
        try:
            request = oss.GetObjectRequest(bucket=self.bucket, key=key)
            with _sdk_operation("GET"):
                response = self._internal.get_object_to_file(request, str(staged))
            expected = _stat_from_response(response)
            with staged.open("rb") as f:
                if (os.fstat(f.fileno()).st_size != expected.size
                        or hashlib.file_digest(f, "sha256").hexdigest() != expected.sha256):
                    raise ObjectStoreError("Downloaded object failed length or SHA-256 verification")
            staged.replace(path)
            return path
        finally:
            staged.unlink(missing_ok=True)

    def keys(self, prefix: str) -> Iterator[str]:
        _validate_key(prefix, prefix=True)
        request = oss.ListObjectsV2Request(bucket=self.bucket, prefix=prefix)
        with _sdk_operation("LIST"):
            pages = self._internal.list_objects_v2_paginator().iter_page(request)
            for page in pages:
                for item in page.contents or ():
                    if item.key.endswith("/"):
                        continue  # OSS console folder marker
                    _validate_key(item.key)
                    if not item.key.startswith(prefix):
                        raise ObjectStoreError("Unexpected OSS listing prefix")
                    yield item.key

    def delete(self, key: str) -> None:
        _validate_key(key)
        with _sdk_operation("DELETE"):
            self._internal.delete_object(oss.DeleteObjectRequest(bucket=self.bucket, key=key))

    def signed_get_url(self, key: str, ttl_seconds: int) -> str:
        _validate_key(key)
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 604800:
            raise ValueError("OSS URL lifetime must be 1 to 604800 seconds")
        if self._download_origin and not re.fullmatch(r"outputs/[0-9a-f]{32}/variant_[1-5]\.mp4", key):
            raise ValueError("Download relay accepts final video variants only")
        signer = self._internal if self._download_origin else self._signer
        with _sdk_operation("sign GET"):
            signed = signer.presign(oss.GetObjectRequest(bucket=self.bucket, key=key),
                                    expires=timedelta(seconds=ttl_seconds)).url
        if not self._download_origin:
            return signed
        target = urlsplit(signed)
        return urlunsplit(("https", self._download_origin.removeprefix("https://"),
                           "/_ugc-media" + target.path, target.query, ""))


def _credential_provider():
    access_id = os.getenv("OSS_ACCESS_KEY_ID")
    secret = os.getenv("OSS_ACCESS_KEY_SECRET")
    token = os.getenv("OSS_SECURITY_TOKEN") or os.getenv("OSS_SESSION_TOKEN")
    if access_id or secret or token:
        if not access_id or not secret:
            raise ObjectStoreError("Incomplete OSS environment credentials")
        return oss.credentials.StaticCredentialsProvider(access_id, secret, token)

    # The official chain refreshes temporary credentials from ECS RAM roles or OIDC.
    from alibabacloud_credentials.client import Client

    chain = Client()

    def resolve():
        credentials = chain.get_credential()
        return oss.credentials.Credentials(credentials.access_key_id, credentials.access_key_secret,
                                           credentials.security_token)

    return oss.credentials.CredentialsProviderFunc(resolve)


def _valid_domain(domain: str) -> bool:
    labels = domain.split(".")
    return (len(domain) <= 253 and len(labels) >= 2 and labels[-1].isalpha()
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels))


@lru_cache(maxsize=1)
def _build_store(bucket: str, region: str, public_domain: str, download_origin: str) -> OSSStore:
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,38}[a-z0-9]", region)):
        raise ObjectStoreError("Invalid OSS bucket or region")
    if public_domain and not _valid_domain(public_domain):
        raise ObjectStoreError("Invalid OSS public domain")
    if download_origin and (not download_origin.startswith("https://")
                            or not _valid_domain(download_origin.removeprefix("https://"))):
        raise ObjectStoreError("Invalid OSS download origin")
    with _sdk_operation("configuration"):
        provider = _credential_provider()

        def client(endpoint: str, cname: bool = False):
            config = oss.config.load_default()
            config.region = region
            config.endpoint = "https://" + endpoint
            config.use_cname = cname
            config.credentials_provider = provider
            return oss.Client(config)

        return OSSStore(
            bucket, client(f"oss-{region}-internal.aliyuncs.com"),
            client(public_domain or f"oss-{region}.aliyuncs.com", cname=bool(public_domain)),
            download_origin,
        )


def get_store() -> OSSStore | None:
    bucket = os.environ.get("UGC_OSS_BUCKET")
    if not bucket:
        return None
    return _build_store(bucket, os.environ.get("UGC_OSS_REGION", "cn-hangzhou"),
                        os.environ.get("UGC_OSS_PUBLIC_DOMAIN", "").lower(),
                        os.environ.get("UGC_OSS_DOWNLOAD_ORIGIN", "").lower())
