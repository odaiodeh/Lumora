"""Authorizers governing owner-scoped ServicePrincipal creation & Subscription delegation (DP8)."""

from uuid import UUID

from lumora.admissions.ports import ProgramExecutionAuthorizer
from lumora.admissions.subscriptions.ports import SubscriptionStore


class OwnerScopedServicePrincipalAuthorizer:
    """Independent creation-time authority bounding which svc:* identities an owner may bind.

    Prevents a human user `user:alice` from assuming another user's or platform's service
    principal (e.g., `svc:bob-bot` or `svc:admin`): only `svc:<owner_slug>-*` or
    `svc:<owner_slug>:*` (or exact `svc:<owner_slug>`) are allowed by default.
    """

    @staticmethod
    def _owner_slug(owner_id: str) -> str:
        _, sep, rest = owner_id.partition(":")
        return rest if sep and rest else owner_id

    async def can_execute(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id: UUID,
        program_owner_id: str,
        program_revision: int | None = None,
    ) -> bool:
        del tenant_id, program_id, program_revision
        if principal_id == program_owner_id:
            return True
        if not principal_id.startswith("svc:"):
            return False
        slug = self._owner_slug(program_owner_id)
        if not slug:
            return False
        suffix = principal_id.removeprefix("svc:")
        return suffix == slug or suffix.startswith((f"{slug}-", f"{slug}:"))


class SubscriptionPrincipalAuthorizer:
    """Authorizes ServicePrincipals explicitly delegated by an active owned Subscription."""

    def __init__(
        self,
        store: SubscriptionStore,
        *,
        fallback: ProgramExecutionAuthorizer | None = None,
    ) -> None:
        self._store = store
        self._fallback = fallback

    async def can_execute(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        program_id: UUID,
        program_owner_id: str,
        program_revision: int | None = None,
    ) -> bool:
        if principal_id == program_owner_id:
            return True
        if principal_id.startswith("svc:"):
            delegated = await self._store.has_active_delegation(
                tenant_id=tenant_id,
                owner_id=program_owner_id,
                program_id=program_id,
                program_revision=program_revision,
                service_principal_id=principal_id,
            )
            if delegated:
                return True
        if self._fallback is not None:
            return await self._fallback.can_execute(
                tenant_id=tenant_id,
                principal_id=principal_id,
                program_id=program_id,
                program_owner_id=program_owner_id,
            )
        return False
