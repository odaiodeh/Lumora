"""Shared v4 integration fixtures for Mongo, Redis, and Control Plane HTTP suites."""

import os

import pytest
from cryptography.fernet import Fernet
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import ProcessRunnerConfig, ThreadRunnerConfig
from support.databases import isolated_mongo

from lumora.bootstrap.settings.platform_settings import (
    AuthenticationKind,
    PlatformSettings,
    StorageKind,
)

DEFAULT_MONGO_URI = "mongodb://127.0.0.1:27017"
DEFAULT_REDIS_URI = "redis://127.0.0.1:6379"


@pytest.fixture
async def mongo_database():
    """Yield an isolated temporary MongoDB database dropped automatically after each test."""
    uri = os.environ.get("LUMORA_TEST_MONGO_URI", DEFAULT_MONGO_URI)
    async with isolated_mongo(uri) as database:
        yield database


@pytest.fixture
def redis_uri() -> str:
    """Return the configured local Redis URI for real Redis integration tests."""
    return os.environ.get("LUMORA_TEST_REDIS_URI", DEFAULT_REDIS_URI)


@pytest.fixture
def secret_settings(mongo_database, monkeypatch: pytest.MonkeyPatch) -> PlatformSettings:
    """Build v4 PlatformSettings wired to the isolated MongoDB database with a fresh Fernet key."""
    mongo_uri = os.environ.get("LUMORA_TEST_MONGO_URI", DEFAULT_MONGO_URI)
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("LUMORA_MONGO_URI", mongo_uri)
    monkeypatch.setenv("LUMORA_MONGO_DATABASE", mongo_database.name)
    monkeypatch.setenv("LUMORA_CREDENTIAL_ENCRYPTION_KEY", key)
    return PlatformSettings(
        host=LocalHostConfig(),
        storage=StorageKind.MONGO,
        authentication=AuthenticationKind.DEVELOPMENT,
        development_user="owner",
        execution_profiles={
            "trusted-worker": ThreadRunnerConfig(),
            "local-process": ProcessRunnerConfig(max_workers=1),
        },
        default_execution_profile="trusted-worker",
    )
