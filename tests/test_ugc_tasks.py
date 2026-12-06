import asyncio
import json
from pathlib import Path

import pytest

from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc.dedup import generate_dedup_recipes
from app.services.ugc.pipeline import UGCPipeline


def test_five_distinct_recipes_and_track_rotation(tmp_path):
    for file in ("a.mp3", "b.wav", "ignored.tif"):
        (tmp_path / file).touch()
    recipes = generate_dedup_recipes(5, tmp_path)
    assert len({r.unique_seed for r in recipes}) == 5
    assert len({r.tts_rate_multiplier for r in recipes}) == 5
    assert len({r.hook_motion_direction for r in recipes}) == 4
    assert [Path(r.bgm_file).name for r in recipes] == [
        "a.mp3",
        "b.wav",
        "a.mp3",
        "b.wav",
        "a.mp3",
    ]


@pytest.mark.parametrize("keep", [True, False])
def test_failed_async_task_cleanup_and_report(tmp_path, keep):
    pipeline = UGCPipeline(root=tmp_path)
    task = pipeline.create_task()
    bad = task / "tmp" / "fake.mp4"
    bad.write_text("not a video")
    req = UGCTaskRequest(
        product_name="Scan",
        pain_point="Cannot scan",
        product_clips=[str(bad)],
        keep_temp=keep,
        dry_run=True,
    )
    result = asyncio.run(pipeline.run_async(req, task_id=task.name))
    assert result.status == "failed" and "Invalid MP4" in result.error
    assert not result.variants and result.total_cost_usd_est == 0
    assert (
        json.loads(Path(result.cost_report_path).read_text())["result"]["error"]
        == result.error
    )
    assert bad.exists() == keep
    with pytest.raises(ValueError):
        pipeline.run(req, task_id=task.name)
    with pytest.raises(ValueError):
        pipeline.run(req, task_id="../outside")
