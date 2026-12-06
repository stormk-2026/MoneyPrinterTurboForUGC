"""Exercise both continuous layouts with real portrait and landscape footage."""

import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image, ImageColor

from app import paths
from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc.demo import INK, MINT, demo_clips
from app.services.ugc.media import ffmpeg, ffprobe
from app.services.ugc.pipeline import UGCPipeline


def near(rgb, color, tolerance=26):
    return max(abs(a - b) for a, b in zip(rgb, ImageColor.getrgb(color))) < tolerance


def check_geometry(frame, split, background):
    sample = frame.getpixel
    if split:
        assert near(sample((817, 1185)), background)
        for x in (100, 540, 980):
            for y in range(766, 770):
                assert near(sample((x, y)), "#141923")
        face = (440, 215, 645, 410)
    else:
        assert near(sample((965, 965)), background)
        # Check each edge of the 340 x 540 overlay at (48,150).
        for point in ((49, 420), (386, 420), (218, 151), (218, 688)):
            assert near(sample(point), "#ffffff")
        if background == INK:
            # Inside the bounding box but outside the top-left rounded corner.
            assert near(sample((50, 152)), INK)
        face = (140, 293, 305, 435)
    # Ensure the demo actor is still onscreen after the voice hook ends.
    x1, y1, x2, y2 = face
    assert (
        sum(
            near(sample((x, y)), "#d9805d")
            for y in range(y1, y2, 8)
            for x in range(x1, x2, 8)
        )
        > 25
    )


def check_frames(path, count, layout, tmp_path):
    split = layout == "split_screen"
    frames = (0, count // 2 - 1, count // 2 + 1, count - 1)
    select = "+".join(f"eq(n,{n})" for n in frames)
    ffmpeg(
        "-i",
        path,
        "-vf",
        f"select='{select}'",
        "-fps_mode",
        "vfr",
        tmp_path / f"{path.stem}-%d.png",
    )
    for i, color in enumerate((INK, INK, MINT, MINT), start=1):
        with Image.open(tmp_path / f"{path.stem}-{i}.png") as frame:
            check_geometry(frame, split, color)
            if i == 1:
                # Check the actual burned-in highlight, including its vertical offset.
                bottom = 1920 - (520 if split else 460)
                yellow = [
                    y
                    for y in range(1280, 1500, 3)
                    for x in range(110, 930, 3)
                    if near(frame.getpixel((x, y)), "#ffe600", 42)
                ]
                assert yellow and bottom - 45 <= max(yellow) <= bottom + 5


@pytest.mark.parametrize("layout", ["split_screen", "pip_reaction"])
def test_continuous_layout(tmp_path, monkeypatch, layout):
    root = (
        paths.storage_root() if os.getenv("UGC_SAVE_TEST_OUTPUT") == "1" else tmp_path
    )
    pipeline = UGCPipeline(root=root / "ugc_tasks")
    # A new home prevents personal actors and local credentials entering the demo.
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    clips = demo_clips(tmp_path)
    for path, size in zip(clips, [(720, 1280), (1280, 720)], strict=True):
        video = ffprobe("-select_streams", "v:0", "-show_streams", path)["streams"][0]
        assert (video["width"], video["height"]) == size
    result = pipeline.run(
        UGCTaskRequest(
            product_name="CleanBoost",
            pain_point="Out of space again?",
            hook_mode="ai_talking_actor",
            layout_mode=layout,
            product_clips=clips,
            dry_run=True,
            batch_count=2,
        )
    )
    assert result.status == "completed", result.error
    assert len(result.variants) == 2
    ledger = Path(result.cost_report_path)
    assert not (ledger.parent / "tmp").exists()
    report = json.loads(ledger.read_text(encoding="utf-8"))
    assert report["layout_mode"] == layout
    assert report["talking_actor_fallback"] is True
    assert report["total_cost_usd_est"] == 0
    print(
        f"\n{layout} task={result.task_id} cost=$0.00 elapsed={result.total_elapsed_sec:.2f}s"
    )

    hashes = set()
    for variant in result.variants:
        path = Path(variant.video_path)
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "md5").hexdigest()
        assert digest == variant.file_md5 and digest not in hashes
        hashes.add(digest)
        probe = ffprobe("-show_streams", "-show_format", path)
        assert (
            probe["format"]["tags"]["comment"]
            == "ugc_" + variant.dedup_recipe.unique_seed
        )
        (video,) = [s for s in probe["streams"] if s["codec_type"] == "video"]
        (audio,) = [s for s in probe["streams"] if s["codec_type"] == "audio"]
        assert (video["width"], video["height"]) == (1080, 1920)
        assert (
            video["codec_name"],
            video["pix_fmt"],
            video["sample_aspect_ratio"],
        ) == ("h264", "yuv420p", "1:1")
        assert (
            Fraction(video["r_frame_rate"]) == Fraction(video["avg_frame_rate"]) == 30
        )
        assert (audio["codec_name"], audio["sample_rate"], audio["channels"]) == (
            "aac",
            "44100",
            2,
        )
        target = variant.hook_duration_sec + 0.120 + variant.body_cta_duration_sec
        count = int(video["nb_frames"])
        assert count == round(target * 30)
        # H.264 packets arrive in decode order. Check every presentation
        # timestamp since an average of 30 fps alone could conceal dropped frames.
        packets = ffprobe("-select_streams", "v:0", "-show_entries", "packet=pts", path)
        pts = sorted(p["pts"] for p in packets["packets"])
        tick = Fraction(video["time_base"])
        assert [timestamp * tick * 30 for timestamp in pts] == list(range(count))
        vd, ad = float(video["duration"]), float(audio["duration"])
        assert vd == pytest.approx(target, abs=1 / 30)
        assert ad == pytest.approx(target, abs=0.035)
        assert abs(vd - ad) < 0.35
        check_frames(path, count, layout, tmp_path)
        print(
            f"{path.name} 1080x1920 30fps h264/yuv420p aac/44100/stereo "
            f"video={vd:.6f}s audio={ad:.6f}s diff={abs(vd - ad):.6f}s "
            f"geometry=PASS md5={digest}"
        )
