import asyncio
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ffpanel.events import EventBus
from ffpanel.main import create_app
from ffpanel.models import CompanionFile, Task, TaskFile
from ffpanel.scheduler import Scheduler
from ffpanel.schemas import TranscodeParams


def test_idle_scheduler_is_healthy(settings) -> None:
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        system = client.get("/api/v1/snapshot").json()["system"]
        assert system["schedulerHealthy"] is True
        assert len(system["schedulerWorkers"]) == 3
        assert all(system["schedulerWorkers"].values())


@pytest.mark.parametrize("worker", ["transcode", "transfer", "status"])
def test_worker_failure_is_reported_by_health_and_snapshot(settings, monkeypatch, worker) -> None:
    published = []
    publish = EventBus.publish

    async def capture(self, event_type, payload, **kwargs):
        published.append((event_type, payload))
        return await publish(self, event_type, payload, **kwargs)

    async def fail(self):
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(Scheduler, f"_{worker}_loop", fail)
    monkeypatch.setattr(EventBus, "publish", capture)
    with TestClient(create_app(settings)) as client:
        response = client.get("/healthz")
        assert response.status_code == 503
        assert response.json()["status"] == "unhealthy"
        system = client.get("/api/v1/snapshot").json()["system"]
        assert system["schedulerHealthy"] is False
        assert system["schedulerWorkers"][f"ffpanel-{worker}"] is False
        assert any(
            kind == "system.status" and payload.get("schedulerHealthy") is False
            for kind, payload in published
        )


def test_cancelled_worker_is_unhealthy(settings) -> None:
    app = create_app(settings)
    with TestClient(app) as client:
        async def cancel_worker():
            worker = app.state.scheduler._tasks[0]
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        assert client.portal is not None
        client.portal.call(cancel_worker)
        assert client.get("/healthz").status_code == 503


def test_remote_output_pauses_with_one_queued_artifact(settings, monkeypatch) -> None:
    next_transcode = Scheduler._next_transcode_id
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app):
        with app.state.sessions() as session:
            task = Task(
                name="backpressure",
                status="queued",
                total_files=2,
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "rclone", "remote": "media", "path": "encoded"},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            pending = TaskFile(relative_path="next.mkv", stage="pending")
            queued = TaskFile(relative_path="ready.mkv", stage="upload_queued")
            task.files = [pending, queued]
            session.add(task)
            session.commit()
            pending_id = pending.id

        assert next_transcode(app.state.scheduler) is None

        with app.state.sessions() as session:
            queued = session.scalar(
                select(TaskFile).where(TaskFile.stage == "upload_queued")
            )
            assert queued is not None
            queued.stage = "completed"
            session.commit()

        assert next_transcode(app.state.scheduler) == pending_id


def test_stopped_task_upload_queue_does_not_block_other_remote_tasks(settings, monkeypatch) -> None:
    next_transcode = Scheduler._next_transcode_id
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    params = TranscodeParams().model_dump(mode="json", by_alias=True)
    source = {"kind": "local", "path": str(settings.allowed_local_roots[0])}
    destination = {"kind": "rclone", "remote": "media", "path": "encoded"}
    with TestClient(app):
        with app.state.sessions() as session:
            stopped = Task(
                name="stopped", status="stopped", stop_requested=True, total_files=1,
                source_json=source, destination_json=destination, requested_params_json=params,
            )
            stopped.files = [TaskFile(relative_path="parked.mkv", stage="upload_queued")]
            active = Task(
                name="active", status="queued", total_files=1,
                source_json=source, destination_json=destination, requested_params_json=params,
            )
            pending = TaskFile(relative_path="next.mkv", stage="pending")
            active.files = [pending]
            session.add_all([stopped, active])
            session.commit()
            pending_id = pending.id

        assert next_transcode(app.state.scheduler) == pending_id
        assert app.state.scheduler.system_status()["uploadQueued"] == 0


def test_transient_loop_error_does_not_kill_worker(settings, monkeypatch) -> None:
    calls = {"count": 0}

    def flaky(self):
        calls["count"] += 1
        if calls["count"] == 1:
            raise SQLAlchemyError("database is locked")

    monkeypatch.setattr(Scheduler, "loop_error_backoff_seconds", 0.01)
    monkeypatch.setattr(Scheduler, "_next_transcode_id", flaky)
    with TestClient(create_app(settings)) as client:
        deadline = time.monotonic() + 5
        while calls["count"] < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert calls["count"] >= 2
        assert client.get("/healthz").status_code == 200


async def test_ffmpeg_is_killed_when_progress_handling_fails(settings, monkeypatch) -> None:
    from ffpanel.db import create_db_engine, create_session_factory
    from ffpanel.storage import StorageService

    real_settings = settings.model_copy(update={"mock_media": False})
    settings.ensure_directories()
    sessions = create_session_factory(create_db_engine(settings.db_url))
    scheduler = Scheduler(real_settings, sessions, StorageService(real_settings), EventBus())
    spawned: list[asyncio.subprocess.Process] = []
    spawn = asyncio.create_subprocess_exec

    async def record(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        spawned.append(process)
        return process

    async def broken_progress(*_args, **_kwargs):
        raise RuntimeError("progress persistence failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    monkeypatch.setattr(scheduler, "_progress", broken_progress)
    script = "import sys, time; print('progress=continue', flush=True); time.sleep(30)"

    with pytest.raises(RuntimeError, match="progress persistence failed"):
        await scheduler._run_ffmpeg(
            "task", "file", [sys.executable, "-c", script], None, Path("in.mkv"), Path("out.mkv")
        )

    assert spawned and spawned[0].returncode is not None
    assert scheduler._active_transcode is None


def test_queued_task_companions_do_not_run_while_earlier_task_is_running(settings, monkeypatch) -> None:
    next_transfer = Scheduler._next_transfer
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    params = TranscodeParams().model_dump(mode="json", by_alias=True)
    source = {"kind": "local", "path": str(settings.allowed_local_roots[0])}
    destination = {"kind": "local", "path": str(settings.allowed_local_roots[0] / "out")}
    with TestClient(app):
        with app.state.sessions() as session:
            running = Task(
                name="running", status="running", total_files=1,
                source_json=source, destination_json=destination, requested_params_json=params,
            )
            running.files = [TaskFile(relative_path="a.mkv", stage="transcoding")]
            queued_with_video = Task(
                name="queued-video", status="queued", total_files=1, companion_total=1,
                source_json=source, destination_json=destination, requested_params_json=params,
            )
            queued_with_video.files = [TaskFile(relative_path="b.mkv", stage="pending")]
            queued_with_video.companions = [CompanionFile(relative_path="b.srt", category="subtitle", stage="pending")]
            session.add_all([running, queued_with_video])
            session.commit()

        assert next_transfer(app.state.scheduler) is None

        # Once a task's videos are done (no pending videos left), its pending companions can finish.
        with app.state.sessions() as session:
            done_videos = Task(
                name="queued-companions-only", status="queued", total_files=1, companion_total=1,
                source_json=source, destination_json=destination, requested_params_json=params,
            )
            done_videos.files = [TaskFile(relative_path="c.mkv", stage="completed")]
            companion = CompanionFile(relative_path="c.srt", category="subtitle", stage="pending")
            done_videos.companions = [companion]
            session.add(done_videos)
            session.commit()
            companion_id = companion.id

        assert next_transfer(app.state.scheduler) == ("companion", companion_id)


def test_remote_output_conflict_fails_before_download_and_valid_cache_is_reused(settings, monkeypatch) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        downloads: list[str] = []

        async def fake_download(_source, relative_path: str, destination: Path, **_kwargs) -> None:
            downloads.append(relative_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"remote-video")

        async def exists_true(*_args, **_kwargs) -> bool:
            return True

        monkeypatch.setattr(app.state.storage, "download", fake_download)
        monkeypatch.setattr(app.state.storage, "exists", exists_true)
        with app.state.sessions() as session:
            task = Task(
                name="remote-conflict",
                status="queued",
                total_files=1,
                source_json={"kind": "rclone", "remote": "src", "path": "in"},
                destination_json={"kind": "rclone", "remote": "dst", "path": "out"},
                requested_params_json=TranscodeParams(hardware_mode="cpu_cpu").model_dump(mode="json", by_alias=True),
            )
            item = TaskFile(relative_path="movie.mkv", stage="pending", source_size=len(b"remote-video"))
            task.files = [item]
            session.add(task)
            session.commit()
            task_id = task.id
            item_id = item.id

        client.portal.call(app.state.scheduler._process_transcode, item_id)
        assert downloads == []

        # Now pre-populate input cache with matching source_size and allow transcode.
        cache_input = settings.cache_dir / "tasks" / task_id / "input" / "movie.mkv"
        cache_input.parent.mkdir(parents=True, exist_ok=True)
        cache_input.write_bytes(b"remote-video")
        async def exists_false(*_args, **_kwargs) -> bool:
            return False

        monkeypatch.setattr(app.state.storage, "exists", exists_false)
        with app.state.sessions() as session:
            file_row = session.get(TaskFile, item_id)
            assert file_row is not None
            file_row.stage = "pending"
            file_row.task.status = "queued"
            session.commit()
        client.portal.call(app.state.scheduler._process_transcode, item_id)
        assert downloads == []
        with app.state.sessions() as session:
            file_row = session.get(TaskFile, item_id)
            assert file_row is not None
            assert file_row.stage == "upload_queued"
