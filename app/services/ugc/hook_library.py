"""Emotion-tagged reusable local hook library for low-cost IAA creative testing."""

import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal
from uuid import uuid4

from app import paths
from app.models.ugc_schema import HookEmotion

from . import library_assets as library
from .clip_composer import normalize_clip_to_portrait
from .cost_tracker import Usage
from .media import ffprobe
from .settings import Settings
from .talking_actor import request_lipsync

EmotionTag = Literal["frustrated", "surprised", "casual"]

EMOTION_LABELS: dict[HookEmotion, str] = {
    "auto": "自动匹配情绪（推荐）",
    "frustrated": "痛点崩溃（皱眉/焦虑/抱怨）",
    "surprised": "惊喜种草（眼前一亮/安利）",
    "casual": "轻松刷屏（日常/偷笑/放松）",
}

EMOTION_TAGS: tuple[EmotionTag, ...] = ("frustrated", "surprised", "casual")

EMOTION_PROMPTS: dict[EmotionTag, str] = {
    "frustrated": (
        "Photorealistic vertical 9:16 handheld smartphone selfie of an ordinary person "
        "in casual room lighting, looking down at their phone with an exasperated frown "
        "and tired sigh, then glancing up at the camera in disbelief. Silent expressive reaction, "
        "mouth closed or slight sigh, no speech, no text on screen."
    ),
    "surprised": (
        "Photorealistic vertical 9:16 handheld smartphone selfie of an ordinary person "
        "looking at their phone, suddenly lighting up with genuine pleasant surprise, "
        "widening eyes, smiling and nodding enthusiastically toward the camera. "
        "Silent natural reaction, no text on screen."
    ),
    "casual": (
        "Photorealistic vertical 9:16 handheld smartphone selfie of an ordinary young adult "
        "relaxing on a couch or in a parked car, casually scrolling their phone and "
        "cracking a subtle amused smile toward the camera. Silent natural candid clip, "
        "no text on screen."
    ),
}

_VIDEO_EXTS = {".mp4", ".mov", ".mkv"}
_FRUSTRATED_RE = re.compile(
    r"\b(?:full|forgot|forgets|hate|annoying|tired|stop|broken|slow|crash|stuck|"
    r"hours|waste|wasting|missing|lost|problem|pain|messy|can't|never|again|fail|"
    r"expensive|pay|storage|delete|deleted|lag|lagging|drain|drained)\b|"
    r"卡|慢|满|忘|崩溃|烦|贵|删|丢|失败|耗电|浪费",
    re.IGNORECASE,
)
_SURPRISED_RE = re.compile(
    r"\b(?:secret|hack|saved|amazing|crazy|insane|obsessed|finally|free|instant|"
    r"magic|genius|game[\s-]?changer|wish i knew|nobody talks)\b|"
    r"神器|惊喜|免费|秒|居然|后悔没早用|太香",
    re.IGNORECASE,
)
_SAFE_SLUG = re.compile(r"[^a-zA-Z0-9_-]+")
MAX_HOOK_BYTES = 200 * 1024 * 1024


def infer_emotion(hook_text: str, pain_point: str = "") -> EmotionTag:
    """Heuristically map hook copy and pain point to the best visual reaction bucket."""
    combined = f"{hook_text} {pain_point}".strip()
    frustrated_hits = len(_FRUSTRATED_RE.findall(combined))
    surprised_hits = len(_SURPRISED_RE.findall(combined))
    if frustrated_hits > 0 and frustrated_hits >= surprised_hits:
        return "frustrated"
    if surprised_hits > 0:
        return "surprised"
    return "casual"


def _scan_video_dir(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        p
        for p in directory.iterdir()
        if not p.name.startswith(".")
        and not p.is_symlink()
        and p.is_file()
        and p.suffix.lower() in _VIDEO_EXTS
    )


def list_hook_clips(emotion: HookEmotion = "auto") -> list[Path]:
    """Return emotion-matched clips first; fall back to root and any emotion clips."""
    store = library.get_store()
    if store is not None:
        return [_cached_hook(store, key) for key in _matched_keys(store, emotion)]
    root = paths.resource_directory("ugc_hooks")
    if emotion in EMOTION_TAGS:
        matched = _scan_video_dir(root / emotion)
        if matched:
            return matched
    # Fall back to general clips in the root directory, then any tagged clips.
    general = _scan_video_dir(root)
    if general:
        return general
    all_tagged: list[Path] = []
    for tag in EMOTION_TAGS:
        all_tagged.extend(_scan_video_dir(root / tag))
    return all_tagged


def _hook_groups(store) -> dict[str, list[str]]:
    groups = {tag: [] for tag in (*EMOTION_TAGS, "general")}
    for key in sorted(store.keys("library/hooks/")):
        parts = key.removeprefix("library/hooks/").split("/")
        if not parts[-1].startswith(".") and Path(parts[-1]).suffix.lower() in _VIDEO_EXTS:
            if len(parts) == 1:
                groups["general"].append(key)
            elif len(parts) == 2 and parts[0] in EMOTION_TAGS:
                groups[parts[0]].append(key)
    return groups


def _matched_keys(store, emotion: HookEmotion) -> list[str]:
    groups = _hook_groups(store)
    return groups.get(emotion) or groups["general"] or [
        key for tag in EMOTION_TAGS for key in groups[tag]
    ]


def _cached_hook(store, key: str) -> Path:
    return library.cached_file(store, key, MAX_HOOK_BYTES, validate=_validate_video_file)


def select_hook_clip(emotion: HookEmotion, variant_index: int) -> Path | None:
    """Fetch just the selected clip for rendering, even when the OSS library is large."""
    store = library.get_store()
    if store is not None:
        keys = _matched_keys(store, emotion)
        return _cached_hook(store, keys[(variant_index - 1) % len(keys)]) if keys else None
    clips = list_hook_clips(emotion)
    return clips[(variant_index - 1) % len(clips)] if clips else None


def count_hook_clips() -> dict[str, int]:
    """Count reusable local clips per emotion bucket plus root general clips."""
    store = library.get_store()
    if store is not None:
        counts = {tag: len(keys) for tag, keys in _hook_groups(store).items()}
        return {**counts, "total": sum(counts.values())}
    root = paths.resource_directory("ugc_hooks")
    counts = {tag: len(_scan_video_dir(root / tag)) for tag in EMOTION_TAGS}
    counts["general"] = len(_scan_video_dir(root))
    counts["total"] = sum(counts.values())
    return counts


def _validate_video_file(path: Path) -> None:
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise ValueError("Video clip is empty or missing.")
    if path.stat().st_size > MAX_HOOK_BYTES:
        raise ValueError("Hook clip must be at most 200 MiB.")
    data = ffprobe(
        "-protocol_whitelist",
        "file",
        "-f",
        "matroska" if path.suffix.lower() == ".mkv" else "mov",
        "-select_streams",
        "V:0",
        "-show_entries",
        "stream=width,height",
        path.resolve(),
    )
    if not any(s.get("width", 0) and s.get("height", 0) for s in data.get("streams", [])):
        raise ValueError("Uploaded file has no valid video stream.")


def save_hook_clip_from_path(
    source: Path, emotion: EmotionTag, label: str = ""
) -> Path:
    """Validate and copy a clean hook video into the chosen emotion folder."""
    if emotion not in EMOTION_TAGS:
        raise ValueError("Unsupported emotion bucket.")
    src = Path(source)
    if src.is_symlink() or not src.is_file():
        raise ValueError("Clean hook clip is unavailable.")
    _validate_video_file(src)
    slug = _SAFE_SLUG.sub("_", (label or src.stem).strip()).strip("_")[:32] or "hook"
    suffix = src.suffix.lower() if src.suffix.lower() in _VIDEO_EXTS else ".mp4"
    store = library.get_store()
    if store is not None:
        name = f"{slug}_{library.sha256_file(src)[:24]}{suffix}"
        key = f"library/hooks/{emotion}/{name}"
        library.put_new_or_same(store, key, src)
        return library.cached_file(store, key, MAX_HOOK_BYTES, source=src)
    root = paths.resource_directory("ugc_hooks")
    target_dir = root / emotion
    if target_dir.resolve() != target_dir:
        raise ValueError("Invalid hook directory.")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{slug}_{uuid4().hex[:6]}{suffix}"
    shutil.copy2(src, dest)
    return dest


def save_uploaded_hook_clip(
    filename: str, payload: bytes, emotion: EmotionTag, label: str = ""
) -> Path:
    """Validate uploaded raw bytes and persist to the local emotion hook library."""
    if emotion not in EMOTION_TAGS:
        raise ValueError("Unsupported emotion bucket.")
    if not payload or len(payload) > MAX_HOOK_BYTES:
        raise ValueError("Hook clip must be non-empty and at most 200 MiB.")
    if "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("Invalid filename.")
    suffix = Path(filename).suffix.lower()
    if suffix not in _VIDEO_EXTS:
        raise ValueError("Only MP4, MOV, or MKV files are supported.")
    with tempfile.TemporaryDirectory(prefix="ugc_hook_upload_") as tmp:
        staged = Path(tmp) / f"upload{suffix}"
        staged.write_bytes(payload)
        return save_hook_clip_from_path(staged, emotion, label=label or Path(filename).stem)


def generate_reusable_emotion_hook(
    actor_source: Path,
    emotion: EmotionTag,
    settings: Settings,
    *,
    label: str = "",
    custom_scene: str = "",
) -> Path:
    """Generate a silent 4-second reusable reaction clip via Xiaoyunque (480p) and archive it."""
    if emotion not in EMOTION_TAGS:
        raise ValueError("Unsupported emotion bucket.")
    cfg = settings.talking_actor
    if cfg.provider != "xyq_cli":
        raise ValueError("请先在「模型与 API Key 设置 → 真人对口型」中启用小云雀 CLI。")
    prompt = custom_scene.strip() or EMOTION_PROMPTS[emotion]
    with tempfile.TemporaryDirectory(prefix="ugc_hook_gen_") as tmp:
        tmp_dir = Path(tmp)
        raw_out = tmp_dir / "raw_hook.mp4"
        # Pass use_native_audio=True so no reference audio is uploaded; pure silent reaction clip.
        rendered = request_lipsync(
            cfg,
            audio=tmp_dir / "unused.mp3",
            source=actor_source,
            prompt=prompt,
            duration_sec=4.0,
            output_path=raw_out,
            usage=Usage(),
            spoken_text="",
            use_native_audio=True,
        )
        normalized = tmp_dir / "clean_4s.mp4"
        normalize_clip_to_portrait(rendered, normalized, 120, hold_last_frame=True)
        return save_hook_clip_from_path(normalized, emotion, label=label or emotion)
