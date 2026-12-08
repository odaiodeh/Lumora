"""Own one isolated Zero-Vault OpenShell workspace using mTLS certificate-authenticated clients."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from openshell import SandboxClient, TlsConfig, WorkspaceClient
from runengine.invocation.config import (
    LandlockCompatibility,
    OpenShellFilesystemPolicy,
    OpenShellLandlockPolicy,
    OpenShellNetworkBinary,
    OpenShellNetworkEndpoint,
    OpenShellNetworkRule,
    OpenShellPolicy,
    OpenShellProcessPolicy,
    OpenShellRunnerConfig,
    OpenShellTLSConfig,
)

from lumora.async_work import await_owned
from support.deployment_backend import DeploymentBackend, NetworkEndpoint

DEFAULT_OPENSHELL_PYTHON_BINARIES = (
    "/sandbox/.venv/bin/python",
    "/sandbox/.venv/bin/python3",
    "/sandbox/.uv/python/cpython-3.14.3-linux-aarch64-gnu/bin/python3.14",
    "/usr/local/bin/python3.14",
)


def build_openshell_policy(endpoints: tuple[NetworkEndpoint, ...] = ()) -> OpenShellPolicy:
    """Build a Zero-Vault OpenShellPolicy allowing ONLY declared Control Plane endpoints."""
    network_policies: dict[str, OpenShellNetworkRule] = {}
    for index, endpoint in enumerate(endpoints):
        binaries = endpoint.binaries or DEFAULT_OPENSHELL_PYTHON_BINARIES
        network_policies[f"control_plane_{index}"] = OpenShellNetworkRule(
            name=f"control-plane-{index}",
            endpoints=[OpenShellNetworkEndpoint(host=endpoint.host, port=endpoint.port)],
            binaries=[OpenShellNetworkBinary(path=path) for path in binaries],
        )
    return OpenShellPolicy(
        version=1,
        filesystem_policy=OpenShellFilesystemPolicy(
            include_workdir=True,
            read_only=["/usr", "/lib", "/proc", "/dev/urandom", "/app", "/etc", "/var/log", "/opt"],
            read_write=["/sandbox", "/tmp", "/dev/null"],
        ),
        landlock=OpenShellLandlockPolicy(compatibility=LandlockCompatibility.BEST_EFFORT),
        process=OpenShellProcessPolicy(run_as_user="sandbox", run_as_group="sandbox"),
        network_policies=network_policies,
    )


@asynccontextmanager
async def backend() -> AsyncIterator[DeploymentBackend]:
    pki = Path(os.environ["LUMORA_TEST_OPENSHELL_PKI"]).resolve()
    endpoint, image = (
        os.environ[name]
        for name in ("LUMORA_TEST_OPENSHELL_ENDPOINT", "LUMORA_TEST_OPENSHELL_IMAGE")
    )
    workspace = "lumora-" + uuid4().hex[:12]
    paths = {
        "ca_path": str(pki / "ca.crt"),
        "cert_path": str(pki / "client.crt"),
        "key_path": str(pki / "client.key"),
    }
    connection = SandboxClient(
        endpoint, tls=TlsConfig(**{key: Path(value) for key, value in paths.items()})
    )
    workspaces = WorkspaceClient.from_sandbox_client(connection)
    created = False
    try:
        await asyncio.to_thread(connection.health)
        await asyncio.to_thread(workspaces.create, workspace)
        created = True

        async def assert_clean() -> None:
            async with asyncio.timeout(30):
                while await asyncio.to_thread(connection.list, workspace=workspace):
                    await asyncio.sleep(0.2)

        environment = {
            "PATH": "/sandbox/.venv/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONPATH": "/opt/test-fixtures",
        }
        base_target = OpenShellRunnerConfig(
            endpoint=endpoint,
            image=image,
            workspace=workspace,
            tls=OpenShellTLSConfig(**paths),
            timeout_seconds=90,
            sandbox_ready_timeout=90,
            env=environment,
        )

        @asynccontextmanager
        async def configured(
            endpoints: tuple[NetworkEndpoint, ...],
        ) -> AsyncIterator[OpenShellRunnerConfig]:
            yield base_target.model_copy(update={"policy": build_openshell_policy(endpoints)})

        yield DeploymentBackend("openshell", base_target, assert_clean, configured)
    finally:

        async def close() -> None:
            try:
                if created:
                    remaining = await asyncio.to_thread(connection.list, workspace=workspace)
                    for sandbox in remaining:
                        await asyncio.to_thread(
                            connection.delete, sandbox.name, workspace=workspace
                        )
                    await assert_clean()
                    await asyncio.to_thread(workspaces.delete, workspace)
            finally:
                await asyncio.to_thread(connection.close)

        await await_owned(close())
