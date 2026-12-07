"""Standalone Streamlit workbench. Runs the shared pipeline in this session."""

import base64
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import streamlit as st

from app import paths
from app.services.ugc import library_templates
from app.services.ugc.object_store import ObjectStoreError
from app.models.ugc_schema import SubtitleStyle, UGCTaskRequest, UGCTaskResult
from app.services.ugc.actors import (
    clear_actors,
    delete_actor,
    list_actors,
    save_custom_actor,
    save_task_portrait,
    update_actor_profile,
)
from app.services.ugc.agent_planner import (
    AgentPlan,
    list_product_profiles,
    plan_to_request_options,
    plan_ugc_from_chat,
)
from app.services.ugc.cost_tracker import STAGES
from app.services.ugc.hook_library import (
    EMOTION_LABELS,
    EMOTION_TAGS,
    count_hook_clips,
    generate_reusable_emotion_hook,
    save_hook_clip_from_path,
    save_uploaded_hook_clip,
)
from app.services.ugc.model_catalog import (
    FISH_TTS_MODEL_PRESETS,
    VOLCENGINE_TTS_MODEL_PRESETS,
    XYQ_MODEL_PRESETS,
    discover_xyq_models,
    fetch_remote_models,
    preset_models,
)
from app.services.ugc.output_store import OutputExpired, clean_hook_source, signed_video
from app.services.ugc.pipeline import UGCPipeline
from app.services.ugc.rbac import (
    AuthUser,
    authenticate_user,
    create_user,
    create_workspace,
    delete_user,
    delete_workspace,
    list_visible_users,
    list_visible_workspaces,
    owner_configured,
    owner_username,
    refresh_auth_user,
    rename_workspace,
    update_user,
)
from app.services.ugc.script_gen import polish_product_brief, translate_to_chinese
from app.services.ugc.server_runtime import (
    max_concurrent_jobs,
    render_queue_snapshot,
    server_mode_enabled,
)
from app.services.ugc.settings import (
    env_overrides,
    export_team_setup_token,
    format_team_setup_txt,
    import_team_setup_token,
    load_settings,
    save_ugc_settings,
)
from app.services.ugc.subtitle_tiktok import (
    PRESET_DEFINITIONS,
    ROTATION_PRESETS,
    SUBTITLE_ANIMATION_LABELS,
    SUBTITLE_POSITION_LABELS,
    SUBTITLE_PRESET_LABELS,
    available_subtitle_fonts,
)
from app.services.ugc.talking_actor import find_xyq_cli
from app.services.ugc.tts_align import (
    EDGE_VOICE_PRESETS,
    FISH_VOICE_PRESETS,
    OPENAI_VOICE_PRESETS,
    VOLCENGINE_V3_VOICE_PRESETS,
    preview_voice,
    volcengine_voice_presets_for_model,
)

_LANGUAGES = {
    "en": "英语",
    "es": "西班牙语",
    "pt": "葡萄牙语",
    "de": "德语",
    "fr": "法语",
    "ja": "日语",
}
_HOOKS = {
    "ai_image_handheld": "AI 自拍图 · 手持运镜",
    "local_clips": "本地真人片段",
    "external_i2v": "外部图生视频",
}
_LAYOUTS = {
    "hook_then_demo": "经典分段（N+M）",
    "split_screen": "上下分屏",
    "pip_reaction": "画中画",
}
_CORE_SERVICES = {
    "llm": "文案 · LLM",
    "tts": "配音 · TTS",
    "talking_actor": "真人对口型",
}
_SERVICES = {
    **_CORE_SERVICES,
    "image": "自拍图 · Images",
    "i2v": "外部图生视频",
}
_LABELS = {
    "script": "生成并校验文案",
    "tts": "合成分段音轨",
    "hook": "制作开场画面",
    "compose": "剪辑产品录屏",
    "subtitles": "处理字幕",
    "mix": "混音与导出",
    "report": "校验成片与统计成本",
}


def _model_picker(
    section: str,
    provider_mode: str,
    current_model: str,
    fetched: list[str] | None,
    *,
    key_prefix: str,
) -> str:
    base_list = fetched if fetched else preset_models(section, provider_mode)
    choices: list[str] = []
    if current_model and current_model not in base_list:
        choices.append(current_model)
    for item in base_list:
        if item not in choices:
            choices.append(item)
    choices.append("__custom__")

    def _fmt(val: str) -> str:
        if val == "__custom__":
            return "自定义模型名称（下方手填）"
        if section == "talking_actor" and provider_mode == "xyq_cli":
            return XYQ_MODEL_PRESETS.get(val, val)
        if section == "tts" and provider_mode == "fish_audio":
            return FISH_TTS_MODEL_PRESETS.get(val, val)
        if section == "tts" and provider_mode == "volcengine":
            return VOLCENGINE_TTS_MODEL_PRESETS.get(val, val)
        return val

    default_idx = choices.index(current_model) if current_model in choices else 0
    picked = st.selectbox(
        "选择模型",
        choices,
        index=default_idx,
        format_func=_fmt,
        key=f"{key_prefix}_model_select",
    )
    if picked == "__custom__":
        return st.text_input(
            "自定义模型名称",
            "" if current_model in base_list else current_model,
            placeholder="输入服务商支持的模型 ID",
            key=f"{key_prefix}_model_custom",
        ).strip()
    return picked


def _save_and_rerun(
    section: str,
    options: dict,
    prices: dict,
    secret: str,
    clear: bool,
    revision: int,
) -> None:
    if secret and clear:
        st.error("请只选择更新或清除密钥。")
        return
    if secret or clear:
        options["api_key"] = secret
    try:
        save_ugc_settings({section: options, "prices": prices})
    except (OSError, ValueError):
        st.error("配置未保存。请检查输入和文件写入权限。")
    else:
        # Replace widget keys to discard submitted secrets even when placeholder stays identical.
        st.session_state["settings_revision"] = revision + 1
        st.session_state["saved_service"] = section
        st.rerun()


def _model_settings() -> None:
    if server_mode_enabled() and not _can_manage_api_keys():
        return
    try:
        saved = load_settings(use_env=False)
    except (OSError, ValueError):
        st.error("无法读取 config.toml。请检查文件格式与访问权限。")
        return
    show_adv = st.checkbox(
        "显示高级服务（自拍图 / 外部图生视频）",
        key="show_advanced_services",
    )
    visible_services = _SERVICES if show_adv else _CORE_SERVICES
    section = st.selectbox(
        "服务", visible_services, format_func=visible_services.get, key="service"
    )
    cfg = getattr(saved, section)
    if overrides := env_overrides():
        st.caption("以下环境变量优先于本地设置")
        st.text("\n".join(overrides))
    st.caption("逐项保存服务。密钥以明文存入本机 config.toml，请勿共享该文件。")
    if st.session_state.pop("saved_service", "") == section:
        st.success("已保存当前服务。")

    options, prices = {}, {}
    revision = st.session_state.get("settings_revision", 0)
    provider_mode = cfg.provider if section in ("talking_actor", "tts") else ""
    if section == "tts":
        tts_modes = {
            "edge": "Edge-TTS（免费免 Key · 精选多音色）",
            "volcengine": "火山豆包语音大模型（Seed-TTS V3 · 推荐）",
            "fish_audio": "Fish Audio（含免费 s3-pro-free 档）",
            "openai": "OpenAI 情绪 TTS（gpt-4o-mini-tts）",
            "elevenlabs": "ElevenLabs（Arcads 同款顶配）",
        }
        provider_mode = st.selectbox(
            "配音引擎",
            tts_modes,
            index=list(tts_modes).index(cfg.provider),
            format_func=tts_modes.get,
            key=f"tts_provider_{revision}",
        )
        if provider_mode == "edge":
            st.caption(
                "0 费用免 Key！推荐选新一代 Multilingual 音色（如 Ava / Andrew / Emma），比默认 Aria 自然得多。"
            )
        elif provider_mode == "volcengine":
            st.caption(
                "使用豆包语音控制台「API Key 管理」里点小眼睛复制出来的真实 API Key（不是 api-key-时间戳名称）。"
            )
        elif provider_mode == "fish_audio":
            st.caption(
                "在 Fish Audio 官网免费注册拿 Key 后，用 `s3-pro-free` 模型即可免费合成高自然度人声。"
            )
    elif section == "talking_actor":
        modes = {
            "gateway": "同步返回 MP4",
            "async_poll": "异步轮询",
            "xyq_cli": "小云雀 CLI（Seedance 音画驱动）",
        }
        provider_mode = st.selectbox(
            "网关协议",
            modes,
            index=list(modes).index(cfg.provider),
            format_func=modes.get,
            key=f"talking_provider_{revision}",
        )
        if provider_mode == "xyq_cli":
            if cli_path := find_xyq_cli(cfg.endpoint):
                st.caption(f"已检测到本机小云雀 CLI：`{cli_path}`")
            else:
                st.warning("未检测到 `pippit-tool-cli`，请先安装或在下方填写可执行文件路径。")

    if section == "llm":
        units = {
            "llm_input_per_million": "每百万输入 token",
            "llm_output_per_million": "每百万输出 token",
        }
    elif section == "tts":
        units = {"tts_per_thousand": "每千字符"}
    else:
        units = {f"{section}_per_call": "每次调用"}

    use_picker_flow = (
        section in ("llm", "image")
        or (section == "tts" and provider_mode != "edge")
        or (section == "talking_actor" and provider_mode == "xyq_cli")
    )

    if use_picker_flow:
        key_prefix = f"cfg_{section}_{provider_mode}_{revision}"
        fetched_map = st.session_state.setdefault("fetched_models", {})
        cache_key = f"{section}:{provider_mode}"
        if section in ("talking_actor", "tts"):
            options["provider"] = provider_mode

        secret, clear = "", False
        if section == "talking_actor" and provider_mode == "xyq_cli":
            current_cli = (
                ""
                if cfg.endpoint.lower().startswith(("http://", "https://"))
                else cfg.endpoint
            )
            options["endpoint"] = st.text_input(
                "CLI 路径（选填，留空自动检测）",
                current_cli,
                placeholder="pippit-tool-cli",
                key=f"{key_prefix}_cli",
            ).strip()
            secret = st.text_input(
                "小云雀 Access Key（XYQ_ACCESS_KEY）",
                type="password",
                placeholder="已保存，留空保留"
                if cfg.api_key
                else "填 XYQ_ACCESS_KEY，或留空复用本机登录态",
                key=f"{key_prefix}_secret",
            ).strip()
            clear = st.checkbox(
                "清除本机已保存的密钥",
                disabled=not cfg.api_key,
                key=f"{key_prefix}_clear",
            )
            if st.button(
                "检测本机小云雀可用模型",
                key=f"{key_prefix}_fetch",
                width="stretch",
                icon=":material/refresh:",
            ):
                models = discover_xyq_models(options["endpoint"])
                fetched_map[cache_key] = models
                st.success(f"已刷新 {len(models)} 个小云雀模型。")
            options["model"] = _model_picker(
                section,
                provider_mode,
                cfg.model or "Seedance_2.0_mini_lite",
                fetched_map.get(cache_key),
                key_prefix=key_prefix,
            )
            resolutions = ["480p", "720p", "1080p"]
            options["resolution"] = st.selectbox(
                "视频分辨率",
                resolutions,
                index=resolutions.index(cfg.resolution),
                help="480p 最省积分且足够手机前置自拍清晰度；720p/1080p 消耗更高。",
                key=f"{key_prefix}_res",
            )
            options["extract_frame_for_video"] = st.checkbox(
                "视频演员自动抽首帧图（防参考视频高倍扣费）",
                cfg.extract_frame_for_video,
                help="开启后把 MP4 演员抽一帧清晰照走图生视频，避免触发昂贵的「带参考视频」计费。",
                key=f"{key_prefix}_extract",
            )
            options["keep_native_audio"] = st.checkbox(
                "前段保留小云雀原生人声（豆包锁音色 + 100% 对口型）",
                cfg.keep_native_audio,
                help="仅在「经典分段（N+M）」生效：把配音传给小云雀作音色参考，保留小云雀原声并自动对齐前后响度，兼顾口型同步与前后音色一致。",
                key=f"{key_prefix}_native",
            )
            default_timeout = (
                max(cfg.timeout_sec, 600)
                if cfg.provider != "xyq_cli"
                else cfg.timeout_sec
            )
            options["timeout_sec"] = st.number_input(
                "总超时（秒）",
                min_value=1,
                value=default_timeout,
                help="小云雀视频生成通常需要 1–3 分钟，建议 300–600 秒。",
                key=f"{key_prefix}_timeout",
            )
        else:
            default_base = (
                "https://voice.cn-beijing.volces.com/api/v3"
                if section == "tts"
                and provider_mode == "volcengine"
                and (cfg.model == "" or "3.0" in cfg.model)
                and cfg.base_url
                in (
                    "",
                    "https://api.openai.com/v1",
                    "https://api.elevenlabs.io/v1",
                    "https://api.fish.audio/v1",
                    "https://openspeech.bytedance.com/api/v3/tts/unidirectional",
                )
                else (
                    "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
                    if section == "tts"
                    and provider_mode == "volcengine"
                    and cfg.base_url
                    in (
                        "",
                        "https://api.openai.com/v1",
                        "https://api.elevenlabs.io/v1",
                        "https://api.fish.audio/v1",
                    )
                    else (
                        "https://api.elevenlabs.io/v1"
                        if section == "tts"
                        and provider_mode == "elevenlabs"
                        and cfg.base_url == "https://api.openai.com/v1"
                        else (
                            "https://api.fish.audio/v1"
                            if section == "tts"
                            and provider_mode == "fish_audio"
                            and cfg.base_url == "https://api.openai.com/v1"
                            else cfg.base_url
                        )
                    )
                )
            )
            url_label = (
                "接口地址（按所选 2.0/3.0 自动路由，默认即可）"
                if section == "tts" and provider_mode == "volcengine"
                else "基础地址（Base URL）"
            )
            options["base_url"] = st.text_input(
                url_label,
                default_base,
                key=f"{key_prefix}_base_url",
            ).strip()
            secret = st.text_input(
                "API Key",
                type="password",
                placeholder="已保存，留空保留" if cfg.api_key else "本机尚未保存",
                key=f"{key_prefix}_secret",
            ).strip()
            clear = st.checkbox(
                "清除本机已保存的密钥",
                disabled=not cfg.api_key,
                key=f"{key_prefix}_clear",
            )
            can_fetch = section in ("llm", "image") or (
                section == "tts" and provider_mode in ("openai", "elevenlabs")
            )
            if can_fetch and st.button(
                "拉取可用模型列表",
                key=f"{key_prefix}_fetch",
                width="stretch",
                icon=":material/sync:",
                help="根据上方 Base URL 与 API Key（或已保存密钥）自动获取服务商可用模型。",
            ):
                effective_key = secret or cfg.api_key
                try:
                    with st.spinner("正在拉取模型列表…"):
                        models = fetch_remote_models(
                            section,
                            provider=provider_mode,
                            base_url=options["base_url"],
                            api_key=effective_key,
                        )
                    fetched_map[cache_key] = models
                    st.success(f"已拉取 {len(models)} 个模型，请在下方下拉选择。")
                except (ValueError, RuntimeError) as exc:
                    st.error(str(exc))

            current_model = cfg.model
            if section == "tts":
                if provider_mode == "volcengine" and current_model in (
                    "",
                    "gpt-4o-mini-tts",
                    "s3-pro-free",
                    "eleven_multilingual_v2",
                    "seed-tts-3.0",
                ):
                    current_model = "doubao-seed-tts-3.0"
                elif provider_mode == "elevenlabs" and current_model in (
                    "",
                    "gpt-4o-mini-tts",
                    "s3-pro-free",
                    "seed-tts-2.0",
                    "doubao-seed-tts-3.0",
                ):
                    current_model = "eleven_multilingual_v2"
                elif provider_mode == "fish_audio" and current_model in (
                    "",
                    "gpt-4o-mini-tts",
                    "eleven_multilingual_v2",
                    "seed-tts-2.0",
                    "doubao-seed-tts-3.0",
                ):
                    current_model = "s3-pro-free"
            options["model"] = _model_picker(
                section,
                provider_mode,
                current_model,
                fetched_map.get(cache_key),
                key_prefix=key_prefix,
            )

            if section == "image":
                options["size"] = st.text_input(
                    "图片尺寸", cfg.size, key=f"{key_prefix}_size"
                ).strip()
            elif section == "tts":
                if provider_mode == "volcengine":
                    volc_presets = volcengine_voice_presets_for_model(options["model"])
                    is_v3 = not options["model"] or "3.0" in options["model"]
                    volc_keys = list(volc_presets) + ["__custom__"]
                    volc_idx = (
                        volc_keys.index(cfg.voice)
                        if cfg.voice in volc_presets
                        else (
                            len(volc_keys) - 1
                            if cfg.voice and cfg.voice not in OPENAI_VOICE_PRESETS
                            else 0
                        )
                    )
                    picked = st.selectbox(
                        "豆包 3.0 美式音色预设" if is_v3 else "豆包 2.0 美式音色预设",
                        volc_keys,
                        index=volc_idx,
                        format_func=lambda k: (
                            "自定义 Speaker ID（下方填写）"
                            if k == "__custom__"
                            else volc_presets[k]
                        ),
                        key=f"{key_prefix}_volc_voice_{'v3' if is_v3 else 'v2'}",
                    )
                    custom_spk = st.text_input(
                        "自定义音色 ID（选填，可在豆包「音色库」复制）",
                        ""
                        if (
                            cfg.voice in volc_presets
                            or cfg.voice in OPENAI_VOICE_PRESETS
                        )
                        else cfg.voice,
                        placeholder=(
                            "留空使用上方预设音色（3.0 模型配 _v3_uranus_bigtts 音色）"
                            if is_v3
                            else "留空使用上方预设音色（2.0 模型需配 _uranus_bigtts 音色）"
                        ),
                        key=f"{key_prefix}_volc_custom_{'v3' if is_v3 else 'v2'}",
                    ).strip()
                    options["voice"] = (
                        custom_spk
                        if (picked == "__custom__" or custom_spk)
                        else picked
                    )
                elif provider_mode == "openai":
                    oai_keys = list(OPENAI_VOICE_PRESETS)
                    oai_idx = oai_keys.index(cfg.voice) if cfg.voice in oai_keys else 0
                    options["voice"] = st.selectbox(
                        "美式情绪音色",
                        oai_keys,
                        index=oai_idx,
                        format_func=OPENAI_VOICE_PRESETS.get,
                        key=f"{key_prefix}_oai_voice",
                    )
                    options["instructions"] = st.text_area(
                        "情绪与语气指令（gpt-4o-mini-tts 专属）",
                        cfg.instructions,
                        height=96,
                        key=f"{key_prefix}_instructions",
                    ).strip()
                elif provider_mode == "fish_audio":
                    fish_keys = list(FISH_VOICE_PRESETS) + ["__custom__"]
                    fish_idx = (
                        fish_keys.index(cfg.voice)
                        if cfg.voice in FISH_VOICE_PRESETS
                        else (len(fish_keys) - 1 if cfg.voice else 0)
                    )
                    picked = st.selectbox(
                        "音色预设",
                        fish_keys,
                        index=fish_idx,
                        format_func=lambda k: (
                            "自定义 Reference ID（下方填写）"
                            if k == "__custom__"
                            else FISH_VOICE_PRESETS[k]
                        ),
                        key=f"{key_prefix}_fish_voice",
                    )
                    custom_ref = st.text_input(
                        "自定义 Reference ID（选填）",
                        "" if cfg.voice in FISH_VOICE_PRESETS else cfg.voice,
                        placeholder="留空则使用上方所选预设音色",
                        key=f"{key_prefix}_fish_custom",
                    ).strip()
                    options["voice"] = (
                        custom_ref if (picked == "__custom__" or custom_ref) else picked
                    )
                else:
                    options["voice"] = st.text_input(
                        "音色 / Voice ID",
                        "" if cfg.voice in OPENAI_VOICE_PRESETS else cfg.voice,
                        help="填写 ElevenLabs 的 Voice ID（留空默认 Rachel）",
                        key=f"{key_prefix}_el_voice",
                    ).strip()

        for field, unit in units.items():
            prices[field] = st.number_input(
                f"{unit}单价（USD）",
                min_value=0.0,
                step=0.01,
                format="%.6f",
                value=getattr(saved.prices, field),
                key=f"{key_prefix}_price_{field}",
            )
        st.caption("单价仅用于估算。填 0 的项目不计入预估成本。")
        if st.button("保存配置", key="save_config", width="stretch"):
            _save_and_rerun(section, options, prices, secret, clear, revision)
    else:
        with st.form(
            f"config_{section}_{revision}",
            clear_on_submit=True,
            border=False,
        ):
            if section in ("talking_actor", "tts"):
                options["provider"] = provider_mode
            if section == "tts" and provider_mode == "edge":
                edge_keys = list(EDGE_VOICE_PRESETS)
                edge_default = (
                    edge_keys.index(cfg.voice) if cfg.voice in edge_keys else 0
                )
                options["voice"] = st.selectbox(
                    "免费精选音色",
                    edge_keys,
                    index=edge_default,
                    format_func=EDGE_VOICE_PRESETS.get,
                )
            else:
                options["endpoint"] = st.text_input(
                    "提交地址（Endpoint）", cfg.endpoint
                ).strip()
            if section == "talking_actor":
                options["status_endpoint"] = st.text_input(
                    "查询地址（异步轮询）",
                    cfg.status_endpoint,
                    help="与提交地址同源，并包含 {job_id}。",
                ).strip()
                options["timeout_sec"] = st.number_input(
                    "总超时（秒）",
                    min_value=1,
                    value=cfg.timeout_sec,
                )
            if section == "i2v":
                options["send_audio"] = st.checkbox(
                    "无演员照片时也发送开场音频",
                    cfg.send_audio,
                    help="使用演员照片时，会同时发送照片和开场音频。",
                )
            secret, clear = "", False
            if not (section == "tts" and provider_mode == "edge"):
                options["model"] = st.text_input("模型名称", cfg.model).strip()
                secret = st.text_input(
                    "API Key",
                    type="password",
                    placeholder="已保存，留空保留" if cfg.api_key else "本机尚未保存",
                ).strip()
                clear = st.checkbox("清除本机已保存的密钥", disabled=not cfg.api_key)
            for field, unit in units.items():
                prices[field] = st.number_input(
                    f"{unit}单价（USD）",
                    min_value=0.0,
                    step=0.01,
                    format="%.6f",
                    value=getattr(saved.prices, field),
                )
            st.caption("单价仅用于估算。填 0 的项目不计入预估成本。")
            submit = st.form_submit_button("保存配置", key="save_config", width="stretch")
        if submit:
            _save_and_rerun(section, options, prices, secret, clear, revision)

    if section == "tts":
        st.divider()
        preview_lang = st.selectbox(
            "试听语言", _LANGUAGES, format_func=_LANGUAGES.get, key="tts_preview_lang"
        )
        if st.button(
            "试听已保存配音（3 秒）",
            key="sidebar_tts_preview",
            width="stretch",
            icon=":material/volume_up:",
        ):
            try:
                effective = load_settings().tts
                with st.spinner("正在合成试听音频…"):
                    audio_bytes = preview_voice(effective, preview_lang)
                st.session_state["tts_preview_audio"] = (
                    audio_bytes,
                    f"{effective.provider} · {effective.voice or 'default'}",
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                _service_error("试听", exc)
        if preview_data := st.session_state.get("tts_preview_audio"):
            st.caption(f"试听结果：{preview_data[1]}")
            st.audio(preview_data[0], format="audio/mp3")


_GENDER_LABELS = {
    "female": "女",
    "male": "男",
    "neutral": "未指定",
}


@contextmanager
def _library_status(label: str):
    try:
        yield
    except ObjectStoreError:
        st.warning(f"{label}暂时无法连接，请稍后重试。")


def _load_actors_cached() -> dict:
    if server_mode_enabled() and not _current_auth_user():
        return {}
    if "actors" not in st.session_state:
        try:
            st.session_state["actors"] = {a.profile.actor_id: a for a in list_actors()}
        except (OSError, ValueError, RuntimeError):
            st.warning("演员库暂时无法读取，请稍后重试。")
            return {}
    return st.session_state["actors"]


def _actor_library(actors) -> None:
    if server_mode_enabled() and not _can_manage_api_keys():
        return
    if notice := st.session_state.pop("actor_edit_notice", ""):
        st.success(notice)
    if actors:
        # Browse a single asset at a time to avoid loading the whole video library.
        chosen = st.selectbox(
            "预览演员",
            list(actors),
            format_func=lambda k: actors[k].profile.display_name,
        )
        actor = actors[chosen]
        preview = actor.portrait_image or actor.reference_video
        if preview and preview.is_file() and preview.resolve() == preview:
            if actor.portrait_image:
                st.image(str(preview), width=180)
            else:
                st.video(str(preview), width=180, muted=True)
        st.text(actor.profile.default_voice or "按全局默认音色（未单独绑定）")
        with st.container(border=True):
            st.caption("绑定该演员专属音色（演员轮换时将自动匹配此音色）")
            gender_keys = list(_GENDER_LABELS)
            cur_gender = (
                actor.profile.gender if actor.profile.gender in gender_keys else "neutral"
            )
            edit_gender = st.selectbox(
                "性别标签",
                gender_keys,
                index=gender_keys.index(cur_gender),
                format_func=_GENDER_LABELS.get,
                key=f"edit_actor_gender_{chosen}",
            )
            voice_input_key = f"edit_actor_voice_{chosen}"
            preset_key = f"edit_actor_preset_{chosen}"
            st.session_state.setdefault(voice_input_key, actor.profile.default_voice or "")
            preset_options = ["__custom__"] + list(VOLCENGINE_V3_VOICE_PRESETS)
            default_preset = (
                actor.profile.default_voice
                if actor.profile.default_voice in VOLCENGINE_V3_VOICE_PRESETS
                else "__custom__"
            )
            st.session_state.setdefault(preset_key, default_preset)

            def _sync_actor_preset(p_key=preset_key, v_key=voice_input_key) -> None:
                val = st.session_state.get(p_key, "__custom__")
                if val != "__custom__":
                    st.session_state[v_key] = val

            st.selectbox(
                "豆包 3.0 音色快选",
                preset_options,
                format_func=lambda k: (
                    "自定义 / 下方手动输入"
                    if k == "__custom__"
                    else VOLCENGINE_V3_VOICE_PRESETS[k]
                ),
                key=preset_key,
                on_change=_sync_actor_preset,
            )
            edit_voice = st.text_input(
                "专属音色 ID（豆包 3.0 / 2.0 / Edge）",
                placeholder="例如：multi_female_dacey_v3_uranus_bigtts（留空则按性别自动轮换）",
                key=voice_input_key,
            )
            v1, v2 = st.columns(2)
            if v1.button(
                "保存音色",
                key="save_actor_voice",
                width="stretch",
                icon=":material/save:",
            ):
                try:
                    update_actor_profile(
                        chosen,
                        default_voice=edit_voice,
                        gender=edit_gender,  # type: ignore[arg-type]
                    )
                except (OSError, ValueError) as exc:
                    st.error(f"保存音色失败：{exc}")
                else:
                    st.session_state.pop("actors", None)
                    st.session_state["actor_edit_notice"] = (
                        f"已更新「{actor.profile.display_name}」的音色设置。"
                    )
                    st.rerun()
            if v2.button(
                "试听 3 秒",
                key="preview_actor_voice",
                width="stretch",
                icon=":material/volume_up:",
            ):
                try:
                    effective = load_settings().tts
                    target_voice = edit_voice.strip() or actor.profile.default_voice or None
                    with st.spinner("正在合成试听音频…"):
                        audio_bytes = preview_voice(
                            effective, "en", voice_name=target_voice
                        )
                    st.session_state["actor_voice_preview"] = (
                        audio_bytes,
                        f"{actor.profile.display_name} · {target_voice or effective.voice or 'default'}",
                    )
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    _service_error("试听", exc)
            if actor_preview := st.session_state.get("actor_voice_preview"):
                st.caption(f"试听：{actor_preview[1]}")
                st.audio(actor_preview[0], format="audio/mp3")
        a1, a2 = st.columns(2)
        if a1.button(
            "删除当前演员",
            key="delete_actor",
            width="stretch",
            icon=":material/delete:",
        ):
            try:
                delete_actor(chosen)
            except (OSError, ValueError) as exc:
                st.error(f"删除失败：{exc}")
            else:
                st.session_state.pop("actors", None)
                if st.session_state.get("actor") == f"actor:{chosen}":
                    st.session_state["actor"] = "auto"
                st.toast(f"已删除演员「{actor.profile.display_name}」。")
                st.rerun()
        if a2.button("刷新演员库", key="reload_actors", width="stretch"):
            st.session_state.pop("actors", None)
            st.rerun()
        if len(actors) >= 2:
            if st.button(
                f"清空全部演员（共 {len(actors)} 位）",
                key="clear_all_actors",
                width="stretch",
                icon=":material/delete_sweep:",
            ):
                try:
                    removed = clear_actors()
                except (OSError, ValueError) as exc:
                    st.error(f"清空失败：{exc}")
                else:
                    st.session_state.pop("actors", None)
                    st.session_state["actor"] = "auto"
                    st.toast(f"已清空全部 {removed} 位演员。")
                    st.rerun()
    else:
        st.caption("演员库为空。添加后可在生成设置中选用。")
        if st.button("刷新演员库", key="reload_actors"):
            st.session_state.pop("actors", None)
            st.rerun()
    st.markdown("**添加演员**")
    st.caption("只使用本人或已获授权的素材。入库文件将保存在本机供后续任务复用。")
    with st.form("new_actor", clear_on_submit=True, border=False):
        name = st.text_input("演员名", key="actor_name", max_chars=80)
        gender = st.selectbox(
            "性别标签",
            list(_GENDER_LABELS),
            index=2,
            format_func=_GENDER_LABELS.get,
            key="actor_gender",
        )
        voice = st.text_input(
            "默认音色（选填）",
            placeholder="例如：multi_female_dacey_v3_uranus_bigtts",
            key="actor_voice",
        )
        media = st.file_uploader(
            "正面照片或 3–8 秒视频",
            type=["png", "jpg", "jpeg", "webp", "mp4", "mov"],
            key="actor_media",
        )
        st.caption("照片 ≤ 20 MB，视频 ≤ 200 MB。")
        add = st.form_submit_button("保存到演员库", key="add_actor", width="stretch")
    if add:
        if not name.strip() or not media:
            st.error("请填写演员名并上传一份素材。")
            return
        try:
            actor = save_custom_actor(
                name.strip(),
                media.name,
                media.getvalue(),
                default_voice=voice.strip() or None,
                gender=gender,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            st.error("未能入库。请检查素材格式、文件名、大小和写入权限。")
            return
        st.session_state.pop("actors", None)
        st.session_state["added_actor"] = actor.profile.actor_id
        st.rerun()


def _local_tools() -> bool:
    if server_mode_enabled():
        return False
    return os.getenv("MPT_DESKTOP") == "1" or st.get_option("server.address") in (
        "127.0.0.1",
        "::1",
        "localhost",
    )


def _current_auth_user() -> AuthUser | None:
    user = st.session_state.get("ugc_auth_user")
    return user if isinstance(user, AuthUser) else None


def _can_manage_api_keys() -> bool:
    if server_mode_enabled():
        user = _current_auth_user()
        return user is not None and user.role == "owner"
    return _local_tools()


def _sync_server_scope(user: AuthUser) -> None:
    selected = st.session_state.get("ugc_active_workspace", "")
    if selected not in user.workspace_ids:
        selected = "" if user.role == "owner" else next(iter(user.workspace_ids), "")
    scope = (user.username, user.role, selected)
    if st.session_state.get("ugc_scope") != scope:
        # Drafts, uploads and rendered files belong to the previous principal / group.
        for key in list(st.session_state):
            if key not in ("ugc_auth_user", "ui_mode"):
                del st.session_state[key]
        st.session_state["ugc_scope"] = scope
    st.session_state["ugc_active_workspace"] = selected


def _server_scope() -> tuple[str, str, str]:
    """Recheck the principal and workspace before using a paid service or result."""
    principal = _current_auth_user()
    user = refresh_auth_user(principal) if principal and owner_configured() else None
    workspace = st.session_state.get("ugc_active_workspace", "")
    if user and (
        workspace in user.workspace_ids
        or (workspace == "" and (user.role == "owner" or not user.workspace_ids))
    ):
        scope = (user.username, user.role, workspace)
        if st.session_state.get("ugc_scope") == scope:
            return scope
    raise PermissionError("账号或工作组权限已变更，请刷新页面。")


def _select_workspace() -> None:
    st.session_state["ugc_active_workspace"] = st.session_state["ugc_workspace_choice"]


def _workspace_picker(user: AuthUser) -> None:
    labels = {"": "全局共享空间"} if user.role == "owner" else {}
    labels.update({ws.workspace_id: f"工作组 · {ws.name}" for ws in list_visible_workspaces(user)})
    if labels:
        selected = st.session_state["ugc_active_workspace"]
        st.selectbox(
            "当前工作组", list(labels), format_func=labels.get,
            index=list(labels).index(selected) if selected in labels else 0,
            key="ugc_workspace_choice", on_change=_select_workspace,
        )


def _service_error(action: str, error: Exception) -> None:
    if server_mode_enabled() and not _can_manage_api_keys():
        st.error(f"{action}失败，请联系工作台所有者检查服务配置。")
    else:
        st.error(f"{action}失败：{error}")


def _open_directory(name: str) -> None:
    if not _local_tools() or name not in ("ugc_tasks", "ugc_actors", "ugc_hooks"):
        raise ValueError("Unsupported local folder.")
    directory = (
        paths.storage_root() / name
        if name == "ugc_tasks"
        else paths.resource_directory(name)
    )
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(directory))
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run(
            [opener, str(directory)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )


def _reveal_file(file_path: Path) -> None:
    if not _local_tools():
        raise ValueError("Unsupported local action.")
    resolved = file_path.resolve()
    storage = paths.storage_root().resolve()
    if not resolved.is_file() or not resolved.is_relative_to(storage):
        raise ValueError("File is outside storage directory.")
    if sys.platform == "darwin":
        subprocess.run(
            ["open", "-R", str(resolved)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    elif sys.platform == "win32":
        subprocess.run(
            ["explorer.exe", f"/select,{resolved}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    else:
        subprocess.run(
            ["xdg-open", str(resolved.parent)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )


def _hook_library_panel(actors: dict) -> None:
    if server_mode_enabled() and not _can_manage_api_keys():
        return
    counts = count_hook_clips()
    st.caption(
        f"当前母片：痛点 `{counts['frustrated']}` · 惊喜 `{counts['surprised']}` · "
        f"轻松 `{counts['casual']}` · 通用 `{counts['general']}`（共 {counts['total']} 条）"
    )
    emotion_only = {tag: EMOTION_LABELS[tag] for tag in EMOTION_TAGS}

    st.markdown("**上传 4 秒真人母片**")
    with st.form("upload_hook_clip", clear_on_submit=True, border=False):
        up_emotion = st.selectbox(
            "归属情绪", emotion_only, format_func=emotion_only.get
        )
        up_label = st.text_input("备注名（选填）", placeholder="car_frustrated")
        up_file = st.file_uploader(
            "选择视频（MP4/MOV/MKV）", type=["mp4", "mov", "mkv"]
        )
        up_submit = st.form_submit_button("存入情绪母片库", width="stretch")
    if up_submit:
        if not up_file:
            st.error("请先选择一段视频文件。")
        else:
            try:
                saved_path = save_uploaded_hook_clip(
                    up_file.name, up_file.getvalue(), up_emotion, label=up_label
                )
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                st.error(f"入库失败：{exc}")
            else:
                st.success(f"已存入 `{up_emotion}/{saved_path.name}`")
                st.rerun()

    st.divider()
    st.markdown("**用小云雀攒通用 4 秒无声母片**")
    st.caption("花 1 次 480p 积分生成 4 秒纯表情反应片，后续多语种测款 0 成本无限复用。")
    if not actors:
        st.caption("请先在「真人演员库」上传 1 位演员照片或视频。")
        return
    gen_actor_id = st.selectbox(
        "选择演员",
        list(actors),
        format_func=lambda k: actors[k].profile.display_name,
        key="hook_gen_actor",
    )
    gen_emotion = st.selectbox(
        "目标情绪",
        emotion_only,
        format_func=emotion_only.get,
        key="hook_gen_emotion",
    )
    gen_scene = st.text_input(
        "自定义场景（选填，留空用默认提示词）",
        placeholder="e.g. sitting in a parked car, looking shocked at phone",
        key="hook_gen_scene",
    )
    if st.button(
        "生成 4 秒通用母片（小云雀）",
        key="generate_reusable_hook",
        width="stretch",
        icon=":material/auto_awesome:",
    ):
        actor = actors[gen_actor_id]
        source = actor.portrait_image or actor.reference_video
        if not source:
            st.error("当前演员缺少照片或视频素材。")
            return
        try:
            current_settings = load_settings()
            with st.spinner("正在调用小云雀生成 4 秒通用母片（约需 1–2 分钟）…"):
                saved_path = generate_reusable_emotion_hook(
                    source,
                    gen_emotion,
                    current_settings,
                    label=f"{actor.profile.display_name}_{gen_emotion}",
                    custom_scene=gen_scene,
                )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            st.error(f"生成失败：{exc}")
        else:
            st.success(f"已生成并存入 `{gen_emotion}/{saved_path.name}`！")
            st.rerun()


def _apply_studio_defaults_to_session(studio_cfg: dict, *, overwrite: bool) -> None:
    setter = st.session_state.__setitem__ if overwrite else st.session_state.setdefault
    setter("layout", studio_cfg.get("layout_mode", "hook_then_demo"))
    setter("language", studio_cfg.get("language", "en"))
    setter("talking", bool(studio_cfg.get("talking_actor_enabled", False)))
    setter("hook_select", studio_cfg.get("hook_mode", "ai_image_handheld"))
    setter("batch", int(studio_cfg.get("batch_count", 1)))
    preset = studio_cfg.get("subtitle_preset", "default")
    setter("sub_preset", preset)
    if overwrite or "sub_text_color" not in st.session_state:
        _sync_subtitle_preset()


def _team_setup_panel() -> None:
    st.caption("把管理员发来的配置口令（或 .txt 全文）粘贴进来，1 秒配好 LLM、配音和小云雀。")
    with st.form("team_token_import_form", clear_on_submit=True, border=False):
        pasted = st.text_area(
            "粘贴团队配置口令",
            key="team_token_input",
            height=74,
            placeholder="UGC-SETUP-v1.eJz...",
        )
        uploaded = st.file_uploader(
            "或直接上传配置 .txt / .json",
            type=["txt", "json"],
            key="team_token_file",
        )
        do_import = st.form_submit_button(
            "一键导入配置并生效",
            key="import_team_token",
            type="primary",
            width="stretch",
            icon=":material/bolt:",
        )
    if do_import:
        raw_text = pasted.strip()
        if not raw_text and uploaded is not None:
            try:
                raw_text = uploaded.getvalue().decode("utf-8")
            except UnicodeDecodeError:
                st.error("配置文件编码无效，请使用 UTF-8 格式的 .txt 文件。")
                raw_text = ""
        if raw_text:
            try:
                res = import_team_setup_token(raw_text)
            except (ValueError, OSError) as exc:
                st.error(f"导入失败：{exc}")
            else:
                st.session_state["settings_revision"] = (
                    st.session_state.get("settings_revision", 0) + 1
                )
                st.session_state.pop("exported_team_token", None)
                parts = []
                summary = res.get("summary") or {}
                if llm_info := summary.get("llm"):
                    parts.append(f"LLM({llm_info.get('model') or '已配'})")
                if tts_info := summary.get("tts"):
                    voice_label = tts_info.get("voice") or tts_info.get("model") or "默认音色"
                    parts.append(f"配音({tts_info.get('provider')}/{voice_label})")
                if ta_info := summary.get("talking_actor"):
                    parts.append(
                        f"对口型({ta_info.get('model') or ta_info.get('provider')}/{ta_info.get('resolution') or '480p'})"
                    )
                if studio_info := summary.get("studio"):
                    _apply_studio_defaults_to_session(studio_info, overwrite=True)
                    st.session_state["studio_defaults_loaded"] = True
                    lang_label = _LANGUAGES.get(studio_info.get("language", "en"), "英语")
                    sub_label = SUBTITLE_PRESET_LABELS.get(
                        studio_info.get("subtitle_preset", "default"), "默认"
                    ).split("（")[0]
                    talk_label = "对口型开" if studio_info.get("talking_actor_enabled") else "对口型关"
                    parts.append(
                        f"主界面默认({talk_label}/{sub_label}/{lang_label}/{studio_info.get('batch_count', 1)}条)"
                    )
                st.session_state["team_import_notice"] = (
                    "已一键导入并保存：" + " · ".join(parts)
                    if parts
                    else "已一键导入配置并保存。"
                )
                st.rerun()
        elif uploaded is None:
            st.error("请先粘贴团队配置口令或上传 .txt 文件。")

    if notice := st.session_state.pop("team_import_notice", ""):
        st.success(notice)

    st.divider()
    st.markdown("**管理员：导出配置给同事**")
    st.caption("默认导出当前本机已保存的 LLM、配音（含声音 ID）、小云雀配置。")
    include_studio = st.checkbox(
        "同时打包主界面默认设置（真人对口型 / 字幕轮换 / 版本数 / 目标语言）",
        value=False,
        key="export_include_studio_defaults",
        help="勾选后可把推荐的生成开关一并打进口令，同事导入后右侧不用手动调，直接传录屏点生成。",
    )
    studio_bundle: dict | None = None
    if include_studio:
        exp_talking = st.checkbox(
            "默认勾选「真人对口型」",
            value=True,
            key="export_studio_talking",
        )
        exp_sub_preset = st.selectbox(
            "默认字幕风格",
            list(SUBTITLE_PRESET_LABELS),
            index=list(SUBTITLE_PRESET_LABELS).index("auto_rotate"),
            format_func=SUBTITLE_PRESET_LABELS.get,
            key="export_studio_sub_preset",
        )
        e1, e2 = st.columns(2)
        cur_lang = st.session_state.get("language", "en")
        lang_keys = list(_LANGUAGES)
        exp_lang = e1.selectbox(
            "默认目标语言",
            lang_keys,
            index=lang_keys.index(cur_lang) if cur_lang in lang_keys else 0,
            format_func=_LANGUAGES.get,
            key="export_studio_language",
        )
        exp_batch = e2.number_input(
            "默认版本数",
            min_value=1,
            max_value=5,
            value=int(st.session_state.get("batch", 1)),
            step=1,
            key="export_studio_batch",
        )
        studio_bundle = {
            "layout_mode": st.session_state.get("layout", "hook_then_demo"),
            "language": exp_lang,
            "talking_actor_enabled": bool(exp_talking),
            "hook_mode": st.session_state.get("hook_select", "ai_image_handheld"),
            "subtitle_preset": exp_sub_preset,
            "batch_count": int(exp_batch),
        }
    if st.button(
        "生成团队配置口令",
        key="export_team_token",
        width="stretch",
        icon=":material/ios_share:",
    ):
        try:
            st.session_state["exported_team_token"] = export_team_setup_token(
                studio_defaults=studio_bundle
            )
        except (ValueError, OSError) as exc:
            st.error(f"导出失败：{exc}")
    if token := st.session_state.get("exported_team_token"):
        st.warning("口令包含本机已保存的 API Key，仅限公司内部发给同事，建议使用限额子 Key。")
        st.code(token, language=None)
        c1, c2 = st.columns([3, 2])
        c1.download_button(
            "下载 .txt 发给同事",
            data=format_team_setup_txt(token).encode("utf-8"),
            file_name="UGC_Studio_团队配置口令.txt",
            mime="text/plain",
            key="download_team_token_txt",
            width="stretch",
            icon=":material/download:",
        )
        if c2.button("隐藏口令", key="hide_team_token", width="stretch"):
            st.session_state.pop("exported_team_token", None)
            st.rerun()


def _actor_library_readonly(actors: dict) -> None:
    if not actors:
        st.caption("管理员暂未上传演员。")
        return
    chosen = st.selectbox(
        "查看演员形象",
        list(actors),
        format_func=lambda k: actors[k].profile.display_name,
        key="readonly_actor_preview",
    )
    actor = actors[chosen]
    preview = actor.portrait_image or actor.reference_video
    if preview and preview.is_file() and preview.resolve() == preview:
        if actor.portrait_image:
            st.image(str(preview), width=180)
        else:
            st.video(str(preview), width=180, muted=True)


def _rbac_management_panel(auth_user: AuthUser) -> None:
    is_owner = auth_user.role == "owner"
    workspaces = list_visible_workspaces(auth_user)
    ws_map = {ws.workspace_id: ws for ws in workspaces}
    users = list_visible_users(auth_user)

    if rbac_msg := st.session_state.pop("rbac_notice", ""):
        st.success(rbac_msg)

    tab_users, tab_ws = st.tabs(["人员管理", "工作组管理"])

    with tab_ws:
        if workspaces:
            for ws in workspaces:
                mgr_note = f" · 负责人 `{ws.owner_username}`" if is_owner else ""
                st.caption(f"📁 **{ws.name}**{mgr_note}")
        else:
            st.caption("暂无工作组，请先在下方新建一个工作组。")

        with st.form("rbac_create_ws_form", clear_on_submit=True, border=False):
            new_ws_name = st.text_input("新工作组名称", placeholder="例如：北美投放组", max_chars=60)
            mgr_choice = auth_user.username
            if is_owner:
                admin_opts = [auth_user.username] + [
                    u["username"] for u in users if u["role"] == "admin"
                ]
                mgr_choice = st.selectbox(
                    "归属负责人",
                    admin_opts,
                    format_func=lambda u: f"{u}（所有者）" if u == auth_user.username else f"{u}（管理员）",
                )
            if st.form_submit_button("新建工作组", key="rbac_create_ws_btn", width="stretch"):
                try:
                    ws = create_workspace(auth_user, new_ws_name, manager_username=mgr_choice)
                except (ValueError, PermissionError, OSError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["rbac_notice"] = f"已创建工作组「{ws.name}」。"
                    st.rerun()

        if workspaces:
            st.divider()
            pick_ws = st.selectbox(
                "选择要修改 / 删除的工作组",
                list(ws_map),
                format_func=lambda wid: ws_map[wid].name,
                key="rbac_edit_ws_select",
            )
            rename_val = st.text_input(
                "重命名为",
                value=ws_map[pick_ws].name,
                key=f"rbac_rename_ws_{pick_ws}",
                max_chars=60,
            )
            w1, w2 = st.columns(2)
            if w1.button("保存改名", key="rbac_rename_ws_btn", width="stretch"):
                try:
                    updated = rename_workspace(auth_user, pick_ws, rename_val)
                except (ValueError, PermissionError, OSError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["rbac_notice"] = f"已重命名为「{updated.name}」。"
                    st.rerun()
            if w2.button("删除工作组", key="rbac_delete_ws_btn", width="stretch"):
                try:
                    delete_workspace(auth_user, pick_ws)
                except (ValueError, PermissionError, OSError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["rbac_notice"] = f"已删除工作组「{ws_map[pick_ws].name}」。"
                    st.rerun()

    with tab_users:
        if users:
            role_cn = {"admin": "管理员", "member": "团队成员"}
            for u in users:
                state_tag = "" if u["active"] else " [已停用]"
                ws_str = "、".join(u["workspace_names"]) or "未分配工作组"
                st.caption(
                    f"👤 **{u['display_name']}** (`{u['username']}` · {role_cn[u['role']]}{state_tag}) · {ws_str}"
                )
        else:
            st.caption("暂无下级账号，可在下方添加。")

        st.markdown("**新增人员**")
        with st.form("rbac_create_user_form", clear_on_submit=True, border=False):
            new_uname = st.text_input("登录账号（英文/数字）", placeholder="例如：boss 或 alice", max_chars=32)
            new_dname = st.text_input("显示名称", placeholder="例如：王总 / 运营小李", max_chars=60)
            new_pwd = st.text_input("初始密码（至少 4 位）", type="password")
            if is_owner:
                new_role = st.selectbox(
                    "角色身份",
                    ["admin", "member"],
                    format_func=lambda r: "管理员（老板/主管：管自己的工作组和成员）"
                    if r == "admin"
                    else "团队成员（仅使用和生成视频）",
                )
                auto_ws = st.text_input(
                    "为新管理员自动创建工作组（选填）",
                    placeholder="例如：老板投放组",
                    max_chars=60,
                )
            else:
                new_role = "member"
                auto_ws = ""
            selected_ws_ids = st.multiselect(
                "分配工作组",
                list(ws_map),
                default=list(ws_map)[:1] if (not is_owner and ws_map) else [],
                format_func=lambda wid: ws_map[wid].name,
            )
            if st.form_submit_button("添加人员", key="rbac_create_user_btn", width="stretch"):
                try:
                    created = create_user(
                        auth_user,
                        username=new_uname,
                        display_name=new_dname,
                        password=new_pwd,
                        role=new_role,  # type: ignore[arg-type]
                        workspace_ids=selected_ws_ids,
                        auto_create_workspace_name=auto_ws,
                    )
                except (ValueError, PermissionError, OSError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["rbac_notice"] = (
                        f"已添加账号 `{created['username']}`（{created['display_name']}）。"
                    )
                    st.rerun()

        if users:
            st.divider()
            st.markdown("**修改 / 删除人员**")
            user_map = {u["username"]: u for u in users}
            pick_u = st.selectbox(
                "选择账号",
                list(user_map),
                format_func=lambda uname: f"{user_map[uname]['display_name']} ({uname})",
                key="rbac_edit_user_select",
            )
            u_info = user_map[pick_u]
            with st.form(f"rbac_edit_user_form_{pick_u}", border=False):
                ed_name = st.text_input("显示名称", value=u_info["display_name"], max_chars=60)
                ed_pwd = st.text_input("重置密码（留空不改）", type="password")
                valid_defaults = [w for w in u_info["workspace_ids"] if w in ws_map]
                ed_ws = st.multiselect(
                    "所属工作组",
                    list(ws_map),
                    default=valid_defaults,
                    format_func=lambda wid: ws_map[wid].name,
                )
                ed_active = st.checkbox("允许登录（启用账号）", value=bool(u_info["active"]))
                if st.form_submit_button("保存人员修改", key="rbac_update_user_btn", width="stretch"):
                    try:
                        update_user(
                            auth_user,
                            pick_u,
                            display_name=ed_name,
                            password=ed_pwd or None,
                            workspace_ids=ed_ws if u_info["role"] == "member" else None,
                            active=ed_active,
                        )
                    except (ValueError, PermissionError, OSError) as exc:
                        st.error(str(exc))
                    else:
                        st.session_state["rbac_notice"] = f"已更新账号 `{pick_u}`。"
                        st.rerun()
            if st.button(
                f"删除账号 `{pick_u}`",
                key="rbac_delete_user_btn",
                width="stretch",
                icon=":material/person_remove:",
            ):
                try:
                    delete_user(auth_user, pick_u)
                except (ValueError, PermissionError, OSError) as exc:
                    st.error(str(exc))
                else:
                    st.session_state["rbac_notice"] = f"已删除账号 `{pick_u}`。"
                    st.rerun()


_TEMPLATE_WIDGETS = {
    "layout_mode": "layout", "batch_count": "batch", "language": "language",
    "hook_emotion": "hook_emotion", "talking_actor_duration_sec": "talking_duration",
    "body_duration_sec": "body_duration", "bgm_enabled": "bgm_enabled",
    "subtitle_enabled": "subtitle_enabled",
}


def _templates_panel() -> None:
    try:
        names = library_templates.list_templates()
        if names:
            name = st.selectbox("制作模板", names, key="shared_template")
            if st.button("应用到专业表单", key="template_apply"):
                options = library_templates.load_template(name)
                for field, widget in _TEMPLATE_WIDGETS.items():
                    if field in options:
                        st.session_state[widget] = options[field]
                if hook := options.get("hook_mode"):
                    st.session_state["talking"] = hook == "ai_talking_actor"
                    if hook != "ai_talking_actor":
                        st.session_state["hook_select"] = hook
                if preset := options.get("subtitle_style", {}).get("preset"):
                    st.session_state["sub_preset"] = preset
                    _sync_subtitle_preset()
                st.success("制作模板已应用。")
        else:
            st.caption("暂无共享制作模板。")
        if not _can_manage_api_keys():
            return
        title = st.text_input("模板文件名（.json）", key="template_filename", placeholder="fast-test.json")
        upload = st.file_uploader("导入制作模板 JSON（可选）", type=["json"], key="template_upload")
        if st.button("保存共享模板", key="template_save", help="默认保存当前专业表单的制作参数。上传 JSON 时使用文件内容，同名模板将更新。"):
            if upload:
                if upload.size > library_templates.MAX_TEMPLATE_BYTES:
                    raise ValueError("模板文件不能超过 64 KiB。")
                library_templates.save_template(title or upload.name, upload.getvalue())
            else:
                options = {field: st.session_state[key] for field, key in _TEMPLATE_WIDGETS.items() if key in st.session_state}
                options["hook_mode"] = "ai_talking_actor" if st.session_state.get("talking") else st.session_state.get("hook_select", "ai_image_handheld")
                options["subtitle_style"] = {"preset": st.session_state.get("sub_preset", "default")}
                library_templates.save_template(title, json.dumps(options).encode("utf-8"))
            st.rerun()
        if names and st.button("删除选中模板", key="template_delete"):
            library_templates.delete_template(name)
            st.rerun()
    except (ValueError, RuntimeError, OSError) as exc:
        _service_error("制作模板操作", exc)


def _sidebar() -> dict:
    actors = _load_actors_cached()
    with st.sidebar:
        st.subheader("工作台管理")
        if not server_mode_enabled() or _current_auth_user():
            with st.expander("共享制作模板"):
                _templates_panel()
        if server_mode_enabled():
            auth_user = _current_auth_user()
            if auth_user is None:
                return actors
            role_label = {
                "owner": "所有者",
                "admin": "管理员",
                "member": "团队成员",
            }[auth_user.role]
            q = render_queue_snapshot()
            st.caption(
                f"账号：**{auth_user.display_name}**（{role_label}）  \n"
                f"渲染并发 `{q['active']}/{q['limit']}`"
                + (f"（排队 {q['waiting']}）" if q["waiting"] else "")
            )
            _workspace_picker(auth_user)
            if st.button("退出登录", key="server_logout", width="stretch", icon=":material/logout:"):
                _logout_current_user()
            if auth_user.role in ("owner", "admin"):
                panel_title = (
                    "人员与工作组管理（所有者）"
                    if auth_user.role == "owner" else "我的工作组与团队成员"
                )
                with st.expander(panel_title, icon=":material/groups:"):
                    _rbac_management_panel(auth_user)
            if auth_user.role != "owner":
                with st.expander("浏览可用演员形象", icon=":material/person:"), _library_status("演员库"):
                    _actor_library_readonly(actors)
                with _library_status("母片库"):
                    counts = count_hook_clips()
                    st.caption(
                        f"共享情绪母片：共 {counts['total']} 条（共享素材由所有者维护）。"
                    )
                return actors
        elif not _local_tools():
            st.caption(
                "在桌面版或绑定本机地址 127.0.0.1 的工作台中，可管理密钥、演员和本地目录。"
            )
            return actors
        try:
            needs_setup = not bool(load_settings().llm.api_key)
        except ValueError:
            needs_setup = False
        if not server_mode_enabled():
            with st.expander(
                "团队一键配置（粘贴口令即用）",
                expanded=needs_setup,
                icon=":material/vpn_key:",
            ):
                _team_setup_panel()
        if _can_manage_api_keys():
            with st.expander("模型与 API Key 设置", icon=":material/key:"):
                _model_settings()
        with st.expander("真人演员库", icon=":material/person:"), _library_status("演员库"):
            _actor_library(actors)
        with st.expander("本地情绪母片库（0 成本测款）", icon=":material/video_library:"), _library_status("母片库"):
            _hook_library_panel(actors)
        if _local_tools():
            with st.expander("本地目录", icon=":material/folder_open:"):
                for folder, label in (
                    ("ugc_tasks", "成品输出目录"),
                    ("ugc_actors", "真人演员目录"),
                    ("ugc_hooks", "本地 Hook 素材目录"),
                ):
                    if st.button(label, key=folder, width="stretch"):
                        try:
                            _open_directory(folder)
                        except (OSError, ValueError, subprocess.SubprocessError):
                            st.error("无法打开目录。请检查文件管理器和目录权限。")
    return actors


def _run(options: dict, files, portrait=None) -> UGCTaskResult:
    scope = _server_scope() if server_mode_enabled() else None
    if scope and options.get("actor_image_path") is not None:
        raise ValueError("请通过本次上传照片选择临时演员。")
    options = dict(options)
    pipeline = UGCPipeline()
    waiting_hint = (
        "当前有其他同事正在渲染，正在排队等待空闲槽位…"
        if server_mode_enabled() and render_queue_snapshot()["active"] >= max_concurrent_jobs()
        else "正在保存录屏…"
    )
    progress = st.progress(0.0, text=waiting_hint)

    def update(stage, index, fraction):
        prefix = f"版本 {index}/{request.batch_count}  ·  " if index else ""
        progress.progress(
            fraction,
            text=f"{prefix}第 {STAGES.index(stage) + 1}/7 步  ·  {_LABELS[stage]}",
        )

    folder = pipeline.create_task()
    try:
        if portrait:
            path = save_task_portrait(
                folder / "tmp", portrait.name, portrait.getvalue()
            )
            options["actor_image_path"] = str(path)
        clips = []
        for i, upload in enumerate(files):
            # Never use client-supplied names. Two uploads may share a name.
            path = folder / "tmp" / f"recording_{i + 1}.mp4"
            path.write_bytes(upload.getbuffer())
            clips.append(str(path))
        request = UGCTaskRequest(**options, product_clips=clips)
    except Exception:
        progress.empty()
        shutil.rmtree(folder)
        raise
    try:
        result = pipeline.run(request, task_id=folder.name, on_progress=update)
    finally:
        progress.empty()
    if scope:
        if _server_scope() != scope or result.task_id != folder.name:
            raise PermissionError("任务访问权限已变更。")
        st.session_state["ugc_result_owner"] = (scope, folder.name)
    return result


def _private_video(path: Path, task_id: str, index: int) -> None:
    # Streamlit's normal media URLs are bearer links. Deliver a selected MP4 over
    # this authenticated WebSocket instead. The filename and index are server-generated.
    if not st.button("预览并下载 MP4", key=f"private_video_{task_id}_{index}", width="stretch"):
        return
    payload = base64.b64encode(path.read_bytes()).decode("ascii")
    st.iframe(
        "<style>body{margin:0;font:16px sans-serif}video{width:100%;max-height:420px}"
        "a{display:block;padding:8px;color:#8470ff}</style>"
        f'<video controls playsinline src="data:video/mp4;base64,{payload}"></video>'
        f'<a download="UGC_Studio_{task_id[:6]}_variant_{index}.mp4">下载 MP4</a>'
        "<script>document.querySelector('a').href=document.querySelector('video').src</script>",
        alt="成片预览与下载",
    )


def _results(result: UGCTaskResult, dry_run: bool = False) -> None:
    task_folder = None
    if server_mode_enabled():
        try:
            scope = _server_scope()
            if st.session_state.get("ugc_result_owner") != (scope, result.task_id):
                return
            task_folder = UGCPipeline().task_directory(result.task_id)
        except (PermissionError, ValueError):
            return
    st.subheader("最近一次生成")
    report = {}
    if result.cost_report_path:
        ledger = task_folder / "cost_report.json" if task_folder else Path(result.cost_report_path)
        try:
            if not ledger.is_symlink():
                report = json.loads(ledger.read_text(encoding="utf-8"))
                if task_folder:
                    # The embedded pipeline result contains absolute server paths.
                    report.pop("result", None)
        except (OSError, ValueError):
            st.warning("成本报告已移动、损坏或删除。")
    layout = _LAYOUTS.get(report.get("layout_mode"), "")
    prefix = f"{layout}  ·  " if layout else ""
    st.caption(
        f"{prefix}任务 `{result.task_id}`  ·  总耗时 {result.total_elapsed_sec:.1f} 秒"
        f"  ·  预估总成本 USD {result.total_cost_usd_est:.5f}"
    )
    if result.status == "failed":
        st.error("任务中断，请检查录屏格式、配置或服务连接。")
        if not task_folder or _can_manage_api_keys():
            st.text(result.error)
    if report.get("talking_actor_fallback"):
        st.warning(
            "本次未生成对口型，已使用反应片段或运镜图。真实模式请检查对口型网关与演员素材。"
        )
    elif report.get("native_audio_requested"):
        variants_report = report.get("variants") or []
        silent_fallback = any(
            v.get("native_audio_requested") and not v.get("native_audio_used")
            for v in variants_report
        )
        if silent_fallback:
            st.warning(
                "已开启「前段保留小云雀原生人声」，但当前模型返回的开场视频不含音轨，"
                "已自动回退为外挂配音（建议改用 Seedance_2.5）。"
            )
        elif report.get("native_audio_used"):
            st.info("前段已命中并保留小云雀原生人声（豆包锁音色 + 100% 对口型）。")
    if result.script:
        with st.expander("口播文案", expanded=True):
            for col, label, line in zip(
                st.columns([1, 2, 1]),
                ("Hook · 开场", "Body · 演示", "CTA · 引导"),
                (
                    result.script.hook_text,
                    result.script.body_text,
                    result.script.cta_text,
                ),
            ):
                col.markdown(f"**{label}**")
                col.text(line)
            if st.button(
                "翻译口播文案为中文",
                key=f"translate_script_{result.task_id}",
                icon=":material/translate:",
            ):
                try:
                    with st.spinner("正在翻译口播文案…"):
                        translated = translate_to_chinese(
                            {
                                "hook_text": result.script.hook_text,
                                "body_text": result.script.body_text,
                                "cta_text": result.script.cta_text,
                            }
                        )
                    st.session_state.setdefault("ugc_script_zh", {})[
                        result.task_id
                    ] = translated
                except (ValueError, RuntimeError) as exc:
                    _service_error("翻译", exc)
            script_zh = st.session_state.get("ugc_script_zh", {}).get(result.task_id)
            if script_zh:
                st.divider()
                st.caption("中文对照")
                for col, label, line in zip(
                    st.columns([1, 2, 1]),
                    ("Hook · 中文", "Body · 中文", "CTA · 中文"),
                    (
                        script_zh.get("hook_text", ""),
                        script_zh.get("body_text", ""),
                        script_zh.get("cta_text", ""),
                    ),
                ):
                    col.markdown(f"**{label}**")
                    col.text(line)
    if result.variants:
        cards = st.columns(
            len(result.variants), border=True, width=350 * len(result.variants)
        )
        for col, v in zip(cards, result.variants):
            with col:
                st.markdown(f"**版本 {v.variant_index:02d}**")
                path = task_folder / f"variant_{v.variant_index}.mp4" if task_folder else Path(v.video_path)
                if result.status != "completed":
                    continue
                try:
                    cloud_url = signed_video(path.parent, v.variant_index)
                except OutputExpired as exc:
                    st.info(str(exc))
                    continue
                except (OSError, ValueError, RuntimeError):
                    st.warning("暂时无法读取成片，请稍后重试。")
                    continue
                if cloud_url:
                    st.video(cloud_url)
                    st.link_button("打开 / 下载 MP4", cloud_url, icon=":material/download:")
                    st.caption("成片保留 48 小时。链接失效后，点击下方按钮重新获取。")
                    st.button("刷新下载链接", key=f"refresh_{result.task_id}_{v.variant_index}")
                elif path.is_symlink() or not path.is_file():
                    st.warning("成片已移动或删除。")
                    continue
                elif task_folder:
                    _private_video(path, result.task_id, v.variant_index)
                else:
                    st.video(str(path))
                native_note = ""
                if v.native_audio_used:
                    native_note = "  \n前段音频：小云雀原声（对口型）"
                elif v.native_audio_requested:
                    native_note = "  \n前段音频：模型无音轨，已回退外挂配音"
                sub_note = ""
                actor_note = ""
                res_note = ""
                variants_report = report.get("variants") or []
                if len(variants_report) >= v.variant_index:
                    v_rep = variants_report[v.variant_index - 1]
                    sub_preset = v_rep.get("subtitle_preset")
                    if sub_preset in SUBTITLE_PRESET_LABELS:
                        sub_note = f"  \n字幕风格：{SUBTITLE_PRESET_LABELS[sub_preset]}"
                    actor_name = v_rep.get("actor_name")
                    voice_name = v_rep.get("voice_name")
                    if actor_name:
                        actor_note = f"  \n演员：{actor_name}"
                        if voice_name:
                            actor_note += f"（{voice_name}）"
                    elif voice_name:
                        actor_note = f"  \n音色：{voice_name}"
                    if ta_res := v_rep.get("talking_actor_resolution"):
                        ta_dur = v_rep.get("talking_actor_duration_sec")
                        dur_suffix = f" · {ta_dur} 秒开口" if ta_dur else ""
                        res_note = f"  \n对口型：{ta_res}{dur_suffix}"
                st.caption(
                    f"片长 {v.total_duration_sec:.2f} 秒  \n"
                    f"耗时 {sum(v.stage_timings_sec.values()):.1f} 秒  \n"
                    f"MD5 `{v.file_md5[:8]}`  \n"
                    f"预估 USD {v.cost_usd_est:.5f}{actor_note}{res_note}{native_note}{sub_note}"
                )
                if not task_folder and not cloud_url:
                    st.download_button(
                        "下载 MP4",
                        data=path.read_bytes(),
                        file_name=f"UGC_Studio_{result.task_id[:6]}_{path.name}",
                        mime="video/mp4",
                        key=f"{result.task_id}_{v.variant_index}",
                        on_click="ignore",
                        width="stretch",
                        icon=":material/download:",
                    )
                if not cloud_url and _local_tools():
                    reveal_label = "在访达中显示视频" if sys.platform == "darwin" else "打开视频所在目录"
                    if st.button(
                        reveal_label,
                        key=f"reveal_{result.task_id}_{v.variant_index}",
                        width="stretch",
                        icon=":material/folder_open:",
                    ):
                        try:
                            _reveal_file(path)
                        except (OSError, ValueError, subprocess.SubprocessError):
                            st.error("无法定位文件，请尝试从侧栏打开成品输出目录。")
                clean_hook = task_folder / f"clean_hook_{v.variant_index}.mp4" if task_folder else (
                    Path(v.clean_hook_path) if v.clean_hook_path else None
                )
                if _can_manage_api_keys() and v.clean_hook_path and (cloud_url or (clean_hook and not clean_hook.is_symlink() and clean_hook.is_file())):
                    with st.expander("存本条真人开场到母片库", icon=":material/bookmark_add:"):
                        emotion_only = {tag: EMOTION_LABELS[tag] for tag in EMOTION_TAGS}
                        default_emo = "frustrated"
                        variants_report = report.get("variants") or []
                        if len(variants_report) >= v.variant_index:
                            inferred = variants_report[v.variant_index - 1].get(
                                "hook_emotion"
                            )
                            if inferred in EMOTION_TAGS:
                                default_emo = inferred
                        target_emo = st.selectbox(
                            "存入情绪分类",
                            emotion_only,
                            index=list(emotion_only).index(default_emo),
                            format_func=emotion_only.get,
                            key=f"save_hook_emo_{result.task_id}_{v.variant_index}",
                        )
                        if st.button(
                            "存入母片库，长期保留",
                            key=f"save_hook_btn_{result.task_id}_{v.variant_index}",
                            width="stretch",
                        ):
                            try:
                                with clean_hook_source(path.parent, v.variant_index) as source:
                                    saved_hook = save_hook_clip_from_path(
                                        source, target_emo,
                                        label=f"{result.task_id[:6]}_v{v.variant_index}",
                                    )
                            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                                st.error("保存母片失败，请确认成片仍在保留期内后重试。")
                            else:
                                st.success(f"已存入 `{target_emo}/{saved_hook.name}`！")
    if report:
        with st.expander("成本与耗时明细 · cost_report.json"):
            st.json(report)


def _actor_input(actors, hook: str):
    talking = hook == "ai_talking_actor"
    labels = {
        "auto": "自动轮换演员" if talking else "按开场设置",
        "temp": "本次上传照片",
    }
    for key, actor in actors.items():
        if actor.profile.portrait_image or talking or hook == "local_clips":
            labels["actor:" + key] = actor.profile.display_name + " · " + key[:8]
    if new := st.session_state.pop("added_actor", None):
        if "actor:" + new in labels:
            st.session_state["actor"] = "actor:" + new
            st.toast("已入库并选中演员。")
        else:
            st.info("视频演员已入库。请选本地真人片段或勾选真人对口型。")
    actor = st.selectbox("演员来源", labels, format_func=labels.get, key="actor")
    if talking or hook == "external_i2v" or actor != "auto":
        st.caption(
            "请仅使用已获授权的肖像。真实对口型或图生视频可能向网关发送演员素材和音频。"
        )
    if actor == "temp":
        return None, st.file_uploader(
            "本次使用的正面照片",
            type=["jpg", "jpeg", "png", "webp"],
            key="portrait",
            max_upload_size=20,
            help="照片只用于本次生成，任务结束后清理临时文件。",
        )
    if actor == "auto" and talking and not actors:
        st.caption("演员库为空，将使用自拍图。可在侧栏添加演员，或选本次上传照片。")
    return actor[6:] if actor.startswith("actor:") else None, None


def _sync_subtitle_preset() -> None:
    preset = st.session_state.get("sub_preset", "default")
    values = PRESET_DEFINITIONS.get(preset)
    if not values:
        return
    st.session_state["sub_text_color"] = values["text_color"]
    st.session_state["sub_highlight_color"] = values["highlight_color"]
    st.session_state["sub_stroke_color"] = values["stroke_color"]
    st.session_state["sub_stroke_width"] = float(values["stroke_width"])
    st.session_state["sub_bg_enabled"] = bool(values["background_enabled"])
    st.session_state["sub_bg_color"] = values["background_color"]
    st.session_state["sub_bg_opacity"] = float(values["background_opacity"])
    st.session_state["sub_animation"] = values["animation"]


def _rgba(hex_color: str, opacity: float) -> str:
    raw = hex_color.lstrip("#")
    r, g, b = int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)
    return f"rgba({r},{g},{b},{opacity:.2f})"


def _preview_chip_html(style_dict: dict, label: str = "", uppercase: bool = False) -> str:
    w1, w2, w3 = ("MY CHATBOT", "FORGOT", "MY LORE") if uppercase else ("My chatbot", "forgot", "my lore")
    text_color = style_dict["text_color"]
    hi_color = style_dict["highlight_color"]
    bg_on = style_dict["background_enabled"]
    if bg_on:
        box_css = (
            f"background:{_rgba(style_dict['background_color'], style_dict['background_opacity'])};"
            "padding:4px 10px;border-radius:6px;text-shadow:none;"
        )
    else:
        sw = max(1, round(float(style_dict["stroke_width"]) * 0.45))
        sc = style_dict["stroke_color"]
        box_css = (
            "background:transparent;padding:2px 4px;"
            f"text-shadow:-{sw}px -{sw}px 0 {sc},{sw}px -{sw}px 0 {sc},"
            f"-{sw}px {sw}px 0 {sc},{sw}px {sw}px 0 {sc},0 2px 4px rgba(0,0,0,0.65);"
        )
    scale = {"none": "1.0", "pop": "1.08", "strong_pop": "1.16"}[style_dict["animation"]]
    tag = f"<div style='font-size:11px;color:#94a3b8;margin-bottom:4px;'>{label}</div>" if label else ""
    return (
        "<div style='background:linear-gradient(135deg,#1e293b,#0f172a);"
        "border-radius:8px;padding:10px 12px;text-align:center;margin:4px 0;'>"
        f"{tag}<span style='display:inline-block;font-weight:800;font-size:17px;"
        f"color:{text_color};{box_css}'>"
        f"{w1} <span style='display:inline-block;color:{hi_color};transform:scale({scale});'>"
        f"{w2}</span> {w3}</span></div>"
    )


def _subtitle_controls() -> SubtitleStyle:
    defaults = PRESET_DEFINITIONS["default"]
    st.session_state.setdefault("sub_preset", "default")
    st.session_state.setdefault("sub_font", "")
    st.session_state.setdefault("sub_font_size", 80)
    st.session_state.setdefault("sub_position", "lower_third")
    st.session_state.setdefault("sub_custom_pct", 76.0)
    st.session_state.setdefault("sub_uppercase", False)
    st.session_state.setdefault("sub_text_color", defaults["text_color"])
    st.session_state.setdefault("sub_highlight_color", defaults["highlight_color"])
    st.session_state.setdefault("sub_stroke_color", defaults["stroke_color"])
    st.session_state.setdefault("sub_stroke_width", float(defaults["stroke_width"]))
    st.session_state.setdefault("sub_bg_enabled", bool(defaults["background_enabled"]))
    st.session_state.setdefault("sub_bg_color", defaults["background_color"])
    st.session_state.setdefault("sub_bg_opacity", float(defaults["background_opacity"]))
    st.session_state.setdefault("sub_animation", defaults["animation"])

    with st.expander("字幕样式自定义与批量去重", icon=":material/subtitles:"):
        preset = st.selectbox(
            "字幕风格预设",
            list(SUBTITLE_PRESET_LABELS),
            format_func=SUBTITLE_PRESET_LABELS.get,
            key="sub_preset",
            on_change=_sync_subtitle_preset,
            help="单条可直接用默认或选预设；批量投流强烈推荐「批量自动轮换」，每条成片自动套用不同字幕风格。",
        )
        fonts = [""] + available_subtitle_fonts()
        if st.session_state.get("sub_font") not in fonts:
            st.session_state["sub_font"] = ""
        c1, c2 = st.columns(2)
        font_name = c1.selectbox(
            "字体",
            fonts,
            format_func=lambda f: "默认（按语言自动选择）" if not f else f,
            key="sub_font",
        )
        font_size = c2.slider("字号", 40, 110, step=2, key="sub_font_size")
        p1, p2 = st.columns([3, 2])
        position = p1.selectbox(
            "字幕位置",
            list(SUBTITLE_POSITION_LABELS),
            format_func=SUBTITLE_POSITION_LABELS.get,
            key="sub_position",
        )
        uppercase = p2.checkbox(
            "英文全大写",
            key="sub_uppercase",
            help="把拉丁语系字幕统一转为 ALL CAPS（海外 TikTok 常见高视觉冲击风格）。",
        )
        custom_pct = float(st.session_state.get("sub_custom_pct", 76.0))
        if position == "custom":
            custom_pct = float(
                st.slider(
                    "垂直位置（距画面顶部 %）",
                    10.0,
                    90.0,
                    step=1.0,
                    key="sub_custom_pct",
                )
            )

        if preset == "auto_rotate":
            st.caption(
                "批量生成时将按顺序自动轮换 5 种海外爆款风格，并微调垂直位置，避免多条视频字幕雷同："
            )
            chips = "".join(
                _preview_chip_html(
                    PRESET_DEFINITIONS[name],
                    f"版本 {idx} · {SUBTITLE_PRESET_LABELS[name].split('（')[0]}",
                    uppercase=uppercase,
                )
                for idx, name in enumerate(ROTATION_PRESETS[:3], 1)
            )
            st.html(chips)
            return SubtitleStyle(
                preset="auto_rotate",
                font_name=font_name,
                font_size=int(font_size),
                position=position,
                custom_position_pct=custom_pct,
                uppercase=uppercase,
            )

        col_a, col_b, col_c = st.columns(3)
        text_color = col_a.color_picker("文字颜色", key="sub_text_color")
        highlight_color = col_b.color_picker("高亮词色", key="sub_highlight_color")
        stroke_color = col_c.color_picker("描边颜色", key="sub_stroke_color")
        s1, s2 = st.columns(2)
        stroke_width = float(
            s1.slider("描边粗细", 0.0, 12.0, step=0.5, key="sub_stroke_width")
        )
        animation = s2.selectbox(
            "读词动效",
            list(SUBTITLE_ANIMATION_LABELS),
            format_func=SUBTITLE_ANIMATION_LABELS.get,
            key="sub_animation",
        )
        bg_enabled = st.checkbox(
            "启用字幕背景条（TikTok 贴纸 / Reels 底框风）",
            key="sub_bg_enabled",
        )
        bg_color = st.session_state.get("sub_bg_color", "#000000")
        bg_opacity = float(st.session_state.get("sub_bg_opacity", 0.75))
        if bg_enabled:
            b1, b2 = st.columns(2)
            bg_color = b1.color_picker("背景条颜色", key="sub_bg_color")
            bg_opacity = float(
                b2.slider("背景不透明度", 0.1, 1.0, step=0.05, key="sub_bg_opacity")
            )

        current_visual = {
            "text_color": text_color,
            "highlight_color": highlight_color,
            "stroke_color": stroke_color,
            "stroke_width": stroke_width,
            "background_enabled": bg_enabled,
            "background_color": bg_color,
            "background_opacity": bg_opacity,
            "animation": animation,
        }
        st.html(_preview_chip_html(current_visual, "实时效果预览", uppercase=uppercase))

        effective_preset = preset
        preset_ref = PRESET_DEFINITIONS.get(preset)
        if preset != "custom" and preset_ref and any(
            current_visual[k] != preset_ref[k] for k in preset_ref
        ):
            effective_preset = "custom"

        return SubtitleStyle(
            preset=effective_preset,
            font_name=font_name,
            font_size=int(font_size),
            position=position,
            custom_position_pct=custom_pct,
            text_color=text_color,
            highlight_color=highlight_color,
            stroke_color=stroke_color,
            stroke_width=stroke_width,
            background_enabled=bg_enabled,
            background_color=bg_color,
            background_opacity=bg_opacity,
            animation=animation,
            uppercase=uppercase,
        )


def _logout_current_user() -> None:
    st.session_state.clear()
    st.rerun()


def _emit_desktop_ready() -> None:
    if os.getenv("MPT_DESKTOP") == "1":
        # Tell desktop/ui/startup.js to dismiss the splash overlay once rendered.
        st.html('<style id="mpt-desktop-ready"></style>')


def _hide_sidebar_css() -> None:
    st.html(
        """<style>
        section[data-testid="stSidebar"],
        [data-testid="stSidebarCollapsedControl"],
        [data-testid="collapsedControl"] {
            display: none !important;
        }
        </style>"""
    )


def _apply_agent_plan_to_form() -> None:
    plan: AgentPlan | None = st.session_state.get("agent_plan")
    if plan is None:
        return
    st.session_state["product_name_input"] = plan.product_name
    st.session_state["pain_point_input"] = plan.pain_point
    st.session_state["selling_points_input"] = "\n".join(plan.selling_points)
    st.session_state["brief_zh_preview"] = {
        "pain_point": plan.pain_point_zh,
        "selling_points": "\n".join(plan.selling_points_zh),
        "recommended_emotion": plan.hook_emotion if plan.hook_emotion in EMOTION_TAGS else "",
    }
    st.session_state["layout"] = plan.layout_mode
    st.session_state["language"] = plan.language
    st.session_state["talking"] = plan.hook_mode == "ai_talking_actor"
    if plan.hook_mode != "ai_talking_actor":
        st.session_state["hook_select"] = plan.hook_mode
    st.session_state["hook_emotion"] = plan.hook_emotion
    st.session_state["actor"] = f"actor:{plan.actor_id}" if plan.actor_id else "auto"
    st.session_state["talking_duration"] = int(
        st.session_state.get("beginner_hook_duration", plan.talking_actor_duration_sec)
    )
    st.session_state["batch"] = int(st.session_state.get("beginner_batch", plan.batch_count))
    st.session_state["sub_preset"] = plan.subtitle_preset
    _sync_subtitle_preset()
    st.session_state["ui_mode"] = "pro"
    st.session_state["agent_sync_notice"] = (
        "已同步到「专业模式」，可直接微调全部参数。"
    )


def _render_mode_chooser() -> None:
    _hide_sidebar_css()
    icon_uri = _brand_icon_data_uri()
    auth_user = _current_auth_user()
    _, center, _ = st.columns([0.8, 3.2, 0.8])
    with center:
        head_l, head_r = st.columns([4, 1.4], vertical_alignment="center")
        with head_l:
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                if icon_uri:
                    st.html(
                        f"<img class='ugc-brand-logo' src='{icon_uri}' alt='UGC Studio' />",
                        width="content",
                    )
                st.title("UGC Studio", width="content")
                st.html(
                    "<span class='ugc-byline'>by <span>stormg</span></span>",
                    width="content",
                )
        with head_r:
            if server_mode_enabled() and auth_user is not None:
                st.caption(f"👤 {auth_user.display_name}")
                if st.button(
                    "退出登录",
                    key="chooser_logout",
                    width="stretch",
                    icon=":material/logout:",
                ):
                    _logout_current_user()
        st.markdown("#### 请选择使用模式")
        st.caption("进入后随时可以在右上角一键切换。")

        col_easy, col_pro = st.columns(2, border=True, gap="medium")
        with col_easy:
            st.html(
                """<div class="ugc-mode-card-body">
                <div class="ugc-mode-title">✨ 新手友好模式</div>
                <div class="ugc-mode-sub">更加简便 · 零配置直接出片</div>
                <ul class="ugc-mode-list">
                  <li>仅需 <strong>上传录屏 + App 介绍</strong>，可选 480p / 720p 与 4–6 秒开口</li>
                  <li>自动使用已接入的 <strong>小云雀 Seedance 2.0 + Kimi + 豆包语音</strong></li>
                  <li><strong>演员、音色与字幕自动轮换</strong>，隐藏左侧栏专注出片</li>
                </ul>
                </div>"""
            )
            if st.button(
                "进入新手友好模式",
                key="choose_beginner_mode",
                type="primary",
                width="stretch",
                icon=":material/auto_awesome:",
            ):
                st.session_state["ui_mode"] = "beginner"
                st.rerun()

        with col_pro:
            st.html(
                """<div class="ugc-mode-card-body">
                <div class="ugc-mode-title">🎛️ 专业模式</div>
                <div class="ugc-mode-sub">任务设置更精细 · 完整工作台</div>
                <ul class="ugc-mode-list">
                  <li>完整侧栏：<strong>模型 / API 配置、演员音色绑定、团队权限</strong></li>
                  <li>自由调整 <strong>目标语言、画面排版、开场模式与字幕样式</strong></li>
                  <li>支持单条或 <strong>1–5 条批量精细控制</strong> 与试听配音</li>
                </ul>
                </div>"""
            )
            if st.button(
                "进入专业模式",
                key="choose_pro_mode",
                type="primary",
                width="stretch",
                icon=":material/tune:",
            ):
                st.session_state["ui_mode"] = "pro"
                st.rerun()


def _agent_mode_panel(actors: dict) -> None:
    if st.session_state.pop("agent_clear_input", False):
        st.session_state["agent_prompt_input"] = ""

    default_res = "480p"
    try:
        saved_res = load_settings().talking_actor.resolution
        if saved_res in ("480p", "720p"):
            default_res = saved_res
    except (OSError, ValueError):
        pass
    st.session_state.setdefault("beginner_resolution", default_res)
    st.session_state.setdefault("beginner_hook_duration", 4)
    st.session_state.setdefault("beginner_batch", 1)

    with st.container(border=True):
        st.markdown("**1. 上传产品录屏**")
        agent_clips = st.file_uploader(
            "产品录屏 · 1–3 个 MP4",
            type=["mp4"],
            accept_multiple_files=True,
            key="agent_clips_upload",
        )
        st.caption("拖入 1–3 段 App 操作录屏；横屏会自动补模糊背景，录屏原声会自动替换为配音。")

    with st.container(border=True):
        st.markdown("**2. 介绍你的 App（直接写大白话即可）**")
        chat_history = st.session_state.get("agent_chat", [])
        for msg in chat_history:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])

        user_msg = st.text_area(
            "App 介绍或修改意见",
            key="agent_prompt_input",
            height=96,
            placeholder="例如：这是一款叫 TalkMaker 的免费 AI 角色扮演聊天 App，角色长期不失忆、能发动态、还能一键生成逼真假聊天截图…（生成方案后也可以继续输入修改意见）",
            label_visibility="collapsed",
        )

        opt_res, opt_dur, opt_cnt = st.columns([2.3, 2.0, 1.7], gap="medium")
        with opt_res:
            chosen_res = st.segmented_control(
                "视频画质（Seedance 2.0）",
                ["480p", "720p"],
                format_func={
                    "480p": "480p（省积分）",
                    "720p": "720p（高清）",
                }.get,
                required=True,
                key="beginner_resolution",
                width="stretch",
            )
        with opt_dur:
            chosen_dur = st.segmented_control(
                "真人对口型时长",
                [4, 5, 6],
                format_func=lambda s: f"{s} 秒",
                required=True,
                key="beginner_hook_duration",
                width="stretch",
            )
        with opt_cnt:
            chosen_batch = st.segmented_control(
                "生成条数",
                [1, 2, 3],
                format_func=lambda n: f"{n} 条",
                required=True,
                key="beginner_batch",
                width="stretch",
            )

        st.caption(
            f"默认使用平台已接入配置（小云雀 Seedance 2.0 · Kimi · 豆包语音）"
            f" · 演员库 {len(actors)} 位，演员 / 音色 / 字幕自动轮换。"
        )
        missing_voice = [
            a.profile.display_name
            for a in actors.values()
            if not a.profile.default_voice
        ]
        if _can_manage_api_keys() and missing_voice:
            st.caption(
                f"管理员提示：当前有 {len(missing_voice)} 位演员未单独绑定专属音色，"
                "可在右上角「切到专业模式 → 真人演员库」里为男女演员分别设置豆包音色。"
            )

        b1, b2 = st.columns([4, 1], gap="small")
        send_clicked = b1.button(
            "生成口播方案",
            key="agent_send",
            type="primary",
            width="stretch",
            icon=":material/auto_awesome:",
        )
        if b2.button(
            "清空",
            key="agent_clear_chat",
            width="stretch",
            icon=":material/refresh:",
        ):
            st.session_state.pop("agent_chat", None)
            st.session_state.pop("agent_plan", None)
            st.session_state["agent_clear_input"] = True
            st.rerun()

        if send_clicked:
            actor_list = [
                {
                    "actor_id": aid,
                    "display_name": a.profile.display_name,
                    "has_portrait": a.profile.portrait_image is not None,
                    "has_video": a.profile.reference_video is not None,
                }
                for aid, a in actors.items()
            ]
            try:
                scope = _server_scope() if server_mode_enabled() else None
                with st.spinner("正在生成英文口播文案与中文对照…"):
                    plan = plan_ugc_from_chat(
                        user_msg,
                        history=chat_history,
                        current_plan=st.session_state.get("agent_plan"),
                        available_actors=actor_list,
                        saved_products=list_product_profiles(scope[2]) if scope else None,
                        simple_mode=True,
                        preferred_resolution=chosen_res,  # type: ignore[arg-type]
                        preferred_duration_sec=int(chosen_dur),  # type: ignore[arg-type]
                        preferred_batch_count=int(chosen_batch),
                    )
                if scope and scope != _server_scope():
                    raise PermissionError("账号或工作组权限已变更，请刷新页面。")
            except PermissionError as exc:
                st.error(str(exc))
            except (ValueError, RuntimeError) as exc:
                _service_error("方案生成", exc)
            else:
                chat_history = list(chat_history)
                chat_history.append({"role": "user", "content": user_msg})
                chat_history.append({"role": "assistant", "content": plan.reply_zh})
                st.session_state["agent_chat"] = chat_history
                if plan.ready_to_generate:
                    st.session_state["agent_plan"] = plan
                st.session_state["agent_clear_input"] = True
                st.rerun()

    plan: AgentPlan | None = st.session_state.get("agent_plan")
    if plan and plan.ready_to_generate:
        with st.container(border=True):
            st.markdown("**3. 确认文案并生成视频**")
            lang_label = _LANGUAGES.get(plan.language, plan.language)
            actor_label = (
                f"指定演员：{plan.actor_display_name}"
                if plan.actor_display_name
                else "演员与音色：自动轮换"
            )
            with st.container(horizontal=True):
                st.badge(f"产品：{plan.product_name}", color="blue")
                st.badge(f"Seedance 2.0 · {chosen_res} · {chosen_dur}s 开口", color="violet")
                st.badge(f"{lang_label} · {chosen_batch} 条", color="green")
                st.badge(actor_label, color="gray")
                st.badge("字幕：自动轮换", color="gray")

            left_col, right_col = st.columns(2, gap="medium")
            with left_col:
                st.caption(f"成片口播方向（{lang_label}）")
                st.markdown(f"**痛点：** {plan.pain_point}")
                if plan.selling_points:
                    st.markdown(
                        "**卖点：**\n"
                        + "\n".join(f"- {p}" for p in plan.selling_points)
                    )
            with right_col:
                st.caption("中文对照（方便核对含义）")
                st.markdown(f"**痛点：** {plan.pain_point_zh or '（略）'}")
                if plan.selling_points_zh:
                    st.markdown(
                        "**卖点：**\n"
                        + "\n".join(f"- {p}" for p in plan.selling_points_zh)
                    )

            act1, act2 = st.columns([3, 1.4], gap="small")
            confirm_gen = act1.button(
                "确认生成视频",
                key="agent_confirm_generate",
                type="primary",
                width="stretch",
                icon=":material/movie:",
            )
            act2.button(
                "转到专业模式微调",
                key="agent_apply_to_form",
                on_click=_apply_agent_plan_to_form,
                width="stretch",
                icon=":material/tune:",
            )

            if confirm_gen:
                if not 1 <= len(agent_clips) <= 3:
                    st.error("请先在上方「1. 上传产品录屏」上传 1–3 个 MP4，再点确认生成。")
                else:
                    try:
                        options = plan_to_request_options(
                            plan,
                            resolution_override=chosen_res,  # type: ignore[arg-type]
                            duration_override=int(chosen_dur),  # type: ignore[arg-type]
                            batch_override=int(chosen_batch),
                        )
                        st.session_state["ugc_last"] = (
                            _run(options, agent_clips, None),
                            False,
                        )
                    except PermissionError as exc:
                        st.error(str(exc))
                    except ValueError:
                        st.error("请检查录屏文件和输入方案。")
                    except OSError:
                        st.error("无法保存任务，请检查磁盘空间与目录写入权限。")
                    except (subprocess.SubprocessError, RuntimeError):
                        st.error("素材准备失败，请检查 FFmpeg、ffprobe 与字体是否可用。")


def _apply_preset_fast_test() -> None:
    st.session_state["layout"] = "hook_then_demo"
    st.session_state["talking"] = False
    st.session_state["hook_select"] = "local_clips"
    st.session_state["hook_emotion"] = "auto"
    st.session_state["actor"] = "auto"
    st.session_state["batch"] = 3
    st.session_state["sub_preset"] = "auto_rotate"
    st.session_state["iaa_preset_notice"] = (
        "已切换为「极速测款模式」：本地真人情绪母片 + 批量 3 条自动轮换不同字幕风格，0 生视频成本。"
    )


def _apply_preset_hero_lipsync() -> None:
    st.session_state["layout"] = "hook_then_demo"
    st.session_state["talking"] = True
    st.session_state["talking_duration"] = max(4, int(st.session_state.get("talking_duration", 4)))
    st.session_state["batch"] = 1
    st.session_state["iaa_preset_notice"] = (
        "已切换为「爆款精修模式」：经典分段 N+M + 真人开口对口型（可自定义前段 4–10 秒与后段时长）。"
    )


def _brand_icon_path() -> Path | None:
    try:
        candidate = paths.resource_directory("public") / "ugc_studio_icon.png"
        if candidate.is_file():
            return candidate
    except (OSError, ValueError):
        pass
    fallback = paths.SOURCE_ROOT / "desktop" / "ui" / "icon.png"
    return fallback if fallback.is_file() else None


def _brand_icon_data_uri() -> str:
    icon = _brand_icon_path()
    if not icon:
        return ""
    try:
        encoded = base64.b64encode(icon.read_bytes()).decode("ascii")
        return f"data:image/png;base64,{encoded}"
    except OSError:
        return ""


def _render_server_login_gate() -> bool:
    """Require owner / admin / member credentials in UGC_SERVER_MODE."""
    if not server_mode_enabled():
        return True
    if existing := _current_auth_user():
        refreshed = refresh_auth_user(existing) if owner_configured() else None
        if refreshed is not None:
            st.session_state["ugc_auth_user"] = refreshed
            _sync_server_scope(refreshed)
            return True
        st.session_state.clear()

    icon_uri = _brand_icon_data_uri()
    _, center, _ = st.columns([1.2, 1.8, 1.2])
    with center:
        with st.container(border=True):
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                if icon_uri:
                    st.html(
                        f"<img class='ugc-brand-logo' src='{icon_uri}' alt='UGC Studio' />",
                        width="content",
                    )
                st.markdown("### UGC Studio")
                st.html(
                    "<span class='ugc-byline'>by <span>stormg</span></span>",
                    width="content",
                )
            st.caption("团队工作台 · 支持所有者 / 管理员 / 团队成员三级权限登录。")
            if not owner_configured():
                st.error(
                    "服务端已开启 UGC_SERVER_MODE，但尚未配置 UGC_OWNER_PASSWORD，已拒绝开放访问。"
                )
                return False
            with st.form("server_login_form", border=False):
                uname = st.text_input(
                    "登录账号",
                    placeholder=f"所有者默认 {owner_username()}，或输入管理员分配的账号",
                    key="server_login_username",
                )
                pwd = st.text_input(
                    "密码",
                    type="password",
                    placeholder="输入登录密码",
                    key="server_login_password",
                )
                go = st.form_submit_button(
                    "进入 UGC Studio",
                    key="server_login_submit",
                    type="primary",
                    width="stretch",
                    icon=":material/login:",
                )
            if go:
                user = authenticate_user(uname, pwd)
                if user is not None:
                    st.session_state["ugc_auth_user"] = user
                    st.rerun()
                else:
                    st.error("账号或密码错误，或账号已被停用。")
    return False


def main() -> None:
    icon_file = _brand_icon_path()
    st.set_page_config(
        page_title="UGC Studio",
        page_icon=str(icon_file) if icon_file else "🎬",
        layout="wide",
    )
    if os.getenv("MPT_DESKTOP") == "1":
        css = paths.SOURCE_ROOT / "webui" / "desktop.css"
        if css.is_file():
            st.html(css)
    st.html("""<style>
    .stApp {
        background:
            radial-gradient(ellipse 75% 40% at 15% -5%, rgba(139, 92, 246, 0.14), transparent 60%),
            radial-gradient(ellipse 65% 35% at 88% 0%, rgba(6, 182, 212, 0.10), transparent 55%),
            #0B0F19;
        color: #F1F5F9;
    }
    section[data-testid="stSidebar"] {
        background: #0E1422;
        border-right: 1px solid rgba(148, 163, 184, 0.12);
    }
    .block-container { max-width: 1280px; padding-top: 2.6rem; }
    [data-testid="stVerticalBlockBorderWrapper"] {
        background: rgba(18, 24, 38, 0.88);
        border: 1px solid rgba(139, 92, 246, 0.18) !important;
        border-radius: 14px !important;
        box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
    }
    [data-testid="stExpander"] {
        background: rgba(15, 21, 35, 0.72);
        border: 1px solid rgba(148, 163, 184, 0.14);
        border-radius: 10px;
    }
    .st-key-generate button, .st-key-agent_confirm_generate button, .st-key-agent_send button, .st-key-server_login_submit button, .st-key-choose_beginner_mode button, .st-key-choose_pro_mode button {
        background: linear-gradient(135deg, #8B5CF6 0%, #06B6D4 100%) !important;
        border: none !important;
        color: #FFFFFF !important;
        font-weight: 700 !important;
        letter-spacing: 0.02em;
        min-height: 44px;
        box-shadow: 0 6px 20px rgba(139, 92, 246, 0.35);
        transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    .st-key-generate button:hover, .st-key-agent_confirm_generate button:hover, .st-key-agent_send button:hover, .st-key-server_login_submit button:hover, .st-key-choose_beginner_mode button:hover, .st-key-choose_pro_mode button:hover {
        transform: translateY(-1px);
        box-shadow: 0 8px 26px rgba(6, 182, 212, 0.42);
    }
    .st-key-preset_fast_test button, .st-key-preset_hero_lipsync button,
    .st-key-polish_brief button, .st-key-translate_brief button {
        background: rgba(24, 32, 52, 0.9);
        border: 1px solid rgba(139, 92, 246, 0.30);
        color: #E2E8F0;
    }
    .st-key-preset_fast_test button:hover, .st-key-preset_hero_lipsync button:hover,
    .st-key-polish_brief button:hover, .st-key-translate_brief button:hover {
        border-color: rgba(6, 182, 212, 0.65);
        background: rgba(30, 41, 66, 0.95);
    }
    .ugc-mode-card-body {
        min-height: 215px;
        display: flex;
        flex-direction: column;
        padding: 4px 2px 10px 2px;
    }
    .ugc-mode-title {
        font-size: 1.45rem;
        font-weight: 800;
        color: #F8FAFC;
        line-height: 1.3;
        margin-bottom: 6px;
    }
    .ugc-mode-sub {
        font-size: 0.9rem;
        color: #94A3B8;
        margin-bottom: 16px;
    }
    .ugc-mode-list {
        margin: 0;
        padding-left: 1.15rem;
        color: #E2E8F0;
        font-size: 0.95rem;
        line-height: 1.7;
    }
    .ugc-mode-list li {
        margin-bottom: 6px;
    }
    .ugc-brand-logo {
        width: 46px;
        height: 46px;
        border-radius: 12px;
        box-shadow: 0 4px 16px rgba(139, 92, 246, 0.35);
        display: block;
    }
    .ugc-byline {
        font-size: 0.92rem;
        font-weight: 600;
        letter-spacing: 0.04em;
        color: #94A3B8;
        padding: 4px 10px;
        border-radius: 999px;
        border: 1px solid rgba(148, 163, 184, 0.22);
        background: rgba(18, 24, 38, 0.75);
        white-space: nowrap;
    }
    .ugc-byline span {
        background: linear-gradient(135deg, #C4B5FD 0%, #67E8F9 100%);
        -webkit-background-clip: text;
        background-clip: text;
        color: transparent;
    }
    header[data-testid="stHeader"] { background: transparent; }
    #MainMenu { visibility: hidden; }
    footer { visibility: hidden; }
    </style>""")
    if not _render_server_login_gate():
        _hide_sidebar_css()
        _emit_desktop_ready()
        return
    if "studio_defaults_loaded" not in st.session_state:
        try:
            saved_studio = load_settings(use_env=False).studio.model_dump()
        except (OSError, ValueError):
            saved_studio = {}
        if saved_studio:
            _apply_studio_defaults_to_session(saved_studio, overwrite=False)
        st.session_state["studio_defaults_loaded"] = True

    ui_mode = st.session_state.get("ui_mode")
    if ui_mode not in ("beginner", "pro"):
        _render_mode_chooser()
        _emit_desktop_ready()
        return

    icon_uri = _brand_icon_data_uri()
    auth_user = _current_auth_user()
    if ui_mode == "beginner":
        _hide_sidebar_css()
        actors = _load_actors_cached()
        _, main_col, _ = st.columns([0.5, 4.0, 0.5])
        with main_col:
            h_left, h_right = st.columns([3.6, 1.8], vertical_alignment="center")
            with h_left:
                with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                    if icon_uri:
                        st.html(
                            f"<img class='ugc-brand-logo' src='{icon_uri}' alt='UGC Studio' />",
                            width="content",
                        )
                    st.title("UGC Studio", width="content")
                    st.html(
                        "<span class='ugc-byline'>by <span>stormg</span></span>",
                        width="content",
                    )
                    st.badge("新手友好模式", color="violet")
            with h_right:
                if server_mode_enabled() and auth_user is not None:
                    b_pro, b_out = st.columns(2, gap="small")
                    if b_pro.button(
                        "切到专业模式",
                        key="switch_to_pro",
                        width="stretch",
                        icon=":material/tune:",
                    ):
                        st.session_state["ui_mode"] = "pro"
                        st.rerun()
                    if b_out.button(
                        "退出登录",
                        key="beginner_logout",
                        width="stretch",
                        icon=":material/logout:",
                    ):
                        _logout_current_user()
                else:
                    if st.button(
                        "切到专业模式",
                        key="switch_to_pro",
                        width="stretch",
                        icon=":material/tune:",
                    ):
                        st.session_state["ui_mode"] = "pro"
                        st.rerun()
            if server_mode_enabled() and auth_user:
                _workspace_picker(auth_user)
            _agent_mode_panel(actors)
            if "ugc_last" in st.session_state:
                _results(*st.session_state["ugc_last"])
        _emit_desktop_ready()
        return

    actors = _sidebar()
    h_left, h_right = st.columns([4.2, 1.3], vertical_alignment="center")
    with h_left:
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            if icon_uri:
                st.html(
                    f"<img class='ugc-brand-logo' src='{icon_uri}' alt='UGC Studio' />",
                    width="content",
                )
            st.title("UGC Studio", width="content")
            st.html(
                "<span class='ugc-byline'>by <span>stormg</span></span>",
                width="content",
            )
            st.badge("专业模式  ·  9:16  ·  30 fps", color="violet")
    with h_right:
        if st.button(
            "切到新手模式",
            key="switch_to_beginner",
            width="stretch",
            icon=":material/auto_awesome:",
        ):
            st.session_state["ui_mode"] = "beginner"
            st.rerun()
    st.caption("海外 IAA / IAP 短视频批量工坊 · 演员对口型 + 情绪母片 + 多风格去重字幕。")
    if sync_notice := st.session_state.pop("agent_sync_notice", ""):
        st.success(sync_notice)

    brief, settings = st.columns([5, 4], border=True, gap="medium")
    with brief:
        st.subheader("产品与素材")
        name = st.text_input(
            "产品名称",
            placeholder="TalkMaker",
            max_chars=80,
            key="product_name_input",
        )
        intro = st.text_area(
            "产品介绍（中文大白话 / 商店简介均可）",
            placeholder="例如：一款免费 AI 角色扮演聊天 App，可自定义角色背景和性格、长期不失忆，角色还会自己发动态、生成逼真假聊天故事…",
            height=88,
            key="product_intro_input",
        )
        if st.button(
            "AI 一键润色痛点 & 卖点（IAA 转化向）",
            key="polish_brief",
            width="stretch",
            icon=":material/auto_fix_high:",
            help="调用侧栏已配置的文案 LLM，按当前目标语言自动生成高转化痛点和卖点，并附中文对照。",
        ):
            target_lang = st.session_state.get("language", "en")
            try:
                with st.spinner("正在按 IAA 投放标准润色痛点与卖点…"):
                    polished = polish_product_brief(name, intro, target_lang)
                st.session_state["pain_point_input"] = polished["pain_point"]
                st.session_state["selling_points_input"] = "\n".join(
                    polished["selling_points"]
                )
                st.session_state["brief_zh_preview"] = {
                    "pain_point": polished.get("pain_point_zh", ""),
                    "selling_points": "\n".join(
                        polished.get("selling_points_zh") or []
                    ),
                    "recommended_emotion": polished.get("recommended_emotion", ""),
                }
                st.success("已自动填充痛点与卖点，并同步生成中文对照。")
            except (ValueError, RuntimeError) as exc:
                _service_error("AI 润色", exc)
        pain = st.text_input(
            "一句话痛点",
            placeholder="My AI chatbots keep forgetting my lore and breaking character.",
            max_chars=300,
            key="pain_point_input",
        )
        selling = st.text_area(
            "卖点（选填）",
            placeholder="每行 1 条，最多 5 条",
            height=96,
            key="selling_points_input",
        )
        if st.button(
            "翻译当前痛点与卖点为中文",
            key="translate_brief",
            width="stretch",
            icon=":material/translate:",
            help="把上面输入框里的外语痛点和卖点翻译成中文显示，方便核对含义。",
        ):
            try:
                with st.spinner("正在翻译为中文…"):
                    translated = translate_to_chinese(
                        {"pain_point": pain, "selling_points": selling}
                    )
                st.session_state["brief_zh_preview"] = translated
            except (ValueError, RuntimeError) as exc:
                _service_error("翻译", exc)
        if zh_preview := st.session_state.get("brief_zh_preview"):
            with st.container(border=True):
                emo = zh_preview.get("recommended_emotion", "")
                emo_suffix = (
                    f"  ·  推荐开场情绪：{EMOTION_LABELS[emo]}"
                    if emo in EMOTION_LABELS
                    else ""
                )
                st.caption(f"中文对照（仅方便核对，不会改变生成语言）{emo_suffix}")
                if zh_pain := zh_preview.get("pain_point", "").strip():
                    st.markdown(f"**痛点：** {zh_pain}")
                if zh_points := [
                    line.strip()
                    for line in zh_preview.get("selling_points", "").splitlines()
                    if line.strip()
                ]:
                    st.markdown(
                        "**卖点：**\n" + "\n".join(f"- {line}" for line in zh_points)
                    )
        files = st.file_uploader(
            "产品录屏 · 1–3 个 MP4",
            type=["mp4"],
            accept_multiple_files=True,
            key="product_clips_upload",
        )
        st.caption("按上传顺序剪辑。横屏录屏自动填充模糊背景，录屏原声将被替换。")

    with settings:
        st.subheader("生成设置")
        p1, p2 = st.columns(2, gap="small")
        p1.button(
            "极速测款（0 视频费）",
            key="preset_fast_test",
            on_click=_apply_preset_fast_test,
            width="stretch",
            icon=":material/bolt:",
            help="使用本地情绪母片库 + 3 条去重裂变，几乎零成本批量测文案。",
        )
        p2.button(
            "爆款精修（真人开口）",
            key="preset_hero_lipsync",
            on_click=_apply_preset_hero_lipsync,
            width="stretch",
            icon=":material/auto_awesome:",
            help="经典分段 N+M + 真人开口对口型，适合拿跑通的爆款文案做高点击精修版。",
        )
        if notice := st.session_state.pop("iaa_preset_notice", ""):
            st.caption(notice)
        st.session_state.setdefault("layout", "hook_then_demo")
        st.session_state.setdefault("talking_duration", 4)
        st.session_state.setdefault("body_duration", 12)
        if st.session_state.get("talking") and int(st.session_state["talking_duration"]) < 4:
            st.session_state["talking_duration"] = 4
        cur_hook_sec = int(st.session_state["talking_duration"])
        cur_body_sec = int(st.session_state["body_duration"])
        dynamic_layouts = {
            "hook_then_demo": f"经典 {cur_hook_sec}+{cur_body_sec}",
            "split_screen": "上下分屏",
            "pip_reaction": "画中画",
        }
        layout = st.segmented_control(
            "画面排版",
            dynamic_layouts,
            format_func=dynamic_layouts.get,
            required=True,
            key="layout",
            width="stretch",
            help="经典 N+M 在前段开场口播后切入后段产品录屏，可自由自定义前段 N 秒与后段 M 秒。上下分屏与画中画全程展示演员和录屏。",
        )
        hook_duration: int | None = None
        body_duration: int | None = None
        if layout == "hook_then_demo":
            min_hook = 4 if st.session_state.get("talking") else 3
            d1, d2 = st.columns(2, gap="small")
            hook_duration = int(
                d1.number_input(
                    "前段开场 N（秒）",
                    min_value=min_hook,
                    max_value=10,
                    step=1,
                    key="talking_duration",
                    help="前段真人开口 / 情绪开场时长（推荐 4–6 秒；勾选真人对口型时最低 4 秒）。",
                )
            )
            body_duration = int(
                d2.number_input(
                    "后段演示 M（秒）",
                    min_value=6,
                    max_value=30,
                    step=1,
                    key="body_duration",
                    help="后段产品录屏口播演示 + CTA 目标时长（默认 12 秒，自动按时长匹配文案字数）。",
                )
            )
        left, right = st.columns([2, 3])
        language = left.selectbox(
            "目标语言", _LANGUAGES, format_func=_LANGUAGES.get, key="language"
        )
        talking = st.checkbox("真人对口型", key="talking")
        hook = right.selectbox(
            "开场画面",
            _HOOKS,
            format_func=_HOOKS.get,
            disabled=talking,
            key="hook_select",
        )
        hook_emotion = "auto"
        if talking:
            hook = "ai_talking_actor"
            if layout == "hook_then_demo" and hook_duration is not None and hook_duration < 4:
                hook_duration = 4
            scope = f"前段 {hook_duration or 4} 秒" if layout == "hook_then_demo" else "全程（最长 30 秒）"
            st.caption(f"{scope}对口型。缺少网关配置时使用反应片段或运镜图。")
        if hook == "local_clips":
            counts = count_hook_clips()
            hook_emotion = st.selectbox(
                "母片情绪匹配",
                EMOTION_LABELS,
                format_func=EMOTION_LABELS.get,
                key="hook_emotion",
            )
            st.caption(
                f"母片库存：痛点 {counts['frustrated']} · 惊喜 {counts['surprised']} · "
                f"轻松 {counts['casual']} · 通用 {counts['general']}（不足时自动回退自拍图）。"
            )
        elif hook == "external_i2v":
            st.caption("未配置图生视频接口时改用自拍图。")
        actor_id, portrait = _actor_input(actors, hook)
        if st.button(
            "试听当前配音（3 秒）",
            key="main_tts_preview",
            width="stretch",
            icon=":material/volume_up:",
        ):
            try:
                effective = load_settings().tts
                actor_voice = (
                    actors[actor_id].profile.default_voice
                    if actor_id and actor_id in actors
                    else None
                )
                with st.spinner("正在合成试听音频…"):
                    audio_bytes = preview_voice(
                        effective, language, voice_name=actor_voice
                    )
                st.session_state["main_preview_audio"] = (
                    audio_bytes,
                    f"{effective.provider} · {actor_voice or effective.voice or 'default'}",
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                _service_error("试听", exc)
        if preview_data := st.session_state.get("main_preview_audio"):
            st.caption(f"当前试听：{preview_data[1]}")
            st.audio(preview_data[0], format="audio/mp3")
        st.session_state.setdefault("batch", 1)
        batch = st.slider("生成版本数", 1, 5, key="batch")
        with st.container(horizontal=True):
            music = st.toggle("背景音乐", value=True, key="bgm_enabled")
            subtitles = st.toggle("逐词字幕", value=True, key="subtitle_enabled")
        subtitle_style = _subtitle_controls() if subtitles else SubtitleStyle()
        st.caption("将使用侧栏已配置的 LLM、配音和开场服务联网生成成片。")
        submit = st.button(
            "生成 AI UGC 视频",
            key="generate",
            type="primary",
            width="stretch",
            icon=":material/movie:",
        )
    if submit:
        points = [p.strip() for p in selling.splitlines() if p.strip()]
        if not name.strip() or len(pain.strip()) < 2:
            st.error("请填写产品名称和至少两个字符的痛点。")
        elif len(points) > 5:
            st.error("卖点最多 5 条，请删去多余的行。")
        elif not 1 <= len(files) <= 3:
            st.error("请上传 1–3 个 MP4 录屏。")
        elif st.session_state["actor"] == "temp" and not portrait:
            st.error("请上传本次使用的照片，或切换演员来源。")
        else:
            options = dict(
                product_name=name,
                pain_point=pain,
                selling_points=points,
                language=language,
                hook_mode=hook,
                hook_emotion=hook_emotion,
                layout_mode=layout,
                talking_actor_duration_sec=hook_duration,
                body_duration_sec=body_duration,
                actor_id=actor_id,
                batch_count=batch,
                bgm_enabled=music,
                subtitle_enabled=subtitles,
                subtitle_style=subtitle_style,
                dry_run=False,
            )
            try:
                st.session_state["ugc_last"] = (
                    _run(options, files, portrait),
                    False,
                )
            except PermissionError as exc:
                st.error(str(exc))
            except ValueError:
                st.error("请检查演员照片、文件名和输入内容。")
            except OSError:
                st.error("无法保存任务，请检查磁盘空间与目录写入权限。")
            except (subprocess.SubprocessError, RuntimeError):
                st.error("素材准备失败，请检查 FFmpeg、ffprobe 与字体是否可用。")

    if "ugc_last" in st.session_state:
        _results(*st.session_state["ugc_last"])

    _emit_desktop_ready()


if __name__ == "__main__":
    main()
