import pytest
from fastapi.testclient import TestClient

from ffpanel.main import create_app
from ffpanel.models import CompanionFile, Task, TaskFile
from ffpanel.scheduler import Scheduler
from ffpanel.schemas import TranscodeParams


@pytest.mark.parametrize("checkpoint", ["temporary", "committed"])
def test_retry_recounts_completed_checkpoints(settings, monkeypatch, checkpoint: str) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        destination = settings.allowed_local_roots[0] / "output"
        destination.mkdir()
        artifact = destination / (".part.mp4" if checkpoint == "temporary" else "movie.mp4")
        artifact.write_bytes(b"complete-artifact")
        with app.state.sessions() as session:
            task = Task(
                name="checkpoint", status="interrupted", total_files=2,
                failed_files=1, skipped_files=1, last_error="old failure",
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "local", "path": str(destination)},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
                companion_total=1, companion_completed=0,
            )
            task.files = [
                TaskFile(
                    relative_path="movie.mkv", stage="interrupted",
                    completed_artifact_path=str(artifact), final_output_path="movie.mp4",
                    artifact_size=artifact.stat().st_size, last_error="old failure",
                ),
                TaskFile(relative_path="skipped.mkv", stage="skipped"),
            ]
            task.companions = [
                CompanionFile(relative_path="movie.srt", category="subtitle", stage="completed")
            ]
            session.add(task)
            session.commit()
            task_id = task.id
        response = client.post(f"/api/v1/tasks/{task_id}/retry")
        assert response.status_code == 200, response.text
        value = response.json()
        assert value["status"] == "completed"
        assert value["completedFiles"] == 1
        assert value["failedFiles"] == 0
        assert value["skippedFiles"] == 1
        assert value["companionCompleted"] == 1
        assert value["percent"] == 100
        assert value["finishedAt"] is not None
        assert value["lastError"] is None
        files = client.get(f"/api/v1/tasks/{task_id}/files").json()["items"]
        completed = next(item for item in files if item["stage"] == "completed")
        assert completed["finishedAt"] is not None
        assert (destination / "movie.mp4").read_bytes() == b"complete-artifact"
        snapshot = client.get("/api/v1/snapshot").json()
        assert snapshot["metrics"]["completedVideos"] == 1


@pytest.mark.parametrize("conflict", [False, True])
def test_retry_recounts_pending_and_conflicting_files(settings, monkeypatch, conflict: bool) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        destination = settings.allowed_local_roots[0] / "output"
        destination.mkdir()
        if conflict:
            (destination / "retry.mp4").write_bytes(b"existing")
        with app.state.sessions() as session:
            task = Task(
                name="mixed", status="failed", total_files=2, failed_files=2,
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "local", "path": str(destination)},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            task.files = [
                TaskFile(relative_path="done.mkv", stage="completed"),
                TaskFile(
                    relative_path="retry.mkv", stage="failed", last_error="old failure",
                    final_output_path="retry.mp4", artifact_size=100,
                ),
            ]
            session.add(task)
            session.commit()
            task_id = task.id
        value = client.post(f"/api/v1/tasks/{task_id}/retry").json()
        assert value["completedFiles"] == 1
        assert value["failedFiles"] == int(conflict)
        assert value["status"] == ("partial_failed" if conflict else "queued")
        assert value["percent"] == (100 if conflict else 50)
        assert bool(value["finishedAt"]) == conflict
        assert bool(value["lastError"]) == conflict
        if conflict:
            assert (destination / "retry.mp4").read_bytes() == b"existing"


def test_successful_remote_upload_cleans_input_and_output_cache(settings, monkeypatch) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        input_cache = settings.cache_dir / "tasks" / "cache-test" / "input" / "movie.mkv"
        artifact = settings.cache_dir / "tasks" / "cache-test" / "output" / "movie.mp4"
        input_cache.parent.mkdir(parents=True)
        artifact.parent.mkdir(parents=True)
        input_cache.write_bytes(b"source")
        artifact.write_bytes(b"output")
        with app.state.sessions() as session:
            task = Task(
                name="remote cache",
                status="running",
                total_files=1,
                source_json={"kind": "rclone", "remote": "source", "path": "incoming"},
                destination_json={"kind": "rclone", "remote": "destination", "path": "encoded"},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            task.files = [
                TaskFile(
                    relative_path="movie.mkv",
                    stage="upload_queued",
                    input_cache_path=str(input_cache),
                    completed_artifact_path=str(artifact),
                    final_output_path="movie.mp4",
                    artifact_size=artifact.stat().st_size,
                )
            ]
            session.add(task)
            session.commit()
            item_id = task.files[0].id

        async def upload_artifact(*args, **kwargs) -> str:
            return "destination:encoded/movie.mp4"

        monkeypatch.setattr(app.state.storage, "upload_artifact", upload_artifact)
        client.portal.call(app.state.scheduler._process_upload, item_id)

        assert not input_cache.exists()
        assert not artifact.exists()
        with app.state.sessions() as session:
            item = session.get(TaskFile, item_id)
            assert item is not None
            assert item.stage == "completed"


def test_retry_upload_only_task_transitions_to_running_and_recovers_after_restart(settings, monkeypatch) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        artifact = settings.cache_dir / "tasks" / "upload-only" / "output" / "movie.part.mp4"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"complete-output")
        with app.state.sessions() as session:
            task = Task(
                name="upload-only",
                status="interrupted",
                total_files=1,
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "rclone", "remote": "nas", "path": "encoded"},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            task.files = [
                TaskFile(
                    relative_path="movie.mkv",
                    stage="interrupted",
                    completed_artifact_path=str(artifact),
                    final_output_path="movie.mp4",
                    artifact_size=artifact.stat().st_size,
                )
            ]
            session.add(task)
            session.commit()
            task_id = task.id
            item_id = task.files[0].id

        async def stat_missing(*_args, **_kwargs):
            return None

        monkeypatch.setattr(app.state.storage, "stat", stat_missing)
        retried = client.post(f"/api/v1/tasks/{task_id}/retry")
        assert retried.status_code == 200
        assert retried.json()["status"] == "queued"

        observed_status: list[str] = []

        async def upload_fails(*_args, **_kwargs):
            with app.state.sessions() as session:
                current = session.get(Task, task_id)
                assert current is not None
                observed_status.append(current.status)
            raise RuntimeError("simulated crash during upload")

        monkeypatch.setattr(app.state.storage, "upload_artifact", upload_fails)
        client.portal.call(app.state.scheduler._process_upload, item_id)
        assert observed_status == ["running"]

        # Even if a row is somehow left queued with an active uploading file, recover() must recover it.
        with app.state.sessions() as session:
            current = session.get(Task, task_id)
            assert current is not None
            current.status = "queued"
            current.files[0].stage = "uploading"
            session.commit()
        recovered = client.portal.call(app.state.scheduler.recover)
        assert recovered == 1
        with app.state.sessions() as session:
            current = session.get(Task, task_id)
            assert current is not None
            assert current.status == "interrupted"
            assert current.files[0].stage == "interrupted"


def test_recover_preserves_local_checkpoint_before_atomic_commit(settings, monkeypatch) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        destination = settings.allowed_local_roots[0] / "output"
        destination.mkdir()
        part = destination / ".ffpanel-movie-12345678.part.mp4"
        part.write_bytes(b"finished-local-output")
        with app.state.sessions() as session:
            task = Task(
                name="crash-before-commit",
                status="running",
                total_files=1,
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "local", "path": str(destination)},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            task.files = [
                TaskFile(
                    relative_path="movie.mkv",
                    stage="transcoding",
                    temp_output_path=str(part),
                    completed_artifact_path=str(part),
                    final_output_path="movie.mp4",
                    artifact_size=part.stat().st_size,
                )
            ]
            session.add(task)
            session.commit()
            task_id = task.id

        assert client.portal.call(app.state.scheduler.recover) == 1
        assert part.is_file()
        retried = client.post(f"/api/v1/tasks/{task_id}/retry")
        assert retried.status_code == 200
        assert retried.json()["status"] == "completed"
        assert (destination / "movie.mp4").read_bytes() == b"finished-local-output"


def test_retry_fallback_to_pending_cleans_corrupt_artifact_and_resets_metadata(settings, monkeypatch) -> None:
    monkeypatch.setattr(Scheduler, "_next_transcode_id", lambda self: None)
    monkeypatch.setattr(Scheduler, "_next_transfer", lambda self: None)
    app = create_app(settings)
    with TestClient(app) as client:
        corrupt = settings.cache_dir / "tasks" / "corrupt" / "output" / "movie.part.mp4"
        corrupt.parent.mkdir(parents=True)
        corrupt.write_bytes(b"short")
        with app.state.sessions() as session:
            task = Task(
                name="corrupt-artifact",
                status="failed",
                total_files=1,
                source_json={"kind": "local", "path": str(settings.allowed_local_roots[0])},
                destination_json={"kind": "rclone", "remote": "nas", "path": "encoded"},
                requested_params_json=TranscodeParams().model_dump(mode="json", by_alias=True),
            )
            task.files = [
                TaskFile(
                    relative_path="movie.mkv",
                    stage="failed",
                    completed_artifact_path=str(corrupt),
                    final_output_path="movie.mp4",
                    artifact_size=99999,
                    last_exit_code=0,
                    ffmpeg_argv_json=["ffmpeg"],
                )
            ]
            session.add(task)
            session.commit()
            task_id = task.id

        async def stat_missing(*_args, **_kwargs):
            return None

        monkeypatch.setattr(app.state.storage, "stat", stat_missing)
        response = client.post(f"/api/v1/tasks/{task_id}/retry")
        assert response.status_code == 200
        assert not corrupt.exists()
        with app.state.sessions() as session:
            item = session.get(Task, task_id).files[0]
            assert item.stage == "pending"
            assert item.completed_artifact_path is None
            assert item.artifact_size is None
            assert item.last_exit_code is None
            assert item.ffmpeg_argv_json is None
