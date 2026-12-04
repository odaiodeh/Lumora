"""Pure lumora.sdk SSH ToolSource @resource_type using injected SshTransport host port."""

import shlex
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, JsonValue, SecretStr, model_validator

from lumora.sdk import (
    Effects,
    Plugin,
    ProbeResult,
    ProbeStatus,
    SshTransport,
    ToolCallResult,
    ToolDefinition,
    ToolSource,
    resource_type,
)

_FORBIDDEN_SHELL_CHARS = frozenset({";", "|", "&", "`", "$", "\n", "\r", ">", "<"})


class SshToolSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: str = Field(min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(min_length=1)
    private_key: SecretStr | None = None
    allowed_commands: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=15.0, gt=0)

    @model_validator(mode="after")
    def _validate_fields(self) -> SshToolSourceConfig:
        if any(c in self.host for c in (" ", "\t", "\r", "\n", "@", "/")):
            raise ValueError("host must be a valid hostname or IP address")
        if any(c in self.username for c in (" ", "\t", "\r", "\n", "@", "/")):
            raise ValueError("username must not contain whitespace or control characters")
        for cmd in self.allowed_commands:
            if not cmd.strip() or any(c in cmd for c in (" ", "\t", "/", "\\", ";", "|", "&")):
                raise ValueError("allowed_commands entries must be bare executable names")
        return self


class _SshToolSourceClient:
    def __init__(self, cfg: SshToolSourceConfig, transport: SshTransport) -> None:
        self._cfg = cfg
        self._transport = transport

    async def list_tools(self) -> tuple[ToolDefinition, ...]:
        return (
            ToolDefinition(
                name="ssh_exec",
                description=f"Run an allowlisted command on {self._cfg.host}",
                input_schema={
                    "type": "object",
                    "properties": {"command": {"type": "string", "minLength": 1}},
                    "required": ["command"],
                },
                effects=Effects.UNSAFE,
            ),
        )

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, JsonValue],
    ) -> ToolCallResult:
        if name != "ssh_exec":
            return ToolCallResult(is_error=True, error_message=f"Unknown tool {name!r}")
        if not self._cfg.allowed_commands:
            return ToolCallResult(
                is_error=True,
                error_message="SSH denied: allowed_commands must be explicitly configured",
            )
        command = arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return ToolCallResult(is_error=True, error_message="command must be a non-empty string")
        if any(ch in command for ch in _FORBIDDEN_SHELL_CHARS):
            return ToolCallResult(
                is_error=True,
                error_message="command contains forbidden shell metacharacters",
            )
        try:
            tokens = shlex.split(command)
        except ValueError:
            return ToolCallResult(is_error=True, error_message="command could not be parsed")
        if not tokens:
            return ToolCallResult(is_error=True, error_message="command must be non-empty")
        if tokens[0] not in self._cfg.allowed_commands:
            return ToolCallResult(
                is_error=True,
                error_message=f"Command {tokens[0]!r} is not in allowed_commands",
            )
        result = await self._transport.execute(
            host=self._cfg.host,
            port=self._cfg.port,
            username=self._cfg.username,
            argv=tuple(tokens),
            private_key=(
                self._cfg.private_key.get_secret_value()
                if self._cfg.private_key is not None
                else None
            ),
            timeout_seconds=self._cfg.timeout_seconds,
        )
        return ToolCallResult(
            output={
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
            },
            is_error=result.exit_code != 0,
            error_message=(
                f"Command exited with status {result.exit_code}" if result.exit_code != 0 else None
            ),
        )


@resource_type(
    "ssh.exec@1",
    provides=ToolSource,
    config=SshToolSourceConfig,
    host_ports=(SshTransport,),
    title="SSH Command Tool Source",
)
class SshToolSourceResource:
    """SSH ToolSource resource using destination-confined SshTransport host capability."""

    @staticmethod
    async def build(
        cfg: SshToolSourceConfig,
        *,
        ssh_transport: SshTransport,
    ) -> ToolSource:
        return _SshToolSourceClient(cfg, ssh_transport)

    @staticmethod
    async def probe(
        cfg: SshToolSourceConfig,
        *,
        ssh_transport: SshTransport,
    ) -> ProbeResult:
        try:
            await ssh_transport.check_connectivity(
                cfg.host,
                cfg.port,
                timeout_seconds=cfg.timeout_seconds,
            )
        except OSError:
            return ProbeResult(
                status=ProbeStatus.FAILED,
                message=f"SSH endpoint {cfg.host}:{cfg.port} unreachable",
            )
        return ProbeResult(
            status=ProbeStatus.OK,
            message=f"SSH endpoint {cfg.host}:{cfg.port} reachable",
            details={"host": cfg.host, "port": cfg.port},
        )


V4_PLUGIN = Plugin(
    key="ssh",
    version="1.0.0",
    resources=(SshToolSourceResource,),
)
