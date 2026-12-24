import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from fastapi import WebSocket, WebSocketDisconnect
from core.enums import TaskStatus


logger = logging.getLogger(__name__)


@dataclass(eq=False)
class Subscriber:
    websocket: WebSocket
    queue: asyncio.Queue = field(
        default_factory=lambda: asyncio.Queue(maxsize=2048)
    )
    overflow: asyncio.Event = field(default_factory=asyncio.Event)


class TaskEventHub:
    """
    单进程事件中心。

    publish() 必须在 FastAPI 所在事件循环调用。
    工作线程不要直接调用 publish()。
    """

    def __init__(self):
        self.connections = defaultdict(set)

    def publish(self, task_id: str, message: dict):
        for subscriber in tuple(self.connections.get(task_id, ())):
            if subscriber.overflow.is_set():
                continue

            try:
                subscriber.queue.put_nowait(dict(message))
            except asyncio.QueueFull:
                subscriber.overflow.set()
                logger.warning(
                    "WebSocket queue overflow: task_id=%s", task_id
                )
                
    def publish_resource(self, message: dict):
        """
        资源是服务级指标。
        向当前已连接的所有任务通道发送同一份采样结果。
        """
        for task_id in tuple(self.connections):
            self.publish(task_id, message)


    async def serve(self, task_id: str, websocket: WebSocket):
        subscriber = Subscriber(websocket)

        # 在握手完成前注册，避免客户端一收到握手成功就提交任务时漏消息。
        self.connections[task_id].add(subscriber)
        jobs = []

        try:
            await websocket.accept()

            async def sender():
                while True:
                    message = await subscriber.queue.get()
                    await asyncio.wait_for(
                        websocket.send_json(message),
                        timeout=10,
                    )

            async def receiver():
                while True:
                    message = await websocket.receive()

                    if message["type"] == "websocket.disconnect":
                        return

                    # 该接口只订阅进度。
                    # 不把文本消息解释成停止算法等控制命令。
                    # 心跳由 WebSocket 协议层处理。

            jobs = [
                asyncio.create_task(sender()),
                asyncio.create_task(receiver()),
                asyncio.create_task(subscriber.overflow.wait()),
            ]

            done, _ = await asyncio.wait(
                jobs,
                return_when=asyncio.FIRST_COMPLETED,
            )

            for job in done:
                job.result()

            if subscriber.overflow.is_set():
                await asyncio.wait_for(
                    websocket.close(
                        code=1013,
                        reason="Client is too slow",
                    ),
                    timeout=3,
                )

        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception(
                "WebSocket connection closed: task_id=%s", task_id
            )
        finally:
            for job in jobs:
                job.cancel()

            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)

            members = self.connections.get(task_id)
            if members is not None:
                members.discard(subscriber)
                if not members:
                    self.connections.pop(task_id, None)


hub = TaskEventHub()


NODE_NAMES = {
    "input": "输入与任务编排",
    "pre": "预处理",
    "feat": "几何精矫正",
    "inf": "模型推理",
    "post": "后处理",
    "out": "报告输出",
}

# j 为稳定的前端步骤下标；新增字段 label/outcome 不改变既有状态枚举。
NODE_STEPS = {
    "input": ("文字解析", "加载图像"),
    "pre": ("光学图像增强", "SAR Lee 去噪"),
    "feat": ("几何精矫正", "校正结果核验"),
    "inf": ("YOLO 目标检测", "ResNet50 切片分类"),
    "post": ("虚警剔除", "空间融合", "结果统计"),
    "out": ("报告整理", "JSON 报告保存"),
}


def tool_slot(task):
    if task.tool_name == "geo_correction_service" or task.stage == "geometry":
        return "feat", 0
    if task.tool_name == "sar_denoise_service":
        return "pre", 1
    if task.tool_name == "optical_enhance_service" or task.stage == "preprocess":
        return "pre", 0
    if task.tool_name == "slice_detection_service":
        return "inf", 1
    return "inf", 0


def tool_node(task):
    return tool_slot(task)[0]


class PipelineEvents:
    def __init__(self, task_id: str, image_id: int = 1, user_id: int = 1,event_sink=None):
        self.task_id = task_id
        self.image_id = image_id
        self.user_id = user_id
        self.event_sink = event_sink
        self.node_states = {}
        self.step_states = {}
        self.ended_sent = False
        self.task_slots = {}
        self.checked_geometry = set()
        self.step_details = {}
        self.step_labels = {}

    def _publish(self, message):
        if self.ended_sent:
            return

        message = {
            "imageID": self.image_id,
            "userID": self.user_id,
            **message,
        }

        hub.publish(self.task_id, message)

        if self.event_sink is not None:
            self.event_sink(dict(message))



    def log(self, level: str, module: str, msg: str):
        if self.ended_sent:
            return
        if level not in {
            "INFO", "DEBUG", "SUCCESS", "WARNING", "ERROR"
        }:
            raise ValueError(f"非法日志级别: {level}")

        self._publish({
            "type": "log",
            "level": level,
            "module": module,
            "msg": str(msg),
            "imageID": self.image_id,
            "userID": self.user_id,
        })

    def node(self, node_id: str, state: str):
        if self.ended_sent:
            return
        if state not in {
            "pending", "running", "success", "error", "stopped"
        }:
            raise ValueError(f"非法节点状态: {state}")

        if self.node_states.get(node_id) == state:
            return

        self.node_states[node_id] = state

        self._publish({
            "type": "node",
            "label": NODE_NAMES[node_id],
            "id": node_id,
            "state": state,
            "imageID": self.image_id,
            "userID": self.user_id,
        })

    def step(self, node_id: str, j: int, state: str, *, outcome=None, reason=""):
        if self.ended_sent:
            return
        if j >= len(NODE_STEPS[node_id]):
            raise ValueError(f"未知步骤: {node_id}/{j}")
        if j < 0:
            raise ValueError("步骤下标不能小于 0")

        if state not in {"pending", "active", "success", "error"}:
            raise ValueError(f"非法步骤状态: {state}")

        key = (node_id, j)
        detail = (state, outcome, reason)
        if self.step_details.get(key) == detail:
            return

        self.step_states[key] = state
        self.step_details[key] = detail

        self._publish({
            "type": "step",
            "label": self.step_labels.get((node_id, j), NODE_STEPS[node_id][j]) + ("（本次无需执行）" if outcome == "skipped" else ""),
            "outcome": outcome,
            "reason": reason,
            "id": node_id,
            "j": j,
            "state": state,
            "imageID": self.image_id,
            "userID": self.user_id,
        })

    def initialize(self):
        for node_id in NODE_NAMES:
            self.node(node_id, "pending")
            for j in range(len(NODE_STEPS[node_id])):
                self.step(node_id, j, "pending")

    def begin(self, node_id, j):
        self.node(node_id, "running")
        self.step(node_id, j, "active")

    def complete(self, node_id, j, *, reason=""):
        self.step(node_id, j, "success", outcome="executed", reason=reason)

    def skip(self, node_id, j, reason):
        # success 表示该步骤已处理；outcome=skipped 明确表示没有执行算法。
        if self.step_details.get((node_id, j)) == ("success", "skipped", reason):
            return
        self.begin(node_id, j)
        self.step(node_id, j, "success", outcome="skipped", reason=reason)
        self.log("INFO", NODE_NAMES[node_id], f"{NODE_STEPS[node_id][j]}：本次无需执行；{reason}")

    def stage(self, node_id: str, state: str):
        # 兼容旧入口；步骤由真实边界调用 begin/complete，不批量补成功。
        self.node(node_id, state)

    def finish(self, node_id):
        states = [self.step_states.get((node_id, j)) for j in range(len(NODE_STEPS[node_id]))]
        if "error" in states:
            self.node(node_id, "error")
        elif all(state == "success" for state in states):
            self.node(node_id, "success")

    def describe_input(self, context):
        req = context.parsed_requirement
        payload_names = {"OPTICAL": "光学", "SAR": "SAR", "ELINT": "电子侦察"}
        target_names = {"ship": "舰船", "plane": "飞机", "vehicle": "车辆"}
        payloads = req.get("payload_types") or context.request.payload_types
        targets = req.get("target_classes") or context.request.target_classes
        payload_text = "、".join(payload_names.get(str(x).upper(), str(x)) for x in payloads) or "未明确"
        target_text = "、".join(target_names.get(str(x).lower(), str(x)) for x in targets) or "未明确"
        self.log("INFO", "图像输入", f"需求解析：载荷={payload_text}；目标类别={target_text}（需求类别，不是检测结果）")
        metrics = context.metadata.get("image_assessment", {})
        if metrics.get("width") and metrics.get("height"):
            self.log("INFO", "图像输入", f"影像读取：{metrics['width']}×{metrics['height']}；dtype={metrics.get('dtype')}；路径={context.request.tiff_path}")

    def describe_assessment(self, context):
        metrics = context.metadata.get("image_assessment", {})
        thresholds = context.metadata.get("assessment_thresholds", {})
        if context.metadata.get("image_assessment_error"):
            self.log("WARNING", "影像评估", "指标不可用：" + context.metadata["image_assessment_error"])
        else:
            bit = metrics.get("bit_depth")
            if bit is not None:
                self.log("INFO", "影像评估", f"位深={bit} bit；" + ("需要转换为模型输入位深" if bit > 8 else "不需要降低位深"))
            for key, title, threshold_key, low in (
                ("contrast_score", "对比度", "optical_low_contrast", True),
                ("noise_score", "光学噪声", "optical_high_noise", False),
                ("speckle_cv", "SAR 相干斑系数", "sar_high_speckle", False),
            ):
                value, threshold = metrics.get(key), thresholds.get(threshold_key)
                if value is None or threshold is None:
                    continue
                triggered = value < threshold if low else value > threshold
                relation = "低于" if value < threshold else "高于" if value > threshold else "等于"
                self.log("INFO", "影像评估", f"{title}={value:.4f}；{relation}阈值 {threshold:.2f}；对应载荷预处理条件{'触发' if triggered else '未触发'}")
            if metrics.get("sharpness_score") is not None:
                self.log("INFO", "影像评估", f"清晰度={metrics['sharpness_score']}；相对指标，无统一合格阈值，不单独据此判定图像质量")
            for key, title in (("has_crs", "CRS"), ("has_valid_transform", "非单位仿射变换"), ("coordinates_valid", "经纬度范围有效性"), ("geo_metadata_reliable", "地理信息可靠性")):
                value = metrics.get(key)
                self.log("INFO", "影像评估", f"{title}={'未知' if value is None else str(value).lower()}；{'检查通过' if value is True else '检查未通过，不能直接认为坐标可靠' if value is False else '未取得该指标'}")
        for key, title in (("preprocess", "预处理"), ("geometry", "几何精矫正")):
            decision = context.metadata.get("stage_decisions", {}).get(key, {})
            if decision:
                self.log("INFO", title, f"策略={decision.get('decision')}；原因：{decision.get('reason', '未提供')}")

    def bind(self, context):
        self.describe_assessment(context)
        self.refresh(context)

    def _skip_reason(self, context, node_id, j):
        if context.metadata.get("decompose_error"):
            return None
        if node_id == "inf" and not any(t.stage == "detect" for t in context.subtasks):
            return None
        mode = context.parsed_requirement.get("detection_mode", "base_map")
        if mode == "slice":
            return "切片接口直接调用 ResNet50 分类，本轮不执行底图预处理、几何校正或 YOLO 检测"
        if node_id == "inf" and j == 1:
            return "底图接口执行 YOLO 检测，ResNet50 由切片接口独立调用"
        if node_id == "pre":
            payload = "OPTICAL" if j == 0 else "SAR"
            if payload not in context.parsed_requirement.get("payload_types", []):
                return f"本次需求未包含 {payload} 载荷"
        key = {"pre": "preprocess", "feat": "geometry"}.get(node_id)
        decision = context.metadata.get("stage_decisions", {}).get(key, {})
        return decision.get("reason", "当前载荷、目标类别或任务模式未选择该操作")
    
    def refresh(self, context):
        # 动态重规划添加的子任务也必须进入分组；fallback 保持原步骤归属。
        for task in context.subtasks:
            self.task_slots.setdefault(task.subtask_id, tool_slot(task))
        if any(t.tool_name == "elint_detection_service" for t in context.subtasks):
            self.step_labels[("inf", 0)] = "目标检测（YOLO / ELINT，按实际载荷）"
        for node_id in ("pre", "feat", "inf"):
            slots = (0,) if node_id == "feat" else (0, 1)
            for j in slots:
                members = [t for t in context.subtasks if self.task_slots[t.subtask_id] == (node_id, j)]
                if not members:
                    reason = self._skip_reason(context, node_id, j)
                    if reason is None:
                        self.begin(node_id, j)
                        self.step(node_id, j, "error", reason=context.metadata.get("decompose_error", "未生成推理任务"))
                    else:
                        self.skip(node_id, j, reason)
                    if node_id == "feat":
                        if reason is not None:
                            self.skip(node_id, 1, "本轮没有生成校正图，无校正结果需要核验")
                    continue
                statuses = [t.status for t in members]
                if any(s in {TaskStatus.FAILED, TaskStatus.BLOCKED, TaskStatus.SKIPPED} for s in statuses):
                    # 运行失败后跳过不等于策略无需执行，不能打成功对号。
                    self.step(node_id, j, "error", reason="子任务失败、阻塞或失败后跳过")
                elif any(s == TaskStatus.RUNNING for s in statuses):
                    self.begin(node_id, j)
                elif any(s == TaskStatus.PENDING for s in statuses):
                    if self.step_states.get((node_id, j)) == "success":
                        self.begin(node_id, j)  # 动态重试重新打开已经结束的步骤。
                else:
                    if self.step_states.get((node_id, j)) != "success":
                        self.begin(node_id, j)
                        self.complete(node_id, j)
                if node_id == "feat" and all(s == TaskStatus.SUCCESS for s in statuses):
                    quality_missing = False
                    # 服务返回后读取真实质量门控结果，不伪造 C++ 内部进度。
                    for task in members:
                        result = context.tool_results.get(task.subtask_id)
                        if result is None:
                            quality_missing = True
                            continue
                        if result.output.get("quality_accepted") is None:
                            quality_missing = True
                        if task.subtask_id in self.checked_geometry:
                            continue
                        self.begin("feat", 1)
                        output = result.output
                        reason = output.get("quality_reason", "服务未返回质量门控说明")
                        for item in output.get("all_corrected_results", []):
                            self.log("INFO", "几何精矫正", f"校正前清晰度={item.get('source_sharpness')}；校正后={item.get('corrected_sharpness')}；比值={item.get('sharpness_ratio')}；接受结果={item.get('quality_accepted')}")
                        accepted = output.get("quality_accepted")
                        self.log("WARNING" if accepted is not True else "SUCCESS", "几何精矫正", reason)
                        if accepted is None:
                            self.step("feat", 1, "error", reason=reason)
                        else:
                            self.complete("feat", 1, reason=reason)
                        self.checked_geometry.add(task.subtask_id)
                    if quality_missing:
                        self.step("feat", 1, "error", reason="服务未返回完整的质量门控结果")
            self.finish(node_id)

    def postprocess_callback(self):
        # PostprocessAgent 在 to_thread 中执行，所有 hub 操作回到主事件循环。
        loop = asyncio.get_running_loop()
        def callback(j, state, message):
            loop.call_soon_threadsafe(self._postprocess_event, j, state, message)
        return callback

    def _postprocess_event(self, j, state, message):
        module = "虚警剔除" if j == 0 else "后处理"
        if state == "log":
            self.log("INFO", module, message)
            return
        if state == "active":
            self.begin("post", j)
        elif state == "skipped":
            self.skip("post", j, message)
        else:
            self.complete("post", j, reason=message)
        self.log("SUCCESS" if state == "success" else "INFO", module, message)
        self.finish("post")

    def on_trace(self, context, event: str, payload: dict):
        task_id = payload.get("subtask_id", "")

        task = next(
            (
                item for item in context.subtasks
                if item.subtask_id == task_id
            ),
            None,
        )

        module = task.name if task else "调度器"

        if event in {
            "task_failed_attempt",
            "task_retry_scheduled",
            "task_fallback_scheduled",
            "task_skipped",
        }:
            level = "WARNING"
        elif event in {"task_failed", "task_blocked"}:
            level = "ERROR"
        elif event == "task_succeeded":
            level = "SUCCESS"
        else:
            level = "INFO"

        detail = (
            payload.get("message")
            or payload.get("reason")
            or payload.get("fallback_tool")
            or ""
        )

        self.log(
            level,
            module,
            f"{task_id} {event} {detail}".strip(),
        )
        if task and event == "task_started":
            if tool_node(task) == "feat":
                self.checked_geometry.discard(task.subtask_id)
                self.step("feat", 1, "pending")
            self.log("INFO", NODE_NAMES[tool_node(task)], f"调用 {task.tool_name}；原因：{task.reason}；载荷：{task.parameters.get('payload_type', task.parameters.get('payloadType', '按任务配置'))}")
            if task.tool_name == "optical_enhance_service":
                self.log("INFO", "预处理", "光学图像增强：中值滤波去噪 + 百分位对比度拉伸；选择原因见影像评估与任务策略")
            elif task.tool_name == "sar_denoise_service":
                self.log("INFO", "预处理", "SAR 预处理：按需 8 bit 量化 + Lee 滤波 + 对比度调整；当前实现不是高斯滤波")
        if task and event == "task_succeeded":
            result = context.tool_results.get(task.subtask_id)
            if result and task.stage == "detect":
                self.log("SUCCESS", "模型推理", f"{task.tool_name} 返回 {len(result.output.get('detections') or [])} 个目标")
        self.refresh(context)

    def close_unfinished(self, failed: bool):
        for node_id, state in list(self.node_states.items()):
            if state in {"running", "pending"}:
                for j in range(len(NODE_STEPS[node_id])):
                    if self.step_states.get((node_id, j)) == "active":
                        self.step(node_id, j, "error", reason="任务异常结束" if failed else "任务提前结束")
                self.node(node_id, "error" if failed else "stopped")

    def ended(self):
        if self.ended_sent:
            return
        self._publish({"type": "ended"})
        self.ended_sent = True
