"""Typed domain and authorization errors for DP8 Subscription triggers (K-08)."""


class SubscriptionError(Exception):
    """Base error for Subscription lifecycle and trigger dispatch failures."""


class SubscriptionNotFoundError(SubscriptionError):
    """Raised when a Subscription record does not exist."""


class SubscriptionAccessError(SubscriptionError):
    """Raised when a caller attempts to access or modify another principal's Subscription."""


class SubscriptionConflictError(SubscriptionError):
    """Raised on duplicate Subscription name/slug or optimistic version mismatch."""


class SubscriptionValidationError(SubscriptionError):
    """Raised when a Subscription definition or trigger input fails validation."""


class SubscriptionStateError(SubscriptionError):
    """Raised when dispatching to a paused or disabled Subscription."""


class SubscriptionAuthError(SubscriptionError):
    """Raised when webhook signature verification fails (fail-closed)."""
