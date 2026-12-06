"""Evaluate guarded scripts without synthesizing speech or rendering video."""

import argparse
import json
import sys
from pathlib import Path
from statistics import mean
from time import perf_counter

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.models.ugc_schema import UGCTaskRequest
from app.services.ugc.script_gen import generate_script, word_count

CASES = Path(__file__).with_name("golden_cases.json")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--dry-run", action="store_true", help="Use offline samples")
    modes.add_argument("--live", action="store_true", help="Call the configured LLM")
    args = parser.parse_args(argv)
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    lengths = []
    times = []
    first_passes = retries = 0
    print("| Product | Language | Result | Hook words | Retries | Time (ms) |")
    print("|---|---|---|---:|---:|---:|")
    for case in cases:
        # The request contract requires one recording. Stage 1 never opens it.
        request = UGCTaskRequest(
            **case, product_clips=["unused.mp4"], dry_run=args.dry_run
        )
        stats = {}
        start = perf_counter()
        try:
            script = generate_script(request, stats=stats)
        except (RuntimeError, ValueError) as exc:
            status, length = "FAIL", "-"
            print(f"{request.product_name} failed. {exc}", file=sys.stderr)
        else:
            status = "PASS"
            length = word_count(script.hook_text, request.language)
            lengths.append(length)
            first_passes += stats["retries"] == 0
        times.append((perf_counter() - start) * 1000)
        retries += stats["retries"]
        print(
            f"| {request.product_name} | {request.language} | {status} | "
            f"{length} | {stats['retries']} | {times[-1]:.3f} |"
        )

    total = len(cases)
    avg_words = f"{mean(lengths):.2f}" if lengths else "-"
    print(
        "\n| Passed | First-pass rate | Avg Hook words (passed) | Total retries | Avg time (ms) |"
    )
    print("|---:|---:|---:|---:|---:|")
    print(
        f"| {len(lengths)}/{total} | {first_passes / total:.1%} | "
        f"{avg_words} | {retries} | {mean(times):.3f} |"
    )
    return int(len(lengths) != total)


if __name__ == "__main__":
    raise SystemExit(main())
