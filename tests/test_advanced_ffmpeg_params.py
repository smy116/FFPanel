from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ffpanel.config import Settings
from ffpanel.ffmpeg_args import parse_extra_ffmpeg_args
from ffpanel.main import create_app
from ffpanel.media import CapabilitySnapshot, build_ffmpeg_argv, decide_parameters
from ffpanel.scheduler import Scheduler
from ffpanel.schemas import EncodingPreset, HardwareMode, TranscodeParams

RK_CAPS = CapabilitySnapshot(
    "test",
    True,
    True,
    True,
    True,
    ["h264_rkmpp", "hevc_rkmpp", "libx264", "libx265"],
    ["h264_rkmpp", "hevc_rkmpp"],
    ["scale_rkrga", "vpp_rkrga"],
    {},
    None,
)


def _source() -> dict:
    return {
        "durationMs": 60_000,
        "formatBitrateKbps": 4000,
        "video": {
            "codec": "h264",
            "width": 1920,
            "height": 1080,
            "displayWidth": 1920,
            "displayHeight": 1080,
            "bitrateKbps": 4000,
            "fps": 30.0,
            "pixelFormat": "yuv420p",
            "rotation": 0,
        },
        "audio": [{"codec": "aac"}],
        "subtitles": [],
    }


@pytest.mark.parametrize(
    "mode",
    [
        "cpu_cpu",
        "mpp_mpp",
        "cpu_mpp",
        "nvdec_nvenc",
        "cpu_nvenc",
        "qsv_qsv",
        "cpu_qsv",
        "vaapi_vaapi",
        "cpu_vaapi",
    ],
)
def test_gop_size_is_emitted_across_all_backends(
    gpu_snapshot: CapabilitySnapshot, mode: HardwareMode
) -> None:
    caps = RK_CAPS if mode in {"mpp_mpp", "cpu_mpp"} else gpu_snapshot
    effective, reasons = decide_parameters(
        _source(), TranscodeParams(hardware_mode=mode, gop_size=120), caps
    )
    assert reasons == [] or all(item["field"] != "gopSize" for item in reasons)
    assert effective["gopSize"] == 120
    restored = json.loads(json.dumps(effective))
    argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), restored)
    assert argv[argv.index("-g") + 1] == "120"


@pytest.mark.parametrize(
    ("mode", "preset", "expected_native"),
    [
        ("cpu_cpu", "fast", "veryfast"),
        ("cpu_cpu", "balanced", "medium"),
        ("cpu_cpu", "quality", "slow"),
        ("nvdec_nvenc", "fast", "p2"),
        ("cpu_nvenc", "balanced", "p4"),
        ("nvdec_nvenc", "quality", "p6"),
        ("qsv_qsv", "fast", "veryfast"),
        ("cpu_qsv", "balanced", "medium"),
        ("qsv_qsv", "quality", "slow"),
    ],
)
def test_preset_maps_to_native_backend_values(
    gpu_snapshot: CapabilitySnapshot,
    mode: HardwareMode,
    preset: EncodingPreset,
    expected_native: str,
) -> None:
    effective, reasons = decide_parameters(
        _source(), TranscodeParams(hardware_mode=mode, preset=preset), gpu_snapshot
    )
    assert effective["preset"] == expected_native
    assert all(item["field"] != "preset" for item in reasons)
    argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), effective)
    assert argv[argv.index("-preset") + 1] == expected_native


@pytest.mark.parametrize("mode", ["mpp_mpp", "cpu_mpp", "vaapi_vaapi", "cpu_vaapi"])
def test_preset_is_ignored_with_reason_on_unsupported_backends(
    gpu_snapshot: CapabilitySnapshot, mode: HardwareMode
) -> None:
    caps = RK_CAPS if mode in {"mpp_mpp", "cpu_mpp"} else gpu_snapshot
    effective, reasons = decide_parameters(
        _source(), TranscodeParams(hardware_mode=mode, preset="quality"), caps
    )
    assert effective["preset"] is None
    assert any(
        item["field"] == "preset" and item["code"] == "preset_unsupported_by_backend"
        for item in reasons
    )
    argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), effective)
    assert "-preset" not in argv


def test_faststart_applies_to_mp4_and_is_ignored_for_mkv() -> None:
    mp4_eff, mp4_reasons = decide_parameters(
        _source(), TranscodeParams(hardware_mode="cpu_cpu", container="mp4", faststart=True), RK_CAPS
    )
    assert mp4_eff["faststart"] is True
    assert all(item["field"] != "faststart" for item in mp4_reasons)
    mp4_argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), mp4_eff)
    assert mp4_argv[mp4_argv.index("-movflags") + 1] == "+faststart"

    mkv_eff, mkv_reasons = decide_parameters(
        _source(), TranscodeParams(hardware_mode="cpu_cpu", container="mkv", faststart=True), RK_CAPS
    )
    assert mkv_eff["faststart"] is False
    assert any(item["field"] == "faststart" and item["code"] == "faststart_mp4_only" for item in mkv_reasons)
    mkv_argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mkv"), mkv_eff)
    assert "-movflags" not in mkv_argv


def test_audio_bitrate_applies_to_aac_and_is_ignored_for_copy_or_drop() -> None:
    aac_eff, aac_reasons = decide_parameters(
        _source(),
        TranscodeParams(hardware_mode="cpu_cpu", audio_strategy="aac", audio_bitrate_kbps=192),
        RK_CAPS,
    )
    assert aac_eff["audioBitrateKbps"] == 192
    assert all(item["field"] != "audioBitrateKbps" for item in aac_reasons)
    aac_argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), aac_eff)
    assert aac_argv[aac_argv.index("-b:a") + 1] == "192k"

    copy_eff, copy_reasons = decide_parameters(
        _source(),
        TranscodeParams(hardware_mode="cpu_cpu", audio_strategy="copy", audio_bitrate_kbps=192),
        RK_CAPS,
    )
    assert copy_eff["audioBitrateKbps"] is None
    assert any(
        item["field"] == "audioBitrateKbps" and item["code"] == "audio_bitrate_aac_only"
        for item in copy_reasons
    )
    copy_argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), copy_eff)
    assert "-b:a" not in copy_argv


def test_extra_ffmpeg_args_parsing_and_argv_placement() -> None:
    raw = '-bf 2 -profile:v high -x265-params "aq-mode=3:deblock=-1,-1" -vsync -1'
    params = TranscodeParams(hardware_mode="cpu_cpu", extra_ffmpeg_args=raw)
    effective, _ = decide_parameters(_source(), params, RK_CAPS)
    assert effective["extraFfmpegArgs"] == [
        "-bf",
        "2",
        "-profile:v",
        "high",
        "-x265-params",
        "aq-mode=3:deblock=-1,-1",
        "-vsync",
        "-1",
    ]
    argv = build_ffmpeg_argv(Settings(ffmpeg_path="ffmpeg"), Path("in.mkv"), Path("out.mp4"), effective)
    input_idx = argv.index("-i")
    bf_idx = argv.index("-bf")
    muxer_idx = argv.index("-f")
    assert input_idx < bf_idx < muxer_idx
    assert argv[bf_idx : bf_idx + 8] == effective["extraFfmpegArgs"]


@pytest.mark.parametrize(
    "bad_args",
    [
        '-bf "2',
        "-bf 2\n-tune film",
        "/tmp/output.mp4",
        "-bf 2 /tmp/output.mp4",
        "-shortest /tmp/output.mp4",
        "-- -bf 2",
        "-",
        "-i /etc/passwd",
        "-f matroska",
        "-y",
        "-progress pipe:2",
        "-map 0:v:0",
        "-vf scale=640:360",
        "-filter:v:0 scale=640:360",
        "-c:v libx264",
        "-c:v:0 libx264",
        "-vcodec libx264",
        "-b:v 1000k",
        "-b 1000k",
        "-vb 1000k",
        "-r 30",
        "-rc_mode CBR",
        "-hwaccel cuda",
        "-init_hw_device cuda=gpu:0",
        "-gpu 0",
    ],
)
def test_extra_ffmpeg_args_rejects_invalid_and_forbidden_flags(bad_args: str) -> None:
    with pytest.raises(ValueError):
        parse_extra_ffmpeg_args(bad_args)


def test_extra_ffmpeg_args_conflict_checks_against_structured_options() -> None:
    assert parse_extra_ffmpeg_args("-g 60 -preset slow -movflags +faststart -b:a 192k") == (
        "-g",
        "60",
        "-preset",
        "slow",
        "-movflags",
        "+faststart",
        "-b:a",
        "192k",
    )
    with pytest.raises(ValidationError, match="GOP"):
        TranscodeParams(gop_size=60, extra_ffmpeg_args="-g 120")
    with pytest.raises(ValidationError, match="编码预设"):
        TranscodeParams(preset="fast", extra_ffmpeg_args="-preset slow")
    with pytest.raises(ValidationError, match="faststart"):
        TranscodeParams(faststart=True, extra_ffmpeg_args="-movflags +faststart")
    with pytest.raises(ValidationError, match="AAC"):
        TranscodeParams(audio_strategy="aac", audio_bitrate_kbps=192, extra_ffmpeg_args="-b:a 128k")
    with pytest.raises(ValidationError, match="AAC"):
        TranscodeParams(audio_strategy="aac", audio_bitrate_kbps=192, extra_ffmpeg_args="-ab 128k")
    with pytest.raises(ValidationError):
        TranscodeParams(gop_size=0)
    with pytest.raises(ValidationError):
        TranscodeParams(gop_size=3601)


def test_api_rejects_conflicting_extra_args_and_preserves_extra_args_across_fallback(
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_argvs: list[list[str]] = []

    async def fake_run(
        self: Scheduler,
        task_id: str,
        file_id: str,
        argv: list[str],
        duration_ms: int | None,
        input_path: Path,
        output_path: Path,
    ) -> tuple[int, str]:
        del duration_ms, input_path
        recorded_argvs.append(list(argv))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"complete")
        if argv[argv.index("-c:v") + 1] != "libx264":
            return 1, "hardware failed"
        await self._progress(
            task_id,
            file_id,
            {"percent": 100.0, "progress": "end"},
            persist=True,
        )
        return 0, ""

    monkeypatch.setattr(Scheduler, "_run_ffmpeg", fake_run)
    source = tmp_path / "media" / "input"
    destination = tmp_path / "media" / "output"
    source.mkdir(parents=True, exist_ok=True)
    destination.mkdir(parents=True, exist_ok=True)
    (source / "clip.mkv").write_bytes(b"video-content")

    with TestClient(create_app(settings)) as client:
        scan = client.post(
            "/api/v1/storage/scan",
            json={"source": {"kind": "local", "path": str(source)}, "companionFilePolicy": "none"},
        )
        assert scan.status_code == 200
        token = scan.json()["scanToken"]

        bad = client.post(
            "/api/v1/tasks",
            json={
                "source": {"kind": "local", "path": str(source)},
                "destination": {"kind": "local", "path": str(destination)},
                "scanToken": token,
                "companionFilePolicy": "none",
                "params": {
                    "hardwareMode": "mpp_mpp",
                    "videoCodec": "h264",
                    "gopSize": 60,
                    "extraFfmpegArgs": "-g 120",
                },
            },
        )
        assert bad.status_code == 422
        assert bad.json()["code"] == "validation_error"
        assert "GOP" in bad.json()["message"]

        created = client.post(
            "/api/v1/tasks",
            json={
                "source": {"kind": "local", "path": str(source)},
                "destination": {"kind": "local", "path": str(destination)},
                "scanToken": token,
                "companionFilePolicy": "none",
                "params": {
                    "hardwareMode": "mpp_mpp",
                    "autoFallback": True,
                    "videoCodec": "h264",
                    "container": "mp4",
                    "audioStrategy": "aac",
                    "gopSize": 60,
                    "preset": "quality",
                    "faststart": True,
                    "audioBitrateKbps": 192,
                    "extraFfmpegArgs": "-bf 2",
                },
            },
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]

        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            task = client.get(f"/api/v1/tasks/{task_id}").json()
            if task["status"] in {"completed", "failed"}:
                break
            time.sleep(0.05)
        assert task["status"] == "completed"
        item = client.get(f"/api/v1/tasks/{task_id}/files").json()["items"][0]

    assert len(recorded_argvs) == 3
    for argv in recorded_argvs:
        assert argv[argv.index("-g") + 1] == "60"
        assert argv[argv.index("-movflags") + 1] == "+faststart"
        assert argv[argv.index("-b:a") + 1] == "192k"
        assert argv[argv.index("-bf") + 1] == "2"
    # RKMPP attempts omit -preset; final CPU attempt applies -preset slow.
    assert "-preset" not in recorded_argvs[0]
    assert "-preset" not in recorded_argvs[1]
    assert recorded_argvs[2][recorded_argvs[2].index("-preset") + 1] == "slow"
    assert item["parameterDecision"]["effective"]["preset"] == "slow"
    assert item["parameterDecision"]["effective"]["gopSize"] == 60
    assert item["parameterDecision"]["effective"]["extraFfmpegArgs"] == ["-bf", "2"]
