"""CFR portrait intermediates, three frame-aligned layouts and final audio mix."""

from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.models.ugc_schema import DedupRecipe, LayoutMode, UGCTaskRequest

from .media import ffmpeg, ffprobe
from .tts_align import VoiceTrack

FPS = 30
_PORTRAIT = 9 / 16
_ENCODE = ("-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), "-fps_mode", "cfr")
# A renamed HLS playlist or concat script must not fetch URLs or local files.
_VIDEO_INPUT = ("-protocol_whitelist", "file", "-format_whitelist", "mov,matroska")


def display_ratio(source: Path) -> float:
    data = ffprobe(
        *_VIDEO_INPUT,
        "-select_streams",
        "V:0",
        # ffprobe 4.4 can return rotation for the selected stream, but does
        # not accept stream_side_data as a named -show_entries section.
        "-show_streams",
        Path(source).resolve(),
    )
    if not data["streams"]:
        raise ValueError("No video stream found in recording.")
    stream = data["streams"][0]
    ratio = stream["width"] / stream["height"]
    sar = stream.get("sample_aspect_ratio")
    if sar and sar not in ("N/A", "0:1"):
        num, den = map(int, sar.split(":"))
        ratio *= num / den
    # FFmpeg autorotates before running the filter graph.
    rotation = next(
        (d["rotation"] for d in stream.get("side_data_list", []) if "rotation" in d),
        stream.get("tags", {}).get("rotate", 0),
    )
    try:
        rotated = float(rotation) % 180 == 90
    except (TypeError, ValueError):
        rotated = False
    if rotated:
        ratio = 1 / ratio
    return ratio


def _even(n: float) -> int:
    return max(2, 2 * round(n / 2))


def normalize_clip_to_portrait(
    source: Path,
    output_path: Path,
    frames: int,
    speed: float = 1.0,
    *,
    hold_last_frame: bool = False,
    split_panel: bool = False,
) -> Path:
    """Loop short sources and render exactly the allocated number of frames."""
    if frames <= 0 or speed <= 0:
        raise ValueError("Frame count and speed must be positive.")
    source = Path(source).resolve()
    output_path = Path(output_path)
    ratio = display_ratio(source)
    # A talking hook has no mouth motion during the 120 ms pause. Extend
    # its last frame instead of replaying the first syllable of the clip.
    tail = ",tpad=stop_mode=clone:stop=-1" if hold_last_frame else ""
    timeline = (
        f"[0:V:0]setpts=(PTS-STARTPTS)/{speed},fps={FPS}{tail},trim=end_frame={frames}"
    )
    if not split_panel and abs(ratio / _PORTRAIT - 1) <= 0.03:
        w = _even(max(1080, 1920 * ratio))
        h = _even(max(1920, 1080 / ratio))
        graph = f"{timeline},scale={w}:{h},setsar=1,crop=1080:1920[v]"
    else:
        # Fit the actual recording to its final display area before padding
        # to the common concat format. Fitting an already blurred portrait
        # inside the split panel would make landscape recordings illegible.
        height, usable = (1152, 1100) if split_panel else (1920, 1760)
        target = 1080 / height
        w = _even(min(1040, usable * ratio))
        h = _even(min(usable, 1040 / ratio))
        pad = ",pad=1080:1920:0:384" if split_panel else ""
        # Crop the central region before upscaling the background to avoid a
        # huge intermediate buffer for ultra-wide screen recordings.
        graph = (
            f"{timeline},split[bg][fg];"
            f"[bg]crop=iw*{min(1, target / ratio)}:ih*{min(1, ratio / target)},"
            f"scale=1080:{height},setsar=1,boxblur=20:5[blurred];"
            f"[fg]scale={w}:{h},setsar=1[screen];"
            f"[blurred][screen]overlay=(W-w)/2:(H-h)/2{pad},setsar=1[v]"
        )
    ffmpeg(
        *_VIDEO_INPUT,
        *([] if hold_last_frame else ["-stream_loop", "-1"]),
        "-an",
        "-sn",
        "-dn",
        "-i",
        source,
        "-filter_complex",
        graph,
        "-map",
        "[v]",
        "-an",
        "-frames:v",
        str(frames),
        *_ENCODE,
        "-preset",
        "ultrafast",
        "-crf",
        "17",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        output_path.resolve(),
    )
    return output_path


def compose_body(
    clips: Sequence[str | Path],
    recipe: DedupRecipe,
    frames: int,
    output_path: Path,
    *,
    layout_mode: LayoutMode = "hook_then_demo",
) -> Path:
    """Divide the measured voice duration on the 30 fps frame grid."""
    if not 1 <= len(clips) <= 5 or frames < len(clips):
        raise ValueError("Expected 1-5 clips and at least one frame per clip.")
    split_panel = layout_mode == "split_screen"
    if len(clips) == 1:
        return normalize_clip_to_portrait(
            Path(clips[0]),
            output_path,
            frames,
            recipe.product_speed,
            split_panel=split_panel,
        )
    # Use only generated filenames in the concat manifest. Explicit durations
    # prevent rounding drift in case an MP4 reports milliseconds instead of ticks.
    folder = output_path.parent / "parts"
    folder.mkdir(exist_ok=True)
    entries = []
    base, extra = divmod(frames, len(clips))
    for i, clip in enumerate(clips):
        count = base + int(i < extra)
        part = normalize_clip_to_portrait(
            Path(clip),
            folder / f"part-{i}.mp4",
            count,
            recipe.product_speed,
            split_panel=split_panel,
        )
        entries.append(f"file {part.name}\nduration {count / FPS:.9f}\n")
    manifest = folder / "clips.txt"
    manifest.write_text("".join(entries), encoding="utf-8")
    ffmpeg(
        "-f",
        "concat",
        "-safe",
        "1",
        "-i",
        manifest.resolve(),
        "-c:v",
        "copy",
        "-an",
        output_path.resolve(),
    )
    return output_path


def _picture(layout: LayoutMode, recipe: DedupRecipe) -> str:
    """Apply variation before placing borders and captions in fixed coordinates."""
    zoom = 1 / (1 - recipe.crop_offset_pct)
    tone = f"setsar=1,eq=brightness={recipe.brightness_delta}:contrast={recipe.contrast_delta}"

    def grade(height: int) -> str:
        return f"scale=-2:{_even(height * zoom)},crop=1080:{height},{tone}"

    if layout == "hook_then_demo":
        return f"[0:v:0][1:v:0]concat=n=2:v=1:a=0,setpts=N/(30*TB),{grade(1920)}"
    if layout == "split_screen":
        # Keep the entire actor in view even if their face is high in the
        # portrait. Only the soft background is cropped to the wide panel.
        return (
            "[0:v:0]split[back][front];"
            "[back]crop=1080:768,boxblur=20:5[soft];"
            "[front]scale=-2:768,setsar=1[actor];"
            f"[soft][actor]overlay=(W-w)/2:0,{grade(768)}[upper];"
            f"[1:v:0]crop=1080:1152:0:384,{grade(1152)}[lower];"
            "[upper][lower]vstack=inputs=2:shortest=1,"
            "drawbox=x=0:y=766:w=iw:h=4:color=0x141923:t=fill"
        )
    if layout != "pip_reaction":
        raise ValueError("Unsupported UGC layout.")

    # Calculate two masks once. FFmpeg repeats their single frames during
    # overlay/alphamerge. Concentric 26px and 22px corners leave a 4px rim.
    distance = "hypot(max(abs(X-169.5)-144,0),max(abs(Y-269.5)-244,0))"
    still = "color=white:s=340x540:r=30,trim=end_frame=1"
    return (
        f"[1:v:0]{grade(1920)}[demo];"
        f"[0:v:0]scale={_even(340 * zoom)}:-2,crop=340:540,{tone}[face];"
        f"{still},format=yuva420p,geq=lum=235:cb=128:cr=128:"
        f"a='255*clip(26.5-{distance},0,1)'[rim];"
        f"{still},format=gray,geq=lum='255*clip(22.5-{distance},0,1)'[mask];"
        "[face][mask]alphamerge[actor];"
        "[demo][rim]overlay=48:150[framed];"
        "[framed][actor]overlay=48:150:shortest=1"
    )


def mix(
    hook: Path,
    body: Path,
    voice: VoiceTrack,
    recipe: DedupRecipe,
    request: UGCTaskRequest,
    subtitles: Path | None,
    output_path: Path,
) -> Path:
    """Compose on the 30 fps frame grid, then burn captions and mix audio."""
    total = (voice.visual_switch_ms + voice.body_cta_duration_ms) / 1000
    inputs = [
        "-i",
        hook.resolve(),
        "-i",
        body.resolve(),
        "-i",
        voice.full_voice.resolve(),
    ]
    picture = _picture(request.layout_mode, recipe)
    sound = "[2:a:0]anull[a]"
    if request.bgm_enabled and request.bgm_volume > 0 and recipe.bgm_file:
        inputs.extend(["-stream_loop", "-1", "-i", Path(recipe.bgm_file).resolve()])
        sound = (
            f"[3:a:0]asetpts=N/SR/TB,atrim=duration={total},volume={request.bgm_volume},"
            f"afade=t=out:st={max(0, total - 0.5):.3f}:d=0.5[bgm];"
            "[2:a:0][bgm]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95:level=0:latency=1[a]"
        )

    def render(video: str, cwd: Path | None = None):
        ffmpeg(
            *inputs,
            "-filter_complex",
            f"{video}[v];{sound}",
            "-map",
            "[v]",
            "-map",
            "[a]",
            *_ENCODE,
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-metadata",
            f"comment=ugc_{recipe.unique_seed}",
            "-movflags",
            "+faststart",
            output_path.resolve(),
            cwd=cwd,
        )

    if request.subtitle_enabled and subtitles is not None:
        # Only a safe generated basename enters the FFmpeg filter language.
        # The working directory can contain spaces, quotes, brackets or colons.
        with NamedTemporaryFile(dir=subtitles.parent, suffix=".ass", delete=False) as f:
            alias = Path(f.name)
            f.write(subtitles.read_bytes())
        try:
            render(f"{picture},ass={alias.name}:fontsdir=fonts", alias.parent)
        finally:
            alias.unlink()
    else:
        render(picture)
    return output_path
