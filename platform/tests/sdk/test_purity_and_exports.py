"""Cold-import purity, AST dependency isolation, and __all__ snapshot tests for lumora.sdk."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import lumora.sdk as sdk
from lumora.sdk import ContractMetadata, HostPortMetadata, PortMetadata

SDK_ROOT = Path(__file__).resolve().parents[2] / "src/lumora/sdk"
ALLOWED_THIRD_PARTY = frozenset({"pydantic", "pydantic_core"})

EXPECTED_SDK_ALL = frozenset(
    {
        # Auth
        "BearerAuth",
        "ConnectionRequirement",
        "ConnectionTokenPort",
        "HttpAuth",
        "PrincipalMode",
        # Capabilities
        "ChatMessage",
        "ChatModel",
        "ChatResponse",
        "ChatRole",
        "ChatToolCall",
        "DocumentRetriever",
        "HttpClientPool",
        "HttpResponse",
        "RetrievedDocument",
        "SshCommandResult",
        "SshTransport",
        "SubprocessResult",
        "SubprocessRunner",
        "WorkspaceFiles",
        # Context & inward ports
        "ApprovalDecision",
        "ApprovalPort",
        "ApprovalRequest",
        "BudgetPort",
        "BudgetReport",
        "CallInfo",
        "CancelPort",
        "EventSink",
        "OperationContext",
        "SecretPort",
        "TracePort",
        # Contracts
        "Contract",
        "ContractAdapter",
        "ContractMetadata",
        "StreamDelivery",
        "StreamEvent",
        "contract",
        "contract_refines",
        "get_contract_metadata",
        "is_contract",
        # Effects & failure taxonomy
        "DispatchPhase",
        "Effects",
        "ExecutionFailure",
        "FailureKind",
        "Mediation",
        "ImportedEnvironmentSpec",
        "NamedEnvironmentKind",
        "NamedEnvironmentSpec",
        "OwnedEnvironmentSpec",
        "validate_environment_name",
        # Keys & base model
        "SdkModel",
        "parse_versioned_key",
        "portable_json",
        "validate_identifier",
        "validate_semver",
        "validate_versioned_key",
        # Plugins & policy presets
        "IsolateHostPorts",
        "ManifestCoordinator",
        "ManifestOperation",
        "ManifestResource",
        "Plugin",
        "PluginManifest",
        "PolicyPreset",
        "RequireNamespaceIssuer",
        "RequireSandboxedMediation",
        "TrustTier",
        # Ports
        "HostLifetime",
        "HostPortMetadata",
        "PortMetadata",
        "get_host_port_metadata",
        "get_port_metadata",
        "host_port",
        "is_host_port",
        "is_port",
        "port",
        "port_satisfies",
        # Refs
        "Ref",
        "Scope",
        # Roles
        "CoordinatorSpec",
        "OperationSpec",
        "ProbeResult",
        "ProbeStatus",
        "ReconcileOutcome",
        "ReconcileResult",
        "ResourceSpec",
        "coordinator_type",
        "get_config_model",
        "get_coordinator_spec",
        "get_operation_spec",
        "get_reconcile_handler",
        "get_resource_spec",
        "is_coordinator_type",
        "is_operation_type",
        "is_resource_type",
        "operation_type",
        "resource_type",
        # Runtime
        "ChildExecutionHandle",
        "ProgramCallOptions",
        "ProgramRuntime",
        # Shapes
        "ConditionOp",
        "ConfigCondition",
        "EffectiveShape",
        "ShapeRule",
        # Slots & bindings
        "ApprovalPolicy",
        "CallBinding",
        "OperationBinding",
        "ProgramBinding",
        "ProgramSlot",
        "RetryPolicy",
        "Slot",
        "SlotRequires",
        # Tools
        "ToolCallResult",
        "ToolDefinition",
        "ToolSelection",
        "ToolSource",
    }
)


def _run_cold(code: str) -> None:
    completed = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def test_sdk_cold_import_loads_zero_lumora_internals_or_external_sdks():
    _run_cold(
        """
import sys
import lumora.sdk
import lumora.sdk.testing

lumora_mods = [
    m for m in sys.modules
    if m == "lumora" or m.startswith("lumora.")
]
illegal_lumora = [
    m for m in lumora_mods
    if m not in ("lumora", "lumora.sdk") and not m.startswith("lumora.sdk.")
]
assert not illegal_lumora, f"lumora.sdk imported non-sdk modules: {illegal_lumora}"

blocked = (
    "plugins",
    "runengine",
    "temporalio",
    "fastapi",
    "pymongo",
    "redis",
    "httpx",
    "openai",
    "google",
    "mcp",
    "a2a",
    "kubernetes",
    "openshell",
    "cryptography",
    "jsonschema",
)
loaded_blocked = [m for m in sys.modules if m.startswith(blocked)]
assert not loaded_blocked, f"lumora.sdk imported blocked external SDKs: {loaded_blocked}"
"""
    )


def test_sdk_ast_imports_only_stdlib_pydantic_and_self():
    stdlib = sys.stdlib_module_names
    files = sorted(SDK_ROOT.rglob("*.py"))
    assert files
    for path in files:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.Import):
                targets = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                targets = [node.module]
            for target in targets:
                if target == "lumora.sdk" or target.startswith("lumora.sdk."):
                    continue
                root = target.split(".", 1)[0]
                assert root in stdlib or root in ALLOWED_THIRD_PARTY, (
                    f"{path.name} imports disallowed module {target!r}"
                )


def test_sdk_all_snapshot():
    actual = set(sdk.__all__)
    assert actual == EXPECTED_SDK_ALL, (
        f"Drift in lumora.sdk.__all__: added={sorted(actual - EXPECTED_SDK_ALL)}, "
        f"removed={sorted(EXPECTED_SDK_ALL - actual)}"
    )
    assert len(sdk.__all__) == len(actual), "Duplicate entry in lumora.sdk.__all__"
    for name in sdk.__all__:
        assert hasattr(sdk, name), f"Missing exported symbol lumora.sdk.{name}"


def test_interfaces_carry_zero_security_or_policy_flags():
    forbidden_terms = ("security", "policy", "trust", "tier", "sandbox", "privilege", "auth")
    for model_cls in (PortMetadata, HostPortMetadata, ContractMetadata):
        for field_name in model_cls.model_fields:
            for term in forbidden_terms:
                assert term not in field_name.lower(), (
                    f"K-01 violation: {model_cls.__name__}.{field_name} looks like a policy flag"
                )

    with pytest.raises(TypeError):
        sdk.port("demo.bad@1", privileged=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        sdk.host_port("demo.host@1", sandboxed=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        sdk.contract("demo.contract@1", policy="strict")  # type: ignore[call-arg]
