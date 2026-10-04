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
from ffpanel.models import Task, TaskFile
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
