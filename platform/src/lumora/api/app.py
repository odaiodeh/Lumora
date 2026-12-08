"""FastAPI application factory for Lumora v4 Control Plane."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from lumora.admissions import AdmitExecution, AdmittedExecutionRunner
from lumora.admissions.subscriptions import SubscriptionService, SubscriptionTriggerRunner
from lumora.api.administration import router as administration_router
from lumora.api.admissions import budgets_router
from lumora.api.admissions import router as admissions_router
from lumora.api.artifact_access import router as artifact_access_router
from lumora.api.artifacts import router as artifacts_router
from lumora.api.attempt_gateway import router as attempt_gateway_router
from lumora.api.callables import router as callables_router
from lumora.api.check_runs import router as check_runs_router
from lumora.api.connections import router as connections_router
from lumora.api.dependencies import (
    Authenticator,
    EventLookup,
    HttpServices,
    OccurrenceLookup,
    ServicesFactory,
)
from lumora.api.execution_profiles import router as execution_profiles_router
from lumora.api.programs import occurrences_router
from lumora.api.programs import router as programs_router
from lumora.api.reporting import router as reporting_router
from lumora.api.resources import router as resources_router
from lumora.api.reviews import router as reviews_router
from lumora.api.shares import router as shares_router
from lumora.api.subscriptions import router as subscriptions_router
from lumora.api.verification_access import router as verification_access_router
from lumora.api.verification_auth import EvidenceAuthenticator
from lumora.api.verifications import router as verifications_router
from lumora.budgets import BudgetLedger
from lumora.catalog import Catalog
from lumora.connections import ConnectionService, CredentialBroker, OAuthAppRegistry
from lumora.executions.gateway import AttemptGateway
from lumora.executions.gateway.adapters.dispatcher import ZeroVaultExecutionDispatcher
from lumora.executions.gateway.adapters.run_engine_envelope import LumoraAttemptEnvelopeProvider
from lumora.executions.profiles import ExecutionProfileCatalog
from lumora.executions.ports import (
    ExecutionError,
    ExecutionLocationUnavailable,
    ExecutionMissing,
    ExecutionRequestConflict,
    SubmissionUnconfirmed,
)
from lumora.policy import AdmissionPolicy
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import ProgramStore
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.services.access.administrators import (
    AdministratorAccess,
    AdministratorAccessUnavailable,
)
from lumora.services.access.credentials import WorkflowCredentialUnavailable
from lumora.services.access.executions import ExecutionAccessUnavailable
from lumora.services.administration.contracts import SettingsConflict, SettingsUnavailable
from lumora.services.artifacts.ports import (
    ArtifactConflict,
    ArtifactLimitExceeded,
    ArtifactMissing,
    ArtifactStorageError,
)
from lumora.services.reporting.service import ReportingUnavailable
from lumora.services.reviews.ports import (
    ReviewConflict,
    ReviewMissing,
    ReviewStorageError,
    ReviewUnavailable,
)
from lumora.services.verification.check_ports import CheckProviderUnavailable
from lumora.services.verification.ports import (
    VerificationConflict,
    VerificationMissing,
    VerificationStorageError,
    VerificationUnavailable,
)


def create_app(
    *,
    services_factory: ServicesFactory | None = None,
    authenticate: Authenticator | None = None,
    catalog: Catalog | None = None,
    resources: ResourceLibraryService | None = None,
    resource_probe: ResourceProbeService | None = None,
    programs: ProgramStore | None = None,
    program_publisher: ProgramPublishService | None = None,
    occurrence_lookup: OccurrenceLookup | None = None,
    event_lookup: EventLookup | None = None,
    oauth_apps: OAuthAppRegistry | None = None,
    connections: ConnectionService | None = None,
    credential_broker: CredentialBroker | None = None,
    budget_ledger: BudgetLedger | None = None,
    budget_operator_access: AdministratorAccess | None = None,
    admissions: AdmitExecution | None = None,
    execution_runner: AdmittedExecutionRunner | None = None,
    subscriptions: SubscriptionService | None = None,
    subscription_runner: SubscriptionTriggerRunner | None = None,
    policy: AdmissionPolicy | None = None,
    attempt_gateway: AttemptGateway | None = None,
    envelope_provider: LumoraAttemptEnvelopeProvider | None = None,
    remote_dispatcher: ZeroVaultExecutionDispatcher | None = None,
    execution_profiles: ExecutionProfileCatalog | None = None,
    host_ports: Mapping[str, object] | None = None,
    artifacts=None,
    artifact_access=None,
    artifact_workflow_access=None,
    verifications=None,
    authenticate_verifier: EvidenceAuthenticator | None = None,
    verification_access=None,
    check_runs=None,
    reviews=None,
    review_access=None,
) -> FastAPI:
    """Assemble FastAPI routers with lifespan-owned async services."""
    if services_factory is None and authenticate is None:
        raise ValueError("Supply application services or a lifespan services factory")
    if services_factory is not None and any(
        value is not None
        for value in (
            authenticate,
            catalog,
            resources,
            resource_probe,
            programs,
            program_publisher,
            occurrence_lookup,
            event_lookup,
            oauth_apps,
            connections,
            credential_broker,
            budget_ledger,
            budget_operator_access,
            admissions,
            execution_runner,
            subscriptions,
            subscription_runner,
            policy,
            attempt_gateway,
            envelope_provider,
            remote_dispatcher,
            execution_profiles,
            host_ports,
            artifacts,
            artifact_access,
            artifact_workflow_access,
            verifications,
            authenticate_verifier,
            verification_access,
            check_runs,
            reviews,
            review_access,
        )
    ):
        raise ValueError("A services factory cannot be combined with prebuilt services")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if services_factory is not None:
            async with services_factory() as services:
                app.state.platform = services
                try:
                    yield
                finally:
                    app.state.platform = None
        else:
            try:
                yield
            finally:
                app.state.platform = None

    app = FastAPI(title="Lumora Platform", lifespan=lifespan)
    if services_factory is None:
        assert authenticate is not None
        app.state.platform = HttpServices(
            authenticate=authenticate,
            catalog=catalog,
            resources=resources,
            resource_probe=resource_probe,
            programs=programs,
            program_publisher=program_publisher,
            occurrence_lookup=occurrence_lookup,
            event_lookup=event_lookup,
            oauth_apps=oauth_apps,
            connections=connections,
            credential_broker=credential_broker,
            budget_ledger=budget_ledger,
            budget_operator_access=budget_operator_access,
            admissions=admissions,
            execution_runner=execution_runner,
            subscriptions=subscriptions,
            subscription_runner=subscription_runner,
            policy=policy,
            attempt_gateway=attempt_gateway,
            envelope_provider=envelope_provider,
            remote_dispatcher=remote_dispatcher,
            execution_profiles=execution_profiles,
            host_ports=host_ports,
            artifacts=artifacts,
            artifact_access=artifact_access,
            artifact_workflow_access=artifact_workflow_access,
            verifications=verifications,
            authenticate_verifier=authenticate_verifier,
            verification_access=verification_access,
            check_runs=check_runs,
            reviews=reviews,
            review_access=review_access,
        )

    app.include_router(resources_router)
    app.include_router(callables_router)
    app.include_router(programs_router)
    app.include_router(occurrences_router)
    app.include_router(connections_router)
    app.include_router(admissions_router)
    app.include_router(budgets_router)
    app.include_router(subscriptions_router)
    app.include_router(execution_profiles_router)
    app.include_router(attempt_gateway_router)
    app.include_router(artifacts_router)
    app.include_router(artifact_access_router)
    app.include_router(verifications_router)
    app.include_router(verification_access_router)
    app.include_router(check_runs_router)
    app.include_router(reviews_router)
    app.include_router(reporting_router)
    app.include_router(shares_router)
    app.include_router(administration_router)

    @app.get("/api/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": "4.0.0"}

    _register_exception_handlers(app)
    return app


def _register_exception_handlers(app: FastAPI) -> None:
    async def permission_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": "Access denied"})

    async def missing_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "Resource not found"})

    async def invalid_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(error)})

    async def conflict_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(error)})

    async def too_large_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=413, content={"detail": str(error)})

    async def unavailable_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(error)})

    app.add_exception_handler(PermissionError, permission_error)
    app.add_exception_handler(KeyError, missing_error)
    app.add_exception_handler(ExecutionMissing, missing_error)
    app.add_exception_handler(ArtifactMissing, missing_error)
    app.add_exception_handler(VerificationMissing, missing_error)
    app.add_exception_handler(ReviewMissing, missing_error)
    app.add_exception_handler(ValueError, invalid_error)
    app.add_exception_handler(ExecutionRequestConflict, conflict_error)
    app.add_exception_handler(ArtifactConflict, conflict_error)
    app.add_exception_handler(VerificationConflict, conflict_error)
    app.add_exception_handler(ReviewConflict, conflict_error)
    app.add_exception_handler(SettingsConflict, conflict_error)
    app.add_exception_handler(ArtifactLimitExceeded, too_large_error)
    app.add_exception_handler(ExecutionLocationUnavailable, unavailable_error)
    app.add_exception_handler(SubmissionUnconfirmed, unavailable_error)
    app.add_exception_handler(ExecutionError, unavailable_error)
    app.add_exception_handler(ArtifactStorageError, unavailable_error)
    app.add_exception_handler(VerificationStorageError, unavailable_error)
    app.add_exception_handler(VerificationUnavailable, unavailable_error)
    app.add_exception_handler(CheckProviderUnavailable, unavailable_error)
    app.add_exception_handler(ReviewStorageError, unavailable_error)
    app.add_exception_handler(ReviewUnavailable, unavailable_error)
    app.add_exception_handler(ReportingUnavailable, unavailable_error)
    app.add_exception_handler(AdministratorAccessUnavailable, unavailable_error)
    app.add_exception_handler(SettingsUnavailable, unavailable_error)
    app.add_exception_handler(ExecutionAccessUnavailable, unavailable_error)
    app.add_exception_handler(WorkflowCredentialUnavailable, unavailable_error)
