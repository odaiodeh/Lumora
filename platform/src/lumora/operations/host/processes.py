"""Receiver-local network transport settings and argv-only LocalSubprocessRunner adapter."""

import asyncio
import os
import signal
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from lumora.sdk import SubprocessResult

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
_BASE_SAFE_ENV = frozenset({"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"})
_READ_CHUNK_BYTES = 16_384


def network_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Keep approved proxy/TLS transport without inheriting application authority."""
    return {name: value for name, value in source.items() if name in _ALLOWED_NETWORK_ENV}


async def _read_bounded(stream: asyncio.StreamReader | None, limit: int) -> bytes:
    if stream is None:
        return b""
    buf = bytearray()
    while True:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        remaining = limit - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
    return bytes(buf)


def _terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError, OSError:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


class LocalSubprocessRunner:
    """Attempt-scoped SubprocessRunner executing argv lists with bounded I/O & group kill."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        default_timeout_seconds: float = 60.0,
        max_output_bytes: int = 1_048_576,
    ) -> None:
        if workspace_root is not None and not workspace_root.is_absolute():
            raise ValueError("workspace_root must be absolute")
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds must be positive")
        if max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")
        self._workspace_root = workspace_root
        self._default_timeout = default_timeout_seconds
        self._max_output_bytes = max_output_bytes

    def _resolve_cwd(self, cwd: str | None) -> str | None:
        if self._workspace_root is None:
            return cwd
        root = self._workspace_root.resolve()
        if cwd is None:
            return str(root)
        candidate = (root / cwd).resolve() if not Path(cwd).is_absolute() else Path(cwd).resolve()
        if candidate != root and root not in candidate.parents:
            raise PermissionError("Subprocess working directory escapes workspace root")
        return str(candidate)

    async def _write_stdin(
        self,
        proc: asyncio.subprocess.Process,
        stdin: bytes | None,
    ) -> None:
        if stdin is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
        except BrokenPipeError, ConnectionResetError:
            pass
        finally:
            proc.stdin.close()

    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        stdin: bytes | None = None,
    ) -> SubprocessResult:
        cmd = tuple(str(arg) for arg in argv)
        if not cmd or not cmd[0].strip():
            raise ValueError("Subprocess argv must contain a non-empty executable")
        resolved_cwd = self._resolve_cwd(cwd)
        timeout = self._default_timeout if timeout_seconds is None else float(timeout_seconds)
        if timeout <= 0:
            raise ValueError("timeout_seconds must be positive")

        merged_env = {k: v for k, v in os.environ.items() if k in _BASE_SAFE_ENV}
        merged_env.update(network_environment(os.environ))
        if env:
            merged_env.update({str(k): str(v) for k, v in env.items()})

        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=resolved_cwd,
            env=merged_env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        out_task = asyncio.create_task(_read_bounded(proc.stdout, self._max_output_bytes))
        err_task = asyncio.create_task(_read_bounded(proc.stderr, self._max_output_bytes))
        in_task = asyncio.create_task(self._write_stdin(proc, stdin))

        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.gather(in_task, out_task, err_task, proc.wait()),
                timeout=timeout,
            )
            raw_out, raw_err = out_task.result(), err_task.result()
        except TimeoutError:
            timed_out = True
            _terminate_process_group(proc)
            for task in (in_task, out_task, err_task):
                task.cancel()
            await asyncio.gather(in_task, out_task, err_task, return_exceptions=True)
            await proc.wait()
            raw_out, raw_err = b"", b""
        except asyncio.CancelledError:
            _terminate_process_group(proc)
            for task in (in_task, out_task, err_task):
                task.cancel()
            await asyncio.gather(in_task, out_task, err_task, return_exceptions=True)
            await proc.wait()
            raise

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        exit_code = -1 if proc.returncode is None else int(proc.returncode)
        return SubprocessResult(
            exit_code=exit_code,
            stdout=raw_out.decode("utf-8", errors="replace"),
            stderr=raw_err.decode("utf-8", errors="replace"),
            timed_out=timed_out,
            duration_ms=duration_ms,
        )


__all__ = [
    "LocalSubprocessRunner",
    "network_environment",
]
