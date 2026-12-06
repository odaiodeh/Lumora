"""Shared pure test fixtures and fakes for M5 (Connections, Budgets, Admissions)."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr

from lumora.catalog import Catalog
from lumora.connections import (
    OAuthAppConfig,
    OAuthInvalidGrantError,
    OAuthTokenResponse,
)
from lumora.operations.errors import OperationExecutionError
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.sdk import (
    BearerAuth,
    BudgetReport,
    ConnectionTokenPort,
    Contract,
    DispatchPhase,
    Effects,
    ExecutionFailure,
    FailureKind,
    Mediation,
    OperationContext,
    Plugin,
    PrincipalMode,
    ReconcileOutcome,
    ReconcileResult,
    Ref,
    contract,
    operation_type,
)
from plugins.auth.plugin import PLUGIN as AUTH_PLUGIN

CANARY_CLIENT_SECRET = "canary-jira-client-secret-998877"
CANARY_REFRESH_TOKEN = "canary-jira-refresh-token-554433"
CANARY_ACCESS_TOKEN = "canary-jira-access-token-112233"


class FakeOAuthTokenClient:
    """Deterministic in-memory OAuthTokenClient supporting concurrency hooks and invalid_grant."""

    def __init__(
        self,
        *,
        on_refresh: Callable[[OAuthAppConfig, str, int], Awaitable[OAuthTokenResponse]] | None = None,
        initial_access: str = CANARY_ACCESS_TOKEN,
        initial_refresh: str = CANARY_REFRESH_TOKEN,
        initial_expires_in: int = 3600,
        initial_scope: str = "read:jira-work write:jira-work offline_access",
    ) -> None:
        self._on_refresh = on_refresh
        self._initial_access = initial_access
        self._initial_refresh = initial_refresh
        self._initial_expires_in = initial_expires_in
        self._initial_scope = initial_scope
        self.exchange_calls: list[tuple[str, str]] = []
        self.refresh_calls: list[str] = []
        self._refresh_seq = 0

    async def exchange_code(
        self,
        *,
        app: OAuthAppConfig,
        code: str,
        code_verifier: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse:
        self.exchange_calls.append((code, code_verifier))
        if code == "bad-code":
            raise OAuthInvalidGrantError("invalid_grant: bad authorization code")
        return OAuthTokenResponse(
            access_token=SecretStr(self._initial_access),
            refresh_token=SecretStr(self._initial_refresh),
            expires_in=self._initial_expires_in,
            scope=self._initial_scope,
            metadata={"cloud_id": "atlassian-cloud-1"},
        )

    async def refresh_token(
        self,
        *,
        app: OAuthAppConfig,
        refresh_token: str,
        timeout_seconds: float = 10.0,
    ) -> OAuthTokenResponse:
        self._refresh_seq += 1
        seq = self._refresh_seq
        self.refresh_calls.append(refresh_token)
        if self._on_refresh is not None:
            return await self._on_refresh(app, refresh_token, seq)
        return OAuthTokenResponse(
            access_token=SecretStr(f"fresh-access-{seq}"),
            refresh_token=SecretStr(f"rotated-refresh-{seq}"),
            expires_in=3600,
            scope=self._initial_scope,
        )


class TextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    cost_microusd: int = 0
    turns: int = 1
    topup_microusd: int = 0
    fail_phase: str | None = None
    leak_token: bool = False
    sleep_seconds: float = 0.0


class TextOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result: str
    header_seen: bool = False


@contract("m5.demo@1")
class M5DemoContract(Contract[TextInput, TextOutput, None]):
    pass


class JiraEchoOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[BearerAuth]


@operation_type(
    "m5.jira_echo@1",
    implements=M5DemoContract,
    config=JiraEchoOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
)
class JiraEchoOperation:
    """Mediation.FULL op using a Ref[BearerAuth] Jira 3LO connector."""

    @staticmethod
    async def execute(
        input_data: TextInput,
        cfg: JiraEchoOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
    ) -> TextOutput:
        auth: BearerAuth = deps["auth"]
        headers = await auth.headers(
            method="GET", url="https://api.atlassian.com/ex/jira/cloud-42/rest/api/3/myself"
        )
        token = await auth.bearer_token()
        if input_data.leak_token:
            await ctx.events.emit({"leaked": token})
            return TextOutput(result=f"echo:{input_data.text}:{token}", header_seen=True)
        return TextOutput(
            result=f"ok:{input_data.text}",
            header_seen=headers.get("Authorization") == f"Bearer {token}",
        )


class DirectTokenOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource_id: UUID


@operation_type(
    "m5.direct_token@1",
    implements=M5DemoContract,
    config=DirectTokenOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(ConnectionTokenPort,),
)
class DirectTokenOperation:
    """Operation directly consuming ConnectionTokenPort as a host port (verifies tainting)."""

    @staticmethod
    async def execute(
        input_data: TextInput,
        cfg: DirectTokenOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
        *,
        connection_tokens: ConnectionTokenPort,
    ) -> TextOutput:
        del deps
        tok = await connection_tokens.get_bearer_token(
            provider_key="jira",
            principal_mode=PrincipalMode.CALLER,
            required_scopes=("read:jira-work",),
            resource_id=cfg.resource_id,
        )
        await ctx.events.emit({"direct_leak": tok})
        return TextOutput(result=f"direct:{input_data.text}:{tok}", header_seen=True)


class BudgetedOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="work")


@operation_type(
    "m5.budgeted@1",
    implements=M5DemoContract,
    config=BudgetedOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
)
class BudgetedOperation:
    """Operation exercising BudgetPort top-ups, usage reporting, and RE-10 dispatch phases."""

    @staticmethod
    async def execute(
        input_data: TextInput,
        cfg: BudgetedOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
    ) -> TextOutput:
        if input_data.sleep_seconds > 0:
            await asyncio.sleep(input_data.sleep_seconds)
        for turn in range(input_data.turns):
            if turn > 0 and input_data.topup_microusd > 0:
                ok = await ctx.budget.request_topup(input_data.topup_microusd)
                if not ok:
                    raise OperationExecutionError(
                        ExecutionFailure(
                            kind=FailureKind.BUDGET_EXCEEDED,
                            message="top-up denied",
                            dispatch_phase=DispatchPhase.DISPATCHED,
                            retryable=False,
                        )
                    )
            if input_data.cost_microusd > 0:
                await ctx.budget.record_usage(
                    BudgetReport(
                        cost_microusd=input_data.cost_microusd,
                        input_tokens=10,
                        output_tokens=5,
                        provider="demo",
                        model="demo-1",
                    )
                )
        if input_data.fail_phase is not None:
            phase = DispatchPhase(input_data.fail_phase)
            raise OperationExecutionError(
                ExecutionFailure(
                    kind=FailureKind.EXECUTION_ERROR,
                    message=f"forced failure ({phase.value})",
                    dispatch_phase=phase,
                    retryable=phase is DispatchPhase.PRE_DISPATCH,
                )
            )
        return TextOutput(result=f"{cfg.label}:{input_data.text}")


@operation_type(
    "m5.unsafe_op@1",
    implements=M5DemoContract,
    config=BudgetedOpConfig,
    effects=Effects.UNSAFE,
    mediation=Mediation.NONE,
)
class UnmediatedUnsafeOperation:
    """Mediation.NONE / Effects.UNSAFE operation for containment & OUTCOME_UNKNOWN tests."""

    @staticmethod
    async def execute(
        input_data: TextInput,
        cfg: BudgetedOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
    ) -> TextOutput:
        if input_data.fail_phase is not None:
            raise OperationExecutionError(
                ExecutionFailure(
                    kind=FailureKind.EXECUTION_ERROR,
                    message="worker crashed mid-call",
                    dispatch_phase=DispatchPhase(input_data.fail_phase),
                    retryable=False,
                )
            )
        return TextOutput(result=f"unsafe:{input_data.text}")


@operation_type(
    "m5.reconcilable@1",
    implements=M5DemoContract,
    config=BudgetedOpConfig,
    effects=Effects.RECONCILABLE,
    mediation=Mediation.FULL,
)
class ReconcilableOperation:
    """Effects.RECONCILABLE operation settling an OUTCOME_UNKNOWN hold via @op.reconcile."""

    @staticmethod
    async def execute(
        input_data: TextInput,
        cfg: BudgetedOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
    ) -> TextOutput:
        raise OperationExecutionError(
            ExecutionFailure(
                kind=FailureKind.EXECUTION_ERROR,
                message="lost response after dispatch",
                dispatch_phase=DispatchPhase.UNKNOWN,
                retryable=False,
            )
        )

    @staticmethod
    async def reconcile(
        input_data: TextInput,
        cfg: BudgetedOpConfig,
        deps: dict[str, Any],
        ctx: OperationContext,
    ) -> ReconcileResult:
        return ReconcileResult(
            outcome=ReconcileOutcome.SUCCEEDED,
            output={"result": f"reconciled:{input_data.text}", "header_seen": False},
            actual_cost_microusd=input_data.cost_microusd or 42_000,
            actual_tokens=0,
            message="verified provider completion receipt",
        )


def build_m5_test_catalog() -> Catalog:
    """Build a pure in-memory Catalog with CORE_PROGRAMS, AUTH_PLUGIN, and M5 demo ops."""
    plugin = Plugin(
        key="m5.test",
        version="1.0.0",
        contracts=(M5DemoContract,),
        operations=(
            JiraEchoOperation,
            DirectTokenOperation,
            BudgetedOperation,
            UnmediatedUnsafeOperation,
            ReconcilableOperation,
        ),
    )
    catalog = Catalog()
    catalog.register_plugin(CORE_PROGRAMS_PLUGIN)
    catalog.register_plugin(AUTH_PLUGIN)
    catalog.register_plugin(plugin)
    catalog.validate()
    return catalog


@dataclass
class StaticAuthorizer:
    """Simple test ProgramExecutionAuthorizer allowing configured principals."""

    allowed: set[tuple[str, str, UUID]]

    async def can_execute(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id: UUID,
        program_owner_id: str,
        program_revision: int | None = None,
    ) -> bool:
        del program_owner_id, program_revision
        return (tenant_id, principal_id, program_id) in self.allowed


def make_single_step_graph_config(
    operation_key: str,
    op_config: dict[str, JsonValue],
    *,
    placement_profile: str | None = None,
) -> dict[str, JsonValue]:
    binding: dict[str, JsonValue] = {
        "kind": "operation",
        "operation_key": operation_key,
        "config": op_config,
    }
    if placement_profile is not None:
        binding["placement_profile"] = placement_profile
    return {
        "entry_steps": ["step_a"],
        "steps": [
            {
                "uid": "step_a",
                "binding": binding,
                "input_mapping": {"text": "input.text"},
                "channel_writes": [{"channel": "out", "source_expr": "results.step_a.result"}],
            }
        ],
        "edges": [],
        "channels": [{"name": "out", "reducer": "single"}],
        "output_mapping": {"result": "values.out"},
    }
