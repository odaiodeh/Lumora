"""Pure vendor-neutral capability @port and @host_port declarations (K-01, K-03)."""

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Protocol

from pydantic import Field, JsonValue

from lumora.sdk.keys import NonNegStrictInt, SdkModel
from lumora.sdk.ports import HostLifetime, host_port, port
from lumora.sdk.tools import ToolDefinition


class ChatRole(StrEnum):
    """Canonical message role for ChatModel conversations."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ChatMessage(SdkModel):
    """Single message exchanged with a ChatModel resource."""

    role: ChatRole
    content: str
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: tuple[ChatToolCall, ...] = ()


class ChatToolCall(SdkModel):
    """Structured tool invocation requested by a ChatModel."""

    id: str
    name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)


class ChatResponse(SdkModel):
    """Vendor-neutral response returned by a ChatModel resource."""

    content: str = ""
    tool_calls: tuple[ChatToolCall, ...] = ()
    model: str = ""
    input_tokens: NonNegStrictInt = 0
    output_tokens: NonNegStrictInt = 0
    cost_microusd: NonNegStrictInt = 0
    finish_reason: str | None = None


@port("lumora.chat_model@1", group="llm", title="Chat Model")
class ChatModel(Protocol):
    """Vendor-neutral in-process @port implemented by LLM Resources."""

    async def complete(
        self,
        messages: tuple[ChatMessage, ...],
        *,
        tools: tuple[ToolDefinition, ...] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ChatResponse: ...


class RetrievedDocument(SdkModel):
    """Single document chunk returned by a DocumentRetriever resource."""

    id: str
    content: str
    source: str = ""
    score: float | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


@port("lumora.retriever@1", group="retrieval", title="Document Retriever")
class DocumentRetriever(Protocol):
    """Vendor-neutral in-process @port implemented by Retrieval Resources."""

    async def retrieve(
        self,
        query: str,
        *,
        limit: int = 5,
    ) -> tuple[RetrievedDocument, ...]: ...


class HttpResponse(SdkModel):
    """Portable HTTP response returned by credential-free worker HttpClientPool."""

    status_code: int = Field(ge=100, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body: bytes = b""

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")


@host_port("lumora.host.http_pool@1", lifetime=HostLifetime.WORKER, title="HTTP Client Pool")
class HttpClientPool(Protocol):
    """Credential-free worker-lifetime HTTP transport @host_port (K-03)."""

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        json_body: JsonValue = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResponse: ...


class SshCommandResult(SdkModel):
    """Bounded command execution result returned by the sandboxed SshTransport host port."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""


@host_port("lumora.host.ssh_transport@1", lifetime=HostLifetime.WORKER, title="SSH Transport")
class SshTransport(Protocol):
    """Confinement-enforced, sandbox-scoped SSH transport @host_port (K-03, S-01)."""

    async def check_connectivity(
        self,
        host: str,
        port: int,
        *,
        timeout_seconds: float = 10.0,
    ) -> None: ...

    async def execute(
        self,
        *,
        host: str,
        port: int,
        username: str,
        argv: tuple[str, ...],
        private_key: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> SshCommandResult: ...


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


@host_port("lumora.host.workspace@1", lifetime=HostLifetime.ATTEMPT, title="Workspace Files")
class WorkspaceFiles(Protocol):
    """Attempt-scoped @host_port providing execution-contained workspace file I/O."""

    async def read_bytes(self, relative_path: str) -> bytes: ...

    async def write_bytes(self, relative_path: str, data: bytes) -> None: ...

    async def list_files(self, relative_dir: str = ".") -> tuple[str, ...]: ...
