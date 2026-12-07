"""Public contracts shared by the UGC API, Studio, and rendering pipeline."""

from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

Language = Literal["en", "es", "pt", "de", "fr", "ja"]
HookMode = Literal[
    "local_clips", "ai_image_handheld", "ai_talking_actor", "external_i2v"
]
HookEmotion = Literal["auto", "frustrated", "surprised", "casual"]
LayoutMode = Literal["hook_then_demo", "split_screen", "pip_reaction"]
Motion = Literal["zoom_in", "zoom_out", "pan_left", "pan_right"]
SubtitlePreset = Literal[
    "default",
    "auto_rotate",
    "tiktok_yellow",
    "neon_green",
    "coral_pop",
    "dark_box",
    "white_box",
    "custom",
]
SubtitlePosition = Literal["lower_third", "bottom", "center", "top", "custom"]
SubtitleAnimation = Literal["pop", "strong_pop", "none"]
TalkingActorResolution = Literal["480p", "720p", "1080p"]
TaskStatus = Literal["queued", "running", "completed", "failed"]
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _check_device_name(value: str) -> str:
    name = value.upper()
    if name in {"CON", "PRN", "AUX", "NUL"} or (
        name[:3] in {"LPT", "COM"} and name[3:].isdigit()
    ):
        raise ValueError("Reserved actor ID.")
    return value


ActorID = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$"),
    AfterValidator(_check_device_name),
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class SubtitleStyle(_Model):
    preset: SubtitlePreset = "default"
    font_name: str = ""
    font_size: int = Field(default=80, ge=40, le=110)
    position: SubtitlePosition = "lower_third"
    custom_position_pct: float = Field(default=76.0, ge=10.0, le=90.0)
    text_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    highlight_color: str = Field(default="#FFE600", pattern=r"^#[0-9A-Fa-f]{6}$")
    stroke_color: str = Field(default="#000000", pattern=r"^#[0-9A-Fa-f]{6}$")
    stroke_width: float = Field(default=5.0, ge=0.0, le=12.0)
    background_enabled: bool = False
    background_color: str = Field(default="#000000", pattern=r"^#[0-9A-Fa-f]{6}$")
    background_opacity: float = Field(default=0.75, ge=0.1, le=1.0)
    animation: SubtitleAnimation = "pop"
    uppercase: bool = False


class UGCTaskRequest(_Model):
    product_name: NonEmpty = Field(max_length=80)
    pain_point: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=2, max_length=300)
    ]
    selling_points: list[NonEmpty] = Field(default_factory=list, max_length=5)
    target_audience: NonEmpty = "general mobile users"
    language: Language = "en"
    voice_name: NonEmpty | None = None
    hook_mode: HookMode = "ai_image_handheld"
    hook_emotion: HookEmotion = "auto"
    layout_mode: LayoutMode = "hook_then_demo"
    talking_actor_resolution: TalkingActorResolution | None = None
    talking_actor_duration_sec: int | None = Field(default=None, ge=3, le=10)
    body_duration_sec: int | None = Field(default=None, ge=6, le=30)
    actor_id: ActorID | None = None
    actor_image_path: NonEmpty | None = None
    product_clips: list[NonEmpty] = Field(min_length=1, max_length=5)
    batch_count: int = Field(default=1, ge=1, le=5)
    bgm_enabled: bool = True
    bgm_volume: float = Field(default=0.12, ge=0.0, le=0.5)
    subtitle_enabled: bool = True
    subtitle_style: SubtitleStyle = Field(default_factory=SubtitleStyle)
    keep_temp: bool = False
    dry_run: bool = False


class UGCActorProfile(_Model):
    actor_id: ActorID
    display_name: NonEmpty
    gender: Literal["female", "male", "neutral"] = "female"
    language_tags: list[Language] = Field(default_factory=lambda: ["en"])
    default_voice: NonEmpty | None = None
    style_note: str = ""
    portrait_image: NonEmpty | None = None
    reference_video: NonEmpty | None = None


class UGCScript(_Model):
    hook_text: str
    body_text: str
    cta_text: str
    hook_visual_prompt: str


class WordTimestamp(_Model):
    word: NonEmpty
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def chronological(self):
        if self.start_ms >= self.end_ms:
            raise ValueError("end_ms must follow start_ms")
        return self


class DedupRecipe(_Model):
    variant_index: int = Field(ge=1, le=5)
    tts_rate_multiplier: float = Field(ge=0.98, le=1.08)
    hook_motion_direction: Motion
    crop_offset_pct: float = Field(ge=0.005, le=0.02)
    brightness_delta: float = Field(ge=-0.015, le=0.015)
    contrast_delta: float = Field(ge=0.98, le=1.02)
    bgm_file: str | None = None
    product_speed: float = Field(ge=1.10, le=1.25)
    unique_seed: NonEmpty


class UGCVariantResult(_Model):
    variant_index: int = Field(ge=1, le=5)
    video_path: NonEmpty
    file_md5: str = Field(pattern=r"^[a-f0-9]{32}$")
    total_duration_sec: float = Field(gt=0)
    hook_duration_sec: float = Field(gt=0)
    body_cta_duration_sec: float = Field(gt=0)
    dedup_recipe: DedupRecipe
    cost_usd_est: float = Field(ge=0)
    stage_timings_sec: dict[str, float]
    clean_hook_path: str | None = None
    native_audio_requested: bool = False
    native_audio_used: bool = False


class UGCTaskResult(_Model):
    task_id: NonEmpty
    status: TaskStatus
    script: UGCScript | None = None
    variants: list[UGCVariantResult] = Field(default_factory=list)
    total_cost_usd_est: float = Field(default=0, ge=0)
    total_elapsed_sec: float = Field(default=0, ge=0)
    cost_report_path: str | None = None
    error: str | None = None
