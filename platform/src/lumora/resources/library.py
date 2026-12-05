"""v4 Resource library CRUD, atomic Ref[Port] integrity, secret sealing, and ?provides=<Port>."""

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as JsonSchemaValidationError
from pydantic import JsonValue, ValidationError

from lumora.catalog import Catalog
from lumora.resources.errors import (
    CyclicResourceError,
    ResourceAccessError,
    ResourceInUseError,
    ResourceNotFoundError,
    ResourcePortMismatchError,
    ResourceValidationError,
    ResourceVersionConflictError,
    format_validation_error,
)
from lumora.resources.refs import extract_ref_edges
from lumora.resources.secrets import (
    EphemeralSecretCipher,
    SecretCipher,
    assert_no_placeholder_secrets,
    restore_unchanged_secrets,
    seal_config_model,
    seal_tier2_config,
)
from lumora.resources.store import (
    ResourcePublicView,
    ResourceStore,
    SavedResource,
)
from lumora.sdk import SdkModel, TrustTier


class ResourceLibraryPage(SdkModel):
    """Paginated sanitized response returned by ResourceLibraryService.list()."""

    resources: tuple[ResourcePublicView, ...]
    total: int
    offset: int
    limit: int


class ResourceLibraryService:
    """Application service owning v4 SavedResource CRUD, secret sealing, and ?provides=<P>."""

    def __init__(
        self,
        catalog: Catalog,
        store: ResourceStore,
        *,
        cipher: SecretCipher | None = None,
    ) -> None:
        self._catalog = catalog
        self._store = store
        self._cipher = cipher or EphemeralSecretCipher()

    @property
    def cipher(self) -> SecretCipher:
        return self._cipher

    def _validate_and_seal_config(
        self,
        type_key: str,
        config: Mapping[str, JsonValue],
        *,
        existing_sealed: Mapping[str, str] | None = None,
    ) -> tuple[dict[str, JsonValue], dict[str, str]]:
        candidate: Mapping[str, JsonValue] = (
            restore_unchanged_secrets(config, existing_sealed, self._cipher)
            if existing_sealed
            else config
        )
        desc = self._catalog.resource(type_key)
        if desc.trust_tier is TrustTier.TRUSTED_CODE:
            cfg_model = self._catalog.runtime_config_model("resource", type_key)
            try:
                validated = cfg_model.model_validate(candidate)
            except ValidationError as exc:
                raise ResourceValidationError(format_validation_error(type_key, exc)) from None
            assert_no_placeholder_secrets(validated)
            return seal_config_model(validated, self._cipher)

        # Tier-2 resources validate purely against JSON Schema (zero Python import).
        validator = Draft202012Validator(desc.config_schema)
        try:
            validator.validate(dict(candidate))
        except JsonSchemaValidationError as exc:
            loc = ".".join(str(p) for p in exc.absolute_path) or "<root>"
            raise ResourceValidationError(
                f"Invalid Tier-2 config for {type_key!r} at {loc}: {exc.validator}"
            ) from None
        return seal_tier2_config(candidate, desc.config_schema, self._cipher)

    async def _validate_ref_integrity(
        self,
        *,
        resource_id: UUID,
        type_key: str,
        config: Mapping[str, JsonValue],
        owner_id: str,
    ) -> None:
        desc = self._catalog.resource(type_key)
        edges = extract_ref_edges(config, desc.ref_fields)
        if not edges:
            return

        # Verify immediate target existence, ownership, and nominal @port compatibility.
        for edge in edges:
            if edge.target_id == resource_id:
                raise CyclicResourceError(f"Resource {resource_id} cannot reference itself")
            target = await self._store.get(edge.target_id)
            if target is None:
                raise ResourceNotFoundError(
                    f"Referenced resource {edge.target_id} at {edge.concrete_path!r} not found"
                )
            if target.owner_id != owner_id:
                raise ResourceAccessError(
                    f"Referenced resource {edge.target_id} is not accessible to owner"
                )
            target_desc = self._catalog.resource(target.type_key)
            if not any(
                self._catalog.port_satisfies(provided, edge.required_port)
                for provided in target_desc.provides
            ):
                raise ResourcePortMismatchError(
                    f"Referenced resource {edge.target_id} ({target.type_key}) provides "
                    f"{target_desc.provides!r}, not {edge.required_port!r}"
                )

        # Verify adding/updating this resource introduces no transitive Ref[P] cycle.
        visited: set[UUID] = set()
        stack: list[UUID] = [edge.target_id for edge in edges]
        while stack:
            current_id = stack.pop()
            if current_id == resource_id:
                raise CyclicResourceError(
                    f"Updating resource {resource_id} would introduce a Ref[Port] cycle"
                )
            if current_id in visited:
                continue
            visited.add(current_id)
            node = await self._store.get(current_id)
            if node is None:
                continue
            node_desc = self._catalog.resource(node.type_key)
            for child_edge in extract_ref_edges(node.config, node_desc.ref_fields):
                stack.append(child_edge.target_id)

    async def create(
        self,
        owner_id: str,
        *,
        type_key: str,
        name: str,
        config: Mapping[str, JsonValue],
        resource_id: UUID | None = None,
    ) -> ResourcePublicView:
        wire_config, sealed_secrets = self._validate_and_seal_config(type_key, config)
        rid = resource_id or uuid4()
        async with self._store.owner_transaction(owner_id):
            await self._validate_ref_integrity(
                resource_id=rid, type_key=type_key, config=wire_config, owner_id=owner_id
            )
            now = datetime.now(UTC)
            record = SavedResource(
                resource_id=rid,
                type_key=type_key,
                name=name,
                owner_id=owner_id,
                config=wire_config,
                sealed_secrets=sealed_secrets,
                version=1,
                created_at=now,
                updated_at=now,
            )
            await self._store.create(record)
            return record.to_public_view()

    async def _get_record(self, resource_id: UUID, *, owner_id: str) -> SavedResource:
        record = await self._store.get(resource_id)
        if record is None:
            raise ResourceNotFoundError(f"Resource {resource_id} not found")
        if record.owner_id != owner_id:
            raise ResourceAccessError(f"Resource {resource_id} is not accessible to caller")
        return record

    async def get(self, resource_id: UUID, *, owner_id: str) -> ResourcePublicView:
        record = await self._get_record(resource_id, owner_id=owner_id)
        return record.to_public_view()

    async def list(
        self,
        owner_id: str,
        *,
        provides: str | None = None,
        type_key: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> ResourceLibraryPage:
        if offset < 0 or not 1 <= limit <= 1000:
            raise ValueError("Invalid pagination bounds")
        allowed_types: frozenset[str] | None = None
        if provides is not None:
            allowed_types = frozenset(r.key for r in self._catalog.resources_providing(provides))
        if type_key is not None:
            self._catalog.resource(type_key)
            if allowed_types is None:
                allowed_types = frozenset({type_key})
            else:
                allowed_types = allowed_types & {type_key}
        if allowed_types is not None and not allowed_types:
            return ResourceLibraryPage(resources=(), total=0, offset=offset, limit=limit)
        records, total = await self._store.list_for_owner(
            owner_id, type_keys=allowed_types, offset=offset, limit=limit
        )
        return ResourceLibraryPage(
            resources=tuple(rec.to_public_view() for rec in records),
            total=total,
            offset=offset,
            limit=limit,
        )

    async def update(
        self,
        resource_id: UUID,
        owner_id: str,
        *,
        config: Mapping[str, JsonValue],
        name: str | None = None,
        expected_version: int | None = None,
    ) -> ResourcePublicView:
        async with self._store.owner_transaction(owner_id):
            existing = await self._get_record(resource_id, owner_id=owner_id)
            if expected_version is not None and existing.version != expected_version:
                raise ResourceVersionConflictError(
                    f"Expected version {expected_version}, found {existing.version}"
                )
            wire_config, sealed_secrets = self._validate_and_seal_config(
                existing.type_key,
                config,
                existing_sealed=existing.sealed_secrets,
            )
            await self._validate_ref_integrity(
                resource_id=resource_id,
                type_key=existing.type_key,
                config=wire_config,
                owner_id=owner_id,
            )
            updated = SavedResource(
                resource_id=existing.resource_id,
                type_key=existing.type_key,
                name=name if name is not None else existing.name,
                owner_id=existing.owner_id,
                config=wire_config,
                sealed_secrets=sealed_secrets,
                version=existing.version + 1,
                created_at=existing.created_at,
                updated_at=datetime.now(UTC),
            )
            if not await self._store.update(existing.version, updated):
                raise ResourceVersionConflictError("Concurrent update detected")
            return updated.to_public_view()

    async def delete(
        self,
        resource_id: UUID,
        owner_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        async with self._store.owner_transaction(owner_id):
            existing = await self._get_record(resource_id, owner_id=owner_id)
            if expected_version is not None and existing.version != expected_version:
                raise ResourceVersionConflictError(
                    f"Expected version {expected_version}, found {existing.version}"
                )
            # Prevent deleting a Resource that is still referenced by another owned Resource.
            dependents: list[str] = []
            for other in await self._store.list_all_for_owner(owner_id):
                if other.resource_id == resource_id:
                    continue
                other_desc = self._catalog.resource(other.type_key)
                for edge in extract_ref_edges(other.config, other_desc.ref_fields):
                    if edge.target_id == resource_id:
                        dependents.append(str(other.resource_id))
                        break
            if dependents:
                raise ResourceInUseError(
                    f"Resource {resource_id} is referenced by resources: {', '.join(dependents)}"
                )
            if not await self._store.delete(resource_id, expected_version=existing.version):
                raise ResourceVersionConflictError("Concurrent delete detected")
