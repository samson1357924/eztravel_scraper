import { randomUUID } from "node:crypto";
import { defineConfig } from "@playwright/test";

process.env.WEB_TEST_ID ??= randomUUID();
process.env.WEB_TEST_PASSWORD ??= randomUUID();
const desktop = "http://127.0.0.1:8765";
const mobile = "http://127.0.0.1:8766";
export default defineConfig({
  testDir: "e2e",
  workers: 1,
  timeout: 60000,
  expect: { timeout: 10000 },
  use: {
    timezoneId: "Asia/Taipei",
    locale: "zh-TW",
    serviceWorkers: "block",
  },
  projects: [
    {
      name: "desktop",
      use: { baseURL: desktop, viewport: { width: 1440, height: 1024 } },
    },
    {
      name: "mobile",
      use: {
        baseURL: mobile,
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      },
    },
  ],
  webServer: [desktop, mobile].map((baseURL) => ({
    command: "cd .. && python -m v3_tests.web_fixture " + new URL(baseURL).port,
    url: baseURL + "/healthz",
    gracefulShutdown: { signal: "SIGTERM" as const, timeout: 5000 },
  })),
});
