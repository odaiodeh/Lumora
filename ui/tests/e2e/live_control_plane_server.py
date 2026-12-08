"""Live v4 FastAPI Control Plane + rebuilt ui/build static server for headless Chrome E2E."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import uvicorn
from fastapi import Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, SecretStr

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "platform" / "src"))

from lumora.admissions import AdmitExecution, AdmittedExecutionRunner, InMemoryAdmissionStore
from lumora.admissions.subscriptions import (
    InMemorySubscriptionStore,
    SubscriptionPrincipalAuthorizer,
    SubscriptionService,
)
from lumora.api.app import create_app
from lumora.api.authentication import DevelopmentAuthenticator
from lumora.budgets import InMemoryBudgetLedger
from lumora.catalog import Catalog
from lumora.connections import (
    ConnectionService,
    CredentialBroker,
    InMemoryConnectionStore,
    InMemoryOAuthAppStore,
    InMemoryOAuthStateStore,
    InMemorySingleFlightLock,
    OAuthAppConfig,
    OAuthAppRegistry,
    OAuthTokenResponse,
)
from lumora.executions.gateway import (
    AttemptGateway,
    AttemptTokenSigner,
    InMemoryAttemptStateStore,
)
from lumora.executions.profiles import ExecutionProfileCatalog, ExecutionProfileSummary
from lumora.operations import ExecutionPlacement, OperationInvoker
from lumora.policy import AdmissionPolicy
from lumora.programs import CORE_PROGRAMS_PLUGIN
from lumora.programs.occurrences import OccurrenceRegistry
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.builder import ResourceDagBuilder
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ApprovalRequest,
    BudgetReport,
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    ProbeResult,
    ProbeStatus,
    Ref,
    StreamDelivery,
    contract,
    operation_type,
    port,
    resource_type,
)
from lumora.services.identity.domain import Identity
from lumora.services.reviews.contracts import ReviewPolicy
from lumora.services.reviews.domain.models import (
    ReviewDecision,
    ReviewRecord,
    ReviewSpecification,
    ReviewStatus,
)
from lumora.services.reviews.service import ReviewService


@port("e2e.endpoint@1", group="e2e", title="E2E Endpoint")
class EndpointPort(Protocol):
    def base_url(self) -> str: ...


class EndpointConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(default="https://api.example.test", title="Endpoint URL")
    api_key: SecretStr = Field(default=SecretStr("initial-key"), title="API Key")


@resource_type("e2e.endpoint@1", provides=EndpointPort, config=EndpointConfig, title="E2E Endpoint")
class EndpointResource:
    @staticmethod
    def build(cfg: EndpointConfig) -> EndpointPort:
        class _Impl:
            def base_url(self) -> str:
                return cfg.url

        return _Impl()

    @staticmethod
    async def probe(cfg: EndpointConfig) -> ProbeResult:
        return ProbeResult(
            status=ProbeStatus.OK,
            message=f"Connected to {cfg.url}",
            latency_ms=11,
            details={"url": cfg.url},
        )


@port("e2e.client@1", group="e2e", title="E2E Dependent Client")
class ClientPort(Protocol):
    def label(self) -> str: ...


class ClientConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: Ref[EndpointPort] = Field(title="Endpoint Resource")
    tag: str = Field(default="prod", title="Client Tag")


@resource_type("e2e.client@1", provides=ClientPort, config=ClientConfig, title="E2E Client")
class ClientResource:
    @staticmethod
    def build(cfg: ClientConfig, deps: dict[str, object]) -> ClientPort:
        ep = deps["endpoint"]
        assert isinstance(ep, EndpointPort)

        class _Impl:
            def label(self) -> str:
                return f"{cfg.tag}@{ep.base_url()}"

        return _Impl()


class E2EInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = "hello"


class E2EOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result: str
    done: bool = True


@contract("e2e.echo@1", title="E2E Echo Contract")
class E2EEchoContract(Contract[E2EInput, E2EOutput, None]):
    input_model = E2EInput
    output_model = E2EOutput


class EchoOpConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefix: str = Field(default="ok", title="Prefix")
    endpoint: Ref[EndpointPort] | None = Field(default=None, title="Optional Endpoint")
    require_approval: bool = Field(default=False, title="Require Live Approval")


@operation_type(
    "e2e.echo@1",
    implements=E2EEchoContract,
    config=EchoOpConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    title="E2E Echo Operation",
)
async def echo_op(
    inp: E2EInput, cfg: EchoOpConfig, deps: dict[str, object], ctx: OperationContext
) -> E2EOutput:
    del deps
    await ctx.events.emit(
        {"chunk": f"staged:{inp.text}"},
        delivery=StreamDelivery.DELTA,
        event_type="op.delta",
    )
    if cfg.require_approval:
        decision = await ctx.approvals.request(
            ApprovalRequest(
                action="deploy.release",
                summary="Approve live production rollout from Studio",
                arguments={"target": "prod-us-east", "text": inp.text},
            )
        )
        if not decision.approved:
            return E2EOutput(result=f"denied:{decision.reason}", done=True)
    await ctx.budget.record_usage(BudgetReport(cost_microusd=1_500, input_tokens=40, output_tokens=10))
    await ctx.events.emit(
        {"result": f"{cfg.prefix}:{inp.text}"},
        delivery=StreamDelivery.DURABLE,
        event_type="op.completed",
    )
    return E2EOutput(result=f"{cfg.prefix}:{inp.text}", done=True)


E2E_PLUGIN = Plugin(
    key="lumora.e2e_studio",
    version="1.0.0",
    ports=(EndpointPort, ClientPort),
    contracts=(E2EEchoContract,),
    resources=(EndpointResource, ClientResource),
    operations=(echo_op,),
)


class _FakeOAuthTokenClient:
    async def exchange_code(self, app, *, code: str, code_verifier: str) -> OAuthTokenResponse:
        del app, code_verifier
        return OAuthTokenResponse(
            access_token=SecretStr(f"acc-{code}"),
            refresh_token=SecretStr(f"ref-{code}"),
            expires_in=3600,
            scope="read:jira-work write:jira-work",
        )

    async def refresh_token(self, app, *, refresh_token: str) -> OAuthTokenResponse:
        del app, refresh_token
        return OAuthTokenResponse(
            access_token=SecretStr("acc-refreshed"),
            refresh_token=SecretStr("ref-refreshed"),
            expires_in=3600,
            scope="read:jira-work write:jira-work",
        )


class _InMemoryReviewRepo:
    def __init__(self) -> None:
        self._records: dict[str, ReviewRecord] = {}

    async def create(self, review: ReviewRecord) -> bool:
        if review.review_id in self._records:
            return False
        self._records[review.review_id] = review
        return True

    async def get(self, review_id: str) -> ReviewRecord | None:
        return self._records.get(review_id)

    async def save(self, review: ReviewRecord, *, expected_revision: int) -> bool:
        existing = self._records.get(review.review_id)
        if existing is None or existing.revision != expected_revision:
            return False
        self._records[review.review_id] = review
        return True

    async def inbox(self, reviewer: str, *, after: str, limit: int) -> list[ReviewRecord]:
        items = [
            r
            for r in self._records.values()
            if reviewer in r.reviewers and r.status == ReviewStatus.PENDING and r.review_id > after
        ]
        items.sort(key=lambda r: r.review_id)
        return items[:limit]

    async def for_execution(
        self, root_execution_id: str, owner: Identity, *, after: str, limit: int
    ) -> list[ReviewRecord]:
        items = [
            r
            for r in self._records.values()
            if r.root_execution_id == root_execution_id and r.owner == owner and r.review_id > after
        ]
        items.sort(key=lambda r: r.review_id)
        return items[:limit]

    async def pending(self, *, after: str, limit: int) -> list[ReviewRecord]:
        items = [r for r in self._records.values() if r.status == ReviewStatus.PENDING and r.review_id > after]
        items.sort(key=lambda r: r.review_id)
        return items[:limit]

    async def deliveries(self, *, after: str, limit: int) -> list[ReviewRecord]:
        items = [r for r in self._records.values() if r.delivery_pending and r.review_id > after]
        items.sort(key=lambda r: r.review_id)
        return items[:limit]


class _NoopReviewExecutions:
    async def active(self, execution_id: str, root_execution_id: str, owner: Identity) -> bool:
        del execution_id, root_execution_id, owner
        return True

    async def contains(
        self, execution_id: str, ancestor_id: str, root_execution_id: str, owner: Identity
    ) -> bool:
        del execution_id, ancestor_id, root_execution_id, owner
        return True

    async def wake(self, review: ReviewRecord) -> None:
        del review


class _NoopReviewAccess:
    async def authenticate(self, credential: str):
        del credential
        raise PermissionError("Not used in human session E2E")


def build_live_e2e_app():
    catalog = Catalog()
    catalog.register_plugin(CORE_PROGRAMS_PLUGIN)
    catalog.register_plugin(E2E_PLUGIN)
    catalog.validate()

    cipher = FernetSecretCipher()
    res_store = InMemoryResourceStore()
    dag_builder = ResourceDagBuilder(catalog, res_store, cipher=cipher)
    res_library = ResourceLibraryService(catalog, res_store, cipher=cipher)
    res_probe = ResourceProbeService(catalog, res_store, cipher=cipher)

    prog_store = InMemoryProgramStore()
    execution_profiles = ExecutionProfileCatalog(
        {
            "k8s-sandbox": ExecutionProfileSummary(
                name="k8s-sandbox",
                runner_type="k8s",
                placement=ExecutionPlacement.SANDBOXED,
                is_default=True,
                supports_retained_environments=True,
                description="Kubernetes sandboxed workspace",
            ),
            "openshell-sandbox": ExecutionProfileSummary(
                name="openshell-sandbox",
                runner_type="openshell",
                placement=ExecutionPlacement.SANDBOXED,
                supports_retained_environments=True,
                description="OpenShell isolated sandbox",
            ),
            "trusted-worker": ExecutionProfileSummary(
                name="trusted-worker",
                runner_type="thread",
                placement=ExecutionPlacement.TRUSTED,
                supports_retained_environments=False,
                description="In-process trusted worker",
            ),
        },
        default_profile="k8s-sandbox",
    )
    policy = AdmissionPolicy(catalog, profile_lookup=execution_profiles)
    publisher = ProgramPublishService(
        catalog, prog_store, res_store, policy_hook=policy, profile_catalog=execution_profiles
    )
    occurrences = OccurrenceRegistry()

    oauth_apps = OAuthAppRegistry(InMemoryOAuthAppStore(), cipher)
    token_client = _FakeOAuthTokenClient()
    connections = ConnectionService(
        apps=oauth_apps,
        store=InMemoryConnectionStore(),
        state_store=InMemoryOAuthStateStore(),
        token_client=token_client,
        cipher=cipher,
    )
    broker = CredentialBroker(
        apps=oauth_apps,
        store=connections._store,
        lock=InMemorySingleFlightLock(),
        token_client=token_client,
        cipher=cipher,
    )
    ledger = InMemoryBudgetLedger()
    sub_store = InMemorySubscriptionStore()
    sub_auth = SubscriptionPrincipalAuthorizer(sub_store)
    adm_store = InMemoryAdmissionStore()
    admissions = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=adm_store,
        connections=connections,
        credential_broker=broker,
        budget_ledger=ledger,
        authorizer=sub_auth,
        policy_hook=policy,
    )
    runner = AdmittedExecutionRunner(
        admissions=admissions,
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        invoker=OperationInvoker(catalog, res_store, dag_builder=dag_builder),
        budget_ledger=ledger,
        occurrence_registry=occurrences,
        host_placement=ExecutionPlacement.TRUSTED,
    )
    subscriptions = SubscriptionService(
        store=sub_store,
        admissions=admissions,
        program_store=prog_store,
        cipher=cipher,
    )
    gateway = AttemptGateway(
        signer=AttemptTokenSigner(AttemptTokenSigner.generate_key()),
        catalog=catalog,
        admission_store=adm_store,
        program_store=prog_store,
        resource_store=res_store,
        policy=policy,
        state_store=InMemoryAttemptStateStore(),
        cipher=cipher,
        credential_broker=broker,
        budget_ledger=ledger,
    )

    review_repo = _InMemoryReviewRepo()
    review_policy = ReviewPolicy(
        owners=(Identity.user("alice"),),
        reviewers=frozenset({"alice"}),
    )
    review_service = ReviewService(
        review_repo,
        _NoopReviewExecutions(),
        {"single_reviewer": review_policy},
    )
    review_access = _NoopReviewAccess()

    async def _seed_initial_data() -> None:
        await oauth_apps.register(
            OAuthAppConfig(
                provider_key="jira",
                display_name="Jira Cloud (3LO)",
                authorize_url="https://auth.atlassian.com/authorize",
                token_url="https://auth.atlassian.com/oauth/token",
                client_id="e2e-jira-client",
                client_secret=SecretStr("e2e-jira-secret"),
                redirect_uri="http://127.0.0.1:8765/callback",
                default_scopes=("read:jira-work", "write:jira-work"),
            )
        )
        now = datetime.now(UTC)
        await review_repo.create(
            ReviewRecord(
                review_id="a" * 64,
                owner=Identity.user("alice"),
                root_execution_id="exec-review-root",
                execution_id="exec-review-root",
                key="release-diff-review",
                policy="single_reviewer",
                reviewers=frozenset({"alice"}),
                specification=ReviewSpecification(
                    prompt="Approve release patch candidate for Studio v4?",
                    response_schema={
                        "type": "object",
                        "properties": {"comment": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    decisions=frozenset({ReviewDecision.APPROVE, ReviewDecision.REJECT}),
                    timeout_seconds=3600,
                    subject={
                        "artifact": "release-v4.patch",
                        "sha256": "e3b0c44298fc1c149afbf4c8996fb924",
                        "diff_summary": "+42 -11 ui/client/src/App.tsx",
                    },
                ),
                created_at=now,
                expires_at=now + timedelta(hours=1),
                status=ReviewStatus.PENDING,
            )
        )

    asyncio.run(_seed_initial_data())

    app = create_app(
        authenticate=DevelopmentAuthenticator("alice"),
        catalog=catalog,
        resources=res_library,
        resource_probe=res_probe,
        programs=prog_store,
        program_publisher=publisher,
        occurrence_lookup=occurrences.lookup,
        event_lookup=occurrences.lookup_events,
        oauth_apps=oauth_apps,
        connections=connections,
        credential_broker=broker,
        budget_ledger=ledger,
        admissions=admissions,
        execution_runner=runner,
        subscriptions=subscriptions,
        policy=policy,
        attempt_gateway=gateway,
        execution_profiles=execution_profiles,
        reviews=review_service,
        review_access=review_access,
    )

    build_dir = REPO_ROOT / "ui" / "build"
    assets_dir = build_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/")
    async def index():
        return FileResponse(build_dir / "index.html")

    return app


if __name__ == "__main__":
    port_num = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    uvicorn.run(build_live_e2e_app(), host="127.0.0.1", port=port_num, log_level="warning")
