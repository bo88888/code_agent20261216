import argparse
import asyncio
import json
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx
import websockets


LOG_LEVELS = {
    "INFO", "DEBUG", "SUCCESS", "WARNING", "ERROR"
}
NODE_STATES = {
    "pending", "running", "success", "error", "stopped"
}
STEP_STATES = {
    "pending", "active", "success", "error"
}


def validate_message(message):
    """返回字段错误列表；不限制前端节点 ID 的具体取值。"""
    errors = []

    if not isinstance(message, dict):
        return ["消息必须是 JSON 对象"]

    message_type = message.get("type")

    if message_type == "log":
        if message.get("level") not in LOG_LEVELS:
            errors.append("log.level 非法")

        for field in ("module", "msg"):
            if not isinstance(message.get(field), str):
                errors.append(f"log.{field} 必须是字符串")

        if "imageID" not in message:
            errors.append("log 缺少 imageID")

    elif message_type == "node":
        if not isinstance(message.get("id"), str):
            errors.append("node.id 必须是字符串")

        if message.get("state") not in NODE_STATES:
            errors.append("node.state 非法")

        if "imageID" not in message:
            errors.append("node 缺少 imageID")

    elif message_type == "step":
        if not isinstance(message.get("id"), str):
            errors.append("step.id 必须是字符串")

        index = message.get("j")
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or index < 0
        ):
            errors.append("step.j 必须是非负整数")

        if message.get("state") not in STEP_STATES:
            errors.append("step.state 非法")

        if "imageID" not in message:
            errors.append("step 缺少 imageID")

    elif message_type == "resource":
        for field in ("cpu", "gpu", "gpuMemory", "memory"):
            if field not in message:
                errors.append(f"resource 缺少 {field}")
                continue

            value = message[field]

            # null 表示采集不可用，允许通过格式检查。
            if value is None:
                continue

            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 <= value <= 100
            ):
                errors.append(
                    f"resource.{field} 必须是 0～100 的数值或 null"
                )

    elif message_type == "ended":
        pass

    else:
        errors.append(f"未知消息类型：{message_type}")

    return errors


async def run_test(args):
    task_id = (
        args.task_id
        or f"WS_TEST_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}"
    )

    http_base = args.base.rstrip("/")

    if http_base.startswith("https://"):
        ws_base = "wss://" + http_base[len("https://"):]
    elif http_base.startswith("http://"):
        ws_base = "ws://" + http_base[len("http://"):]
    else:
        raise ValueError("--base 必须以 http:// 或 https:// 开头")

    ws_url = f"{ws_base}/ws/task/{task_id}"
    submit_url = f"{http_base}/api/v1/task/submit"

    # 使用你已有的合法请求 JSON，避免遗漏新增加的业务字段。
    payload = json.loads(
        Path(args.request).read_text(encoding="utf-8")
    )
    payload["task_id"] = task_id

    message_path = Path(f"ws_messages_{task_id}.jsonl")
    response_path = Path(f"http_result_{task_id}.json")

    counts = Counter()
    schema_errors = []
    node_states = {}
    resource_times = []
    latest_resource = None
    ended_at = None
    receive_error = None

    ended_event = asyncio.Event()
    resource_event = asyncio.Event()

    print(f"任务 ID：{task_id}")
    print(f"WebSocket：{ws_url}")
    print(f"HTTP：{submit_url}")
    print(f"消息文件：{message_path}")

    with message_path.open("w", encoding="utf-8") as log_file:
        # 必须先完成连接，再提交 HTTP。
        async with websockets.connect(
            ws_url,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
        ) as websocket:
            print("\n[连接成功] 开始接收消息")

            async def receive_messages():
                nonlocal latest_resource
                nonlocal ended_at
                nonlocal receive_error

                try:
                    async for raw in websocket:
                        received_at = time.time()

                        try:
                            message = json.loads(raw)
                        except Exception as exc:
                            schema_errors.append(
                                f"消息不是合法 JSON：{exc}"
                            )
                            print("[格式错误]", raw)
                            log_file.write(
                                json.dumps(
                                    {
                                        "received_at": received_at,
                                        "raw": raw,
                                    },
                                    ensure_ascii=False,
                                ) + "\n"
                            )
                            log_file.flush()
                            continue

                        errors = validate_message(message)
                        schema_errors.extend(errors)

                        log_file.write(
                            json.dumps(
                                {
                                    "received_at": received_at,
                                    "message": message,
                                },
                                ensure_ascii=False,
                            ) + "\n"
                        )
                        log_file.flush()

                        if not isinstance(message, dict):
                            print("[格式错误]", message)
                            continue

                        message_type = message.get("type")
                        counts[message_type] += 1

                        clock = time.strftime(
                            "%H:%M:%S",
                            time.localtime(received_at),
                        )

                        if message_type == "resource":
                            latest_resource = message
                            resource_times.append(received_at)
                            resource_event.set()

                            print(
                                f"[{clock}] RESOURCE "
                                f"CPU={message.get('cpu')}% "
                                f"GPU={message.get('gpu')}% "
                                f"显存={message.get('gpuMemory')}% "
                                f"内存={message.get('memory')}%"
                            )

                            if message.get("errors"):
                                print(
                                    "  采集提示：",
                                    message["errors"],
                                )

                        else:
                            print(
                                f"[{clock}]",
                                json.dumps(
                                    message,
                                    ensure_ascii=False,
                                ),
                            )

                        if message_type == "node":
                            node_states[message.get("id")] = (
                                message.get("state")
                            )

                        if message_type == "ended":
                            if ended_at is None:
                                ended_at = received_at

                            ended_event.set()

                except asyncio.CancelledError:
                    raise

                except Exception as exc:
                    receive_error = str(exc)

                finally:
                    if not ended_event.is_set():
                        print(
                            "[连接结束] 尚未收到 ended"
                        )

            receiver = asyncio.create_task(receive_messages())

            response = None
            response_body = None
            http_error = None

            try:
                # 在提交任务前先观察资源推送。
                try:
                    await asyncio.wait_for(
                        resource_event.wait(),
                        timeout=8,
                    )
                    print("\n[检查] 提交任务前已收到资源消息")
                except asyncio.TimeoutError:
                    print(
                        "\n[提示] 8 秒内未收到资源消息，"
                        "继续测试任务流程"
                    )

                print("\n[提交任务]")

                try:
                    async with httpx.AsyncClient(
                        timeout=args.timeout,
                    ) as client:
                        response = await client.post(
                            submit_url,
                            json=payload,
                        )

                    try:
                        response_body = response.json()
                    except ValueError:
                        response_body = {
                            "raw": response.text
                        }

                    response_path.write_text(
                        json.dumps(
                            {
                                "http_status": response.status_code,
                                "body": response_body,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                        encoding="utf-8",
                    )

                    print(
                        "\n[HTTP 返回]",
                        response.status_code,
                    )

                    if isinstance(response_body, dict):
                        print(
                            "业务 code：",
                            response_body.get("code"),
                        )
                        print(
                            "业务 msg：",
                            response_body.get("msg"),
                        )

                except Exception as exc:
                    http_error = str(exc)
                    print("\n[HTTP 异常]", http_error)

                # HTTP 与 WS 是独立通道，ended 可能先于 HTTP 返回。
                try:
                    await asyncio.wait_for(
                        ended_event.wait(),
                        timeout=15,
                    )
                except asyncio.TimeoutError:
                    print(
                        "\n[失败] HTTP 完成后仍未收到 ended"
                    )

                if ended_event.is_set():
                    print(
                        "\n[继续观察 5 秒] "
                        "验证 ended 后资源仍持续推送"
                    )
                    await asyncio.sleep(5)

            finally:
                receiver.cancel()
                await asyncio.gather(
                    receiver,
                    return_exceptions=True,
                )

    # ---------------- 检查结果 ----------------
    print("\n========== 自测结果 ==========")

    for message_type in (
        "log", "node", "step", "resource", "ended"
    ):
        print(
            f"{message_type}: "
            f"{counts[message_type]} 条"
        )

    print("\n最终节点状态：")
    for node_id, state in node_states.items():
        print(f"  {node_id}: {state}")

    required_task_types = ("log", "node", "step", "ended")
    missing = [
        item for item in required_task_types
        if counts[item] == 0
    ]

    if missing:
        print("\n[失败] 缺少任务消息：", missing)

    if counts["ended"] != 1:
        print(
            "[失败] 本轮观察到的 ended 数量应为 1，"
            f"实际为 {counts['ended']}"
        )

    if schema_errors:
        print("\n[失败] 消息字段错误：")
        for error in schema_errors[:20]:
            print(" ", error)
    else:
        print("\n[通过] 已收到消息的字段格式合法")

    if len(resource_times) >= 2:
        intervals = [
            later - earlier
            for earlier, later in zip(
                resource_times,
                resource_times[1:],
            )
        ]
        average = sum(intervals) / len(intervals)

        print(
            f"[通过] 资源持续更新，"
            f"平均接收间隔 {average:.2f} 秒"
        )
    else:
        print("[失败] 未观察到连续资源更新")

    after_ended = [
        moment
        for moment in resource_times
        if ended_at is not None and moment > ended_at
    ]

    if after_ended:
        print(
            "[通过] ended 后仍收到资源消息："
            f"{len(after_ended)} 条"
        )
    elif ended_at is not None:
        print("[提示] ended 后未观察到资源更新")

    if latest_resource:
        unavailable = [
            field
            for field in ("cpu", "gpu", "gpuMemory", "memory")
            if latest_resource.get(field) is None
        ]

        if unavailable:
            print(
                "[提示] 以下资源指标不可用：",
                unavailable,
            )

    if receive_error:
        print("[WebSocket 异常]", receive_error)

    if http_error:
        print("[HTTP 异常]", http_error)

    if response is not None:
        if response.status_code >= 400:
            print(
                "[任务未通过] HTTP 返回错误，"
                "查看保存的 HTTP 结果"
            )
        elif isinstance(response_body, dict):
            code = response_body.get("code")
            if code == 202:
                print(
                    "[需求澄清] 当前没有执行完整检测，"
                    "请查看 questions 后使用明确需求重新测试"
                )
            elif code == 200:
                print(
                    "[HTTP 结果] 业务 code=200；"
                    "还需结合节点状态和报告确认算法执行结果"
                )
            else:
                print(
                    "[HTTP 结果] 业务 code：",
                    code,
                )

    print(f"\n完整消息：{message_path.resolve()}")
    if response_path.exists():
        print(f"HTTP 结果：{response_path.resolve()}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base",
        default="http://127.0.0.1:9000",
        help="调度服务 HTTP 地址",
    )
    parser.add_argument(
        "--request",
        required=True,
        help="合法任务请求 JSON 文件路径",
    )
    parser.add_argument(
        "--task-id",
        default="",
        help="默认自动生成，建议每次测试使用新 ID",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800,
        help="HTTP 总等待超时，单位秒",
    )

    asyncio.run(run_test(parser.parse_args()))


if __name__ == "__main__":
    main()