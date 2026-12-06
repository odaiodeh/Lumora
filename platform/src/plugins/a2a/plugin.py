"""Pure lumora.sdk A2A remote agent invocation operation with Effects.RECONCILABLE."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from lumora.sdk import (
    Contract,
    Effects,
    HttpAuth,
    HttpClientPool,
    Mediation,
    OperationContext,
    Plugin,
    ReconcileOutcome,
    ReconcileResult,
    Ref,
    contract,
    operation_type,
)


class A2AInvokeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class A2AInvokeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str
    state: str
    output: JsonValue = None


@contract("a2a.task@1", family="agent", title="A2A Remote Task")
class A2ATaskContract(Contract[A2AInvokeInput, A2AInvokeOutput]):
    """Agent-to-Agent JSON-RPC task invocation contract."""


class A2AConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint_url: str = Field(min_length=1)
    auth: Ref[HttpAuth] | None = None
    timeout_seconds: float = Field(default=60.0, gt=0, le=600.0)


@operation_type(
    "a2a.invoke@1",
    implements=A2ATaskContract,
    config=A2AConfig,
    effects=Effects.RECONCILABLE,
    mediation=Mediation.FULL,
    host_ports=(HttpClientPool,),
    tags=("a2a", "agent"),
    title="Invoke A2A Agent",
)
class A2AInvokeOperation:
    """Invoke a remote A2A agent via tasks/send and reconcile via tasks/get."""

    @staticmethod
    async def execute(
        input_data: A2AInvokeInput,
        cfg: A2AConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> A2AInvokeOutput:
        ctx.cancel.check_cancelled()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        auth: HttpAuth | None = deps.get("auth")
        if auth is not None:
            headers.update(await auth.headers(method="POST", url=cfg.endpoint_url))
        rpc_body: dict[str, JsonValue] = {
            "jsonrpc": "2.0",
            "id": input_data.task_id,
            "method": "tasks/send",
            "params": {
                "id": input_data.task_id,
                "message": {
                    "role": "user",
                    "parts": [{"type": "text", "text": input_data.message}],
                },
                "metadata": dict(input_data.metadata),
            },
        }
        resp = await http_pool.request(
            "POST",
            cfg.endpoint_url,
            headers=headers,
            json_body=rpc_body,
            timeout_seconds=cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"A2A endpoint returned HTTP {resp.status_code}")
        payload = json.loads(resp.text())
        if payload.get("error"):
            raise RuntimeError("A2A remote task returned an RPC error")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("A2A tasks/send returned missing or non-object result")
        returned_id = str(result.get("id") or "")
        if returned_id != input_data.task_id:
            raise RuntimeError(
                f"A2A tasks/send returned task_id {returned_id!r}, expected {input_data.task_id!r}"
            )
        state = str((result.get("status") or {}).get("state") or "")
        if not state:
            raise RuntimeError("A2A tasks/send returned missing task status state")
        return A2AInvokeOutput(
            task_id=returned_id,
            state=state,
            output=result.get("artifacts", result),
        )

    @staticmethod
    async def reconcile(
        input_data: A2AInvokeInput,
        cfg: A2AConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> ReconcileResult:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        auth: HttpAuth | None = deps.get("auth")
        if auth is not None:
            headers.update(await auth.headers(method="POST", url=cfg.endpoint_url))
        resp = await http_pool.request(
            "POST",
            cfg.endpoint_url,
            headers=headers,
            json_body={
                "jsonrpc": "2.0",
                "id": f"reconcile:{input_data.task_id}",
                "method": "tasks/get",
                "params": {"id": input_data.task_id},
            },
            timeout_seconds=cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            return ReconcileResult(
                outcome=ReconcileOutcome.STILL_UNKNOWN,
                message=f"A2A tasks/get returned HTTP {resp.status_code}",
            )
        payload = json.loads(resp.text())
        result = payload.get("result") or {}
        returned_id = str(result.get("id") or "")
        if returned_id != input_data.task_id:
            return ReconcileResult(
                outcome=ReconcileOutcome.STILL_UNKNOWN,
                message=(
                    f"A2A tasks/get returned task_id {returned_id!r}, "
                    f"expected {input_data.task_id!r}"
                ),
            )
        state = str((result.get("status") or {}).get("state", "unknown")).lower()
        if state == "completed":
            out = A2AInvokeOutput(
                task_id=input_data.task_id,
                state=state,
                output=result.get("artifacts", result),
            )
            return ReconcileResult(
                outcome=ReconcileOutcome.SUCCEEDED,
                output=out.model_dump(mode="json"),
                message="A2A task reconciled as completed",
            )
        if state in ("failed", "canceled", "cancelled"):
            return ReconcileResult(outcome=ReconcileOutcome.FAILED, message=f"A2A task {state}")
        return ReconcileResult(
            outcome=ReconcileOutcome.STILL_UNKNOWN,
            message=f"A2A task currently in state {state!r}",
        )


PLUGIN = Plugin(
    key="a2a",
    version="1.0.0",
    contracts=(A2ATaskContract,),
    operations=(A2AInvokeOperation,),
)
