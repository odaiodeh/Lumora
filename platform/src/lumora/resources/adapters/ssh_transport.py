"""DNS-pinned, destination-confined, sandbox-scoped SshTransport adapter (K-03, S-01)."""

import asyncio
import contextlib
import os
import shlex
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from lumora.resources.adapters.http_pool import DestinationPolicy
from lumora.sdk import SshCommandResult

_MAX_OUTPUT_BYTES = 256 * 1024

type SshExecRunner = Callable[
    [tuple[str, ...], float],
    Awaitable[SshCommandResult],
]


def _scrubbed_ssh_env() -> dict[str, str]:
    """Minimal environment containing only PATH/LANG/HOME to prevent secret env leakage."""
    env: dict[str, str] = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for key in ("LANG", "LC_ALL"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


async def _default_exec_runner(cmd: tuple[str, ...], timeout_seconds: float) -> SshCommandResult:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_scrubbed_ssh_env(),
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            stdout_bytes, stderr_bytes = await proc.communicate()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
            with contextlib.suppress(BaseException):
                await proc.wait()
        raise
    return SshCommandResult(
        exit_code=int(proc.returncode or 0),
        stdout=stdout_bytes[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"),
        stderr=stderr_bytes[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"),
    )


def _write_ephemeral_key(private_key: str) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="lumora-ssh-", suffix=".key")
    key_path = Path(raw_path)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (private_key.rstrip("\n") + "\n").encode("utf-8"))
    except BaseException:
        os.close(fd)
        key_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    return key_path


def _unlink_ephemeral_key(key_path: Path) -> None:
    try:
        key_path.unlink(missing_ok=True)
    except OSError:
        pass


class SubprocessSshTransport:
    """Bounded, DNS-pinned SshTransport implementing lumora.sdk.SshTransport.

    NOTE: Execution is fail-closed (`sandbox_enabled=False`) on the Control Plane and
    may only be enabled inside an isolated sandboxed worker container (OpenShell/K8s pod).
    """

    def __init__(
        self,
        *,
        destination_policy: DestinationPolicy | None = None,
        sandbox_enabled: bool = False,
        ssh_binary: str = "ssh",
        known_hosts_file: str | None = None,
        resolve_dns: bool = True,
        runner: SshExecRunner | None = None,
    ) -> None:
        self._destination_policy = destination_policy or DestinationPolicy()
        self._sandbox_enabled = sandbox_enabled
        self._ssh_binary = ssh_binary
        self._known_hosts_file = known_hosts_file
        self._resolve_dns = resolve_dns
        self._runner = runner or _default_exec_runner

    async def check_connectivity(
        self,
        host: str,
        port: int,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        pinned_target = (
            await self._destination_policy.check_host_port_async(
                host, port, resolve_dns=self._resolve_dns
            )
            or host
        )
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(timeout_seconds):
                _, writer = await asyncio.open_connection(pinned_target, port)
        finally:
            if writer is not None:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def execute(
        self,
        *,
        host: str,
        port: int,
        username: str,
        argv: tuple[str, ...],
        private_key: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> SshCommandResult:
        if not self._sandbox_enabled:
            raise PermissionError(
                "SSH command execution requires an isolated sandboxed execution host"
            )
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not argv or any(not isinstance(part, str) or not part for part in argv):
            raise ValueError("argv must contain non-empty string tokens")
        pinned_target = (
            await self._destination_policy.check_host_port_async(
                host, port, resolve_dns=self._resolve_dns
            )
            or host
        )

        key_path: Path | None = None
        try:
            cmd: list[str] = [
                self._ssh_binary,
                "-F",
                "/dev/null",
                "-o",
                "BatchMode=yes",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"HostKeyAlias={host}",
                "-o",
                "ForwardAgent=no",
                "-o",
                "ClearAllForwardings=yes",
                "-o",
                "PermitLocalCommand=no",
                "-o",
                f"ConnectTimeout={max(1, int(timeout_seconds))}",
                "-p",
                str(port),
            ]
            if self._known_hosts_file:
                cmd.extend(["-o", f"UserKnownHostsFile={self._known_hosts_file}"])
            if private_key:
                key_path = await asyncio.to_thread(_write_ephemeral_key, private_key)
                cmd.extend(["-i", str(key_path), "-o", "IdentitiesOnly=yes"])
            remote_command = shlex.join(argv)
            cmd.extend([f"{username}@{pinned_target}", "--", remote_command])
            return await self._runner(tuple(cmd), timeout_seconds)
        finally:
            if key_path is not None:
                await asyncio.to_thread(_unlink_ephemeral_key, key_path)
