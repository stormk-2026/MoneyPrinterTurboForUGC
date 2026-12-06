"""Render real, mixed-orientation MP4s and independently inspect their streams."""

import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path

import pytest
from PIL import Image, ImageColor

from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc.demo import INK, MINT, recording
from app.services.ugc.media import ffmpeg, ffprobe
from app.services.ugc.pipeline import UGCPipeline

STAGES = {"script", "tts", "hook", "compose", "subtitles", "mix", "report"}


def check_cuts(path, switch, total_frames, tmp_path):
    """Check the speech cut, both sides of the body split, and the final frame."""
    cut = round(switch * 30)
    split = cut + (total_frames - cut) // 2
    frames = (cut - 1, cut, split - 1, split + 1, total_frames - 1)
    select = "+".join(f"eq(n,{n})" for n in frames)
    ffmpeg(
        "-i",
        path,
        "-vf",
        f"select='{select}',scale=108:192",
        "-fps_mode",
        "vfr",
        tmp_path / f"{path.stem}-%d.png",
    )

    def matches(i, color):
        with Image.open(tmp_path / f"{path.stem}-{i}.png") as frame:
            # Sample the clear margin at mid-height in both layouts.
            rgb = frame.getpixel((9, 96))
        return max(abs(a - b) for a, b in zip(rgb, ImageColor.getrgb(color))) < 25

    assert not matches(1, INK), "Product is already visible before the cut"
    assert matches(2, INK), "Portrait recording missing at the cut"
    assert matches(3, INK) and matches(4, MINT), "Product clips are out of sequence"
    assert matches(5, MINT), "Landscape recording missing at the end"
    return cut / 30


def test_mixed_recordings_two_variants(tmp_path):
    clips = [
        recording(tmp_path / "phone [1].mp4", True),
        recording(tmp_path / "tablet's demo.mp4", False),
    ]
    for path, size in zip(clips, [(720, 1280), (1280, 720)]):
        video = ffprobe("-select_streams", "v:0", "-show_streams", path)["streams"][0]
        assert (video["width"], video["height"]) == size
    req = UGCTaskRequest(
        product_name="CleanBoost",
        pain_point="Out of space again?",
        product_clips=list(map(str, clips)),
        batch_count=2,
        dry_run=True,
    )
    pipeline = (
        UGCPipeline()
        if os.getenv("UGC_SAVE_TEST_OUTPUT") == "1"
        else UGCPipeline(root=tmp_path / "ugc_tasks")
    )
    result = pipeline.run(req)
    assert result.status == "completed", result.error
    folder = Path(result.cost_report_path).parent
    report = json.loads((folder / "cost_report.json").read_text(encoding="utf-8"))
    assert report["task_id"] == result.task_id
    assert report["result"] == result.model_dump(mode="json")
    assert report["dry_run"] is True
    assert report["total_cost_usd_est"] == result.total_cost_usd_est == 0
    assert report["total_elapsed_sec"] > 0
    assert (
        set(report["stage_timings_sec"]) == set(report["stage_cost_usd_est"]) == STAGES
    )
    assert len(report["variants"]) == len(result.variants) == 2
    assert (
        json.loads((folder / "script.json").read_text(encoding="utf-8"))
        == result.script.model_dump()
    )
    assert not (folder / "tmp").exists()
    print(f"\ntask={result.task_id} cost=$0.00 elapsed={result.total_elapsed_sec:.2f}s")
    hashes = set()
    for v, bill in zip(result.variants, report["variants"]):
        path = Path(v.video_path)
        assert path.parent == folder and path.stat().st_size > 0
        assert bill["variant_index"] == v.variant_index
        assert bill["cost_usd_est"] == v.cost_usd_est == 0
        assert set(v.stage_timings_sec) == set(bill["stage_cost_usd_est"]) == STAGES
        assert all(t > 0 for t in v.stage_timings_sec.values())
        with path.open("rb") as f:
            digest = hashlib.file_digest(f, "md5").hexdigest()
        assert digest == v.file_md5
        hashes.add(digest)
        probe = ffprobe("-show_streams", "-show_format", path)
        assert probe["format"]["tags"]["comment"] == "ugc_" + v.dedup_recipe.unique_seed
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
        v_sec, a_sec = float(video["duration"]), float(audio["duration"])
        delta = abs(v_sec - a_sec)
        assert delta < 0.35
        switch = v.hook_duration_sec + 0.120
        target = switch + v.body_cta_duration_sec
        assert a_sec == pytest.approx(target, abs=0.035)
        assert v_sec == pytest.approx(target, abs=0.035)
        cut = check_cuts(path, switch, int(video["nb_frames"]), tmp_path)
        print(
            f"{path.name} 1080x1920 30fps h264/yuv420p aac/44100/stereo "
            f"video={v_sec:.6f}s audio={a_sec:.6f}s diff={delta:.6f}s "
            f"cut={cut:.3f}s target={switch:.3f}s md5={digest}"
        )
    assert len(hashes) == 2
