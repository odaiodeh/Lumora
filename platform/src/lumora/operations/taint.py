"""Attempt-scoped secret taint redaction for events, outputs, traces, and errors (S-06)."""

from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from pydantic import JsonValue

from lumora.sdk import ConnectionTokenPort, PrincipalMode, get_host_port_metadata

_REDACTED = "[REDACTED]"


class TaintRedactor:
    """Scrubs every non-empty secret redeemed during an attempt from egress data (S-06)."""

    def __init__(self, initial: Iterable[str] = ()) -> None:
        self._secrets: set[str] = set()
        self.register_many(initial)

    def register(self, secret: str) -> None:
        if isinstance(secret, str) and secret:
            self._secrets.add(secret)

    def register_many(self, secrets: Iterable[str]) -> None:
        for item in secrets:
            self.register(item)

    def clear(self) -> None:
        """Drop all tracked plaintext secrets from memory on attempt teardown (S-06)."""
        self._secrets.clear()

    @property
    def secret_count(self) -> int:
        return len(self._secrets)

    def redact_text(self, text: str) -> str:
        if not self._secrets or not text:
            return text
        out = text
        for secret in sorted(self._secrets, key=len, reverse=True):
            if secret in out:
                out = out.replace(secret, _REDACTED)
        return out

    def redact_json(self, value: Any) -> JsonValue:
        if isinstance(value, str):
            return self.redact_text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, Mapping):
            return {
                self.redact_text(str(key)): self.redact_json(item) for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact_json(item) for item in value]
        return self.redact_text(str(value))


class _TaintingConnectionTokenPort:
    """Wraps ConnectionTokenPort so every JIT bearer token enters TaintRedactor (S-06)."""

    def __init__(
        self,
        delegate: ConnectionTokenPort,
        redactor: TaintRedactor,
        secret_sink: set[str],
    ) -> None:
        self._delegate = delegate
        self._redactor = redactor
        self._secret_sink = secret_sink

    async def get_bearer_token(
        self,
        *,
        provider_key: str,
        principal_mode: PrincipalMode,
        required_scopes: tuple[str, ...] = (),
        connection_id: UUID | None = None,
        resource_id: UUID | None = None,
    ) -> str:
        token = await self._delegate.get_bearer_token(
            provider_key=provider_key,
            principal_mode=principal_mode,
            required_scopes=required_scopes,
            connection_id=connection_id,
            resource_id=resource_id,
        )
        if token:
            self._secret_sink.add(token)
            self._redactor.register(token)
        return token


def taint_attempt_host_ports(
    filtered_hp: Mapping[str, object],
    redactor: TaintRedactor,
    secret_sink: set[str],
) -> dict[str, object]:
    """Construct ONE attempt-scoped tainting host-port map for both op and resource injection."""
    out = dict(filtered_hp)
    token_hp_key = get_host_port_metadata(ConnectionTokenPort).key
    raw_token_port = out.get(token_hp_key)
    if isinstance(raw_token_port, ConnectionTokenPort):
        out[token_hp_key] = _TaintingConnectionTokenPort(raw_token_port, redactor, secret_sink)
    return out
