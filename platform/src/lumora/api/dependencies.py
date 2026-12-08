"""Typed HTTP composition boundary and request-scoped identity dependencies."""

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request

from lumora.admissions import AdmitExecution, AdmittedExecutionRunner
from lumora.admissions.subscriptions import SubscriptionService, SubscriptionTriggerRunner
from lumora.api.verification_auth import EvidenceAuthenticator
from lumora.budgets import BudgetLedger
from lumora.catalog import Catalog
from lumora.connections import ConnectionService, CredentialBroker, OAuthAppRegistry
from lumora.executions.gateway import AttemptGateway
from lumora.executions.gateway.adapters import ArtifactWorkflowCredentialAdapter
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.executions.profiles import ExecutionProfileCatalog
from lumora.policy import AdmissionPolicy
from lumora.programs.occurrences import ExecutionEventPage, OccurrenceCursorPage
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import ProgramStore
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.services.access.administrators import AdministratorAccess
from lumora.services.administration.service import ConfigurationService
from lumora.services.artifacts.access import ArtifactAccessService
from lumora.services.artifacts.service import ArtifactService
from lumora.services.artifacts.workflow_access import ArtifactWorkflowAccessService
from lumora.services.identity.consent import ConsentService
from lumora.services.identity.domain import Identity
from lumora.services.reporting.service import ReportingService
from lumora.services.reviews.access import ReviewAccessService
from lumora.services.reviews.service import ReviewService
from lumora.services.sharing.notifications import ShareNotifications
from lumora.services.verification.access import VerificationAccessService
from lumora.services.verification.check_service import CheckRunService
from lumora.services.verification.service import VerificationService

type Authenticator = Callable[[Request], Awaitable[Identity]]
type OccurrenceLookup = Callable[..., Awaitable[OccurrenceCursorPage | None]]
type EventLookup = Callable[..., Awaitable[ExecutionEventPage | None]]

DEFAULT_TENANT_ID = "default"


def owner_key(caller: Identity) -> str:
    """Canonical owner key distinguishing users from teams with identical IDs."""
    return f"{caller.type.value}:{caller.id}"


@dataclass(frozen=True)
class HttpServices:
    authenticate: Authenticator
    catalog: Catalog | None = None
    resources: ResourceLibraryService | None = None
    resource_probe: ResourceProbeService | None = None
    programs: ProgramStore | None = None
    program_publisher: ProgramPublishService | None = None
    occurrence_lookup: OccurrenceLookup | None = None
    event_lookup: EventLookup | None = None
    oauth_apps: OAuthAppRegistry | None = None
    connections: ConnectionService | None = None
    credential_broker: CredentialBroker | None = None
    budget_ledger: BudgetLedger | None = None
    budget_operator_access: AdministratorAccess | None = None
    admissions: AdmitExecution | None = None
    execution_runner: AdmittedExecutionRunner | None = None
    subscriptions: SubscriptionService | None = None
    subscription_runner: SubscriptionTriggerRunner | None = None
    policy: AdmissionPolicy | None = None
    attempt_gateway: AttemptGateway | None = None
    envelope_provider: LumoraAttemptEnvelopeProvider | None = None
    remote_dispatcher: ZeroVaultExecutionDispatcher | None = None
    execution_profiles: ExecutionProfileCatalog | None = None
    host_ports: Mapping[str, object] | None = None
    share_notifications: ShareNotifications | None = None
    artifacts: ArtifactService | None = None
    artifact_access: ArtifactAccessService | None = None
    artifact_workflow_access: (
        ArtifactWorkflowAccessService | ArtifactWorkflowCredentialAdapter | None
    ) = None
    verifications: VerificationService | None = None
    authenticate_verifier: EvidenceAuthenticator | None = None
    verification_access: VerificationAccessService | None = None
    check_runs: CheckRunService | None = None
    reviews: ReviewService | None = None
    review_access: ReviewAccessService | None = None
    reporting: ReportingService | None = None
    configuration: ConfigurationService | None = None
    consents: ConsentService | None = None


type ServicesFactory = Callable[[], AbstractAsyncContextManager[HttpServices]]


def get_services(request: Request) -> HttpServices:
    services = getattr(request.app.state, "platform", None)
    if not isinstance(services, HttpServices):
        raise HTTPException(status_code=503, detail="Application startup has not completed")
    return services


def get_artifacts(services: Annotated[HttpServices, Depends(get_services)]) -> ArtifactService:
    if services.artifacts is None:
        raise HTTPException(status_code=503, detail="Artifact storage is not configured")
    return services.artifacts


def get_artifact_access(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ArtifactAccessService:
    if services.artifact_access is None:
        raise HTTPException(status_code=503, detail="Artifact access is not configured")
    return services.artifact_access


def get_share_notifications(
    services: Annotated[HttpServices, Depends(get_services)],
) -> ShareNotifications:
    if services.share_notifications is None:
        raise HTTPException(status_code=503, detail="Sharing notifications are not configured")
    return services.share_notifications


async def authenticated(
    request: Request,
    services: Annotated[HttpServices, Depends(get_services)],
) -> Identity:
    return await services.authenticate(request)


@dataclass(frozen=True)
class HumanPrincipal:
    owner: Identity
    user: Identity


async def human_principal(
    request: Request,
    services: Annotated[HttpServices, Depends(get_services)],
) -> HumanPrincipal:
    """A supplied bearer cannot acquire human authority through a session cookie."""
    if request.headers.get("Authorization") is not None:
        raise HTTPException(401, "Human session required")
    owner = await services.authenticate(request)
    user = getattr(request.state, "authenticated_user", "") or (owner.id if owner.is_user else "")
    if not user:
        raise HTTPException(401, "Human session required")
    return HumanPrincipal(owner, Identity.user(user))
