"""Seven UGC stages. Each task owns its workspace and publishes verified MP4s."""

import asyncio
import json
import logging
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from app import paths
from app.models.ugc_schema import UGCTaskRequest, UGCTaskResult, UGCVariantResult

from .actors import list_actors, resolve_actor, resolve_task_portrait
from .clip_composer import compose_body, mix
from .cost_tracker import STAGES, CostTracker, Usage
from .dedup import generate_dedup_recipes
from .hook_library import infer_emotion
from .hook_provider import get_hook_provider
from .media import ffprobe, verify_output
from .object_store import get_store
from .output_store import publish
from .script_gen import generate_script
from .server_runtime import (
    prune_expired_tasks,
    render_slot,
    server_mode_enabled,
    task_ttl_hours,
)
from .settings import Prices, load_settings
from .subtitle_tiktok import resolve_subtitle_style, write_ass
from .tts_align import (
    pick_actor_fallback_voice,
    rebuild_voice_with_native_hook,
    synthesize_voice,
)

logger = logging.getLogger(__name__)
Progress = Callable[[str, int, float], None]


class UGCPipeline:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or paths.storage_root() / "ugc_tasks").resolve()

    def task_directory(self, task_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise ValueError("Invalid UGC task ID.")
        folder = self.root / task_id
        if folder.is_symlink() or (folder / "tmp").is_symlink():
            raise ValueError("Invalid task workspace.")
        return folder

    def create_task(self) -> Path:
        """Reserve a fresh task directory. Uploads may be staged under tmp/."""
        folder = self.task_directory(uuid4().hex)
        (folder / "tmp").mkdir(parents=True)
        return folder

    async def run_async(self, request: UGCTaskRequest, **kwargs) -> UGCTaskResult:
        return await asyncio.to_thread(self.run, request, **kwargs)

    def run(
        self,
        request: UGCTaskRequest,
        *,
        task_id: str | None = None,
        on_progress: Progress | None = None,
    ) -> UGCTaskResult:
        folder = self.create_task() if task_id is None else self.task_directory(task_id)
        tmp, ledger = folder / "tmp", folder / "cost_report.json"
        if ledger.exists() or not tmp.is_dir():
            raise ValueError("Task was not reserved or has already run.")
        # An exclusive claim prevents a repeated submission from deleting another
        # worker's workspace. It is removed along with tmp on normal completion.
        if server_mode_enabled():
            with (tmp / ".claimed").open("xb") as claim:
                if sys.platform.startswith("linux"):
                    import fcntl
                    fcntl.flock(claim, fcntl.LOCK_EX)
                if task_ttl_hours() > 0:
                    prune_expired_tasks(self.root, keep_task_id=folder.name)
                with render_slot(folder.name):
                    return self._execute(request, folder, tmp, ledger, on_progress)
        (tmp / ".claimed").touch(exist_ok=False)
        if task_ttl_hours() > 0:
            prune_expired_tasks(self.root, keep_task_id=folder.name)
        return self._execute(request, folder, tmp, ledger, on_progress)

    def _execute(
        self,
        request: UGCTaskRequest,
        folder: Path,
        tmp: Path,
        ledger: Path,
        on_progress: Progress | None,
    ) -> UGCTaskResult:
        result = UGCTaskResult(task_id=folder.name, status="running")
        tracker = CostTracker(request.batch_count, Prices(), request.dry_run)
        stage_name = "script"
        step = 0
        total_steps = 1 + (len(STAGES) - 1) * request.batch_count

        def stage(name, index=None):
            nonlocal stage_name, step
            stage_name = name
            if on_progress:
                on_progress(name, index or 0, step / total_steps)
            step += 1
            return tracker.stage(name, index)

        try:
            with stage("script"):
                settings = load_settings()
                if request.talking_actor_resolution:
                    settings = settings.model_copy(
                        update={
                            "talking_actor": settings.talking_actor.model_copy(
                                update={"resolution": request.talking_actor_resolution}
                            )
                        }
                    )
                tracker.prices = settings.prices
                clips = [Path(clip).resolve() for clip in request.product_clips]
                # Detect missing or invalid uploads before spending on a script.
                for clip in clips:
                    validate_product_clip(clip)
                custom = (
                    resolve_task_portrait(request.actor_image_path, tmp)
                    if request.actor_image_path
                    else None
                )
                actors = []
                if request.actor_id:
                    actors = [resolve_actor(request.actor_id, 1)]
                elif request.hook_mode == "ai_talking_actor" and not custom:
                    # Snapshot the roster once so edits can't reorder a batch.
                    actors = list_actors()
                stats = {}
                try:
                    result.script = generate_script(request, stats=stats)
                finally:
                    tracker.usage = Usage(**stats)
                (folder / "script.json").write_text(
                    result.script.model_dump_json(indent=2), encoding="utf-8"
                )
                music = (
                    paths.resource_directory("songs") if request.bgm_enabled else None
                )
                recipes = generate_dedup_recipes(request.batch_count, music)

            rotation_offset = int(folder.name[:8], 16)
            for recipe in recipes:
                i = recipe.variant_index
                work = tmp / str(i)
                work.mkdir()
                item = tracker.variants[i]
                usage = item["usage"]
                script = result.script
                if actors:
                    actor_idx = (
                        0
                        if request.actor_id
                        else (rotation_offset + i - 1) % len(actors)
                    )
                    actor = actors[actor_idx]
                else:
                    actor = None
                item["actor_id"] = actor.profile.actor_id if actor else None
                item["actor_name"] = actor.profile.display_name if actor else None
                item["talking_actor_resolution"] = (
                    settings.talking_actor.resolution
                    if request.hook_mode == "ai_talking_actor"
                    else None
                )

                with stage("tts", i):
                    voiced = request
                    if actor and not request.voice_name:
                        actor_voice = actor.profile.default_voice or pick_actor_fallback_voice(
                            settings.tts, actor.profile.gender, rotation_offset + i - 1
                        )
                        if actor_voice:
                            voiced = request.model_copy(
                                update={"voice_name": actor_voice}
                            )
                    item["voice_name"] = voiced.voice_name or settings.tts.voice or None
                    voice = synthesize_voice(
                        script, voiced, recipe, work, tts_cfg=settings.tts
                    )
                    if not request.dry_run:
                        usage.tts_chars = (
                            len(script.hook_text)
                            + len(script.body_text)
                            + 1
                            + len(script.cta_text)
                        )
                    # Round the switch and end positions, never each clip independently.
                    duration_ms = voice.visual_switch_ms + voice.body_cta_duration_ms
                    frames = round(duration_ms * 30 / 1000)
                    switch_sec = voice.visual_switch_ms / 1000
                    switch_frames = round(switch_sec * 30)
                    continuous = request.layout_mode != "hook_then_demo"

                with stage("hook", i):
                    full_take = continuous and request.hook_mode == "ai_talking_actor"
                    spoken = (
                        f"{script.hook_text} {script.body_text} {script.cta_text}"
                        if full_take
                        else script.hook_text
                    )
                    use_native_audio = (
                        not continuous
                        and request.hook_mode == "ai_talking_actor"
                        and settings.talking_actor.provider == "xyq_cli"
                        and settings.talking_actor.keep_native_audio
                    )
                    resolved_emotion = (
                        infer_emotion(script.hook_text, request.pain_point)
                        if request.hook_emotion == "auto"
                        else request.hook_emotion
                    )
                    hook_target_sec = (
                        request.talking_actor_duration_sec
                        if (not continuous and request.hook_mode == "ai_talking_actor")
                        else None
                    )
                    item["hook_emotion"] = resolved_emotion
                    item["talking_actor_duration_sec"] = hook_target_sec
                    provider = get_hook_provider(
                        request.hook_mode,
                        settings,
                        usage,
                        audio=voice.full_voice if full_take else voice.hook_audio,
                        portrait=custom or (actor.portrait_image if actor else None),
                        reference=actor.reference_video
                        if actor and not custom
                        else None,
                        spoken_text=spoken,
                        use_native_audio=use_native_audio,
                        hook_emotion=resolved_emotion,
                        target_duration_sec=hook_target_sec,
                    )
                    hook = provider.render_hook(
                        script.hook_visual_prompt,
                        frames / 30 if continuous else switch_sec,
                        recipe,
                        work / "hook.mp4",
                        request.dry_run,
                    )
                    item["talking_actor_fallback"] = provider.talking_actor_fallback
                    native_used = provider.native_audio_path is not None
                    item["native_audio_requested"] = use_native_audio
                    item["native_audio_used"] = native_used
                    if (
                        use_native_audio
                        and not native_used
                        and not provider.talking_actor_fallback
                    ):
                        logger.warning(
                            "UGC %s variant %d requested native audio, but returned video has no audio track; falling back to external TTS.",
                            folder.name,
                            i,
                        )
                    if provider.native_audio_path is not None:
                        voice = rebuild_voice_with_native_hook(
                            script, voiced, voice, provider.native_audio_path, work
                        )
                        duration_ms = (
                            voice.visual_switch_ms + voice.body_cta_duration_ms
                        )
                        frames = round(duration_ms * 30 / 1000)
                        switch_sec = voice.visual_switch_ms / 1000
                        switch_frames = round(switch_sec * 30)

                with stage("compose", i):
                    body = compose_body(
                        clips,
                        recipe,
                        frames if continuous else frames - switch_frames,
                        work / "body.mp4",
                        layout_mode=request.layout_mode,
                    )

                with stage("subtitles", i):
                    subtitles = None
                    if request.subtitle_enabled:
                        _, preset_used = resolve_subtitle_style(
                            request.subtitle_style,
                            variant_index=i,
                            rotation_offset=rotation_offset,
                        )
                        item["subtitle_preset"] = preset_used
                        subtitles = write_ass(
                            voice.words,
                            work / "subtitles.ass",
                            request.language,
                            voice.visual_switch_ms,
                            layout_mode=request.layout_mode,
                            style=request.subtitle_style,
                            variant_index=i,
                            rotation_offset=rotation_offset,
                        )

                with stage("mix", i):
                    rendered = mix(
                        hook,
                        body,
                        voice,
                        recipe,
                        request,
                        subtitles,
                        work / "render.mp4",
                    )

                with stage("report", i):
                    seconds, md5 = verify_output(rendered, frames, duration_ms)
                    if any(v.file_md5 == md5 for v in result.variants):
                        raise ValueError("Duplicate variant MD5.")
                    output = rendered.replace(folder / f"variant_{i}.mp4")
                    clean_hook_saved: str | None = None
                    if (
                        not request.dry_run
                        and (get_store() is not None or request.hook_mode in ("ai_talking_actor", "external_i2v"))
                        and not provider.talking_actor_fallback
                        and hook.is_file()
                    ):
                        saved_hook = folder / f"clean_hook_{i}.mp4"
                        shutil.copy2(hook, saved_hook)
                        clean_hook_saved = str(saved_hook)
                result.variants.append(
                    UGCVariantResult(
                        variant_index=i,
                        video_path=str(output),
                        file_md5=md5,
                        total_duration_sec=seconds,
                        hook_duration_sec=voice.hook_duration_ms / 1000,
                        body_cta_duration_sec=voice.body_cta_duration_ms / 1000,
                        dedup_recipe=recipe,
                        cost_usd_est=sum(tracker.variant_cost(i).values()),
                        stage_timings_sec=item["timings"],
                        clean_hook_path=clean_hook_saved,
                        native_audio_requested=use_native_audio,
                        native_audio_used=native_used,
                    )
                )
            publish(folder, result.variants)
            result.status = "completed"
        except Exception as exc:
            result.status = "failed"
            # Avoid returning command lines, tokens, or raw HTTP response bodies.
            if isinstance(exc, subprocess.CalledProcessError):
                detail = f"Media command exited with code {exc.returncode}."
                logger.error(
                    "UGC %s %s: %s", folder.name, stage_name, exc.stderr[-1500:]
                )
            elif isinstance(exc, (ValueError, RuntimeError)):
                detail = str(exc)
            else:
                detail = type(exc).__name__
            result.error = f"{stage_name}: {detail}"
        finally:
            if not request.keep_temp:
                shutil.rmtree(tmp)

        report = tracker.report()
        result.total_elapsed_sec = report["total_elapsed_sec"]
        result.total_cost_usd_est = report["total_cost_usd_est"]
        result.cost_report_path = str(ledger)
        report.update(
            task_id=folder.name,
            layout_mode=request.layout_mode,
            result=result.model_dump(),
        )
        ledger.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if on_progress and result.status == "completed":
            on_progress("report", request.batch_count, 1.0)
        return result


def validate_product_clip(clip: Path) -> None:
    """Allow only local MP4-family containers, never playlists or nested URLs."""
    if not clip.is_file():
        raise ValueError("Product recording is missing.")
    try:
        data = ffprobe(
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=width,height",
            clip.resolve(),
        )
    except subprocess.CalledProcessError:
        raise ValueError("Invalid MP4 recording.") from None
    if not any(s.get("width", 0) and s.get("height", 0) for s in data["streams"]):
        raise ValueError("Recording must have a video stream.")
