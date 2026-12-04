"""Reuse category factories with per-invocation resource ownership."""

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from lumora.async_work import await_owned
from lumora.elements.catalog.element_registry import ElementRegistry
from lumora.elements.construction.context import ElementBuildContext
from lumora.elements.construction.references import references, resolve_reference_value
from lumora.elements.construction.resolver import ElementBundleResolver
from lumora.elements.construction.secrets import ConfigurationSecrets
from lumora.elements.exceptions import PluginConfigurationError
from lumora.elements.instances import ElementInstances
from lumora.elements.lifecycle import ElementPreparation
from lumora.elements.specification import BaseElementSpec
from lumora.executions.ports import ExecutionError
from lumora.resources.domain.bundles import ElementBundle
from lumora.resources.domain.construction import ResourceSpec
from lumora.resources.domain.references import Ref
from lumora.resources.secrets import configuration_secret_references
from lumora.services.auth.credentials.models import StaticAuthMethod


def build_element_entry(
    element_registry: ElementRegistry,
    category: Any,
    resource_spec: ResourceSpec,
    session_registry: ElementInstances,
    deps: ElementBuildContext | None = None,
) -> Any:
    """Construct and register a single legacy v3 element entry directly from ElementRegistry."""
    spec = element_registry.get_spec(category, resource_spec.type)
    try:
        factory_cls = element_registry.get_factory_class(category, resource_spec.type)
        schema_cls = element_registry.get_schema(category, resource_spec.type)
    except KeyError as exc:
        raise PluginConfigurationError(
            f"No plugin for {category!r} type={resource_spec.type!r}",
            resource_spec.config.model_dump(),
        ) from exc

    raw = resource_spec.config.model_dump(exclude_unset=True)
    try:
        validated = schema_cls.model_validate(raw, by_name=True) if schema_cls else raw
    except ValidationError as exc:
        raise PluginConfigurationError(
            f"Config validation failed for {category}/{resource_spec.type}: {exc}", raw
        ) from exc

    factory = factory_cls()
    if not factory.accepts(cfg=validated, element_type=resource_spec.type):
        raise PluginConfigurationError(
            f"{factory_cls.__name__} rejects element type {resource_spec.type!r}",
            validated,
        )

    cfg = resource_spec.config
    extra: dict[str, Any] = {
        name: resolve_reference_value(getattr(cfg, name), session_registry)
        for name in type(cfg).model_fields
        if any(references(getattr(cfg, name)))
    }
    server_id = (getattr(cfg, "server_identifier", "") or "").rstrip("/")
    scheme_type = getattr(cfg, "scheme_type", "") or ""
    if (
        server_id
        and server_id not in StaticAuthMethod.values()
        and deps is not None
        and deps.auth_service is not None
        and deps.execution_ctx is not None
    ):
        ctx_holder = deps.execution_ctx
        extra["auth_credential"] = deps.auth_service.bind_lazy(
            lambda _h=ctx_holder: _h.context.credential_user_id(),
            server_id,
            scheme_type,
        )

    try:
        instance = factory.create(validated, deps=deps, **extra)
    except Exception as exc:
        raise PluginConfigurationError(
            f"{factory_cls.__name__}.create() failed: {exc}", validated
        ) from exc

    session_registry.register(category, resource_spec.rid.ref, instance, spec, resource_spec)
    return instance


@dataclass(frozen=True)
class BuiltElement:
    element: Any
    registry: ElementInstances
    specification: type[BaseElementSpec]
    protected: bool = False


class ElementBundleBuilder:
    def __init__(self, registry: ElementRegistry) -> None:
        self._registry = registry

    @asynccontextmanager
    async def build(
        self,
        bundle: ElementBundle,
        deps: ElementBuildContext | None = None,
    ) -> AsyncIterator[BuiltElement]:
        # Revalidate both digest and actual typed edges; never trust caller-supplied edges.
        bundle = ElementBundle.model_validate(bundle.model_dump(mode="json"))
        resolved = ElementBundleResolver(self._registry).resolve(
            bundle.root,
            (entry.resource for entry in bundle.entries),
        )
        if resolved != bundle:
            raise ValueError("Bundle dependency metadata does not match its configuration")
        registry = ElementInstances()
        owned: list[tuple[Any, bool]] = []
        private_resources = set()
        primary_error: BaseException | None = None
        try:
            for entry in bundle.entries:
                resource = entry.resource
                schema = self._registry.get_schema(resource.key.category, resource.type_key)
                config = schema.model_validate(resource.config, by_name=True)
                protected = any(configuration_secret_references(config)) or any(
                    dependency in private_resources for dependency in entry.dependencies
                )
                if protected:
                    private_resources.add(resource.key)
                if protected and (deps is None or deps.execution_ctx is None):
                    raise ValueError(
                        "Protected configuration requires receiver identity and secret storage"
                    )
                if deps is not None and deps.execution_ctx is not None:
                    data = await ConfigurationSecrets(
                        self._registry, deps.configuration_secrets
                    ).resolve(config, deps.execution_ctx.context.identity)
                    try:
                        config = schema.model_validate(data, by_name=True)
                    except ValidationError:
                        raise ValueError(
                            f"Invalid protected configuration for {resource.type_key}"
                        ) from None
                spec = ResourceSpec(
                    rid=Ref.for_category(resource.key.category)(resource.key.rid),
                    name=resource.name,
                    type=resource.type_key,
                    config=config,
                )

                def construct() -> None:
                    instance = build_element_entry(
                        self._registry, resource.key.category, spec, registry, deps
                    )
                    if not any(existing is instance for existing, _ in owned):
                        owned.append((instance, protected))

                try:
                    await await_owned(asyncio.to_thread(construct))
                    instance = registry.get_instance(resource.key.category, resource.key.rid)
                    if isinstance(instance, ElementPreparation):
                        await instance.prepare_element()
                except ExecutionError as error:
                    if protected:
                        message = f"Element construction failed for {resource.type_key}"
                        raise ExecutionError(
                            error.failure.model_copy(
                                update={
                                    "message": message,
                                    "code": None,
                                }
                            )
                        ) from None
                    raise
                except Exception:
                    if protected:
                        raise ValueError(
                            f"Element construction failed for {resource.type_key}"
                        ) from None
                    raise
            registry.freeze()
            yield BuiltElement(
                registry.get_instance(bundle.root.category, bundle.root.rid),
                registry,
                self._registry.get_spec(
                    bundle.root.category, resolved.entries[-1].resource.type_key
                ),
                bundle.root in private_resources,
            )
        except BaseException as error:
            primary_error = error
            raise
        finally:

            async def release() -> list[Exception]:
                errors: list[Exception] = []
                for instance, protected in reversed(owned):
                    close = getattr(instance, "aclose", None) or getattr(instance, "close", None)
                    if close is not None:
                        try:
                            if inspect.iscoroutinefunction(close):
                                await close()
                            else:
                                result = await asyncio.to_thread(close)
                                if inspect.isawaitable(result):
                                    await result
                        except Exception as error:
                            errors.append(
                                RuntimeError(
                                    f"Protected resource cleanup failed: {type(instance).__name__}"
                                )
                                if protected
                                else error
                            )
                return errors

            cleanup_errors = await await_owned(release())
            if cleanup_errors:
                group = ExceptionGroup("Element resource cleanup failed", cleanup_errors)
                if primary_error is not None:
                    primary_error.add_note(str(group))
                else:
                    raise group
