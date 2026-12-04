"""Receiver-local network transport settings and SubprocessRunner @host_port."""

from collections.abc import Mapping, Sequence
from typing import Protocol

from pydantic import Field

from lumora.sdk import HostLifetime, SdkModel, host_port

_ALLOWED_NETWORK_ENV = frozenset(
    {
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)


def network_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Keep approved proxy/TLS transport without inheriting application authority."""
    return {name: value for name, value in source.items() if name in _ALLOWED_NETWORK_ENV}


class SubprocessResult(SdkModel):
    """Portable result returned by an attempt-scoped SubprocessRunner @host_port."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_ms: int = Field(default=0, ge=0)


@host_port("lumora.host.subprocess@1", lifetime=HostLifetime.ATTEMPT, title="Subprocess Runner")
class SubprocessRunner(Protocol):
    """Attempt-scoped @host_port executing bounded argv commands without shell interpolation."""

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        stdin: bytes | None = None,
    ) -> SubprocessResult: ...
