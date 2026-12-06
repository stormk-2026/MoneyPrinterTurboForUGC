import os
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import paths
from app.services.ugc.settings import env_overrides, load_settings, save_ugc_settings


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("MPT_HOME", str(tmp_path))
    for name in env_overrides():
        monkeypatch.delenv(name)
    return tmp_path / "config.toml"


def test_initialize_from_packaged_template(config, monkeypatch, tmp_path):
    template = tmp_path / "packaged.toml"
    original = "# retain\n[app]\nvalue='from template'\n"
    template.write_text(original)
    monkeypatch.setattr(paths, "config_template", lambda: template)
    assert not config.exists()
    assert load_settings().talking_actor.timeout_sec == 240
    assert save_ugc_settings({"i2v": {"model": "video"}}) == config
    assert config.read_text().startswith(original)
    assert template.read_text() == original
    assert load_settings().i2v.model == "video"
    if os.name == "posix":
        assert config.stat().st_mode & 0o077 == 0


def test_patch_preserves_unknown_options_comments_and_crlf(config):
    before = (
        '\ufeff# example\r\n[app]\r\nsecret = "old" # keep this\r\n'
        "[ugc.llm]\r\nmodel='unchanged'\r\ncustom = [1, 3]\r\n"
        '[ugc.talking_actor]\r\nmodel = "a" # change model\r\n'
        "api_key = 'previous'\r\n"
        "[custom]\r\nvalue = 0x1F\r\n"
    )
    config.write_bytes(before.encode())
    save_ugc_settings({"talking_actor": {"model": "b"}})
    assert config.read_bytes() == before.replace('"a"', '"b"').encode()
    assert load_settings(use_env=False).talking_actor.api_key == "previous"


def test_environment_is_never_persisted_and_empty_key_clears(config, monkeypatch):
    monkeypatch.setenv("UGC_TALKING_ACTOR_PROVIDER", "async_poll")
    monkeypatch.setenv("UGC_TALKING_ACTOR_API_KEY", "environment-only")
    monkeypatch.setenv("UGC_TALKING_ACTOR_TIMEOUT_SEC", "88")
    save_ugc_settings(
        {
            "talking_actor": {
                "api_key": "file-only",
                "status_endpoint": "https://example.test/jobs/{job_id}",
            },
            "prices": {"talking_actor_per_call": 0.22},
        }
    )
    effective = load_settings()
    assert effective.talking_actor.provider == "async_poll"
    assert effective.talking_actor.timeout_sec == 88
    assert effective.talking_actor.api_key == "environment-only"
    assert effective.prices.talking_actor_per_call == 0.22
    assert (
        "environment-only"
        not in config.read_text() + effective.model_dump_json() + repr(effective)
    )
    assert "UGC_TALKING_ACTOR_API_KEY" in env_overrides()
    saved = load_settings(use_env=False)
    assert saved.talking_actor.api_key == "file-only"
    assert "file-only" not in saved.model_dump_json() + repr(saved)
    save_ugc_settings({"talking_actor": {"api_key": ""}})
    assert load_settings(use_env=False).talking_actor.api_key == ""
    assert load_settings().talking_actor.api_key == "environment-only"


@pytest.mark.parametrize(
    "patch",
    [
        {"app": {"api_key": "secret"}},
        {"llm": {"unknown": "secret"}},
        {"talking_actor": {"provider": "secret"}},
        {"talking_actor": {"timeout_sec": 0, "api_key": "secret"}},
        {"image": {"api_key": ["secret"]}},
        {"prices": {"talking_actor_per_call": -1}},
    ],
)
def test_invalid_patch_does_not_write_or_disclose_values(config, patch):
    original = b"[app]\nx=1\n"
    config.write_bytes(original)
    with pytest.raises(ValueError) as exc:
        save_ugc_settings(patch)
    assert "secret" not in str(exc.value)
    assert config.read_bytes() == original


def test_malformed_config_preserved_on_read_or_write_failure(config):
    config.write_text('[ugc.llm]\napi_key = "secret')
    with pytest.raises(ValueError) as exc:
        load_settings()
    assert "secret" not in str(exc.value)
    with pytest.raises(ValueError) as exc:
        save_ugc_settings({"llm": {"api_key": "new"}})
    assert "secret" not in str(exc.value)
    assert config.read_text().endswith('"secret')


def test_atomic_replace_failure_leaves_old_contents_and_removes_temp(
    config, monkeypatch
):
    config.write_text("[app]\nx = 1\n")
    original = config.read_bytes()

    def fail_replace(source, dest):
        assert Path(source).parent == dest.parent
        assert "llm" in tomllib.loads(Path(source).read_text())["ugc"]
        assert dest.read_bytes() == original
        raise OSError("read-only")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        save_ugc_settings({"llm": {"api_key": "test-value"}})
    assert config.read_bytes() == original
    assert list(config.parent.iterdir()) == [config]


def test_concurrent_updates_merge_into_inline_table(config):
    config.write_text('ugc = { llm = { model = "demo" } }\n')
    patches = [{"llm": {"model": "changed"}}, {"talking_actor": {"model": "actor"}}]
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(save_ugc_settings, patches))
    saved = load_settings()
    assert saved.llm.model == "changed" and saved.talking_actor.model == "actor"
