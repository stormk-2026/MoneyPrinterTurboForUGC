"""Keep service credentials and pricing independent of the classic providers."""

import base64
import json
import os
import re
import tempfile
import threading
import tomllib
import zlib
from pathlib import Path
from typing import Annotated, Literal

import tomlkit
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import paths

Price = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Prices(BaseModel):
    llm_input_per_million: Price = 0.10
    llm_output_per_million: Price = 0.50
    image_per_call: Price = 0.04
    i2v_per_call: Price = 0.0
    talking_actor_per_call: Price = 0.0
    tts_per_thousand: Price = 0.0


class _Provider(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    api_key: str = Field("", repr=False, exclude=True)
    model: str = ""


class Service(_Provider):
    base_url: str = "https://api.openai.com/v1"


class LLM(Service):
    model: str = "gpt-6-luna"


class Image(Service):
    model: str = "gpt-image-2.6-flare"
    size: str = "1152x2048"


class I2V(_Provider):
    endpoint: str = ""
    send_audio: bool = False


class TalkingActor(_Provider):
    provider: Literal["gateway", "async_poll", "xyq_cli"] = "gateway"
    endpoint: str = ""
    status_endpoint: str = ""
    resolution: Literal["480p", "720p", "1080p"] = "480p"
    extract_frame_for_video: bool = True
    keep_native_audio: bool = True
    timeout_sec: int = Field(240, gt=0)


class TTS(Service):
    provider: Literal["edge", "volcengine", "openai", "elevenlabs", "fish_audio"] = "edge"
    model: str = "gpt-4o-mini-tts"
    voice: str = "coral"
    instructions: str = (
        "Speak like an authentic 25-year-old American filming a casual TikTok selfie video. "
        "Conversational, relatable, slight frustration in the opening hook, natural breathing and fast pacing. "
        "Never sound like a corporate ad or news anchor."
    )


class StudioDefaults(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    layout_mode: Literal["hook_then_demo", "split_screen", "pip_reaction"] = (
        "hook_then_demo"
    )
    language: Literal["en", "es", "pt", "de", "fr", "ja"] = "en"
    talking_actor_enabled: bool = False
    hook_mode: Literal["ai_image_handheld", "local_clips", "external_i2v"] = (
        "ai_image_handheld"
    )
    subtitle_preset: Literal[
        "default",
        "auto_rotate",
        "tiktok_yellow",
        "neon_green",
        "coral_pop",
        "dark_box",
        "white_box",
        "custom",
    ] = "default"
    batch_count: int = Field(1, ge=1, le=5)


class Settings(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    llm: LLM = Field(default_factory=LLM)
    tts: TTS = Field(default_factory=TTS)
    image: Image = Field(default_factory=Image)
    i2v: I2V = Field(default_factory=I2V)
    talking_actor: TalkingActor = Field(default_factory=TalkingActor)
    prices: Prices = Field(default_factory=Prices)
    studio: StudioDefaults = Field(default_factory=StudioDefaults)


_FIELDS = {
    section: field.annotation.model_fields
    for section, field in Settings.model_fields.items()
}
_ENV = {
    f"UGC_{section}_{name}".upper(): (section, name)
    for section, fields in _FIELDS.items()
    for name in fields
}
_save_lock = threading.Lock()


def env_overrides() -> list[str]:
    """Report only variable names to the settings panel, never their values."""
    return sorted(key for key in _ENV if key in os.environ)


def _ugc_table(data: dict) -> dict:
    values = data.get("ugc", {})
    if not isinstance(values, dict) or any(
        not isinstance(values.get(key, {}), dict) for key in _FIELDS
    ):
        raise ValueError("Expected TOML tables under [ugc].")
    return values


def _validate(values: dict) -> Settings:
    try:
        return Settings.model_validate(values)
    except ValidationError as exc:
        # Never forward input values, even when the entire section is invalid.
        loc = exc.errors(include_input=False)[0]["loc"]
        field = ".".join(str(part) for part in loc)
        raise ValueError(f"Invalid configuration for ugc.{field}.") from None


def load_settings(*, use_env: bool = True) -> Settings:
    location = paths.runtime_root() / "config.toml"
    try:
        data = (
            tomllib.loads(location.read_text(encoding="utf-8-sig"))
            if location.is_file()
            else {}
        )
    except ValueError:
        raise ValueError("Invalid TOML in config.toml.") from None
    values = _ugc_table(data)
    if use_env:
        for key, (section, name) in _ENV.items():
            env = os.environ.get(key)
            if env is not None:
                values.setdefault(section, {})[name] = env.strip()
    return _validate(values)


def _updated_config(text: str, patch: dict) -> str:
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    document = tomlkit.parse(text.removeprefix(bom))
    values = _ugc_table(document.unwrap())
    if not isinstance(patch, dict):
        raise ValueError("Expected a UGC settings patch.")
    for section, fields in patch.items():
        if (
            section not in _FIELDS
            or not isinstance(fields, dict)
            or fields.keys() - _FIELDS[section].keys()
        ):
            raise ValueError("Unknown UGC settings field or section.")
        values.setdefault(section, {}).update(fields)
    settings = _validate(values)
    for section, fields in patch.items():
        if "ugc" not in document:
            document["ugc"] = tomlkit.table()
        if section not in document["ugc"]:
            document["ugc"][section] = {}
        table = document["ugc"][section]
        for name in fields:
            value = getattr(getattr(settings, section), name)
            if table.get(name) != value:
                table[name] = value
    return bom + tomlkit.dumps(document)


def save_ugc_settings(patch: dict) -> Path:
    """Apply explicitly supplied [ugc] fields. An empty key clears the saved key."""
    location = paths.runtime_root() / "config.toml"
    # Serialize read/merge/replace across Streamlit sessions. Reading from the
    # file (or packaged template) ensures env overrides are never persisted.
    with _save_lock:
        source = location if location.exists() else paths.config_template()
        try:
            text = source.read_bytes().decode("utf-8")
            updated = _updated_config(text, patch)
            tomllib.loads(updated.removeprefix("\ufeff"))
            content = updated.encode("utf-8")
        except (tomlkit.exceptions.TOMLKitError, tomllib.TOMLDecodeError, UnicodeError):
            raise ValueError("Could not safely update config.toml.") from None

        location.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            dir=location.parent, prefix=".ugc-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, location)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return location


TEAM_TOKEN_PREFIX = "UGC-SETUP-v1."
_TEAM_TOKEN_PATTERN = re.compile(r"UGC-SETUP-v1\.[A-Za-z0-9_-]+")
_TEAM_DEFAULT_SECTIONS = ("llm", "tts", "talking_actor", "prices")
_MAX_TOKEN_BYTES = 65536


def _section_export_dict(settings: Settings, section: str) -> dict:
    model = getattr(settings, section)
    data = model.model_dump()
    if hasattr(model, "api_key"):
        data["api_key"] = model.api_key
    # Strip machine-local CLI override path so teammates auto-detect bundled CLI.
    if (
        section == "talking_actor"
        and data.get("provider") == "xyq_cli"
        and data.get("endpoint")
        and not str(data["endpoint"]).lower().startswith(("http://", "https://"))
    ):
        data["endpoint"] = ""
    return data


def export_team_setup_token(
    *,
    include_advanced: bool = False,
    studio_defaults: dict | None = None,
) -> str:
    """Pack saved local [ugc] config (and optional studio UI defaults) into one team token."""
    saved = load_settings(use_env=False)
    sections = list(_TEAM_DEFAULT_SECTIONS)
    if include_advanced:
        sections.extend(("image", "i2v"))
    else:
        for extra in ("image", "i2v"):
            cfg = getattr(saved, extra)
            if getattr(cfg, "api_key", "") or getattr(cfg, "endpoint", ""):
                sections.append(extra)
    ugc_payload = {sec: _section_export_dict(saved, sec) for sec in sections}
    if studio_defaults is not None:
        ugc_payload["studio"] = StudioDefaults.model_validate(
            studio_defaults
        ).model_dump()
    payload = {"v": 1, "ugc": ugc_payload}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(raw, level=9)
    encoded = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    return f"{TEAM_TOKEN_PREFIX}{encoded}"


def format_team_setup_txt(token: str) -> str:
    """Wrap a team setup token in a friendly instructions file for sharing internally."""
    return (
        "# UGC Studio 团队快速配置口令\n"
        "# 使用方法：打开 UGC Studio → 左侧「团队一键配置」→ 粘贴本文件全部内容（或下面这行口令）→ 点击「一键导入并生效」。\n"
        "# 安全提示：本口令包含公司内部 API 密钥，仅限发给内部同事，请勿外传或提交到代码仓库。\n\n"
        f"{token}\n"
    )


def _decode_team_setup_payload(raw: str) -> dict:
    text = raw.strip()
    if not text:
        raise ValueError("请先粘贴团队配置口令或上传配置文件。")
    if len(text.encode("utf-8")) > _MAX_TOKEN_BYTES:
        raise ValueError("配置内容过大，请检查是否粘贴了无关内容。")

    match = _TEAM_TOKEN_PATTERN.search(text)
    if match:
        token = match.group(0)
        body = token[len(TEAM_TOKEN_PREFIX) :]
        padding = "=" * (-len(body) % 4)
        try:
            compressed = base64.urlsafe_b64decode(body + padding)
            decompressor = zlib.decompressobj()
            decoded = decompressor.decompress(compressed, _MAX_TOKEN_BYTES + 1)
            if len(decoded) > _MAX_TOKEN_BYTES or decompressor.unconsumed_tail:
                raise ValueError("配置口令体积异常。")
            data = json.loads(decoded.decode("utf-8"))
        except ValueError:
            raise
        except Exception:
            raise ValueError("团队配置口令格式无效或已被截断，请重新复制完整口令。") from None
    else:
        try:
            data = json.loads(text)
        except ValueError:
            raise ValueError(
                "未识别到有效配置口令（应以 UGC-SETUP-v1. 开头或为合法 JSON）。"
            ) from None

    if not isinstance(data, dict):
        raise ValueError("配置内容必须是 JSON 对象。")
    ugc_block = data.get("ugc", data)
    if not isinstance(ugc_block, dict) or not ugc_block:
        raise ValueError("配置中缺少有效的服务项。")

    patch: dict[str, dict] = {}
    for section, fields in ugc_block.items():
        if section not in _FIELDS:
            continue
        if not isinstance(fields, dict):
            raise ValueError(f"配置项 {section} 格式无效。")
        allowed = _FIELDS[section].keys()
        cleaned = {k: v for k, v in fields.items() if k in allowed}
        if cleaned:
            patch[section] = cleaned
    if not patch:
        raise ValueError("配置中未包含可识别的 LLM / 配音 / 真人对口型设置。")
    return patch


def import_team_setup_token(raw: str) -> dict:
    """Validate and apply a team setup token to local config.toml, returning a redacted summary."""
    patch = _decode_team_setup_payload(raw)
    save_ugc_settings(patch)
    saved = load_settings(use_env=False)
    summary: dict[str, dict] = {}
    if "llm" in patch:
        summary["llm"] = {
            "model": saved.llm.model,
            "base_url": saved.llm.base_url,
            "has_key": bool(saved.llm.api_key),
        }
    if "tts" in patch:
        summary["tts"] = {
            "provider": saved.tts.provider,
            "model": saved.tts.model,
            "voice": saved.tts.voice,
            "has_key": bool(saved.tts.api_key),
        }
    if "talking_actor" in patch:
        summary["talking_actor"] = {
            "provider": saved.talking_actor.provider,
            "model": saved.talking_actor.model,
            "resolution": saved.talking_actor.resolution,
            "has_key": bool(saved.talking_actor.api_key),
        }
    if "studio" in patch:
        summary["studio"] = saved.studio.model_dump()
    return {"sections": sorted(patch.keys()), "summary": summary}
