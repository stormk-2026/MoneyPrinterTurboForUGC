"""Measure two independent voice takes and align captions to their decoded audio."""

import asyncio
import base64
import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import httpx

from app.models.ugc_schema import DedupRecipe, UGCScript, UGCTaskRequest, WordTimestamp

from .media import ffmpeg, ffprobe
from .settings import TTS

log = logging.getLogger(__name__)

PAUSE_MS = 120
DEFAULT_VOICES = {
    "en": "en-US-AriaNeural",
    "es": "es-ES-ElviraNeural",
    "pt": "pt-BR-FranciscaNeural",
    "de": "de-DE-KatjaNeural",
    "fr": "fr-FR-DeniseNeural",
    "ja": "ja-JP-NanamiNeural",
}
EDGE_VOICE_PRESETS = {
    "en-US-AvaMultilingualNeural": "Ava（美式自然女声 · 推荐，比 Aria 更像真人）",
    "en-US-AndrewMultilingualNeural": "Andrew（美式自然男声 · 推荐）",
    "en-US-EmmaMultilingualNeural": "Emma（美式年轻女声 · 推荐）",
    "en-US-BrianMultilingualNeural": "Brian（美式松弛男声 · 推荐）",
    "en-US-AriaNeural": "Aria（美式标准女声）",
    "en-US-JennyNeural": "Jenny（美式亲切女声）",
    "en-US-GuyNeural": "Guy（美式标准男声）",
    "es-ES-ElviraNeural": "Elvira（西班牙语女声）",
    "pt-BR-FranciscaNeural": "Francisca（巴西葡语女声）",
    "de-DE-KatjaNeural": "Katja（德语女声）",
    "fr-FR-DeniseNeural": "Denise（法语女声）",
    "ja-JP-NanamiNeural": "Nanami（日语女声）",
}
OPENAI_VOICE_PRESETS = {
    "coral": "coral（美式自然活泼女声 · 推荐）",
    "sage": "sage（美式知性女声）",
    "nova": "nova（美式年轻女声）",
    "shimmer": "shimmer（柔和女声）",
    "verse": "verse（美式松弛男声 · 推荐）",
    "ash": "ash（美式低沉男声）",
    "ballad": "ballad（温暖叙事男声）",
    "alloy": "alloy（中性标准）",
    "onyx": "onyx（稳重男声）",
}
FISH_VOICE_PRESETS = {
    "2324c907b9a94c64ab4afb941e5b3408": "Clear Female（清晰自然女声 · 内置）",
    "7b6131ba75ba47c98a46c847db729ab6": "Clear Male（清晰自然男声 · 内置）",
    "": "Default Voice（Fish Audio 默认音色）",
}
VOLCENGINE_VOICE_PRESETS = {
    "en_female_stokie_uranus_bigtts": "Stokie 2.0（美式活力年轻女声 · 推荐）",
    "en_female_dacey_uranus_bigtts": "Dacey 2.0（美式温暖自然女声 · 推荐）",
    "en_male_tim_uranus_bigtts": "Tim 2.0（美式清晰友善男声 · 推荐）",
    "zh_female_vv_uranus_bigtts": "Vivi 2.0（中英多语种活泼女声）",
    "zh_female_yingyujiaoxue_uranus_bigtts": "Tina 2.0（中英双语自然女声）",
}
VOLCENGINE_V3_VOICE_PRESETS = {
    "multi_female_dacey_v3_uranus_bigtts": "Dacey 3.0 · 女（温暖直爽小妹 · 阳光热情）",
    "multi_female_allison_v3_uranus_bigtts": "Allison 3.0 · 女（情绪饱满 · 活泼女大）",
    "multi_female_zendaya_p1_v3_uranus_bigtts": "Garrity 3.0 · 女（随性亲切姐姐 · 松弛活力）",
    "multi_female_authoritative-british_v3_uranus_bigtts": "Charlotte 3.0 · 女（清亮利落 · 张力十足）",
    "multi_female_authoritative-informative_v3_uranus_bigtts": "Margaret 3.0 · 女（温柔恳切大姐姐 · 娓娓道来）",
    "multi_male_valentino_v3_uranus_bigtts": "Valentino 3.0 · 男（阳光开朗男生 · 热情感染力）",
    "multi_male_tim_v3_uranus_bigtts": "Tim 3.0 · 男（温润干净儒雅青年 · 暖心）",
    "multi_male_jamie_v3_uranus_bigtts": "Jamie 3.0 · 男（爽朗男声 · 真诚风趣有活力）",
    "multi_male_brad_pitt_p1_v3_uranus_bigtts": "Ollerton 3.0 · 男（低沉沙哑 · 松弛自在男士）",
}
VOLCENGINE_V3_FEMALE_VOICES = (
    "multi_female_dacey_v3_uranus_bigtts",
    "multi_female_allison_v3_uranus_bigtts",
    "multi_female_zendaya_p1_v3_uranus_bigtts",
    "multi_female_authoritative-british_v3_uranus_bigtts",
    "multi_female_authoritative-informative_v3_uranus_bigtts",
)
VOLCENGINE_V3_MALE_VOICES = (
    "multi_male_valentino_v3_uranus_bigtts",
    "multi_male_tim_v3_uranus_bigtts",
    "multi_male_jamie_v3_uranus_bigtts",
    "multi_male_brad_pitt_p1_v3_uranus_bigtts",
)


def volcengine_voice_presets_for_model(model: str) -> dict[str, str]:
    """Return Seed-TTS 3.0 or 2.0 voice presets matching the configured model."""
    if not model or "3.0" in model:
        return VOLCENGINE_V3_VOICE_PRESETS
    return VOLCENGINE_VOICE_PRESETS


def pick_actor_fallback_voice(
    tts_cfg: TTS, gender: str, rotation_slot: int = 0
) -> str | None:
    """Choose a gender-matched voice from the built-in Doubao 3.0 pool when an actor has no bound voice."""
    if tts_cfg.provider == "volcengine" and ("3.0" in (tts_cfg.model or "")):
        if gender == "male":
            return VOLCENGINE_V3_MALE_VOICES[rotation_slot % len(VOLCENGINE_V3_MALE_VOICES)]
        if gender == "female":
            return VOLCENGINE_V3_FEMALE_VOICES[rotation_slot % len(VOLCENGINE_V3_FEMALE_VOICES)]
    return None
PREVIEW_SAMPLES = {
    "en": "Wait, why did nobody tell me about this app sooner? It literally saved me hours.",
    "es": "Espera, ¿por qué nadie me habló antes de esta app? Me ahorró horas.",
    "pt": "Espera, por que ninguém me falou desse app antes? Economizou horas.",
    "de": "Warte, warum hat mir niemand früher von dieser App erzählt?",
    "fr": "Attends, pourquoi personne ne m'a parlé de cette app plus tôt ?",
    "ja": "ちょっと待って、なんで誰もこのアプリをもっと早く教えてくれなかったの？",
}
_MP3 = ("-ar", "44100", "-ac", "2", "-c:a", "libmp3lame", "-q:a", "3")
_OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
_ELEVENLABS_DEFAULT_BASE = "https://api.elevenlabs.io/v1"
_FISH_DEFAULT_BASE = "https://api.fish.audio/v1"
_VOLCENGINE_V2_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
_VOLCENGINE_V3_BASE = "https://voice.cn-beijing.volces.com/api/v3"
_EDGE_VOICE_RE = re.compile(r"^[a-z]{2}-[A-Z]{2}-.+Neural$")


@dataclass(frozen=True)
class VoiceTrack:
    full_voice: Path
    hook_duration_ms: int
    body_cta_duration_ms: int
    visual_switch_ms: int
    words: list[WordTimestamp]
    # V1 also constructs this class with five positional arguments.
    hook_audio: Path = field(init=False)
    body_cta_audio: Path = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "hook_audio", self.full_voice.with_name("hook.mp3"))
        object.__setattr__(
            self, "body_cta_audio", self.full_voice.with_name("body_cta.mp3")
        )


def measure_audio_ms(path: Path) -> int:
    # Container duration may include encoder delay and end padding. Counting
    # decoded samples measures exactly what FFmpeg's concat filter receives.
    data = ffprobe(
        "-select_streams",
        "a:0",
        "-show_frames",
        "-show_streams",
        "-show_entries",
        "stream=sample_rate:frame=nb_samples",
        path,
    )
    samples = sum(int(frame["nb_samples"]) for frame in data["frames"])
    if not samples:
        raise ValueError(f"No audio decoded from {path.name}")
    return round(samples * 1000 / int(data["streams"][0]["sample_rate"]))


async def _edge(text: str, voice: str, rate: float, path: Path) -> list[dict]:
    import edge_tts

    speech = edge_tts.Communicate(
        text, voice, rate=f"{round(100 * (rate - 1)):+d}%", boundary="WordBoundary"
    )
    events = []
    with path.open("wb") as output:
        async for event in speech.stream():
            if event["type"] == "audio":
                output.write(event["data"])
            elif event["type"] == "WordBoundary":
                events.append(event)
    return events


def _match_key(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def _word_times(
    text: str, language: str, events: list[dict], duration: int, offset: int
) -> list[WordTimestamp]:
    tokens = text.split()
    if language == "ja":
        tokens = re.findall(r"[A-Za-z0-9]+|[^\sA-Za-z0-9]{1,3}", text)

    # Never drop words when the provider only sends partial boundary metadata.
    labels = [str(event.get("text", "")).strip() for event in events]
    if events and all(labels) and _match_key("".join(labels)) == _match_key(text):
        if list(map(_match_key, labels)) == list(map(_match_key, tokens)):
            labels = tokens  # retain script punctuation
        timed = []
        last_end = 0
        for label, event in zip(labels, events):
            # Edge uses 100-nanosecond ticks, local to each request.
            start, length = event.get("offset"), event.get("duration")
            if not isinstance(start, int) or not isinstance(length, int):
                break
            end = min(duration, round((start + length) / 10_000))
            start = max(last_end, round(start / 10_000))
            if start >= end:
                break
            timed.append(
                WordTimestamp(word=label, start_ms=offset + start, end_ms=offset + end)
            )
            last_end = end
        else:
            return timed

    # Reserve 1 ms per token, then distribute the rest by word length.
    if len(tokens) > duration:
        raise ValueError("Voice take is too short to align with the script.")
    weight = sum(map(len, tokens))
    used = 0
    start = offset
    timed = []
    for i, token in enumerate(tokens, 1):
        used += len(token)
        end = offset + i + round((duration - len(tokens)) * used / weight)
        timed.append(WordTimestamp(word=token, start_ms=start, end_ms=end))
        start = end
    return timed


def _post_tts(url: str, headers: dict[str, str], payload: dict) -> bytes:
    try:
        response = httpx.post(
            url,
            headers=headers,
            json=payload,
            timeout=120,
            follow_redirects=False,
        )
        response.raise_for_status()
        raw = response.content
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"TTS request failed (HTTP {exc.response.status_code})."
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise RuntimeError(
            "TTS request failed. Check the TTS endpoint, key, and network."
        ) from None
    if len(raw) < 128:
        raise RuntimeError("TTS endpoint returned an empty or invalid audio response.")
    return raw


def _normalize_audio_mp3(raw_bytes: bytes, path: Path) -> None:
    raw_path = path.with_suffix(".raw.mp3")
    raw_path.write_bytes(raw_bytes)
    try:
        ffmpeg("-i", raw_path, "-vn", *_MP3, path)
    finally:
        raw_path.unlink(missing_ok=True)


def _select_voice(
    tts_cfg: TTS, requested_voice: str | None, language: str
) -> str:
    if tts_cfg.provider == "edge":
        if requested_voice:
            return requested_voice
        if tts_cfg.voice and _EDGE_VOICE_RE.match(tts_cfg.voice):
            return tts_cfg.voice
        return DEFAULT_VOICES[language]
    if requested_voice and not _EDGE_VOICE_RE.match(requested_voice):
        return requested_voice
    if tts_cfg.voice and not _EDGE_VOICE_RE.match(tts_cfg.voice):
        return tts_cfg.voice
    if tts_cfg.provider == "openai":
        return "coral"
    if tts_cfg.provider == "volcengine":
        if "3.0" in (tts_cfg.model or ""):
            return "multi_female_dacey_v3_uranus_bigtts"
        return "en_female_stokie_uranus_bigtts"
    if tts_cfg.provider == "elevenlabs":
        return "21m00Tcm4TlvDq8ikWAM"  # Rachel (classic US English)
    return ""


def _extract_http_error_detail(response: httpx.Response, secret: str) -> str:
    detail = ""
    try:
        err_body = response.read().decode("utf-8", errors="replace").strip()
        err_json = json.loads(err_body)
        if isinstance(err_json, dict):
            detail = str(
                err_json.get("message")
                or err_json.get("error")
                or err_json.get("header", {}).get("message")
                or ""
            ).strip()
            if code := err_json.get("code"):
                detail = f"[{code}] {detail}".strip()
        if not detail:
            detail = " ".join(err_body.split())[:180]
    except Exception:
        detail = ""
    if secret:
        detail = detail.replace(secret, "[REDACTED]")
    return detail


def _post_volcengine_seed3_tts(
    base_url: str,
    api_key: str,
    model_id: str,
    text: str,
    voice_id: str,
) -> bytes:
    """Call Doubao-Seed-TTS-3.0 REST streaming endpoint."""
    clean_base = base_url.strip().rstrip("/")
    if not clean_base or clean_base in (
        _OPENAI_DEFAULT_BASE,
        _ELEVENLABS_DEFAULT_BASE,
        _FISH_DEFAULT_BASE,
        _VOLCENGINE_V2_URL,
    ):
        clean_base = _VOLCENGINE_V3_BASE
    if "{voice_id}" in clean_base:
        url = clean_base.replace("{voice_id}", voice_id)
    elif clean_base.endswith("/streaming"):
        url = clean_base
    else:
        url = f"{clean_base}/text-to-speech/{voice_id}/streaming"

    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": api_key,
    }
    payload = {
        "text": text,
        "model_id": "doubao-seed-tts-3.0" if model_id == "seed-tts-3.0" else model_id,
        "enable_subtitle": False,
    }
    chunks = bytearray()
    try:
        with httpx.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=120,
            follow_redirects=False,
        ) as response:
            if not response.is_success:
                detail = _extract_http_error_detail(response, api_key)
                suffix = f" ({detail})" if detail else ""
                raise RuntimeError(
                    f"Volcengine TTS 3.0 failed (HTTP {response.status_code}){suffix}."
                )
            for raw_line in response.iter_lines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                    if not line or line == "[DONE]":
                        continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("event") in ("error", "failed") or event.get("error"):
                    msg = str(
                        event.get("message")
                        or event.get("error")
                        or "synthesis failed"
                    ).strip()[:180]
                    raise RuntimeError(f"Volcengine TTS 3.0 error: {msg}")
                code = event.get("code")
                if code not in (None, 0, 20000000):
                    msg = str(event.get("message") or f"code {code}").strip()[:180]
                    raise RuntimeError(f"Volcengine TTS 3.0 error: {msg}")
                b64 = event.get("audio") or event.get("data")
                if isinstance(b64, str) and b64:
                    chunks.extend(base64.b64decode(b64))
                if code == 20000000 or event.get("event") == "done":
                    break
    except RuntimeError:
        raise
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise RuntimeError(
            "Volcengine TTS 3.0 request failed. Check network and endpoint."
        ) from None
    if len(chunks) < 128:
        raise RuntimeError(
            "Volcengine TTS 3.0 returned empty audio. Check voice_id and model permissions."
        )
    return bytes(chunks)


def _post_volcengine_v3_tts(
    url: str,
    api_key: str,
    resource_id: str,
    text: str,
    speaker: str,
    rate: float,
) -> bytes:
    speech_rate = max(-50, min(100, round((rate - 1.0) * 100)))
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": api_key,
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": str(uuid4()),
    }
    payload = {
        "user": {"uid": "ugc-studio"},
        "req_params": {
            "text": text,
            "speaker": speaker,
            "audio_params": {
                "format": "mp3",
                "sample_rate": 24000,
                "speech_rate": speech_rate,
            },
        },
    }
    chunks = bytearray()
    try:
        with httpx.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=120,
            follow_redirects=False,
        ) as response:
            if not response.is_success:
                detail = _extract_http_error_detail(response, api_key)
                suffix = f" ({detail})" if detail else ""
                raise RuntimeError(
                    f"Volcengine TTS failed (HTTP {response.status_code}){suffix}."
                )
            for raw_line in response.iter_lines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                    if not line or line == "[DONE]":
                        continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                code = event.get("code")
                if code not in (None, 0, 20000000):
                    msg = str(event.get("message") or f"code {code}").strip()[:180]
                    raise RuntimeError(f"Volcengine TTS error: {msg}")
                if b64 := event.get("data"):
                    if isinstance(b64, str):
                        chunks.extend(base64.b64decode(b64))
                if code == 20000000:
                    break
    except RuntimeError:
        raise
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise RuntimeError(
            "Volcengine TTS request failed. Check network and endpoint."
        ) from None
    if len(chunks) < 128:
        raise RuntimeError(
            "Volcengine TTS returned empty audio. Check that the speaker matches the Resource ID."
        )
    return bytes(chunks)


def _synthesize_provider_audio(
    tts_cfg: TTS,
    text: str,
    requested_voice: str | None,
    language: str,
    rate: float,
    path: Path,
) -> list[dict]:
    provider = tts_cfg.provider
    if provider != "edge" and not tts_cfg.api_key:
        log.warning(
            "Missing API key for TTS provider %r. Falling back to Edge-TTS.", provider
        )
        provider = "edge"

    if provider == "edge":
        edge_voice = requested_voice or (
            tts_cfg.voice
            if tts_cfg.voice and _EDGE_VOICE_RE.match(tts_cfg.voice)
            else DEFAULT_VOICES[language]
        )
        return asyncio.run(_edge(text, edge_voice, rate, path))

    selected_voice = _select_voice(tts_cfg, requested_voice, language)
    if provider == "openai":
        base = (tts_cfg.base_url or _OPENAI_DEFAULT_BASE).rstrip("/")
        model = tts_cfg.model or "gpt-4o-mini-tts"
        payload: dict[str, object] = {
            "model": model,
            "input": text,
            "voice": selected_voice,
            "response_format": "mp3",
            "speed": max(0.25, min(4.0, round(rate, 2))),
        }
        if tts_cfg.instructions and not model.lower().startswith("tts-1"):
            payload["instructions"] = tts_cfg.instructions
        raw = _post_tts(
            f"{base}/audio/speech",
            {"Authorization": f"Bearer {tts_cfg.api_key}"},
            payload,
        )
        _normalize_audio_mp3(raw, path)
        return []

    if provider == "elevenlabs":
        base = tts_cfg.base_url.rstrip("/")
        if not base or base == _OPENAI_DEFAULT_BASE:
            base = _ELEVENLABS_DEFAULT_BASE
        model = tts_cfg.model or "eleven_multilingual_v2"
        if not selected_voice:
            raise ValueError("ElevenLabs TTS requires a voice ID.")
        raw = _post_tts(
            f"{base}/text-to-speech/{selected_voice}",
            {"xi-api-key": tts_cfg.api_key, "Accept": "audio/mpeg"},
            {
                "text": text,
                "model_id": model,
                "voice_settings": {"stability": 0.45, "similarity_boost": 0.78},
            },
        )
        _normalize_audio_mp3(raw, path)
        return []

    if provider == "volcengine":
        model = tts_cfg.model.strip()
        if not model or model in (
            "gpt-4o-mini-tts",
            "s3-pro-free",
            "eleven_multilingual_v2",
        ):
            model = "seed-tts-2.0"
        speaker = (
            selected_voice
            if selected_voice and selected_voice not in OPENAI_VOICE_PRESETS
            else "en_female_stokie_uranus_bigtts"
        )
        if "3.0" in model or model == "doubao-seed-tts-3.0":
            raw = _post_volcengine_seed3_tts(
                tts_cfg.base_url, tts_cfg.api_key, model, text, speaker
            )
        else:
            url = tts_cfg.base_url.strip().rstrip("/")
            if not url or url in (
                _OPENAI_DEFAULT_BASE,
                _ELEVENLABS_DEFAULT_BASE,
                _FISH_DEFAULT_BASE,
                _VOLCENGINE_V3_BASE,
            ):
                url = _VOLCENGINE_V2_URL
            raw = _post_volcengine_v3_tts(
                url, tts_cfg.api_key, model, text, speaker, rate
            )
        _normalize_audio_mp3(raw, path)
        return []

    if provider == "fish_audio":
        base = tts_cfg.base_url.rstrip("/")
        if not base or base == _OPENAI_DEFAULT_BASE:
            base = _FISH_DEFAULT_BASE
        model = tts_cfg.model.strip()
        if not model or model == "gpt-4o-mini-tts":
            model = "s3-pro-free"
        payload = {
            "text": text,
            "format": "mp3",
            "prosody": {"speed": max(0.5, min(2.0, round(rate, 2))), "volume": 0.0},
        }
        if selected_voice and selected_voice != "default":
            payload["reference_id"] = selected_voice
        headers = {
            "Authorization": f"Bearer {tts_cfg.api_key}",
            "model": model,
        }
        raw = _post_tts(f"{base}/tts", headers, payload)
        _normalize_audio_mp3(raw, path)
        return []

    raise ValueError(f"Unsupported TTS provider: {provider}")


def preview_voice(
    tts_cfg: TTS,
    language: str = "en",
    *,
    voice_name: str | None = None,
    sample_text: str | None = None,
) -> bytes:
    """Synthesize a short MP3 clip for instant auditioning in the UI."""
    import tempfile

    text = (sample_text or PREVIEW_SAMPLES.get(language, PREVIEW_SAMPLES["en"])).strip()
    with tempfile.TemporaryDirectory(prefix="ugc_preview_") as tmp:
        out = Path(tmp) / "preview.mp3"
        _synthesize_provider_audio(tts_cfg, text, voice_name, language, 1.0, out)
        return out.read_bytes()


def _concat_voice_takes(hook: Path, pause: Path, body: Path, full: Path) -> None:
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=44100:cl=stereo",
        "-t",
        str(PAUSE_MS / 1000),
        *_MP3,
        pause,
    )
    # Decode MP3 inputs separately to respect each file's gapless metadata.
    # Normalize sample formats and timestamps even for mono 24 kHz live takes.
    filters = "".join(
        f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo,asetpts=N/SR/TB[a{i}];"
        for i in range(3)
    )
    ffmpeg(
        "-i",
        hook,
        "-i",
        pause,
        "-i",
        body,
        "-filter_complex",
        filters + "[a0][a1][a2]concat=n=3:v=0:a=1[a]",
        "-map",
        "[a]",
        *_MP3,
        full,
    )


def rebuild_voice_with_native_hook(
    script: UGCScript,
    request: UGCTaskRequest,
    base_voice: VoiceTrack,
    native_hook_mp3: Path,
    directory: Path,
) -> VoiceTrack:
    """Replace the opening take with Seedance's native audio, match loudness, and re-align captions."""
    hook = directory / "hook.mp3"
    pause = directory / "pause.mp3"
    body = base_voice.body_cta_audio
    body_norm = directory / "body_cta_norm.mp3"
    full = directory / "full_voice.mp3"
    # Match perceived loudness between Seedance native speech and downstream TTS.
    loudnorm = "loudnorm=I=-16:TP=-1.5:LRA=11"
    if native_hook_mp3.resolve() != hook.resolve():
        shutil.copy2(native_hook_mp3, hook)
    ffmpeg("-i", body, "-vn", "-af", loudnorm, *_MP3, body_norm)
    hook_ms = measure_audio_ms(hook)
    body_ms = measure_audio_ms(body_norm)
    switch_ms = hook_ms + PAUSE_MS
    _concat_voice_takes(hook, pause, body_norm, full)
    hook_words = _word_times(script.hook_text, request.language, [], hook_ms, 0)
    delta = switch_ms - base_voice.visual_switch_ms
    scale = (
        body_ms / base_voice.body_cta_duration_ms
        if base_voice.body_cta_duration_ms > 0
        else 1.0
    )
    shifted_body = []
    for w in base_voice.words:
        if w.start_ms >= base_voice.visual_switch_ms:
            rel_s = round((w.start_ms - base_voice.visual_switch_ms) * scale)
            rel_e = round((w.end_ms - base_voice.visual_switch_ms) * scale)
            start_ms = min(switch_ms + body_ms - 1, max(switch_ms, switch_ms + rel_s))
            end_ms = min(switch_ms + body_ms, max(start_ms + 1, switch_ms + rel_e))
            shifted_body.append(
                WordTimestamp(word=w.word, start_ms=start_ms, end_ms=end_ms)
            )
    if not shifted_body or abs(delta) < 0:
        shifted_body = _word_times(
            f"{script.body_text} {script.cta_text}",
            request.language,
            [],
            body_ms,
            switch_ms,
        )
    return VoiceTrack(full, hook_ms, body_ms, switch_ms, hook_words + shifted_body)


def synthesize_voice(
    script: UGCScript,
    request: UGCTaskRequest,
    recipe: DedupRecipe,
    directory: Path,
    tts_cfg: TTS | None = None,
) -> VoiceTrack:
    directory.mkdir(parents=True, exist_ok=True)
    hook, body = directory / "hook.mp3", directory / "body_cta.mp3"
    pause, full = directory / "pause.mp3", directory / "full_voice.mp3"
    rate = recipe.tts_rate_multiplier
    cfg = tts_cfg or TTS()

    def take(path: Path, text: str, seconds: float, tone: int, offset: int):
        if request.dry_run:
            ffmpeg(
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={tone}:sample_rate=44100:duration={seconds / rate:.6f}",
                "-af",
                "volume=0.2",
                *_MP3,
                path,
            )
            events = []
        else:
            events = _synthesize_provider_audio(
                cfg, text, request.voice_name, request.language, rate, path
            )
        duration = measure_audio_ms(path)
        return duration, _word_times(text, request.language, events, duration, offset)

    hook_ms, hook_words = take(hook, script.hook_text, 3.2, 440, 0)
    switch_ms = hook_ms + PAUSE_MS
    body_ms, body_words = take(
        body, f"{script.body_text} {script.cta_text}", 12.0, 330, switch_ms
    )
    _concat_voice_takes(hook, pause, body, full)
    return VoiceTrack(full, hook_ms, body_ms, switch_ms, hook_words + body_words)
