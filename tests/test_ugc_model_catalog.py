"""Tests for live model discovery and dropdown model pickers in UGC Studio."""

from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from app.services.ugc.model_catalog import discover_xyq_models, fetch_remote_models
from app.services.ugc.settings import load_settings
from webui import ugc_studio

PAGE = Path(ugc_studio.__file__)


def _mock_httpx_get(monkeypatch, handler):
    init = httpx.Client.__init__

    def with_mock(self, *args, **kwargs):
        kwargs.update(transport=httpx.MockTransport(handler), trust_env=False)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_mock)


def test_fetch_remote_models_sorts_by_section(monkeypatch):
    def handler(request):
        assert str(request.url) == "https://provider.example/v1/models"
        assert request.headers["Authorization"] == "Bearer sk-test"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "text-embedding-3-small"},
                    {"id": "gpt-4o-mini"},
                    {"id": "gpt-4o-mini-tts"},
                    {"id": "gpt-image-1"},
                    {"id": "deepseek-chat"},
                ]
            },
        )

    _mock_httpx_get(monkeypatch, handler)
    llm_models = fetch_remote_models(
        "llm", base_url="https://provider.example/v1", api_key="sk-test"
    )
    assert llm_models[:2] == ["deepseek-chat", "gpt-4o-mini"]
    assert llm_models[-1] == "text-embedding-3-small"

    tts_models = fetch_remote_models(
        "tts",
        provider="openai",
        base_url="https://provider.example/v1",
        api_key="sk-test",
    )
    assert tts_models[0] == "gpt-4o-mini-tts"

    image_models = fetch_remote_models(
        "image", base_url="https://provider.example/v1", api_key="sk-test"
    )
    assert image_models[0] == "gpt-image-1"


def test_fetch_elevenlabs_models(monkeypatch):
    def handler(request):
        assert str(request.url) == "https://api.elevenlabs.io/v1/models"
        assert request.headers["xi-api-key"] == "el-key"
        return httpx.Response(
            200,
            json=[
                {"model_id": "eleven_flash_v2_5"},
                {"model_id": "eleven_multilingual_v2"},
            ],
        )

    _mock_httpx_get(monkeypatch, handler)
    models = fetch_remote_models(
        "tts",
        provider="elevenlabs",
        base_url="https://api.elevenlabs.io/v1",
        api_key="el-key",
    )
    assert set(models) == {"eleven_flash_v2_5", "eleven_multilingual_v2"}


def test_discover_xyq_models_merges_cli_help(monkeypatch, tmp_path):
    fake = tmp_path / "pippit-tool-cli"
    fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake.chmod(0o755)

    class DummyProc:
        returncode = 0
        stdout = (
            "Flags:\n"
            "  --model string  normal: Seedance_2.0_mini_lite; VIP: Seedance_2.5, Seedance_3.0_preview\n"
        )

    monkeypatch.setattr(
        "app.services.ugc.model_catalog.subprocess.run", lambda *a, **kw: DummyProc()
    )
    models = discover_xyq_models(str(fake))
    assert "Seedance_2.0_mini_lite" in models
    assert "Seedance_3.0_preview" in models


def _find(widgets, label):
    return next(item for item in widgets if item.label == label)


def test_webui_fetch_and_pick_models_for_llm_and_xyq(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    monkeypatch.setenv("MPT_DESKTOP", "1")
    monkeypatch.setenv("MPT_DESKTOP_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.chdir(tmp_path)

    monkeypatch.setattr(
        "app.services.ugc.model_catalog.fetch_remote_models",
        lambda section, **kw: ["deepseek-chat", "kimi-k2-turbo"],
    )

    page = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not page.exception
    page.button(key="choose_pro_mode").click().run()
    assert not page.exception

    # 1) LLM: fill URL + Key -> click fetch -> pick fetched model from dropdown -> save.
    _find(page.sidebar.text_input, "基础地址（Base URL）").set_value(
        "https://api.deepseek.com/v1"
    )
    _find(page.sidebar.text_input, "API Key").set_value("sk-live-secret")
    _find(page.sidebar.button, "拉取可用模型列表").click().run()
    assert not page.exception and not page.error
    picker = _find(page.sidebar.selectbox, "选择模型")
    assert "kimi-k2-turbo" in picker.options
    picker.set_value("kimi-k2-turbo").run()
    page.button(key="save_config").click().run()
    assert not page.exception and not page.error
    saved = load_settings(use_env=False)
    assert saved.llm.base_url == "https://api.deepseek.com/v1"
    assert saved.llm.model == "kimi-k2-turbo"
    assert saved.llm.api_key == "sk-live-secret"
    # Secret input is cleared after save.
    assert _find(page.sidebar.text_input, "API Key").value == ""

    # 2) Talking Actor -> xyq_cli: pick Seedance_2.0_mini directly from dropdown.
    page.selectbox(key="service").set_value("talking_actor").run()
    _find(page.sidebar.selectbox, "网关协议").set_value("xyq_cli").run()
    xyq_picker = _find(page.sidebar.selectbox, "选择模型")
    assert any("Seedance_2.0_mini" in opt for opt in xyq_picker.options)
    xyq_picker.set_value("Seedance_2.0_mini").run()
    page.button(key="save_config").click().run()
    assert not page.exception and not page.error
    saved = load_settings(use_env=False)
    assert saved.talking_actor.provider == "xyq_cli"
    assert saved.talking_actor.model == "Seedance_2.0_mini"
    assert saved.talking_actor.resolution == "480p"


def test_fetch_remote_models_rejects_missing_key():
    with pytest.raises(ValueError):
        fetch_remote_models("llm", base_url="https://api.openai.com/v1", api_key="")
