from __future__ import annotations

import base64
import time
from pathlib import Path

from fastapi.testclient import TestClient

from ffpanel.config import Settings
from ffpanel.db import Base, create_db_engine, create_session_factory
from ffpanel.main import create_app
from ffpanel.models import FileStage, Task, TaskFile, TaskStatus


def request_payload(media: Path, scan_token: str) -> dict:
    return {
        "name": "测试批次",
        "source": {"kind": "local", "path": str(media / "input")},
        "destination": {"kind": "local", "path": str(media / "output")},
        "scanToken": scan_token,
        "companionFilePolicy": "subtitles",
        "params": {
            "hardwareMode": "cpu_cpu", "videoCodec": "h264", "container": "mp4",
            "height": 720, "bitrateKbps": 2000, "smartBitrateCap": True,
            "frameRate": "source", "rateControl": "vbr", "audioStrategy": "copy", "subtitleStrategy": "auto",
        },
    }


def test_create_task_runs_pipeline_and_preserves_companion(settings: Settings, tmp_path: Path) -> None:
    media = tmp_path / "media"
    source = media / "input" / "show"
    destination = media / "output"
    source.mkdir(parents=True)
    destination.mkdir()
    (source / "episode.mkv").write_bytes(b"video-content")
    (source / "episode.srt").write_text("subtitle", encoding="utf-8")
    with TestClient(create_app(settings)) as client:
        scan = client.post("/api/v1/storage/scan", json={
            "source": {"kind": "local", "path": str(media / "input")},
            "companionFilePolicy": "subtitles",
        })
        assert scan.status_code == 200, scan.text
        summary = scan.json()
        assert summary["videoCount"] == 1
        assert summary["companionCount"] == 1
        created = client.post("/api/v1/tasks", json=request_payload(media, summary["scanToken"]))
        assert created.status_code == 201, created.text
        assert created.json()["requestedParams"]["autoFallback"] is True
        task_id = created.json()["id"]
        deadline = time.monotonic() + 4
        task = created.json()
        while time.monotonic() < deadline and task["status"] not in {"completed", "failed", "partial_failed"}:
            time.sleep(0.1)
            task = client.get(f"/api/v1/tasks/{task_id}").json()
        assert task["status"] == "completed", task
        assert (destination / "show" / "episode.mp4").exists()
        assert (destination / "show" / "episode.srt").exists()


def test_same_source_destination_is_rejected(settings: Settings, tmp_path: Path) -> None:
    media = tmp_path / "media"
    folder = media / "same"
    folder.mkdir()
    (folder / "one.mp4").write_bytes(b"video")
    with TestClient(create_app(settings)) as client:
        scan = client.post("/api/v1/storage/scan", json={"source": {"kind": "local", "path": str(folder)}, "companionFilePolicy": "none"}).json()
        payload = request_payload(media, scan["scanToken"])
        payload["source"]["path"] = str(folder)
        payload["destination"]["path"] = str(folder)
        response = client.post("/api/v1/tasks", json=payload)
        assert response.status_code == 409
        assert set(response.json()) == {"code", "message", "details", "requestId"}
        assert response.json()["code"] == "same_source_destination"


def test_destination_inside_source_is_rejected(settings: Settings, tmp_path: Path) -> None:
    media = tmp_path / "media"
    source = media / "library"
    nested = source / "encoded"
    source.mkdir(parents=True)
    (source / "one.mp4").write_bytes(b"video")
    with TestClient(create_app(settings)) as client:
        scan = client.post(
            "/api/v1/storage/scan",
            json={"source": {"kind": "local", "path": str(source)}, "companionFilePolicy": "none"},
        ).json()
        payload = request_payload(media, scan["scanToken"])
        payload["source"]["path"] = str(source)
        payload["destination"]["path"] = str(nested)
        response = client.post("/api/v1/tasks", json=payload)
        assert response.status_code == 409
        assert response.json()["code"] == "overlapping_source_destination"


def test_browse_and_scan_missing_local_subdir_return_422_json(settings: Settings, tmp_path: Path) -> None:
    missing = tmp_path / "media" / "incoming"
    with TestClient(create_app(settings)) as client:
        browse = client.post("/api/v1/storage/browse", json={"location": {"kind": "local", "path": str(missing)}})
        assert browse.status_code == 422
        assert browse.json()["code"] == "path_not_found"
        scan = client.post(
            "/api/v1/storage/scan",
            json={"source": {"kind": "local", "path": str(missing)}, "companionFilePolicy": "none"},
        )
        assert scan.status_code == 422
        assert scan.json()["code"] == "path_not_found"


def test_unconfigured_remote_destination_is_rejected(settings: Settings, tmp_path: Path) -> None:
    media = tmp_path / "media"
    source = media / "input"
    source.mkdir()
    (source / "one.mp4").write_bytes(b"video")
    with TestClient(create_app(settings)) as client:
        scan = client.post(
            "/api/v1/storage/scan",
            json={
                "source": {"kind": "local", "path": str(source)},
                "companionFilePolicy": "none",
            },
        ).json()
        payload = request_payload(media, scan["scanToken"])
        payload["source"]["path"] = str(source)
        payload["destination"] = {
            "kind": "rclone",
            "remote": ":local",
            "path": "../outside",
        }
        response = client.post("/api/v1/tasks", json=payload)

        assert response.status_code == 422
        assert response.json()["code"] == "remote_not_allowed"


def test_basic_auth_protects_ui_and_api(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    settings = Settings(
        config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", local_roots=str(media),
        database_url=f"sqlite:///{(tmp_path / 'config' / 'auth.db').as_posix()}", mock_media=True,
        auth_enabled=True, auth_username="operator", auth_password="secret",
    )
    with TestClient(create_app(settings)) as client:
        unauthorized = client.get("/api/v1/snapshot")
        assert unauthorized.status_code == 401
        assert unauthorized.json()["code"] == "unauthorized"
        assert unauthorized.json()["requestId"]
        assert client.get("/api/v1/snapshot", auth=("operator", "secret")).status_code == 200
        assert client.get("/healthz").status_code == 200


def test_basic_auth_accepts_non_ascii_credentials(tmp_path: Path) -> None:
    media = tmp_path / "media"
    media.mkdir()
    settings = Settings(
        config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", local_roots=str(media),
        database_url=f"sqlite:///{(tmp_path / 'config' / 'auth.db').as_posix()}", mock_media=True,
        auth_enabled=True, auth_username="管理员", auth_password="密码123",
    )

    def header(username: str, password: str) -> dict[str, str]:
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/snapshot", headers=header("管理员", "密码123")).status_code == 200
        assert client.get("/api/v1/snapshot", headers=header("管理员", "错误")).status_code == 401
        assert client.get("/api/v1/snapshot", headers=header("operator", "密码123")).status_code == 401


def test_startup_marks_active_work_interrupted(settings: Settings, tmp_path: Path) -> None:
    settings.ensure_directories()
    engine = create_db_engine(settings.db_url)
    Base.metadata.create_all(engine)
    sessions = create_session_factory(engine)
    with sessions() as session:
        task = Task(
            name="crashed", status=TaskStatus.RUNNING.value,
            source_json={"kind": "local", "path": str(tmp_path / "media" / "input")},
            destination_json={"kind": "local", "path": str(tmp_path / "media" / "output")},
            requested_params_json={"hardwareMode": "cpu_cpu", "videoCodec": "h264", "container": "mp4", "height": 720, "bitrateKbps": 2000, "smartBitrateCap": True, "frameRate": "source", "rateControl": "vbr", "audioStrategy": "copy", "subtitleStrategy": "auto"},
            total_files=1,
        )
        task.files = [TaskFile(relative_path="movie.mkv", stage=FileStage.TRANSCODING.value)]
        session.add(task); session.commit(); task_id = task.id
    engine.dispose()
    with TestClient(create_app(settings)) as client:
        task = client.get(f"/api/v1/tasks/{task_id}").json()
        assert task["status"] == "interrupted"
        files = client.get(f"/api/v1/tasks/{task_id}/files").json()["items"]
        assert files[0]["stage"] == "interrupted"


def test_retry_commits_valid_local_checkpoint(settings: Settings, tmp_path: Path) -> None:
    media = tmp_path / "media"
    source = media / "input"; destination = media / "output"
    source.mkdir(parents=True); destination.mkdir()
    artifact = tmp_path / "cache" / "tasks" / "task" / "movie.part.mp4"
    artifact.parent.mkdir(parents=True); artifact.write_bytes(b"complete-artifact")
    settings.ensure_directories()
    engine = create_db_engine(settings.db_url); Base.metadata.create_all(engine); sessions = create_session_factory(engine)
    with sessions() as session:
        task = Task(
            name="checkpoint", status=TaskStatus.INTERRUPTED.value,
            source_json={"kind": "local", "path": str(source)}, destination_json={"kind": "local", "path": str(destination)},
            requested_params_json={"hardwareMode": "cpu_cpu", "videoCodec": "h264", "container": "mp4", "height": 720, "bitrateKbps": 2000, "smartBitrateCap": True, "frameRate": "source", "rateControl": "vbr", "audioStrategy": "copy", "subtitleStrategy": "auto"}, total_files=1,
        )
        task.files = [TaskFile(relative_path="movie.mkv", stage=FileStage.INTERRUPTED.value, completed_artifact_path=str(artifact), final_output_path="movie.mp4", artifact_size=artifact.stat().st_size)]
        session.add(task); session.commit(); task_id = task.id
    engine.dispose()
    with TestClient(create_app(settings)) as client:
        response = client.post(f"/api/v1/tasks/{task_id}/retry")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "completed"
        assert (destination / "movie.mp4").read_bytes() == b"complete-artifact"


def test_delete_task_cleans_local_part_files_logs_and_publishes_deleted_event(settings: Settings, tmp_path: Path, monkeypatch) -> None:
    from ffpanel.events import EventBus

    media = tmp_path / "media"
    source = media / "input"
    destination = media / "output"
    source.mkdir(parents=True)
    destination.mkdir()
    part_file = destination / ".ffpanel-movie-12345678.part.mp4"
    part_file.write_bytes(b"incomplete-part")
    completed_file = destination / "done.mp4"
    completed_file.write_bytes(b"completed-output")

    published: list[tuple[str, dict]] = []
    original_publish = EventBus.publish

    async def capture(self, event_type: str, payload: dict, **kwargs):
        published.append((event_type, payload))
        return await original_publish(self, event_type, payload, **kwargs)

    monkeypatch.setattr(EventBus, "publish", capture)
    app = create_app(settings)
    with TestClient(app) as client:
        with app.state.sessions() as session:
            task = Task(
                name="cleanup",
                status=TaskStatus.STOPPED.value,
                source_json={"kind": "local", "path": str(source)},
                destination_json={"kind": "local", "path": str(destination)},
                requested_params_json={
                    "hardwareMode": "cpu_cpu", "videoCodec": "h264", "container": "mp4",
                    "height": 720, "bitrateKbps": 2000, "smartBitrateCap": True,
                    "frameRate": "source", "rateControl": "vbr", "audioStrategy": "copy", "subtitleStrategy": "auto",
                },
                total_files=2,
            )
            task.files = [
                TaskFile(relative_path="movie.mkv", stage=FileStage.INTERRUPTED.value, temp_output_path=str(part_file)),
                TaskFile(
                    relative_path="done.mkv", stage=FileStage.COMPLETED.value,
                    completed_artifact_path=str(completed_file), final_output_path="done.mp4",
                    artifact_size=completed_file.stat().st_size,
                ),
            ]
            session.add(task)
            session.commit()
            task_id = task.id

        client.portal.call(app.state.events.log, task_id, "info", "diagnostic line")
        assert len(app.state.events.recent_logs(task_id)) == 1
        published.clear()

        response = client.delete(f"/api/v1/tasks/{task_id}")
        assert response.status_code == 204
        assert not part_file.exists()
        assert completed_file.read_bytes() == b"completed-output"
        assert app.state.events.recent_logs(task_id) == []
        assert any(kind == "task.deleted" and payload == {"id": task_id} for kind, payload in published)
        assert not any(kind == "task.state" for kind, _ in published)


def test_spa_fallback_does_not_swallow_unknown_api_routes_and_applies_log_level(
    settings: Settings,
    tmp_path: Path,
    monkeypatch,
) -> None:
    import logging

    import ffpanel.main as main_module

    fake_pkg = tmp_path / "pkg"
    static_dir = fake_pkg / "static"
    static_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    monkeypatch.setattr(main_module, "__file__", str(fake_pkg / "main.py"))

    debug_settings = settings.model_copy(update={"log_level": "DEBUG"})
    with TestClient(main_module.create_app(debug_settings)) as client:
        assert logging.getLogger("ffpanel").level == logging.DEBUG
        missing_api = client.get("/api/v1/does-not-exist")
        assert missing_api.status_code == 404
        assert missing_api.json()["code"] == "not_found"
        spa_page = client.get("/tasks")
        assert spa_page.status_code == 200
        assert "SPA" in spa_page.text
