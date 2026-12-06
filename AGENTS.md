# Lumora Engineering & Architecture Constitution (`AGENTS.md`)

This file is the binding engineering contract for every agent working in `/Users/odaiodeh/IdeaProjects/lumora`.
Read [docs/status.md](docs/status.md), [docs/plan.md](docs/plan.md), and the frozen ADRs in
[docs/architecture/adr/README.md](docs/architecture/adr/README.md) before making non-trivial changes.

## 1. Non-Negotiable Architecture (MIT Axiomatic Design + Hexagonal)

- **Immutable Constitutional ADRs:** Never silently modify `ADR-0001..0003`. If reality conflicts with an Accepted ADR, stop and propose `ADR-0004`.
- **Strictly Lower-Triangular 9x9 DSM (MIT Axiomatic Design):** Zero imports above the main diagonal and zero peer coupling (`connections` <-> `budgets`):
  `DP1/DP2 (sdk, catalog) <- DP3 (resources) <- DP4 (operations) <- DP5 (programs) <- DP6 (programs.revisions) <- DP7 (connections || budgets, admissions) <- DP8 (admissions.subscriptions) <- DP9 (policy, executions.gateway)`.
  New features must be uncoupled plugins or attach strictly below the diagonal.
- **Hexagonal Isolation:**
  - `lumora.sdk` has **zero** imports from `lumora.*`, provider SDKs, or engine SDKs.
  - Domain & application code owns invariants, use cases, and narrow Protocols; technology adapters (`pymongo`, `redis`, `runengine`, `fastapi`, `httpx`, `temporalio`, `kubernetes`) live strictly in `adapters/` or `api/` and import inward.
  - Capability plugins import **only** from `lumora.sdk` (allowlisted bridge plugins `human_review`, `verification`, `artifacts`, `adlc` may also import narrow `lumora.services.*.contracts`).
  - Composition roots (`lumora.bootstrap`) wire implementations — never hide globals or service locators inside plugins or core modules.
- **Zero Compatibility / Zero Legacy / Zero Dead Code:** No shims, no dual wire readers, no import aliases, no commented-out code, no orphaned modules or unused helpers/fixtures, and no legacy v3 symbols (`v4_ratchet_baseline.json == {}`, `LEGACY_DSM_ALLOWLIST == 0`).

## 2. Clean Python, Typing & Design Taste (What Tests Alone Cannot Catch)

Automated tests enforce the floor; you are responsible for the ceiling:

- **Refactor at the root abstraction:** When fixing a bug or review finding, fix the underlying model or ownership boundary — never bolt ad-hoc flags, nested closures, global singletons, or duplicate guards onto an existing function.
- **SOLID with restraint:** Use cohesive classes with explicit constructor injection for services, builders, and resource lifetimes; small standalone functions for pure transformations. Avoid god objects, ceremony wrappers, and copy-pasted logic.
- **Pydantic, Enums & Precise Types:**
  - Use Pydantic `BaseModel` (`extra="forbid"`) for validated config, API, wire, and portable-data boundaries; use frozen `dataclass` for internal value objects where extra runtime validation adds no value.
  - Use `StrEnum` for closed statuses/policies; use versioned strings (`type@1`) for extensible plugin identities (adding a plugin must never edit a central enum).
  - Type every public signature and return value precisely; avoid unstructured `dict[str, Any]` for known contracts and avoid `Any` when a real type exists.
- **Top-of-File Imports Only:** Place all imports at the top of every file (stdlib → third-party → local). Zero wildcard imports (`from x import *`), zero lazy imports inside functions, and zero circular imports.
- **Clean Interfaces, Native Async & Fail-Closed Safety:**
  - Keep public method signatures minimal (zero private `_...` plumbing kwargs).
  - Never block the asyncio event loop with sync disk/network I/O (use `asyncio.to_thread` for local FS; argv-only subprocesses with zero `shell=True`).
  - Tear down acquired resources LIFO via `AsyncExitStack`, propagate cancellation after cleanup, default fail-closed (`Effects.UNSAFE`, `Mediation.NONE`), and translate technical failures at adapter boundaries without swallowing errors or leaking secrets/canaries.

## 3. Hexagonal, SOLID & Reusable Tests (Zero Test Code in Production)

- **Tests obey hexagonal boundaries & strict Unit / Integration / E2E separation:**
  - Pure unit suites (`platform/tests/{sdk,catalog,domain,application,operations,programs,connections,budgets,admissions,policy}/`, marked `pytest.mark.unit`) verify policy through narrow owned-port doubles (`InMemory*`, `lumora.sdk.testing`) with **zero** infra SDK imports (`pymongo`, `redis`, `runengine`, `temporalio`, `fastapi`, `httpx`).
  - Real-infra adapter, HTTP/ASGI, Mongo/Redis, and Temporal replay/E2E suites live strictly under `platform/tests/adapters/` or `platform/tests/integration/<feature>/` (marked `pytest.mark.integration` / `pytest.mark.e2e`).
- **DRY & reusable test support:** Put shared builders, fake plugins, and scenario fixtures in `platform/tests/support/` (or feature-local `conftest.py`) and reuse them across tests instead of copy-pasting setup boilerplate or building `BaseTest` inheritance hierarchies.
- **Cohesive, focused feature tests:** Put every test — including review regressions — as a small, focused test function inside its owning feature test module (`test_<feature>.py`). Keep imports at module scope, test through public ports rather than poking `_private` attributes, and leave zero `@pytest.mark.skip`, `xfail`, or dead helpers.
- **Zero test code in production (`platform/src/`):** Never place test files (`test_*.py`, `conftest.py`), test-only/unregistered plugins, `pytest`/`unittest`/`mock` imports, or `PYTEST_CURRENT_TEST` runtime test switches inside `platform/src/`.

## 4. Mechanical Gates & Review Discipline

Run `./scripts/v4_gate.sh` after every implementation step **and after every review-fix pass** before declaring work complete. It enforces:
- Strict `ruff` lint (`E, F, I, UP, B, S, ASYNC, C901 <= 15, ERA001, PIE`) across all v4 production and test code.
- All architecture, boundary & anti-slop AST invariants (`platform/tests/architecture/`):
  - Lower-triangular DSM, SDK purity, top-of-file imports in production and M3+ tests, hexagonal pure-test isolation, zero forbidden-symbol ratchet, doc line budgets & relative links.
  - Zero dead/unimported v4 modules, zero unused private functions/classes/methods, zero commented-out code (`ERA001`), zero test files/functions/imports/switches in `platform/src/`, zero unregistered plugins in `src/plugins/`, zero hidden mutable module globals, zero cross-object `_private` attribute poking.
  - v4 production modules `<= 450` lines, functions `<= 90` lines, zero `eval`/`exec`, zero `# noqa: S`, zero private `_` kwargs on public APIs.
  - Zero new catch-all `test_*_review_regressions.py` / `test_*_pass*_regressions.py` dump files; M3+ test files `<= 600` lines, test functions `<= 200` lines.
- **Adversarial Review Gate:** Max **2 passes per milestone** (narrow `BLOCKING` rubric in `docs/v4-goal.md`). Every review pass audits **both** correctness/ADR invariants **and** `AGENTS.md` design/taste (rejecting band-aid patches, duplicated test boilerplate, or bloat). Never commit or push without explicit user instruction.
