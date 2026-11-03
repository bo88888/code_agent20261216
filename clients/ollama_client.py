import json
import os

import httpx


class OllamaClient:
    """兼容现有调用名称，内部使用 vLLM 的 OpenAI 兼容接口。"""

    def __init__(self, base_url=None, model=None, timeout=None):
        self.base_url = (
            base_url
            or os.getenv("VLLM_BASE_URL", "http://host.docker.internal:8000/v1")
        ).rstrip("/")

        self.model = model or os.getenv("VLLM_MODEL", "Qwen3-32B")
        self.timeout = float(
            timeout if timeout is not None
            else os.getenv("VLLM_TIMEOUT", "300")
        )

        api_key = os.getenv("VLLM_API_KEY", "")
        self.headers = (
            {"Authorization": f"Bearer {api_key}"} if api_key else {}
        )

    @staticmethod
    def _model_schema(schema_model):
        if hasattr(schema_model, "model_json_schema"):
            return schema_model.model_json_schema()
        return schema_model.schema()

    @staticmethod
    def _validate_model(schema_model, data):
        if hasattr(schema_model, "model_validate"):
            return schema_model.model_validate(data)
        return schema_model.parse_obj(data)

    @staticmethod
    def _check_response(response):
        if response.is_error:
            raise RuntimeError(
                f"vLLM HTTP {response.status_code}: "
                f"{response.text[:1000]}"
            )

    def _payload(self, messages, *, stream, think=False):
        return {
            "model": self.model,
            "messages": messages,
            "stream": stream,
            "temperature": 0,
            "max_tokens": int(os.getenv("VLLM_MAX_TOKENS", "4096")),
            "chat_template_kwargs": {
                "enable_thinking": bool(think),
            },
        }

    async def health_check(self):
        async with httpx.AsyncClient(
            timeout=10,
            headers=self.headers,
        ) as client:
            response = await client.get(f"{self.base_url}/models")
            self._check_response(response)

        models = response.json().get("data", [])
        names = [item["id"] for item in models]

        if self.model not in names:
            raise RuntimeError(
                f"配置模型 {self.model!r} 不在 vLLM 模型列表中：{names}"
            )

        # 保持 api_main.py 现有健康检查的读取结构。
        return {"models": [{"name": name} for name in names]}

    async def chat_json(
        self,
        messages,
        schema_model,
        *,
        think=None,
        debug=False,
    ):
        """取得完整 JSON，并通过原 Pydantic 模型校验。"""
        payload = self._payload(
            messages,
            stream=False,
            think=False if think is None else think,
        )

        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_model.__name__,
                "schema": self._model_schema(schema_model),
            },
        }

        if debug:
            print(
                f"[vLLM结构化调用] model={self.model} "
                f"schema={schema_model.__name__}",
                flush=True,
            )

        async with httpx.AsyncClient(
            timeout=self.timeout,
            headers=self.headers,
        ) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                json=payload,
            )
            self._check_response(response)

        result = response.json()
        if result.get("error"):
            raise RuntimeError(f"vLLM 返回错误：{result['error']}")

        choices = result.get("choices") or []
        if not choices:
            raise RuntimeError("vLLM 没有返回 choices")

        choice = choices[0]
        if choice.get("finish_reason") != "stop":
            raise RuntimeError(
                "vLLM 结构化输出未正常完成："
                f"{choice.get('finish_reason')}"
            )

        content = choice.get("message", {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("vLLM 未返回有效 JSON 内容")

        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"vLLM 返回的内容不是完整 JSON：{content[:500]}"
            ) from exc

        return self._validate_model(schema_model, data)

    async def stream_text(self, messages):
        """读取 vLLM SSE，向原有业务事件通道提供文字片段。"""
        payload = self._payload(messages, stream=True, think=False)
        finish_reason = None
        received_done = False

        async with httpx.AsyncClient(
            timeout=self.timeout,
            headers=self.headers,
        ) as client:
            async with client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                json=payload,
            ) as response:
                if response.is_error:
                    await response.aread()
                    self._check_response(response)

                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue

                    data = line[5:].strip()
                    if data == "[DONE]":
                        received_done = True
                        break

                    if not data:
                        continue

                    item = json.loads(data)
                    if item.get("error"):
                        raise RuntimeError(
                            f"vLLM 流式错误：{item['error']}"
                        )

                    for choice in item.get("choices", []):
                        if choice.get("index", 0) != 0:
                            continue

                        text = choice.get("delta", {}).get("content")
                        if text:
                            yield text

                        if choice.get("finish_reason") is not None:
                            finish_reason = choice["finish_reason"]

        if not received_done or finish_reason != "stop":
            raise RuntimeError(
                "vLLM 流式输出未正常完成："
                f"done={received_done}, finish_reason={finish_reason}"
            )