from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from ffpanel.schemas import StorageLocation
from ffpanel.storage import ScanRegistry, StorageError, StorageService, companion_selected


@pytest.mark.parametrize("extension", [".rm", ".rmvb", ".3gp"])
def test_additional_video_extensions_are_recognized(extension: str) -> None:
    entry = StorageService._entry(f"clip{extension}", 0, None)
    assert entry.category == "video"


@pytest.mark.asyncio
async def test_local_scan_and_companion_policies(settings, tmp_path: Path) -> None:
    root = tmp_path / "media" / "library"
    (root / "season").mkdir(parents=True)
    (root / "season" / "episode.mkv").write_bytes(b"video")
    (root / "season" / "episode.ass").write_text("subtitle", encoding="utf-8")
    (root / "poster.jpg").write_bytes(b"image")
    service = StorageService(settings)
    entries = await service.scan(StorageLocation(kind="local", path=str(root)))
    assert [entry.relative_path for entry in entries] == ["poster.jpg", "season/episode.ass", "season/episode.mkv"]
    assert sum(companion_selected(entry, "subtitles") for entry in entries) == 1
    assert sum(companion_selected(entry, "all_non_video") for entry in entries) == 2


@pytest.mark.asyncio
async def test_rclone_locations_are_limited_to_configured_remotes(
    settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = StorageService(settings)
    calls: list[list[str]] = []

    async def list_remotes() -> list[str]:
        return ["media"]

    async def run_json(argv: list[str]) -> list[dict]:
        calls.append(argv)
        return []

    monkeypatch.setattr(service, "list_remotes", list_remotes)
    monkeypatch.setattr(service, "_run_json", run_json)

    assert await service.browse(StorageLocation(kind="rclone", remote="media", path="shows")) == []
    assert calls[0][2] == "media:shows"

    for remote in (":local", "media,skip_links", "missing"):
        with pytest.raises(StorageError) as error:
            await service.browse(StorageLocation(kind="rclone", remote=remote, path="../outside"))
        assert error.value.code == "remote_not_allowed"


def test_path_traversal_is_rejected(settings, tmp_path: Path) -> None:
    service = StorageService(settings)
    with pytest.raises(StorageError, match="允许"):
        service.validate_local(str(tmp_path / "outside"), allow_missing=True)
    with pytest.raises(StorageError, match="相对路径"):
        service.validate_relative("../secret")


def test_scan_token_is_single_use(settings, tmp_path: Path) -> None:
    registry = ScanRegistry(900)
    source = StorageLocation(kind="local", path=str(tmp_path / "media"))
    record = registry.put(source, "none", [])
    assert registry.consume(record.token, source, "none") == record
    with pytest.raises(StorageError, match="失效"):
        registry.consume(record.token, source, "none")



@pytest.mark.parametrize("code", ["EPERM", "EOPNOTSUPP"])
def test_commit_local_falls_back_to_rename_without_hard_links(tmp_path: Path, monkeypatch, code: str) -> None:
    def no_link(*_args, **_kwargs):
        raise OSError(getattr(errno, code), "hard links unsupported")

    monkeypatch.setattr(os, "link", no_link)
    temp = tmp_path / ".ffpanel-movie-abc.part.mkv"
    final = tmp_path / "out" / "movie.mkv"
    temp.write_bytes(b"artifact")

    StorageService.commit_local(temp, final)

    assert final.read_bytes() == b"artifact"
    assert not temp.exists()


def test_commit_local_rename_fallback_never_overwrites(tmp_path: Path, monkeypatch) -> None:
    def no_link(*_args, **_kwargs):
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(os, "link", no_link)
    temp = tmp_path / ".ffpanel-movie-abc.part.mkv"
    final = tmp_path / "movie.mkv"
    temp.write_bytes(b"artifact")
    final.write_bytes(b"existing")

    with pytest.raises(StorageError) as error:
        StorageService.commit_local(temp, final)

    assert error.value.code == "output_conflict"
    assert final.read_bytes() == b"existing"
    assert temp.exists()


def test_commit_local_still_rejects_other_link_errors(tmp_path: Path, monkeypatch) -> None:
    def no_space(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(os, "link", no_space)
    temp = tmp_path / "temp.mkv"
    temp.write_bytes(b"artifact")

    with pytest.raises(OSError):
        StorageService.commit_local(temp, tmp_path / "movie.mkv")
    assert temp.exists()


@pytest.mark.asyncio
async def test_missing_local_path_raises_storage_error_instead_of_file_not_found(settings, tmp_path: Path) -> None:
    service = StorageService(settings)
    missing = tmp_path / "media" / "incoming"
    with pytest.raises(StorageError) as error:
        await service.browse(StorageLocation(kind="local", path=str(missing)))
    assert error.value.code == "path_not_found"
    with pytest.raises(StorageError) as scan_error:
        await service.scan(StorageLocation(kind="local", path=str(missing)))
    assert scan_error.value.code == "path_not_found"


@pytest.mark.asyncio
async def test_local_browse_and_scan_ignore_dangling_and_outside_symlinks(settings, tmp_path: Path) -> None:
    root = tmp_path / "media" / "incoming"
    root.mkdir(parents=True)
    outside = tmp_path / "secret.mkv"
    outside.write_bytes(b"secret")
    (root / "valid.mkv").write_bytes(b"video")
    (root / "dangling.mkv").symlink_to(root / "does-not-exist.mkv")
    (root / "escape.mkv").symlink_to(outside)

    service = StorageService(settings)
    browsed = await service.browse(StorageLocation(kind="local", path=str(root)))
    assert [item["name"] for item in browsed] == ["valid.mkv"]
    scanned = await service.scan(StorageLocation(kind="local", path=str(root)))
    assert [entry.relative_path for entry in scanned] == ["valid.mkv"]


@pytest.mark.asyncio
async def test_remote_single_file_download_does_not_duplicate_filename(settings, tmp_path: Path, monkeypatch) -> None:
    service = StorageService(settings)
    calls: list[list[str]] = []

    async def list_remotes() -> list[str]:
        return ["nas"]

    async def stat(_destination: StorageLocation, _relative_path: str) -> dict:
        return {"size": 100, "modifiedAt": None, "isDir": False, "hashes": {}}

    async def run(argv: list[str], **_kwargs) -> str:
        calls.append(argv)
        return ""

    monkeypatch.setattr(service, "list_remotes", list_remotes)
    monkeypatch.setattr(service, "stat", stat)
    monkeypatch.setattr(service, "_run", run)

    await service.download(
        StorageLocation(kind="rclone", remote="nas", path="movies/avatar.mkv"),
        "avatar.mkv",
        tmp_path / "cache" / "avatar.mkv",
    )
    assert calls[0][2] == "nas:movies/avatar.mkv"


@pytest.mark.asyncio
async def test_upload_artifact_cleans_remote_temp_when_cancelled_or_moveto_fails(settings, tmp_path: Path, monkeypatch) -> None:
    service = StorageService(settings)
    artifact = tmp_path / "movie.part.mp4"
    artifact.write_bytes(b"artifact")
    calls: list[list[str]] = []

    async def list_remotes() -> list[str]:
        return ["nas"]

    async def exists(*_args, **_kwargs) -> bool:
        return False

    async def run(argv: list[str], **_kwargs) -> str:
        calls.append(argv)
        if argv[1] == "moveto":
            raise StorageError("storage_command_failed", "moveto failed")
        return ""

    monkeypatch.setattr(service, "list_remotes", list_remotes)
    monkeypatch.setattr(service, "exists", exists)
    monkeypatch.setattr(service, "_run", run)

    with pytest.raises(StorageError, match="moveto failed"):
        await service.upload_artifact(
            artifact,
            StorageLocation(kind="rclone", remote="nas", path="encoded"),
            "movie.mp4",
        )
    assert [argv[1] for argv in calls] == ["copyto", "moveto", "deletefile"]
    assert calls[2][2] == calls[0][3]
