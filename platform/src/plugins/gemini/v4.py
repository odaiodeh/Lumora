"""Pure lumora.sdk Gemini ChatModel @resource_type using Ref[HttpAuth] + HttpClientPool."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from lumora.sdk import (
    ChatMessage,
    ChatModel,
    ChatResponse,
    ChatRole,
    HttpAuth,
    HttpClientPool,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    resource_type,
)


class GeminiChatConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[HttpAuth]
    model: str = Field(default="gemini-2.5-pro", min_length=1)
    base_url: str = Field(default="https://generativelanguage.googleapis.com/v1beta", min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0)


class _GeminiChatClient:
    def __init__(
        self,
        cfg: GeminiChatConfig,
        auth: HttpAuth,
        http_pool: HttpClientPool,
    ) -> None:
        self._cfg = cfg
        self._auth = auth
        self._http = http_pool

    async def complete(
        self,
        messages: tuple[ChatMessage, ...],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatResponse:
        url = f"{self._cfg.base_url.rstrip('/')}/models/{self._cfg.model}:generateContent"
        headers = dict(await self._auth.headers(method="POST", url=url))
        headers.setdefault("Content-Type", "application/json")

        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role is ChatRole.SYSTEM:
                system_parts.append({"text": msg.content})
            elif msg.role is ChatRole.TOOL:
                fn_name = msg.name or msg.tool_call_id
                if not fn_name:
                    raise ValueError(
                        "Gemini ChatRole.TOOL messages require a tool name or tool_call_id"
                    )
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": fn_name,
                                    "response": {"content": msg.content},
                                }
                            }
                        ],
                    }
                )
            elif msg.role is ChatRole.ASSISTANT:
                contents.append({"role": "model", "parts": [{"text": msg.content}]})
            else:
                contents.append({"role": "user", "parts": [{"text": msg.content}]})

        payload: dict[str, Any] = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}

        gen_cfg: dict[str, Any] = {}
        if temperature is not None:
            gen_cfg["temperature"] = temperature
        if max_tokens is not None:
            gen_cfg["maxOutputTokens"] = max_tokens
        if gen_cfg:
            payload["generationConfig"] = gen_cfg

        resp = await self._http.request(
            "POST",
            url,
            headers=headers,
            json_body=payload,
            timeout_seconds=self._cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Gemini request failed with HTTP {resp.status_code}")

        data = json.loads(resp.text())
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        usage = data.get("usageMetadata") or {}
        return ChatResponse(
            content=text,
            model=self._cfg.model,
            input_tokens=int(usage.get("promptTokenCount") or 0),
            output_tokens=int(usage.get("candidatesTokenCount") or 0),
            finish_reason=candidates[0].get("finishReason") if candidates else None,
        )


@resource_type(
    "gemini.chat@1",
    provides=ChatModel,
    config=GeminiChatConfig,
    host_ports=(HttpClientPool,),
    title="Google Gemini Chat Model",
)
class GeminiChatResource:
    """Google Gemini ChatModel resource."""

    @staticmethod
    async def build(
        cfg: GeminiChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ChatModel:
        return _GeminiChatClient(cfg, deps["auth"], http_pool)

    @staticmethod
    async def probe(
        cfg: GeminiChatConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        auth: HttpAuth = deps["auth"]
        url = f"{cfg.base_url.rstrip('/')}/models/{cfg.model}"
        headers = dict(await auth.headers(method="GET", url=url))
        resp = await http_pool.request(
            "GET", url, headers=headers, timeout_seconds=cfg.timeout_seconds
        )
        if resp.status_code >= 400:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"Gemini model probe returned HTTP {resp.status_code}",
            )
        return ProbeResult(
            status=ProbeStatus.OK,
            message="Gemini model verified",
            details={"model": cfg.model},
        )


V4_PLUGIN = Plugin(
    key="gemini",
    version="1.0.0",
    resources=(GeminiChatResource,),
)
