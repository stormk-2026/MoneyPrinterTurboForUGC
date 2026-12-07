"""Reusable actors and one-task portraits. Media never comes from a URL."""

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Literal
from uuid import uuid4

from PIL import Image
from pydantic import TypeAdapter

from app import paths
from app.models.ugc_schema import ActorID, UGCActorProfile

from . import library_assets as library
from .media import ffprobe

_ACTOR_ID = TypeAdapter(ActorID)
_IMAGES = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
_VIDEOS = {".mp4", ".mov"}
MAX_IMAGE_BYTES = 20 * 1024**2
MAX_VIDEO_BYTES = 200 * 1024**2


@dataclass(frozen=True)
class ResolvedActor:
    profile: UGCActorProfile
    _portrait: Path | None
    _reference: Path | None
    _store: object | None = None

    @property
    def portrait_image(self) -> Path | None:
        name = self.profile.portrait_image
        if self._store is not None and name:
            return library.cached_file(
                self._store, f"library/actors/{self.profile.actor_id}/{name}", MAX_IMAGE_BYTES,
                validate=lambda p: _image(p.parent, p.name),
            )
        return self._portrait

    @property
    def reference_video(self) -> Path | None:
        name = self.profile.reference_video
        if self._store is not None and name:
            return library.cached_file(
                self._store, f"library/actors/{self.profile.actor_id}/{name}", MAX_VIDEO_BYTES,
                validate=lambda p: _video(p.parent, p.name),
            )
        return self._reference


def _filename(name: str) -> str:
    """Accept one portable filename, including on hosts with POSIX separators."""
    if (
        not name
        or not name.isprintable()
        or name != name.strip()
        or len(name) > 255
        or name.startswith(".")
        or name.endswith(".")
        or ".." in name
        or any(c in name for c in '<>:"/\\|?*')
        or PureWindowsPath(name).is_reserved()
    ):
        raise ValueError("Invalid actor filename.")
    return name


def _directory(path: Path) -> Path:
    if (
        not path.is_absolute()
        or path.is_symlink()
        or not path.is_dir()
        or path.resolve() != path
    ):
        raise ValueError("Invalid actor directory.")
    return path


def _file(folder: Path, name: str, limit: int) -> Path:
    path = folder / _filename(name)
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ValueError("Actor file must be local to its directory.")
    if not 0 < path.stat().st_size <= limit:
        raise ValueError("Actor file is empty or too large.")
    return path


def _image(folder: Path, name: str) -> Path:
    path = _file(folder, name, MAX_IMAGE_BYTES)
    fmt = _IMAGES.get(path.suffix.lower())
    if not fmt:
        raise ValueError("Expected a JPEG, PNG or WebP portrait.")
    try:
        with Image.open(path, formats=[fmt]) as image:
            if (
                image.width * image.height > 24_000_000
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError("Expected a single portrait up to 24 megapixels.")
            image.load()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid actor portrait.") from exc
    return path


def _video(folder: Path, name: str) -> Path:
    path = _file(folder, name, MAX_VIDEO_BYTES)
    if path.suffix.lower() not in _VIDEOS:
        raise ValueError("Expected an MP4 or MOV actor video.")
    try:
        # Force the local MOV/MP4 demuxer. Reject disguised playlists, cover
        # artwork and empty containers by requiring a decoded video frame.
        info = ffprobe(
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-select_streams",
            "V:0",
            "-read_intervals",
            "%+#8",
            "-show_entries",
            "frame=width,height",
            path,
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError("Invalid actor video.") from exc
    if not any(
        frame.get("width") and frame.get("height") for frame in info.get("frames", [])
    ):
        raise ValueError("Actor video has no decodable frames.")
    return path


def _load(folder: Path) -> ResolvedActor:
    _directory(folder)
    metadata = _file(folder, "actor.json", 64 * 1024)
    profile = UGCActorProfile.model_validate_json(metadata.read_bytes())
    if profile.actor_id != folder.name:
        raise ValueError("Actor ID must match its folder name.")
    if not (profile.portrait_image or profile.reference_video):
        raise ValueError("Actor requires a portrait or a reference video.")
    return ResolvedActor(
        profile=profile,
        _portrait=_image(folder, profile.portrait_image)
        if profile.portrait_image
        else None,
        _reference=_video(folder, profile.reference_video)
        if profile.reference_video
        else None,
    )


def _oss_actor(store, actor_id: str) -> ResolvedActor:
    clean_id = _ACTOR_ID.validate_python(actor_id, strict=True)
    key = f"library/actors/{clean_id}/actor.json"
    metadata = library.cached_file(store, key, 64 * 1024)
    profile = UGCActorProfile.model_validate_json(metadata.read_bytes())
    if profile.actor_id != clean_id or not (profile.portrait_image or profile.reference_video):
        raise ValueError("Invalid stored actor profile.")
    for name, formats in ((profile.portrait_image, _IMAGES), (profile.reference_video, _VIDEOS)):
        if name and Path(_filename(name)).suffix.lower() not in formats:
            raise ValueError("Invalid stored actor media.")
    return ResolvedActor(profile, None, None, store)


def list_actors() -> list[ResolvedActor]:
    store = library.get_store()
    if store is not None:
        entries = []
        keys = set(store.keys("library/actors/"))
        for key in sorted(keys):
            parts = key.split("/")
            if len(parts) == 4 and parts[-1] == "actor.json":
                try:
                    actor = _oss_actor(store, parts[2])
                    names = (actor.profile.portrait_image, actor.profile.reference_video)
                    if all(key.removesuffix("actor.json") + name in keys for name in names if name):
                        entries.append(actor)
                except (FileNotFoundError, ValueError):
                    continue
        return entries
    root = _directory(paths.resource_directory("ugc_actors"))
    actors = []
    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            actors.append(_load(folder))
        except (OSError, ValueError):
            # A broken or untrusted entry must not hide other actors.
            continue
    return actors


def resolve_actor(actor_id: str | None, variant_index: int) -> ResolvedActor | None:
    if variant_index < 1:
        raise ValueError("Variant indexes start at 1.")
    if actor_id is not None:
        actor_id = _ACTOR_ID.validate_python(actor_id, strict=True)
        store = library.get_store()
        if store is not None:
            try:
                return _oss_actor(store, actor_id)
            except FileNotFoundError:
                raise ValueError("Selected actor is missing.") from None
        folder = _directory(paths.resource_directory("ugc_actors")) / actor_id
        try:
            return _load(folder)
        except (OSError, ValueError):
            raise ValueError("Selected actor is missing or invalid.") from None
    actors = list_actors()
    return actors[(variant_index - 1) % len(actors)] if actors else None


def _store(folder: Path, filename: str, data: bytes, *, image_only: bool) -> Path:
    ext = Path(_filename(filename)).suffix.lower()
    if ext in _IMAGES:
        name = "portrait" + (".jpg" if ext == ".jpeg" else ext)
        limit, check = MAX_IMAGE_BYTES, _image
    elif not image_only and ext in _VIDEOS:
        name = "reaction" + ext
        limit, check = MAX_VIDEO_BYTES, _video
    else:
        raise ValueError("Unsupported actor file type.")
    if not 0 < len(data) <= limit:
        raise ValueError("Actor file is empty or too large.")
    path = _directory(folder) / name
    try:
        output = path.open("xb")
    except FileExistsError:
        raise ValueError("Actor file already exists.") from None
    try:
        with output:
            output.write(data)
        return check(folder, name)
    except Exception:
        path.unlink(missing_ok=True)
        raise


def save_task_portrait(directory: Path, filename: str, data: bytes) -> Path:
    """Save one image in a reserved task's tmp directory."""
    return _store(directory, filename, data, image_only=True)


def resolve_task_portrait(value: str, directory: Path) -> Path:
    """Accept a basename or an absolute path directly under the current tmp."""
    path = Path(value)
    if path.is_absolute():
        if path.parent != directory:
            raise ValueError("Portrait must belong to this task.")
        value = path.name
    return _image(_directory(directory), value)


def save_custom_actor(
    display_name: str,
    filename: str,
    data: bytes,
    *,
    actor_id: str | None = None,
    default_voice: str | None = None,
    gender: str = "female",
    language_tags: list[str] | None = None,
    style_note: str = "",
) -> ResolvedActor:
    profile = UGCActorProfile(
        actor_id=uuid4().hex if actor_id is None else actor_id,
        display_name=display_name,
        default_voice=default_voice,
        gender=gender,
        language_tags=["en"] if language_tags is None else language_tags,
        style_note=style_note,
    )
    store = library.get_store()
    if store is not None:
        prefix = f"library/actors/{profile.actor_id}/"
        with library.edit_lock(), tempfile.TemporaryDirectory(prefix="ugc_actor_") as staging:
            if prefix + "actor.json" in store.keys(prefix):
                raise ValueError("Actor ID already exists.")
            folder = Path(staging).resolve() / profile.actor_id
            actor = _save_new_actor(folder, profile, filename, data)
            media = actor.portrait_image or actor.reference_video
            library.put_new_or_same(store, prefix + media.name, media)
            library.put_new_or_same(store, prefix + "actor.json", folder / "actor.json")
        return ResolvedActor(profile, None, None, store)
    folder = _directory(paths.resource_directory("ugc_actors")) / profile.actor_id
    return _save_new_actor(folder, profile, filename, data)


def _save_new_actor(folder: Path, profile: UGCActorProfile, filename: str, data: bytes) -> ResolvedActor:
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError("Actor ID already exists.") from None
    try:
        media = _store(folder, filename, data, image_only=False)
        portrait = media.suffix in _IMAGES
        if portrait:
            profile.portrait_image = media.name
        else:
            profile.reference_video = media.name
        # Publish the metadata last, after the asset has passed validation.
        raw = profile.model_dump_json(indent=2).encode("utf-8")
        if len(raw) > 64 * 1024:
            raise ValueError("Actor metadata too large.")
        with (folder / "actor.json").open("xb") as output:
            output.write(raw)
    except Exception:
        shutil.rmtree(folder)
        raise
    return ResolvedActor(
        profile, media if portrait else None, None if portrait else media
    )


def update_actor_profile(
    actor_id: str,
    *,
    default_voice: str | None = None,
    gender: Literal["female", "male", "neutral"] | None = None,
    display_name: str | None = None,
) -> ResolvedActor:
    """Update mutable metadata (default voice / gender / display name) for an existing actor."""
    clean_id = _ACTOR_ID.validate_python(actor_id, strict=True)
    updates: dict[str, object] = {}
    if default_voice is not None:
        cleaned_voice = default_voice.strip()
        updates["default_voice"] = cleaned_voice or None
    if gender is not None:
        updates["gender"] = gender
    if display_name is not None:
        cleaned_name = display_name.strip()
        if cleaned_name:
            updates["display_name"] = cleaned_name
    store = library.get_store()
    if store is not None:
        with library.edit_lock(), tempfile.TemporaryDirectory(prefix="ugc_profile_") as staging:
            existing = _oss_actor(store, clean_id)
            updated = UGCActorProfile.model_validate({**existing.profile.model_dump(), **updates})
            staged = Path(staging) / "actor.json"
            data = updated.model_dump_json(indent=2).encode("utf-8")
            if len(data) > 64 * 1024:
                raise ValueError("Actor metadata too large.")
            staged.write_bytes(data)
            store.put_file(f"library/actors/{clean_id}/actor.json", staged)
        return ResolvedActor(updated, None, None, store)
    root = _directory(paths.resource_directory("ugc_actors"))
    folder = root / clean_id
    existing = _load(folder)
    updated_profile = UGCActorProfile.model_validate(
        {**existing.profile.model_dump(), **updates}
    )
    raw = updated_profile.model_dump_json(indent=2).encode("utf-8")
    if len(raw) > 64 * 1024:
        raise ValueError("Actor metadata too large.")
    fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".actor-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp_name, folder / "actor.json")
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return _load(folder)


def delete_actor(actor_id: str) -> bool:
    """Safely remove one actor directory from ugc_actors."""
    clean_id = _ACTOR_ID.validate_python(actor_id, strict=True)
    store = library.get_store()
    if store is not None:
        with library.edit_lock():
            return _delete_oss_actor(store, clean_id)
    root = _directory(paths.resource_directory("ugc_actors"))
    folder = root / clean_id
    if not folder.exists():
        return False
    if folder.is_symlink() or not folder.is_dir() or folder.resolve().parent != root.resolve():
        raise ValueError("Invalid actor directory.")
    shutil.rmtree(folder)
    return True


def _delete_oss_actor(store, actor_id: str) -> bool:
    prefix = f"library/actors/{actor_id}/"
    keys = list(store.keys(prefix))
    # Unpublish the catalog entry first; retrying also clears any remaining media.
    for key in sorted(keys, key=lambda k: k != prefix + "actor.json"):
        store.delete(key)
    return bool(keys)


def clear_actors() -> int:
    """Remove all actor subdirectories under ugc_actors while keeping README.txt."""
    store = library.get_store()
    if store is not None:
        with library.edit_lock():
            ids = {key.split("/")[2] for key in store.keys("library/actors/") if len(key.split("/")) == 4}
            return sum(_delete_oss_actor(store, _ACTOR_ID.validate_python(i, strict=True)) for i in ids)
    root = _directory(paths.resource_directory("ugc_actors"))
    removed = 0
    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if folder.name.startswith(".") or folder.is_symlink() or not folder.is_dir():
            continue
        if folder.resolve().parent != root.resolve():
            continue
        shutil.rmtree(folder)
        removed += 1
    return removed
