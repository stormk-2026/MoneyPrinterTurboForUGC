"""Model presets and safe live model discovery for UGC Studio dropdowns."""

import re
import subprocess
import tempfile
from collections.abc import Iterable

import httpx

from .talking_actor import find_xyq_cli

XYQ_MODEL_PRESETS: dict[str, str] = {
    "Seedance_2.0_mini_lite": "Seedance_2.0_mini_lite（普通账号可用 · 低积分推荐）",
    "Seedance_2.0_mini": "Seedance_2.0_mini（VIP · 限时低至 4 积分/秒，最省）",
    "seedance2.0_fast_vision": "seedance2.0_fast_vision（VIP · 极速出片）",
    "seedance2.0_vision": "seedance2.0_vision（VIP · 全模态参考）",
    "Seedance_2.5": "Seedance_2.5（VIP · 最高拟真画质）",
}

LLM_MODEL_PRESETS: list[str] = [
    "gpt-4o-mini",
    "gpt-4o",
    "deepseek-chat",
    "moonshot-v1-8k",
    "kimi-k2-0711-preview",
    "gemini-2.5-flash",
]

IMAGE_MODEL_PRESETS: list[str] = [
    "gpt-image-1",
    "dall-e-3",
    "seedream-3.0",
]

OPENAI_TTS_MODEL_PRESETS: list[str] = [
    "gpt-4o-mini-tts",
    "tts-1",
    "tts-1-hd",
]

FISH_TTS_MODEL_PRESETS: dict[str, str] = {
    "s3-pro-free": "s3-pro-free（免费档 · 推荐）",
    "s3-pro": "s3-pro（付费高配）",
    "s2.1-pro-free": "s2.1-pro-free（旧免费档）",
    "s2.1-pro": "s2.1-pro",
    "s2-pro": "s2-pro",
}

VOLCENGINE_TTS_MODEL_PRESETS: dict[str, str] = {
    "doubao-seed-tts-3.0": "doubao-seed-tts-3.0（豆包语音 3.0 · 支持 multi_* 音色，推荐）",
    "seed-tts-2.0": "seed-tts-2.0（豆包语音 2.0 · 支持 Stokie/Dacey/Tim 音色）",
    "seed-tts-1.0": "seed-tts-1.0（豆包语音 1.0）",
    "seed-tts-1.0-concurr": "seed-tts-1.0-concurr（豆包 1.0 高并发版）",
}

ELEVENLABS_TTS_MODEL_PRESETS: list[str] = [
    "eleven_multilingual_v2",
    "eleven_flash_v2_5",
    "eleven_turbo_v2_5",
]

_XYQ_MODEL_TOKEN_RE = re.compile(r"\b(?:[Ss]eedance[\w.\-]+)\b")
_NON_CHAT_RE = re.compile(
    r"(?:embedding|whisper|moderation|tts|dall-e|image|audio|transcribe|rerank|bge)",
    re.IGNORECASE,
)


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            ordered.append(clean)
    return ordered


def discover_xyq_models(cli_override: str = "") -> list[str]:
    """Read supported video models from local pippit-tool-cli help, merged with presets."""
    discovered: list[str] = []
    if binary := find_xyq_cli(cli_override):
        try:
            proc = subprocess.run(
                [binary, "generate-video", "--help"],
                cwd=tempfile.gettempdir(),
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if "--model" in line:
                        discovered.extend(_XYQ_MODEL_TOKEN_RE.findall(line))
                        break
        except (OSError, subprocess.SubprocessError):
            pass
    return _dedupe([*XYQ_MODEL_PRESETS.keys(), *discovered])


def _sort_models_for_section(models: list[str], section: str) -> list[str]:
    unique = _dedupe(models)
    if section == "tts":
        preferred = [m for m in unique if re.search(r"tts|speech|audio|voice", m, re.I)]
        others = [m for m in unique if m not in preferred]
        return preferred + sorted(others)
    if section == "image":
        preferred = [
            m
            for m in unique
            if re.search(r"image|dall|flux|seedream|imagen|sdxl|recraft", m, re.I)
        ]
        others = [m for m in unique if m not in preferred]
        return preferred + sorted(others)
    # LLM: keep chat/reasoning models first, push non-chat models to the end.
    chat = [m for m in unique if not _NON_CHAT_RE.search(m)]
    other = [m for m in unique if _NON_CHAT_RE.search(m)]
    return sorted(chat) + sorted(other)


def fetch_remote_models(
    section: str,
    *,
    provider: str = "",
    base_url: str = "",
    api_key: str = "",
) -> list[str]:
    """Query the configured provider's model catalog without following redirects."""
    if section == "talking_actor" and provider == "xyq_cli":
        return discover_xyq_models(base_url)

    clean_base = base_url.strip().rstrip("/")
    if not clean_base or not clean_base.lower().startswith(("http://", "https://")):
        raise ValueError("请先填写合法的 Base URL（以 http:// 或 https:// 开头）。")
    if not api_key.strip():
        raise ValueError("请先填写或保存 API Key，再拉取模型列表。")

    if section == "tts" and provider == "elevenlabs":
        url = f"{clean_base}/models"
        headers = {"xi-api-key": api_key.strip()}
    else:
        url = f"{clean_base}/models"
        headers = {"Authorization": f"Bearer {api_key.strip()}"}

    try:
        response = httpx.get(
            url,
            headers=headers,
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"拉取模型列表失败（HTTP {exc.response.status_code}），请检查 Base URL 或 API Key。"
        ) from None
    except (httpx.HTTPError, ValueError):
        raise RuntimeError(
            "无法连接模型列表接口，请检查网络、Base URL 或服务商是否支持 /models。"
        ) from None

    ids: list[str] = []
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        for item in payload["data"]:
            if isinstance(item, dict) and item.get("id"):
                ids.append(str(item["id"]))
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                mid = item.get("model_id") or item.get("id")
                if mid:
                    ids.append(str(mid))
    if not ids:
        raise RuntimeError("接口未返回可用模型列表，请使用自定义模型名称填写。")
    return _sort_models_for_section(ids, section)


def preset_models(section: str, provider: str = "") -> list[str]:
    if section == "llm":
        return list(LLM_MODEL_PRESETS)
    if section == "image":
        return list(IMAGE_MODEL_PRESETS)
    if section == "tts":
        if provider == "volcengine":
            return list(VOLCENGINE_TTS_MODEL_PRESETS.keys())
        if provider == "openai":
            return list(OPENAI_TTS_MODEL_PRESETS)
        if provider == "fish_audio":
            return list(FISH_TTS_MODEL_PRESETS.keys())
        if provider == "elevenlabs":
            return list(ELEVENLABS_TTS_MODEL_PRESETS)
    if section == "talking_actor" and provider == "xyq_cli":
        return list(XYQ_MODEL_PRESETS.keys())
    return []
