"""Pure lumora.sdk OpenAI ChatModel @resource_type using Ref[BearerAuth] + HttpClientPool."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from lumora.sdk import (
    BearerAuth,
    ChatMessage,
    ChatModel,
    ChatResponse,
    ChatToolCall,
    HttpClientPool,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    ToolDefinition,
    resource_type,
)


def _serialize_openai_message(msg: ChatMessage) -> dict[str, Any]:
    out: dict[str, Any] = {"role": msg.role.value, "content": msg.content}
    if msg.name is not None:
        out["name"] = msg.name
    if msg.tool_call_id is not None:
        out["tool_call_id"] = msg.tool_call_id
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments, sort_keys=True),
                },
            }
            for tc in msg.tool_calls
        ]
    return out


class OpenAIChatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[BearerAuth]
    model: str = Field(default="gpt-5", min_length=1)
    base_url: str = Field(default="https://api.openai.com/v1", min_length=1)
    organization: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)


class _OpenAIChatClient:
    def __init__(
        self,
        cfg: OpenAIChatConfig,
        auth: BearerAuth,
        http_pool: HttpClientPool,
    ) -> None:
        self._cfg = cfg
        self._auth = auth
        self._http = http_pool

    async def complete(
        self,
        messages: tuple[ChatMessage, ...],
        *,
        tools: tuple[ToolDefinition, ...] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatResponse:
        url = f"{self._cfg.base_url.rstrip('/')}/chat/completions"
        headers = dict(await self._auth.headers(method="POST", url=url))
        headers.setdefault("Content-Type", "application/json")
        if self._cfg.organization:
            headers["OpenAI-Organization"] = self._cfg.organization

        payload: dict[str, Any] = {
            "model": self._cfg.model,
            "messages": [_serialize_openai_message(m) for m in messages],
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": dict(t.input_schema) or {"type": "object"},
                    },
                }
                for t in tools
            ]
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        resp = await self._http.request(
            "POST",
            url,
            headers=headers,
            json_body=payload,
            timeout_seconds=self._cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"OpenAI request failed with HTTP {resp.status_code}")

        data = json.loads(resp.text())
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        tool_calls: list[ChatToolCall] = []
        for tc in msg.get("tool_calls") or ():
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments", "{}")
            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            tool_calls.append(
                ChatToolCall(
                    id=str(tc.get("id", "")),
                    name=str(fn.get("name", "")),
                    arguments=parsed_args,
                )
            )
        usage = data.get("usage") or {}
        return ChatResponse(
            content=str(msg.get("content") or ""),
            tool_calls=tuple(tool_calls),
            model=str(data.get("model") or self._cfg.model),
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            finish_reason=choice.get("finish_reason"),
        )


@resource_type(
    "openai.chat@1",
    provides=ChatModel,
    config=OpenAIChatConfig,
    host_ports=(HttpClientPool,),
    title="OpenAI Chat Model",
)
class OpenAIChatResource:
    """OpenAI ChatModel resource using injected BearerAuth and worker HttpClientPool."""

    @staticmethod
    async def build(
        cfg: OpenAIChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ChatModel:
        return _OpenAIChatClient(cfg, deps["auth"], http_pool)

    @staticmethod
    async def probe(
        cfg: OpenAIChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        auth: BearerAuth = deps["auth"]
        url = f"{cfg.base_url.rstrip('/')}/models"
        headers = dict(await auth.headers(method="GET", url=url))
        if cfg.organization:
            headers["OpenAI-Organization"] = cfg.organization
        resp = await http_pool.request(
            "GET", url, headers=headers, timeout_seconds=cfg.timeout_seconds
        )
        if resp.status_code >= 400:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"OpenAI models endpoint returned HTTP {resp.status_code}",
            )
        data = json.loads(resp.text())
        model_ids = [str(m.get("id")) for m in (data.get("data") or ()) if isinstance(m, dict)]
        return ProbeResult(
            status=ProbeStatus.OK,
            message="OpenAI connection verified",
            details={"model": cfg.model, "model_count": len(model_ids)},
        )


PLUGIN = Plugin(
    key="openai",
    version="1.0.0",
    resources=(OpenAIChatResource,),
)
