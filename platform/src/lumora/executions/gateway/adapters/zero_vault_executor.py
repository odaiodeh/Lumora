"""Zero-Vault subprocess InvocationExecutor scrubbing vault env vars before RE-09 dispatch."""

import asyncio
import os
import sys
from contextlib import suppress

from runengine.core.enums import DispatchPhase, FailureOrigin
from runengine.core.failure import FailureDescriptor
from runengine.invocation.codec import decode_invocation
from runengine.invocation.envelope import encode_framed_stdin
from runengine.invocation.errors import InvocationContractError, InvocationInfrastructureError
from runengine.invocation.models import InvocationOutcome, InvocationRequest
from runengine.invocation.ports import InvocationExecutor
from runengine.invocation.receiver import RECEIVER_DISPATCHED_ACK

from lumora.executions.gateway.tokens import FORBIDDEN_ZERO_VAULT_ENV_VARS

_ZERO_VAULT_RECEIVER_ARGS: tuple[str, ...] = (
    "-m",
    "lumora.bootstrap.receiver",
    "--framed-stdin",
    "--ack-start",
    "--output",
    "base64",
)

_STRIPPED_ENV_VARS: frozenset[str] = FORBIDDEN_ZERO_VAULT_ENV_VARS | {"RUNENGINE_PARAMS"}


def _split_ack(stdout_text: str) -> tuple[bool, str]:
    lines = stdout_text.splitlines()
    if lines and lines[0].strip() == RECEIVER_DISPATCHED_ACK:
        return True, "\n".join(lines[1:]).strip()
    return False, stdout_text.strip()


class ZeroVaultProcessExecutor(InvocationExecutor):
    """Spawns isolated Zero-Vault receiver subprocesses with scrubbed env & RE-09 framed stdin."""

    def __init__(self, *, max_workers: int = 2) -> None:
        self._max_workers = max(1, max_workers)
        self._slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._slots is None or self._slots[0] is not loop:
            self._slots = (loop, asyncio.Semaphore(self._max_workers))
        return self._slots[1]

    async def invoke(self, request: InvocationRequest) -> InvocationOutcome:
        del request
        failure = FailureDescriptor(
            origin=FailureOrigin.CONTRACT,
            error_type="lumora.executions.gateway.ZeroVaultEnvelopeRequired",
            message="ZeroVaultProcessExecutor refuses execution without an RE-09 attempt_envelope",
            retryable=False,
            dispatch_phase=DispatchPhase.PRE_DISPATCH,
        )
        raise InvocationContractError(failure.message, failure=failure)

    async def invoke_with_envelope(
        self, request: InvocationRequest, *, envelope: bytes | None
    ) -> InvocationOutcome:
        if envelope is None:
            return await self.invoke(request)
        async with self._semaphore():
            return await self._spawn_scrubbed_receiver(request, envelope)

    async def _spawn_scrubbed_receiver(
        self, request: InvocationRequest, envelope: bytes
    ) -> InvocationOutcome:
        framed = encode_framed_stdin(envelope, request.model_dump_json().encode("utf-8"))
        child_env = {k: v for k, v in os.environ.items() if k.upper() not in _STRIPPED_ENV_VARS}
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                *_ZERO_VAULT_RECEIVER_ARGS,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env,
            )
        except OSError as error:
            failure = FailureDescriptor.from_exception(
                error,
                origin=FailureOrigin.INFRASTRUCTURE,
                dispatch_phase=DispatchPhase.PRE_DISPATCH,
            )
            raise InvocationInfrastructureError(failure.message, failure=failure) from error

        try:
            stdout, _ = await process.communicate(input=framed)
        except BaseException:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                with suppress(BaseException):
                    await process.wait()
            raise

        acked, payload_text = _split_ack(stdout.decode("utf-8", errors="replace"))
        if process.returncode != 0:
            code = process.returncode
            phase = (
                DispatchPhase.DISPATCHED
                if acked and code is not None and 0 < code < 128
                else DispatchPhase.UNKNOWN
            )
            failure = FailureDescriptor(
                origin=FailureOrigin.INFRASTRUCTURE,
                error_type="lumora.executions.gateway.ZeroVaultProcessError",
                message=f"Zero-Vault receiver exited with code {code}",
                retryable=True,
                dispatch_phase=phase,
            )
            raise InvocationInfrastructureError(failure.message, failure=failure)
        try:
            return decode_invocation(payload_text)
        except ValueError as error:
            failure = FailureDescriptor.from_exception(
                InvocationContractError(f"Invalid Zero-Vault receiver output: {error}"),
                origin=FailureOrigin.CONTRACT,
                dispatch_phase=DispatchPhase.UNKNOWN,
            )
            raise InvocationContractError(failure.message, failure=failure) from error
