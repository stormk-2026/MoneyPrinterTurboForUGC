"""Choose a hook source and render exactly the measured number of frames."""

import base64
import logging
from abc import ABC, abstractmethod
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont

from app import paths
from app.models.ugc_schema import DedupRecipe, HookEmotion, HookMode

from .clip_composer import normalize_clip_to_portrait
from .cost_tracker import Usage
from .hook_library import list_hook_clips
from .media import ffmpeg
from .settings import Settings
from .talking_actor import extract_audio_from_mp4, request_lipsync, talking_actor_ready
from .tts_align import PAUSE_MS, measure_audio_ms

log = logging.getLogger(__name__)


def _post(endpoint: str, key: str, payload: dict) -> httpx.Response:
    # Contact only the operator-configured endpoint. Never fetch a URL returned
    # by the model or include a provider response body in a public error.
    try:
        response = httpx.post(
            endpoint,
            headers={"Authorization": f"Bearer {key}"},
            json=payload,
            timeout=180,
            follow_redirects=False,
        )
        response.raise_for_status()
        return response
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"Hook request failed (HTTP {exc.response.status_code})."
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise RuntimeError(
            "Hook request failed. Check the endpoint and network."
        ) from None


def _demo_image(path: Path) -> Path:
    """Draw an original placeholder. Keep the lower third quiet for subtitles."""
    ink, hair, mint, skin = "#182239", "#282036", "#65DBC7", "#D9805D"
    image = Image.new("RGB", (1080, 1920), "#194455")
    d = ImageDraw.Draw(image)
    d.ellipse((-54, 280, 1134, 1468), "#34758A")
    d.rounded_rectangle((347, 176, 733, 252), 38, ink)
    d.ellipse((383, 203, 405, 225), "#FF8458")
    file = paths.resource_directory("fonts") / "BeVietnamPro-Bold.ttf"
    font = (
        ImageFont.truetype(file, 31)
        if file.is_file()
        else ImageFont.load_default(size=31)
    )
    d.text((559, 214), "STUDIO  /  DEMO", anchor="mm", fill="white", font=font)

    # Hair silhouette, oversized sweatshirt and collar.
    d.rounded_rectangle((193, 354, 808, 1304), 305, hair)
    d.ellipse((180, 319, 510, 640), hair)
    d.arc((204, 346, 460, 587), 200, 292, "#553E55", 11)
    d.rounded_rectangle((-34, 1040, 1050, 2130), 372, "#11625F")
    d.rounded_rectangle((183, 1050, 868, 2200), 255, "#185754")
    d.ellipse((326, 994, 697, 1196), mint)
    d.rounded_rectangle((381, 797, 642, 1159), 118, "#A14E49")

    # Face, side fringe and downcast eyes.
    d.ellipse((257, 414, 757, 1035), skin)
    d.ellipse((216, 723, 340, 868), skin)
    d.arc((219, 813, 313, 941), 270, 205, "#FFC765", 13)
    d.ellipse((238, 351, 706, 601), hair)
    d.pieslice((75, 363, 495, 744), -60, 90, hair)
    d.arc((303, 386, 727, 708), 220, 302, "#553E55", 11)
    d.line((406, 660, 488, 673), hair, 18)
    d.line((595, 653, 688, 618), hair, 18)
    for x, y in ((444, 736), (646, 721)):
        d.ellipse((x - 61, y - 46, x + 61, y + 46), "#FFF4E2")
        d.ellipse((x - 11, y - 16, x + 42, y + 44), ink)
        d.ellipse((x + 16, y - 8, x + 29, y + 5), "white")
        d.arc((x - 64, y - 50, x + 64, y + 46), 190, 355, hair, 8)
        d.ellipse((x - 44, y + 62, x + 44, y + 91), "#C96955")
    d.line((540, 741, 570, 819, 531, 826), "#9F4B47", 10, joint="curve")
    d.arc((470, 884, 592, 939), 189, 317, hair, 10)
    d.line((862, 655, 941, 629), "#FFC765", 16)
    d.line((841, 594, 897, 529), "#FFC765", 16)

    # Phone, fingers and cuff in the foreground.
    d.rounded_rectangle((648, 909, 908, 1345), 49, ink)
    d.rounded_rectangle((661, 912, 915, 1342), 48, "#FF8458")
    d.rounded_rectangle((684, 937, 754, 1064), 32, "#E3654E")
    for y in (970, 1028):
        d.ellipse((697, y - 22, 741, y + 22), ink)
        d.ellipse((707, y - 12, 719, y), "#6D7290")
    d.rounded_rectangle((871, 1129, 969, 1431), 46, skin)
    for i in range(4):
        y = 1100 + 51 * i
        d.rounded_rectangle((827 + 6 * i, y, 961, y + 48), 24, skin)
    d.rounded_rectangle((820, 1358, 999, 1497), 36, mint)
    d.rounded_rectangle((775, 1404, 1062, 1914), 91, "#11625F")
    image.save(path)
    return path


def _animate(image: Path, motion: str, frames: int, output_path: Path) -> Path:
    # A 2x working canvas and 4:4:4 sampling reduce integer crop jitter.
    # Half-cosine easing comes to rest at both ends. Sinusoidal shake stays
    # under 4 pixels on the output canvas, even at maximum zoom.
    ease = f"(0.5-0.5*cos(PI*on/{max(1, frames - 1)}))"
    zoom, x = {
        "zoom_in": (f"1.01+0.07*{ease}", "0.5"),
        "zoom_out": (f"1.08-0.07*{ease}", "0.5"),
        "pan_left": ("1.07", f"(0.85-0.7*{ease})"),
        "pan_right": ("1.07", f"(0.15+0.7*{ease})"),
    }[motion]
    vf = (
        # Crop extreme aspect ratios before scaling. Ordinary portraits
        # (from 1:2 to 3:4) pass through unchanged. Without this bound a
        # panorama could produce an intermediate hundreds of thousands of
        # pixels wide despite the upload's small decoded size.
        "crop=w='min(iw,ceil(ih*3/4))':h='min(ih,2*iw)':exact=1,"
        "scale=2160:3840:force_original_aspect_ratio=increase,"
        "crop=2160:3840,setsar=1,format=yuv444p,"
        f"zoompan=z='{zoom}':x='(iw-iw/zoom)*{x}+6*sin(on*0.20)'"
        ":y='(ih-ih/zoom)*0.5+4*sin(on*0.13)'"
        f":d={frames}:s=1080x1920:fps=30,setsar=1"
    )
    ffmpeg(
        "-i",
        image,
        "-vf",
        vf,
        "-frames:v",
        frames,
        "-an",
        "-map_metadata",
        "-1",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        18,
        "-pix_fmt",
        "yuv420p",
        output_path,
    )
    return output_path


class BaseHookProvider(ABC):
    def __init__(
        self,
        settings: Settings,
        usage: Usage,
        *,
        audio: Path | None = None,
        portrait: Path | None = None,
        reference: Path | None = None,
        spoken_text: str = "",
        use_native_audio: bool = False,
        hook_emotion: HookEmotion = "auto",
        target_duration_sec: int | None = None,
    ):
        self.settings = settings
        self.usage = usage
        self.audio = audio
        self.portrait = portrait
        self.reference = reference
        self.spoken_text = spoken_text
        self.use_native_audio = use_native_audio
        self.hook_emotion = hook_emotion
        self.target_duration_sec = target_duration_sec
        self.talking_actor_fallback = False
        self.native_audio_path: Path | None = None

    @abstractmethod
    def render_hook(
        self,
        prompt: str,
        duration_sec: float,
        recipe: DedupRecipe,
        output_path: Path,
        dry_run: bool,
    ) -> Path: ...


class AIImageHandheldHookProvider(BaseHookProvider):
    def _image(self, prompt: str, output_path: Path) -> Path:
        cfg = self.settings.image
        payload = {
            "model": cfg.model,
            "n": 1,
            "size": cfg.size,
            "prompt": f"{prompt}\nVertical 9:16 portrait. Keep the subject centered.",
        }
        if cfg.model.startswith("dall-e"):
            payload["response_format"] = "b64_json"
        result = _post(
            cfg.base_url.rstrip("/") + "/images/generations", cfg.api_key, payload
        )
        self.usage.images += 1
        try:
            raw = base64.b64decode(result.json()["data"][0]["b64_json"], validate=True)
            with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as image:
                suffix = "." + image.format.lower()
                image.verify()
        except (KeyError, IndexError, TypeError, ValueError, OSError):
            raise RuntimeError(
                "Expected an inline image in data[0].b64_json."
            ) from None
        path = output_path.with_suffix(suffix)
        path.write_bytes(raw)
        return path

    def render_hook(self, prompt, duration_sec, recipe, output_path, dry_run):
        if self.portrait:
            image = self.portrait
        elif dry_run or not self.settings.image.api_key:
            if not dry_run:
                log.warning("Missing UGC image key. Using the demo illustration.")
            image = _demo_image(output_path.with_suffix(".png"))
        else:
            image = self._image(prompt, output_path)
        return _animate(
            image, recipe.hook_motion_direction, round(duration_sec * 30), output_path
        )


class LocalClipsHookProvider(BaseHookProvider):
    def render_hook(self, prompt, duration_sec, recipe, output_path, dry_run):
        if self.reference:
            return normalize_clip_to_portrait(
                self.reference, output_path, round(duration_sec * 30)
            )
        if self.portrait:
            return _animate(
                self.portrait,
                recipe.hook_motion_direction,
                round(duration_sec * 30),
                output_path,
            )
        clips = list_hook_clips(self.hook_emotion)
        if clips:
            clip = clips[(recipe.variant_index - 1) % len(clips)]
            return normalize_clip_to_portrait(
                clip, output_path, round(duration_sec * 30)
            )
        log.warning("No local UGC hooks. Falling back to the handheld image provider.")
        return AIImageHandheldHookProvider(self.settings, self.usage).render_hook(
            prompt, duration_sec, recipe, output_path, dry_run
        )


class TalkingActorHookProvider(AIImageHandheldHookProvider):
    """Animate a selected actor with the measured speech track."""

    def render_hook(self, prompt, duration_sec, recipe, output_path, dry_run):
        cfg = self.settings.talking_actor
        source = self.portrait or self.reference
        if (
            dry_run
            or not talking_actor_ready(cfg)
            or not (source or self.settings.image.api_key)
        ):
            self.talking_actor_fallback = True
            log.warning(
                "Lip-sync unavailable (offline, missing gateway credentials or actor). "
                "Rendering a reaction without lip-sync."
            )
            if self.reference:
                return normalize_clip_to_portrait(
                    self.reference, output_path, round(duration_sec * 30)
                )
            return super().render_hook(
                prompt, duration_sec, recipe, output_path, dry_run
            )
        if not self.audio:
            raise ValueError("Talking actor requires a measured MP3.")
        spoken_sec = measure_audio_ms(self.audio) / 1000
        if spoken_sec > 30:
            raise ValueError(
                "Lip-sync is limited to 30 seconds. Shorten the script or use hook_then_demo."
            )
        source = source or self._image(prompt, output_path)
        native_mode = self.use_native_audio and cfg.provider == "xyq_cli"
        rendered = request_lipsync(
            cfg,
            audio=self.audio,
            source=source,
            prompt=prompt,
            duration_sec=spoken_sec,
            output_path=output_path.with_suffix(".source.mp4"),
            usage=self.usage,
            spoken_text=self.spoken_text,
            use_native_audio=native_mode,
            target_duration_sec=self.target_duration_sec,
        )
        target_sec = duration_sec
        if native_mode:
            native_mp3 = output_path.with_suffix(".native.mp3")
            if extract_audio_from_mp4(rendered, native_mp3):
                self.native_audio_path = native_mp3
                target_sec = (measure_audio_ms(native_mp3) + PAUSE_MS) / 1000
        return normalize_clip_to_portrait(
            rendered, output_path, round(target_sec * 30), hold_last_frame=True
        )


class ExternalI2VHookProvider(BaseHookProvider):
    """Synchronous gateway contract. POST the brief and receive MP4 bytes."""

    def render_hook(self, prompt, duration_sec, recipe, output_path, dry_run):
        cfg = self.settings.i2v
        if dry_run or not (cfg.endpoint and cfg.api_key):
            if not (cfg.endpoint and cfg.api_key):
                log.warning(
                    "Missing I2V endpoint or key. Falling back to the handheld image provider."
                )
            return AIImageHandheldHookProvider(
                self.settings, self.usage, portrait=self.portrait
            ).render_hook(prompt, duration_sec, recipe, output_path, dry_run)
        payload = {
            "prompt": prompt,
            "duration_sec": duration_sec,
            "aspect_ratio": "9:16",
        }
        if cfg.model:
            payload["model"] = cfg.model
        if self.portrait:
            payload["image_base64"] = base64.b64encode(
                self.portrait.read_bytes()
            ).decode("ascii")
        if self.audio and (cfg.send_audio or self.portrait):
            payload["audio_base64"] = base64.b64encode(self.audio.read_bytes()).decode(
                "ascii"
            )
        result = _post(cfg.endpoint, cfg.api_key, payload)
        self.usage.i2v += 1
        if result.content[4:8] != b"ftyp":
            raise RuntimeError("The I2V endpoint must return MP4 bytes.")
        source = output_path.with_suffix(".source.mp4")
        source.write_bytes(result.content)
        return normalize_clip_to_portrait(source, output_path, round(duration_sec * 30))


def get_hook_provider(
    mode: HookMode,
    settings: Settings,
    usage: Usage,
    *,
    audio: Path | None = None,
    portrait: Path | None = None,
    reference: Path | None = None,
    spoken_text: str = "",
    use_native_audio: bool = False,
    hook_emotion: HookEmotion = "auto",
    target_duration_sec: int | None = None,
) -> BaseHookProvider:
    return {
        "ai_image_handheld": AIImageHandheldHookProvider,
        "ai_talking_actor": TalkingActorHookProvider,
        "local_clips": LocalClipsHookProvider,
        "external_i2v": ExternalI2VHookProvider,
    }[mode](
        settings,
        usage,
        audio=audio,
        portrait=portrait,
        reference=reference,
        spoken_text=spoken_text,
        use_native_audio=use_native_audio,
        hook_emotion=hook_emotion,
        target_duration_sec=target_duration_sec,
    )
