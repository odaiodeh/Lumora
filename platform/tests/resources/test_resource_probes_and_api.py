"""Tests for live Resource .probe() teardown/redaction/deadlines and production create_app API."""

import asyncio
from typing import Protocol
from uuid import UUID

import httpx
import pytest
from fastapi import Request
from pydantic import BaseModel, ConfigDict, SecretStr

from lumora.api.app import create_app
from lumora.bootstrap.v4 import compose_v4_resources
from lumora.catalog import Catalog
from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.resources.adapters.secret_cipher import FernetSecretCipher
from lumora.resources.errors import (
    ResourceProbeUnsupportedError,
    ResourceValidationError,
)
from lumora.resources.library import ResourceLibraryService
from lumora.resources.probe import ResourceProbeService
from lumora.resources.secrets import (
    EphemeralSecretCipher,
    rehydrate_config,
    restore_unchanged_secrets,
    seal_tier2_config,
)
from lumora.resources.store import InMemoryResourceStore
from lumora.sdk import (
    ConnectionTokenPort,
    Plugin,
    PrincipalMode,
    ProbeResult,
    ProbeStatus,
    Ref,
    get_host_port_metadata,
    port,
    resource_type,
)
from lumora.services.identity.domain import Identity


@port("probe.dep@1")
class ProbeDepPort(Protocol):
    def tag(self) -> str: ...


@port("probe.svc@1")
class ProbeSvcPort(Protocol):
    def ok(self) -> bool: ...


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "failure", "timeout", "cancel", "slow_dep_timeout"])
async def test_probe_closes_dependencies_in_lifo_redacts_dag_secrets_and_enforces_deadline(
    mode: str,
):
    events: list[str] = []
    entered = asyncio.Event()

    class DepCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        secret_token: SecretStr

    class SvcCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        dep: Ref[ProbeDepPort]
        api_key: SecretStr
        nested_secrets: list[SecretStr] = []

    @resource_type("probe.dep_res@1", provides=ProbeDepPort, config=DepCfg)
    class DepRes:
        @staticmethod
        async def build(cfg: DepCfg):
            events.append("dep:open")
            if mode == "slow_dep_timeout":
                try:
                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    events.append("dep:build_cancelled")
                    raise

            class _Dep:
                def tag(self) -> str:
                    return cfg.secret_token.get_secret_value()

            try:
                yield _Dep()
            finally:
                events.append("dep:close")

    @resource_type("probe.svc_res@1", provides=ProbeSvcPort, config=SvcCfg)
    class SvcRes:
        @staticmethod
        async def build(cfg: SvcCfg, deps: dict) -> ProbeSvcPort:
            class _S:
                def ok(self) -> bool:
                    return True

            return _S()

        @staticmethod
        async def probe(cfg: SvcCfg, deps: dict) -> ProbeResult:
            entered.set()
            dep_secret = deps["dep"].tag()
            root_secret = cfg.api_key.get_secret_value()
            nested_secret = cfg.nested_secrets[0].get_secret_value() if cfg.nested_secrets else ""
            if mode == "failure":
                raise RuntimeError(f"Upstream rejected {root_secret} / {dep_secret}")
            if mode in ("timeout", "cancel"):
                await asyncio.Future()
            return ProbeResult(
                status=ProbeStatus.OK,
                message=f"Connected with root={root_secret} dep={dep_secret} list={nested_secret}",
                details={
                    "echo_root": root_secret,
                    "echo_dep": dep_secret,
                    "echo_list": [nested_secret],
                    dep_secret: "secret-in-key",
                },
            )

    class EmptyCfg(BaseModel):
        pass

    @resource_type("probe.no_probe_res@1", provides=ProbeSvcPort, config=EmptyCfg)
    class NoProbeRes:
        @staticmethod
        async def build(cfg: EmptyCfg) -> ProbeSvcPort:
            class _S:
                def ok(self) -> bool:
                    return True

            return _S()

    @resource_type("probe.malformed_res@1", provides=ProbeSvcPort, config=EmptyCfg)
    class MalformedProbeRes:
        @staticmethod
        async def build(cfg: EmptyCfg) -> ProbeSvcPort:
            class _S:
                def ok(self) -> bool:
                    return True

            return _S()

        @staticmethod
        async def probe(cfg: EmptyCfg):
            return {"not": "a ProbeResult"}

    catalog = Catalog()
    catalog.register_plugin(
        Plugin(
            key="probe.test",
            version="1.0.0",
            ports=(ProbeDepPort, ProbeSvcPort),
            resources=(DepRes, SvcRes, NoProbeRes, MalformedProbeRes),
        )
    )
    catalog.validate()

    store = InMemoryResourceStore()
    library = ResourceLibraryService(catalog, store)
    dep_rec = await library.create(
        "alice",
        type_key="probe.dep_res@1",
        name="Dep",
        config={"secret_token": "dep-super-secret-xyz"},
    )
    svc_rec = await library.create(
        "alice",
        type_key="probe.svc_res@1",
        name="Svc",
        config={
            "dep": str(dep_rec.resource_id),
            "api_key": "svc-super-secret-abc",
            "nested_secrets": ["list-super-secret-123"],
        },
    )
    no_probe_rec = await library.create(
        "alice",
        type_key="probe.no_probe_res@1",
        name="NoProbe",
        config={},
    )
    malformed_rec = await library.create(
        "alice",
        type_key="probe.malformed_res@1",
        name="Malformed",
        config={},
    )
    probe = ResourceProbeService(catalog, store, cipher=library.cipher)

    if mode == "success":
        result = await probe.probe_saved(svc_rec.resource_id, owner_id="alice")
        assert result.status is ProbeStatus.OK
        # Root, dependency, list secrets, AND secret dict keys MUST all be redacted!
        for secret in ("svc-super-secret-abc", "dep-super-secret-xyz", "list-super-secret-123"):
            assert secret not in result.message
            assert secret not in str(result.details)
        assert "[redacted]" in result.message
        assert "[redacted]" in result.details
        assert events == ["dep:open", "dep:close"]
    elif mode == "failure":
        result = await probe.probe_saved(svc_rec.resource_id, owner_id="alice")
        assert result.status is ProbeStatus.FAILED
        # Raw provider exception string is NOT forwarded verbatim.
        assert "svc-super-secret-abc" not in result.message
        assert "dep-super-secret-xyz" not in result.message
        assert "Upstream rejected" not in result.message
        assert "RuntimeError" in result.message
        assert events == ["dep:open", "dep:close"]
    elif mode == "timeout":
        result = await probe.probe_saved(
            svc_rec.resource_id, owner_id="alice", timeout_seconds=0.05
        )
        assert result.status is ProbeStatus.FAILED
        assert "timed out" in result.message.lower()
        assert events == ["dep:open", "dep:close"]
    elif mode == "slow_dep_timeout":
        result = await probe.probe_saved(
            svc_rec.resource_id, owner_id="alice", timeout_seconds=0.03
        )
        assert result.status is ProbeStatus.FAILED
        assert "timed out" in result.message.lower()
        assert events == ["dep:open", "dep:build_cancelled"]
    else:
        task = asyncio.create_task(probe.probe_saved(svc_rec.resource_id, owner_id="alice"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["dep:open", "dep:close"]

    with pytest.raises(ResourceProbeUnsupportedError):
        await probe.probe_saved(no_probe_rec.resource_id, owner_id="alice")

    with pytest.raises(ResourceValidationError, match="expected ProbeResult"):
        await probe.probe_saved(malformed_rec.resource_id, owner_id="alice")


@pytest.mark.asyncio
async def test_production_create_app_v4_resources_crud_secrets_probe_and_two_owner_auth():
    """Exercise REAL production create_app OpenAPI, CRUD, ?provides=, secrets, probe, and auth."""
    seen_outbound_headers: list[dict[str, str]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        seen_outbound_headers.append(dict(request.headers))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-5"}]})
        return httpx.Response(404)

    async def authenticate(request: Request) -> Identity:
        user = request.headers.get("x-test-user")
        team = request.headers.get("x-test-team")
        if team:
            return Identity.team(team)
        if not user:
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="Authentication required")
        return Identity.user(user)

    async with compose_v4_resources(
        encryption_key="production-test-secret-key",
        destination_policy=DestinationPolicy(allowed_hosts=frozenset({"api.openai.com"})),
        http_transport=httpx.MockTransport(mock_handler),
    ) as v4:
        app = create_app(
            authenticate=authenticate,
            catalog=v4.catalog,
            resources=v4.library,
            resource_probe=v4.probe,
            host_ports=v4.host_ports,
        )

        # Verify production OpenAPI exposes v4 ?provides= and probe routes!
        openapi = app.openapi()
        list_params = {
            p["name"] for p in openapi["paths"]["/api/resources"]["get"].get("parameters", ())
        }
        assert "provides" in list_params
        assert "/api/resources/types" in openapi["paths"]
        assert "/api/resources/probe" in openapi["paths"]
        assert "/api/resources/{resource_id}/probe" in openapi["paths"]

        alice_headers = {"x-test-user": "alice"}
        bob_headers = {"x-test-user": "bob"}
        synthetic_token = "sk-synthetic-live-token-987654"
        synthetic_extra = "tenant-synthetic-secret-4321"

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Unauthenticated fails closed with 401.
            assert (await client.get("/api/resources")).status_code == 401

            # Create static header auth (HttpAuth) and static bearer auth (BearerAuth < HttpAuth).
            r_hdr = await client.post(
                "/api/resources",
                headers=alice_headers,
                json={
                    "type": "auth.static_headers@1",
                    "name": "API Key Header",
                    "config": {"headers": {"X-Api-Key": "header-secret-111"}},
                },
            )
            assert r_hdr.status_code == 201, r_hdr.text
            assert "header-secret-111" not in r_hdr.text
            assert r_hdr.json()["has_secrets"] is True
            hdr_id = r_hdr.json()["resource_id"]

            r_bearer = await client.post(
                "/api/resources",
                headers=alice_headers,
                json={
                    "type": "auth.static_bearer@1",
                    "name": "OpenAI Key",
                    "config": {
                        "token": synthetic_token,
                        "extra_headers": {"X-Tenant-Auth": synthetic_extra},
                    },
                },
            )
            assert r_bearer.status_code == 201, r_bearer.text
            assert synthetic_token not in r_bearer.text
            assert synthetic_extra not in r_bearer.text
            assert r_bearer.json()["has_secrets"] is True
            bearer_id = r_bearer.json()["resource_id"]

            # GET and LIST MUST NEVER expose submitted credentials.
            got_bearer = await client.get(f"/api/resources/{bearer_id}", headers=alice_headers)
            assert got_bearer.status_code == 200
            assert synthetic_token not in got_bearer.text
            assert synthetic_extra not in got_bearer.text

            # Rename via PUT using GET's redacted config MUST preserve the real secret!
            renamed = await client.put(
                f"/api/resources/{bearer_id}",
                headers=alice_headers,
                json={
                    "name": "OpenAI Key Renamed",
                    "config": got_bearer.json()["config"],
                    "expected_version": 1,
                },
            )
            assert renamed.status_code == 200, renamed.text
            assert renamed.json()["name"] == "OpenAI Key Renamed"
            assert synthetic_token not in renamed.text

            # User vs Team with the SAME id ("alice") MUST be strictly isolated!
            team_alice_headers = {"x-test-team": "alice"}
            assert (
                await client.get(f"/api/resources/{bearer_id}", headers=team_alice_headers)
            ).status_code == 403
            team_list = await client.get("/api/resources", headers=team_alice_headers)
            assert team_list.status_code == 200 and team_list.json()["total"] == 0

            # Creating a new resource with literal '[redacted]' as secret MUST fail with 422!
            bad_placeholder = await client.post(
                "/api/resources",
                headers=alice_headers,
                json={
                    "type": "auth.static_bearer@1",
                    "name": "Literal Redacted",
                    "config": {"token": "[redacted]"},
                },
            )
            assert bad_placeholder.status_code == 422

            # ?provides=lumora.http_auth@1 returns BOTH (nominal subtype discovery!).
            q_http = await client.get(
                "/api/resources",
                headers=alice_headers,
                params={"provides": "lumora.http_auth@1"},
            )
            assert q_http.status_code == 200
            assert synthetic_token not in q_http.text
            assert {r["resource_id"] for r in q_http.json()["resources"]} == {hdr_id, bearer_id}

            # ?provides=lumora.bearer_auth@1 returns ONLY bearer.
            q_bearer = await client.get(
                "/api/resources",
                headers=alice_headers,
                params={"provides": "lumora.bearer_auth@1"},
            )
            assert [r["resource_id"] for r in q_bearer.json()["resources"]] == [bearer_id]

            # Create OpenAI resource referencing bearer auth and probe it live!
            r_openai = await client.post(
                "/api/resources",
                headers=alice_headers,
                json={
                    "type": "openai.chat@1",
                    "name": "GPT-5",
                    "config": {"auth": bearer_id, "model": "gpt-5"},
                },
            )
            assert r_openai.status_code == 201, r_openai.text
            openai_id = r_openai.json()["resource_id"]

            p_resp = await client.post(
                f"/api/resources/{openai_id}/probe",
                headers=alice_headers,
            )
            assert p_resp.status_code == 200, p_resp.text
            assert p_resp.json()["status"] == "ok"
            assert p_resp.json()["details"]["model_count"] == 1
            assert synthetic_token not in p_resp.text
            assert synthetic_extra not in p_resp.text

            # Confirm outbound HTTP transport ACTUALLY received the unsealed synthetic credentials!
            assert len(seen_outbound_headers) == 1
            sent = {k.lower(): v for k, v in seen_outbound_headers[0].items()}
            assert sent["authorization"] == f"Bearer {synthetic_token}"
            assert sent["x-tenant-auth"] == synthetic_extra

            # Two-owner auth: Bob cannot read, update, delete, probe, or link Alice's resources!
            assert (
                await client.get(f"/api/resources/{bearer_id}", headers=bob_headers)
            ).status_code == 403
            assert (
                await client.post(f"/api/resources/{openai_id}/probe", headers=bob_headers)
            ).status_code == 403
            assert (
                await client.put(
                    f"/api/resources/{openai_id}",
                    headers=bob_headers,
                    json={"config": {"auth": bearer_id, "model": "gpt-5"}},
                )
            ).status_code == 403
            assert (
                await client.delete(f"/api/resources/{openai_id}", headers=bob_headers)
            ).status_code == 403
            bob_cross_link = await client.post(
                "/api/resources",
                headers=bob_headers,
                json={
                    "type": "openai.chat@1",
                    "name": "Stolen Auth",
                    "config": {"auth": bearer_id, "model": "gpt-5"},
                },
            )
            assert bob_cross_link.status_code == 403
            bob_cross_probe = await client.post(
                "/api/resources/probe",
                headers=bob_headers,
                json={
                    "type": "openai.chat@1",
                    "config": {"auth": bearer_id, "model": "gpt-5"},
                },
            )
            assert bob_cross_probe.status_code == 403

            # Stale expected_version PUT returns 409 Conflict.
            stale_put = await client.put(
                f"/api/resources/{openai_id}",
                headers=alice_headers,
                json={
                    "config": {"auth": bearer_id, "model": "gpt-5-mini"},
                    "expected_version": 99,
                },
            )
            assert stale_put.status_code == 409

            # Validation error MUST NOT echo submitted secret values!
            bad_auth = await client.post(
                "/api/resources",
                headers=alice_headers,
                json={
                    "type": "auth.static_bearer@1",
                    "name": "Bad Auth",
                    "config": {
                        "token": "do-not-echo-this-secret-value",
                        "principal_mode": "caller",
                    },
                },
            )
            assert bad_auth.status_code == 422
            assert "do-not-echo-this-secret-value" not in bad_auth.text

            # Destination confinement blocks inline probe to unauthorized host with 403!
            ssrf_probe = await client.post(
                "/api/resources/probe",
                headers=alice_headers,
                json={
                    "type": "openai.chat@1",
                    "config": {
                        "auth": bearer_id,
                        "base_url": "http://169.254.169.254/latest/meta-data",
                        "model": "gpt-5",
                    },
                },
            )
            assert ssrf_probe.status_code == 403

            # Cannot delete bearer while referenced by openai (409).
            assert (
                await client.delete(f"/api/resources/{bearer_id}", headers=alice_headers)
            ).status_code == 409

            # Unknown UUID returns 404.
            assert (
                await client.get(f"/api/resources/{UUID(int=0)}", headers=alice_headers)
            ).status_code == 404

            # GET /api/resources/types?provides=lumora.chat_model@1 lists all 3 chat providers.
            types_resp = await client.get(
                "/api/resources/types",
                headers=alice_headers,
                params={"provides": "lumora.chat_model@1"},
            )
            assert types_resp.status_code == 200
            assert {t["key"] for t in types_resp.json()} == {
                "openai.chat@1",
                "openai_compatible.chat@1",
                "gemini.chat@1",
            }


@pytest.mark.asyncio
async def test_tier2_secret_sealing_preserves_scalars_cipher_errors_and_probe_binds_resource_id():
    # 1. Tier-2 sealing preserves benign scalars & URLs, and round-trips typed secrets as int.
    schema = {
        "type": "object",
        "properties": {
            "max_tokens": {"type": "integer"},
            "token_url": {"type": "string"},
            "enable_token_cache": {"type": "boolean"},
            "pin_code": {"type": "integer", "x-lumora-secret": True},
        },
    }
    cipher = EphemeralSecretCipher()
    wire, sealed = seal_tier2_config(
        {
            "max_tokens": 4096,
            "token_url": "https://auth.example/token",
            "enable_token_cache": True,
            "pin_code": 9876,
        },
        schema,
        cipher,
    )
    assert wire == {
        "max_tokens": 4096,
        "token_url": "https://auth.example/token",
        "enable_token_cache": True,
        "pin_code": "[redacted]",
    }
    assert set(sealed) == {"/pin_code"}
    restored = restore_unchanged_secrets(wire, sealed, cipher)
    assert restored["pin_code"] == 9876 and type(restored["pin_code"]) is int
    rehydrated, secrets_found = rehydrate_config(wire, sealed, cipher)
    assert rehydrated["pin_code"] == 9876 and type(rehydrated["pin_code"]) is int
    assert "9876" in secrets_found
    with pytest.raises(ResourceValidationError):
        rehydrate_config({}, sealed, cipher)
    with pytest.raises(ResourceValidationError):
        FernetSecretCipher().decrypt("not-a-valid-fernet-token")

    # 2. ResourceProbeService.probe_saved binds ConnectionTokenPort to saved resource_id.
    seen_resource_ids: list[UUID | None] = []

    class _FakeTokenPort:
        async def get_bearer_token(
            self,
            *,
            provider_key: str,
            principal_mode: PrincipalMode,
            required_scopes: tuple[str, ...] = (),
            connection_id: UUID | None = None,
            resource_id: UUID | None = None,
        ) -> str:
            del provider_key, principal_mode, required_scopes, connection_id
            seen_resource_ids.append(resource_id)
            return "tok"

    class _AuthCfg(BaseModel):
        model_config = ConfigDict(extra="forbid")
        label: str = "x"

    @resource_type(
        "probe.oauth_bound@1",
        provides=ProbeSvcPort,
        config=_AuthCfg,
        host_ports=(ConnectionTokenPort,),
    )
    class _OAuthBoundRes:
        @staticmethod
        def build(cfg: _AuthCfg, *, connection_tokens: ConnectionTokenPort):
            del cfg, connection_tokens
            return object()

        @staticmethod
        async def probe(cfg: _AuthCfg, *, connection_tokens: ConnectionTokenPort) -> ProbeResult:
            del cfg
            await connection_tokens.get_bearer_token(
                provider_key="jira", principal_mode=PrincipalMode.OWNER
            )
            return ProbeResult(status=ProbeStatus.OK, message="bound")

    cat = Catalog()
    cat.register_plugin(
        Plugin(
            key="probe.bound", version="1.0.0", ports=(ProbeSvcPort,), resources=(_OAuthBoundRes,)
        )
    )
    cat.validate()
    store = InMemoryResourceStore()
    lib = ResourceLibraryService(cat, store)
    saved = await lib.create(
        owner_id="user:alice", type_key="probe.oauth_bound@1", name="a1", config={}
    )
    probe_svc = ResourceProbeService(cat, store)
    res = await probe_svc.probe_saved(
        saved.resource_id,
        owner_id="user:alice",
        host_ports={get_host_port_metadata(ConnectionTokenPort).key: _FakeTokenPort()},
    )
    assert res.status is ProbeStatus.OK
    assert seen_resource_ids == [saved.resource_id]
