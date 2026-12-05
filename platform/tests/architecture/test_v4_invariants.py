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
    "lumora.services.scheduling.admission",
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
    "plugins",
)
MAX_V4_MODULE_LINES = 450
MAX_V4_FUNCTION_LINES = 90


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
        for path in sorted(root.rglob("*.py")):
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
