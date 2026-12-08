"""Fail-closed AdmissionPolicy seeded by Tier-1 Plugin.policy_presets (DP9, S-01, S-02)."""

import hashlib
import json
from collections.abc import Mapping

from pydantic import JsonValue

from lumora.admissions.models import AdmissionRecord, AdmitExecutionRequest
from lumora.catalog import (
    Catalog,
    InstalledPluginRecord,
    UnknownDescriptorError,
)
from lumora.operations.mediation import ExecutionPlacement
from lumora.policy.errors import (
    HostPortIsolationDeniedError,
    MediationPolicyDeniedError,
    NamespaceIssuerDeniedError,
    PolicyDeniedError,
    TrustTierPolicyDeniedError,
)
from lumora.policy.models import (
    PolicyConfig,
    PolicyDecision,
    ProfilePlacementLookup,
    resolve_effective_binding_placement,
)
from lumora.programs.revisions.manifest import (
    PinnedOperationBinding,
    PinnedResourceRef,
    RevisionManifest,
)
from lumora.sdk import (
    ConnectionTokenPort,
    IsolateHostPorts,
    Mediation,
    PolicyPreset,
    RequireNamespaceIssuer,
    RequireSandboxedMediation,
    TrustTier,
    get_host_port_metadata,
)


def _matches_namespace(key: str, namespace: str) -> bool:
    """Match both single-segment ('lumora') and dotted ('lumora.host') namespaces."""
    base = key.split("@", 1)[0]
    return base == namespace or base.startswith(namespace + ".")


class AdmissionPolicy:
    """Fail-closed policy evaluator for Publish, Admission, and JIT AttemptToken minting."""

    def __init__(
        self,
        catalog: Catalog,
        *,
        config: PolicyConfig | None = None,
        profile_lookup: ProfilePlacementLookup | None = None,
    ) -> None:
        self._catalog = catalog
        self._config = config or PolicyConfig()
        self._profile_lookup = profile_lookup
        self._privileged_host_ports = frozenset(self._config.privileged_host_ports)

    @property
    def config(self) -> PolicyConfig:
        return self._config

    @property
    def profile_lookup(self) -> ProfilePlacementLookup | None:
        return self._profile_lookup

    @property
    def privileged_host_ports(self) -> frozenset[str]:
        return self._privileged_host_ports

    def active_presets(self) -> tuple[PolicyPreset, ...]:
        """Collect all active PolicyPresets from Tier-1 plugins and operator PolicyConfig."""
        presets: list[PolicyPreset] = []
        for plugin in sorted(self._catalog.plugins(), key=lambda p: p.key):
            if plugin.trust_tier is TrustTier.TRUSTED_CODE:
                presets.extend(plugin.policy_presets)
        presets.extend(self._config.extra_presets)
        return tuple(presets)

    def _effective_namespace_issuers(self) -> dict[str, frozenset[str]]:
        """Intersect all RequireNamespaceIssuer constraints per namespace (fail-closed)."""
        rules: dict[str, frozenset[str]] = {}
        for ns, issuers in self._config.trusted_issuers_by_namespace.items():
            rules[ns] = frozenset(issuers)
        for preset in self.active_presets():
            if not isinstance(preset, RequireNamespaceIssuer):
                continue
            allowed = frozenset(preset.allowed_issuers)
            if preset.namespace in rules:
                rules[preset.namespace] = rules[preset.namespace] & allowed
            else:
                rules[preset.namespace] = allowed
        return rules

    def _host_port_isolation_rules(self) -> tuple[IsolateHostPorts, ...]:
        return tuple(p for p in self.active_presets() if isinstance(p, IsolateHostPorts))

    def _allow_decision(self) -> PolicyDecision:
        return PolicyDecision(
            allowed=True,
            policy_digest=self.policy_snapshot_digest(),
            evaluated_presets=len(self.active_presets()),
        )

    def policy_snapshot_digest(self) -> str:
        """Deterministic SHA-256 commitment over all active policy presets and rules."""
        ns_rules = {
            ns: sorted(issuers)
            for ns, issuers in sorted(self._effective_namespace_issuers().items())
        }
        payload: dict[str, JsonValue] = {
            "presets": [p.model_dump(mode="json") for p in self.active_presets()],
            "namespace_issuers": ns_rules,
            "privileged_host_ports": sorted(self._privileged_host_ports),
            "allow_remote_connections_via_proxy": self._config.allow_remote_connections_via_proxy,
            "deny_raw_oauth_export_in_sandbox": self._config.deny_raw_oauth_export_in_sandbox,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def check_plugin_registration(self, record: InstalledPluginRecord) -> None:
        """Verify RequireNamespaceIssuer against every key declared by a plugin (S-01, S-02)."""
        ns_rules = self._effective_namespace_issuers()
        if not ns_rules:
            return
        declared_keys: list[tuple[str, str]] = []
        declared_keys.extend(("port", p.metadata.key) for p in record.ports)
        declared_keys.extend(("host_port", hp.metadata.key) for hp in record.host_ports)
        declared_keys.extend(("contract", c.metadata.key) for c in record.contracts)
        declared_keys.extend(("resource", r.key) for r in record.resources)
        declared_keys.extend(("operation", op.key) for op in record.operations)
        declared_keys.extend(("coordinator", co.key) for co in record.coordinators)
        for kind, key in declared_keys:
            for ns, allowed in ns_rules.items():
                if _matches_namespace(key, ns) and record.key not in allowed:
                    raise NamespaceIssuerDeniedError(
                        f"Plugin {record.key!r} is not an allowed issuer for restricted namespace "
                        f"{ns!r} ({kind} {key!r}; S-01)"
                    )

    def _check_symbol_issuer(
        self,
        *,
        kind: str,
        key: str,
        plugin_key: str,
        ns_rules: dict[str, frozenset[str]],
    ) -> None:
        for ns, allowed in ns_rules.items():
            if _matches_namespace(key, ns) and plugin_key not in allowed:
                raise NamespaceIssuerDeniedError(
                    f"{kind} {key!r} from plugin {plugin_key!r} violates RequireNamespaceIssuer "
                    f"for namespace {ns!r} (S-01)"
                )

    def _check_host_port_isolation(
        self,
        *,
        owner_label: str,
        required_host_ports: set[str],
        placement: ExecutionPlacement,
        iso_rules: tuple[IsolateHostPorts, ...],
    ) -> None:
        for rule in iso_rules:
            matched = sorted(required_host_ports & set(rule.host_ports))
            if matched and placement.value not in rule.allowed_placements:
                raise HostPortIsolationDeniedError(
                    f"{owner_label} requires isolated host port(s) {matched!r} which are only "
                    f"allowed in placements {rule.allowed_placements!r}, not {placement.value!r}"
                )

    def _check_operation_binding(
        self,
        binding: PinnedOperationBinding,
        *,
        placement: ExecutionPlacement,
        ns_rules: dict[str, frozenset[str]],
        iso_rules: tuple[IsolateHostPorts, ...],
    ) -> None:
        try:
            desc = self._catalog.operation(binding.operation_key)
        except UnknownDescriptorError:
            raise PolicyDeniedError(
                f"Operation {binding.operation_key!r} at {binding.slot_path!r} is missing from "
                "catalog (fail-closed)"
            ) from None

        self._check_symbol_issuer(
            kind="operation",
            key=desc.key,
            plugin_key=desc.plugin_key,
            ns_rules=ns_rules,
        )
        try:
            contract_desc = self._catalog.contract(binding.effective_contract)
            self._check_symbol_issuer(
                kind="contract",
                key=contract_desc.metadata.key,
                plugin_key=contract_desc.plugin_key,
                ns_rules=ns_rules,
            )
        except UnknownDescriptorError:
            raise PolicyDeniedError(
                f"Effective contract {binding.effective_contract!r} is missing from catalog"
            ) from None

        required_hp = set(desc.host_ports) | set(binding.required_host_ports)
        self._check_host_port_isolation(
            owner_label=f"Operation {desc.key!r}",
            required_host_ports=required_hp,
            placement=placement,
            iso_rules=iso_rules,
        )

        is_tier2 = desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
        is_unmediated = desc.mediation is Mediation.NONE or binding.mediation is Mediation.NONE
        if is_tier2 and placement is not ExecutionPlacement.SANDBOXED:
            raise TrustTierPolicyDeniedError(
                f"Tier-2 UNTRUSTED_SANDBOX operation {desc.key!r} MUST run in SANDBOXED "
                f"placement, not {placement.value!r} (S-02)"
            )
        if is_unmediated and placement is not ExecutionPlacement.SANDBOXED:
            raise MediationPolicyDeniedError(
                f"Mediation.NONE operation {desc.key!r} MUST run in SANDBOXED placement, "
                f"not {placement.value!r} (S-01)"
            )
        if is_tier2 or is_unmediated:
            forbidden = sorted(required_hp & self._privileged_host_ports)
            if forbidden:
                raise MediationPolicyDeniedError(
                    f"Operation {desc.key!r} cannot request privileged host port(s) {forbidden!r} "
                    "under sandboxed/unmediated containment (S-01/S-02)"
                )

    def _check_resources(
        self,
        resources: tuple[PinnedResourceRef, ...],
        *,
        placement: ExecutionPlacement,
        ns_rules: dict[str, frozenset[str]],
        iso_rules: tuple[IsolateHostPorts, ...],
    ) -> None:
        for res in resources:
            try:
                desc = self._catalog.resource(res.type_key)
            except UnknownDescriptorError:
                raise PolicyDeniedError(
                    f"Resource {res.type_key!r} ({res.resource_id}) is missing from catalog"
                ) from None
            self._check_symbol_issuer(
                kind="resource",
                key=desc.key,
                plugin_key=desc.plugin_key,
                ns_rules=ns_rules,
            )
            if (
                desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
                and placement is not ExecutionPlacement.SANDBOXED
            ):
                raise TrustTierPolicyDeniedError(
                    f"Tier-2 UNTRUSTED_SANDBOX resource {desc.key!r} MUST run in SANDBOXED "
                    f"placement, not {placement.value!r} (S-02)"
                )
            self._check_host_port_isolation(
                owner_label=f"Resource {desc.key!r}",
                required_host_ports=set(desc.host_ports),
                placement=placement,
                iso_rules=iso_rules,
            )

    def _check_coordinator_key(
        self,
        coordinator_key: str,
        *,
        ns_rules: dict[str, frozenset[str]],
        placement: ExecutionPlacement | None,
    ) -> None:
        try:
            coord_desc = self._catalog.coordinator(coordinator_key)
        except UnknownDescriptorError:
            raise PolicyDeniedError(
                f"Coordinator {coordinator_key!r} is missing from catalog"
            ) from None
        self._check_symbol_issuer(
            kind="coordinator",
            key=coord_desc.key,
            plugin_key=coord_desc.plugin_key,
            ns_rules=ns_rules,
        )
        if (
            placement is not None
            and coord_desc.trust_tier is TrustTier.UNTRUSTED_SANDBOX
            and placement is not ExecutionPlacement.SANDBOXED
        ):
            raise TrustTierPolicyDeniedError(
                f"Tier-2 UNTRUSTED_SANDBOX coordinator {coord_desc.key!r} requires SANDBOXED "
                f"placement (S-02)"
            )

    def _check_remote_connection_policy(
        self,
        *,
        remote_execution: bool,
        has_connection_resources: bool,
    ) -> None:
        if (
            remote_execution
            and has_connection_resources
            and not self._config.allow_remote_connections_via_proxy
        ):
            raise PolicyDeniedError(
                "Remote execution with OAuth Connections is disabled by AdmissionPolicy "
                "(allow_remote_connections_via_proxy=False)"
            )

    def check_publish(self, manifest: RevisionManifest) -> PolicyDecision:
        """Evaluate AdmissionPolicy at Program Publish time (S-01, S-02)."""
        ns_rules = self._effective_namespace_issuers()
        iso_rules = self._host_port_isolation_rules()
        self._check_coordinator_key(manifest.coordinator_key, ns_rules=ns_rules, placement=None)
        resource_placements: dict[str, set[ExecutionPlacement]] = {}
        for op_binding in manifest.operation_bindings:
            try:
                desc = self._catalog.operation(op_binding.operation_key)
            except UnknownDescriptorError:
                raise PolicyDeniedError(
                    f"Operation {op_binding.operation_key!r} is missing from catalog"
                ) from None
            eff_placement = resolve_effective_binding_placement(
                op_binding, desc, manifest=manifest,
                profile_lookup=self._profile_lookup, default_placement=None,
            )
            self._check_operation_binding(
                op_binding, placement=eff_placement, ns_rules=ns_rules, iso_rules=iso_rules,
            )
            for rid in op_binding.resource_refs:
                resource_placements.setdefault(str(rid), set()).add(eff_placement)

        for res in manifest.resource_closure:
            placements = resource_placements.get(str(res.resource_id)) or {
                ExecutionPlacement.TRUSTED
            }
            for placement in sorted(placements, key=lambda p: p.value):
                self._check_resources(
                    (res,), placement=placement, ns_rules=ns_rules, iso_rules=iso_rules,
                )
        return self._allow_decision()

    def _check_runtime_bindings(
        self, *, manifest: RevisionManifest, operations: tuple[PinnedOperationBinding, ...],
        resources: tuple[PinnedResourceRef, ...], placement: ExecutionPlacement,
        ns_rules: dict[str, frozenset[str]], iso_rules: tuple[IsolateHostPorts, ...],
        operation_placements: Mapping[str, ExecutionPlacement] | None = None,
    ) -> None:
        resolved_by_res: dict[str, set[ExecutionPlacement]] = {}
        for op_binding in operations:
            if operation_placements and op_binding.slot_path in operation_placements:
                eff_place = operation_placements[op_binding.slot_path]
            else:
                try:
                    desc = self._catalog.operation(op_binding.operation_key)
                except UnknownDescriptorError:
                    desc = None
                eff_place = (
                    resolve_effective_binding_placement(
                        op_binding, desc, manifest=manifest,
                        profile_lookup=self._profile_lookup, default_placement=placement,
                    )
                    if desc is not None else placement
                )
            self._check_operation_binding(
                op_binding, placement=eff_place, ns_rules=ns_rules, iso_rules=iso_rules,
            )
            for rid in op_binding.resource_refs:
                resolved_by_res.setdefault(str(rid), set()).add(eff_place)
        for res in resources:
            for res_place in sorted(
                resolved_by_res.get(str(res.resource_id)) or {placement}, key=lambda p: p.value
            ):
                self._check_resources(
                    (res,), placement=res_place, ns_rules=ns_rules, iso_rules=iso_rules,
                )

    def check_admission(
        self, *, request: AdmitExecutionRequest, manifest: RevisionManifest,
        operations: tuple[PinnedOperationBinding, ...], resources: tuple[PinnedResourceRef, ...],
        operation_placements: Mapping[str, ExecutionPlacement] | None = None,
    ) -> PolicyDecision:
        """Evaluate AdmissionPolicy at AdmitExecution time (S-01, S-02)."""
        ns_rules = self._effective_namespace_issuers()
        iso_rules = self._host_port_isolation_rules()
        self._check_coordinator_key(
            manifest.coordinator_key, ns_rules=ns_rules, placement=request.placement
        )
        self._check_runtime_bindings(
            manifest=manifest, operations=operations, resources=resources,
            placement=request.placement, ns_rules=ns_rules, iso_rules=iso_rules,
            operation_placements=operation_placements,
        )
        conn_token_key = get_host_port_metadata(ConnectionTokenPort).key
        has_oauth = any(
            conn_token_key in self._catalog.resource(r.type_key).host_ports for r in resources
        )
        self._check_remote_connection_policy(
            remote_execution=request.remote_execution, has_connection_resources=has_oauth,
        )
        return self._allow_decision()

    def check_attempt(
        self, *, record: AdmissionRecord, manifest: RevisionManifest,
        operations: tuple[PinnedOperationBinding, ...], resources: tuple[PinnedResourceRef, ...],
        coordinator_keys: tuple[str, ...] = (),
        operation_placements: Mapping[str, ExecutionPlacement] | None = None,
        remote_target: bool = False,
    ) -> PolicyDecision:
        """Re-evaluate AdmissionPolicy JIT at AttemptToken minting against persisted records."""
        ns_rules = self._effective_namespace_issuers()
        iso_rules = self._host_port_isolation_rules()
        for coord_key in coordinator_keys or (manifest.coordinator_key,):
            self._check_coordinator_key(coord_key, ns_rules=ns_rules, placement=record.placement)
        effective_remote = record.remote_execution or remote_target or (
            record.placement is ExecutionPlacement.SANDBOXED
        )
        self._check_remote_connection_policy(
            remote_execution=effective_remote, has_connection_resources=bool(record.grants),
        )
        self._check_runtime_bindings(
            manifest=manifest, operations=operations, resources=resources,
            placement=record.placement, ns_rules=ns_rules, iso_rules=iso_rules,
            operation_placements=operation_placements,
        )
        return self._allow_decision()


def default_policy_presets() -> tuple[PolicyPreset, ...]:
    """Baseline constitutional PolicyPresets enforcing sandboxed mediation containment."""
    return (RequireSandboxedMediation(deny_privileged_host_ports=True),)
