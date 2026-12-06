"""One argument-list-only subprocess boundary for all UGC media work."""

import json
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import imageio_ffmpeg


def _run(args, cwd=None) -> str:
    cmd = [str(arg) for arg in args]
    return subprocess.run(
        cmd, cwd=cwd, check=True, capture_output=True, text=True, timeout=600
    ).stdout


@lru_cache(maxsize=1)
def ffmpeg_binary() -> str:
    """Prefer the native binary. Some minimal builds omit libass entirely."""
    bundled = Path(imageio_ffmpeg.__file__).parent / "binaries"
    # Upstream can set IMAGEIO_FFMPEG_EXE to the same minimal binary on PATH.
    for binary in (shutil.which("ffmpeg"), *sorted(bundled.glob("ffmpeg-*"))):
        if not binary:
            continue
        try:
            filters = _run([binary, "-hide_banner", "-filters"])
            encoders = _run([binary, "-hide_banner", "-encoders"])
        except (OSError, subprocess.CalledProcessError):
            continue
        if " ass " in filters and all(
            f" {codec} " in encoders for codec in ("libx264", "aac", "libmp3lame")
        ):
            return str(binary)
    raise RuntimeError("Install FFmpeg with libass, libx264, AAC and libmp3lame.")


def ffmpeg(*args, cwd=None) -> str:
    return _run(
        [ffmpeg_binary(), "-nostdin", "-hide_banner", "-v", "error", "-y", *args], cwd
    )


def ffprobe(*args) -> dict:
    return json.loads(_run(["ffprobe", "-v", "error", "-of", "json", *args]))


def verify_output(path: Path, expected_frames: int, voice_ms: int) -> tuple[float, str]:
    """Reject invalid final media before publishing even when FFmpeg exited cleanly."""
    from fractions import Fraction
    from hashlib import file_digest

    streams = ffprobe("-show_streams", path)["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), {})
    audio = next((s for s in streams if s["codec_type"] == "audio"), {})
    if not (
        (video.get("width"), video.get("height")) == (1080, 1920)
        and video.get("codec_name") == "h264"
        and video.get("pix_fmt") == "yuv420p"
        and video.get("sample_aspect_ratio") == "1:1"
        and Fraction(video.get("avg_frame_rate", "0")) == 30
        and int(video.get("nb_frames", 0)) == expected_frames
        and audio.get("codec_name") == "aac"
        and audio.get("sample_rate") == "44100"
        and audio.get("channels") == 2
    ):
        raise ValueError("Rendered MP4 failed the video or audio format check.")
    vd, ad = float(video["duration"]), float(audio["duration"])
    # Compare to the independent TTS clock as well as to each other. A
    # truncated pair of streams could otherwise pass the A/V check.
    if not (
        abs(vd - ad) < 0.25
        and abs(vd - voice_ms / 1000) <= 1 / 30
        and abs(ad - voice_ms / 1000) <= 0.035
    ):
        raise ValueError(
            f"Duration mismatch: video {vd}s, audio {ad}s, voice {voice_ms}ms."
        )
    with path.open("rb") as source:
        return vd, file_digest(source, "md5").hexdigest()
