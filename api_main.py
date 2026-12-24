import json
import uuid
import time
import os
import re
import asyncio
import requests
import logging
import math
import xml.etree.ElementTree as ET

from osgeo import gdal, osr
from urllib.parse import urlparse, unquote, quote
from fastapi import FastAPI, HTTPException, WebSocket
from pydantic import BaseModel, Field
from typing import List, Dict, Any
from pathlib import Path
from datetime import datetime, timezone
from core.schema import ExecutionContext, TaskRequest
from agents.orchestrator_agent import OrchestratorAgent
from agents.postprocess_agent import PostprocessAgent
from agents.replan_agent import ReplanDecisionAgent
from agents.report_agent import ReportAgent
from mcp.registry import ToolRegistry
from agents.invoker_agent import InvokerAgent
from scheduler.scheduler_center import IntelligentScheduler
from agents.llm_understanding_agent import LLMUnderstandingAgent
from clients.ollama_client import OllamaClient
from typing import List, Dict, Any, Literal
from config import HTTP_TIMEOUT, TOOL_SERVICE_MAP, LLM_ENABLED
from core.enums import TaskStatus
from core.ws_events import hub, PipelineEvents
from contextlib import asynccontextmanager
from services.algorithm_service.resource_monitor import collect_resources
from core.chat_api import ChatService
from core.change_pipeline import execute_change
from core.target_filter import filter_targets
from services.postprocess_service.processor import run_false_alarm_filter
from services.tiff_to_png_api import create_tiff_to_png_router


os.environ.pop("PROJ_LIB", None)
os.environ.pop("PROJ_DATA", None)

RESOURCE_URL = os.getenv(
    "ALGORITHM_RESOURCE_URL",
    "http://algorithm_service:8000/internal/resources",
)

# 实际采集 CPU、GPU、显存、内存
async def resource_poll_loop():
    """定时采集资源，并通过已有 WebSocket 连接推送。"""

    while True:
        started = asyncio.get_running_loop().time()

        try:
            # 调用 services/algorithm_service/resource_monitor.py
            # 中已经定义的 collect_resources()。
            message = await asyncio.to_thread(
                collect_resources
            )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            message = {
                "type": "resource",
                "source": "algorithm_service",
                "scope": "system_visible",
                "timestamp": datetime.now(
                    timezone.utc
                ).isoformat(),
                "available": False,
                "cpu": None,
                "gpu": None,
                "gpuMemory": None,
                "memory": None,
                "selectedGpuUuid": None,
                "gpus": [],
                "errors": [
                    f"资源采集失败：{exc}"
                ],
            }

        hub.publish_resource(message)

        elapsed = (
            asyncio.get_running_loop().time() - started
        )

        # 正常约每秒采集一次；采集较慢时不堆积任务。
        await asyncio.sleep(
            max(0.1, 1.0 - elapsed)
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    chat_service.recover()

    monitor_task = asyncio.create_task(
        resource_poll_loop()
    )

    try:
        yield
    finally:
        await chat_service.shutdown()

        monitor_task.cancel()
        await asyncio.gather(
            monitor_task,
            return_exceptions=True,
        )
        
app = FastAPI(title="智能体多载荷调度中心 API" , lifespan=lifespan,)

logger = logging.getLogger(__name__)

# 仅适用于单进程部署。
active_task_ids = set()

TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,100}$")



TASK_RUNTIME_LOG = Path(
    "/workspace/logs/code_agent_runtime.log"
)


class TaskLogAnalysis(BaseModel):
    status: Literal["success", "partial", "failed"]
    summary: str
    stages: List[str] = Field(default_factory=list)
    issues: List[str] = Field(default_factory=list)
    suggestions: List[str] = Field(default_factory=list)


def read_task_log_from_offset(
    start_offset: int,
    max_bytes: int = 16000,
) -> str:
    """只读取本次任务开始之后的日志，最多取最后 16 KB。"""
    try:
        with TASK_RUNTIME_LOG.open("rb") as file:
            file.seek(0, os.SEEK_END)
            end_offset = file.tell()

            if end_offset < start_offset:
                start_offset = 0

            file.seek(
                max(start_offset, end_offset - max_bytes)
            )
            return file.read().decode(
                "utf-8",
                errors="replace",
            )
    except OSError:
        return ""


async def wait_for_task_log(
    start_offset: int,
    task_id: str,
) -> str:
    """
    等待 tee 将本次任务结束标记写入日志文件。
    """
    end_marker = f"[TASK_END] task_id={task_id}"
    latest_log = ""

    for _ in range(30):
        latest_log = await asyncio.to_thread(
            read_task_log_from_offset,
            start_offset,
        )

        if end_marker in latest_log:
            break

        await asyncio.sleep(0.1)

    return latest_log



PROXY_BASE_URL = os.getenv(
    "PUBLIC_FILE_BASE_URL",
    "http://192.168.30.36:8890/data/sample_packet",
).rstrip("/")

DATA_ROOT = Path(
    os.getenv(
        "INTERNAL_DATA_PREFIX",
        "/app/data/sample_packet",
    )
).resolve()

SLICE_PATH_FIELDS = (
    "currentSlicePath",
    "priorSlicePath",
    "slicePath",
    "opticalSlicePath",
    "sarSlicePath",
)

def download_http_file(
    url: str,
    task_id: str,
    file_type: str,
) -> str:
    """下载HTTP文件到容器。"""
    filename = Path(
        unquote(urlparse(url).path)
    ).name

    safe_task_id = re.sub(
        r"[^0-9A-Za-z_.-]+",
        "_",
        task_id,
    )

    download_dir = (
        DATA_ROOT
        / "http_inputs"
        / safe_task_id
    )

    download_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    local_path = download_dir / (
        f"{file_type}_{filename}"
    )

    print(f"[HTTP下载] {url}")

    with requests.get(
        url,
        stream=True,
        timeout=(10, 600),
    ) as response:
        response.raise_for_status()

        with local_path.open("wb") as file:
            for chunk in response.iter_content(
                chunk_size=1024 * 1024
            ):
                file.write(chunk)

    print(f"[HTTP下载完成] {local_path}")

    return str(local_path)

def local_path_to_proxy(path: str) -> str:
    """容器路径转HTTP地址。"""
    relative_path = (
        Path(path)
        .resolve()
        .relative_to(DATA_ROOT)
        .as_posix()
    )
    return (
        f"{PROXY_BASE_URL}/"
        f"{quote(relative_path, safe='/')}"
    )

def convert_slice_paths(targets: list) -> list:
    """
    将最终结果中的容器切片路径转换为HTTP地址。
    同时处理JPG、PNG和GeoTIFF路径。
    """
    path_fields = (
        "currentSlicePath",
        "currentSliceTiffPath",
        "priorSlicePath",
        "priorSliceTiffPath",
        "slicePath",
        "sliceTiffPath",
        "opticalSlicePath",
        "sarSlicePath",
    )

    for target in targets:
        for field in path_fields:
            path = target.get(field)

            if path:
                target[field] = local_path_to_proxy(
                    path
                )

    return targets

# 增加四角坐标计算函数
def get_base_map_corners(tiff_path: str) -> list:
    """获取GeoTIFF四角的WGS84经纬度。"""
    dataset = gdal.Open(tiff_path)
    if dataset is None:
        raise ValueError(f"无法读取底图文件：{tiff_path}")

    geo_transform = dataset.GetGeoTransform()
    width = dataset.RasterXSize
    height = dataset.RasterYSize

    pixel_corners = {
        "leftTop": (0, 0),
        "rightTop": (width, 0),
        "rightBot": (width, height),
        "leftBot": (0, height),
    }

    # 将像素坐标转换为影像原始坐标
    geo_corners = {
        name: gdal.ApplyGeoTransform(
            geo_transform,
            pixel_x,
            pixel_y,
        )
        for name, (pixel_x, pixel_y) in pixel_corners.items()
    }
 
    projection = dataset.GetProjection()

    if not projection:
        dataset = None
        raise ValueError("输入TIFF缺少坐标参考系")

    if projection:
        source_srs = osr.SpatialReference()
        source_srs.ImportFromWkt(projection)
        source_srs.SetAxisMappingStrategy(
            osr.OAMS_TRADITIONAL_GIS_ORDER
        )

        # 已经是经纬度坐标系时，GeoTransform结果就是经纬度，
        # 不再创建WGS84转换器。
        if not source_srs.IsGeographic():
            target_srs = source_srs.CloneGeogCS()
            target_srs.SetAxisMappingStrategy(
                osr.OAMS_TRADITIONAL_GIS_ORDER
            )

            converter = osr.CreateCoordinateTransformation(
                source_srs,
                target_srs,
            )

            if converter is None:
                raise RuntimeError(
                    "无法创建投影坐标到经纬度坐标的转换器"
                )

            converted_corners = {}

            for name, (x, y) in geo_corners.items():
                point = converter.TransformPoint([
                    float(x),
                    float(y),
                    0.0,
                ])

                converted_corners[name] = (
                    point[0],
                    point[1],
                )

            geo_corners = converted_corners

    dataset = None
    result = {}

    for name, (lon, lat) in geo_corners.items():
        if not (-180 <= float(lon) <= 180 and -90 <= float(lat) <= 90):
            raise ValueError("输入TIFF角点经纬度超出有效范围")
        result[f"{name}Lon"] = round(float(lon), 8)
        result[f"{name}Lat"] = round(float(lat), 8)

    return [result]

def build_geo_corrected_images(context) -> list:
    """
    从本次调度结果中提取几何精矫正影像。

    返回：
      - 校正图 HTTP 地址
      - 校正图四角经纬度
      - 清晰度门控结果

    未执行或执行失败时返回空列表。
    """
    images = []
    seen_paths = set()

    for subtask_id, result in context.tool_results.items():
        if result.tool_name != "geo_correction_service":
            continue

        if not result.success:
            continue

        output = result.output or {}

        # 通常在 all_corrected_results 中；兼容只有单个路径的结果。
        candidates = output.get("all_corrected_results") or [output]

        for item in candidates:
            path = item.get("geo_corrected_path")
            if not path or path in seen_paths:
                continue

            seen_paths.add(path)

            entry = {
                "subtaskId": subtask_id,
                "payloadType": item.get("payload_type"),
                "imageUrl": None,
                "corners": [],
                "qualityAccepted": item.get(
                    "quality_accepted",
                    output.get("quality_accepted"),
                ),
            }
            try:
                # 校正后的 TIFF 转成同目录的 PNG。
                png_path = str(Path(path).with_suffix(".png"))
                png = gdal.Translate(png_path, path, format="PNG")

                if png is None:
                    raise RuntimeError(f"TIFF 转 PNG 失败：{path}")

                png.FlushCache()
                png = None

                # 返回 PNG 的 HTTP 地址。
                entry["imageUrl"] = local_path_to_proxy(png_path)

            except Exception as exc:
                entry["urlError"] = str(exc)
                print(
                    f"[几何结果] PNG 生成或 URL 转换失败: {path}: {exc}",
                    flush=True,
                )

            try:
                # 读取校正后 TIFF 自己的地理信息，而不是沿用原图角点。
                entry["corners"] = get_base_map_corners(path)
            except Exception as exc:
                entry["cornersError"] = str(exc)
                print(
                    f"[几何结果] 校正图角点提取失败: {path}: {exc}",
                    flush=True,
                )

            images.append(entry)

    return images



TARGET_NAME_ZH_MAP = {
    # 舰船
    "aircraft_carrier": "航空母舰",
    "destroyer": "驱逐舰",
    "cruiser": "巡洋舰",
    "amphibious": "登陆舰",
    "depot_ship": "补给舰",
    "HJship": "海警船",
    "BHship": "濒海战斗舰",
    "minchuan": "民船",
    "other_junchuan": "其他",
    "huweijian": "护卫舰",

    # 飞机
    "hongzhaji": "轰炸机",
    "yunshuji": "运输机",
    "Helicopter": "直升机",
    "UAV": "无人机",
    "airline": "民航客机",
    "fighter": "战斗机",
    "jiayouji": "加油机",
    "other": "其他",
    "yujingji": "预警机",
}

def localize_target_names(targets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    localized_targets = []
    for target in targets:
        item = dict(target)
        target_name = item.get("targetName")
        if target_name is not None:
            item["targetName"] = TARGET_NAME_ZH_MAP.get(
                target_name,
                target_name,
            )
        localized_targets.append(item)
    return localized_targets

def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool_name, service_url in TOOL_SERVICE_MAP.items():
        registry.register(tool_name, service_url)
    return registry

def build_orchestration_payload(context: ExecutionContext) -> Dict[str, Any]:
    return {
        "imageAssessment": context.metadata.get("image_assessment", {}),
        "stageDecisions": context.metadata.get("stage_decisions", {}),
        "plan": context.plan_rationale,
        "trace": context.execution_trace,
        "replan_events": context.replan_events,
        "skipped": context.skipped_tools,
    }


def build_frontend_report(context: ExecutionContext) -> Dict[str, Any]:
    report = dict(context.final_report or {})
    # 调试时想看智能体调度过程，就注释掉下面这一行。
    # report.pop("orchestration", None)
    # report.pop("execution_status", None)
    return report

# 定义前端传过来的数据结构
class PipelineRequest(BaseModel):
    task_id: str = ""
    instruction: str = ""
    tiff_path: str
    input_format: str = "tiff"
    requirement_xml_path: str = ""
    # 载荷类型：# 0 = 光学 OPTICAL# 1 = SAR
    dataType: int | None = None
    # 目标类型：0 = 舰船 ship；1 = 飞机 plane； 3 = 车辆 vehicle
    mode: int | None = None
    # 以下四角用于 PNG 转 GeoTIFF。
    # Lng 是经度，Lat 是纬度，单位为度。
    leftTopLng: float | None = None
    leftTopLat: float | None = None
    rightTopLng: float | None = None
    rightTopLat: float | None = None
    rightBotLng: float | None = None
    rightBotLat: float | None = None
    leftBotLng: float | None = None
    leftBotLat: float | None = None

    # 当前测试按 WGS84 的影像外边界坐标处理。
    crs: str = "EPSG:4326"
    cornerConvention: str = "image_outer_boundary"

    execution_policy: Dict[str, str] = Field(default_factory=dict)
    need_spatial_fusion: bool = True
    imageID: int = 1
    userID: int = 1

@app.websocket("/ws/task/{task_id}")
async def task_websocket(
    websocket: WebSocket,
    task_id: str,
):
    if not TASK_ID_PATTERN.fullmatch(task_id):
        await websocket.close(code=1008)
        return

    await hub.serve(task_id, websocket)

# PNG转成tiff
def convert_request_png_to_geotiff(png_path: str, req: PipelineRequest,) -> str:
    """将 PNG 按请求中的四角坐标转换为北向 GeoTIFF。"""

    if req.crs.upper() != "EPSG:4326":
        raise ValueError("当前只支持 EPSG:4326 坐标系")

    if req.cornerConvention != "image_outer_boundary":
        raise ValueError("四角坐标必须表示影像外边界")
    # 顺序：左上、右上、右下、左下；每项为（经度，纬度）。
    corners = [
        (req.leftTopLng, req.leftTopLat),
        (req.rightTopLng, req.rightTopLat),
        (req.rightBotLng, req.rightBotLat),
        (req.leftBotLng, req.leftBotLat),
    ]

    if any(
        lon is None or lat is None
        for lon, lat in corners
    ):
        raise ValueError("PNG 请求必须提供完整的四角经纬度")

    if any(
        not math.isfinite(lon)
        or not math.isfinite(lat)
        or not -180 <= lon <= 180
        or not -90 <= lat <= 90
        for lon, lat in corners
    ):
        raise ValueError("四角经纬度无效，请检查数值和经纬度顺序")

    (left, top), (right, top_right), \
        (right_bottom, bottom), (left_bottom, bottom_left) = corners

    # 当前只支持北向矩形，允许少量坐标舍入误差。
    tolerance = 1e-7
    if not (
        left < right
        and bottom < top
        and abs(top - top_right) <= tolerance
        and abs(bottom - bottom_left) <= tolerance
        and abs(left - left_bottom) <= tolerance
        and abs(right - right_bottom) <= tolerance
    ):
        raise ValueError("四角不是有效的北向矩形，请检查坐标和角点顺序")

    source_path = Path(png_path)
    output_path = source_path.with_name(
        f"{source_path.stem}_georeferenced.tif"
    )

    source = gdal.Open(str(source_path), gdal.GA_ReadOnly)
    if source is None or source.GetDriver().ShortName != "PNG":
        raise ValueError(f"无法读取有效的 PNG 图片：{source_path}")

    try:
        result = gdal.Translate(
            str(output_path),
            source,
            format="GTiff",
            outputBounds=[left, top, right, bottom],
            outputSRS="EPSG:4326",
            creationOptions=[
                "TILED=YES",
                "COMPRESS=LZW",
                "BIGTIFF=IF_SAFER",
            ],
        )

        if result is None:
            raise RuntimeError("PNG 转 GeoTIFF 失败")

        result.FlushCache()
        result = None

    finally:
        source = None

    print(
        f"[PNG转TIFF完成] {source_path} -> {output_path}",
        flush=True,
    )

    return str(output_path)


# 接口一：原来的全域底图识别接口 
@app.post("/api/v1/task/submit")
async def submit_task(req: PipelineRequest):
    input_format = req.input_format.strip().lower()

    if input_format == "tiff":
        if not req.requirement_xml_path.strip():
            raise HTTPException(400, "TIFF 请求需要提供 requirement_xml_path")
        return await execute_pipeline(req)

    if input_format != "png":
        raise HTTPException(400, "input_format 只支持 tiff 或 png")

    payload = {0: "OPTICAL", 1: "SAR"}.get(req.dataType)
    target = {0: "ship", 1: "plane", 3: "vehicle"}.get(req.mode)

    if payload is None:
        raise HTTPException(400, "dataType 无效：0=光学，1=SAR")

    if target is None:
        raise HTTPException(400, "mode 无效：0=舰船，1=飞机，3=车辆")

    return await execute_pipeline(
        req,
        parsed_requirement={
            "payload_types": [payload],
            "target_classes": [target],
            "constraints": {"need_geo_correction": True},
        },
        png_input=True,
    )

async def execute_pipeline(
    req: PipelineRequest,
    event_sink=None,
    # local_requirement_xml=None,
    # parse_instruction=True,
    parsed_requirement=None,
    png_input=False,

):
    start_time = time.time()
    task_id = req.task_id.strip() if req.task_id else f"TASK_{uuid.uuid4().hex[:6]}"
    # 新增websocket调用
    if task_id in active_task_ids:
        raise HTTPException(
            status_code=409,
            detail=f"任务正在执行：{task_id}",
        )
    active_task_ids.add(task_id)

    events = PipelineEvents(
        task_id=task_id,
        image_id=getattr(req, "imageID", 1),
        user_id=req.userID,
        event_sink=event_sink,

    )
    try:
        events.initialize()
        events.begin("input", 1)
        events.log("INFO", "图像输入", f"开始处理任务：{task_id}")

        log_start_offset = (
            TASK_RUNTIME_LOG.stat().st_size
            if TASK_RUNTIME_LOG.exists()
            else 0
        )

        print(
            f"[TASK_START] task_id={task_id}",
            flush=True,
        )
        events.log(
            "INFO",
            "图像输入",
            "开始下载影像和需求 XML",
        )

        # 1. 下载HTTP输入文件，获得容器内部路径
                # 1. 对话入口只下载影像；旧接口下载影像和XML。
        try:
            if png_input:
                # 1. 下载后端提供的 PNG。
                local_png_path = await asyncio.to_thread(
                    download_http_file,
                    req.tiff_path,
                    task_id,
                    "png",
                )

                events.log(
                    "INFO",
                    "图像输入",
                    "PNG 下载完成，开始写入地理坐标并转换为 TIFF",
                )

                # 2. 用请求中的四角坐标生成 GeoTIFF。
                local_tiff_path = await asyncio.to_thread(
                    convert_request_png_to_geotiff,
                    local_png_path,
                    req,
                )

                # PNG 请求没有 XML。
                local_xml_path = ""

                events.log(
                    "SUCCESS",
                    "图像输入",
                    f"PNG 转换 TIFF 完成：{local_tiff_path}",
                )

            elif parsed_requirement is not None:
                # 保留原来的对话任务逻辑。
                local_tiff_path = await asyncio.to_thread(
                    download_http_file,
                    req.tiff_path,
                    task_id,
                    "tiff",
                )

                local_xml_path = ""

            else:
                # 保留原来的 TIFF + XML 下载逻辑。
                local_tiff_path, local_xml_path = await asyncio.gather(
                    asyncio.to_thread(
                        download_http_file,
                        req.tiff_path,
                        task_id,
                        "tiff",
                    ),
                    asyncio.to_thread(
                        download_http_file,
                        req.requirement_xml_path,
                        task_id,
                        "requirement",
                    ),
                )

        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"HTTP输入文件下载失败：{exc}",
            ) from exc
        
        events.log(
            "SUCCESS",
            "图像输入",
            "影像和需求 XML 下载完成",
        )

        events.complete("input", 1, reason="影像及需求文件已下载")

        # 新增：计算底图四角坐标
        try:
            base_map_corners = await asyncio.to_thread(
                get_base_map_corners,
                local_tiff_path,
            )
        except Exception as exc:
            # 坐标异常应交给智能体决定是否执行几何校正，不在入口直接终止。
            base_map_corners = []
            print(f"[影像评估] 原始影像四角坐标暂不可用：{exc}")
        
            events.log(
                "WARNING",
                "影像评估",
                f"原始影像四角坐标暂不可用：{exc}，继续由智能体评估",
            )

        # 2. 使用下载后的容器路径创建任务
        request = TaskRequest(
            task_id=task_id,
            instruction=req.instruction,

            tiff_path=local_tiff_path,
            requirement_xml_path=local_xml_path,
            payload_types=[],
            target_classes=[],
            # target_region={},
            output_requirements={
                "format": "json",
                "need_confidence": True,
                "need_suggestion": True,
                "need_spatial_fusion": req.need_spatial_fusion,
            },
        )
        context = ExecutionContext(request=request)

        registry = build_registry()

        events.log(
            "INFO",
            "任务编排",
            "开始需求理解与任务规划",
        )
        # 3. 规则型 Orchestrator 持有完整上下文，完成理解、动态拆解和可解释规划。

        # 3. 需求理解、动态拆解和任务规划。
        events.begin("input", 0)

        overrides = {
            "detection_mode": "base_map",
            "execution_policy": req.execution_policy,
        }

        orchestrator = OrchestratorAgent(registry)

        if parsed_requirement is None:
            # 旧接口：继续读取XML，并结合用户指令解析需求。
            context = await orchestrator.prepare_with_llm(
                context,
                overrides=overrides,
            )
        else:
            # 新对话接口：直接使用已经校验的需求字典。
            context = await asyncio.to_thread(
                orchestrator.prepare_from_requirement,
                context,
                parsed_requirement,
                overrides=overrides,
            )

        # 需求存在歧义时，返回问题，不继续执行算法。
        if context.metadata.get("need_clarification"):
            events.log(
                "WARNING",
                "任务编排",
                "需求需要进一步澄清，本轮不执行算法",
            )

            events.complete(
                "input",
                0,
                reason="需求已解析，等待用户澄清",
            )
            events.finish("input")
            events.close_unfinished(failed=False)

            return {
                "code": 202,
                "msg": "need_clarification",
                "task_id": task_id,
                "questions": context.metadata.get(
                    "clarification_questions",
                    [],
                ),
            }
        events.describe_input(context)
        events.complete("input", 0, reason="载荷、目标类别及执行计划已解析")
        events.finish("input")

        events.log(
            "SUCCESS",
            "任务编排",
            f"任务规划完成，共生成 {len(context.subtasks)} 个子任务",
        )
        events.bind(context)
        if event_sink is not None:
            event_sink({
                "type": "plan.ready",
                "execution_strategy": "rebuild",
                "affected_stages": (
                    parsed_requirement.get("affected_stages", [])
                    if parsed_requirement
                    else []
                ),
                "subtasks": [
                    {
                        "id": task.subtask_id,
                        "tool": task.tool_name,
                        "dependencies": task.dependencies,
                        "parameters": task.parameters,
                    }
                    for task in context.subtasks
                ],
            })

        # 4. 智能调度执行：并发、重试、失败路由和结构化轨迹。
        invoker = InvokerAgent(registry, timeout=HTTP_TIMEOUT)
        scheduler = IntelligentScheduler(invoker, ReplanDecisionAgent() , event_callback=events.on_trace,)
        context = await scheduler.run_async(context)
        events.refresh(context)
        if context.metadata.get("scheduler_error"):
            events.log(
                "ERROR",
                "调度器",
                f"调度未正常完成：{context.metadata['scheduler_error']}",
            )
            events.close_unfinished(failed=True)

        # 5. 后处理与报告
        events.log("INFO", "后处理", "开始后处理")
        context = await asyncio.to_thread(
            PostprocessAgent().run,
            context,
            progress=events.postprocess_callback(),
        )
        events.log("SUCCESS", "后处理", "后处理完成")
        events.begin("out", 0)
        events.log("INFO", "结果输出", "开始生成报告")
        context = await asyncio.to_thread(
            ReportAgent().run,
            context,
        )
        # context = PostprocessAgent().run(context)
        # context = ReportAgent().run(context)

        end_time = time.time()
        time_cost = round(end_time - start_time, 2)
        finish_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 增加几何精矫正的图片和四角点坐标
        geo_corrected_images = await asyncio.to_thread(
            build_geo_corrected_images,
            context,
        )

        raw_report = build_frontend_report(context)
        clean_report = {
            "code": raw_report["code"],
            "msg": raw_report["msg"],          
            "task_id": task_id,
            "detection_time": finish_time,     
            "time_cost_seconds": time_cost,    
            "data": localize_target_names(raw_report["data"]),
            "baseMapCorners": base_map_corners, 
            "geoCorrectedImages": geo_corrected_images,
            "orchestration": build_orchestration_payload(context),
            # "execution_status":raw_report["execution_status"]
        }

        # 6. 把结果中的容器切片路径转换成HTTP地址

        if parsed_requirement is not None:
            clean_report["detectionParameters"] = {
                result.tool_name: result.output["detection_parameters"]
                for result in context.tool_results.values()
                if (
                    result.success
                    and "detection_parameters" in result.output
                )
            }

        if parsed_requirement is not None and any((parsed_requirement.get("target_filters") or {}).values()):
            original_count = len(clean_report["data"])
            clean_report["data"] = filter_targets(clean_report["data"], parsed_requirement)
            selected_count = len(clean_report["data"])

            events.log(
                "INFO",
                "类别筛选",
                f"检测结果{original_count}个，按用户指定细分类保留{selected_count}个",
            )

            if clean_report["code"] == 200:
                clean_report["msg"] = f"任务执行成功。按指定细分类筛选后共发现{selected_count}个目标。"


        clean_report["data"] = convert_slice_paths(
            clean_report["data"]
        )

        events.complete("out", 0)
        events.begin("out", 1)

        # 7. 保存最终报告
        output_dir = Path("outputs")
        output_dir.mkdir(exist_ok=True)  
        report_path = output_dir / f"report_{task_id}.json"

        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(clean_report, f, ensure_ascii=False, indent=2)

        print(f"✅ 报告已成功保存至容器内部路径: {report_path}")
        events.log(
            "SUCCESS",
            "结果输出",
            "检测报告已保存",
        )

        # 补充日志分析
        print(
            f"[TASK_END] task_id={task_id}",
            flush=True,
        )

        log_analysis_enabled = (
            not png_input
            and LLM_ENABLED
            and os.getenv(
                "LOG_ANALYSIS_ENABLED",
                "true",
            ).lower() == "true"
        )

        if log_analysis_enabled:
            events.log(
                "INFO",
                "日志分析",
                "开始分析本次任务执行日志",
            )
            try:
                latest_log = await wait_for_task_log(
                    log_start_offset,
                    task_id,
                )

                analysis_input = {
                    "task_id": task_id,
                    "user_instruction": req.instruction,
                    "xml_requirement": context.metadata.get(
                        "xml_requirement",
                        {},
                    ),
                    "llm_requirement": context.metadata.get(
                        "llm_requirement",
                        {},
                    ),
                    "final_requirement": (
                        context.parsed_requirement
                    ),
                    "stage_decisions": context.metadata.get(
                        "stage_decisions",
                        {},
                    ),
                    "execution_trace": (
                        context.execution_trace[-100:]
                    ),
                    "replan_events": (
                        context.replan_events[-30:]
                    ),
                    "skipped_tools": context.skipped_tools,
                    "quality_report": context.quality_report,
                    "report_summary": {
                        "code": clean_report["code"],
                        "message": clean_report["msg"],
                        "target_count": len(
                            clean_report["data"]
                        ),
                    },
                    "latest_runtime_log": latest_log,
                }

                model = OllamaClient(
                    timeout=int(
                        os.getenv(
                            "LOG_ANALYSIS_TIMEOUT",
                            "180",
                        )
                    )
                )

                result = await model.chat_json(
                    
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "你是任务执行日志分析员。"
                                "依据提供的本次任务请求、需求理解结果、"
                                "执行轨迹、最新运行日志和报告摘要，"
                                "按时间顺序分析任务过程。"
                                "指出需求与实际执行是否一致、"
                                "各阶段结果、失败或重试原因。"
                                "只根据输入中存在的证据判断，"
                                "不得虚构目标数量、模型结果或报错。"
                                "使用简明中文。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                analysis_input,
                                ensure_ascii=False,
                                default=str,
                            ),
                        },
                    ],
                    schema_model=TaskLogAnalysis,
                )

                analysis = (
                    result.model_dump()
                    if hasattr(result, "model_dump")
                    else result.dict()
                )

                clean_report["logAnalysis"] = {
                    "model": model.model,
                    **analysis,
                }
                events.log(
                    "INFO",
                    "日志分析",
                    f"分析结果：{analysis.get('summary', '')}",
                )

                print(
                    f"[Log Analysis] task_id={task_id} "
                    f"status={analysis['status']} "
                    f"summary={analysis['summary']}",
                    flush=True,
                )

            except Exception as exc:
                # 日志分析失败不改变已经完成的检测结果。
                clean_report["logAnalysis"] = {
                    "status": "unavailable",
                    "summary": "本地模型未完成日志分析",
                    "error": str(exc)[:300],
                }
                events.log(
                    "WARNING",
                    "日志分析",
                    f"日志分析未完成：{exc}，保留已有检测结果",
                )
                print(
                    f"[Log Analysis] task_id={task_id} "
                    f"failed={exc}",
                    flush=True,
                )

            # 模型分析后更新耗时，并将分析结果写回同一报告。
            clean_report["time_cost_seconds"] = round(
                time.time() - start_time,
                2,
            )

            with report_path.open(
                "w",
                encoding="utf-8",
            ) as file:
                json.dump(
                    clean_report,
                    file,
                    ensure_ascii=False,
                    indent=2,
                )

        events.complete("out", 1)
        events.finish("out")
        events.log(
            "INFO",
            "任务流程",
            f"本轮处理结束，报告已保存，返回代码：{clean_report['code']}",
        )
        events.close_unfinished(failed=False)

        return clean_report
    
    except asyncio.CancelledError:
        events.log(
            "WARNING",
            "任务流程",
            "调度协程被取消，底层算法是否停止需单独确认",
        )
        events.close_unfinished(failed=False)
        raise

    except Exception as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)

        events.log(
            "ERROR",
            "任务流程",
            f"任务执行失败：{detail}",
        )
        events.close_unfinished(failed=True)
        raise

    finally:
        try:
            events.ended()
        finally:
            active_task_ids.discard(task_id)


class SlicePathItem(BaseModel):
    id: str
    path: str

class SliceRequest(BaseModel):
    # dataType：0=光学，1=SAR
    # mode：0=舰船，1=飞机，3=车辆
    dataType: int | None = None
    mode: int | None = None

    payloadType: str = ""
    targetClass: str = ""
    pointPath: List[SlicePathItem]
    tiff_path: str = ""
    baseMapPath: str = ""
    input_format: str = "png"
    # PNG 底图的四角经纬度，表示影像外边界    
    leftTopLng: float | None = None    
    leftTopLat: float | None = None
    rightTopLng: float | None = None    
    rightTopLat: float | None = None
    rightBotLng: float | None = None    
    rightBotLat: float | None = None
    leftBotLng: float | None = None    
    leftBotLat: float | None = None
    crs: str = "EPSG:4326"
    cornerConvention: str = "image_outer_boundary"
    requirement_xml_path: str = ""
    task_id: str = ""
    imageID: int = 1
    userID: int = 1
    # requirement_xml_path: str = "/workspace/data/requirement.xml"

# 接口二：切片 + 大区域底图联合识别接口
@app.post("/api/v1/task/slice_infer")
async def slice_infer(req: SliceRequest):
    start_time = time.time()

    payload_map = {0: "OPTICAL", 1: "SAR"}
    target_map = {0: "ship", 1: "plane", 3: "vehicle"}
    old_payload = req.payloadType.strip().upper()
    old_target = req.targetClass.strip().lower()
    payload_type = payload_map[req.dataType] if req.dataType is not None else old_payload
    target_class = target_map[req.mode] if req.mode is not None else old_target
    task_id = req.task_id.strip() or f"SLICE_FUSION_{uuid.uuid4().hex[:6]}"
    if not TASK_ID_PATTERN.fullmatch(task_id):
        raise HTTPException(
            status_code=422,
            detail="task_id 只能包含字母、数字、下划线和横线，长度 1～100",
        )

    if task_id in active_task_ids:
        raise HTTPException(
            status_code=409,
            detail=f"任务正在执行：{task_id}",
        )

    events = PipelineEvents(
        task_id=task_id,
        image_id=req.imageID,
        user_id=req.userID,
    )

    active_task_ids.add(task_id)

    try:
        events.initialize()
        events.begin("input", 1)
        events.log(
            "INFO",
            "切片输入",
            f"开始处理切片任务：{task_id}，切片数量：{len(req.pointPath)}",
        )
        events.log(
            "INFO",
            "切片输入",
            "开始下载需求 XML、底图和切片文件",
        )

        # 1. 下载XML、底图和所有切片
        try:
            if req.requirement_xml_path.strip():
                # 兼容以前的请求：如果传了 XML，仍然下载并使用。
                local_xml_path = await asyncio.to_thread(
                    download_http_file,
                    req.requirement_xml_path,
                    task_id,
                    "requirement",
                )
            else:
                # 没有传 XML 时，根据请求参数在容器内部生成需求文件。
                if payload_type not in {"OPTICAL", "SAR"}:
                    raise ValueError("payloadType 只支持 OPTICAL 或 SAR")

                if target_class not in {"ship", "plane", "vehicle"}:
                    raise ValueError("targetClass 只支持 ship、plane 或 vehicle")

                task_dir = DATA_ROOT / "http_inputs" / task_id
                task_dir.mkdir(parents=True, exist_ok=True)

                xml_path = task_dir / "generated_requirement.xml"

                root = ET.Element("requirement")

                ET.SubElement(root, "task_type").text = "multi_payload_detection"

                payload_types = ET.SubElement(root, "payload_types")
                ET.SubElement(payload_types, "type").text = payload_type

                target_classes = ET.SubElement(root, "target_classes")
                ET.SubElement(target_classes, "class").text = target_class

                ET.ElementTree(root).write(
                    str(xml_path),
                    encoding="utf-8",
                    xml_declaration=True,
                )

                local_xml_path = str(xml_path)

                print(
                    f"[切片输入] 未提供 XML，已根据请求参数生成：{local_xml_path}",
                    flush=True,
                )
            # local_xml_path = await asyncio.to_thread(
            #     download_http_file,
            #     req.requirement_xml_path,
            #     task_id,
            #     "requirement",
            # )
            # 优先使用tiff_path，兼容旧字段baseMapPath
            # 只做切片识别时，两个字段都可以不传。
            base_map_url = (
                req.tiff_path.strip()
                or req.baseMapPath.strip()
            )

            # 默认没有底图。
            local_base_map_path = ""

            # 只有传入底图时，才下载和转换底图。
            if base_map_url:
                local_base_map_path = await asyncio.to_thread(
                    download_http_file,
                    base_map_url,
                    task_id,
                    "base_map",
                )

                input_format = req.input_format.strip().lower()

                if input_format == "png":
                    # PNG 底图使用四角坐标转换为 GeoTIFF。
                    local_base_map_path = await asyncio.to_thread(
                        convert_request_png_to_geotiff,
                        local_base_map_path,
                        req,
                    )

                    events.log(
                        "SUCCESS",
                        "切片输入",
                        f"PNG 底图已转换为 GeoTIFF：{local_base_map_path}",
                    )

                elif input_format != "tiff":
                    raise ValueError(
                        "input_format 只支持 tiff 或 png"
                    )


            local_slice_paths = await asyncio.gather(
                *[
                    asyncio.to_thread(
                        download_http_file,
                        item.path,
                        task_id,
                        f"slice_{index}",
                    )
                    for index, item in enumerate(
                        req.pointPath,
                        start=1,
                    )
                ]
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"HTTP输入文件下载失败：{exc}",
            ) from exc
        events.log(
            "SUCCESS",
            "切片输入",
            f"文件下载完成，共下载 {len(local_slice_paths)} 张切片",
        )
        events.complete(
            "input",
            1,
            reason=(
                f"已加载 {len(local_slice_paths)} 张切片"
                # + ("和底图" if local_base_map_path else "，本次没有底图")
            ),
        )
        # 2. 只有传入底图时才读取四角坐标。
        # 单独切片识别没有底图，返回空列表。
        base_map_corners = []

        if local_base_map_path:
            try:
                base_map_corners = await asyncio.to_thread(
                    get_base_map_corners,
                    str(local_base_map_path),
                )

                print(
                    f"[底图角点提取完成] "
                    f"path={local_base_map_path}, "
                    f"corners={base_map_corners}"
                )

                events.log(
                    "SUCCESS",
                    "切片输入",
                    "底图四角坐标提取完成",
                )

            except Exception as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"底图四角坐标提取失败：{exc}",
                ) from exc
        
        # 3. 重新组织成本地切片路径
        slice_paths = [
            {
                "id": item.id,
                "path": local_path,
            }
            for item, local_path in zip(
                req.pointPath,
                local_slice_paths,
            )
        ]

        registry = build_registry()

        invoker = InvokerAgent(
            registry,
            timeout=HTTP_TIMEOUT,
        )

        scheduler = IntelligentScheduler(
            invoker,
            ReplanDecisionAgent(),
            event_callback=events.on_trace,
        )

        all_current_targets = []

        # =========================
        # 3. 大区域底图识别流程
        # =========================
        if local_base_map_path:
            base_request = TaskRequest(
                task_id=f"{task_id}_BASE",
                tiff_path=str(local_base_map_path),
                requirement_xml_path=str(local_xml_path),
                payload_types=[payload_type],
                target_classes=[target_class],
                output_requirements={
                    "format": "json",
                    "need_confidence": True,
                    "need_suggestion": True,
                    "need_spatial_fusion": False
                },
            )

            base_context = ExecutionContext(request=base_request)

            base_context = OrchestratorAgent(registry).prepare(
                base_context,
                overrides={
                    "detection_mode": "base_map",
                    "payload_types": [payload_type],
                    "target_classes": [target_class],
                    "constraints": {"need_geo_correction": True}
                }
            )

            base_context = await scheduler.run_async(base_context)
            base_context = PostprocessAgent().run(
                base_context,
                progress=lambda j, state, message: (
                    events.log("INFO", "虚警剔除", f"底图：{message}")
                    if j == 0 and state == "log" else None
                ),
            )

            base_targets = base_context.metadata.get("fused_targets", [])
            all_current_targets.extend(base_targets)

        # 4. 切片识别流程
        slice_request = TaskRequest(
            task_id=f"{task_id}_SLICE",
            tiff_path="",
            requirement_xml_path=str(local_xml_path),
            payload_types=[payload_type],
            target_classes=[target_class],
            output_requirements={
                "format": "json",
                "need_confidence": True,
                "need_suggestion": True,
                "need_spatial_fusion": False
            },
        )

        slice_context = ExecutionContext(request=slice_request)
        events.log(
            "INFO",
            "切片编排",
            "开始生成切片识别执行计划",
        )
        events.begin("input", 0)
        slice_context = OrchestratorAgent(registry).prepare(
            slice_context,
            overrides={
                "detection_mode": "slice",
                "slice_inputs": {
                    "pointPath": slice_paths,
                    "payloadType": payload_type,
                    "targetClass": target_class
                },
                "constraints": {"need_geo_correction": False},
            }
        )
        events.log(
            "SUCCESS",
            "切片编排",
            f"执行计划已生成，共 {len(slice_context.subtasks)} 个子任务",
        )

        events.describe_input(slice_context)
        events.complete("input", 0, reason="切片载荷、目标类别及执行计划已解析")
        events.finish("input")

        # 根据实际子任务汇总 pre / inf 的状态。
        events.bind(slice_context)

        slice_context = await scheduler.run_async(slice_context)
        events.refresh(slice_context)
        if slice_context.metadata.get("scheduler_error"):
            events.log(
                "ERROR",
                "切片调度",
                f"调度异常：{slice_context.metadata['scheduler_error']}",
            )
            events.close_unfinished(failed=True)

        events.log(
            "INFO",
            "切片后处理",
            "开始汇总切片识别结果",
        )
        slice_context = await asyncio.to_thread(
            PostprocessAgent().run,
            slice_context,
            progress=events.postprocess_callback(),
        )
        events.log(
            "SUCCESS",
            "切片后处理",
            "切片结果后处理完成",
        )
        slice_targets = slice_context.metadata.get("fused_targets", [])
        all_current_targets.extend(slice_targets)

        # =========================
        # 3. 待增加融合部分
        # =========================
        final_targets = slice_targets

        # 后续可以改成：
        # final_targets = run_qb_fusion(all_current_targets)
        # final_targets = run_history_pool_fusion(
        #     current_targets=final_targets,
        #     task_id=task_id,
        #     region={}
        # )

        end_time = time.time()
        time_cost = round(end_time - start_time, 2)
        finish_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if not slice_targets:
            response_code = 500
            response_msg = f"failed, no valid slice targets returned from {len(req.pointPath)} slices"
        else:
            response_code = 200
            response_msg = f"success, processed {len(req.pointPath)} slices"

        events.begin("out", 0)
        events.log(
            "INFO",
            "结果输出",
            "开始整理识别结果并保存报告",
        )

        final_response = {
            "code": response_code,
            "msg": response_msg,
            "task_id": task_id,
            "detection_time": finish_time,
            "time_cost_seconds": time_cost,
            "baseMapCorners": base_map_corners,
            "data": localize_target_names(final_targets),
        }
        final_response["data"] = convert_slice_paths(
            final_response["data"]
        )

        events.complete("out", 0)
        events.begin("out", 1)
        output_dir = Path("outputs")
        output_dir.mkdir(parents=True, exist_ok=True)

        report_path = output_dir / f"report_slice_{task_id}.json"

        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(final_response, f, ensure_ascii=False, indent=2)
        print(f"✅ 联合识别报告已保存至: {report_path}")

        events.complete("out", 1)
        events.finish("out")
        events.log(
            "SUCCESS" if response_code == 200 else "WARNING",
            "切片任务",
            (
                f"本轮处理结束，提交切片 {len(req.pointPath)} 张，"
                f"结果目标 {len(final_response['data'])} 个，"
                f"返回代码 {response_code}"
            ),
        )
        events.close_unfinished(failed=False)
        return final_response
    except asyncio.CancelledError:
        events.log(
            "WARNING",
            "切片任务",
            "调度协程被取消，底层算法是否停止需单独确认",
        )
        events.close_unfinished(failed=False)
        raise

    except Exception as exc:
        detail = (
            exc.detail
            if isinstance(exc, HTTPException)
            else str(exc)
        )

        events.log(
            "ERROR",
            "切片任务",
            f"执行失败：{detail}",
        )
        events.close_unfinished(failed=True)
        raise

    finally:
        try:
            events.ended()
        finally:
            active_task_ids.discard(task_id)

class LLMUnderstandRequest(BaseModel):
    instruction: str
    task_context: Dict[str, Any] = {}

@app.get("/api/v1/llm/health")
async def llm_health():

    client = OllamaClient()

    try:
        result = await client.health_check()

        models = [
            model.get("name")
            for model in result.get("models", [])
        ]

        return {
            "code": 200,
            "msg": "vLLM connected",
            "models": models,
        }

    except Exception as exc:
        return {
            "code": 500,
            "msg": str(exc),
        }
@app.post("/api/v1/llm/understand")
async def llm_understand(req: LLMUnderstandRequest):

    agent = LLMUnderstandingAgent()

    try:
        requirement = await agent.run(
            user_instruction=req.instruction,
            task_context=req.task_context,
        )

        # Pydantic v2
        if hasattr(requirement, "model_dump"):
            data = requirement.model_dump()

        # Pydantic v1
        else:
            data = requirement.dict()

        return {
            "code": 200,
            "msg": "success",
            "data": data,
        }

    except Exception as exc:
        return {
            "code": 500,
            "msg": str(exc),
            "data": None,
        }
async def execute_chat_image(
    req,
    image_id,
    image_url,
    requirement,
    emit,
):
    metadata = (
        req.image_metadata[req.imageID.index(image_id)]
        if req.image_metadata
        else None
    )

    if metadata:
        image_fields = (
            metadata.model_dump()
            if hasattr(metadata, "model_dump")
            else metadata.dict()
        )
    else:
        image_fields = {
            key: getattr(req, key)
            for key in (
                "input_format",
                "leftTopLng", "leftTopLat",
                "rightTopLng", "rightTopLat",
                "rightBotLng", "rightBotLat",
                "leftBotLng", "leftBotLat",
                "crs", "cornerConvention",
            )
        }

    pipeline_request = PipelineRequest(
        task_id=f"CHAT_IMG_{uuid.uuid4().hex}",
        instruction=req.instruction,
        tiff_path=str(image_url),
        **image_fields,

        requirement_xml_path="",
        execution_policy=req.execution_policy,
        need_spatial_fusion=req.need_spatial_fusion,
        imageID=image_id,
        userID=req.userID,
    )

    return await execute_pipeline(
        pipeline_request,
        event_sink=emit,
        parsed_requirement=requirement,
        png_input=pipeline_request.input_format.strip().lower() == "png",
    )


async def execute_chat_change(req, requirement, emit):
    return await execute_change(
        req=req,
        spec=requirement,
        emit=emit,
        download=download_http_file,
        convert_png=convert_request_png_to_geotiff,
        path_to_url=local_path_to_proxy,
        localize_names=localize_target_names,
    )

chat_service = ChatService(
    execute_chat_image,
    execute_change=execute_chat_change,
)

app.include_router(
    create_tiff_to_png_router(DATA_ROOT, download_http_file)
)

app.include_router(chat_service.router)



if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)

