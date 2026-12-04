"""Pure lumora.sdk OpenShift ToolSource @resource_type using Ref[BearerAuth] + HttpClientPool."""

import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from lumora.sdk import (
    BearerAuth,
    Effects,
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

_DNS_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def _is_valid_dns_subdomain(name: str) -> bool:
    if not name or len(name) > 253:
        return False
    labels = name.split(".")
    return all(_DNS_LABEL_RE.fullmatch(label) is not None for label in labels)


_ALLOWED_RESOURCES = frozenset(
    {
        "pods",
        "services",
        "configmaps",
        "events",
        "endpoints",
        "persistentvolumeclaims",
        "serviceaccounts",
    }
)
type OpenShiftVerb = Literal["get", "logs"]


class OpenShiftToolSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_url: str = Field(min_length=1)
    namespace: str = Field(min_length=1)
    auth: Ref[BearerAuth] | None = None
    allowed_verbs: tuple[OpenShiftVerb, ...] = ("get", "logs")
    timeout_seconds: float = Field(default=15.0, gt=0)

    @model_validator(mode="after")
    def _validate_namespace_and_verbs(self) -> OpenShiftToolSourceConfig:
        if not _DNS_LABEL_RE.fullmatch(self.namespace):
            raise ValueError("Invalid OpenShift namespace; must be an RFC-1123 DNS label")
        if not self.allowed_verbs:
            raise ValueError("allowed_verbs must contain at least one verb")
        return self


class _OpenShiftToolSourceClient:
    def __init__(
        self,
        cfg: OpenShiftToolSourceConfig,
        auth: BearerAuth | None,
        http_pool: HttpClientPool,
    ) -> None:
        self._cfg = cfg
        self._auth = auth
        self._http = http_pool

    async def list_tools(self) -> tuple[ToolDefinition, ...]:
        verbs: list[JsonValue] = list(self._cfg.allowed_verbs)
        kinds: list[JsonValue] = [k for k in sorted(_ALLOWED_RESOURCES)]
        return (
            ToolDefinition(
                name="oc_exec",
                description=f"Query OpenShift namespace {self._cfg.namespace!r}",
                input_schema={
                    "type": "object",
                    "properties": {
                        "verb": {"type": "string", "enum": verbs},
                        "resource": {"type": "string", "enum": kinds},
                        "name": {"type": "string", "minLength": 1},
                        "tail_lines": {"type": "integer", "minimum": 1, "maximum": 10000},
                    },
                    "required": ["verb", "resource"],
                },
                effects=Effects.UNSAFE,
            ),
        )

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> ToolCallResult:
        if name != "oc_exec":
            return ToolCallResult(is_error=True, error_message=f"Unknown tool {name!r}")
        verb = arguments.get("verb")
        resource = arguments.get("resource")
        obj_name = arguments.get("name")
        tail_lines = arguments.get("tail_lines")

        if not isinstance(verb, str) or verb not in self._cfg.allowed_verbs:
            return ToolCallResult(
                is_error=True,
                error_message=f"Verb {verb!r} is not permitted by allowed_verbs",
            )
        if not isinstance(resource, str) or resource not in _ALLOWED_RESOURCES:
            return ToolCallResult(
                is_error=True,
                error_message=f"Resource kind {resource!r} is not allowed",
            )
        if obj_name is not None:
            if not isinstance(obj_name, str) or not _is_valid_dns_subdomain(obj_name):
                return ToolCallResult(
                    is_error=True,
                    error_message="Resource name must be a valid RFC-1123 Kubernetes object name",
                )

        base = f"{self._cfg.api_url.rstrip('/')}/api/v1/namespaces/{self._cfg.namespace}"
        params: dict[str, str] | None = None
        if verb == "logs":
            if resource != "pods" or not obj_name:
                return ToolCallResult(
                    is_error=True,
                    error_message="logs verb requires resource='pods' and a non-empty pod name",
                )
            url = f"{base}/pods/{obj_name}/log"
            if tail_lines is not None:
                if (
                    isinstance(tail_lines, bool)
                    or not isinstance(tail_lines, int)
                    or tail_lines < 1
                ):
                    return ToolCallResult(
                        is_error=True,
                        error_message="tail_lines must be a positive integer",
                    )
                params = {"tailLines": str(tail_lines)}
        else:
            url = f"{base}/{resource}/{obj_name}" if obj_name else f"{base}/{resource}"

        headers: dict[str, str] = {}
        if self._auth is not None:
            headers.update(await self._auth.headers(method="GET", url=url))
        resp = await self._http.request(
            "GET",
            url,
            headers=headers,
            params=params,
            timeout_seconds=self._cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            return ToolCallResult(
                is_error=True,
                error_message=f"OpenShift API returned HTTP {resp.status_code}",
            )
        if verb == "logs":
            return ToolCallResult(output=resp.text())
        try:
            return ToolCallResult(output=json.loads(resp.text()))
        except json.JSONDecodeError:
            return ToolCallResult(output=resp.text())


@resource_type(
    "openshift.exec@1",
    provides=ToolSource,
    config=OpenShiftToolSourceConfig,
    host_ports=(HttpClientPool,),
    title="OpenShift Cluster Tool Source",
)
class OpenShiftToolSourceResource:
    """OpenShift ToolSource resource with /healthz .probe()."""

    @staticmethod
    async def build(
        cfg: OpenShiftToolSourceConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ToolSource:
        return _OpenShiftToolSourceClient(cfg, deps.get("auth"), http_pool)

    @staticmethod
    async def probe(
        cfg: OpenShiftToolSourceConfig,
        deps: Mapping[str, Any],
        *,
        http_pool: HttpClientPool,
    ) -> ProbeResult:
        url = f"{cfg.api_url.rstrip('/')}/healthz"
        headers: dict[str, str] = {}
        auth: BearerAuth | None = deps.get("auth")
        if auth is not None:
            headers.update(await auth.headers(method="GET", url=url))
        resp = await http_pool.request(
            "GET", url, headers=headers, timeout_seconds=cfg.timeout_seconds
        )
        if resp.status_code >= 400:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"OpenShift /healthz returned HTTP {resp.status_code}",
            )
        return ProbeResult(
            status=ProbeStatus.OK,
            message="OpenShift cluster reachable",
            details={"namespace": cfg.namespace},
        )


V4_PLUGIN = Plugin(
    key="openshift",
    version="1.0.0",
    resources=(OpenShiftToolSourceResource,),
)
