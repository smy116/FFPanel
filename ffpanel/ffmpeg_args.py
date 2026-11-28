"""Controlled parsing and conflict checks for user-supplied extra FFmpeg output arguments."""

from __future__ import annotations

import shlex

ALWAYS_FORBIDDEN_FLAGS: dict[str, str] = {
    # Input / output / container / overwrite
    "-i": "输入路径由系统管理",
    "-f": "封装格式由「输出封装格式」管理",
    "-y": "输出覆盖策略由系统管理",
    "-n": "输出覆盖策略由系统管理",
    # Progress / control / logging
    "-progress": "进度输出由系统管理",
    "-nostdin": "标准输入控制由系统管理",
    "-stdin": "标准输入控制由系统管理",
    "-stats": "进度统计由系统管理",
    "-nostats": "进度统计由系统管理",
    "-stats_period": "进度上报周期由系统管理",
    "-hide_banner": "横幅输出由系统管理",
    "-report": "诊断报告输出由系统管理",
    # Hardware init / decode / rotation
    "-init_hw_device": "硬件设备初始化由系统管理",
    "-filter_hw_device": "硬件滤镜设备由系统管理",
    "-hwaccel": "硬件解码由「编解码方案」管理",
    "-hwaccel_device": "硬件解码设备由系统管理",
    "-hwaccel_output_format": "硬件帧格式由系统管理",
    "-vaapi_device": "VAAPI 设备由系统管理",
    "-qsv_device": "QSV 设备由系统管理",
    "-gpu": "GPU 设备选择由系统管理",
    "-afbc": "Rockchip AFBC 链路由系统管理",
    "-noautorotate": "旋转校正由系统管理",
    "-autorotate": "旋转校正由系统管理",
    "-display_rotation": "旋转校正由系统管理",
    # Stream mapping & filtergraphs
    "-map": "流映射由系统管理",
    "-map_channel": "流映射由系统管理",
    "-vf": "视频滤镜链由系统管理",
    "-filter": "滤镜链由系统管理",
    "-filter_complex": "复杂滤镜链由系统管理",
    "-filter_complex_script": "复杂滤镜脚本由系统管理",
    "-filter_script": "滤镜脚本由系统管理",
    "-lavfi": "滤镜图由系统管理",
    # Codecs & stream switches
    "-c": "编解码器由「编解码方案」与音字幕策略管理",
    "-codec": "编解码器由「编解码方案」与音字幕策略管理",
    "-vcodec": "视频编码器由「编解码方案」管理",
    "-acodec": "音频编码器由「音频策略」管理",
    "-scodec": "字幕编码器由「字幕策略」管理",
    "-dcodec": "数据流编码器由系统管理",
    "-vn": "视频流开关由系统管理",
    "-an": "音频开关由「音频策略」管理",
    "-sn": "字幕开关由「字幕策略」管理",
    "-dn": "数据流开关由系统管理",
    # Managed video bitrate / rate control / frame rate
    "-vb": "视频码率由「目标码率上限」管理",
    "-bitrate": "视频码率由「目标码率上限」管理",
    "-minrate": "最小码率由「码率控制模式」管理",
    "-maxrate": "最大码率由「目标码率上限」管理",
    "-bufsize": "码率缓冲由「目标码率上限」管理",
    "-rc": "码率控制模式由「码率控制模式」管理",
    "-rc_mode": "码率控制模式由「码率控制模式」管理",
    "-r": "帧率由「帧率策略」管理",
    "-fpsmax": "帧率由「帧率策略」管理",
}

NO_VALUE_FLAGS: frozenset[str] = frozenset({
    "-shortest",
    "-copyts",
    "-start_at_zero",
    "-ignore_unknown",
    "-copy_unknown",
    "-bitexact",
    "-re",
    "-fix_sub_duration",
    "-benchmark",
    "-benchmark_all",
    "-dump",
    "-hex",
})


def _is_option_token(token: str) -> bool:
    if not token.startswith("-") or len(token) < 2:
        return False
    # Negative numbers (for example -1, -0.5) are option values, not flags.
    second = token[1]
    return not (second.isdigit() or second == ".")


def _base_flag(token: str) -> str:
    return token.lower().split(":", 1)[0]


def parse_extra_ffmpeg_args(
    raw: str | None,
    *,
    gop_size: int | None = None,
    preset: str = "auto",
    faststart: bool = False,
    audio_bitrate_kbps: int | None = None,
) -> tuple[str, ...]:
    if raw is None or not raw.strip():
        return ()
    if any(char in raw for char in ("\x00", "\r", "\n")):
        raise ValueError("额外 FFmpeg 参数不能包含换行符或空字符")
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError as exc:
        raise ValueError("额外 FFmpeg 参数语法无效，请检查引号配对") from exc
    if not tokens:
        return ()

    expecting_flag = True
    prev_was_no_value_flag = False
    for token in tokens:
        if token in {"-", "--"}:
            raise ValueError(f"额外 FFmpeg 参数不允许使用 {token}")
        is_opt = _is_option_token(token)
        if not is_opt:
            if expecting_flag or prev_was_no_value_flag:
                raise ValueError(
                    f"额外 FFmpeg 参数包含非法位置参数「{token}」，只允许传入 -flag 或 -flag value 形式的参数"
                )
            expecting_flag = True
            prev_was_no_value_flag = False
            continue

        lower = token.lower()
        base = _base_flag(token)

        if base in ALWAYS_FORBIDDEN_FLAGS:
            raise ValueError(f"额外 FFmpeg 参数不允许使用 {token}：{ALWAYS_FORBIDDEN_FLAGS[base]}")

        # -b without stream specifier or -b:v* sets video bitrate, which is always managed.
        if base == "-b":
            if lower == "-b" or lower.startswith("-b:v"):
                raise ValueError(f"额外 FFmpeg 参数不允许使用 {token}：视频码率由「目标码率上限」管理")
            if lower.startswith("-b:a") and audio_bitrate_kbps is not None:
                raise ValueError(
                    f"额外 FFmpeg 参数中的 {token} 与已配置的「AAC 音频码率」冲突，请只保留一处设置"
                )
        if base == "-ab" and audio_bitrate_kbps is not None:
            raise ValueError(
                f"额外 FFmpeg 参数中的 {token} 与已配置的「AAC 音频码率」冲突，请只保留一处设置"
            )
        if base == "-g" and gop_size is not None:
            raise ValueError(
                f"额外 FFmpeg 参数中的 {token} 与已配置的「GOP 关键帧间隔」冲突，请只保留一处设置"
            )
        if base in {"-preset", "-vpre", "-pre"} and preset != "auto":
            raise ValueError(
                f"额外 FFmpeg 参数中的 {token} 与已配置的「编码预设」冲突，请只保留一处设置"
            )
        if base == "-movflags" and faststart:
            raise ValueError(
                f"额外 FFmpeg 参数中的 {token} 与已开启的「MP4 快速起播 (faststart)」冲突，请只保留一处设置"
            )

        expecting_flag = False
        prev_was_no_value_flag = base in NO_VALUE_FLAGS

    return tuple(tokens)
