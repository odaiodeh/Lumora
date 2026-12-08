"""Enforce v4-Final constitutional ADRs, shrinking (location, symbol) ratchet, and doc hygiene."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PLATFORM_ROOT = REPO_ROOT / "platform"
SOURCE_ROOT = PLATFORM_ROOT / "src"
BASELINE_PATH = Path(__file__).with_name("v4_ratchet_baseline.json")

FORBIDDEN_MODULE_PREFIXES = (
    "lumora.elements",
    "lumora.services.connections",
    "lumora.services.access.admission",
    "lumora.services.access.adapters.mongo.workflow_consents",
    "lumora.services.scheduling.admission",
    "lumora.executions.domain.consent",
    "lumora.executions.events",
    "lumora.executions.adapters.mongo.event_sources",
    "runengine.programs.graph",
    "plugins.mas",
    "plugins.routing",
    "plugins.actions",
    "plugins.human_interaction",
    "plugins.deep_agent",
)

FORBIDDEN_SYMBOLS = frozenset(
    {
        "BaseElementSpec",
        "ElementRegistry",
        "ElementBundle",
        "ResourceCategory",
        "CategoryBuilders",
        "SingleTool",
        "McpProxyTool",
        "NativeGraphStrategy",
        "CustomCoordinatorStrategy",
        "PreparedGraph",
        "PreparedCoordinator",
        "ProgramGraphState",
        "AgentProgramGraphState",
        "GraphElementSpec",
        "ProgramCompiler",
        "_graph_sites",
        "ConditionalRoute",
        "ResultRoute",
        "ChildContracts",
        "ConfiguredInterface",
        "AuthHandle",
        "WorkflowAccessService",
        "WorkflowConsent",
        "MongoWorkflowConsents",
        "MongoConfigurationSecrets",
        "RedisApprovalGate",
        "RedisInteractionStore",
        "FileWorkflowCredentials",
        "MongoEventSources",
        "GraphLowerer",
        "LoweringRegistry",
    }
)

ZERO_TOLERANCE_IN_M0 = frozenset(
    {
        "import:lumora.services.connections",
        "GraphLowerer",
        "LoweringRegistry",
    }
)

# MIT Axiomatic Design (FR1..FR9 x DP1..DP9) strictly lower-triangular package ranks.
# A package at rank i may ONLY import v4 packages at rank j <= i (never j > i).
DSM_PACKAGE_RANKS: dict[str, int] = {
    "lumora.sdk": 1,
    "lumora.catalog": 2,
    "lumora.resources": 3,
    "lumora.operations": 4,
    "lumora.programs": 5,
    "lumora.programs.revisions": 6,
    "lumora.connections": 7,
    "lumora.budgets": 7,
    "lumora.admissions": 7,
    "lumora.admissions.subscriptions": 8,
    "lumora.policy": 9,
    "lumora.executions.gateway": 9,
}

# Uncoupled peers at the same rank that must NEVER import each other.
UNCOUPLED_PEER_PAIRS: tuple[tuple[str, str], ...] = (
    ("lumora.connections", "lumora.budgets"),
)

# Pre-existing v3 upper-triangular edges (cleared to empty in M2).
LEGACY_DSM_ALLOWLIST: frozenset[tuple[str, str]] = frozenset()

DOC_LINE_BUDGETS: dict[str, int] = {
    "docs/architecture/adr/README.md": 60,
    "docs/architecture/coordinator-programs/README.md": 25,
    "docs/status.md": 100,
    "docs/plan.md": 120,
    "docs/evidence/README.md": 80,
}

ACTIVE_DOCS = (
    "README.md",
    "ui/README.md",
    "docs/status.md",
    "docs/plan.md",
    "docs/architecture/README.md",
    "docs/architecture/coordinator-programs/README.md",
    "docs/architecture/adr/README.md",
    "docs/architecture/adr/0001-v4-program-model-and-runtime.md",
    "docs/architecture/adr/0002-trust-connections-and-zero-vault.md",
    "docs/architecture/adr/0003-hierarchical-execution-budgets.md",
    "integrations/README.md",
    "integrations/run-engine-attempt-envelope-request.md",
    "integrations/run-engine-invocation-retry-descriptor-request.md",
)

MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
TEXT_FENCE_RE = re.compile(r"```text\n(.*?)```", re.DOTALL)
NOQA_SECURITY_RE = re.compile(r"#\s*noqa:\s*S\d+")

V4_PRODUCTION_ROOTS = (
    "lumora/sdk",
    "lumora/catalog",
    "lumora/resources",
    "lumora/operations",
    "lumora/programs",
    "lumora/connections",
    "lumora/budgets",
    "lumora/admissions",
    "lumora/policy",
    "lumora/executions/gateway",
    "lumora/bootstrap/program_launcher.py",
    "lumora/bootstrap/admitted_coordinator.py",
    "lumora/bootstrap/admitted_reconcile.py",
    "lumora/bootstrap/worker.py",
    "lumora/bootstrap/worker_activities.py",
    "lumora/bootstrap/worker_support_activities.py",
    "lumora/bootstrap/worker_context.py",
    "lumora/bootstrap/workflow_adapters.py",
    "plugins",
)
V4_NO_GLOBAL_STATE_ROOTS = (
    "lumora/catalog",
    "lumora/resources",
    "lumora/operations",
    "lumora/programs",
    "lumora/connections",
    "lumora/budgets",
    "lumora/admissions",
    "lumora/policy",
    "lumora/executions/gateway",
    "plugins",
)
V4_STRICT_TEST_ROOTS = (
    "operations",
    "programs",
    "connections",
    "budgets",
    "admissions",
    "policy",
    "executions",
    "integration/operations",
    "integration/programs",
    "integration/connections",
    "integration/budgets",
    "integration/admissions",
    "integration/policy",
    "integration/executions",
)
V4_PURE_UNIT_TEST_SUITES = (
    "sdk",
    "catalog",
    "domain",
    "application",
    "operations",
    "programs",
    "connections",
    "budgets",
    "admissions",
    "policy",
    "executions",
)
LEGACY_REGRESSION_DUMP_FILES = frozenset(
    {
        "platform/tests/sdk/test_review_regressions.py",
        "platform/tests/catalog/test_review_regressions.py",
        "platform/tests/resources/test_m2_review_regressions.py",
    }
)
REGRESSION_DUMP_NAME_RE = re.compile(r"test_.*(?:review|pass\d+)_regression")
MAX_V4_MODULE_LINES = 450
MAX_V4_FUNCTION_LINES = 90
MAX_V4_TEST_FILE_LINES = 600
MAX_V4_TEST_FUNCTION_LINES = 200


def _scan_forbidden_symbols(path: Path) -> set[str]:
    found: set[str] = set()
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for prefix in FORBIDDEN_MODULE_PREFIXES:
                    if alias.name == prefix or alias.name.startswith(prefix + "."):
                        found.add(f"import:{prefix}")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for prefix in FORBIDDEN_MODULE_PREFIXES:
                if mod == prefix or mod.startswith(prefix + "."):
                    found.add(f"import:{prefix}")
            for alias in node.names:
                if alias.name in FORBIDDEN_SYMBOLS:
                    found.add(alias.name)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in FORBIDDEN_SYMBOLS:
                found.add(node.name)
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_SYMBOLS:
                found.add(node.id)
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_SYMBOLS:
                found.add(node.attr)
    return found


def _collect_live_pairs() -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        for sym in _scan_forbidden_symbols(path):
            pairs.add((rel, sym))
    return pairs


def _load_baseline_pairs() -> set[tuple[str, str]]:
    raw: dict[str, list[str]] = json.loads(BASELINE_PATH.read_text())
    return {(rel, sym) for rel, syms in raw.items() for sym in syms}


def test_no_services_connections_package_or_imports():
    assert not (SOURCE_ROOT / "lumora/services/connections").exists()
    assert (SOURCE_ROOT / "lumora/infrastructure/clients/adapters/redis.py").exists()
    for path in sorted(PLATFORM_ROOT.rglob("*.py")):
        if path == Path(__file__).resolve():
            continue
        text = path.read_text()
        assert "lumora.services.connections" not in text, path


def test_v4_forbidden_symbol_ratchet():
    live = _collect_live_pairs()
    baseline = _load_baseline_pairs()

    zero_violations = sorted(pair for pair in live if pair[1] in ZERO_TOLERANCE_IN_M0)
    assert not zero_violations, (
        "Forbidden zero-tolerance v4 symbols found:\n"
        + "\n".join(f"  {loc}: {sym}" for loc, sym in zero_violations)
    )

    regressions = sorted(live - baseline)
    assert not regressions, (
        "New forbidden legacy (location, symbol) references introduced "
        "(ratchet may only shrink toward 0 at M8):\n"
        + "\n".join(f"  {loc}: {sym}" for loc, sym in regressions)
    )

    stale = sorted(baseline - live)
    assert not stale, (
        "Removed legacy (location, symbol) entries must be pruned from "
        f"{BASELINE_PATH.name} to lock in ratchet progress:\n"
        + "\n".join(f"  {loc}: {sym}" for loc, sym in stale)
    )


def test_frozen_adrs_exist_with_all_normative_clauses():
    adr_dir = REPO_ROOT / "docs/architecture/adr"
    expected_clauses = {
        "0001-v4-program-model-and-runtime.md": [f"K-{i:02d}" for i in range(1, 13)],
        "0002-trust-connections-and-zero-vault.md": [f"S-{i:02d}" for i in range(1, 7)],
        "0003-hierarchical-execution-budgets.md": [f"B-{i:02d}" for i in range(1, 6)],
    }
    for filename, clauses in expected_clauses.items():
        path = adr_dir / filename
        assert path.exists(), f"Missing frozen ADR: {path}"
        content = path.read_text()
        for clause in clauses:
            assert f"`{clause}`" in content, f"Missing clause {clause} in {filename}"


def test_documentation_line_budgets():
    for rel, max_lines in DOC_LINE_BUDGETS.items():
        path = REPO_ROOT / rel
        assert path.exists(), f"Missing governed doc: {rel}"
        line_count = len(path.read_text().splitlines())
        assert line_count <= max_lines, f"{rel} has {line_count} lines (budget <= {max_lines})"


def test_active_markdown_relative_links_resolve():
    missing: list[str] = []
    for rel in ACTIVE_DOCS:
        doc_path = REPO_ROOT / rel
        assert doc_path.exists(), f"Missing active doc: {rel}"
        text = re.sub(r"```.*?```", "", doc_path.read_text(), flags=re.DOTALL)
        for match in MARKDOWN_LINK_RE.finditer(text):
            target = match.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            file_part = target.split("#", 1)[0]
            if not file_part:
                continue
            resolved = (doc_path.parent / file_part).resolve()
            if not resolved.exists():
                missing.append(f"{rel} -> {target}")
    assert not missing, "Broken relative Markdown links:\n" + "\n".join(missing)


def _dsm_package_for(module_name: str) -> tuple[str, int] | None:
    best: tuple[str, int] | None = None
    for prefix, rank in DSM_PACKAGE_RANKS.items():
        if module_name == prefix or module_name.startswith(prefix + "."):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, rank)
    return best


def test_v4_packages_obey_lower_triangular_dsm():
    """Enforce MIT Axiomatic Design: zero upper-triangular or peer-coupled imports."""
    lumora_root = SOURCE_ROOT / "lumora"
    live_violations: set[tuple[str, str]] = set()
    hard_violations: list[str] = []

    for path in sorted(lumora_root.rglob("*.py")):
        rel_mod = path.relative_to(SOURCE_ROOT).with_suffix("")
        module_name = ".".join(rel_mod.parts)
        if module_name.endswith(".__init__"):
            module_name = module_name[:-9]
        src_info = _dsm_package_for(module_name)
        if src_info is None:
            continue
        src_pkg, src_rank = src_info
        rel_path = path.relative_to(REPO_ROOT).as_posix()

        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            imported: list[str] = []
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = [node.module]

            for target in imported:
                # DP1/DP2 purity: lumora.sdk must never import any other lumora.* module.
                if src_pkg == "lumora.sdk" and target.startswith("lumora.") and not (
                    target == "lumora.sdk" or target.startswith("lumora.sdk.")
                ):
                    hard_violations.append(f"{rel_path}: lumora.sdk imports {target}")
                    continue

                dst_info = _dsm_package_for(target)
                if dst_info is None:
                    continue
                dst_pkg, dst_rank = dst_info

                if dst_rank > src_rank:
                    live_violations.add((rel_path, target))
                elif (src_pkg, dst_pkg) in UNCOUPLED_PEER_PAIRS or (
                    dst_pkg,
                    src_pkg,
                ) in UNCOUPLED_PEER_PAIRS:
                    hard_violations.append(
                        f"{rel_path}: uncoupled peers {src_pkg} <-> {dst_pkg} ({target})"
                    )

    assert not hard_violations, (
        "Axiomatic Design hard boundary violations:\n"
        + "\n".join(f"  {item}" for item in sorted(hard_violations))
    )

    new_upper = sorted(live_violations - LEGACY_DSM_ALLOWLIST)
    assert not new_upper, (
        "Upper-triangular (coupled) DSM imports introduced (DP_i -> DP_j where j > i):\n"
        + "\n".join(f"  {loc} -> {imp}" for loc, imp in new_upper)
    )

    stale_allowlist = sorted(LEGACY_DSM_ALLOWLIST - live_violations)
    assert not stale_allowlist, (
        "Removed legacy upper-triangular edge(s) must be pruned from LEGACY_DSM_ALLOWLIST:\n"
        + "\n".join(f"  {loc} -> {imp}" for loc, imp in stale_allowlist)
    )


def test_ascii_diagrams_respect_width_and_spaces_only():
    violations: list[str] = []
    for rel in ACTIVE_DOCS:
        doc_path = REPO_ROOT / rel
        for idx, match in enumerate(TEXT_FENCE_RE.finditer(doc_path.read_text()), start=1):
            for line_no, line in enumerate(match.group(1).splitlines(), start=1):
                if "\t" in line:
                    violations.append(f"{rel} diagram #{idx} line {line_no}: contains tab")
                if len(line) > 95:
                    violations.append(
                        f"{rel} diagram #{idx} line {line_no}: width {len(line)} > 95"
                    )
    assert not violations, "ASCII diagram hygiene violations:\n" + "\n".join(violations)


def test_v4_production_code_hygiene_and_anti_slop_limits():
    """Enforce SOLID/anti-slop limits on all v4 production modules and plugins."""
    violations: list[str] = []
    for rel_root in V4_PRODUCTION_ROOTS:
        root = SOURCE_ROOT / rel_root
        if not root.exists():
            continue
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            rel = path.relative_to(REPO_ROOT).as_posix()
            text = path.read_text()
            lines = text.splitlines()
            if len(lines) > MAX_V4_MODULE_LINES:
                violations.append(
                    f"{rel}: {len(lines)} lines exceeds max module budget ({MAX_V4_MODULE_LINES})"
                )
            for line_no, line in enumerate(lines, start=1):
                if NOQA_SECURITY_RE.search(line):
                    violations.append(f"{rel}:{line_no}: forbidden security lint suppression")

            tree = ast.parse(text, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_len = (node.end_lineno or node.lineno) - node.lineno + 1
                    if fn_len > MAX_V4_FUNCTION_LINES:
                        violations.append(
                            f"{rel}:{node.lineno} {node.name}(): {fn_len} lines exceeds max "
                            f"function budget ({MAX_V4_FUNCTION_LINES})"
                        )
                    if not node.name.startswith("_"):
                        params = (
                            list(node.args.posonlyargs)
                            + list(node.args.args)
                            + list(node.args.kwonlyargs)
                        )
                        for param in params:
                            if param.arg.startswith("_") and param.arg != "_":
                                violations.append(
                                    f"{rel}:{node.lineno} public {node.name}() leaks private "
                                    f"parameter {param.arg!r}"
                                )
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in {"eval", "exec"}
                ):
                    violations.append(f"{rel}:{node.lineno}: forbidden dynamic {node.func.id}()")

    assert not violations, "v4 production anti-slop violations:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_v4_plugins_are_registered_and_free_of_mutable_globals():
    """Reject test-only/orphaned plugins in src/plugins and hidden mutable globals in v4 core."""
    from lumora.bootstrap.settings.plugins import DEFAULT_PLUGINS

    registered_dirs = {mod.split(".")[1] for mod in DEFAULT_PLUGINS if mod.startswith("plugins.")}
    plugins_root = SOURCE_ROOT / "plugins"
    actual_dirs = {
        p.name for p in plugins_root.iterdir() if p.is_dir() and p.name != "__pycache__"
    }
    unregistered = sorted(actual_dirs - registered_dirs)
    assert not unregistered, (
        "Unregistered or test-only plugin packages inside platform/src/plugins/ "
        f"(move test fixtures to platform/tests/support/): {unregistered}"
    )

    allowed_const_names = {"__all__", "PLUGIN", "CORE_SDK_PLUGIN", "CORE_PROGRAMS_PLUGIN"}
    allowed_const_calls = {"frozenset", "tuple", "object", "Plugin", "ContractAdapter", "TypeVar"}
    violations: list[str] = []
    for rel_root in V4_NO_GLOBAL_STATE_ROOTS:
        root = SOURCE_ROOT / rel_root
        if not root.exists():
            continue
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(), filename=rel)
            for node in tree.body:
                if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = [ast.unparse(t) for t in targets]
                if any(n in allowed_const_names for n in names):
                    continue
                if isinstance(node.value, (ast.Dict, ast.List, ast.Set)):
                    violations.append(f"{rel}:{node.lineno} mutable module global {names}")
                elif (
                    isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id not in allowed_const_calls
                ):
                    violations.append(
                        f"{rel}:{node.lineno} stateful module singleton {names} = "
                        f"{node.value.func.id}(...)"
                    )
    assert not violations, "Hidden mutable module globals/singletons detected:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_v4_no_cross_object_private_attr_poking():
    """Enforce encapsulation: v4 modules must not reach into another object's _private attrs."""
    exempt_rel_paths = {"platform/src/lumora/resources/adapters/http_pool.py"}
    violations: list[str] = []
    for rel_root in V4_NO_GLOBAL_STATE_ROOTS:
        root = SOURCE_ROOT / rel_root
        if not root.exists():
            continue
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in exempt_rel_paths:
                continue
            tree = ast.parse(path.read_text(), filename=rel)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr.startswith("_")
                    and not node.attr.startswith("__")
                    and not (isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"})
                ):
                    violations.append(f"{rel}:{node.lineno} pokes {ast.unparse(node)}")
    assert not violations, "Cross-object private attribute access violations:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_v4_test_suite_hygiene_and_no_regression_dump_files():
    """Ban new catch-all test_*_review_regressions mega-files and keep M3+ tests cohesive."""
    tests_root = PLATFORM_ROOT / "tests"
    violations: list[str] = []
    for path in sorted(tests_root.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if REGRESSION_DUMP_NAME_RE.search(path.name) and rel not in LEGACY_REGRESSION_DUMP_FILES:
            violations.append(
                f"{rel}: forbidden catch-all regression dump file "
                "(place regressions as small focused tests in their owning feature test module)"
            )

    for rel_suite in V4_STRICT_TEST_ROOTS:
        suite_dir = tests_root / rel_suite
        if not suite_dir.exists():
            continue
        for path in sorted(suite_dir.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            text = path.read_text()
            lines = text.splitlines()
            if len(lines) > MAX_V4_TEST_FILE_LINES:
                violations.append(
                    f"{rel}: {len(lines)} lines exceeds max test file budget "
                    f"({MAX_V4_TEST_FILE_LINES})"
                )
            tree = ast.parse(text, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_len = (node.end_lineno or node.lineno) - node.lineno + 1
                    if fn_len > MAX_V4_TEST_FUNCTION_LINES:
                        violations.append(
                            f"{rel}:{node.lineno} {node.name}(): {fn_len} lines exceeds max "
                            f"test function budget ({MAX_V4_TEST_FUNCTION_LINES})"
                        )
                    for child in ast.walk(node):
                        if isinstance(child, (ast.Import, ast.ImportFrom)):
                            violations.append(
                                f"{rel}:{child.lineno} local import inside {node.name}() "
                                "(keep test imports at module scope)"
                            )
    assert not violations, "v4 test-suite anti-slop violations:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_no_test_code_or_test_imports_in_production_src():
    """Forbid test files, test functions, test imports, and runtime test switches in src/."""
    forbidden_import_roots = frozenset({"pytest", "_pytest", "unittest", "tests", "support"})
    forbidden_markers = ("PYTEST_CURRENT_TEST", "unittest.mock")
    violations: list[str] = []

    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        name = path.name
        if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
            violations.append(f"{rel}: test file found inside production platform/src/")
        text = path.read_text()
        for marker in forbidden_markers:
            if marker in text:
                violations.append(f"{rel}: forbidden test runtime marker {marker!r} in src/")
        tree = ast.parse(text, filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in forbidden_import_roots:
                        violations.append(
                            f"{rel}:{node.lineno}: forbidden test import {alias.name!r} in src/"
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.split(".")[0] in forbidden_import_roots:
                    violations.append(
                        f"{rel}:{node.lineno}: forbidden test import {mod!r} in src/"
                    )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    violations.append(
                        f"{rel}:{node.lineno}: test function {node.name}() inside src/"
                    )

    assert not violations, "Test code or test hooks found in production source:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_pure_test_suites_respect_hexagonal_boundaries():
    """Keep pure feature/domain/application unit suites free of infra & adapter SDKs."""
    blocked_roots = frozenset({"runengine", "temporalio", "pymongo", "redis", "fastapi", "httpx"})
    violations: list[str] = []
    for suite in V4_PURE_UNIT_TEST_SUITES:
        suite_dir = PLATFORM_ROOT / "tests" / suite
        if not suite_dir.exists():
            continue
        for path in sorted(suite_dir.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(), filename=rel)
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods = [node.module]
                for mod in mods:
                    if mod.split(".")[0] in blocked_roots:
                        violations.append(
                            f"{rel}:{node.lineno}: pure {suite} test imports infra SDK {mod!r}"
                        )

    assert not violations, "Hexagonal boundary violations in pure unit test suites:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_v4_no_dead_modules_or_unused_private_symbols():
    """Reject unimported v4 modules and unreferenced private functions, classes, or methods."""
    all_texts = {p: p.read_text() for p in sorted(PLATFORM_ROOT.rglob("*.py"))}
    combined_all = "\n".join(all_texts.values())
    violations: list[str] = []

    for rel_root in V4_PRODUCTION_ROOTS:
        root = SOURCE_ROOT / rel_root
        if not root.exists():
            continue
        paths = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in paths:
            if path.name == "__init__.py":
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            mod = ".".join(path.relative_to(SOURCE_ROOT).with_suffix("").parts)
            parent_pkg = mod.rsplit(".", 1)[0]
            stem = path.stem
            if (
                mod not in combined_all
                and f"from {parent_pkg} import {stem}" not in combined_all
            ):
                violations.append(f"{rel}: unimported dead module ({mod})")

            text = all_texts[path]
            tree = ast.parse(text, filename=rel)
            other_text: str | None = None
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if node.name.startswith("_") and not node.name.startswith("__"):
                        refs = sum(
                            1
                            for sub in ast.walk(tree)
                            if (isinstance(sub, ast.Name) and sub.id == node.name)
                            or (isinstance(sub, ast.Attribute) and sub.attr == node.name)
                            or (
                                isinstance(sub, ast.Constant)
                                and isinstance(sub.value, str)
                                and node.name in sub.value
                            )
                        )
                        if refs == 0:
                            if other_text is None:
                                other_text = "\n".join(
                                    t for other_p, t in all_texts.items() if other_p != path
                                )
                            if node.name not in other_text:
                                violations.append(
                                    f"{rel}:{node.lineno}: unused private symbol {node.name!r}"
                                )
                if isinstance(node, ast.ClassDef):
                    for item in node.body:
                        if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            continue
                        if not item.name.startswith("_") or item.name.startswith("__"):
                            continue
                        dec_src = " ".join(ast.unparse(d) for d in item.decorator_list)
                        if "validator" in dec_src or "serializer" in dec_src:
                            continue
                        refs = sum(
                            1
                            for sub in ast.walk(tree)
                            if (isinstance(sub, ast.Attribute) and sub.attr == item.name)
                            or (isinstance(sub, ast.Name) and sub.id == item.name)
                        )
                        if refs == 0:
                            violations.append(
                                f"{rel}:{item.lineno}: unused private method "
                                f"{node.name}.{item.name}()"
                            )

    assert not violations, "Dead modules or unused private symbols detected:\n" + "\n".join(
        f"  {item}" for item in violations
    )


def test_zero_vault_receiver_and_m6_delete_gate_invariants():
    """Enforce ADR-0002 S-05 Zero-Vault receiver isolation and M6 Delete Gate permanency."""
    receiver_path = SOURCE_ROOT / "lumora/bootstrap/receiver.py"
    assert receiver_path.exists(), "Zero-Vault receiver module is missing"
    tree = ast.parse(receiver_path.read_text(), filename=str(receiver_path))
    blocked_roots = frozenset({"pymongo", "redis", "cryptography"})
    for node in ast.walk(tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        for mod in mods:
            assert mod.split(".")[0] not in blocked_roots, (
                f"Zero-Vault receiver.py imports forbidden vault/DB SDK {mod!r}"
            )

    from lumora.bootstrap.receiver import ZeroVaultReceiverSettings

    forbidden_fields = {
        "mongo_uri",
        "mongo_database",
        "redis_url",
        "redis_uri",
        "credential_encryption_key",
        "attempt_token_signing_key",
        "secret_key",
    }
    actual_fields = set(ZeroVaultReceiverSettings.model_fields.keys())
    assert not (actual_fields & forbidden_fields), (
        f"ZeroVaultReceiverSettings exposes forbidden vault fields: "
        f"{sorted(actual_fields & forbidden_fields)}"
    )
    assert not (REPO_ROOT / "integrations/run-engine-private-receiver-delivery-request.md").exists()
    assert not (
        SOURCE_ROOT / "lumora/services/access/adapters/mongo/workflow_consents.py"
    ).exists()
    assert not (SOURCE_ROOT / "lumora/executions/domain/consent.py").exists()
    assert json.loads(BASELINE_PATH.read_text()) == {}
    assert LEGACY_DSM_ALLOWLIST == frozenset()
