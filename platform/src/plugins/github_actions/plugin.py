"""Pure lumora.sdk GitHub Actions dispatch & status plugin with Effects.RECONCILABLE."""

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from lumora.sdk import (
    BearerAuth,
    Contract,
    Effects,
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

_SAFE_SEGMENT = r"^[A-Za-z0-9._-]+$"


def _reject_dot_segment(value: str, *, field_name: str) -> None:
    if value in {".", ".."} or ".." in value.split("/"):
        raise ValueError(f"{field_name} cannot be '.' or '..' or contain parent segments")


class DispatchWorkflowInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow_id: str = Field(min_length=1, max_length=128, pattern=_SAFE_SEGMENT)
    ref: str = Field(default="main", min_length=1, max_length=256, pattern=r"^[A-Za-z0-9._/-]+$")
    intent_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    inputs: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_segments(self) -> DispatchWorkflowInput:
        _reject_dot_segment(self.workflow_id, field_name="workflow_id")
        _reject_dot_segment(self.ref, field_name="ref")
        return self


class DispatchWorkflowOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dispatched: bool
    workflow_id: str
    ref: str
    intent_id: str
    run_id: int | None = None


@contract("github_actions.dispatch@1", family="ci", title="GitHub Actions Dispatch")
class DispatchWorkflowContract(Contract[DispatchWorkflowInput, DispatchWorkflowOutput]):
    """Trigger a GitHub Actions workflow_dispatch with a stable intent_id."""


class GitHubActionsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[BearerAuth]
    owner: str = Field(min_length=1, max_length=128, pattern=_SAFE_SEGMENT)
    repo: str = Field(min_length=1, max_length=128, pattern=_SAFE_SEGMENT)
    api_base_url: str = Field(default="https://api.github.com", min_length=1)
    timeout_seconds: float = Field(default=20.0, gt=0, le=120.0)

    @model_validator(mode="after")
    def _validate_owner_repo(self) -> GitHubActionsConfig:
        _reject_dot_segment(self.owner, field_name="owner")
        _reject_dot_segment(self.repo, field_name="repo")
        return self


@operation_type(
    "github_actions.dispatch@1",
    implements=DispatchWorkflowContract,
    config=GitHubActionsConfig,
    effects=Effects.RECONCILABLE,
    mediation=Mediation.FULL,
    host_ports=(HttpClientPool,),
    tags=("ci", "github"),
    title="Dispatch GitHub Actions Workflow",
)
class DispatchWorkflowOperation:
    """Trigger a GitHub Actions workflow and reconcile via exact [lumora-intent:<id>] tag."""

    @staticmethod
    async def execute(
        input_data: DispatchWorkflowInput,
        cfg: GitHubActionsConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> DispatchWorkflowOutput:
        ctx.cancel.check_cancelled()
        auth: BearerAuth = deps["auth"]
        base = cfg.api_base_url.rstrip("/")
        url = (
            f"{base}/repos/{cfg.owner}/{cfg.repo}"
            f"/actions/workflows/{input_data.workflow_id}/dispatches"
        )
        headers = dict(await auth.headers(method="POST", url=url))
        headers.setdefault("Accept", "application/vnd.github+json")
        payload_inputs = {**input_data.inputs, "lumora_intent_id": input_data.intent_id}
        resp = await http_pool.request(
            "POST",
            url,
            headers=headers,
            json_body={"ref": input_data.ref, "inputs": payload_inputs},
            timeout_seconds=cfg.timeout_seconds,
        )
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"GitHub Actions dispatch failed with HTTP {resp.status_code}")
        return DispatchWorkflowOutput(
            dispatched=True,
            workflow_id=input_data.workflow_id,
            ref=input_data.ref,
            intent_id=input_data.intent_id,
        )

    @staticmethod
    async def reconcile(
        input_data: DispatchWorkflowInput,
        cfg: GitHubActionsConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        http_pool: HttpClientPool,
    ) -> ReconcileResult:
        auth: BearerAuth = deps["auth"]
        base = cfg.api_base_url.rstrip("/")
        url = f"{base}/repos/{cfg.owner}/{cfg.repo}/actions/workflows/{input_data.workflow_id}/runs"
        headers = dict(await auth.headers(method="GET", url=url))
        headers.setdefault("Accept", "application/vnd.github+json")
        resp = await http_pool.request(
            "GET",
            url,
            headers=headers,
            params={"branch": input_data.ref, "event": "workflow_dispatch"},
            timeout_seconds=cfg.timeout_seconds,
        )
        if resp.status_code >= 400:
            return ReconcileResult(
                outcome=ReconcileOutcome.STILL_UNKNOWN,
                message=f"GitHub Actions runs query returned HTTP {resp.status_code}",
            )
        data = json.loads(resp.text())
        exact_tag = f"[lumora-intent:{input_data.intent_id}]"
        for run in data.get("workflow_runs") or ():
            if not isinstance(run, dict):
                continue
            title = str(run.get("display_title") or "")
            if exact_tag in title:
                out = DispatchWorkflowOutput(
                    dispatched=True,
                    workflow_id=input_data.workflow_id,
                    ref=input_data.ref,
                    intent_id=input_data.intent_id,
                    run_id=int(run["id"]) if "id" in run else None,
                )
                return ReconcileResult(
                    outcome=ReconcileOutcome.SUCCEEDED,
                    output=out.model_dump(mode="json"),
                    message="Reconciled dispatched workflow run by exact intent marker",
                )
        return ReconcileResult(
            outcome=ReconcileOutcome.STILL_UNKNOWN,
            message="No matching workflow run observed yet",
        )


PLUGIN = Plugin(
    key="github_actions",
    version="1.0.0",
    contracts=(DispatchWorkflowContract,),
    operations=(DispatchWorkflowOperation,),
)
