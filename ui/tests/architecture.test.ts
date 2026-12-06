import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const UI_ROOT = path.resolve(import.meta.dirname, "..");
const SRC_ROOT = path.join(UI_ROOT, "client", "src");

type LayerName = "contracts" | "ports" | "adapters" | "domain" | "features" | "shell";

const ALLOWED_LAYER_IMPORTS: Record<LayerName, ReadonlySet<LayerName>> = {
  contracts: new Set(["contracts"]),
  ports: new Set(["contracts", "ports"]),
  adapters: new Set(["contracts", "ports", "adapters"]),
  domain: new Set(["contracts", "domain"]),
  features: new Set(["contracts", "ports", "domain", "features"]),
  shell: new Set(["contracts", "ports", "adapters", "domain", "features", "shell"]),
};

const FORBIDDEN_V3_SYMBOLS = [
  "AgenticAIContext",
  "ConditionalRouteEditor",
  "ElementContracts",
  "ResourceCategory",
  "AgentRepository",
  "AgenticTemplates",
  "ScheduledWorkflows",
  "react-flow-renderer",
  "PreparedGraph",
  "BaseElementSpec",
  "ElementRegistry",
  "$ref:",
];

function walkSourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkSourceFiles(full));
    } else if (entry.isFile() && /\.(ts|tsx)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out.sort();
}

function classifyLayer(filePath: string): LayerName {
  const rel = path.relative(SRC_ROOT, filePath);
  const top = rel.split(path.sep)[0];
  if (
    top === "contracts" ||
    top === "ports" ||
    top === "adapters" ||
    top === "domain" ||
    top === "features" ||
    top === "shell"
  ) {
    return top;
  }
  return "shell";
}

function extractImportSpecifiers(code: string): string[] {
  const specifiers: string[] = [];
  const pattern = /(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?\s+from\s+)?["']([^"']+)["']/g;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(code)) !== null) {
    const spec = match[1];
    if (spec) specifiers.push(spec);
  }
  return specifiers;
}

function resolveLocalImport(fromFile: string, specifier: string): string | null {
  if (!specifier.startsWith(".") && !specifier.startsWith("@/")) return null;
  const base = specifier.startsWith("@/")
    ? path.join(SRC_ROOT, specifier.slice(2))
    : path.resolve(path.dirname(fromFile), specifier);
  const candidates = [
    base,
    `${base}.ts`,
    `${base}.tsx`,
    path.join(base, "index.ts"),
    path.join(base, "index.tsx"),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return candidate;
    }
  }
  return null;
}

describe("Lumora v4 UI 6-layer DSM, Hexagonal Boundaries & Anti-Slop Guards", () => {
  const files = walkSourceFiles(SRC_ROOT);

  it("enforces strictly lower-triangular 6-layer UI DSM with zero upward or forbidden peer imports", () => {
    const violations: string[] = [];
    for (const file of files) {
      const fromLayer = classifyLayer(file);
      const code = fs.readFileSync(file, "utf8");
      for (const spec of extractImportSpecifiers(code)) {
        const resolved = resolveLocalImport(file, spec);
        if (!resolved) {
          if (
            (fromLayer === "contracts" || fromLayer === "ports" || fromLayer === "domain") &&
            (spec === "react" || spec.startsWith("react-") || spec === "@xyflow/react")
          ) {
            violations.push(
              `${path.relative(SRC_ROOT, file)} (${fromLayer}) must not import UI library '${spec}'`,
            );
          }
          continue;
        }
        const toLayer = classifyLayer(resolved);
        if (!ALLOWED_LAYER_IMPORTS[fromLayer].has(toLayer)) {
          violations.push(
            `${path.relative(SRC_ROOT, file)} (${fromLayer}) illegally imports ${path.relative(SRC_ROOT, resolved)} (${toLayer})`,
          );
        }
      }
    }
    expect(violations).toEqual([]);
  });

  it("forbids direct fetch/axios calls outside adapters/", () => {
    const violations: string[] = [];
    for (const file of files) {
      const layer = classifyLayer(file);
      if (layer === "adapters") continue;
      const code = fs.readFileSync(file, "utf8");
      if (/\bfetch\s*\(/.test(code) || /\baxios\b/.test(code)) {
        violations.push(`${path.relative(SRC_ROOT, file)} uses direct fetch/axios outside adapters/`);
      }
    }
    expect(violations).toEqual([]);
  });

  it("contains zero legacy v3 forbidden symbols, zero any, and zero ts-ignore suppressions", () => {
    const violations: string[] = [];
    for (const file of files) {
      const rel = path.relative(SRC_ROOT, file);
      const code = fs.readFileSync(file, "utf8");
      for (const sym of FORBIDDEN_V3_SYMBOLS) {
        if (code.includes(sym)) {
          violations.push(`${rel} contains forbidden legacy v3 symbol '${sym}'`);
        }
      }
      if (/:\s*any\b|\bas\s+any\b|<any>/.test(code)) {
        violations.push(`${rel} uses forbidden TypeScript 'any'`);
      }
      if (/@ts-ignore|@ts-expect-error/.test(code)) {
        violations.push(`${rel} contains forbidden @ts-ignore / @ts-expect-error`);
      }
    }
    expect(violations).toEqual([]);
  });

  it("keeps every UI source file <= 400 lines", () => {
    const violations: string[] = [];
    for (const file of files) {
      const lines = fs.readFileSync(file, "utf8").split("\n").length;
      if (lines > 400) {
        violations.push(`${path.relative(SRC_ROOT, file)} has ${lines} lines (max 400)`);
      }
    }
    expect(violations).toEqual([]);
  });

  it("has zero dead/unimported modules and zero test doubles in production client/src/", () => {
    const testDoubleFiles = files
      .map((f) => path.relative(SRC_ROOT, f))
      .filter((rel) => /(^|\/)(inMemory|fake|mock|stub)[^/]*\.tsx?$/i.test(rel));
    expect(testDoubleFiles).toEqual([]);

    const roots = [path.join(SRC_ROOT, "main.tsx")];
    const visited = new Set<string>();
    const queue = [...roots];
    while (queue.length > 0) {
      const current = queue.pop()!;
      if (visited.has(current) || !fs.existsSync(current)) continue;
      visited.add(current);
      const code = fs.readFileSync(current, "utf8");
      for (const spec of extractImportSpecifiers(code)) {
        const resolved = resolveLocalImport(current, spec);
        if (resolved && !visited.has(resolved)) {
          queue.push(resolved);
        }
      }
    }
    const unimported = files
      .filter((f) => !visited.has(f))
      .map((f) => path.relative(SRC_ROOT, f));
    expect(unimported).toEqual([]);
  });
});
