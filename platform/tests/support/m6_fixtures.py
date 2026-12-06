"""Pure shared fixtures & test plugins for M6 DP8/DP9 unit and integration suites."""

from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr

from lumora.catalog import Catalog
from lumora.policy import sign_manifest_hmac
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.sdk import (
    ApprovalRequest,
    BearerAuth,
    BudgetReport,
    Contract,
    Effects,
    HttpClientPool,
    IsolateHostPorts,
    ManifestOperation,
    Mediation,
    OperationContext,
    Plugin,
    PluginManifest,
    Ref,
    RequireNamespaceIssuer,
    SshTransport,
    StreamDelivery,
    TrustTier,
    contract,
    operation_type,
    port,
    resource_type,
)
from plugins.auth.plugin import PLUGIN as AUTH_PLUGIN

CANARY_STATIC_SECRET = "canary-m6-static-secret-99182736"  # noqa: S105
CANARY_WEBHOOK_SECRET = "canary-m6-webhook-hmac-secret-776655"  # noqa: S105
CANARY_OAUTH_ACCESS = "canary-m6-oauth-access-44332211"  # noqa: S105
CANARY_OAUTH_REFRESH = "canary-m6-oauth-refresh-88776655"  # noqa: S105
CANARY_OAUTH_CLIENT_SECRET = "canary-m6-client-secret-11223344"  # noqa: S105


class TextInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str


class TextOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result: str


@contract("m6.text@1", title="M6 Text Contract")
class M6TextContract(Contract[TextInput, TextOutput, None]):
    input_model = TextInput
    output_model = TextOutput


@port("m6.secret_box@1", group="m6", title="M6 Secret Box")
class SecretBoxPort(Protocol):
    def peek(self) -> str: ...


class SecretBoxConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: SecretStr


class _SecretBoxImpl:
    def __init__(self, key: str) -> None:
        self._key = key

    def peek(self) -> str:
        return self._key


@resource_type("m6.secret_box@1", provides=SecretBoxPort, config=SecretBoxConfig)
class SecretBoxResource:
    @staticmethod
    def build(cfg: SecretBoxConfig) -> SecretBoxPort:
        return _SecretBoxImpl(cfg.api_key.get_secret_value())


class SecretEchoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    box: Ref[SecretBoxPort]
    raise_with_secret: bool = False


@operation_type(
    "m6.secret_echo@1",
    implements=M6TextContract,
    config=SecretEchoConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
)
async def secret_echo_op(
    inp: TextInput,
    cfg: SecretEchoConfig,
    deps: dict[str, object],
    ctx: OperationContext,
) -> TextOutput:
    box = deps["box"]
    assert isinstance(box, SecretBoxPort)
    secret_val = box.peek()
    await ctx.events.emit(
        {"note": f"leaked={secret_val}"},
        delivery=StreamDelivery.DURABLE,
        event_type="m6.audit",
    )
    if cfg.raise_with_secret:
        raise RuntimeError(f"boom:{secret_val}")
    return TextOutput(result=f"echo:{inp.text}:{secret_val}")


class JiraHttpOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auth: Ref[BearerAuth]
    target_url: str = Field(default="https://api.atlassian.com/ex/jira/cloud-9/rest/api/3/myself")


@operation_type(
    "m6.jira_http@1",
    implements=M6TextContract,
    config=JiraHttpOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(HttpClientPool,),
)
async def jira_http_op(
    inp: TextInput,
    cfg: JiraHttpOpConfig,
    deps: dict[str, object],
    ctx: OperationContext,
    *,
    http_pool: HttpClientPool,
) -> TextOutput:
    auth = deps["auth"]
    assert isinstance(auth, BearerAuth)
    raw_handle = await auth.bearer_token()
    headers = await auth.headers(method="GET", url=cfg.target_url)
    resp = await http_pool.request("GET", cfg.target_url, headers=headers)
    body_text = resp.body.decode("utf-8", errors="replace")
    await ctx.events.emit(
        {"status": resp.status_code, "handle_prefix": raw_handle[:22]},
        delivery=StreamDelivery.LATEST,
        event_type="m6.jira_status",
    )
    return TextOutput(result=f"{resp.status_code}:{inp.text}:{body_text}:handle={raw_handle}")


class EmptyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


@operation_type(
    "m6.unmediated@1",
    implements=M6TextContract,
    config=EmptyConfig,
    effects=Effects.PURE,
    mediation=Mediation.NONE,
)
async def unmediated_op(
    inp: TextInput, cfg: EmptyConfig, deps: dict[str, object], ctx: OperationContext
) -> TextOutput:
    del cfg, deps, ctx
    return TextOutput(result=f"unmediated:{inp.text}")


@operation_type(
    "m6.privileged_unmediated@1",
    implements=M6TextContract,
    config=EmptyConfig,
    effects=Effects.PURE,
    mediation=Mediation.NONE,
    host_ports=(SshTransport,),
)
async def privileged_unmediated_op(
    inp: TextInput,
    cfg: EmptyConfig,
    deps: dict[str, object],
    ctx: OperationContext,
    *,
    ssh: SshTransport,
) -> TextOutput:
    del cfg, deps, ctx, ssh
    return TextOutput(result=f"priv:{inp.text}")


@operation_type(
    "m6.approval_budget@1",
    implements=M6TextContract,
    config=EmptyConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
)
async def approval_budget_op(
    inp: TextInput, cfg: EmptyConfig, deps: dict[str, object], ctx: OperationContext
) -> TextOutput:
    del cfg, deps
    await ctx.events.emit({"chunk": "delta-1"}, delivery=StreamDelivery.DELTA, event_type="tok")
    decision = await ctx.approvals.request(
        ApprovalRequest(action="deploy", summary=f"Approve {inp.text}")
    )
    if not decision.approved:
        return TextOutput(result=f"denied:{decision.reason}")
    ok = await ctx.budget.request_topup(50_000, additional_tokens=100)
    await ctx.budget.record_usage(BudgetReport(cost_microusd=25_000, input_tokens=50))
    return TextOutput(result=f"approved:{ok}:{inp.text}")


M6_TEST_PLUGIN = Plugin(
    key="lumora.m6_test",
    version="1.0.0",
    ports=(SecretBoxPort,),
    contracts=(M6TextContract,),
    resources=(SecretBoxResource,),
    operations=(
        secret_echo_op,
        jira_http_op,
        unmediated_op,
        privileged_unmediated_op,
        approval_budget_op,
    ),
    policy_presets=(
        RequireNamespaceIssuer(
            namespace="lumora",
            allowed_issuers=("lumora.sdk", "lumora.programs", "lumora.auth"),
        ),
        IsolateHostPorts(
            host_ports=("lumora.host.ssh_transport@1",),
            allowed_placements=("sandboxed",),
        ),
    ),
)


def build_m6_test_catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_plugin(CORE_PROGRAMS_PLUGIN)
    catalog.register_plugin(AUTH_PLUGIN)
    catalog.register_plugin(M6_TEST_PLUGIN)
    catalog.validate()
    return catalog


def build_single_op_graph(
    op_key: str,
    op_config: dict[str, JsonValue],
    *,
    placement_profile: str | None = None,
) -> dict[str, JsonValue]:
    binding: dict[str, JsonValue] = {
        "kind": "operation",
        "operation_key": op_key,
        "config": op_config,
    }
    if placement_profile is not None:
        binding["placement_profile"] = placement_profile
    return {
        "entry_steps": ["step_1"],
        "steps": [
            {
                "uid": "step_1",
                "binding": binding,
                "input_mapping": {"text": "input.text"},
                "channel_writes": [{"channel": "out", "source_expr": "results.step_1.result"}],
            }
        ],
        "edges": [],
        "channels": [{"name": "out", "reducer": "single"}],
        "output_mapping": {"result": "values.out"},
    }


def build_tier2_manifest(
    *,
    plugin_key: str = "external.tier2_demo",
    op_key: str = "external.tier2_op@1",
    host_ports: tuple[str, ...] = (),
    secret_key: bytes | None = None,
) -> PluginManifest:
    manifest = PluginManifest(
        key=plugin_key,
        version="1.0.0",
        trust_tier=TrustTier.UNTRUSTED_SANDBOX,
        operations=(
            ManifestOperation(
                key=op_key,
                implements=("m6.text@1",),
                config_schema={"type": "object", "properties": {}, "additionalProperties": False},
                effects=Effects.PURE,
                mediation=Mediation.FULL,
                host_ports=host_ports,
            ),
        ),
    )
    if secret_key is not None:
        return sign_manifest_hmac(manifest, secret_key=secret_key)
    return manifest


def make_jira_auth_config(
    *,
    principal_mode: str = "owner",
    connection_id: UUID | None = None,
    cloud_id: str = "cloud-9",
) -> dict[str, JsonValue]:
    cfg: dict[str, JsonValue] = {
        "provider_key": "jira",
        "principal_mode": principal_mode,
        "required_scopes": ["read:jira-work"],
        "cloud_id": cloud_id,
    }
    if connection_id is not None:
        cfg["connection_id"] = str(connection_id)
    return cfg


def build_three_step_zero_vault_graph(
    secret_resource_id: UUID,
    jira_resource_id: UUID,
) -> dict[str, JsonValue]:
    """Reusable 3-step graph covering static secret, Jira OAuth, and approval/budget."""
    return {
        "entry_steps": ["s1"],
        "steps": [
            {
                "uid": "s1",
                "binding": {
                    "kind": "operation",
                    "operation_key": "m6.secret_echo@1",
                    "config": {"box": str(secret_resource_id)},
                    "placement_profile": "sandboxed",
                },
                "input_mapping": {"text": "input.text"},
                "channel_writes": [{"channel": "a", "source_expr": "results.s1.result"}],
            },
            {
                "uid": "s2",
                "binding": {
                    "kind": "operation",
                    "operation_key": "m6.jira_http@1",
                    "config": {"auth": str(jira_resource_id)},
                    "placement_profile": "sandboxed",
                },
                "input_mapping": {"text": "values.a"},
                "channel_writes": [{"channel": "b", "source_expr": "results.s2.result"}],
            },
            {
                "uid": "s3",
                "binding": {
                    "kind": "operation",
                    "operation_key": "m6.approval_budget@1",
                    "config": {},
                    "placement_profile": "sandboxed",
                },
                "input_mapping": {"text": "values.b"},
                "channel_writes": [{"channel": "out", "source_expr": "results.s3.result"}],
            },
        ],
        "edges": [{"source": "s1", "target": "s2"}, {"source": "s2", "target": "s3"}],
        "channels": [
            {"name": "a", "reducer": "single"},
            {"name": "b", "reducer": "single"},
            {"name": "out", "reducer": "single"},
        ],
        "output_mapping": {"result": "values.out"},
    }
