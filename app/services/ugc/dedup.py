"""Bounded variation of timing, motion, grade and music across a batch."""

from pathlib import Path
from uuid import uuid4

from app.models.ugc_schema import DedupRecipe

# Rate, motion, crop ratio, brightness, contrast, footage speed.
_PROFILES = (
    (1.00, "zoom_in", 0.010, 0.002, 1.004, 1.15),
    (1.05, "pan_right", 0.015, -0.008, 1.012, 1.20),
    (0.98, "zoom_out", 0.012, 0.006, 0.992, 1.10),
    (1.08, "pan_left", 0.018, -0.004, 1.018, 1.25),
    (1.02, "zoom_in", 0.020, 0.010, 0.984, 1.18),
)


def generate_dedup_recipes(
    batch_count: int, bgm_dir: Path | None = None
) -> list[DedupRecipe]:
    if type(batch_count) is not int or not 1 <= batch_count <= 5:
        raise ValueError("batch_count must be an integer from 1 to 5")
    tracks = (
        sorted(
            file
            for file in Path(bgm_dir).glob("*")
            if file.is_file()
            and file.suffix.lower() in {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".flac"}
        )
        if bgm_dir
        else []
    )
    return [
        DedupRecipe(
            variant_index=i + 1,
            tts_rate_multiplier=rate,
            hook_motion_direction=motion,
            crop_offset_pct=crop,
            brightness_delta=brightness,
            contrast_delta=contrast,
            product_speed=speed,
            bgm_file=str(tracks[i % len(tracks)].resolve()) if tracks else None,
            unique_seed=uuid4().hex,
        )
        for i, (rate, motion, crop, brightness, contrast, speed) in enumerate(
            _PROFILES[:batch_count]
        )
    ]
