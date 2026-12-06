"""Pure lumora.sdk Web HTTP & fetch operations with origin-pinned auth & HttpClientPool."""

import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from lumora.sdk import (
    Contract,
    Effects,
    HttpAuth,
    HttpClientPool,
    Mediation,
    OperationContext,
    Plugin,
    Ref,
    contract,
    operation_type,
)


class HttpMethod(StrEnum):
    GET = "GET"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"


class WebFetchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1)
    params: dict[str, str] = Field(default_factory=dict)


class WebFetchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status_code: int
    headers: dict[str, str] = Field(default_factory=dict)
    body_text: str = ""
    json_body: JsonValue = None


@contract("web.fetch_result@1", family="web", title="Web Fetch")
class WebFetchContract(Contract[WebFetchInput, WebFetchOutput]):
    """Read-only HTTP GET fetch contract."""


class WebRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: HttpMethod = HttpMethod.POST
    url: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)
    json_body: JsonValue = None


@contract("web.request_result@1", family="web", title="Web Request")
class WebRequestContract(Contract[WebRequestInput, WebFetchOutput]):
    """Arbitrary HTTP request contract (may mutate external state)."""


def _origin_key(url: str) -> tuple[str, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"URL must be an absolute http(s) URL, got {url!r}")
    return parsed.scheme.lower(), parsed.netloc.lower()


class WebOperationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[HttpAuth] | None = None
    allowed_origins: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=20.0, gt=0, le=120.0)

    @model_validator(mode="after")
    def _validate_auth_origin_pinning(self) -> WebOperationConfig:
        for origin in self.allowed_origins:
            _origin_key(origin)
        if self.auth is not None and not self.allowed_origins:
            raise ValueError(
                "WebOperationConfig requires explicit allowed_origins whenever auth is configured"
            )
        return self


_FORBIDDEN_CALLER_HEADERS = frozenset({"host", "authorization", "proxy-authorization", "cookie"})


def _validate_request_headers(headers: Mapping[str, str], *, has_auth: bool) -> dict[str, str]:
    clean: dict[str, str] = {}
    for name, value in headers.items():
        lowered = name.strip().lower()
        if not lowered or "\r" in name or "\n" in name or "\r" in value or "\n" in value:
            raise ValueError(f"Invalid HTTP header {name!r}")
        if lowered == "host":
            raise PermissionError("Caller-supplied Host header is forbidden")
        if has_auth and lowered in _FORBIDDEN_CALLER_HEADERS:
            raise PermissionError(f"Caller-supplied {name!r} header cannot be combined with auth")
        clean[name] = value
    return clean


def _enforce_origin_for_auth(url: str, cfg: WebOperationConfig) -> None:
    req_origin = _origin_key(url)
    if cfg.allowed_origins:
        allowed = {_origin_key(origin) for origin in cfg.allowed_origins}
        if req_origin not in allowed:
            raise PermissionError(
                f"Target origin {req_origin[0]}://{req_origin[1]} is not in allowed_origins"
            )


def _decode_response(
    status_code: int, headers: Mapping[str, str], body_text: str
) -> WebFetchOutput:
    parsed: JsonValue = None
    try:
        parsed = json.loads(body_text) if body_text.strip() else None
    except json.JSONDecodeError:
        parsed = None
    return WebFetchOutput(
        status_code=status_code,
        headers=dict(headers),
        body_text=body_text,
        json_body=parsed,
    )


@operation_type(
    "web.fetch@1",
    implements=WebFetchContract,
    config=WebOperationConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(HttpClientPool,),
    tags=("web", "http", "read"),
    title="Web Fetch (GET)",
)
class WebFetchOperation:
    """Read-only HTTP GET operation (Effects.PURE, Mediation.FULL)."""

    @staticmethod
    async def execute(
        input_data: WebFetchInput,
        cfg: WebOperationConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> WebFetchOutput:
        ctx.cancel.check_cancelled()
        _enforce_origin_for_auth(input_data.url, cfg)
        headers: dict[str, str] = {}
        auth: HttpAuth | None = deps.get("auth")
        if auth is not None:
            headers.update(await auth.headers(method="GET", url=input_data.url))
        resp = await http_pool.request(
            "GET",
            input_data.url,
            headers=headers,
            params=input_data.params or None,
            timeout_seconds=cfg.timeout_seconds,
        )
        return _decode_response(resp.status_code, resp.headers, resp.text())


@operation_type(
    "web.request@1",
    implements=WebRequestContract,
    config=WebOperationConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.FULL,
    host_ports=(HttpClientPool,),
    tags=("web", "http"),
    title="Web HTTP Request",
)
class WebRequestOperation:
    """General HTTP request operation (fail-closed Effects.UNSAFE)."""

    @staticmethod
    async def execute(
        input_data: WebRequestInput,
        cfg: WebOperationConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> WebFetchOutput:
        ctx.cancel.check_cancelled()
        _enforce_origin_for_auth(input_data.url, cfg)
        auth: HttpAuth | None = deps.get("auth")
        headers = _validate_request_headers(input_data.headers, has_auth=auth is not None)
        if auth is not None:
            headers.update(await auth.headers(method=input_data.method.value, url=input_data.url))
        resp = await http_pool.request(
            input_data.method.value,
            input_data.url,
            headers=headers,
            params=input_data.params or None,
            json_body=input_data.json_body,
            timeout_seconds=cfg.timeout_seconds,
        )
        return _decode_response(resp.status_code, resp.headers, resp.text())


PLUGIN = Plugin(
    key="web",
    version="1.0.0",
    contracts=(WebFetchContract, WebRequestContract),
    operations=(WebFetchOperation, WebRequestOperation),
)
