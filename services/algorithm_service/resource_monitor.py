import csv
import io
import os
import subprocess
from datetime import datetime, timezone

import psutil


def number_or_none(value):
    try:
        return float(value.strip())
    except (TypeError, ValueError):
        return None


def read_gpu_metrics():
    command = [
        "os.getenv("GPU_SMI_COMMAND", "/host-corex/bin/ixsmi"),
        (
            "--query-gpu="
            "index,uuid,name,utilization.gpu,"
            "memory.used,memory.total"
        ),
        "--format=csv,noheader,nounits",
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )

    devices = []

    for row in csv.reader(io.StringIO(result.stdout)):
        if not row:
            continue

        if len(row) != 6:
            raise RuntimeError("nvidia-smi 返回字段数量异常")

        index, uuid, name, utilization, used, total = [
            item.strip() for item in row
        ]

        used_mib = number_or_none(used)
        total_mib = number_or_none(total)

        memory_percent = None

        if (
            used_mib is not None
            and total_mib is not None
            and total_mib > 0
        ):
            memory_percent = round(
                used_mib / total_mib * 100,
                1,
            )

        devices.append({
            "index": int(index),
            "uuid": uuid,
            "name": name,
            "gpu": number_or_none(utilization),
            "gpuMemory": memory_percent,
            "memoryUsedMiB": used_mib,
            "memoryTotalMiB": total_mib,
        })

    return devices


def collect_resources():
    errors = []
    # 使用有时间窗口的采样，避免首次非阻塞采样返回无意义的 0。
    # 该函数由 api_main.py 使用 asyncio.to_thread 在线程中执行。
    cpu_percent = None
    memory_percent = None

    try:
        cpu_percent = round(
            psutil.cpu_percent(interval=0.2),
            1,
        )
    except Exception as exc:
        errors.append(f"CPU 采集失败: {exc}")

    try:
        memory_percent = round(
            psutil.virtual_memory().percent,
            1,
        )
    except Exception as exc:
        errors.append(f"内存采集失败: {exc}")

    devices = []

    try:
        devices = read_gpu_metrics()
    except FileNotFoundError:
        errors.append("未找到 nvidia-smi")
    except subprocess.TimeoutExpired:
        errors.append("GPU 采集超时")
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        errors.append(
            f"nvidia-smi 执行失败: {detail[:200]}"
        )
    except Exception as exc:
        errors.append(f"GPU 采集失败: {exc}")

    # 多卡环境优先按 UUID 指定，避免容器内外索引不一致。
    wanted_uuid = os.getenv("MONITOR_GPU_UUID", "").strip()

    selected = None

    if wanted_uuid:
        selected = next(
            (
                item
                for item in devices
                if item["uuid"] == wanted_uuid
            ),
            None,
        )

        if selected is None:
            errors.append(
                f"没有找到指定 GPU: {wanted_uuid}"
            )

    elif devices:
        selected = devices[0]

    else:
        errors.append("没有可见 GPU")

    return {
        "type": "resource",
        "source": "algorithm_service",
        "scope": "system_visible",
        "timestamp": datetime.now(
            timezone.utc
        ).isoformat(),
        "available": any(
            value is not None
            for value in (
                cpu_percent,
                memory_percent,
                selected["gpu"] if selected else None,
                selected["gpuMemory"] if selected else None,
            )
        ),
        "cpu": cpu_percent,
        "gpu": selected["gpu"] if selected else None,
        "gpuMemory": (
            selected["gpuMemory"] if selected else None
        ),
        "memory": memory_percent,
        "selectedGpuUuid": (
            selected["uuid"] if selected else None
        ),
        "gpus": devices,
        "errors": errors,
    }