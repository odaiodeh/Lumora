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
