import config, { uiServer } from "./playwright.config.ts";

// The real backend starts separately so only that process needs the API key.
export default {
  ...config,
  testMatch: "live.spec.ts",
  timeout: 120_000,
  expect: { timeout: 45_000 },
  webServer: uiServer,
};
