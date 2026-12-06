import json
import runpy
import subprocess
import sys
from pathlib import Path

from app.services.ugc import script_gen
from app.models.ugc_schema import UGCTaskRequest

CLI = Path(__file__).parent / "harness" / "run_eval.py"


def test_offline_cli(tmp_path):
    result = subprocess.run(
        [sys.executable, str(CLI), "--dry-run"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.count(" | PASS | ") == 5
    assert "| SwiftPDF | es | PASS |" in result.stdout
    assert "| 5/5 | 100.0% | 11.20 | 0 |" in result.stdout


def test_live_counts_recovery_and_exhaustion(monkeypatch, capsys):
    class FakeLLM:
        def complete(self, messages):
            brief = json.loads(messages[1]["content"])
            product = brief["product_name"]
            if product == "MagGrip Pro" or (
                product == "CleanBoost" and len(messages) == 2
            ):
                return script_gen.Completion("invalid")
            request = UGCTaskRequest(
                **brief,
                language="es" if product == "SwiftPDF" else "en",
                product_clips=["test.mp4"],
            )
            return script_gen.MockScriptAdapter(request).complete(messages)

    monkeypatch.setattr(script_gen, "ChatCompletionsAdapter", FakeLLM)
    assert runpy.run_path(str(CLI))["main"](["--live"]) == 1
    out, err = capsys.readouterr()
    assert "| CleanBoost | en | PASS | 11 | 1 |" in out
    assert "| MagGrip Pro | en | FAIL | - | 2 |" in out
    assert "| 4/5 | 60.0% | 11.00 | 3 |" in out
    assert "MagGrip Pro failed" in err


def test_live_missing_credentials_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("UGC_LLM_API_KEY", "")
    result = subprocess.run(
        [sys.executable, str(CLI), "--live"], capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "Missing LLM key" in result.stderr
    assert "| 0/5 | 0.0% | - | 0 |" in result.stdout
