"""Stage durations and estimated USD charges, with shared script costs counted once."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from time import perf_counter

from .settings import Prices

STAGES = ("script", "tts", "hook", "compose", "subtitles", "mix", "report")


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    retries: int = 0
    images: int = 0
    i2v: int = 0
    talking_actor: int = 0
    tts_chars: int = 0


class CostTracker:
    def __init__(self, batch_count: int, prices: Prices, dry_run: bool):
        self.started = perf_counter()
        self.prices = prices
        self.dry_run = dry_run
        self.usage = Usage()
        self.timings = dict.fromkeys(STAGES, 0.0)
        self.variants = {
            i: {"timings": dict.fromkeys(STAGES, 0.0), "usage": Usage()}
            for i in range(1, batch_count + 1)
        }

    @contextmanager
    def stage(self, stage: str, index: int | None = None):
        start = perf_counter()
        try:
            yield
        finally:
            seconds = perf_counter() - start
            self.timings[stage] += seconds
            if index is None:
                for item in self.variants.values():
                    item["timings"][stage] += seconds / len(self.variants)
            else:
                self.variants[index]["timings"][stage] += seconds

    @property
    def elapsed(self) -> float:
        return perf_counter() - self.started

    def variant_cost(self, index: int) -> dict[str, float]:
        costs = dict.fromkeys(STAGES, 0.0)
        if not self.dry_run:
            p, u = self.prices, self.variants[index]["usage"]
            costs["script"] = (
                self.usage.input_tokens * p.llm_input_per_million
                + self.usage.output_tokens * p.llm_output_per_million
            ) / (1_000_000 * len(self.variants))
            costs["tts"] = u.tts_chars * p.tts_per_thousand / 1_000
            costs["hook"] = (
                u.images * p.image_per_call
                + u.i2v * p.i2v_per_call
                + u.talking_actor * p.talking_actor_per_call
            )
        return costs

    def report(self) -> dict:
        items = []
        usage = asdict(self.usage)
        costs = dict.fromkeys(STAGES, 0.0)
        for i, variant in self.variants.items():
            counts = asdict(variant["usage"])
            stage_cost = self.variant_cost(i)
            for key, value in counts.items():
                usage[key] += value
            for stage, amount in stage_cost.items():
                costs[stage] += amount
            items.append(
                {
                    "variant_index": i,
                    "actor_id": variant.get("actor_id"),
                    "actor_name": variant.get("actor_name"),
                    "voice_name": variant.get("voice_name"),
                    "talking_actor_resolution": variant.get("talking_actor_resolution"),
                    "talking_actor_duration_sec": variant.get(
                        "talking_actor_duration_sec"
                    ),
                    "hook_emotion": variant.get("hook_emotion"),
                    "subtitle_preset": variant.get("subtitle_preset"),
                    "talking_actor_fallback": variant.get(
                        "talking_actor_fallback", False
                    ),
                    "native_audio_requested": variant.get(
                        "native_audio_requested", False
                    ),
                    "native_audio_used": variant.get("native_audio_used", False),
                    "usage": counts,
                    "stage_timings_sec": variant["timings"].copy(),
                    "stage_cost_usd_est": stage_cost,
                    "cost_usd_est": sum(stage_cost.values()),
                }
            )
        return {
            "dry_run": self.dry_run,
            "talking_actor_fallback": any(v["talking_actor_fallback"] for v in items),
            "native_audio_requested": any(v["native_audio_requested"] for v in items),
            "native_audio_used": any(v["native_audio_used"] for v in items),
            "unit_prices_usd": self.prices.model_dump(),
            "usage": usage,
            "variants": items,
            "stage_timings_sec": self.timings.copy(),
            "stage_cost_usd_est": costs,
            "total_cost_usd_est": sum(costs.values()),
            "total_elapsed_sec": self.elapsed,
        }
