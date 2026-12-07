"""Single-line ASS captions with customizable styles, presets, and batch rotation."""

import shutil
import unicodedata
from pathlib import Path

from PIL import ImageFont

from app import paths
from app.models.ugc_schema import LayoutMode, SubtitleStyle, WordTimestamp

_DEFAULT_SIZE = 80
_FONT_SUFFIXES = {".ttf", ".ttc", ".otf"}

SUBTITLE_PRESET_LABELS = {
    "default": "默认 · TikTok 黄高亮",
    "auto_rotate": "批量自动轮换（多条不同字幕风格，投流去重推荐）",
    "tiktok_yellow": "TikTok 爆款黄高亮",
    "neon_green": "荧光绿吸睛高亮",
    "coral_pop": "珊瑚粉高情绪高亮",
    "dark_box": "半透明黑底白字（Reels / Shorts 风）",
    "white_box": "原生白底黑字条（TikTok 贴纸风）",
    "custom": "完全自定义",
}

SUBTITLE_POSITION_LABELS = {
    "lower_third": "中下黄金位（默认，避开底部按钮）",
    "bottom": "偏底部",
    "center": "屏幕居中",
    "top": "偏顶部",
    "custom": "自定义垂直位置",
}

SUBTITLE_ANIMATION_LABELS = {
    "pop": "轻弹放大（默认 108%）",
    "strong_pop": "强弹跳放大（116%）",
    "none": "无缩放动效（纯变色）",
}

PRESET_DEFINITIONS: dict[str, dict] = {
    "default": {
        "text_color": "#FFFFFF",
        "highlight_color": "#FFE600",
        "stroke_color": "#000000",
        "stroke_width": 5.0,
        "background_enabled": False,
        "background_color": "#000000",
        "background_opacity": 0.75,
        "animation": "pop",
    },
    "tiktok_yellow": {
        "text_color": "#FFFFFF",
        "highlight_color": "#FFE600",
        "stroke_color": "#000000",
        "stroke_width": 5.0,
        "background_enabled": False,
        "background_color": "#000000",
        "background_opacity": 0.75,
        "animation": "pop",
    },
    "neon_green": {
        "text_color": "#FFFFFF",
        "highlight_color": "#39FF14",
        "stroke_color": "#000000",
        "stroke_width": 6.0,
        "background_enabled": False,
        "background_color": "#000000",
        "background_opacity": 0.75,
        "animation": "strong_pop",
    },
    "coral_pop": {
        "text_color": "#FFFFFF",
        "highlight_color": "#FF4D8D",
        "stroke_color": "#1A0A14",
        "stroke_width": 5.5,
        "background_enabled": False,
        "background_color": "#000000",
        "background_opacity": 0.75,
        "animation": "strong_pop",
    },
    "dark_box": {
        "text_color": "#FFFFFF",
        "highlight_color": "#FFE600",
        "stroke_color": "#000000",
        "stroke_width": 0.0,
        "background_enabled": True,
        "background_color": "#000000",
        "background_opacity": 0.72,
        "animation": "pop",
    },
    "white_box": {
        "text_color": "#111111",
        "highlight_color": "#FF2D55",
        "stroke_color": "#FFFFFF",
        "stroke_width": 0.0,
        "background_enabled": True,
        "background_color": "#FFFFFF",
        "background_opacity": 0.92,
        "animation": "pop",
    },
}

ROTATION_PRESETS = (
    "tiktok_yellow",
    "neon_green",
    "dark_box",
    "coral_pop",
    "white_box",
)
_ROTATION_MARGIN_OFFSETS = (0, 24, -24, 16, -16)

_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{family},{size},{primary},{secondary},{outline_color},{back_color},-1,0,0,0,100,100,0,0,{border_style},{outline},{shadow},{alignment},110,150,{margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def available_subtitle_fonts() -> list[str]:
    """List bundled font filenames under resource/fonts/."""
    source = paths.resource_directory("fonts")
    if not source.is_dir():
        return []
    return sorted(
        item.name
        for item in source.iterdir()
        if item.is_file() and item.suffix.lower() in _FONT_SUFFIXES
    )


def resolve_subtitle_style(
    style: SubtitleStyle | None,
    variant_index: int = 1,
    *,
    rotation_offset: int = 0,
) -> tuple[SubtitleStyle, str]:
    """Resolve presets and batch rotation into concrete styling parameters."""
    base = style or SubtitleStyle()
    if base.preset == "custom":
        return base, "custom"
    if base.preset == "auto_rotate":
        slot = (max(1, variant_index) - 1 + rotation_offset) % len(ROTATION_PRESETS)
        chosen = ROTATION_PRESETS[slot]
        resolved = base.model_copy(
            update={**PRESET_DEFINITIONS[chosen], "preset": chosen}
        )
        return resolved, chosen
    preset_values = PRESET_DEFINITIONS.get(base.preset, PRESET_DEFINITIONS["default"])
    resolved = base.model_copy(update=preset_values)
    return resolved, base.preset


def _hex_to_ass_bgr(color: str) -> str:
    raw = color.lstrip("#").upper()
    return f"{raw[4:6]}{raw[2:4]}{raw[0:2]}"


def _hex_to_ass_abgr(color: str, opacity: float = 1.0) -> str:
    alpha = max(0, min(255, round((1.0 - opacity) * 255)))
    return f"&H{alpha:02X}{_hex_to_ass_bgr(color)}"


def _fmt_num(value: float) -> str:
    rounded = round(value, 2)
    return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"


def _font(dest: Path, language: str, font_name: str, font_size: int):
    dest.mkdir(parents=True, exist_ok=True)
    source = paths.resource_directory("fonts")
    candidates: list[str] = []
    if font_name and Path(font_name).name == font_name:
        candidates.append(font_name)
    preferred = (
        ("MicrosoftYaHeiBold.ttc", "STHeitiMedium.ttc")
        if language == "ja"
        else ("BeVietnamPro-Bold.ttf", "MicrosoftYaHeiBold.ttc")
    )
    for name in preferred:
        if name not in candidates:
            candidates.append(name)
    for name in candidates:
        file = source / name
        if file.is_file():
            try:
                font = ImageFont.truetype(file, font_size)
                shutil.copyfile(file, dest / name)
                return font.getname()[0], font
            except OSError:
                continue
    for name in ("Arial Bold.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(name, font_size)
            return font.getname()[0], font
        except OSError:
            continue
    # Leave font resolution to libass and budget one em per character.
    return "Arial", None


def _safe_text(word: str) -> str:
    # Use literal lookalikes for ASS controls, including \N forced newlines.
    word = unicodedata.normalize("NFC", " ".join(word.split()))
    return word.translate(str.maketrans({"\\": "＼", "{": "｛", "}": "｝", "\0": ""}))


def _fits(
    text: str,
    font,
    *,
    font_size: int,
    max_width: float,
    highlight_boost: float,
) -> bool:
    if len(text) > 18:
        return False

    # Some Latin fonts report only half an em for missing CJK glyphs. Libass
    # substitutes a full-width glyph, so include that width even in mixed text.
    def width(chunk):
        return sum(
            font_size
            if font is None or unicodedata.east_asian_width(c) in "WF"
            else font.getlength(c)
            for c in chunk
        )

    # Only one word is enlarged at a time. Reserve space for the widest
    # highlight without needlessly isolating names such as "CleanBoost".
    widths = [width(word) for word in text.split(" ")]
    return (
        sum(widths)
        + width(" ") * (len(widths) - 1)
        + max(widths) * highlight_boost
        <= max_width
    )


def _split_long(
    words: list[WordTimestamp],
    font,
    *,
    font_size: int,
    max_width: float,
    highlight_boost: float,
    uppercase: bool,
) -> list[WordTimestamp]:
    """Split only if an individual word exceeds the line budget."""
    parts = []
    for word in words:
        text = _safe_text(word.word)
        if uppercase:
            text = text.upper()
        begin = 0
        span = word.end_ms - word.start_ms
        while begin < len(text):
            end = min(len(text), begin + 18)
            while end > begin + 1 and not _fits(
                text[begin:end],
                font,
                font_size=font_size,
                max_width=max_width,
                highlight_boost=highlight_boost,
            ):
                end -= 1
            start_ms = word.start_ms + begin * span // len(text)
            end_ms = word.start_ms + end * span // len(text)
            if end_ms > start_ms and text[begin:end].strip():
                parts.append(
                    WordTimestamp(
                        word=text[begin:end], start_ms=start_ms, end_ms=end_ms
                    )
                )
            begin = end
    return parts


def _pages(
    words: list[WordTimestamp],
    sep: str,
    font,
    *,
    font_size: int,
    max_width: float,
    highlight_boost: float,
    uppercase: bool,
):
    words = _split_long(
        words,
        font,
        font_size=font_size,
        max_width=max_width,
        highlight_boost=highlight_boost,
        uppercase=uppercase,
    )
    # Optimize the entire segment. Greedily taking four words can leave one
    # orphan. Prefer minimal singletons, then groups closest to three words.
    costs = [(0, 0)] * (len(words) + 1)
    stops = [0] * len(words)
    for i in reversed(range(len(words))):
        choices = []
        for n in range(1, min(4, len(words) - i) + 1):
            line = sep.join(w.word for w in words[i : i + n])
            if n > 1 and not _fits(
                line,
                font,
                font_size=font_size,
                max_width=max_width,
                highlight_boost=highlight_boost,
            ):
                break
            singles, penalty = costs[i + n]
            choices.append(((singles + (n == 1), penalty + abs(3 - n)), i + n))
        costs[i], stops[i] = min(choices)
    i = 0
    while i < len(words):
        yield words[i : stops[i]]
        i = stops[i]


def _time(ms: int) -> str:
    sec, cs = divmod((ms + 5) // 10, 100)
    minutes, sec = divmod(sec, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{sec:02}.{cs:02}"


def _placement(
    style: SubtitleStyle, layout_mode: LayoutMode, *, margin_jitter: int = 0
) -> tuple[int, int]:
    if style.position == "center":
        return 5, max(0, margin_jitter)
    if style.position == "top":
        return 8, max(80, 260 + margin_jitter)
    if style.position == "bottom":
        return 2, max(120, 260 + margin_jitter)
    if style.position == "custom":
        margin = round(1920 * (1.0 - style.custom_position_pct / 100.0))
        return 2, max(80, min(1760, margin + margin_jitter))
    # lower_third: keep split captions below the face in the upper lower safe area.
    base = 520 if layout_mode == "split_screen" else 460
    return 2, max(120, base + margin_jitter)


def write_ass(
    words: list[WordTimestamp],
    output_path: Path,
    language: str = "en",
    switch_ms: int | None = None,
    *,
    layout_mode: LayoutMode = "hook_then_demo",
    style: SubtitleStyle | None = None,
    variant_index: int = 1,
    rotation_offset: int = 0,
) -> Path:
    """Stage only the selected font beside the ASS file for libass fontsdir."""
    output_path = Path(output_path)
    auto_rotated = bool(style and style.preset == "auto_rotate")
    resolved, _ = resolve_subtitle_style(
        style, variant_index=variant_index, rotation_offset=rotation_offset
    )
    font_size = resolved.font_size
    family, font = _font(
        output_path.parent / "fonts", language, resolved.font_name, font_size
    )
    sep = "" if language == "ja" else " "

    scale_pct = {"none": 100, "pop": 108, "strong_pop": 116}[resolved.animation]
    highlight_boost = (scale_pct - 100) / 100.0

    if resolved.background_enabled:
        border_style = 3
        outline_px = 14.0
        shadow_px = 0.0
        outline_color = _hex_to_ass_abgr(
            resolved.background_color, resolved.background_opacity
        )
        back_color = "&H00000000"
    else:
        border_style = 1
        outline_px = resolved.stroke_width
        shadow_px = 2.0
        outline_color = _hex_to_ass_abgr(resolved.stroke_color, 1.0)
        back_color = "&H80000000"

    margin_jitter = (
        _ROTATION_MARGIN_OFFSETS[
            (max(1, variant_index) - 1 + rotation_offset) % len(_ROTATION_MARGIN_OFFSETS)
        ]
        if auto_rotated
        else 0
    )
    alignment, margin = _placement(resolved, layout_mode, margin_jitter=margin_jitter)
    max_width = max(420.0, 1080.0 - 2 * (150 + outline_px + shadow_px))

    normal_tag = (
        rf"{{\c&H{_hex_to_ass_bgr(resolved.text_color)}&}}{{\fscx100\fscy100}}"
    )
    active_tag = (
        rf"{{\c&H{_hex_to_ass_bgr(resolved.highlight_color)}&}}"
        rf"{{\fscx{scale_pct}\fscy{scale_pct}}}"
    )

    lines = [
        _HEADER.format(
            family=family,
            size=font_size,
            primary=_hex_to_ass_abgr(resolved.text_color, 1.0),
            secondary=_hex_to_ass_abgr(resolved.highlight_color, 1.0),
            outline_color=outline_color,
            back_color=back_color,
            border_style=border_style,
            outline=_fmt_num(outline_px),
            shadow=_fmt_num(shadow_px),
            alignment=alignment,
            margin=margin,
        )
    ]
    segments = [words]
    if switch_ms is not None:
        segments = [
            [w for w in words if w.start_ms < switch_ms],
            [w for w in words if w.start_ms >= switch_ms],
        ]
    uppercase = resolved.uppercase and language != "ja"
    for segment in segments:
        for page in _pages(
            segment,
            sep,
            font,
            font_size=font_size,
            max_width=max_width,
            highlight_boost=highlight_boost,
            uppercase=uppercase,
        ):
            for index, current in enumerate(page):
                start, end = _time(current.start_ms), _time(current.end_ms)
                if start == end:  # Shorter than ASS's centisecond resolution.
                    continue
                text = sep.join(
                    active_tag + w.word + normal_tag
                    if i == index
                    else normal_tag + w.word
                    for i, w in enumerate(page)
                )
                lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{text}\n")
    output_path.write_text("".join(lines), encoding="utf-8")
    return output_path
