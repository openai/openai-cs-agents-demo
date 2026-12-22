import { readFileSync } from "node:fs";
import { defineConfig } from "@playwright/test";

const baseURL = "http://127.0.0.1:3104";
const manifest = new URL("../ui/.next/routes-manifest.json", import.meta.url);
const { rewrites }: { rewrites: { afterFiles: { source: string; destination: string }[] } } =
  JSON.parse(readFileSync(manifest, "utf8"));
// An ordinary build would send synthetic messages to the developer's backend.
for (const source of ["/chatkit", "/chatkit/:path*"]) {
  const route = rewrites.afterFiles.find((rule) => rule.source === source);
  if (route?.destination !== `http://127.0.0.1:8104${source}`) {
    throw new Error("Rebuild the UI with DEMO_BACKEND_PORT=8104 before testing.");
  }
}

export const uiServer = {
  command: "npm start -- --hostname 127.0.0.1 --port 3104",
  cwd: "../ui",
  url: baseURL,
  env: { DEMO_BACKEND_PORT: "8104", OPENAI_API_KEY: "" },
};

export default defineConfig({
  testMatch: "offline.spec.ts",
  use: { baseURL, serviceWorkers: "block" },
  webServer: [
    uiServer,
    {
      command:
        "uv run --offline --locked --no-env-file uvicorn offline:app --host 127.0.0.1 --port 8104",
      cwd: "../python-backend",
      url: "http://127.0.0.1:8104/health",
      env: {
        PYTHONPATH: "../e2e",
        DEMO_UI_PORT: "3104",
        OPENAI_API_KEY: "",
        CHATKIT_DB_PATH: ":memory:",
      },
    },
  ],
});
