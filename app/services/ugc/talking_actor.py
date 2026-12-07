"""Lip-sync drivers: Bearer HTTP gateways and local Xiaoyunque (pippit-tool-cli)."""

import asyncio
import base64
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from httpx import AsyncClient

from .cost_tracker import Usage
from .media import ffmpeg, ffprobe
from .settings import TalkingActor

log = logging.getLogger(__name__)

POLL_INTERVAL = 1.0
XYQ_POLL_INTERVAL = 10.0
MAX_RESPONSE_BYTES = 64 * 1024**2
_XYQ_FALLBACK_BINS = (
    "/opt/homebrew/bin/pippit-tool-cli",
    "/usr/local/bin/pippit-tool-cli",
)
_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


def _bundled_xyq_cli_candidates() -> list[Path]:
    exe = "pippit-tool-cli.exe" if sys.platform == "win32" else "pippit-tool-cli"
    candidates: list[Path] = []
    if bundled_dir := os.environ.get("UGC_BUNDLED_TOOLS_DIR", "").strip():
        candidates.append(Path(bundled_dir) / exe)
    try:
        py_path = Path(sys.executable).resolve()
        for idx in (1, 2):
            if idx < len(py_path.parents):
                candidates.append(py_path.parents[idx] / "tools" / exe)
    except OSError:
        pass
    return candidates


def find_xyq_cli(override: str = "") -> str | None:
    """Locate pippit-tool-cli, preferring explicit path, bundled desktop tools, then PATH."""
    candidate = override.strip() or os.environ.get("UGC_XYQ_CLI_PATH", "").strip()
    if candidate and not candidate.lower().startswith(("http://", "https://")):
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve())
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        return None
    for path in _bundled_xyq_cli_candidates():
        if path.is_file() and os.access(path, os.X_OK):
            return str(path.resolve())
    if found := shutil.which("pippit-tool-cli"):
        return found
    for path_str in _XYQ_FALLBACK_BINS:
        path = Path(path_str)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _parse_cli_json(text: str) -> dict:
    raw = text.strip()
    if not raw:
        raise RuntimeError("Empty output from pippit-tool-cli.")
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for index in range(len(raw) - 1, -1, -1):
        if raw[index] == "{":
            try:
                value, _ = decoder.raw_decode(raw[index:])
                if isinstance(value, dict):
                    return value
            except ValueError:
                continue
    raise RuntimeError("Expected JSON output from pippit-tool-cli.")


def _exec_subprocess(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 10.0,
    cwd: str | Path | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd is not None else tempfile.gettempdir(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _xyq_logged_in(binary: str) -> bool:
    try:
        proc = _exec_subprocess([binary, "status"], timeout=10.0)
        if proc.returncode != 0:
            return False
        data = _parse_cli_json(proc.stdout)
        return bool(data.get("logged_in"))
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def talking_actor_ready(cfg: TalkingActor) -> bool:
    """Return True when the selected talking-actor backend has usable credentials."""
    if cfg.provider == "xyq_cli":
        binary = find_xyq_cli(cfg.endpoint)
        if not binary:
            return False
        if cfg.api_key or os.environ.get("XYQ_ACCESS_KEY", "").strip():
            return True
        return _xyq_logged_in(binary)
    return bool(cfg.endpoint and cfg.api_key)


def _validate_mp4_bytes(raw: bytes) -> None:
    # ftyp must include the major brand and minor version. A byte string
    # containing "ftyp" without a valid box length can be arbitrary text.
    box_size = int.from_bytes(raw[:4], "big")
    if len(raw) < 16 or raw[4:8] != b"ftyp" or not 16 <= box_size < len(raw):
        raise RuntimeError("Expected MP4 bytes with an ftyp header.")


def _sanitize_cli_error(message: str, secret: str) -> str:
    clean = " ".join(str(message).split())[:220]
    if secret:
        clean = clean.replace(secret, "[REDACTED]")
    return clean


def _run_xyq_cmd(
    binary: str,
    args: list[str],
    env: dict[str, str],
    timeout_sec: float,
    secret: str,
) -> dict:
    try:
        proc = _exec_subprocess(
            [binary, *args],
            env=env,
            timeout=max(1.0, timeout_sec),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Xiaoyunque CLI timed out.") from None
    except OSError:
        raise RuntimeError("Failed to execute pippit-tool-cli.") from None

    payload = None
    for stream in (proc.stdout, proc.stderr):
        if stream and stream.strip():
            try:
                payload = _parse_cli_json(stream)
                break
            except RuntimeError:
                continue

    if proc.returncode != 0:
        detail = ""
        if isinstance(payload, dict):
            detail = str(
                payload.get("error_message")
                or payload.get("error")
                or payload.get("message")
                or ""
            )
        if not detail:
            detail = (proc.stderr or proc.stdout or "").strip()
        detail = _sanitize_cli_error(detail, secret)
        if detail:
            raise RuntimeError(f"Xiaoyunque CLI failed: {detail}")
        raise RuntimeError(f"Xiaoyunque CLI failed (exit code {proc.returncode}).")

    if not isinstance(payload, dict):
        raise RuntimeError("Expected JSON output from pippit-tool-cli.")
    return payload


def extract_first_frame(video_path: Path, out_image: Path) -> Path:
    """Extract a clean portrait still from a reference video to avoid reference-video billing."""
    try:
        ffmpeg("-ss", "0.2", "-i", video_path.resolve(), "-frames:v", "1", out_image)
        if out_image.is_file() and out_image.stat().st_size > 0:
            return out_image
    except subprocess.CalledProcessError:
        pass
    ffmpeg("-i", video_path.resolve(), "-frames:v", "1", out_image)
    return out_image


def extract_audio_from_mp4(mp4_path: Path, out_mp3: Path) -> bool:
    """Extract and normalize an audio stream from an MP4 if one exists."""
    try:
        info = ffprobe(
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_type",
            mp4_path.resolve(),
        )
    except subprocess.CalledProcessError:
        return False
    if not info.get("streams"):
        return False
    ffmpeg(
        "-i",
        mp4_path.resolve(),
        "-vn",
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-c:a",
        "libmp3lame",
        "-q:a",
        "3",
        out_mp3,
    )
    return out_mp3.is_file() and out_mp3.stat().st_size > 0


def _request_xyq_lipsync(
    cfg: TalkingActor,
    *,
    audio: Path,
    source: Path,
    prompt: str,
    duration_sec: float,
    output_path: Path,
    usage: Usage,
    spoken_text: str = "",
    use_native_audio: bool = False,
    target_duration_sec: int | None = None,
) -> Path:
    mime = _MIME.get(source.suffix.lower())
    if not mime:
        raise ValueError("Unsupported actor source type.")
    binary = find_xyq_cli(cfg.endpoint)
    if not binary:
        raise RuntimeError(
            "pippit-tool-cli not found. Install it or set the CLI path in settings."
        )

    env = os.environ.copy()
    if cfg.api_key:
        env["XYQ_ACCESS_KEY"] = cfg.api_key
    elif not env.get("XYQ_ACCESS_KEY", "").strip() and not _xyq_logged_in(binary):
        raise ValueError(
            "Missing Xiaoyunque XYQ_ACCESS_KEY (or run `pippit-tool-cli login`)."
        )

    effective_source = source
    media_flag = "--image" if mime.startswith("image/") else "--video"
    extracted_still: Path | None = None
    if mime.startswith("video/") and cfg.extract_frame_for_video:
        extracted_still = output_path.with_suffix(".actor_frame.png")
        effective_source = extract_first_frame(source, extracted_still)
        media_flag = "--image"

    target_sec = (
        max(4, min(15, int(target_duration_sec)))
        if target_duration_sec is not None
        else max(4, math.ceil(duration_sec))
    )
    clean_speech = " ".join(spoken_text.split()).strip()
    attach_ref_audio = (not use_native_audio) or (bool(clean_speech) and audio.is_file())
    if use_native_audio and clean_speech:
        timbre_hint = (
            "Match the exact voice timbre, accent, gender, and conversational tone of the reference audio. "
            if attach_ref_audio
            else ""
        )
        talking_prompt = (
            f"{prompt.strip()} "
            f"Handheld vertical 9:16 smartphone selfie shot. {timbre_hint}"
            "Starting immediately at 0.0 seconds, the person looks directly into the camera and naturally "
            f'speaks these exact words: "{clean_speech}". '
            f"Deliver the full line smoothly so it finishes cleanly within {target_sec} seconds. "
            "Clear realistic lip movement, subtle eye contact and micro-expressions, clean voice audio only, "
            "no background music, no text or subtitles on screen."
        ).strip()
    elif use_native_audio:
        talking_prompt = prompt.strip()
    elif clean_speech:
        talking_prompt = (
            f"{prompt.strip()} "
            "Handheld vertical 9:16 smartphone selfie shot. Starting immediately at 0.0 seconds without delay, "
            f'the person looks directly into the camera speaking word-for-word in exact lip-sync with the reference audio: "{clean_speech}". '
            "Keep face centered and mouth clearly visible, natural lighting, no text or subtitles on screen."
        ).strip()
    else:
        talking_prompt = (
            f"{prompt.strip()} "
            "Handheld vertical 9:16 smartphone selfie shot, person looking into camera "
            "speaking naturally in lip-sync with the reference audio, realistic micro-expressions, "
            "natural lighting, no text or subtitles on screen."
        ).strip()

    submit_args = [
        "generate-video",
        "--prompt",
        talking_prompt,
        "--ratio",
        "9:16",
        "--resolution",
        cfg.resolution or "480p",
        "--duration",
        str(target_sec),
        media_flag,
        str(effective_source.resolve()),
    ]
    if attach_ref_audio:
        submit_args.extend(["--audio", str(audio.resolve())])
    if cfg.model:
        submit_args.extend(["--model", cfg.model])

    deadline = time.monotonic() + cfg.timeout_sec
    download_dir: Path | None = None
    try:
        submitted = _run_xyq_cmd(
            binary, submit_args, env, deadline - time.monotonic(), cfg.api_key
        )
        thread_id = str(submitted.get("thread_id", "")).strip()
        run_id = str(submitted.get("run_id", "")).strip()
        if not thread_id or not run_id:
            raise RuntimeError(
                "Xiaoyunque generate-video did not return thread_id and run_id."
            )
        usage.talking_actor += 1
        if link := submitted.get("web_thread_link"):
            log.info("Xiaoyunque talking-actor task submitted: %s", link)

        download_dir = Path(tempfile.mkdtemp(prefix="xyq_", dir=output_path.parent))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Xiaoyunque talking-actor generation timed out.")
            result = _run_xyq_cmd(
                binary,
                [
                    "query-result",
                    "--thread-id",
                    thread_id,
                    "--run-id",
                    run_id,
                    "--download-dir",
                    str(download_dir),
                ],
                env,
                min(remaining, 60.0),
                cfg.api_key,
            )
            if error_msg := str(result.get("error_message") or "").strip():
                raise RuntimeError(
                    f"Xiaoyunque generation failed: {_sanitize_cli_error(error_msg, cfg.api_key)}"
                )
            if result.get("completed") is True:
                candidate: Path | None = None
                videos = result.get("videos")
                if isinstance(videos, list):
                    for item in videos:
                        if isinstance(item, dict) and item.get("output_path"):
                            p = Path(str(item["output_path"])).resolve()
                            if p.is_file() and p.is_relative_to(download_dir.resolve()):
                                candidate = p
                                break
                if candidate is None:
                    mp4s = sorted(
                        p for p in download_dir.rglob("*.mp4") if p.is_file()
                    )
                    if mp4s:
                        candidate = mp4s[0]
                if candidate is None:
                    raise RuntimeError("Xiaoyunque completed without a downloaded MP4.")
                raw = candidate.read_bytes()
                _validate_mp4_bytes(raw)
                output_path.write_bytes(raw)
                return output_path
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Xiaoyunque talking-actor generation timed out.")
            if XYQ_POLL_INTERVAL > 0:
                time.sleep(min(XYQ_POLL_INTERVAL, remaining))
    finally:
        if download_dir is not None:
            shutil.rmtree(download_dir, ignore_errors=True)
        if extracted_still is not None:
            extracted_still.unlink(missing_ok=True)


def _origin(url: str) -> tuple[str, str, int | None]:
    try:
        parsed = httpx.URL(url)
        if (
            parsed.scheme in ("http", "https")
            and parsed.host
            and not parsed.userinfo
            and not re.search(r"[{}#\\\s]", url)
        ):
            return parsed.scheme, parsed.host, parsed.port
    except (httpx.InvalidURL, ValueError):
        pass
    raise ValueError("Invalid talking actor gateway URL.")


def _check_endpoints(cfg: TalkingActor) -> None:
    origin = _origin(cfg.endpoint)
    if cfg.provider != "async_poll":
        return
    # Validate before submitting a billable request. A job ID can appear
    # in a path or query, never a scheme, host, port or fragment.
    template = cfg.status_endpoint
    if template.count("{job_id}") != 1:
        raise ValueError("Provide a status_endpoint template containing {job_id}.")
    if (
        _origin(template.replace("{job_id}", "job")) != origin
        or "{job_id}" in urlsplit(template).netloc
    ):
        raise ValueError("Status endpoint must use the submission origin.")


async def _request(
    client: AsyncClient, method: str, url: str, usage: Usage, **kwargs
) -> bytes:
    async with client.stream(method, url, **kwargs) as response:
        if not response.is_success:
            raise RuntimeError(
                f"Talking actor gateway returned HTTP {response.status_code}."
            )
        if method == "POST":
            # Count the accepted submission once, even if subsequent polling fails.
            usage.talking_actor += 1
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise RuntimeError("Expected an uncompressed talking actor response.")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                raise RuntimeError("Talking actor response exceeds the size limit.")
            data.extend(chunk)
        return bytes(data)


def _json(data: bytes) -> dict:
    try:
        value = json.loads(data)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise RuntimeError("Expected a talking actor status object.")


async def _poll(
    client: AsyncClient, cfg: TalkingActor, usage: Usage, data: bytes
) -> bytes:
    status_url = None
    while data[4:8] != b"ftyp":
        reply = _json(data)
        status = reply.get("status")
        if status == "completed":
            try:
                return base64.b64decode(reply["video_base64"], validate=True)
            except (KeyError, TypeError, ValueError):
                raise RuntimeError("Expected inline MP4 in video_base64.") from None
        if status in ("failed", "error", "cancelled", "canceled"):
            raise RuntimeError("Talking actor job failed or was cancelled.")
        if status_url is None:
            job = reply.get("job_id")
            if not isinstance(job, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{1,128}", job
            ):
                raise RuntimeError("Invalid talking actor job_id.")
            status_url = cfg.status_endpoint.replace("{job_id}", job)
        else:
            if status not in (
                "pending",
                "queued",
                "processing",
                "running",
                "in_progress",
            ):
                raise RuntimeError("Unknown talking actor job status.")
            await asyncio.sleep(POLL_INTERVAL)
        data = await _request(client, "GET", status_url, usage)
    return data


async def _submit(
    cfg: TalkingActor,
    audio: Path,
    source: Path,
    prompt: str,
    duration_sec: float,
    usage: Usage,
) -> bytes:
    mime = _MIME.get(source.suffix.lower())
    if not mime:
        raise ValueError("Unsupported actor source type.")
    # The deadline covers connect, upload, download and every poll together.
    # A per-read timeout alone cannot stop a server that keeps sending chunks.
    async with (
        asyncio.timeout(cfg.timeout_sec),
        AsyncClient(
            headers={
                "Authorization": f"Bearer {cfg.api_key}",
                "Accept-Encoding": "identity",
            },
            timeout=cfg.timeout_sec,
            follow_redirects=False,
        ) as client,
    ):
        with audio.open("rb") as voice, source.open("rb") as actor:
            data = await _request(
                client,
                "POST",
                cfg.endpoint,
                usage,
                files={
                    "audio": (audio.name, voice, "audio/mpeg"),
                    mime.split("/")[0]: ("source" + source.suffix.lower(), actor, mime),
                },
                data={
                    "prompt": prompt,
                    "duration_sec": str(duration_sec),
                    "model": cfg.model,
                },
            )
        if cfg.provider == "async_poll":
            data = await _poll(client, cfg, usage, data)
        return data


def request_lipsync(
    cfg: TalkingActor,
    *,
    audio: Path,
    source: Path,
    prompt: str,
    duration_sec: float,
    output_path: Path,
    usage: Usage,
    spoken_text: str = "",
    use_native_audio: bool = False,
    target_duration_sec: int | None = None,
) -> Path:
    """Submit measured audio and an actor. Never follow a returned download URL."""
    if cfg.provider == "xyq_cli":
        return _request_xyq_lipsync(
            cfg,
            audio=audio,
            source=source,
            prompt=prompt,
            duration_sec=duration_sec,
            output_path=output_path,
            usage=usage,
            spoken_text=spoken_text,
            use_native_audio=use_native_audio,
            target_duration_sec=target_duration_sec,
        )
    _check_endpoints(cfg)
    if not cfg.api_key:
        raise ValueError("Missing talking actor API key.")
    try:
        raw = asyncio.run(_submit(cfg, audio, source, prompt, duration_sec, usage))
    except (TimeoutError, httpx.TimeoutException):
        raise RuntimeError("Talking actor gateway timed out.") from None
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError):
        # Provider errors may contain URLs, tokens or echoed multipart fields.
        raise RuntimeError(
            "Talking actor request failed. Check the endpoint and network."
        ) from None
    _validate_mp4_bytes(raw)
    output_path.write_bytes(raw)
    return output_path
