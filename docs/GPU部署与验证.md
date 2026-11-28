# GPU 部署与验证

FFPanel 提供四个自包含的 Docker Compose 入口，按宿主机架构自动拉取对应的多架构镜像（默认 `ghcr.io/smy116/ffpanel:latest`，可通过环境变量 `FFPANEL_IMAGE` 固定版本）。

## 模式与入口总览

| 模式 | 架构 | Compose 文件 | 依赖的宿主机设备 / 驱动 |
| --- | --- | --- | --- |
| 纯 CPU | `amd64` / `arm64` | `docker-compose.yml` | 无 GPU 要求 |
| Rockchip MPP/RGA | `arm64` | `docker-compose.rockchip.yml` | `/dev/dri`、`/dev/dma_heap`、`/dev/rga`、`/dev/mpp_service` 与内核 MPP/RGA 驱动 |
| NVIDIA NVENC/NVDEC | `amd64` | `docker-compose.nvidia.yml` | 宿主机 NVIDIA 驱动与 NVIDIA Container Toolkit |
| Intel QSV/VAAPI | `amd64` | `docker-compose.intel.yml` | `/dev/dri` 与宿主机 Intel 核显/独显内核驱动（`i915` / `xe`） |

## 设备环境变量

### 通用变量

- `FFPANEL_IMAGE`：可选，覆盖默认镜像标签（例如 `ghcr.io/smy116/ffpanel:1.0.0`）。
- `FFPANEL_HARDWARE_PROBE_TIMEOUT_SECONDS`：启动时单项 GPU 能力探测超时时间，默认 `10.0` 秒（范围 `1–60` 秒）。

### NVIDIA 模式

- `NVIDIA_GPU_ID`：Docker `deploy.resources.reservations.devices.device_ids` 映射的宿主机 GPU 序号，默认 `0`。
- `FFPANEL_NVIDIA_DEVICE`：容器内传递给 FFmpeg `-init_hw_device cuda=gpu:<index>` 和 `-gpu <index>` 的设备索引，默认 `0`（仅映射单卡时容器内索引通常为 `0`）。
- `NVIDIA_DRIVER_CAPABILITIES`：必须包含 `compute,video,utility`。

启动命令：

```bash
docker compose -f docker-compose.nvidia.yml up -d
```

### Intel 模式

- `FFPANEL_INTEL_RENDER_DEVICE`：容器内使用的 DRM render 节点，默认 `/dev/dri/renderD128`。
- `LIBVA_DRIVER_NAME`：默认 `iHD`。

启动命令：

```bash
docker compose -f docker-compose.intel.yml up -d
```

### Rockchip 模式（RK3588）

启动命令：

```bash
docker compose -f docker-compose.rockchip.yml up -d
```

## 严格验证命令

所有验证脚本位于 `scripts/` 目录，均通过生产参数决策器执行且关闭 `autoFallback`，确保不会静默回退到 CPU。

### 1. 构建镜像无 GPU 验收（CI 同款）

```bash
docker run --rm --entrypoint sh -v "$PWD/scripts:/verification:ro" \
  "${FFPANEL_IMAGE:-ghcr.io/smy116/ffpanel:latest}" \
  /verification/verify-image.sh amd64 # 或 arm64
```

### 2. 在已启动容器内执行实机硬件验证

将 `scripts/` 挂载或复制到容器内后，按对应模式执行：

```bash
# 纯 CPU
docker compose exec ffpanel sh /verification/verify-cpu.sh

# Rockchip RK3588
docker compose -f docker-compose.rockchip.yml exec ffpanel sh /verification/verify-rk3588.sh

# NVIDIA
docker compose -f docker-compose.nvidia.yml exec ffpanel sh /verification/verify-nvidia.sh

# Intel QSV + VAAPI（也可通过 --backend qsv 或 --backend vaapi 单独验证）
docker compose -f docker-compose.intel.yml exec ffpanel sh /verification/verify-intel.sh
```

验证脚本会同时检查 H.264 与 HEVC 编解码（可通过 `--codec h264` 或 `--codec hevc` 仅验证单一编码），并对输出文件执行 `ffprobe` 与完整解码校验。
