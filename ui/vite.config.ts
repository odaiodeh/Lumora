import path from "path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const parsedDevPort = parseInt(process.env.DEV_PORT ?? "", 10);

export default defineConfig({
  plugins: [react()],
  server: {
    port: Number.isFinite(parsedDevPort) ? parsedDevPort : 5173,
    host: process.env.DEV_HOST || undefined,
    proxy: {
      "/api": {
        target: process.env.PLATFORM_HOST || "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/identity/api": {
        target: process.env.IDENTITY_HOST || "http://127.0.0.1:8001",
        changeOrigin: true,
        rewrite: (pathname) => pathname.replace(/^\/identity\/api/, "/api"),
      },
    },
  },
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "client", "src"),
    },
  },
  root: path.resolve(import.meta.dirname, "client"),
  build: {
    outDir: path.resolve(import.meta.dirname, "build"),
    emptyOutDir: true,
  },
});
