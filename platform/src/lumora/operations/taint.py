"""Attempt-scoped secret taint redaction for events, outputs, traces, and errors (S-06)."""

from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import JsonValue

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
