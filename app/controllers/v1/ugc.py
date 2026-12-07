"""Single-process UGC API. Queue and progress are local, results live on disk."""

import json
import logging
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from app.controllers import base
from app.models.ugc_schema import ActorID, Language, UGCTaskRequest, UGCTaskResult
from app.services.ugc import library_templates
from app.services.ugc.actors import (
    MAX_IMAGE_BYTES,
    list_actors,
    resolve_actor,
    save_task_portrait,
)
from app.services.ugc.output_store import MANIFEST, OutputExpired, signed_video
from app.services.ugc.pipeline import UGCPipeline, validate_product_clip
from app.services.ugc.rbac import AuthUser, authenticate_user, owner_configured
from app.services.ugc.server_runtime import server_mode_enabled

PREFIX = "/api/v1/ugc"
router = APIRouter(
    prefix=PREFIX, tags=["UGC"], dependencies=[Depends(base.verify_token)]
)
_MAX_BYTES = 200 * 1024 * 1024
_MAX_PENDING = 8
_TOKEN = re.compile(r"([0-9a-f]{32})/([1-5]\.mp4)")
_PORTRAIT_TOKEN = re.compile(r"([0-9a-f]{32})/(portrait\.(?:jpg|png|webp))")
_pipeline = UGCPipeline()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ugc")
_lock = Lock()


class TaskView(UGCTaskResult):
    stage: str = ""
    variant_index: int = 0
    progress: float = 0.0


class UploadTokens(BaseModel):
    product_clips: list[str]
    actor_image_path: str | None = None


class ActorView(BaseModel):
    actor_id: ActorID
    display_name: str
    language_tags: list[Language]
    default_voice: str | None
    has_portrait: bool
    has_reference_video: bool


_active: dict[str, TaskView] = {}


def _folder(task_id: str) -> Path:
    try:
        folder = _pipeline.task_directory(task_id)
    except ValueError:
        raise HTTPException(404, "Task not found.") from None
    if not folder.is_dir():
        raise HTTPException(404, "Task not found.")
    return folder


def _regular(path: Path) -> bool:
    return not path.is_symlink() and path.is_file() and path.resolve() == path


def _library_reader(credentials: HTTPBasicCredentials | None = Depends(HTTPBasic(auto_error=False))) -> AuthUser | None:
    if not server_mode_enabled():
        return None
    if credentials and owner_configured():
        principal = authenticate_user(credentials.username, credentials.password)
        if principal:
            return principal
    raise HTTPException(401, "Studio login required.", headers={"WWW-Authenticate": "Basic"})


def _library_writer(request: Request, user: AuthUser | None = Depends(_library_reader)) -> None:
    if user is not None:
        if user.role == "owner":
            return
    elif request.client and request.client.host in ("127.0.0.1", "::1"):
        return
    raise HTTPException(403, "The Studio owner manages shared templates.")


@router.get("/actors", dependencies=[Depends(_library_reader)])
def actors() -> list[ActorView]:
    """List reusable actors. Media files, notes and server paths stay private."""
    try:
        roster = list_actors()
    except (ValueError, OSError):
        raise HTTPException(503, "Actor library unavailable.") from None
    return [
        ActorView(
            actor_id=actor.profile.actor_id,
            display_name=actor.profile.display_name,
            language_tags=actor.profile.language_tags,
            default_voice=actor.profile.default_voice,
            has_portrait=actor.profile.portrait_image is not None,
            has_reference_video=actor.profile.reference_video is not None,
        )
        for actor in roster
    ]


@router.get("/templates", dependencies=[Depends(_library_reader)])
def templates() -> list[str]:
    return library_templates.list_templates()


@router.get("/templates/{filename}", dependencies=[Depends(_library_reader)])
def template(filename: str) -> dict:
    try:
        return library_templates.load_template(filename)
    except FileNotFoundError:
        raise HTTPException(404, "Template not found.") from None
    except ValueError:
        raise HTTPException(400, "Invalid template.") from None


@router.put("/templates/{filename}", dependencies=[Depends(_library_writer)])
def store_template(filename: str, settings: dict) -> dict:
    try:
        name = library_templates.save_template(filename, json.dumps(settings).encode("utf-8"))
    except ValueError:
        raise HTTPException(400, "Invalid template name or settings.") from None
    return {"filename": name}


@router.delete("/templates/{filename}", dependencies=[Depends(_library_writer)])
def remove_template(filename: str) -> dict:
    try:
        library_templates.delete_template(filename)
    except ValueError:
        raise HTTPException(400, "Invalid template name.") from None
    return {"filename": filename}


@router.post("/templates/{filename}/tasks", status_code=202, dependencies=[Depends(_library_reader)])
def submit_with_template(filename: str, body: UGCTaskRequest) -> TaskView:
    """Use saved defaults; explicit fields in the task take precedence."""
    options = template(filename)
    return submit(UGCTaskRequest.model_validate({**options, **body.model_dump(exclude_unset=True)}))


@router.post("/uploads", status_code=201, response_model_exclude_none=True)
def upload(
    files: list[UploadFile], actor_image: UploadFile | None = None
) -> UploadTokens:
    """Stage 1–5 MP4s and an optional task portrait. Return single-use tokens."""
    if not 1 <= len(files) <= 5:
        raise HTTPException(400, "Upload 1-5 recordings together.")
    folder = _pipeline.create_task()
    tokens = UploadTokens(product_clips=[])
    try:
        if actor_image is not None:
            if actor_image.size is None or actor_image.size > MAX_IMAGE_BYTES:
                raise HTTPException(413, "Actor portrait must be at most 20 MiB.")
            try:
                portrait = save_task_portrait(
                    folder / "tmp",
                    actor_image.filename or "",
                    actor_image.file.read(MAX_IMAGE_BYTES + 1),
                )
            except ValueError:
                raise HTTPException(400, "Invalid actor portrait.") from None
            tokens.actor_image_path = f"{folder.name}/{portrait.name}"
        for i, file in enumerate(files, 1):
            if Path(file.filename or "").suffix.lower() != ".mp4":
                raise HTTPException(415, "Only MP4 recordings are supported.")
            if file.size is None or file.size > _MAX_BYTES:
                raise HTTPException(413, "Each MP4 must be at most 200 MiB.")
            clip = folder / "tmp" / f"{i}.mp4"
            with clip.open("xb") as output:
                shutil.copyfileobj(file.file, output, length=1024 * 1024)
            try:
                validate_product_clip(clip)
            except ValueError:
                raise HTTPException(400, "Invalid MP4 recording.") from None
            tokens.product_clips.append(f"{folder.name}/{clip.name}")
        (folder / "tmp" / ".uploaded").touch(exist_ok=False)
    except Exception:
        shutil.rmtree(folder)
        raise
    return tokens


def _render(task_id: str, request: UGCTaskRequest) -> None:
    def update(stage: str, index: int, progress: float) -> None:
        with _lock:
            _active[task_id] = TaskView(
                task_id=task_id,
                status="running",
                stage=stage,
                variant_index=index,
                progress=progress,
            )

    try:
        _pipeline.run(request, task_id=task_id, on_progress=update)
    except Exception as exc:
        # Pipeline failures normally land in the ledger. If even the ledger
        # cannot be written, report an interruption without exposing secrets.
        logging.getLogger(__name__).error(
            "UGC %s interrupted: %s", task_id, type(exc).__name__
        )
    finally:
        with _lock:
            _active.pop(task_id)


@router.post("/tasks", status_code=202)
def submit(body: UGCTaskRequest) -> TaskView:
    """Submit product_clips and optional actor_image_path from the same upload."""
    tokens = body.product_clips
    if len(set(tokens)) != len(tokens) or any(not _TOKEN.fullmatch(t) for t in tokens):
        raise HTTPException(400, "Expected distinct upload tokens.")
    task_id = tokens[0].split("/")[0]
    if not all(t.startswith(task_id + "/") for t in tokens):
        raise HTTPException(400, "Recordings must belong to one upload.")
    folder = _folder(task_id)
    marker = folder / "tmp" / ".uploaded"
    clips = [folder / "tmp" / token.split("/")[1] for token in tokens]
    portrait = None
    if body.actor_image_path is not None:
        match = _PORTRAIT_TOKEN.fullmatch(body.actor_image_path)
        if not match or match[1] != task_id:
            raise HTTPException(400, "Expected a portrait token from the same upload.")
        portrait = folder / "tmp" / match[2]
    if body.actor_id is not None:
        try:
            resolve_actor(body.actor_id, 1)
        except (ValueError, OSError):
            raise HTTPException(400, "Actor unavailable.") from None
    queued = TaskView(task_id=task_id, status="queued")
    with _lock:
        if not _regular(marker) or task_id in _active:
            raise HTTPException(409, "Upload already submitted or unavailable.")
        if not all(_regular(clip) for clip in clips):
            raise HTTPException(400, "Recording unavailable.")
        if portrait is not None and not _regular(portrait):
            raise HTTPException(400, "Actor portrait unavailable.")
        if len(_active) >= _MAX_PENDING:
            raise HTTPException(429, "Queue is full. Retry this submission later.")
        try:
            marker.unlink()
        except FileNotFoundError:
            raise HTTPException(409, "Upload already submitted.") from None
        _active[task_id] = queued
        try:
            request = body.model_copy(
                update={
                    "product_clips": list(map(str, clips)),
                    "actor_image_path": str(portrait) if portrait else None,
                }
            )
            _pool.submit(_render, task_id, request)
        except RuntimeError:
            _active.pop(task_id)
            marker.touch(exist_ok=False)
            raise HTTPException(503, "Task service is unavailable.") from None
    return queued


@router.get("/tasks/{task_id}/report")
def report(task_id: str) -> dict:
    """Retrieve the cost report, substituting download URLs for server paths."""
    ledger = _folder(task_id) / "cost_report.json"
    with _lock:
        if task_id in _active or not _regular(ledger):
            raise HTTPException(404, "No report available.")
    data = json.loads(ledger.read_text(encoding="utf-8"))
    result = data["result"]
    url = f"{PREFIX}/tasks/{task_id}"
    result["cost_report_path"] = f"{url}/report"
    for variant in result["variants"]:
        variant["video_path"] = f"{url}/videos/{variant['variant_index']}"
        if variant.get("clean_hook_path"):
            variant["clean_hook_path"] = Path(variant["clean_hook_path"]).name
        recipe = variant["dedup_recipe"]
        if recipe["bgm_file"]:
            recipe["bgm_file"] = Path(recipe["bgm_file"]).name
    return data


@router.get("/tasks/{task_id}")
def status(task_id: str) -> TaskView:
    folder = _folder(task_id)
    with _lock:
        if task_id in _active:
            return _active[task_id]
        if (folder / "tmp" / ".uploaded").exists():
            raise HTTPException(404, "Upload has not been submitted.")
    if not _regular(folder / "cost_report.json"):
        return TaskView(
            task_id=task_id,
            status="failed",
            error="Task interrupted. Upload the recordings again to start a new task.",
        )
    result = report(task_id)["result"]
    return TaskView(
        **result, stage="report", progress=1.0, variant_index=len(result["variants"])
    )


@router.get("/tasks/{task_id}/videos/{variant_index}", response_class=FileResponse)
def download(task_id: str, variant_index: int):
    result = status(task_id)
    if result.status != "completed" or not any(v.variant_index == variant_index for v in result.variants):
        raise HTTPException(404, "Variant unavailable.")
    path = _folder(task_id) / f"variant_{variant_index}.mp4"
    if (path.parent / MANIFEST).exists():
        if server_mode_enabled() and not base.config.app.get("api_key"):
            raise HTTPException(403, "Hosted downloads require an API key.")
        try:
            url = signed_video(path.parent, variant_index)
        except OutputExpired:
            raise HTTPException(410, "Variant expired.") from None
        except FileNotFoundError:
            raise HTTPException(404, "Variant unavailable.") from None
        except (OSError, RuntimeError, ValueError):
            raise HTTPException(503, "Private media unavailable.") from None
        if url:
            return RedirectResponse(url, status_code=307, headers={"Cache-Control": "private, no-store"})
    if not _regular(path):
        raise HTTPException(404, "Variant unavailable.")
    return FileResponse(path, media_type="video/mp4", filename=path.name)
