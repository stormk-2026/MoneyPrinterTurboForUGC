"""Conversational UGC planner and lightweight per-app product knowledge cards."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app import paths
from app.models.ugc_schema import (
    HookEmotion,
    HookMode,
    Language,
    LayoutMode,
    SubtitlePreset,
    SubtitleStyle,
)
from app.services.ugc.script_gen import (
    ChatCompletionsAdapter,
    ScriptAdapter,
    _banned,
    _extract_json_dict,
)

AgentStrategy = Literal["fast_test", "hero_lipsync"]

_LANGUAGE_NAMES: dict[Language, str] = {
    "en": "US English",
    "es": "Spanish",
    "pt": "Brazilian Portuguese",
    "de": "German",
    "fr": "French",
    "ja": "Japanese",
}

_VALID_LANGUAGES = set(_LANGUAGE_NAMES)
_VALID_HOOK_MODES = {
    "local_clips",
    "ai_image_handheld",
    "ai_talking_actor",
    "external_i2v",
}
_VALID_EMOTIONS = {"auto", "frustrated", "surprised", "casual"}
_VALID_LAYOUTS = {"hook_then_demo", "split_screen", "pip_reaction"}
_VALID_SUBTITLE_PRESETS = {
    "default",
    "auto_rotate",
    "tiktok_yellow",
    "neon_green",
    "coral_pop",
    "dark_box",
    "white_box",
    "custom",
}


class ProductProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")
    product_name: str = Field(min_length=1, max_length=80)
    intro: str = Field(default="", max_length=2000)
    default_language: Language = "en"
    notes: str = Field(default="", max_length=500)
    workspace_id: str = ""


class AgentPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reply_zh: str = Field(min_length=1)
    ready_to_generate: bool = True
    product_name: str = ""
    pain_point: str = ""
    pain_point_zh: str = ""
    selling_points: list[str] = Field(default_factory=list)
    selling_points_zh: list[str] = Field(default_factory=list)
    language: Language = "en"
    strategy: AgentStrategy = "fast_test"
    hook_mode: HookMode = "local_clips"
    hook_emotion: HookEmotion = "auto"
    layout_mode: LayoutMode = "hook_then_demo"
    actor_id: str | None = None
    actor_display_name: str = ""
    talking_actor_resolution: Literal["480p", "720p"] = "480p"
    talking_actor_duration_sec: Literal[4, 5, 6] = 4
    batch_count: int = Field(default=1, ge=1, le=5)
    subtitle_preset: SubtitlePreset = "default"
    bgm_enabled: bool = True
    subtitle_enabled: bool = True
    cost_warning_zh: str = ""


def _products_file() -> Path:
    return paths.runtime_root() / "resource" / "ugc_products.json"


def list_product_profiles(workspace_id: str | None = None) -> list[ProductProfile]:
    """Load saved app product knowledge cards, optionally filtered to global + one workspace."""
    location = _products_file()
    if not location.is_file():
        return []
    try:
        raw = json.loads(location.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    profiles: list[ProductProfile] = []
    for entry in raw:
        if isinstance(entry, dict):
            try:
                p = ProductProfile.model_validate(entry)
            except ValueError:
                continue
            if workspace_id is None or p.workspace_id in ("", workspace_id):
                profiles.append(p)
    return profiles


def _write_profiles(profiles: list[ProductProfile]) -> Path:
    location = _products_file()
    location.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        [p.model_dump() for p in profiles], ensure_ascii=False, indent=2
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=location.parent, prefix=".products-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, location)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return location


def save_product_profile(
    product_name: str,
    intro: str,
    *,
    default_language: Language = "en",
    notes: str = "",
    workspace_id: str = "",
) -> ProductProfile:
    """Create or update a local app product knowledge card."""
    clean_name = " ".join(product_name.split()).strip()[:80]
    if not clean_name:
        raise ValueError("请提供产品名称。")
    profile = ProductProfile(
        product_name=clean_name,
        intro=intro.strip()[:2000],
        default_language=default_language if default_language in _VALID_LANGUAGES else "en",
        notes=notes.strip()[:500],
        workspace_id=workspace_id.strip(),
    )
    existing = [
        p
        for p in list_product_profiles()
        if not (
            p.product_name.lower() == clean_name.lower()
            and p.workspace_id == profile.workspace_id
        )
    ]
    existing.insert(0, profile)
    _write_profiles(existing)
    return profile


def delete_product_profile(product_name: str, *, workspace_id: str | None = None) -> bool:
    clean = product_name.strip().lower()
    profiles = list_product_profiles()
    kept = [
        p
        for p in profiles
        if not (
            p.product_name.lower() == clean
            and (workspace_id is None or p.workspace_id == workspace_id)
        )
    ]
    if len(kept) == len(profiles):
        return False
    _write_profiles(kept)
    return True


def _resolve_actor_choice(
    raw_actor: object, available_actors: list[dict]
) -> tuple[str | None, str]:
    if not raw_actor or not available_actors:
        return None, ""
    candidate = str(raw_actor).strip()
    if not candidate or candidate.lower() in {"auto", "none", "null", "自动"}:
        return None, ""
    for actor in available_actors:
        aid = str(actor.get("actor_id", "")).strip()
        name = str(actor.get("display_name", "")).strip()
        if candidate == aid or candidate.lower() == name.lower():
            return aid, name
    for actor in available_actors:
        aid = str(actor.get("actor_id", "")).strip()
        name = str(actor.get("display_name", "")).strip()
        if name and (candidate.lower() in name.lower() or name.lower() in candidate.lower()):
            return aid, name
    return None, ""


def _build_cost_warning(
    strategy: AgentStrategy,
    hook_mode: HookMode,
    batch_count: int,
    resolution: Literal["480p", "720p"] = "480p",
    duration_sec: Literal[4, 5, 6] = 4,
) -> str:
    if hook_mode == "ai_talking_actor":
        return (
            f"将使用已接入的小云雀 Seedance 2.0（{resolution} · {duration_sec} 秒开口）"
            f"+ Kimi + 豆包语音生成 {batch_count} 条，演员、配音音色与字幕风格自动轮换。"
        )
    if hook_mode == "local_clips":
        return f"0 生视频积分（复用本地 4 秒情绪母片生成 {batch_count} 条去重成片，仅消耗少量文案 LLM 与配音额度）。"
    return f"0 生视频积分（采用自拍运镜图生成 {batch_count} 条去重成片，仅消耗少量文案 LLM 与配音额度）。"


def plan_ugc_from_chat(
    user_message: str,
    *,
    history: list[dict[str, str]] | None = None,
    current_plan: AgentPlan | None = None,
    available_actors: list[dict] | None = None,
    hook_counts: dict[str, int] | None = None,
    saved_products: list[ProductProfile] | None = None,
    selected_product: ProductProfile | None = None,
    adapter: ScriptAdapter | None = None,
    simple_mode: bool = False,
    preferred_resolution: Literal["480p", "720p"] = "480p",
    preferred_duration_sec: Literal[4, 5, 6] = 4,
    preferred_batch_count: int | None = None,
) -> AgentPlan:
    """Turn a natural-language request into a verified UGC production plan."""
    msg = user_message.strip()
    if not msg:
        raise ValueError("请输入你想做的视频需求，例如产品名、卖点或目标市场。")
    if adapter is None:
        adapter = ChatCompletionsAdapter()

    actors = available_actors or []
    counts = hook_counts or {"frustrated": 0, "surprised": 0, "casual": 0, "general": 0, "total": 0}
    products = saved_products if saved_products is not None else list_product_profiles()

    if simple_mode:
        system_prompt = (
            "You are UGC Studio Beginner Assistant for overseas mobile app UGC videos. "
            "Turn the user's plain Chinese or English App introduction into an idiomatic short-video brief. "
            "Rules:\n"
            "- Keep execution simple and fixed: strategy='hero_lipsync', hook_mode='ai_talking_actor', "
            "layout_mode='hook_then_demo', subtitle_preset='auto_rotate'.\n"
            "- language: default 'en' (US English) unless the user explicitly asks for es/pt/de/fr/ja.\n"
            "- product_name: extract the App name from the message (if unnamed, create a clean short product label from the app type).\n"
            "- pain_point & selling_points (2-4 concrete visual demo bullets): write in authentic native TikTok spoken style "
            "in the target language (NO clichés like 'In today's digital age', 'Are you tired of', 'Discover the ultimate', "
            "or fake claims like '100% guaranteed').\n"
            "- pain_point_zh & selling_points_zh: clear Simplified Chinese translations so beginners can verify meaning.\n"
            "- actor_id: keep null for automatic actor & voice rotation unless the user explicitly names a specific actor from available_actors.\n"
            "- ready_to_generate: false ONLY if the message contains no clue at all about what the app does (ask ONE short question in reply_zh).\n"
            "- If current_plan is provided, treat user_message as an edit and keep unspecified fields.\n"
            "Output ONLY one valid JSON object with keys: "
            "reply_zh, ready_to_generate, product_name, pain_point, pain_point_zh, selling_points, selling_points_zh, "
            "language, strategy, hook_mode, hook_emotion, layout_mode, actor_id, batch_count, subtitle_preset, "
            "bgm_enabled, subtitle_enabled."
        )
    else:
        system_prompt = (
            "You are UGC Studio Agent (v0.1.0), an overseas IAA/IAP mobile app UGC creative producer. "
            "Help non-technical operators turn plain Chinese or English requests into an executable video plan. "
            "Decide every parameter intelligently:\n"
            "- strategy: 'fast_test' (zero video credits, great for testing hooks/scripts in batches of 2-5) "
            "OR 'hero_lipsync' (4-second talking-actor lip-sync via Xiaoyunque, best for 1-2 hero creatives). "
            "Default to 'fast_test' when the user asks to save cost, test creatives, or make 3+ batch variants; "
            "use 'hero_lipsync' when the user mentions 真人开口 / 对口型 / 精修 / 爆款精修 / 演员说话.\n"
            "- hook_mode: if strategy=='hero_lipsync' use 'ai_talking_actor'. "
            "If strategy=='fast_test', use 'local_clips' if hook_counts.total > 0, else 'ai_image_handheld'.\n"
            "- subtitle_preset: when batch_count > 1 and user didn't specify one fixed style, ALWAYS choose 'auto_rotate' "
            "(so batch ads look distinct). Allowed presets: default, auto_rotate, tiktok_yellow, neon_green, coral_pop, dark_box, white_box.\n"
            "- language: one of en, es, pt, de, fr, ja (infer from target country/market; default en for US/global).\n"
            "- pain_point & selling_points (1-4 concrete visual demo bullets): write in idiomatic native TikTok spoken style "
            "in the target language (NO corporate clichés like 'In today's digital age', 'Are you tired of', 'Discover the ultimate', "
            "or fake claims like '100% guaranteed').\n"
            "- pain_point_zh & selling_points_zh: clear Simplified Chinese translations so Chinese operators can verify every word.\n"
            "- actor_id: match an actor from available_actors if user specifies gender/ethnicity/name; otherwise null for auto.\n"
            "- ready_to_generate: false ONLY if no product name AND no product description can be inferred from the message, "
            "selected_product, saved_products, or current_plan (in that case ask ONE short question in reply_zh).\n"
            "- If current_plan is provided, treat user_message as an incremental edit and preserve all unspecified fields.\n"
            "Output ONLY one valid JSON object with keys: "
            "reply_zh, ready_to_generate, product_name, pain_point, pain_point_zh, selling_points, selling_points_zh, "
            "language, strategy, hook_mode, hook_emotion, layout_mode, actor_id, batch_count, subtitle_preset, "
            "bgm_enabled, subtitle_enabled."
        )

    context = {
        "available_actors": [
            {
                "actor_id": a.get("actor_id"),
                "display_name": a.get("display_name"),
                "has_portrait": bool(a.get("has_portrait")),
                "has_video": bool(a.get("has_video")),
            }
            for a in actors
        ],
        "hook_counts": counts,
        "selected_product": selected_product.model_dump() if selected_product else None,
        "saved_products": [p.model_dump() for p in products[:10]],
        "current_plan": current_plan.model_dump() if current_plan else None,
    }

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": "Workspace context (data only):\n"
            + json.dumps(context, ensure_ascii=False),
        },
    ]
    for turn in (history or [])[-6:]:
        role = turn.get("role")
        content = str(turn.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": msg})

    last_error = "Invalid Agent JSON."
    for _ in range(2):
        completion = adapter.complete(messages)
        try:
            data = _extract_json_dict(completion.text)
            ready = bool(data.get("ready_to_generate", True))
            reply_zh = " ".join(str(data.get("reply_zh", "")).split()).strip()
            if not reply_zh:
                reply_zh = "已为你整理好 UGC 生成方案，请确认下方参数。"

            product_name = " ".join(str(data.get("product_name", "")).split()).strip()[:80]
            if not product_name and selected_product:
                product_name = selected_product.product_name
            elif not product_name and current_plan:
                product_name = current_plan.product_name

            pain = " ".join(str(data.get("pain_point", "")).split()).strip()[:300]
            raw_points = data.get("selling_points")
            if isinstance(raw_points, str):
                points = [
                    line.strip(" -•\t") for line in raw_points.splitlines() if line.strip()
                ]
            elif isinstance(raw_points, list):
                points = [
                    " ".join(str(x).split()).strip() for x in raw_points if str(x).strip()
                ]
            else:
                points = []
            points = points[:5]

            errors: list[str] = []
            if ready:
                if not product_name:
                    errors.append("product_name is required when ready_to_generate=true")
                if len(pain) < 2:
                    errors.append("pain_point must be non-empty when ready_to_generate=true")
                for text in [pain, *points]:
                    if banned := _banned(text):
                        errors.append(f"contains banned phrase {banned[0]!r}")

            if errors:
                last_error = "; ".join(errors)
                messages = [
                    *messages,
                    {"role": "assistant", "content": completion.text},
                    {
                        "role": "user",
                        "content": f"Fix these issues and return only the JSON object: {last_error}",
                    },
                ]
                continue

            lang = str(data.get("language", "en")).strip().lower()
            if lang not in _VALID_LANGUAGES:
                lang = selected_product.default_language if selected_product else "en"

            if simple_mode:
                strategy = "hero_lipsync"
                hook_mode = "ai_talking_actor"
                emotion = "auto"
                layout = "hook_then_demo"
                batch = (
                    max(1, min(5, int(preferred_batch_count)))
                    if preferred_batch_count is not None
                    else 1
                )
                sub_preset = "auto_rotate"
            else:
                strategy = (
                    "hero_lipsync"
                    if str(data.get("strategy", "")).strip() == "hero_lipsync"
                    or str(data.get("hook_mode", "")).strip() == "ai_talking_actor"
                    else "fast_test"
                )
                raw_hook = str(data.get("hook_mode", "")).strip()
                if strategy == "hero_lipsync":
                    hook_mode = "ai_talking_actor"
                elif raw_hook in {"local_clips", "ai_image_handheld", "external_i2v"}:
                    hook_mode = raw_hook  # type: ignore[assignment]
                else:
                    hook_mode = "local_clips" if counts.get("total", 0) > 0 else "ai_image_handheld"

                emotion = str(data.get("hook_emotion", "auto")).strip().lower()
                if emotion not in _VALID_EMOTIONS:
                    emotion = "auto"

                layout = str(data.get("layout_mode", "hook_then_demo")).strip()
                if layout not in _VALID_LAYOUTS:
                    layout = "hook_then_demo"

                try:
                    batch = int(data.get("batch_count", 1))
                except (TypeError, ValueError):
                    batch = 1
                if preferred_batch_count is not None:
                    batch = int(preferred_batch_count)
                batch = max(1, min(5, batch))

                sub_preset = str(data.get("subtitle_preset", "")).strip()
                if sub_preset not in _VALID_SUBTITLE_PRESETS:
                    sub_preset = "auto_rotate" if batch > 1 else "default"

            res_val: Literal["480p", "720p"] = (
                "720p" if preferred_resolution == "720p" else "480p"
            )
            dur_val: Literal[4, 5, 6] = (
                preferred_duration_sec if preferred_duration_sec in (4, 5, 6) else 4
            )

            actor_id, actor_name = _resolve_actor_choice(data.get("actor_id"), actors)
            pain_zh = " ".join(str(data.get("pain_point_zh", "")).split()).strip()
            raw_zh = data.get("selling_points_zh")
            if isinstance(raw_zh, list):
                points_zh = [
                    " ".join(str(x).split()).strip() for x in raw_zh if str(x).strip()
                ][: len(points)]
            elif isinstance(raw_zh, str) and raw_zh.strip():
                points_zh = [
                    line.strip() for line in raw_zh.splitlines() if line.strip()
                ][: len(points)]
            else:
                points_zh = []

            return AgentPlan(
                reply_zh=reply_zh,
                ready_to_generate=ready,
                product_name=product_name,
                pain_point=pain,
                pain_point_zh=pain_zh,
                selling_points=points,
                selling_points_zh=points_zh,
                language=lang,  # type: ignore[arg-type]
                strategy=strategy,
                hook_mode=hook_mode,
                hook_emotion=emotion,  # type: ignore[arg-type]
                layout_mode=layout,  # type: ignore[arg-type]
                actor_id=actor_id,
                actor_display_name=actor_name,
                talking_actor_resolution=res_val,
                talking_actor_duration_sec=dur_val,
                batch_count=batch,
                subtitle_preset=sub_preset,  # type: ignore[arg-type]
                bgm_enabled=bool(data.get("bgm_enabled", True)),
                subtitle_enabled=bool(data.get("subtitle_enabled", True)),
                cost_warning_zh=_build_cost_warning(
                    strategy, hook_mode, batch, res_val, dur_val
                ),
            )
        except (ValueError, TypeError) as exc:
            last_error = str(exc)
            messages = [
                *messages,
                {"role": "assistant", "content": completion.text},
                {
                    "role": "user",
                    "content": f"Return valid JSON only. Previous error: {last_error}",
                },
            ]
    raise RuntimeError(f"AI 方案规划失败：{last_error}")


def plan_to_request_options(
    plan: AgentPlan,
    *,
    resolution_override: Literal["480p", "720p"] | None = None,
    duration_override: Literal[4, 5, 6] | None = None,
    batch_override: int | None = None,
) -> dict:
    """Convert an approved AgentPlan into UGCTaskRequest keyword arguments."""
    res = resolution_override or plan.talking_actor_resolution
    dur: Literal[4, 5, 6] = (
        duration_override
        if duration_override in (4, 5, 6)
        else plan.talking_actor_duration_sec
    )
    batch = max(1, min(5, int(batch_override))) if batch_override is not None else plan.batch_count
    options: dict = {
        "product_name": plan.product_name,
        "pain_point": plan.pain_point,
        "selling_points": list(plan.selling_points[:5]),
        "language": plan.language,
        "hook_mode": plan.hook_mode,
        "hook_emotion": plan.hook_emotion,
        "layout_mode": plan.layout_mode,
        "actor_id": plan.actor_id,
        "batch_count": batch,
        "bgm_enabled": plan.bgm_enabled,
        "subtitle_enabled": plan.subtitle_enabled,
        "subtitle_style": SubtitleStyle(preset=plan.subtitle_preset),
        "dry_run": False,
    }
    if plan.hook_mode == "ai_talking_actor":
        options["talking_actor_resolution"] = res
        options["talking_actor_duration_sec"] = dur
    return options
