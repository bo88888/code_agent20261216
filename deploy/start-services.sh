#!/usr/bin/env bash
set -Eeuo pipefail

PYTHON_BIN="/opt/code-agent-venv/bin/python"
algorithm_pid=""
scheduler_pid=""

mkdir -p /workspace/logs
exec > >(tee -a /workspace/logs/code_agent_runtime.log) 2>&1

cleanup() {
    trap - EXIT INT TERM

    for pid in "$scheduler_pid" "$algorithm_pid"; do
        if [[ -n "$pid" ]]; then
            kill "$pid" 2>/dev/null || true
        fi
    done

    wait || true
}

trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# 此时已挂载CoreX并映射GPU，可检查实际运行环境。
"$PYTHON_BIN" - <<'PY'
import sys
import ctypes
import torch
import torchvision
import ultralytics
import fastapi
import rasterio
import cv2
from osgeo import gdal

print("Python:", sys.executable, flush=True)
print("ctypes:", ctypes.__file__, flush=True)
print("torch:", torch.__version__, flush=True)
print("torchvision:", torchvision.__version__, flush=True)
print("GDAL:", gdal.__version__, flush=True)
print("GPU可用:", torch.cuda.is_available(), flush=True)

if not torch.cuda.is_available():
    raise RuntimeError("容器未发现可用GPU，请检查设备映射和CoreX库")

print("GPU数量:", torch.cuda.device_count(), flush=True)
print("设备0:", torch.cuda.get_device_name(0), flush=True)
PY

cd /app
"$PYTHON_BIN" -m uvicorn app:app \
    --host 0.0.0.0 --port 8888 --workers 1 &
algorithm_pid=$!

ready=0

for attempt in {1..120}; do
    if ! kill -0 "$algorithm_pid" 2>/dev/null; then
        echo "算法服务提前退出"
        exit 1
    fi

    if "$PYTHON_BIN" -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8888/docs', timeout=2).close()" \
        >/dev/null 2>&1; then
        ready=1
        break
    fi

    sleep 1
done

if [[ "$ready" != "1" ]]; then
    echo "算法服务启动超时"
    exit 1
fi

cd /workspace
"$PYTHON_BIN" -m uvicorn api_main:app \
    --host 0.0.0.0 --port 9000 --workers 1 &
scheduler_pid=$!

set +e
wait -n "$algorithm_pid" "$scheduler_pid"
status=$?
set -e

if [[ "$status" == "0" ]]; then
    status=1
fi

exit "$status"