"""Explicit action registrations for remaining auth actions (probe actions moved to Resource.probe)."""

from lumora.services.actions.auth.discovery.action import DiscoveryAction
from lumora.services.actions.auth.list_servers.action import ListServersAction
from lumora.services.actions.auth.sign_out.action import SignOutAction
from lumora.services.actions.auth.store_credential.action import StoreCredentialAction
from lumora.services.actions.contracts import ActionSettings
from lumora.services.actions.service import ActionsService
from lumora.services.auth.service import AuthService


def build_actions(
    *,
    auth: AuthService | None,
    settings: ActionSettings | None,
) -> ActionsService:
    del settings
    return ActionsService(
        (
            StoreCredentialAction(auth),
            DiscoveryAction(auth),
            SignOutAction(auth),
            ListServersAction(auth),
        )
    )
