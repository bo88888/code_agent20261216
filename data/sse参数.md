
# SSE 外层参数
| 参数 | 含义 | 示例 |
| `id` | 当前这条事件的编号。你的项目采用 `任务ID:事件序号` 的形式。 | `ARM_CHANGE_TEST_120:3` |
| `event` | 事件类型，告诉前端应该如何处理这条消息。 | `requirement.ready` |
| `data` | 事件的实际内容。你的项目中通常是 JSON 字符串。 | `{"task_id":"...","seq":3}` |
一条事件结束后，会有一个空行，然后发送下一条事件。

# data` 中各事件共有的参数
{
  "task_id": "ARM_CHANGE_TEST_120",
  "session_id": "SESSION_ARM_CHANGE_120",
  "message_id": "MESSAGE_ARM_CHANGE_120",
  "userID": 1,
  "imageID": [101, 102],
  "prompt_tpye": 1,
  "parent_task_id": null,
  "seq": 3,
  "type": "requirement.ready"
}

| 参数 | 含义 |
|---|---|
| `task_id` | 当前任务的唯一编号。提交任务和查询 SSE 时，要使用同一个任务 ID。 |
| `session_id` | 会话编号。用于把同一轮或连续多轮问答关联起来。 |
| `message_id` | 当前这条用户消息的编号。一个会话可以包含多条消息。 |
| `userID` | 用户编号，例如 `1`。 |
| `imageID` | 影像编号列表。例如 `[101, 102]` 表示本次任务关联两张影像。 |
| `prompt_tpye` | 你当前接口中使用的提示或消息类型字段。字段名实际就是 `tpye`，使用时应保持一致。其各数值的具体业务含义需要以当前代码定义为准。 |
| `parent_task_id` | 父任务编号。新任务可能为 `null`；针对历史结果继续提问时，可关联之前的任务。 |
| `seq` | 当前任务内的事件顺序号，例如第 1、2、3 条。 |
| `type` | JSON 内部记录的事件类型，通常与外层 `event` 相同。 |

# event 参数

|---|---|
| `task.accepted` | 任务已接收 |
| `log` | 运行日志 |
| `requirement.ready` | 用户需求解析完成 |
| `llm.delta` | 大模型输出的文字片段 |
| `node` | 工作流节点状态更新 |
| `step` | 节点内具体步骤的状态更新 |
| `plan.ready` | 执行计划已生成 |
| `overlap.ready` | 两张影像的共同区域已生成 |
| `image.result` | 单张影像检测完成 |
| `change.result` | 两张影像的变化比较结果 |
| `result` | 任务的完整结果 |
| `ended` | 任务结束 |

例如 event: log 表示后面的 data 是日志；`event: result` 表示后面的 data 是任务结果。`llm.delta` 用于展示流式文字


