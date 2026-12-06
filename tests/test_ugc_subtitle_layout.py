import re
from itertools import groupby

from PIL import ImageFont

from app.models.ugc_schema import SubtitleStyle, WordTimestamp
from app.services.ugc.subtitle_tiktok import (
    ROTATION_PRESETS,
    available_subtitle_fonts,
    resolve_subtitle_style,
    write_ass,
)


def timestamps(tokens):
    return [
        WordTimestamp(word=text, start_ms=500 * i, end_ms=500 * (i + 1))
        for i, text in enumerate(tokens)
    ]


def events(path):
    return [
        line.split(",", 9)
        for line in path.read_text().splitlines()
        if line.startswith("Dialogue:")
    ]


def visible(event):
    return re.sub(r"\{[^}]*\}", "", event[-1])


def test_pages_rebalance_and_respect_switch(tmp_path):
    tokens = ["I", "was", "so", "fed", "up", "I", "had", "to", "fix", "it"]
    path = write_ass(timestamps(tokens), tmp_path / "s.ass", switch_ms=2500)
    rows = events(path)
    pages = [line for line, _ in groupby(map(visible, rows))]
    assert len(rows) == len(tokens)
    assert all(2 <= len(line.split()) <= 4 and len(line) <= 18 for line in pages)
    assert " ".join(pages[:2]) == "I was so fed up"
    assert " ".join(pages[2:]) == "I had to fix it"
    assert rows[4][2] == rows[5][1] == "0:00:02.50"
    for token, row in zip(tokens, rows):
        assert row[-1].count(r"{\c&H00E6FF&}") == 1
        assert r"{\fscx108\fscy108}" + token + r"{\c&HFFFFFF&}" in row[-1]
    assert (tmp_path / "fonts" / "BeVietnamPro-Bold.ttf").is_file()
    style = next(s for s in path.read_text().splitlines() if s.startswith("Style:"))
    assert ",5,2,2,110,150,460," in style


def test_wide_words_stay_in_frame_without_dropping_letters(tmp_path):
    text = "W" * 32
    path = write_ass(timestamps([text]), tmp_path / "s.ass")
    lines = list(map(visible, events(path)))
    font = ImageFont.truetype(tmp_path / "fonts" / "BeVietnamPro-Bold.ttf", 80)
    assert "".join(lines) == text
    assert all(len(s) <= 18 and font.getlength(s) * 1.08 + 14 <= 780 for s in lines)


def test_japanese_keeps_natural_spacing_and_width(tmp_path):
    tokens = ["毎日", "困って", "いた", "ので", "試して", "みたよ"]
    path = write_ass(timestamps(tokens), tmp_path / "s.ass", language="ja")
    pages = [line for line, _ in groupby(map(visible, events(path)))]
    assert "".join(pages) == "".join(tokens)
    assert all(len(line) * 80 * 1.08 + 14 <= 780 for line in pages)
    assert (tmp_path / "fonts" / "MicrosoftYaHeiBold.ttc").is_file()


def test_untrusted_text_cannot_add_tags_or_line_breaks(tmp_path):
    path = write_ass(timestamps([r"{\an9}", "abc\nxyz", r"\N"]), tmp_path / "s.ass")
    contents = path.read_text()
    assert r"\an9" not in contents and r"\N" not in contents
    assert "abc xyz" in contents
    assert len(events(path)) == 3


def test_no_bundled_fonts(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.paths.resource_directory", lambda name: tmp_path / "missing"
    )
    path = write_ass(timestamps(["Hi", "there"]), tmp_path / "s.ass")
    assert len(events(path)) == 2
    assert (tmp_path / "fonts").is_dir()


def test_auto_rotate_produces_distinct_styles_across_variants(tmp_path):
    base = SubtitleStyle(preset="auto_rotate", font_size=74)
    styles = []
    presets = []
    for idx in range(1, 6):
        _, preset_name = resolve_subtitle_style(base, variant_index=idx)
        presets.append(preset_name)
        out = write_ass(
            timestamps(["Try", "this", "app"]),
            tmp_path / f"v{idx}" / "s.ass",
            style=base,
            variant_index=idx,
        )
        style_line = next(
            s for s in out.read_text().splitlines() if s.startswith("Style:")
        )
        styles.append(style_line)
    assert tuple(presets) == ROTATION_PRESETS
    assert len(set(styles)) == 5
    # dark_box (v3) and white_box (v5) use opaque box BorderStyle=3.
    assert ",3,14,0," in styles[2]
    assert ",3,14,0," in styles[4]


def test_custom_font_colors_box_position_and_uppercase(tmp_path):
    fonts = available_subtitle_fonts()
    assert "BeVietnamPro-Bold.ttf" in fonts
    chosen_font = "Charm-Bold.ttf" if "Charm-Bold.ttf" in fonts else fonts[0]

    custom = SubtitleStyle(
        preset="custom",
        font_name=chosen_font,
        font_size=64,
        position="center",
        text_color="#112233",
        highlight_color="#FF00AA",
        background_enabled=True,
        background_color="#FFFFFF",
        background_opacity=0.8,
        animation="strong_pop",
        uppercase=True,
    )
    out = write_ass(timestamps(["hello", "world"]), tmp_path / "custom.ass", style=custom)
    content = out.read_text()
    style_line = next(s for s in content.splitlines() if s.startswith("Style:"))
    assert ",64,&H00332211,&H00AA00FF,&H33FFFFFF,&H00000000," in style_line
    assert ",3,14,0,5," in style_line  # BorderStyle=3, Alignment=5 (center)
    assert (tmp_path / "fonts" / chosen_font).is_file()
    rows = events(out)
    assert r"{\c&HAA00FF&}{\fscx116\fscy116}HELLO" in rows[0][-1]

    # Custom vertical percentage & unsafe font traversal fallback.
    top_custom = SubtitleStyle(
        preset="custom",
        font_name="../escape.ttf",
        position="custom",
        custom_position_pct=25.0,
        animation="none",
    )
    out2 = write_ass(timestamps(["top", "note"]), tmp_path / "top" / "s.ass", style=top_custom)
    style2 = next(s for s in out2.read_text().splitlines() if s.startswith("Style:"))
    assert ",110,150,1440,1" in style2
    assert r"{\fscx100\fscy100}top" in events(out2)[0][-1]
    assert (tmp_path / "top" / "fonts" / "BeVietnamPro-Bold.ttf").is_file()
