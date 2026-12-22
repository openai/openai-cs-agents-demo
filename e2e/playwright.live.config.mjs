import config, { uiServer } from "./playwright.config.mjs";

// The real backend starts separately so only that process needs the API key.
export default {
  ...config,
  testMatch: "live.spec.mjs",
  timeout: 120_000,
  expect: { timeout: 45_000 },
  webServer: uiServer,
};
