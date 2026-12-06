"""Local CleanBoost sample recordings for the Studio and offline acceptance test."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app import paths

from .media import ffmpeg

INK, SKY, MINT = "#152350", "#A9C5FF", "#81F2CF"


def recording(path: Path, portrait: bool) -> Path:
    """Synthetic app screens with distinct backgrounds for cut detection."""
    width, height = (720, 1280) if portrait else (1280, 720)
    background, foreground = (INK, "white") if portrait else (MINT, INK)
    screen = Image.new("RGB", (width, height), background)
    draw = ImageDraw.Draw(screen)
    font = paths.resource_directory("fonts") / "BeVietnamPro-Bold.ttf"

    def label(x, y, text, size, color=foreground, align="mm"):
        face = (
            ImageFont.truetype(font, size)
            if font.is_file()
            else ImageFont.load_default(size)
        )
        draw.text((x, y), text, color, face, anchor=align)

    for x, h in ((68, 23), (84, 32), (100, 40)):
        draw.rounded_rectangle((x, 110 - h, x + 10, 110), 5, MINT if portrait else INK)
    label(128, 91, "CleanBoost", 38, align="lm")
    label(width - 70, 91, "DEMO DATA", 23, align="rm")
    if portrait:
        draw.ellipse((132, 200, 588, 656), outline="#304578", width=30)
        draw.arc((132, 200, 588, 656), -90, 252, fill="#FF876D", width=30)
        label(368, 386, "95%", 87)
        label(360, 494, "STORAGE USED", 28, SKY)
        draw.rounded_rectangle((70, 720, 650, 835), 30, "#26386A")
        label(104, 776, "Duplicate photos", 32, align="lm")
        label(616, 776, "6.4 GB", 32, MINT, align="rm")
        # Leave y=900..990 free for the burned-in TikTok captions.
        draw.rounded_rectangle((90, 1065, 630, 1165), 50, MINT)
        label(360, 1114, "Clear duplicates", 36, INK)
    else:
        draw.ellipse((195, 221, 539, 565), INK)
        draw.line(((274, 393), (339, 452), (460, 335)), MINT, 30, joint="curve")
        # Keep the result above split-screen captions.
        label(632, 190, "CLEANUP COMPLETE", 32, align="lm")
        label(622, 276, "6.4 GB", 95, align="lm")
        label(632, 508, "of space freed", 45, align="lm")

    still = path.with_suffix(".png")
    screen.save(still)
    # A short, gently moving recording forces the composer to loop material.
    zoom = (
        "zoompan=z='1.025-0.025*cos(2*PI*on/72)':"
        f"x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=72:s={width}x{height}:fps=24"
    )
    ffmpeg(
        "-i",
        still,
        "-vf",
        zoom,
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        path,
    )
    return path


def demo_clips(directory: Path) -> list[str]:
    return [
        str(recording(directory / "phone.mp4", True)),
        str(recording(directory / "tablet.mp4", False)),
    ]
