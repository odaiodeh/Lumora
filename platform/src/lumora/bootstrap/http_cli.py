"""Native ASGI server and Temporal worker CLI commands for Lumora v4 Control Plane."""

import asyncio
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

import typer
import uvicorn
from runengine.adapters.coordination.config import LocalHostConfig, TemporalHostConfig
from runengine.adapters.coordination.temporal.worker import CoordinationWorker
from runengine.adapters.invocation.environment_store import SqliteEnvironmentStore
from temporalio.client import Client

from lumora.bootstrap.settings.platform_settings import PlatformSettings
from lumora.bootstrap.worker import compose_worker
from lumora.bootstrap.worker_context import BoundWorkerExecutor

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)

_DEFAULT_WORKER_APP_MODULES = (
    "lumora.programs",
    "lumora.operations",
    "lumora.resources",
    "lumora.catalog",
    "lumora.sdk",
    "lumora.bootstrap",
    "lumora.executions",
    "plugins",
)


def _open_sqlite_environment_store(path: Path) -> SqliteEnvironmentStore:
    path.parent.mkdir(parents=True, exist_ok=True)
    return SqliteEnvironmentStore(path)


@app.callback()
def platform() -> None:
    """Lumora v4 program platform commands."""


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", envvar="LUMORA_BIND_HOST"),
    port: int = typer.Option(13457, min=1, max=65535, envvar="LUMORA_BIND_PORT"),
    workers: int = typer.Option(1, min=1, envvar="LUMORA_HTTP_WORKERS"),
) -> None:
    """Serve FastAPI Control Plane and AttemptGateway with lifespan-owned async services."""
    settings = PlatformSettings()
    if workers > 1 and isinstance(settings.host, LocalHostConfig):
        raise typer.BadParameter("Local coordination requires one HTTP worker")
    uvicorn.run(
        "lumora.bootstrap.asgi:create_app",
        factory=True,
        host=host,
        port=port,
        workers=workers,
    )


async def _run_temporal_worker(settings: PlatformSettings) -> None:
    if not isinstance(settings.host, TemporalHostConfig):
        raise typer.BadParameter(
            "Temporal worker requires LUMORA_HOST with runner_type='temporal'"
        )
    app_modules = tuple(
        dict.fromkeys((*_DEFAULT_WORKER_APP_MODULES, *settings.application_modules))
    )
    env_store_path = (
        settings.environment_store_path
        or Path(tempfile.gettempdir()) / "lumora-environments.sqlite"
    )
    env_store = await asyncio.to_thread(_open_sqlite_environment_store, env_store_path)
    async with AsyncExitStack() as stack:
        worker_services = await stack.enter_async_context(compose_worker(settings))
        infra_executor = BoundWorkerExecutor(worker_services)
        client = await Client.connect(
            settings.host.endpoint,
            namespace=settings.host.namespace,
        )
        owner = await stack.enter_async_context(
            CoordinationWorker(
                settings.host,
                executor=infra_executor,
                application_modules=app_modules,
                environment_store=env_store,
                envelope_provider=worker_services.envelope_provider,
                profile_resolver=worker_services.profile_resolver,
            )
        )
        worker = owner.create_worker(client)
        await worker.run()


@app.command()
def worker() -> None:
    """Run the Temporal CoordinationWorker wired to RE-09b envelopes & RE-11 profile resolver."""
    settings = PlatformSettings()
    asyncio.run(_run_temporal_worker(settings))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
