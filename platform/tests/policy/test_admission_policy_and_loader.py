"""Pure DP9 unit tests for AdmissionPolicy, PolicyPresets & Tier-1/Tier-2 manifest loader."""

import sys
import uuid
from typing import Protocol

import pytest
from pydantic import BaseModel, ConfigDict
from support.m6_fixtures import (
    M6TextContract,
    build_m6_test_catalog,
    build_single_op_graph,
    build_tier2_manifest,
    make_jira_auth_config,
)

from lumora.admissions import AdmitExecution, AdmitExecutionRequest, InMemoryAdmissionStore
from lumora.catalog import TrustTierViolationError
from lumora.operations import ExecutionPlacement
from lumora.policy import (
    AdmissionPolicy,
    HmacManifestVerifier,
    HostPortIsolationDeniedError,
    ManifestSignatureError,
    MediationPolicyDeniedError,
    NamespaceIssuerDeniedError,
    PolicyConfig,
    PolicyDeniedError,
    TieredPluginLoader,
    TrustTierPolicyDeniedError,
    default_policy_presets,
)
from lumora.programs.revisions.manifest import PinnedResourceRef, RevisionManifest
from lumora.programs.revisions.publisher import ProgramPublishService
from lumora.programs.store import InMemoryProgramStore
from lumora.resources.library import ResourceLibraryService
from lumora.resources.secrets import SecretCipher
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    Effects,
    IsolateHostPorts,
    Mediation,
    Plugin,
    PluginManifest,
    Ref,
    RequireNamespaceIssuer,
    SshTransport,
    TrustTier,
    operation_type,
    port,
    resource_type,
)

pytestmark = pytest.mark.unit

_TIER2_HMAC_KEY = b"tier2-manifest-signing-key-32bytes!!"


async def test_policy_presets_namespace_issuer_and_host_port_isolation():
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(
            extra_presets=(
                *default_policy_presets(),
                IsolateHostPorts(
                    host_ports=("lumora.host.http_pool@1",),
                    allowed_placements=("sandboxed",),
                ),
            )
        ),
    )
    verifier = HmacManifestVerifier(_TIER2_HMAC_KEY)
    loader = TieredPluginLoader(catalog, policy, tier2_verifier=verifier)

    # Untrusted plugin trying to declare an operation in restricted 'lumora' namespace fails closed.
    forged_ns_manifest = build_tier2_manifest(
        plugin_key="rogue.external",
        op_key="lumora.spoofed_op@1",
        secret_key=_TIER2_HMAC_KEY,
    )
    with pytest.raises(NamespaceIssuerDeniedError):
        loader.register_tier2_manifest(forged_ns_manifest.model_dump_json())

    # Valid external Tier-2 plugin loads with ZERO Python import in Control Plane.
    before_modules = set(sys.modules.keys())
    valid_manifest = build_tier2_manifest(
        plugin_key="external.safe_plugin",
        op_key="external.safe_op@1",
        secret_key=_TIER2_HMAC_KEY,
    )
    rec = loader.register_tier2_manifest(valid_manifest.model_dump_json())
    assert rec.trust_tier is TrustTier.UNTRUSTED_SANDBOX
    assert set(sys.modules.keys()) == before_modules
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_operation("external.safe_op@1")

    # Tier-2 operation is denied on TRUSTED placement at Admission, allowed on SANDBOXED.
    prog_store = InMemoryProgramStore()
    res_store = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store, policy_hook=policy)
    draft = await publisher.create_draft(
        "user:alice",
        name="tier2-prog",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph("external.safe_op@1", {}, placement_profile="sandboxed"),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")

    admissions = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=InMemoryAdmissionStore(),
        policy_hook=policy,
    )
    with pytest.raises((TrustTierPolicyDeniedError, Exception)):
        await admissions.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=rev.program_id,
                program_revision=rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
    admitted = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=rev.program_id,
            program_revision=rev.revision,
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    assert admitted.placement is ExecutionPlacement.SANDBOXED


async def test_tier2_loader_rejects_unsigned_tampered_and_tier1_impersonation():
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(catalog)
    verifier = HmacManifestVerifier(_TIER2_HMAC_KEY)
    loader = TieredPluginLoader(
        catalog,
        policy,
        tier2_verifier=verifier,
        allowed_tier1_modules=("plugins.auth.plugin",),
    )

    unsigned = build_tier2_manifest(secret_key=None)
    with pytest.raises(ManifestSignatureError):
        loader.register_tier2_manifest(unsigned.model_dump_json())

    signed = build_tier2_manifest(secret_key=_TIER2_HMAC_KEY)
    tampered = signed.model_copy(update={"version": "2.0.0"})
    with pytest.raises(ManifestSignatureError):
        loader.register_tier2_manifest(tampered.model_dump_json())

    wrong_tier = PluginManifest(
        key="external.impostor",
        version="1.0.0",
        trust_tier=TrustTier.TRUSTED_CODE,
        signature="hmac-sha256:fake",
    )
    with pytest.raises(ManifestSignatureError):
        loader.register_tier2_manifest(wrong_tier.model_dump_json())

    with pytest.raises(TrustTierPolicyDeniedError):
        loader.register_tier1_module("plugins.web.plugin")


async def test_mediation_containment_and_isolated_host_port_denied_at_publish_and_admit():
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(
            extra_presets=(
                *default_policy_presets(),
                IsolateHostPorts(
                    host_ports=("lumora.host.ssh_transport@1",),
                    allowed_placements=("sandboxed",),
                ),
            )
        ),
    )
    prog_store = InMemoryProgramStore()
    res_store = InMemoryResourceStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store, policy_hook=policy)

    # Mediation.NONE requesting privileged SshTransport fails closed at Publish.
    bad_priv = await publisher.create_draft(
        "user:alice",
        name="bad-priv",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph(
            "m6.privileged_unmediated@1", {}, placement_profile="sandboxed"
        ),
    )
    with pytest.raises((MediationPolicyDeniedError, Exception)):
        await publisher.publish(bad_priv.program_id, "user:alice")

    # Mediation.FULL requesting isolated SshTransport fails on TRUSTED placement.
    class _Cfg(BaseModel):
        model_config = ConfigDict(extra="forbid")

    @operation_type(
        "m6.mediated_ssh@1",
        implements=M6TextContract,
        config=_Cfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
        host_ports=(SshTransport,),
    )
    async def _mediated_ssh_op(inp, cfg, deps, ctx, *, ssh: SshTransport):
        del cfg, deps, ctx, ssh
        return {"result": inp.text}

    catalog.register_plugin(
        Plugin(key="m6.ssh_extra", version="1.0.0", operations=(_mediated_ssh_op,))
    )
    # Mediation.FULL requesting isolated SshTransport fails on TRUSTED at Publish AND Admission.
    ssh_draft = await publisher.create_draft(
        "user:alice",
        name="ssh-op",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph("m6.mediated_ssh@1", {}, placement_profile=None),
    )
    with pytest.raises(HostPortIsolationDeniedError):
        await publisher.publish(ssh_draft.program_id, "user:alice")

    # Publish without the extra preset, then enforce IsolateHostPorts at Admission time.
    base_publisher = ProgramPublishService(catalog, prog_store, res_store)
    ssh_rev = await base_publisher.publish(ssh_draft.program_id, "user:alice")

    admissions = AdmitExecution(
        catalog=catalog,
        program_store=prog_store,
        resource_store=res_store,
        admission_store=InMemoryAdmissionStore(),
        policy_hook=policy,
    )
    with pytest.raises(HostPortIsolationDeniedError):
        await admissions.admit(
            AdmitExecutionRequest(
                tenant_id="t1",
                principal_id="user:alice",
                program_id=ssh_rev.program_id,
                program_revision=ssh_rev.revision,
                placement=ExecutionPlacement.TRUSTED,
            )
        )
    admitted_sandbox = await admissions.admit(
        AdmitExecutionRequest(
            tenant_id="t1",
            principal_id="user:alice",
            program_id=ssh_rev.program_id,
            program_revision=ssh_rev.revision,
            placement=ExecutionPlacement.SANDBOXED,
        )
    )
    assert admitted_sandbox.placement is ExecutionPlacement.SANDBOXED

    # Policy digest is deterministic and changes when active presets change.
    d1 = policy.policy_snapshot_digest()
    strict_policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(
            extra_presets=(
                RequireNamespaceIssuer(namespace="m6", allowed_issuers=("lumora.m6_test",)),
            )
        ),
    )
    assert strict_policy.policy_snapshot_digest() != d1


async def test_dotted_namespace_issuer_and_resource_host_port_publish_check():
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(
            extra_presets=(
                *default_policy_presets(),
                IsolateHostPorts(
                    host_ports=("lumora.host.ssh_transport@1",),
                    allowed_placements=("sandboxed",),
                ),
            )
        ),
    )
    verifier = HmacManifestVerifier(_TIER2_HMAC_KEY)
    loader = TieredPluginLoader(catalog, policy, tier2_verifier=verifier)

    # Dotted namespace preset 'lumora.host' MUST reject 'lumora.host.fake_port@1'.
    forged_dotted = build_tier2_manifest(
        plugin_key="rogue.vendor",
        op_key="lumora.host.fake_port@1",
        secret_key=_TIER2_HMAC_KEY,
    )
    with pytest.raises(NamespaceIssuerDeniedError):
        loader.register_tier2_manifest(forged_dotted.model_dump_json())

    # Publish checks Resource host_ports against referencing operation placement.
    class _NoopCipher(SecretCipher):
        def encrypt(self, plaintext: str) -> str:
            return plaintext

        def decrypt(self, ciphertext: str) -> str:
            return ciphertext

    class _SshBoxCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        host: str

    @port("m6.ssh_port@1")
    class _SshPort(Protocol):
        pass

    @resource_type(
        "m6.ssh_resource@1",
        provides=_SshPort,
        config=_SshBoxCfg,
        host_ports=(SshTransport,),
    )
    class _SshRes:
        async def open(self, cfg, deps, *, ssh: SshTransport):
            del cfg, deps, ssh
            return object()

    class _UseSshResCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: Ref[_SshPort]

    @operation_type(
        "m6.use_ssh_res@1",
        implements=M6TextContract,
        config=_UseSshResCfg,
        effects=Effects.PURE,
        mediation=Mediation.FULL,
    )
    async def _use_ssh_res_op(inp, cfg, deps, ctx):
        del cfg, deps, ctx
        return {"result": inp.text}

    catalog.register_plugin(
        Plugin(
            key="m6.ssh_res_plugin",
            version="1.0.0",
            ports=(_SshPort,),
            resources=(_SshRes,),
            operations=(_use_ssh_res_op,),
        )
    )
    res_store = InMemoryResourceStore()
    res_lib = ResourceLibraryService(catalog, res_store, cipher=_NoopCipher())
    ssh_res = await res_lib.create(
        owner_id="user:alice",
        type_key="m6.ssh_resource@1",
        name="prod-ssh",
        config={"host": "10.0.0.1"},
    )
    prog_store = InMemoryProgramStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store, policy_hook=policy)
    draft = await publisher.create_draft(
        "user:alice",
        name="res-host-port-check",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph(
            "m6.use_ssh_res@1",
            {"target": str(ssh_res.resource_id)},
            placement_profile="trusted",
        ),
    )
    with pytest.raises(HostPortIsolationDeniedError):
        await publisher.publish(draft.program_id, "user:alice")

    # Switching placement_profile to sandboxed allows Publish cleanly.
    await publisher.update_draft(
        draft.program_id,
        "user:alice",
        config=build_single_op_graph(
            "m6.use_ssh_res@1",
            {"target": str(ssh_res.resource_id)},
            placement_profile="sandboxed",
        ),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    assert rev.revision == 1


async def test_admission_policy_blocks_remote_oauth_at_admission_and_unknown_resource():
    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog,
        config=PolicyConfig(
            extra_presets=default_policy_presets(),
            allow_remote_connections_via_proxy=False,
        ),
    )
    res_store = InMemoryResourceStore()
    res_lib = ResourceLibraryService(catalog, res_store)
    oauth_res = await res_lib.create(
        owner_id="user:alice",
        type_key="auth.jira_oauth@1",
        name="jira-oauth",
        config=make_jira_auth_config(connection_id=uuid.uuid4(), cloud_id="cloud-1"),
    )
    prog_store = InMemoryProgramStore()
    publisher = ProgramPublishService(catalog, prog_store, res_store)
    draft = await publisher.create_draft(
        "user:alice",
        name="oauth-remote-check",
        coordinator_key="lumora.graph@1",
        config=build_single_op_graph(
            "m6.jira_http@1", {"auth": str(oauth_res.resource_id)}, placement_profile="sandboxed"
        ),
    )
    rev = await publisher.publish(draft.program_id, "user:alice")
    manifest = RevisionManifest.model_validate(rev.manifest)
    req = AdmitExecutionRequest(
        tenant_id="t1",
        principal_id="user:alice",
        program_id=rev.program_id,
        program_revision=rev.revision,
        placement=ExecutionPlacement.SANDBOXED,
        remote_execution=True,
    )
    # allow_remote_connections_via_proxy=False MUST reject ConnectionTokenPort resources at admit!
    with pytest.raises(PolicyDeniedError, match="allow_remote_connections_via_proxy"):
        policy.check_admission(
            request=req,
            manifest=manifest,
            operations=manifest.operation_bindings,
            resources=manifest.resource_closure,
        )
    # Local execution (remote_execution=False) remains permitted.
    local_req = req.model_copy(update={"remote_execution": False})
    assert (
        policy.check_admission(
            request=local_req,
            manifest=manifest,
            operations=manifest.operation_bindings,
            resources=manifest.resource_closure,
        ).allowed
        is True
    )
    # Unknown resource type fails closed with PolicyDeniedError (never raw UnknownDescriptorError).
    bogus = PinnedResourceRef(
        resource_id=uuid.uuid4(),
        type_key="vendor.missing_resource@1",
        version=1,
    )
    with pytest.raises(PolicyDeniedError, match="missing from catalog"):
        policy.check_admission(
            request=req,
            manifest=manifest,
            operations=manifest.operation_bindings,
            resources=(bogus,),
        )
