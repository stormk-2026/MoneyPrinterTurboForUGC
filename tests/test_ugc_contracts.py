import pytest
from pydantic import ValidationError

from app.models.ugc_schema import UGCTaskRequest, WordTimestamp
from app.services.ugc.cost_tracker import STAGES, CostTracker
from app.services.ugc.settings import Prices, load_settings


@pytest.mark.parametrize(
    "fields",
    [
        {"product_name": " "},
        {"product_name": "x" * 81},
        {"pain_point": "x"},
        {"pain_point": " " * 5},
        {"pain_point": "x" * 301},
        {"selling_points": ["x"] * 6},
        {"product_clips": []},
        {"product_clips": ["x"] * 6},
        {"product_clips": ["  "]},
        {"language": "ru"},
        {"hook_mode": "other"},
        {"batch_count": True},
        {"batch_count": 6},
        {"bgm_volume": 0.51},
        {"dry_run": "false"},
    ],
)
def test_contract(fields):
    with pytest.raises(ValidationError):
        UGCTaskRequest.model_validate(
            {
                "product_name": "Leaf",
                "pain_point": "Unknown plants",
                "product_clips": ["a"],
            }
            | fields
        )


def test_word_order():
    with pytest.raises(ValidationError):
        WordTimestamp(word="a", start_ms=6, end_ms=5)


@pytest.mark.parametrize("dry_run", [True, False])
def test_shared_costs_and_timings(dry_run):
    tracker = CostTracker(
        2, Prices(llm_input_per_million=1, image_per_call=0.04), dry_run
    )
    with tracker.stage("script"):
        tracker.usage.input_tokens = 2000
    with tracker.stage("hook", 1):
        tracker.variants[1]["usage"].images = 1
    report = tracker.report()
    assert report["total_cost_usd_est"] == pytest.approx(0 if dry_run else 0.042)
    assert report["variants"][0]["cost_usd_est"] == pytest.approx(
        0 if dry_run else 0.041
    )
    assert report["usage"]["images"] == 1
    assert report["stage_timings_sec"]["script"] > 0
    for stage in STAGES:
        assert (
            sum(v["stage_timings_sec"][stage] for v in report["variants"])
            == report["stage_timings_sec"][stage]
        )


def test_provider_isolation_and_key_precedence(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_LLM_API_KEY", "environment-value")
    monkeypatch.delenv("UGC_LLM_MODEL", raising=False)
    (tmp_path / "config.toml").write_text(
        '[app]\nllm_provider="other"\n[ugc.llm]\nmodel="test"\napi_key="file-value"'
    )
    settings = load_settings()
    assert settings.llm.model == "test"
    assert settings.llm.api_key == "environment-value"
    assert "environment-value" not in repr(settings) + settings.model_dump_json()
