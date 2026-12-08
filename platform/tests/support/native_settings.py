"""Shared native signed-session settings; business fixtures add their own policies."""

import os

from cryptography.fernet import Fernet
from pydantic import SecretStr
from runengine.adapters.coordination.config import LocalHostConfig
from runengine.invocation.config import ProcessRunnerConfig, ThreadRunnerConfig

from lumora.bootstrap.settings.platform_settings import PlatformSettings


def session_settings(database: str, redis_uri: str) -> PlatformSettings:
    return PlatformSettings(
        host=LocalHostConfig(),
        storage="mongo",
        authentication="session",
        secret_key=SecretStr("native-cookie-fixture"),
        credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
        mongo_uri=SecretStr(os.environ.get("LUMORA_TEST_MONGO_URI", "mongodb://127.0.0.1:27017")),
        mongo_database=database,
        redis_uri=SecretStr(redis_uri),
        execution_profiles={
            "thread": ThreadRunnerConfig(),
            "process": ProcessRunnerConfig(max_workers=1),
        },
        default_execution_profile="thread",
        reconcile_interval=0.1,
    )
