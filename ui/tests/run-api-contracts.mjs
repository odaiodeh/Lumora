/** Compile and execute the v4 ControlPlaneClient API contract suite via Vite SSR build. */
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const suites = {
  contracts: "ui-contracts.ts",
};
const suite = process.argv[2] ?? "contracts";
if (!Object.hasOwn(suites, suite)) {
  throw new Error(`Unknown UI contract suite: ${suite}`);
}

const cache = join(root, "node_modules/.cache");
await mkdir(cache, { recursive: true });
const directory = await mkdtemp(join(cache, "lumora-v4-contracts-"));
try {
  await build({
    configFile: false,
    logLevel: "warn",
    resolve: { alias: { "@": join(root, "client/src") } },
    build: {
      ssr: join(root, "tests", suites[suite]),
      outDir: directory,
      rollupOptions: {
        output: { format: "cjs", exports: "named", entryFileNames: "contracts.cjs" },
      },
    },
  });
  const { default: verify } = createRequire(import.meta.url)(join(directory, "contracts.cjs"));
  await verify();
} catch (error) {
  console.error(error instanceof Error ? error.message : "UI contract verification failed");
  process.exitCode = 1;
} finally {
  await rm(directory, { recursive: true, force: true });
}
