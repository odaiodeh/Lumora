"""Integration tests for Ed25519 Tier-2 manifest signing & compose_platform AdmissionPolicy."""

import sys
import uuid

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import SecretStr
from pymongo import AsyncMongoClient
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import K8sRunnerConfig, ThreadRunnerConfig
from support.m6_fixtures import (
    build_m6_test_catalog,
    build_single_op_graph,
    build_tier2_manifest,
)

from lumora.api.app import create_app
from lumora.bootstrap.platform import compose_platform
from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)
from lumora.catalog import TrustTierViolationError
from lumora.policy import (
    AdmissionPolicy,
    ManifestSignatureError,
    PolicyConfig,
    TieredPluginLoader,
    default_policy_presets,
)
from lumora.policy.adapters import Ed25519ManifestVerifier, sign_manifest_ed25519
from lumora.sdk import TrustTier

pytestmark = pytest.mark.integration

MONGO_URI = "mongodb://127.0.0.1:27017"
REDIS_URI = "redis://127.0.0.1:6379/15"


def test_ed25519_tier2_manifest_loads_without_control_plane_python_import():
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    wrong_priv = Ed25519PrivateKey.generate()

    catalog = build_m6_test_catalog()
    policy = AdmissionPolicy(
        catalog, config=PolicyConfig(extra_presets=default_policy_presets())
    )
    verifier = Ed25519ManifestVerifier(pub)
    loader = TieredPluginLoader(catalog, policy, tier2_verifier=verifier)

    base_manifest = build_tier2_manifest(
        plugin_key="vendor.ed25519_demo",
        op_key="vendor.ed25519_op@1",
    )
    wrong_signed = sign_manifest_ed25519(base_manifest, private_key=wrong_priv)
    with pytest.raises(ManifestSignatureError):
        loader.register_tier2_manifest(wrong_signed.model_dump_json())

    before_modules = set(sys.modules.keys())
    valid_signed = sign_manifest_ed25519(base_manifest, private_key=priv)
    rec = loader.register_tier2_manifest(valid_signed.model_dump_json())
    assert rec.trust_tier is TrustTier.UNTRUSTED_SANDBOX
    assert set(sys.modules.keys()) == before_modules
    with pytest.raises(TrustTierViolationError):
        catalog.runtime_operation("vendor.ed25519_op@1")


async def test_compose_platform_enforces_admission_policy_via_http_publish_and_admit():
    mongo: AsyncMongoClient[dict[str, object]] = AsyncMongoClient(MONGO_URI)
    db_name = f"lumora_m6_policy_{uuid.uuid4().hex[:10]}"
    settings = PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MONGO,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="alice",
        mongo_uri=SecretStr(MONGO_URI),
        mongo_database=db_name,
        redis_url=SecretStr(REDIS_URI),
        credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
        attempt_token_signing_key=SecretStr("m6-policy-test-signing-key-32byte!"),
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "k8s-sandbox": K8sRunnerConfig(image="lumora-receiver:v4-m8"),
        },
    )
    try:
        async with compose_platform(settings) as services:
            app = create_app(
                authenticate=services.authenticate,
                catalog=services.catalog,
                resources=services.resources,
                resource_probe=services.resource_probe,
                programs=services.programs,
                program_publisher=services.program_publisher,
                occurrence_lookup=services.occurrence_lookup,
                oauth_apps=services.oauth_apps,
                connections=services.connections,
                credential_broker=services.credential_broker,
                budget_ledger=services.budget_ledger,
                budget_operator_access=services.budget_operator_access,
                admissions=services.admissions,
                subscriptions=services.subscriptions,
                policy=services.policy,
                attempt_gateway=services.attempt_gateway,
                envelope_provider=services.envelope_provider,
                host_ports=services.host_ports,
            )
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # codex.run@1 is a built-in Mediation.NONE operation: forced SANDBOXED!
                draft_resp = await client.post(
                    "/api/programs",
                    json={
                        "name": "codex-unmediated",
                        "coordinator_key": "lumora.graph@1",
                        "config": build_single_op_graph(
                            "codex.run@1", {}, placement_profile="trusted"
                        ),
                    },
                )
                assert draft_resp.status_code == 201, draft_resp.text
                prog_id = draft_resp.json()["program_id"]
                # Publishing Mediation.NONE with placement_profile='trusted' fails closed (403).
                bad_pub = await client.post(f"/api/programs/{prog_id}/publish")
                assert bad_pub.status_code == 403

                # Updating placement_profile='sandboxed' allows Publish.
                upd = await client.put(
                    f"/api/programs/{prog_id}",
                    json={
                        "config": build_single_op_graph(
                            "codex.run@1", {}, placement_profile="sandboxed"
                        )
                    },
                )
                assert upd.status_code == 200
                good_pub = await client.post(f"/api/programs/{prog_id}/publish")
                assert good_pub.status_code == 201, good_pub.text
                rev_num = good_pub.json()["revision"]

                # Admitting Mediation.NONE on TRUSTED placement fails closed (403).
                bad_admit = await client.post(
                    "/api/admissions",
                    json={
                        "program_id": prog_id,
                        "program_revision": rev_num,
                        "placement": "trusted",
                    },
                )
                assert bad_admit.status_code == 403

                # Admitting on SANDBOXED placement succeeds (201) and commits policy_digest.
                ok_admit = await client.post(
                    "/api/admissions",
                    json={
                        "program_id": prog_id,
                        "program_revision": rev_num,
                        "placement": "sandboxed",
                    },
                )
                assert ok_admit.status_code == 201, ok_admit.text
                assert len(ok_admit.json()["policy_digest"]) == 64
    finally:
        await mongo.drop_database(db_name)
        await mongo.close()
