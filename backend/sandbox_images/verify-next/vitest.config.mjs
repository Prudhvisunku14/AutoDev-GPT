// DevPilot's own Vitest configuration: a project's is not read. `@/` is Next.js's default import alias.
import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const root = fileURLToPath(new URL(".", import.meta.url));
import { existsSync } from "node:fs";
const source = existsSync(`${root}src`) ? `${root}src/` : root;

export default defineConfig({
  root,
  cacheDir: "/tmp/vite",
  plugins: [react()],
  resolve: { alias: { "@/": source }, preserveSymlinks: false },
  test: { environment: "jsdom", globals: true, include: ["**/*.{test,spec}.{js,jsx,ts,tsx}"], exclude: ["node_modules/**", ".next/**"], passWithNoTests: false },
});
