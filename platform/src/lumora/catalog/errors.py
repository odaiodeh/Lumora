"""Typed exceptions raised by lumora.catalog."""


class CatalogError(Exception):
    """Base error for catalog registration, introspection, and evaluation."""


class DuplicateRegistrationError(CatalogError):
    """Raised when two plugins register the same versioned key or plugin identity."""


class UnknownDescriptorError(CatalogError):
    """Raised when a referenced port, host port, contract, or role key is not registered."""


class TrustTierViolationError(CatalogError):
    """Raised on unsigned Tier-2 manifests or Control-Plane Python access to Tier-2 plugins."""


class ShapeRuleError(CatalogError):
    """Raised when a declarative ShapeRule cannot be evaluated safely."""


class ContractCompatibilityError(CatalogError):
    """Raised on cyclic or invalid contract/port refinement hierarchies."""


class AdapterResolutionError(CatalogError):
    """Raised when a pure-data ContractAdapter mapping fails to resolve."""
