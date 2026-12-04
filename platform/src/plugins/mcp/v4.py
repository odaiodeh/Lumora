"""Pure lumora.sdk MCP ToolSource @resource_type with stateful Streamable HTTP session lifecycle."""

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from lumora.sdk import (
    Effects,
    HttpAuth,
    HttpClientPool,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    ToolCallResult,
    ToolDefinition,
    ToolSource,
    resource_type,
)

_CREDENTIAL_HEADER_MARKERS = (
    "auth",
    "key",
    "token",
    "secret",
    "cookie",
    "credential",
    "password",
    "session",
)
_MCP_PROTOCOL_VERSION = "2025-03-26"


class McpServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1)
    auth: Ref[HttpAuth] | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=15.0, gt=0)

    @model_validator(mode="after")
    def _reject_credential_extra_headers(self) -> McpServerConfig:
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


def _parse_rpc_body(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if not text:
        return {}
    if text.startswith("data:") or "\ndata:" in text:
        data_lines = [
            line[len("data:") :].strip() for line in text.splitlines() if line.startswith("data:")
        ]
        for candidate in reversed(data_lines):
            if candidate:
                parsed = json.loads(candidate)
                if isinstance(parsed, dict):
                    return parsed
        return {}
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else {}


class _McpToolSourceClient:
    """MCP Streamable HTTP ToolSource supporting stateful (Mcp-Session-Id) and stateless servers."""

    def __init__(
        self,
        cfg: McpServerConfig,
        auth: HttpAuth | None,
        http_pool: HttpClientPool,
    ) -> None:
        self._cfg = cfg
        self._auth = auth
        self._http = http_pool
        self._req_id = 0
        self._initialized = False
        self._closed = False
        self._session_id: str | None = None
        self._init_lock = asyncio.Lock()

    async def _build_headers(self, *, method: str = "POST") -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._auth is not None:
            headers.update(await self._auth.headers(method=method, url=self._cfg.url))
        headers.update(self._cfg.extra_headers)
        headers.setdefault("Accept", "application/json, text/event-stream")
        if method == "POST":
            headers.setdefault("Content-Type", "application/json")
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _ensure_initialized(self) -> None:
        if self._closed:
            raise RuntimeError("MCP client has been closed")
        if self._initialized:
            return
        async with self._init_lock:
            if self._closed:
                raise RuntimeError("MCP client has been closed")
            if self._initialized:
                return
            self._req_id += 1
            init_body: dict[str, JsonValue] = {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": _MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "lumora", "version": "4.0"},
                },
            }
            resp = await self._http.request(
                "POST",
                self._cfg.url,
                headers=await self._build_headers(method="POST"),
                json_body=init_body,
                timeout_seconds=self._cfg.timeout_seconds,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"MCP initialize failed with HTTP {resp.status_code}")

            session_id = resp.headers.get("mcp-session-id")
            if session_id:
                self._session_id = session_id

            payload = _parse_rpc_body(resp.text())
            if "error" in payload and payload["error"] is not None:
                err = payload["error"]
                code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
                raise RuntimeError(f"MCP initialize returned error (code={code})")

            notif_body: dict[str, JsonValue] = {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
            }
            notif_resp = await self._http.request(
                "POST",
                self._cfg.url,
                headers=await self._build_headers(method="POST"),
                json_body=notif_body,
                timeout_seconds=self._cfg.timeout_seconds,
            )
            if notif_resp.status_code >= 400:
                raise RuntimeError(
                    f"MCP notifications/initialized failed with HTTP {notif_resp.status_code}"
                )
            self._initialized = True

    async def _rpc(self, method: str, params: dict[str, JsonValue] | None = None) -> dict[str, Any]:
        await self._ensure_initialized()
        self._req_id += 1
        body: dict[str, JsonValue] = {
            "jsonrpc": "2.0",
            "id": self._req_id,
            "method": method,
            "params": params or {},
        }
        resp = await self._http.request(
            "POST",
            self._cfg.url,
            headers=await self._build_headers(method="POST"),
            json_body=body,
            timeout_seconds=self._cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"MCP server returned HTTP {resp.status_code}")

        payload = _parse_rpc_body(resp.text())
        if "error" in payload and payload["error"] is not None:
            err = payload["error"]
            code = err.get("code", "unknown") if isinstance(err, dict) else "unknown"
            raise RuntimeError(f"MCP tool execution failed (code={code})")
        result = payload.get("result")
        return result if isinstance(result, dict) else {}

    async def aclose(self) -> None:
        async with self._init_lock:
            self._closed = True
            session_id = self._session_id
            self._session_id = None
            self._initialized = False
            if not session_id:
                return
            try:
                headers = await self._build_headers(method="DELETE")
                headers["Mcp-Session-Id"] = session_id
                await self._http.request(
                    "DELETE",
                    self._cfg.url,
                    headers=headers,
                    timeout_seconds=min(self._cfg.timeout_seconds, 5.0),
                )
            except Exception:
                # Best-effort stateful session teardown; never hide primary errors.
                return

    async def list_tools(self) -> tuple[ToolDefinition, ...]:
        result = await self._rpc("tools/list")
        tools: list[ToolDefinition] = []
        for entry in result.get("tools") or ():
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            raw_schema = entry.get("inputSchema")
            schema: dict[str, JsonValue] = (
                dict(raw_schema) if isinstance(raw_schema, dict) else {"type": "object"}
            )
            tools.append(
                ToolDefinition(
                    name=str(entry["name"]),
                    description=str(entry.get("description") or ""),
                    input_schema=schema,
                    effects=Effects.UNSAFE,
                )
            )
        return tuple(tools)

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> ToolCallResult:
        result = await self._rpc(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
        )
        if bool(result.get("isError")):
            # Do not leak private upstream error payloads verbatim.
            return ToolCallResult(
                output=None,
                is_error=True,
                error_message=f"MCP tool {name!r} execution failed",
            )
        content = result.get("content")
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
            text = content[0].get("text")
            if isinstance(text, str):
                try:
                    return ToolCallResult(output=json.loads(text))
                except json.JSONDecodeError:
                    return ToolCallResult(output=text)
        return ToolCallResult(output=content if content is not None else result)


@resource_type(
    "mcp.server@1",
    provides=ToolSource,
    config=McpServerConfig,
    host_ports=(HttpClientPool,),
    title="MCP Server Tool Source",
)
class McpServerResource:
    """Unified MCP ToolSource resource (replaces legacy McpProxyTool)."""

    @staticmethod
    async def build(
        cfg: McpServerConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ToolSource:
        return _McpToolSourceClient(cfg, deps.get("auth"), http_pool)

    @staticmethod
    async def probe(
        cfg: McpServerConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        client = _McpToolSourceClient(cfg, deps.get("auth"), http_pool)
        try:
            tools = await client.list_tools()
        finally:
            await client.aclose()
        return ProbeResult(
            status=ProbeStatus.OK,
            message=f"MCP server reachable ({len(tools)} tool(s) discovered)",
            details={"tool_count": len(tools), "tool_names": [t.name for t in tools]},
        )


V4_PLUGIN = Plugin(
    key="mcp",
    version="1.0.0",
    resources=(McpServerResource,),
)
