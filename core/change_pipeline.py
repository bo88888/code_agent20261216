import asyncio
import json
from pathlib import Path

import httpx
from time import perf_counter
from clients.ollama_client import OllamaClient
from config import HTTP_TIMEOUT, TOOL_SERVICE_MAP
from core.change_geometry import crop_common_area, normalize_targets
from core.change_matching import compare_targets
from core.target_filter import filter_targets


async def execute_change(
    req,
    spec,
    emit,
    download,
    convert_png,
    path_to_url,
    localize_names,
):
    """独立变化分支：双图校正、共同区域检测、匹配、模型总结。"""
    options = req.change_options

    def log(module, msg, level="INFO"):
        emit("log", {
            "level": level,
            "module": module,
            "msg": msg,
        })
    pipeline_started = perf_counter()
    timings = {}

    async def timed(name, func, *args, **kwargs):
        """记录实际等待时间，同时保留原函数返回值。"""
        started = perf_counter()
        try:
            return await func(*args, **kwargs)
        finally:
            seconds = round(perf_counter() - started, 3)
            timings[name] = seconds
            log("耗时统计", f"{name} 耗时 {seconds:.3f} 秒")

    async with httpx.AsyncClient(
        timeout=HTTP_TIMEOUT,
        trust_env=False,
    ) as http:

        async def tool(name, path, parameters):
            response = await http.post(
                TOOL_SERVICE_MAP[name],
                json={
                    "task_id": req.task_id,
                    "subtask_id": name,
                    "tool_name": name,
                    "parameters": parameters,
                    "input_data": {
                        "tiff_path": str(path),
                        "parsed_requirement": spec,
                        "previous_results": {},
                    },
                },
            )
            response.raise_for_status()
            body = response.json()

            if body.get("success") is not True:
                raise RuntimeError(
                    f"{name}失败：{body.get('message', body)}"
                )
            output = body["output"]

            if isinstance(output.get("detections"), list):
                log(
                    "模型推理",
                    f"{Path(path).name} 检测返回"
                    f"{len(output['detections'])}个原始目标",
                )
            else:
                log(
                    "算法执行",
                    f"{name}完成，输入：{Path(path).name}",
                )

            return output

        async def run_pair(calls):
            # 一侧失败后等待另一侧已发出的请求收尾，再结束父任务。
            results = await asyncio.gather(
                *calls, return_exceptions=True
            )
            errors = [
                str(item)
                for item in results
                if isinstance(item, BaseException)
            ]
            if errors:
                raise RuntimeError("；".join(errors))
            return results


        payload = spec["payload_types"][0].lower()
        preprocess = (
            "optical_enhance_service"
            if payload == "optical"
            else "sar_denoise_service"
        )
        preprocess_key = (
            "optical_enhanced_path"
            if payload == "optical"
            else "sar_denoised_path"
        )
        async def prepare(image_id, url, phase, index):
            log("图像输入", f"开始准备{phase}影像：{image_id}")

            metadata = req.image_metadata[index] if req.image_metadata else None
            image_format = metadata.input_format if metadata else "tiff"

            path = await asyncio.to_thread(
                download,
                str(url),
                f"{req.task_id}_{phase}",
                image_format,
            )

            if image_format == "png":
                log(
                    "图像输入",
                    f"{phase}影像为PNG，按该图四角坐标生成GeoTIFF",
                )

                path = await asyncio.to_thread(
                    convert_png,
                    path,
                    metadata,
                )

                log(
                    "图像输入",
                    f"{phase}影像PNG转GeoTIFF完成：{path}",
                )

            log("预处理", f"开始{phase}影像预处理")
            processed = await tool(preprocess, path, {})
            path = processed[preprocess_key]

            log("几何精矫正", f"开始{phase}影像几何精矫正")

            geometry = await tool(
                "geo_correction_service",
                path,
                {
                    "payload_type": payload,
                    "target_class": spec["target_classes"][0],
                },
            )

            if geometry.get("quality_accepted") is not True:
                raise ValueError(
                    f"{phase}校正结果未通过现有质量门控"
                )

            return geometry["geo_corrected_path"]


        before_path, after_path = await run_pair([
            prepare(req.imageID[0], req.image_url[0], "before", 0),
            prepare(req.imageID[1], req.image_url[1], "after", 1),
        ])

        log("共同区域", "开始生成统一网格和共同有效区域")

        # 位于当前任务输入目录中，延续项目已有共享路径映射。
        output_dir = Path(before_path).parent / "change_overlap"
        pair = await asyncio.to_thread(
            crop_common_area,
            before_path,
            after_path,
            output_dir,
        )

        overlap = {
            key: value
            for key, value in pair.items()
            if not key.endswith("_path")
        }
        overlap.update({
            "before_image_url": path_to_url(pair["before_path"]),
            "after_image_url": path_to_url(pair["after_path"]),
            "registration_error_m": options.registration_error_m,
            "registration_error_source": "request_configuration",
        })
        emit("overlap.ready", {
            "msg": "共同有效区域已生成",
            "data": overlap,
        })

        async def detect(path, image_id, phase):
            targets, excluded = [], []

            # 两个时相并发；同一时相的多个类别先顺序执行。
            for target_class in spec["target_classes"]:
                name = f"{payload}_{target_class}_service"
                log(
                    "模型推理",
                    f"{phase}影像开始检测{target_class}",
                )

                output = await tool(
                    name,
                    path,
                    {
                        "mode": "base_map",
                        "input_preference": "raw",
                        "conf": spec["detection_parameters"]["conf"],
                    },
                )

                if not isinstance(output.get("detections"), list):
                    raise ValueError(f"{name}没有返回有效detections")

                accepted, rejected = await asyncio.to_thread(
                    normalize_targets,
                    path,
                    output["detections"],
                    image_id,
                    phase,
                    target_class,
                )

                for target in [*accepted, *rejected]:
                    target["currentPayloadType"] = payload
                    target["currentSource"] = name

                    for old, new in (
                        ("slicePath", "currentSlicePath"),
                        ("sliceTiffPath", "currentSliceTiffPath"),
                    ):
                        value = target.pop(old, None)
                        if value:
                            target[new] = path_to_url(value)

                targets.extend(accepted)
                excluded.extend(rejected)

                
            original_count = len(targets)
            original_excluded_count = len(excluded)

            # 先按用户需求筛选。
            targets = filter_targets(targets, spec)
            excluded = filter_targets(excluded, spec)

            if any((spec.get("target_filters") or {}).values()):
                log(
                    "类别筛选",
                    f"{phase}影像："
                    f"可比较目标{original_count}个，"
                    f"筛选后{len(targets)}个；"
                    f"边界排除目标{original_excluded_count}个，"
                    f"其中符合指定类别{len(excluded)}个",
                )

            # 再转换中文名称。
            targets = localize_names(targets)
            excluded = localize_names(excluded)
            
            log(
                "模型推理",
                f"{phase}坐标整理完成："
                f"可比较目标{len(targets)}个，"
                f"边界等原因排除{len(excluded)}个",
            )

            report = {
                "imageID": image_id,
                "phase": phase,
                "targets": targets,
                "excluded": excluded,
            }
            emit("image.result", {
                "msg": f"{phase}检测完成，共{len(targets)}个可比较目标",
                "phase": phase,
                "data": report,
            })
            return report

        before, after = await run_pair([
            detect(pair["before_path"], req.imageID[0], "before"),
            detect(pair["after_path"], req.imageID[1], "after"),
        ])

        log("变化比较", "开始类别、距离、尺寸和方向匹配")

        changes = await asyncio.to_thread(
            compare_targets,
            before["targets"],
            after["targets"],
            options,
        )
        statistics = {
            key: len(value) for key, value in changes.items()
        }
        log(
            "变化比较",
            f"比较完成：候选新增{statistics['added']}个，"
            f"候选消失{statistics['removed']}个，"
            f"疑似移动{statistics['moved']}组，"
            f"未变化{statistics['unchanged']}组，"
            f"待确认目标记录{statistics['uncertain']}条",
        )

        emit("change.result", {
            "msg": "目标变化比较完成",
            "data": {
                "statistics": statistics,
                "changes": changes,
            },
        })
    log("模型总结", "开始根据实际变化计算结果生成总结")
    # 模型只总结已经算出的结果，不参与修改匹配结论。
    summary_parts = []
    summary_status = "success"

    try:
        client = OllamaClient()
        evidence = {
            "statistics": statistics,
            "before_count": len(before["targets"]),
            "after_count": len(after["targets"]),
            "registration_error_m": options.registration_error_m,
            "move_threshold_m": options.move_threshold_m,
            "movement_examples": [
                {
                    key: item[key]
                    for key in (
                        "change_id",
                        "displacement_m",
                        "size_difference",
                        "angle_difference_deg",
                    )
                }
                for item in changes["moved"][:10]
            ],
        }

        async for text in client.stream_text([
            {
                "role": "system",
                "content": (
                    "你是遥感变化结果解释员。"
                    "只依据输入统计和匹配结果，用简明中文总结。"
                    "新增、消失是候选检测变化，移动是疑似移动。"
                    "不推断目标身份、移动路径、速度或事件原因。"
                    "uncertain数量是待确认目标记录数。"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(evidence, ensure_ascii=False),
            },
        ]):
            summary_parts.append(text)
            emit("llm.delta", {
                "stage_id": "out",
                "text": text,
            })

    except Exception as exc:
        summary_status = "unavailable"
        log("模型总结", f"总结未完成：{exc}", "WARNING")

    return {
        "operation": "change_detection",
        "code": 200,
        "msg": "双图变化检测完成",
        "data": {
            "overlap": overlap,
            "before": before,
            "after": after,
            "statistics": statistics,
            "changes": changes,
            "summary": {
                "status": summary_status,
                "msg": "".join(summary_parts),
            },
        },
    }