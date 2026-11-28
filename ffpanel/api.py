from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from .models import (
    CompanionFile,
    CompanionStage,
    FileStage,
    Task,
    TaskAttempt,
    TaskFile,
    TaskStatus,
    utcnow,
)
from .schemas import (
    BrowseRequest,
    BrowseResponse,
    CompanionFilesResponse,
    CreateTaskRequest,
    ErrorResponse,
    LogsResponse,
    RemotesResponse,
    ScanRequest,
    ScanSummary,
    SnapshotResponse,
    StorageKind,
    StorageLocation,
    TaskFilesResponse,
    TaskResponse,
)
from .serialize import companion_dict, file_dict, task_with_activity
from .storage import StorageError, StorageService, companion_selected
from .task_state import update_task_summary

ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "需要身份认证"},
    404: {"model": ErrorResponse, "description": "资源不存在"},
    409: {"model": ErrorResponse, "description": "状态或输出冲突"},
    422: {"model": ErrorResponse, "description": "参数或存储请求无效"},
    503: {"model": ErrorResponse, "description": "数据库或依赖暂不可用"},
}
router = APIRouter(prefix="/api/v1", responses=ERROR_RESPONSES)


def get_db(request: Request) -> Generator[Session, None, None]:
    factory = request.app.state.sessions
    with factory() as session:
        yield session


def get_task_or_404(session: Session, task_id: str) -> Task:
    task = session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail={"code": "task_not_found", "message": "任务不存在"})
    return task


@router.get("/remotes", response_model=RemotesResponse)
async def remotes(request: Request) -> dict[str, Any]:
    values = await request.app.state.storage.list_remotes()
    return {"items": values, "available": bool(values), "configPath": str(request.app.state.settings.rclone_config)}


@router.post("/storage/browse", response_model=BrowseResponse)
async def browse(payload: BrowseRequest, request: Request) -> dict[str, Any]:
    return {"items": await request.app.state.storage.browse(payload.location)}


@router.post("/storage/scan", response_model=ScanSummary, response_model_by_alias=True)
async def scan(payload: ScanRequest, request: Request) -> ScanSummary:
    entries = await request.app.state.storage.scan(payload.source)
    videos = [entry for entry in entries if entry.category == "video"]
    if not videos:
        raise HTTPException(status_code=422, detail={"code": "no_videos", "message": "输入位置未找到支持的视频文件"})
    record = request.app.state.scans.put(payload.source, payload.companion_file_policy, entries)
    subtitles = sum(entry.category == "subtitle" for entry in entries)
    others = sum(entry.category == "other" for entry in entries)
    companions = sum(companion_selected(entry, payload.companion_file_policy) for entry in entries)
    return ScanSummary(
        scan_token=record.token,
        video_count=len(videos),
        subtitle_count=subtitles,
        other_count=others,
        companion_count=companions,
        total_bytes=sum(entry.size or 0 for entry in entries),
        expires_at=record.expires_at,
    )


@router.post("/tasks", status_code=201, response_model=TaskResponse)
async def create_task(payload: CreateTaskRequest, request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    storage = request.app.state.storage
    if payload.source.kind == StorageKind.RCLONE:
        await storage.validate_remote(payload.source)
    if payload.destination.kind == StorageKind.RCLONE:
        await storage.validate_remote(payload.destination)
    if _locations_equal(payload.source, payload.destination, storage):
        raise HTTPException(status_code=409, detail={"code": "same_source_destination", "message": "输入和输出位置不能相同"})
    if _destination_inside_source(payload.source, payload.destination, storage):
        raise HTTPException(status_code=409, detail={"code": "overlapping_source_destination", "message": "输出位置不能位于输入目录内部"})
    record = request.app.state.scans.consume(payload.scan_token, payload.source, payload.companion_file_policy)
    videos = [entry for entry in record.entries if entry.category == "video"]
    companions = [entry for entry in record.entries if companion_selected(entry, payload.companion_file_policy)]
    default_name = Path(payload.source.path.rstrip("/\\")).name or payload.source.remote or "转码任务"
    task = Task(
        name=payload.name.strip() if payload.name and payload.name.strip() else default_name,
        source_json=payload.source.model_dump(mode="json", by_alias=True),
        destination_json=payload.destination.model_dump(mode="json", by_alias=True),
        requested_params_json=payload.params.model_dump(mode="json", by_alias=True),
        companion_file_policy=payload.companion_file_policy,
        total_files=len(videos),
        companion_total=len(companions),
    )
    task.files = [
        TaskFile(relative_path=entry.relative_path, source_size=entry.size, source_mtime_ns=entry.mtime_ns)
        for entry in videos
    ]
    task.companions = [
        CompanionFile(relative_path=entry.relative_path, category=entry.category, source_size=entry.size, source_mtime_ns=entry.mtime_ns)
        for entry in companions
    ]
    task.attempts = [TaskAttempt(attempt=1, trigger="create")]
    session.add(task)
    session.commit()
    session.refresh(task)
    result = task_with_activity(task, session)
    await request.app.state.events.publish("task.state", result, task_id=task.id, version=task.version)
    return result


@router.get("/snapshot", response_model=SnapshotResponse)
async def snapshot(request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    order = case(
        (Task.status == TaskStatus.RUNNING.value, 0),
        (Task.status == TaskStatus.QUEUED.value, 1),
        (Task.status.in_([TaskStatus.INTERRUPTED.value, TaskStatus.PARTIAL_FAILED.value, TaskStatus.FAILED.value]), 2),
        else_=3,
    )
    tasks = session.scalars(select(Task).order_by(order, Task.created_at.desc())).all()
    values = [task_with_activity(task, session) for task in tasks]
    total_source = session.scalar(select(func.sum(TaskFile.source_size)).where(TaskFile.stage == FileStage.COMPLETED.value)) or 0
    total_output = session.scalar(select(func.sum(TaskFile.artifact_size)).where(TaskFile.stage == FileStage.COMPLETED.value)) or 0
    return {
        "tasks": values,
        "system": request.app.state.scheduler.system_status(),
        "metrics": {
            "queuedTasks": sum(task.status == TaskStatus.QUEUED.value for task in tasks),
            "completedTasks": sum(task.status == TaskStatus.COMPLETED.value for task in tasks),
            "completedVideos": sum(task.completed_files for task in tasks),
            "sourceBytes": int(total_source),
            "outputBytes": int(total_output),
        },
    }


@router.get("/tasks/{task_id}", response_model=TaskResponse)
async def task_detail(task_id: str, session: Session = Depends(get_db)) -> dict[str, Any]:
    return task_with_activity(get_task_or_404(session, task_id), session)


@router.get("/tasks/{task_id}/files", response_model=TaskFilesResponse)
async def task_files(
    task_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    get_task_or_404(session, task_id)
    total = session.scalar(select(func.count()).select_from(TaskFile).where(TaskFile.task_id == task_id)) or 0
    items = session.scalars(
        select(TaskFile).where(TaskFile.task_id == task_id)
        .order_by(TaskFile.created_at, TaskFile.id).offset(offset).limit(limit)
    ).all()
    return {"items": [file_dict(item) for item in items], "total": total, "offset": offset, "limit": limit}


@router.get("/tasks/{task_id}/companions", response_model=CompanionFilesResponse)
async def task_companions(
    task_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    get_task_or_404(session, task_id)
    total = session.scalar(select(func.count()).select_from(CompanionFile).where(CompanionFile.task_id == task_id)) or 0
    items = session.scalars(
        select(CompanionFile).where(CompanionFile.task_id == task_id)
        .order_by(CompanionFile.created_at, CompanionFile.id).offset(offset).limit(limit)
    ).all()
    return {"items": [companion_dict(item) for item in items], "total": total, "offset": offset, "limit": limit}


@router.get("/tasks/{task_id}/logs", response_model=LogsResponse)
async def task_logs(task_id: str, request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    get_task_or_404(session, task_id)
    return {"items": request.app.state.events.recent_logs(task_id), "limit": 300}


@router.post("/tasks/{task_id}/stop", response_model=TaskResponse)
async def stop_task(task_id: str, request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    get_task_or_404(session, task_id)
    await request.app.state.scheduler.stop_task(task_id)
    with request.app.state.sessions() as fresh:
        return task_with_activity(get_task_or_404(fresh, task_id), fresh)


@router.post("/tasks/{task_id}/retry", response_model=TaskResponse)
async def retry_task(task_id: str, request: Request, session: Session = Depends(get_db)) -> dict[str, Any]:
    retryable = {
        TaskStatus.INTERRUPTED.value,
        TaskStatus.FAILED.value,
        TaskStatus.PARTIAL_FAILED.value,
        TaskStatus.STOPPED.value,
    }
    task = get_task_or_404(session, task_id)
    if task.status not in retryable:
        raise HTTPException(status_code=409, detail={"code": "task_not_retryable", "message": "当前任务状态不能 Retry"})
    await request.app.state.scheduler.wait_task_idle(task_id)
    session.expire_all()
    task = get_task_or_404(session, task_id)
    if task.status not in retryable:
        raise HTTPException(status_code=409, detail={"code": "task_not_retryable", "message": "当前任务状态不能 Retry"})
    previous_error = task.last_error or task.interrupted_reason
    task.retry_count += 1
    task.stop_requested = False
    task.status = TaskStatus.QUEUED.value
    task.last_error = None
    task.interrupted_reason = None
    task.finished_at = None
    task.current_transcode_file_id = None
    task.current_upload_file_id = None
    task.version += 1
    task.attempts.append(TaskAttempt(attempt=task.retry_count + 1, trigger="retry", previous_error=previous_error))
    destination = StorageLocation.model_validate(task.destination_json)
    for item in task.files:
        if item.stage in {FileStage.COMPLETED.value, FileStage.SKIPPED.value}:
            continue
        if item.final_output_path and item.artifact_size is not None:
            final_stat = await request.app.state.storage.stat(destination, item.final_output_path)
            if final_stat and final_stat.get("size") == item.artifact_size:
                item.stage = FileStage.COMPLETED.value
                item.finished_at = utcnow()
                item.last_error = None
                if item.input_cache_path:
                    _safe_unlink(Path(item.input_cache_path))
                    item.input_cache_path = None
                item.version += 1
                continue
            if final_stat:
                item.stage = FileStage.FAILED.value
                item.attempt += 1
                item.last_error = "最终输出已存在但文件大小不匹配，未执行覆盖"
                item.finished_at = utcnow()
                item.version += 1
                continue
        if item.completed_artifact_path and _artifact_valid(item):
            if destination.kind == StorageKind.RCLONE:
                item.stage = FileStage.UPLOAD_QUEUED.value
            else:
                if not item.final_output_path:
                    item.stage = FileStage.PENDING.value
                else:
                    final_path = request.app.state.storage.local_path(destination, item.final_output_path, allow_missing=True)
                    request.app.state.storage.commit_local(Path(item.completed_artifact_path), final_path)
                    item.completed_artifact_path = str(final_path)
                    item.temp_output_path = None
                    if item.input_cache_path:
                        _safe_unlink(Path(item.input_cache_path))
                        item.input_cache_path = None
                    item.stage = FileStage.COMPLETED.value
                    item.finished_at = utcnow()
        else:
            if item.temp_output_path:
                _safe_unlink(Path(item.temp_output_path))
            if item.completed_artifact_path:
                final_local = (
                    request.app.state.storage.local_path(destination, item.final_output_path, allow_missing=True)
                    if destination.kind == StorageKind.LOCAL and item.final_output_path
                    else None
                )
                artifact_path = Path(item.completed_artifact_path)
                if final_local is None or artifact_path != final_local:
                    _safe_unlink(artifact_path)
            item.stage = FileStage.PENDING.value
            item.temp_output_path = None
            item.completed_artifact_path = None
            item.artifact_size = None
            item.transcode_completed_at = None
            item.source_params_json = None
            item.effective_params_json = None
            item.decision_log_json = None
            item.ffmpeg_argv_json = None
            item.progress_json = None
            item.ffmpeg_output = None
            item.last_exit_code = None
        item.attempt += 1
        item.last_error = None
        if item.stage != FileStage.COMPLETED.value:
            item.finished_at = None
        item.version += 1
    for companion in task.companions:
        if companion.stage not in {CompanionStage.COMPLETED.value, CompanionStage.SKIPPED.value}:
            companion.stage = CompanionStage.PENDING.value
            companion.attempt += 1
            companion.last_error = None
            companion.finished_at = None
            companion.version += 1
    update_task_summary(task, pending_status=TaskStatus.QUEUED)
    session.commit()
    result = task_with_activity(task, session)
    await request.app.state.events.publish("task.state", result, task_id=task.id, version=task.version)
    return result


@router.delete("/tasks/{task_id}", status_code=204)
async def delete_task(task_id: str, request: Request, session: Session = Depends(get_db)) -> Response:
    get_task_or_404(session, task_id)
    await request.app.state.scheduler.stop_task(task_id, publish=False)
    await asyncio.sleep(0)
    session.expire_all()
    current = session.get(Task, task_id)
    if not current:
        return Response(status_code=204)
    destination = StorageLocation.model_validate(current.destination_json)
    temp_paths = _collect_uncommitted_temp_paths(current, destination, request.app.state.storage)
    deleted_version = current.version + 1
    cache_root = request.app.state.settings.cache_dir / "tasks" / task_id
    session.delete(current)
    session.commit()
    for path in temp_paths:
        _safe_unlink(path)
    if cache_root.is_dir():
        shutil.rmtree(cache_root, ignore_errors=True)
    request.app.state.events.clear_logs(task_id)
    await request.app.state.events.publish("task.deleted", {"id": task_id}, task_id=task_id, version=deleted_version)
    return Response(status_code=204)


@router.get(
    "/events",
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def events(request: Request) -> StreamingResponse:
    bus = request.app.state.events

    async def stream() -> AsyncIterator[str]:
        async with bus.subscribe() as queue:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    return
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield bus.encode_sse(event)
                except TimeoutError:
                    yield ": keepalive\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _locations_equal(source: StorageLocation, destination: StorageLocation, storage: StorageService) -> bool:
    if source.kind != destination.kind:
        return False
    if source.kind == StorageKind.LOCAL:
        try:
            return storage.validate_local(source.path, allow_missing=True) == storage.validate_local(destination.path, allow_missing=True)
        except StorageError:
            return source.path == destination.path
    return bool(source.remote == destination.remote and source.path.strip("/") == destination.path.strip("/"))


def _destination_inside_source(source: StorageLocation, destination: StorageLocation, storage: StorageService) -> bool:
    if source.kind != destination.kind:
        return False
    if source.kind == StorageKind.LOCAL:
        try:
            src = storage.validate_local(source.path, allow_missing=True)
            dst = storage.validate_local(destination.path, allow_missing=True)
        except StorageError:
            return False
        return src.is_dir() and src in dst.parents
    if source.remote != destination.remote:
        return False
    src_parts = [part for part in source.path.strip("/").split("/") if part]
    dst_parts = [part for part in destination.path.strip("/").split("/") if part]
    return len(dst_parts) > len(src_parts) and dst_parts[: len(src_parts)] == src_parts


def _artifact_valid(item: TaskFile) -> bool:
    if not item.completed_artifact_path or item.artifact_size is None:
        return False
    path = Path(item.completed_artifact_path)
    return path.is_file() and path.stat().st_size == item.artifact_size


def _collect_uncommitted_temp_paths(
    task: Task,
    destination: StorageLocation,
    storage: StorageService,
) -> list[Path]:
    paths: list[Path] = []
    for item in task.files:
        if item.temp_output_path:
            paths.append(Path(item.temp_output_path))
        if item.completed_artifact_path and item.stage != FileStage.COMPLETED.value:
            artifact = Path(item.completed_artifact_path)
            final_local: Path | None = None
            if destination.kind == StorageKind.LOCAL and item.final_output_path:
                try:
                    final_local = storage.local_path(destination, item.final_output_path, allow_missing=True)
                except StorageError:
                    final_local = None
            if final_local is None or artifact != final_local:
                paths.append(artifact)
    return paths


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
