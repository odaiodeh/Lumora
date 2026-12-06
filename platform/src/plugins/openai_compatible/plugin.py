"""Pure lumora.sdk OpenAI-Compatible ChatModel @resource_type (K-02, K-03)."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lumora.sdk import (
    ChatMessage,
    ChatModel,
    ChatResponse,
    ChatToolCall,
    HttpAuth,
    HttpClientPool,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    ToolDefinition,
    resource_type,
)

_CREDENTIAL_HEADER_MARKERS = ("auth", "key", "token", "secret", "cookie", "credential", "password")


def _serialize_message(msg: ChatMessage) -> dict[str, Any]:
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


class OpenAICompatibleChatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    auth: Ref[HttpAuth] | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _reject_credential_extra_headers(self) -> OpenAICompatibleChatConfig:
        for name, value in self.extra_headers.items():
            lowered = name.strip().lower()
            if not lowered or "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                raise ValueError("extra_headers must contain valid single-line HTTP headers")
            if any(marker in lowered for marker in _CREDENTIAL_HEADER_MARKERS):
                raise ValueError(
                    f"Credential header {name!r} cannot be placed in extra_headers; "
                    "use auth: Ref[HttpAuth] instead"
                )
        return self


class _OpenAICompatibleChatClient:
    def __init__(
        self,
        cfg: OpenAICompatibleChatConfig,
        auth: HttpAuth | None,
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
        headers: dict[str, str] = {}
        if self._auth is not None:
            headers.update(await self._auth.headers(method="POST", url=url))
        headers.update(self._cfg.extra_headers)
        headers.setdefault("Content-Type", "application/json")

        payload: dict[str, Any] = {
            "model": self._cfg.model,
            "messages": [_serialize_message(m) for m in messages],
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
            raise RuntimeError(f"OpenAI-compatible endpoint failed with HTTP {resp.status_code}")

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
    "openai_compatible.chat@1",
    provides=ChatModel,
    config=OpenAICompatibleChatConfig,
    host_ports=(HttpClientPool,),
    title="OpenAI-Compatible Chat Model",
)
class OpenAICompatibleChatResource:
    """OpenAI-compatible endpoint providing ChatModel."""

    @staticmethod
    async def build(
        cfg: OpenAICompatibleChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ChatModel:
        return _OpenAICompatibleChatClient(cfg, deps.get("auth"), http_pool)

    @staticmethod
    async def probe(
        cfg: OpenAICompatibleChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        url = f"{cfg.base_url.rstrip('/')}/models"
        headers: dict[str, str] = {}
        auth: HttpAuth | None = deps.get("auth")
        if auth is not None:
            headers.update(await auth.headers(method="GET", url=url))
        headers.update(cfg.extra_headers)
        resp = await http_pool.request(
            "GET", url, headers=headers, timeout_seconds=cfg.timeout_seconds
        )
        if resp.status_code >= 400:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Endpoint returned HTTP {resp.status_code}",
            )
        return ProbeResult(
            status=ProbeStatus.OK,
            message="OpenAI-compatible endpoint verified",
            details={"model": cfg.model, "base_url": cfg.base_url},
        )


PLUGIN = Plugin(
    key="openai_compatible",
    version="1.0.0",
    resources=(OpenAICompatibleChatResource,),
)
