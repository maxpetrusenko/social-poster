import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  oxc: false,
  esbuild: {
    jsx: "automatic",
    jsxImportSource: "react",
  },
  test: {
    environment: "happy-dom",
    globals: true,
    env: { X_POST_GATE_MODE: "off" },
    testTimeout: 10000,
    include: [
      "src/**/*.test.{ts,tsx}",
    ],
    setupFiles: [],
    coverage: {
      provider: "v8",
      reporter: ["text", "html", "lcov"],
      include: [
        "src/lib/providers/instagram-personal.ts",
        "src/lib/supabase/browser.ts",
      ],
      thresholds: {
        lines: 90,
        functions: 90,
        branches: 90,
        statements: 90,
      },
    },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
});
