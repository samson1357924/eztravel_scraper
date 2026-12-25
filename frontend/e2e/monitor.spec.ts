import { execFileSync } from "node:child_process";
import { expect, test, type Page } from "@playwright/test";
import type { AlertEvent } from "../src/api";

function tick(baseURL: string) {
  execFileSync(
    "python",
    ["-m", "v3_tests.web_fixture", new URL(baseURL).port, "tick"],
    { cwd: ".." },
  );
}

test("authenticated monitor lifecycle with offline prices and delivery", async ({
  page,
  baseURL,
}, info) => {
  const failures: string[] = [];
  page.on("pageerror", (e) => failures.push(e.message));
  page.on("response", (r) => {
    if (r.status() >= 400 && r.status() !== 401) failures.push(r.status() + " " + r.url());
  });
  await page.route("**/*", (route) => {
    if (new URL(route.request().url()).origin === baseURL)
      return route.continue();
    failures.push("external request");
    return route.abort();
  });
  const button = (name: string) =>
    page.getByRole("button", { name, exact: true });
  const fits = async () =>
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
  const capture = async (name: string) => {
    await fits();
    if (process.env.WEB_PREVIEWS)
      await page.screenshot({
        path:
          process.env.WEB_PREVIEWS +
          "/" +
          info.project.name +
          "-" +
          name +
          ".png",
        fullPage: true,
      });
  };
  await page.goto("/");
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  await page.getByLabel("管理密碼").fill("incorrect");
  await button("登入").click();
  await expect(page.getByRole("alert")).toBeVisible();
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  const report = page.getByRole("region", {name:"背景服務狀態"});
  await page.locator(".worker summary").click();
  await expect(report.getByText("今日已用 / 上限", {exact:false})).toContainText("0 / 800");
  await expect(report).toContainText("服務離線");
  await expect(report).toContainText("待投遞");
  await fits();
  await page.locator(".worker summary").click();
  await button("新增任務").click();
  await page.getByLabel("任務名稱").fill("大阪・冬季旅行");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByLabel("查詢模式").selectOption("detail");
  await page.getByLabel("天數").fill("45");
  await page.getByLabel("間隔（分鐘）").fill("1440");
  await expect(page.getByLabel("啟用排程")).toBeChecked();
  await capture("form");
  await button("建立任務").click();
  await expect(page).toHaveURL(/\/tasks\//);
  await expect(page.locator("h1")).toHaveText(/TPE.*KIX/);
  await button("立即執行").click();
  await button("取消執行").click();
  await expect(page.locator("article")).toContainText("已取消");
  await button("立即執行").click();
  await expect(button("取消執行")).toBeVisible();
  tick(baseURL!);
  await expect(page.locator("article")).toContainText("成功");
  await page.reload();
  const history = page.getByRole("table", { name: "票價歷史" });
  await expect(history).toContainText("EzTravel");
  await expect(history).toContainText("Ct");
  await expect(
    page.getByRole("button", { name: /^\d{4}-\d\d-\d\d/ }).first(),
  ).toBeVisible();
  await capture("overview");
  await expect(history).toContainText("可比較");
  await expect(history).toContainText("成功");
  const period = page.getByLabel("歷史觀測範圍");
  const recent = page.waitForResponse(r => r.url().includes("observed_since="));
  await period.selectOption("7");
  expect((await recent).ok()).toBe(true);
  await expect(history).toContainText("Ct");
  const trend = page.waitForResponse(r => r.url().includes("/price-trend?"));
  await period.selectOption("trend");
  expect((await trend).ok()).toBe(true);
  await expect(history).toContainText("EzTravel");
  await expect(page.getByLabel("圖表包含不可比較票價")).toHaveCount(0);
  await fits();
  await period.selectOption("");
  await page.getByLabel("票價來源").selectOption("Ct");
  await expect(history).not.toContainText("EzTravel");
  await expect(history).toContainText("Ct");
  // The task heading updates before its versioned reads finish. The next
  // write would invalidate those reads and correctly cause HTTP 409.
  const waitForTaskReads = async (path: string, version: number, withOffers: boolean, action: () => Promise<void>) => {
    const endpoints = withOffers ? ["fare-scopes", "calendar", "prices", "offers"] : ["calendar", "prices"];
    const reads = endpoints.map(endpoint =>
      page.waitForResponse(response => {
        const url = new URL(response.url());
        return url.pathname === path + "/" + endpoint && url.searchParams.get("version") === String(version);
      }),
    );
    const [responses] = await Promise.all([Promise.all(reads), action()]);
    for (const response of responses) {
      expect(response.ok(), response.status() + " " + response.url()).toBe(true);
    }
  };
  const updateTask = async (action: string, version: number, withOffers = false) => {
    const selected = page.locator('a[aria-current="page"][href^="/tasks/"]');
    const path = "/api/v1" + await selected.getAttribute("href");
    await waitForTaskReads(path, version, withOffers, () => button(action).click());
  };
  const detailPath = "/api/v1" + new URL(page.url()).pathname;
  const openOverview = (version: number) => waitForTaskReads(detailPath, version, true,
    () => page.getByRole("link", { name: "監控總覽" }).click());
  await page.context().clearCookies();
  await page.getByRole("link", { name: "通知設定" }).click();
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  await openOverview(1);
  await button("編輯任務").click();
  await page.getByLabel("任務名稱").fill("關西假期");
  await updateTask("儲存變更", 2, true);
  await expect(page.locator("article")).toContainText("關西假期");
  await button("停用").click();
  await button("確認停用").click();
  await expect(button("啟用")).toBeVisible();
  await page.getByRole("link", { name: "執行紀錄" }).click();
  await expect(page.getByText("已取消").first()).toBeVisible();
  await expect(page.getByText("成功", { exact: true }).first()).toBeVisible();
  await fits();
  await page.getByRole("link", { name: "通知設定" }).click();
  await button("設定 LINE").click();
  // On failed submission, forget both secrets but keep the operator's choice.
  await page.route("**/api/v1/channels/line", route => route.abort(), { times: 1 });
  const enabled = page.getByLabel("啟用通知");
  await enabled.uncheck();
  await page.getByLabel("LINE 存取權杖").fill("temporary-test-value");
  await page.getByLabel("LINE 使用者 ID").fill("temporary-test-id");
  await button("儲存設定").click();
  await expect(page.getByLabel("LINE 存取權杖")).toHaveValue("");
  await expect(page.getByLabel("LINE 使用者 ID")).toHaveValue("");
  await expect(enabled).not.toBeChecked();
  await enabled.check();
  await page.getByLabel("LINE 存取權杖").fill("offline-test-token");
  await page.getByLabel("LINE 使用者 ID").fill("offline-test-user");
  await button("儲存設定").click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await button("測試 LINE").click();
  await expect(page.getByText("測試待傳送")).toBeVisible();
  tick(baseURL!);
  await expect(page.getByText("測試已送達")).toBeVisible();
  expect(
    await (await page.request.get("/api/v1/channels")).text(),
  ).not.toContain("offline-test");
  await capture("notifications");

  // A worker may exit after persisting "sending". A manual retry must
  // remain reachable after reload, subject to the server-side cooldown.
  await page.route("**/api/v1/channels", async (route) => {
    const response = await route.fetch();
    const channels = await response.json();
    for (const channel of channels) {
      if (channel.channel === "line") channel.test = "sending";
    }
    await route.fulfill({ response, json: channels });
  });
  await page.reload();
  await expect(button("測試 LINE")).toBeEnabled();
  await openOverview(3);
  await button("編輯任務").click();
  await button("刪除任務").click();
  await button("確認刪除").click();
  await expect(page.getByText("尚無監控任務")).toBeVisible();

  let checks = 0;
  page.on("request", request => {
    if (request.url().includes("/calendar-status?")) checks++;
  });
  await button("新增任務").click();
  await expect(page.getByLabel("查詢模式")).toHaveValue("calendar");
  await page.getByLabel("任務名稱").fill("離線日曆");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("NRT");
  await page.getByLabel("啟用排程").uncheck();
  await button("建立任務").click();
  await expect(button("檢查日曆匯入狀態")).toBeVisible();
  expect(checks).toBe(0);
  await button("檢查日曆匯入狀態").click();
  await expect(page.getByText("有價或售罄 0 / 7 天", {exact:false})).toBeVisible();
  await page.getByText("待匯入 7 天", {exact:false}).click();
  await fits();
  expect(checks).toBe(1);
  await button("編輯任務").click();
  await page.getByLabel("日期區間").selectOption("fixed");
  await page.getByLabel("開始日期").fill("2000-01-01");
  await page.getByLabel("結束日期").fill("2000-01-02");
  await expect(page.getByText(/排程預覽.*出發日已過/)).toBeVisible();
  await updateTask("儲存變更", 2);
  await expect(button("立即執行")).toBeDisabled();
  await expect(button("啟用")).toBeDisabled();
  await button("編輯任務").click();
  await page.getByLabel("日期區間").selectOption("rolling");
  await updateTask("儲存變更", 3);
  await expect(button("立即執行")).toBeEnabled();
  await button("啟用").click();
  await updateTask("確認啟用", 4);
  await expect(button("停用")).toBeVisible();
  await button("編輯任務").click();
  await page.getByLabel("間隔（分鐘）").fill("180");
  await expect(page.getByText(/排程預覽.*儲存後 180 分鐘/)).toBeVisible();
  await updateTask("儲存變更", 5);
  await expect(page.locator("article")).toContainText("每 3 小時");
  await button("編輯任務").click();
  await button("刪除任務").click();
  await button("確認刪除").click();
  await expect(page.getByText("尚無監控任務")).toBeVisible();
  await button("登出").click();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  expect(failures).toEqual([]);
});

test("a rejected logout retries with the current session", async ({
  page,
}) => {
  const password = page.getByLabel("管理密碼");
  const logout = page.getByRole("button", { name: "登出" });
  const login = async () => {
    await password.fill(process.env.WEB_TEST_PASSWORD!);
    await page.getByRole("button", { name: "登入" }).click();
    await expect(logout).toBeVisible();
  };
  await page.goto("/");
  await login();
  await page.route(
    "**/api/v1/logout",
    (route) => route.fulfill({ status: 403, json: {} }),
    { times: 1 },
  );
  const rejected = page.waitForResponse(
    (r) => r.url().endsWith("/api/v1/logout") && r.status() === 403,
  );
  await logout.click();
  await rejected;
  await expect(password).toHaveValue("");
  await expect(page.getByRole("navigation")).toHaveCount(0);
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  await login();
  await logout.click();
  await expect(password).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
});

test("two rejected logout attempts keep the workspace and show a retryable error", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入" }).click();
  const logout = page.getByRole("button", { name: "登出" });
  let attempts = 0;
  await page.route("**/api/v1/logout", route => {
    attempts++;
    return route.fulfill({ status: 403, json: {} });
  });
  await logout.click();
  await expect(page.getByText("登出未完成，請稍後再試")).toBeVisible();
  await expect(page.getByRole("navigation")).toBeVisible();
  await expect(page.getByLabel("管理密碼")).toHaveCount(0);
  expect(attempts).toBe(2);
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(200);

  await page.unroute("**/api/v1/logout");
  await logout.click();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
});

function gate() {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  return { pending, release };
}

async function pauseRequest(page: Page, pattern: string) {
  const pause = gate();
  await page.route(pattern, async route => {
    await pause.pending;
    await route.continue();
  });
  return { started: page.waitForRequest(pattern), release: pause.release };
}

async function createManualTask(page: Page) {
  const click = (name: string) => page.getByRole("button", { name, exact: true }).click();
  await click("新增任務");
  await page.getByLabel("任務名稱").fill("工作階段測試");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByLabel("啟用排程").uncheck();
  await click("建立任務");
  await expect(page).toHaveURL(/\/tasks\//);
}

test("a stale save after logout cannot trigger task recovery during the next login", async ({ page }) => {
  const click = (name: string) => page.getByRole("button", { name, exact: true }).click();
  const password = page.getByLabel("管理密碼");
  await page.goto("/");
  await password.fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await createManualTask(page);
  await click("編輯任務");
  await page.getByLabel("任務名稱").fill("舊工作階段");
  const saved = gate();
  const deliver = gate();
  await page.route("**/api/v1/tasks/*", async route => {
    if (route.request().method() !== "PUT") return route.continue();
    const response = await route.fetch();
    expect(response.ok()).toBe(true);
    saved.release();
    await deliver.pending;
    await route.fulfill({ response });
  });
  await click("儲存變更");
  await saved.pending;
  await click("取消");
  // The runs page never requests task details, even after signing in again.
  await page.getByRole("link", { name: "執行紀錄", exact: true }).click();
  await click("登出");
  await password.fill(process.env.WEB_TEST_PASSWORD!);
  const unexpected: string[] = [];
  page.on("request", request => {
    if (request.method() === "GET" && /\/api\/v1\/tasks\/[^/]+$/.test(request.url()))
      unexpected.push(request.url());
  });
  const login = await pauseRequest(page, "**/api/v1/login");
  await click("登入");
  await login.started;
  const received = page.waitForResponse(response => response.request().method() === "PUT");
  deliver.release();
  await (await received).finished();
  await expect(password).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  login.release();
  await expect(page.getByRole("heading", { name: "執行紀錄" })).toBeVisible();
  expect(unexpected).toEqual([]);
});

test("logout retries the new tab's session despite a concurrent stale write", async ({ page, context }) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入" }).click();
  await expect(page.getByRole("button", { name: "登出" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "跳至主要內容" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();

  await createManualTask(page);
  const second = await context.newPage();
  await second.goto("/");
  await expect(second.getByRole("button", { name: "登出" })).toBeVisible();
  await second.getByRole("button", { name: "登出" }).click();
  await expect(second.getByLabel("管理密碼")).toBeVisible();
  await second.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await second.getByRole("button", { name: "登入" }).click();
  await expect(second.getByRole("button", { name: "登出" })).toBeVisible();

  let logouts = 0;
  page.on("request", request => {
    if (request.url().endsWith("/api/v1/logout")) logouts++;
  });
  const write = await pauseRequest(page, "**/api/v1/tasks/*/runs?*");
  const refresh = await pauseRequest(page, "**/api/v1/session");
  await page.getByRole("button", { name: "立即執行" }).click();
  await write.started;
  await page.getByRole("button", { name: "登出" }).click();
  await refresh.started;
  write.release();
  await expect(page.locator("article").getByRole("alert")).toContainText("請重新登入");
  refresh.release();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
  expect(logouts).toBe(2);
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  await page.reload();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入" }).click();
  await expect(page.getByRole("button", { name: "登出" })).toBeVisible();
});

test("failed refreshes hide stale results and allow recovery", async ({ page, baseURL }) => {
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  await button("新增任務").click();
  await page.getByLabel("任務名稱").fill("測試航線");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByLabel("查詢模式").selectOption("detail");
  await button("建立任務").click();
  await expect(page).toHaveURL(/\/tasks\//);
  const taskURL = page.url();
  await button("立即執行").click();
  await expect(button("取消執行")).toBeVisible();
  tick(baseURL!);
  await expect(page.locator("article")).toContainText("成功");
  await page.reload();
  await expect(page.getByRole("table", { name: "票價歷史" })).toBeVisible();
  await expect(page.getByText("已取得完整紀錄中的最低價")).toBeVisible();

  const revisitTask = async () => {
    // Let the cached data become stale, then return to this exact task.
    await page.waitForTimeout(2100);
    await page.getByRole("link", { name: "執行紀錄", exact: true }).click();
    await expect(page.getByRole("heading", { name: "執行紀錄" })).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL(taskURL);
  };
  await page.route("**/api/v1/tasks/*/calendar?*", route => route.fulfill({ status: 409, json: {} }));
  await page.route("**/api/v1/runs?*", route => route.fulfill({ status: 500, json: {} }));
  await revisitTask();
  await expect(button("重新載入票價日曆")).toBeVisible();
  await expect(page.getByText("已取得完整紀錄中的最低價")).toHaveCount(0);
  await expect(page.getByRole("table", { name: "票價歷史" })).toHaveCount(0);
  await expect(button("重新載入執行紀錄")).toBeVisible();
  await expect(button("立即執行")).toBeDisabled();
  await expect(page.getByText("尚無執行紀錄")).toHaveCount(0);
  await page.unroute("**/api/v1/tasks/*/calendar?*");
  await page.unroute("**/api/v1/runs?*");
  await button("重新載入票價日曆").click();
  await button("重新載入執行紀錄").click();
  await expect(page.getByRole("table", { name: "票價歷史" })).toBeVisible();
  await expect(button("立即執行")).toBeEnabled();

  await page.route("**/api/v1/tasks/*/prices?*", route => route.fulfill({ status: 500, json: {} }));
  await revisitTask();
  await expect(button("重新載入票價歷史")).toBeVisible();
  await expect(page.getByRole("table", { name: "票價歷史" })).toHaveCount(0);
  await page.unroute("**/api/v1/tasks/*/prices?*");
  await button("重新載入票價歷史").click();
  await expect(page.getByRole("table", { name: "票價歷史" })).toBeVisible();

  await button("編輯任務").click();
  await page.getByLabel("任務名稱").fill("尚未儲存");
  await page.route("**/api/v1/tasks/*", route => route.fulfill({ status: 401, json: {} }), { times: 1 });
  await button("儲存變更").click();
  await expect(page.getByText("登入已過期，未儲存的變更已遺失，請重新登入。")).toBeVisible();
  await expect(page.getByLabel("任務名稱")).toHaveCount(0);
  await expect(page.getByLabel("管理密碼")).toHaveValue("");
});

test("delivery recovery modal confirms, retains errors across refetch, and polls retry state", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入", exact: true }).click();
  await expect(page.getByRole("button", { name: "登出" })).toBeVisible();

  let eventState: AlertEvent[] = [
    {
      id: "ev-1",
      task_id: "task-1",
      run_id: "run-1",
      created_at: "2028-01-01T00:00:00Z",
      dedupe_key: "k1",
      rule: "target",
      payload: {
        task_id: "task-1",
        origin: "TPE",
        destination: "KIX",
        source: "Ct",
        mode: "detail",
        departure_date: "2028-02-01",
        observed_at: "2028-01-01T00:00:00Z",
        verified: true,
        currency: "TWD",
        version: 1,
        task_version: 1,
        generation: 0,
        price_minor: 450000,
        baseline_minor: 500000,
        reasons: ["target"],
      },
      deliveries: [
        {
          id: "d-line",
          event_id: "ev-1",
          channel: "line",
          status: "failed",
          attempts: 3,
          failure_reason: "exhausted",
          recovered_at: null,
          next_attempt_at: null,
          updated_at: "2028-01-01T00:06:00Z",
        },
        {
          id: "d-tg",
          event_id: "ev-1",
          channel: "telegram",
          status: "failed",
          attempts: 3,
          failure_reason: "exhausted",
          recovered_at: null,
          next_attempt_at: null,
          updated_at: "2028-01-01T00:06:00Z",
        },
      ],
    },
  ];
  let showEvents = false;
  let eventsCalls = 0;
  await page.route("**/api/v1/events*", async (route) => {
    if (!showEvents) return route.fulfill({ json: [] });
    eventsCalls++;
    if (eventsCalls >= 4 && eventState[0].deliveries[1].status === "retry") {
      eventState = [
        {
          ...eventState[0],
          deliveries: [
            eventState[0].deliveries[0],
            {
              ...eventState[0].deliveries[1],
              status: "sent",
              attempts: 4,
              next_attempt_at: null,
            },
          ],
        },
      ];
    }
    await route.fulfill({ json: eventState });
  });

  let releasePending!: () => void;
  let lineAttempts = 0;
  await page.route("**/api/v1/deliveries/*/recover", async (route) => {
    const url = route.request().url();
    if (url.endsWith("/d-line/recover")) {
      lineAttempts++;
      if (lineAttempts === 1) {
        await new Promise<void>((resolve) => {
          releasePending = resolve;
        });
        await route.fulfill({ status: 404, json: {} });
        return;
      }
      eventState = [
        {
          ...eventState[0],
          deliveries: [
            {
              ...eventState[0].deliveries[0],
              status: "retry",
              recovered_at: "2028-01-01T00:07:00Z",
              next_attempt_at: "2028-01-01T00:07:00Z",
            },
            eventState[0].deliveries[1],
          ],
        },
      ];
      await route.fulfill({ json: eventState[0].deliveries[0] });
      return;
    }
    eventState = [
      {
        ...eventState[0],
        deliveries: [
          eventState[0].deliveries[0],
          {
            ...eventState[0].deliveries[1],
            status: "retry",
            failure_reason: null,
            recovered_at: "2028-01-01T00:07:00Z",
            next_attempt_at: "2028-01-01T00:08:00Z",
          },
        ],
      },
    ];
    await route.fulfill({ status: 409, json: {} });
  });

  await page.clock.install();
  await page.getByRole("link", { name: "通知設定" }).click();
  await expect(page.getByText("尚無通知紀錄")).toBeVisible();
  showEvents = true;
  await page.clock.fastForward(15000);
  await expect(page.getByRole("button", { name: "補送一次 LINE" })).toBeVisible();
  await page.clock.resume();
  await page.getByRole("button", { name: "補送一次 LINE" }).click();
  await expect(page.getByRole("dialog")).toContainText("收件人可能收到重複訊息");
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(lineAttempts).toBe(0);

  await page.getByRole("button", { name: "補送一次 LINE" }).click();
  const confirmBtn = page.getByRole("button", { name: "確認補送", exact: true });
  await confirmBtn.click();
  await expect(confirmBtn).toBeDisabled();
  releasePending();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.getByText("找不到這筆投遞或所屬任務已刪除，無法補送。")).toBeVisible();

  await page.getByRole("button", { name: "補送一次 Telegram" }).click();
  await page.getByRole("button", { name: "確認補送", exact: true }).click();
  await expect(page.getByRole("button", { name: "補送一次 Telegram" })).toHaveCount(0);
  await expect(
    page.getByText("無法補送，請確認通知尚未過期、尚未補送且原收件設定仍啟用並未變更。"),
  ).toBeVisible();
  await expect(page.getByText("Telegram\u2003已送達")).toBeVisible({ timeout: 10000 });

  await page.getByRole("button", { name: "補送一次 LINE" }).click();
  await page.getByRole("button", { name: "確認補送", exact: true }).click();
  await expect(page.getByText("找不到這筆投遞或所屬任務已刪除，無法補送。")).toHaveCount(0);
});

test("schedule conflict preserves edits and requires confirmation of the refreshed preview", async ({ page, baseURL }) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入", exact: true }).click();
  await page.getByRole("button", { name: "新增任務", exact: true }).click();
  await page.getByLabel("任務名稱").fill("測試排程");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByRole("button", { name: "建立任務", exact: true }).click();
  await expect(page).toHaveURL(/\/tasks\//);
  await page.getByRole("button", { name: "編輯任務", exact: true }).click();
  await page.getByLabel("任務名稱").fill("保留的修改");
  const preview = page.getByText(/排程預覽/);
  await expect(preview).toContainText("保留原排程");
  const original = await preview.textContent();
  const expected: string[] = [];
  await page.route("**/api/v1/tasks/*", async route => {
    const request = route.request();
    if (request.method() === "PUT") {
      expected.push(request.postDataJSON().expected_next_run_at);
      // Advance the real schedule after the preview but before the write.
      if (expected.length === 1) tick(baseURL!);
    }
    await route.continue();
  });
  const save = page.getByRole("button", { name: "儲存變更", exact: true });
  await save.click();
  await expect(page.getByRole("alert")).toContainText("排程已變更");
  await expect(page.getByLabel("任務名稱")).toHaveValue("保留的修改");
  await expect(preview).not.toHaveText(original!);
  expect(expected).toHaveLength(1);
  await save.click();
  await expect(page.locator("article")).toContainText("保留的修改");
  expect(expected).toHaveLength(2);
  expect(Date.parse(expected[1])).toBeGreaterThan(Date.parse(expected[0]));
});

test("hides stale health in the report and editor while a refresh is pending", async ({ page }) => {
  await page.clock.install()
  await page.goto("/")
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!)
  await page.getByRole("button", { name: "登入", exact: true }).click()
  await page.locator(".worker summary").click()
  const report = page.locator(".worker .info")
  await expect(report).toContainText("今日已用 / 上限")
  await page.locator(".worker summary").click()
  await page.getByRole("button", { name: "新增任務", exact: true }).click()
  await page.getByLabel("查詢模式").selectOption("detail")
  await expect(page.getByText(/目前已儲存的啟用任務合計每日約/)).toBeVisible()

  // Keep the last successful value in the cache while the next poll hangs.
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.route("**/api/v1/health", async route => {
    await pending
    await route.abort()
  })
  try {
    const refresh = page.waitForRequest("**/api/v1/health")
    await page.clock.fastForward(50_000)
    await refresh
    await expect(page.getByText(/目前已儲存的啟用任務合計每日約/)).toHaveCount(0)
    await page.getByRole("button", { name: "取消", exact: true }).click()
    await page.locator(".worker summary").click()
    await expect(report).toContainText("資料已過期")
    await expect(report).not.toContainText("今日已用 / 上限")
  } finally {
    release()
  }
})

async function openManualEditor(page: Page, freshLoad = false) {
  await page.clock.install();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入", exact: true }).click();
  await createManualTask(page);
  // A newly created task can render from mutation data while a GET is in
  // flight. Start polling tests with an empty query cache so the editor
  // cannot open until the initial GET has completed.
  if (freshLoad) await page.reload();
  await page.getByRole("button", { name: "編輯任務", exact: true }).click();
}

test("task poll failure preserves the draft and blocks saving until recovery", async ({ page }) => {
  await openManualEditor(page, true);
  const name = page.getByLabel("任務名稱");
  const save = page.getByRole("button", { name: "儲存變更", exact: true });
  await name.fill("等待恢復");
  await expect(save).toBeEnabled();
  const task = "/api/v1" + new URL(page.url()).pathname;
  await page.route(task, route => route.fulfill({ status: 503 }), { times: 1 });
  const failed = page.waitForResponse(task);
  await page.clock.fastForward(16_000);
  expect((await failed).status()).toBe(503);
  await expect(save).toBeDisabled();
  await expect(name).toHaveValue("等待恢復");
  const recovered = page.waitForResponse(task);
  await page.clock.fastForward(16_000);
  expect((await recovered).ok()).toBe(true);
  await expect(save).toBeEnabled();
  await expect(name).toHaveValue("等待恢復");
  await save.click();
  await expect(page.locator("article .task-name")).toHaveText("等待恢復");
});

for (const switchTasks of [false, true]) {
  test(`late PUT after cancel cannot close a reopened editor (${switchTasks ? "other task" : "same task"})`, async ({ page }) => {
    await openManualEditor(page);
    const name = page.getByLabel("任務名稱");
    const click = (label: string) => page.getByRole("button", { name: label, exact: true }).click();
    const previousURL = page.url();
    const previousName = switchTasks ? "其他任務的修改" : "前次修改";
    const deliver = gate();
    await page.route("**/api/v1/tasks/*", async route => {
      if (route.request().method() !== "PUT") return route.continue();
      await deliver.pending;
      await route.continue();
    });
    const started = page.waitForRequest(request => request.method() === "PUT");
    try {
      await name.fill(previousName);
      await click("儲存變更");
      await started;
      await click("取消");
      if (switchTasks) {
        await createManualTask(page);
        await expect(page).not.toHaveURL(previousURL);
      }
      await click("編輯任務");
      await name.fill("新草稿");
    } finally {
      deliver.release();
    }
    await expect(page.locator("aside .truncate")).toContainText([previousName]);
    await expect(name).toHaveValue("新草稿");
    const save = page.getByRole("button", { name: "儲存變更", exact: true });
    if (switchTasks) await expect(save).toBeEnabled();
    else await expect(save).toBeDisabled();
  });
}

for (const failure of [false, true]) {
  test(`late 409 recovery cannot override a newer ${failure ? "failure" : "version"}`, async ({ page }) => {
    await openManualEditor(page);
    const task = "/api/v1" + new URL(page.url()).pathname;
    const click = (name: string) => page.getByRole("button", { name, exact: true }).click();
    const held = gate();
    const started = gate();
    let reads = 0;
    await page.route(task, async route => {
      if (route.request().method() === "PUT") return route.fulfill({status: 409});
      const read = ++reads;
      if (read === 3 && failure) return route.fulfill({status: 503});
      const response = await route.fetch();
      const data = await response.json();
      if (read === 1) {
        started.release();
        await held.pending;
      }
      await route.fulfill({response, json: {...data, version: data.version + (read === 3 ? 2 : 1)}});
    });
    const name = page.getByLabel("任務名稱");
    const ttl = page.getByLabel("票價通知時效（分鐘）");
    const save = page.getByRole("button", {name: "儲存變更", exact: true});
    const remove = page.getByRole("button", {name: "刪除任務", exact: true});
    try {
      await name.fill("原草稿");
      await save.click();
      await started.pending;
      await click("取消");
      const poll = page.waitForResponse(task);
      await page.clock.fastForward(16_000);
      await poll;
      await click("編輯任務");
      await name.fill("新草稿");
      await ttl.fill("93");
      await expect(save).toBeEnabled();
      await page.clock.fastForward(16_000);
      await expect(save).toBeDisabled();
      await expect(remove).toBeDisabled();
      const late = page.waitForResponse(task);
      held.release();
      await (await late).finished();
    } finally {
      held.release();
    }
    await page.clock.fastForward(500);
    await expect(name).toHaveValue("新草稿");
    await expect(ttl).toHaveValue("93");
    await expect(save).toBeDisabled();
    await expect(remove).toBeDisabled();
  });
}

test("a delayed delete cannot navigate away from another draft", async ({page}) => {
  await openManualEditor(page);
  const click = (name: string) => page.getByRole("button", { name, exact: true }).click();
  const task = "/api/v1" + new URL(page.url()).pathname;
  const held = gate();
  await page.route(url => url.pathname === task, async route => {
    if (route.request().method() === "DELETE") await held.pending;
    await route.continue();
  });
  const started = page.waitForRequest(request => request.method() === "DELETE");
  try {
    await click("刪除任務");
    await click("確認刪除");
    await started;
    await click("返回");
    await click("取消");
    await createManualTask(page);
    await click("編輯任務");
    await page.getByLabel("任務名稱").fill("保留新任務");
    const refreshed = page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/tasks");
    held.release();
    await refreshed;
    await expect(page.getByLabel("任務名稱")).toHaveValue("保留新任務");
  } finally {
    held.release();
  }
});

test("toggle confirmation stays blocked during a failed poll", async ({page}) => {
  await openManualEditor(page, true);
  await page.getByRole("button", {name: "取消", exact: true}).click();
  await page.getByRole("button", {name: "啟用", exact: true}).click();
  const confirm = page.getByRole("button", {name: "確認啟用"});
  const task = "/api/v1" + new URL(page.url()).pathname;
  await page.route(task, route => route.fulfill({status: 503}), {times: 1});
  await page.clock.fastForward(16_000);
  await expect(confirm).toBeDisabled();
  await page.clock.fastForward(16_000);
  await expect(confirm).toBeEnabled();
});

test("direct-only task retains its filter in the editor and booking link", async ({page}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  const enrich = page.getByRole("combobox", { name: "補查購票條件" });
  const retry = page.getByRole("checkbox", { name: "明細逾時重試" });
  await expect(retry).toHaveCount(0);
  await expect(enrich).toHaveCount(0);
  await expect(page.getByLabel("僅限直飛")).not.toBeChecked();
  await page.getByLabel("查詢模式").selectOption("detail");
  await page.getByLabel("僅限直飛").check();
  await page.getByLabel("天數").fill("1");
  await expect(enrich).toHaveValue("notify");
  await expect(page.getByText(/每輪最多 2 筆請求，每日約 48 筆/)).toBeVisible();
  await expect(retry).not.toBeChecked();
  await enrich.selectOption("always");
  await expect(page.getByText(/每輪每個出發日最多增加 6 筆請求/)).toBeVisible();
  await expect(page.getByText(/每輪最多 8 筆請求，每日約 192 筆/)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await retry.check();
  await page.getByLabel("天數").fill("2");
  await expect(page.getByText(/每輪最多 17 筆請求，每日約 408 筆/)).toBeVisible();
  await page.getByLabel("天數").fill("1");
  await expect(page.getByText(/每輪最多 9 筆請求，每日約 216 筆/)).toBeVisible();
  await page.getByLabel("任務名稱").fill("亞庇直飛測試");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("BKI");
  await page.getByLabel("啟用排程").uncheck();
  await click("建立任務");
  await expect(page.locator("article")).toContainText("明細票價 · 僅直飛");
  await expect(page.getByRole("link",{name:"前往訂票"})).toHaveAttribute("href",/direct=true/);
  await click("編輯任務");
  await expect(page.getByLabel("僅限直飛")).toBeChecked();
  await expect(page.getByLabel("僅限直飛")).toBeEnabled();
  await page.getByLabel("查詢模式").selectOption("calendar");
  await expect(page.getByLabel("僅限直飛")).toBeChecked();
  await page.getByLabel("查詢模式").selectOption("detail");
  await expect(enrich).toHaveValue("always");
  await expect(retry).toBeChecked();
  await retry.uncheck();
  await enrich.selectOption("never");
  await page.getByLabel("任務名稱").fill("亞庇直飛測試更新");
  await click("儲存變更");
  await expect(page.locator("article .task-name")).toHaveText("亞庇直飛測試更新");
  await page.reload();
  await click("編輯任務");
  await expect(enrich).toHaveValue("never");
  await expect(retry).not.toBeChecked();
})

test("calendar warns before disabling an existing detail task's baggage and source options", async ({page}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  const mode = page.getByLabel("查詢模式");
  const baggage = page.getByLabel("查詢託運行李額度");
  const retry = page.getByLabel("明細逾時重試");
  const enrich = page.getByLabel("補查購票條件");
  const warning = page.getByText(/儲存日曆任務會停用/);
  await expect(mode).toHaveValue("calendar");
  await expect(warning).toHaveCount(0);
  await mode.selectOption("detail");
  await page.getByLabel("任務名稱").fill("直飛日曆行李草稿");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("BKI");
  await page.getByLabel("啟用排程").uncheck();
  await page.getByLabel("僅限直飛").check();
  await enrich.selectOption("always");
  await retry.check();
  await baggage.check();
  await click("建立任務");
  await expect(page.locator("article")).toContainText("明細票價 · 僅直飛");
  await click("編輯任務");
  await mode.selectOption("calendar");
  await expect(warning).toContainText("Ct 來源、明細逾時重試、補查購票條件、查詢託運行李額度");
  await mode.selectOption("detail");
  await expect(baggage).toBeChecked();
  await expect(retry).toBeChecked();
  await expect(enrich).toHaveValue("always");
  await expect(page.getByLabel("Ct", {exact:true})).toBeChecked();
  await mode.selectOption("calendar");
  await click("儲存變更");
  await expect(page.locator("article")).toContainText("日曆參考價 · 僅直飛");
  const saved = await (await page.request.get("/api/v1" + new URL(page.url()).pathname)).json();
  expect(saved.spec).toMatchObject({
    mode:"calendar", direct_only:true, sources:["EzTravel"], retry_timeouts:false,
    enrich_conditions:false, notify_baggage:false, best_fare:false,
  });
  await page.reload();
  await click("編輯任務");
  await expect(mode).toHaveValue("calendar");
  await expect(warning).toHaveCount(0);
});

test("calendar preserves direct scope and confirms leaving best fare", async ({page}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await page.getByLabel("易遊網單程網址").fill("https://flight.eztravel.com.tw/tickets-oneway-tpe-spk/?outbounddate=23%2F08%2F2099&adults=1&direct=true&searchbox=t");
  await click("套用至表單");
  const mode = page.getByLabel("查詢模式");
  const direct = page.getByLabel("僅限直飛");
  const best = page.getByLabel("跨來源最低價提醒");
  page.once("dialog", dialog => dialog.dismiss());
  await mode.selectOption("calendar");
  await expect(mode).toHaveValue("detail");
  await expect(best).toBeChecked();
  for (let attempt = 0; attempt < 2; attempt++) {
    page.once("dialog", dialog => dialog.accept());
    await mode.selectOption("calendar");
    await expect(page.getByText(/網站日曆不提供來源選擇/)).toBeVisible();
    await expect(direct).toBeChecked();
    await expect(best).toHaveCount(0);
    if (!attempt) {
      await mode.selectOption("detail");
      await expect(best).toBeChecked();
      await expect(direct).toBeChecked();
    }
  }
  await direct.uncheck();
  await direct.check();
  await page.getByLabel("啟用排程").uncheck();
  const request = page.waitForRequest(r => r.method() === "POST" && r.url().endsWith("/tasks"));
  await click("建立任務");
  expect((await request).postDataJSON()).toMatchObject({
    mode:"calendar", direct_only:true, sources:["EzTravel"], best_fare:false,
    observe:false, pair_with:null, enabled:false,
  });
  await expect(page.locator("article")).toContainText("日曆參考價 · 僅直飛");
  await click("編輯任務");
  await expect(mode).toHaveValue("calendar");
  await expect(direct).toBeChecked();
})

test("preview and apply a one-way link with best fare alerts", async ({page, baseURL}) => {
  const unexpected: string[] = [];
  await page.route("**/*", route => {
    const request = route.request();
    if (new URL(request.url()).origin === baseURL && !(request.method() === "POST" && new URL(request.url()).pathname.endsWith("/runs")))
      return route.continue();
    unexpected.push(request.url());
    return route.abort();
  });
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  const link = page.getByLabel("易遊網單程網址");
  await link.fill("https://flight.eztravel.com.tw/tickets-oneway-tpe-kix/?outbounddate=23%2F08%2F2099&adults=1&direct=true&searchbox=t");
  await expect(page.getByText(/TPE → KIX · 2099-08-23/)).toBeVisible();
  await expect(page.getByLabel("出發地")).toHaveValue("");
  await click("套用至表單");
  await expect(page.getByText(/未標示時供應商身分未知/)).toBeVisible();
  expect(unexpected).toEqual([]);
  await expect(page.getByLabel("僅限直飛")).toBeChecked();
  await expect(page.getByLabel("跨來源最低價提醒")).toBeChecked();
  await page.getByLabel("啟用排程").uncheck();
  await click("建立任務");
  await expect(page.locator("article")).toContainText("首次與歷史新低");
  await click("編輯任務");
  await expect(page.getByLabel("出發地")).not.toBeEditable();
  await expect(page.getByLabel("開始日期")).not.toBeEditable();
  await expect(page.getByLabel("跨來源最低價提醒")).toBeEnabled();
  await expect(page.getByLabel("EzTravel")).toBeDisabled();
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
})

test("unused filters toggle both ways until a competing enqueue", async ({page, baseURL}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await page.getByLabel("查詢模式").selectOption("detail");
  await page.getByLabel("任務名稱").fill("尚未執行");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByLabel("啟用排程").uncheck();
  await click("建立任務");
  await expect(page).toHaveURL(/\/tasks\//);
  const url = "/api/v1" + new URL(page.url()).pathname;
  const direct = page.getByLabel("僅限直飛");
  const best = page.getByLabel("跨來源最低價提醒");
  for (const value of [true, false]) {
    await click("編輯任務");
    await expect(direct).toBeChecked({checked:!value});
    await expect(best).toBeChecked({checked:!value});
    await direct.setChecked(value);
    await best.setChecked(value);
    if (value) await page.getByLabel("開始日期").fill("2099-08-23");
    await click("儲存變更");
    await expect(page.getByRole("dialog")).toHaveCount(0);
    expect((await (await page.request.get(url)).json()).spec).toMatchObject({
      direct_only:value, best_fare:value, enabled:false, start_date:"2099-08-23", end_date:"2099-08-23",
    });
  }
  await click("編輯任務");
  await page.getByLabel("結束日期").fill("2099-08-25");
  await page.getByLabel("目標價（元）").fill("3500");
  const preview = page.locator(".rule-preview");
  await expect(preview).toContainText("目標價 ≤ 3500 元");
  await expect(preview).toContainText("高於上次即時通知價");
  await page.getByLabel("自訂通知規則").check();
  await expect(preview).not.toContainText("高於上次即時通知價");
  await expect(preview).toContainText("舊版明細通知價");
  await page.getByLabel("自訂通知規則").uncheck();
  await direct.check();
  await best.check();
  await page.getByLabel("任務名稱").fill("保留草稿");
  const {csrf} = await (await page.request.get("/api/v1/session")).json();
  const headers = {Origin:baseURL!, "X-CSRF-Token":csrf};
  // Queue against the same task version immediately before the real PUT.
  let run: string | undefined;
  await page.route("**" + url, async route => {
    if (route.request().method() === "PUT" && !run) {
      const reply = await page.request.post(url + "/runs", {headers, data:{}});
      expect(reply.ok()).toBe(true);
      run = (await reply.json()).id;
    }
    await route.continue();
  });
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toContainText(/排隊或執行/);
  await expect(page.getByLabel("任務名稱")).toHaveValue("保留草稿");
  expect((await (await page.request.get(url)).json()).spec.direct_only).toBe(false);
  await expect(page.getByRole("button", {name:"儲存變更"})).toBeDisabled();
  await click("還原直飛與最低價設定");
  await expect(direct).not.toBeChecked();
  await expect(best).not.toBeChecked();
  await expect(page.getByLabel("任務名稱")).toHaveValue("保留草稿");
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect((await (await page.request.get(url)).json()).spec).toMatchObject({
    name:"保留草稿", direct_only:false, best_fare:false, end_date:"2099-08-25", target_price_minor:350000,
  });
  expect((await page.request.post("/api/v1/runs/" + run! + "/cancel", {headers,data:{}})).ok()).toBe(true);
  await page.reload();
  await click("編輯任務");
  await expect(direct).toBeDisabled();
  await expect(best).toBeDisabled();
  await expect(page.getByRole("dialog")).toContainText("已有執行紀錄或比價基準");
  await expect(page.getByLabel("票價通知時效（分鐘）")).toBeEditable();
});

test("copy a paired task without inheriting its schedule or cancelled run", async ({page,baseURL}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  const {csrf} = await (await page.request.get("/api/v1/session")).json();
  const headers = {Origin:baseURL!, "X-CSRF-Token":csrf};
  const tasks = "/api/v1/tasks";
  const create = async (origin:string, destination:string, pair_with?:string) => {
    const reply = await page.request.post(tasks, {headers,data:{
      name:origin, origin, destination, pair_with, direct_only:true, best_fare:true,
      start_date:"2099-08-23", end_date:"2099-08-23", history_low:true, notify_first:true,
      enabled:!!pair_with, observe:true, observe_until:"2099-08-12T00:30:00Z", interval_minutes:240,
    }});
    expect(reply.ok()).toBe(true);
    return (await reply.json()).id;
  };
  const out = await create("TPE","BKI");
  const id = await create("BKI","TPE",out);
  const run = await (await page.request.post(tasks + "/" + id + "/runs", {headers,data:{}})).json();
  expect((await page.request.post("/api/v1/runs/" + run.id + "/cancel", {headers,data:{}})).ok()).toBe(true);
  const read = async (path:string) => (await page.request.get(path)).json();
  const source = await read(tasks + "/" + id);
  expect(source.flight_filter_lock).toBe("history");
  const before = await read(tasks);
  await page.goto("/tasks/" + id);
  await click("編輯任務");
  await expect(page.getByLabel("查詢模式")).toBeDisabled();
  await expect(page.getByText(/如需改用日曆，請複製為新任務/)).toBeVisible();
  await click("取消");
  await click("複製為新任務");
  await expect(page.getByLabel("查詢模式")).toBeEnabled();
  await expect(page.getByLabel("任務名稱")).toHaveValue("BKI");
  await expect(page.getByLabel("間隔（分鐘）")).toHaveValue("240");
  await expect(page.getByLabel("啟用排程")).not.toBeChecked();
  await expect(page.getByLabel("啟用一次性觀察期")).not.toBeChecked();
  await expect(page.getByLabel("配對去程任務")).toHaveValue("");
  await page.getByLabel("啟用一次性觀察期").check();
  await expect(page.getByLabel("觀察到期時間")).toHaveValue("");
  await click("取消");
  expect(await read(tasks)).toEqual(before);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await click("複製為新任務");
  await page.getByLabel("任務名稱").fill("回程副本");
  await page.getByLabel("僅限直飛").uncheck();
  await page.getByLabel("開始日期").fill("2099-08-24");
  await click("建立任務");
  await expect(page.locator("article .task-name")).toHaveText("回程副本");
  const copy = await read("/api/v1" + new URL(page.url()).pathname);
  expect(copy.id).not.toBe(id);
  expect(copy).toMatchObject({version:1, next_run_at:null, flight_filter_lock:null, spec:{
    ...source.spec, name:"回程副本", start_date:"2099-08-24", end_date:"2099-08-24",
    direct_only:false, enabled:false, observe:false, observe_until:null, pair_with:null,
  }});
  expect(await read("/api/v1/runs?task_id=" + copy.id)).toEqual([]);
  expect(await read(tasks + "/" + id)).toEqual(source);
});

test("observe fares and pair a return flight for daily reports", async ({page}) => {
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  for (const [route,date] of [["tpe-nrt","23"],["nrt-tpe","25"]]) {
    await click("新增任務");
    await page.getByLabel("易遊網單程網址").fill("https://flight.eztravel.com.tw/tickets-oneway-"+route+"/?outbounddate="+date+"%2F08%2F2099&adults=1&direct=true");
    await click("套用至表單");
    await page.getByLabel("啟用排程").uncheck();
    await page.getByLabel("啟用一次性觀察期").check();
    await expect(page.getByText(/粗估 7 天/)).toBeVisible();
    if (date === "25") {
      await page.getByLabel("觀察到期時間").fill("2099-08-12T08:30");
      await page.getByLabel("配對去程任務").selectOption({index:1});
    }
    await click("建立任務");
    await expect(page.getByRole("dialog")).toHaveCount(0);
  }
  await expect(page.locator("article")).toContainText("每日配對摘要");
  await click("編輯任務");
  await expect(page.getByLabel("時區", {exact:true})).not.toBeEditable();
  await expect(page.getByText(/事後啟用不會重新起算/)).toBeVisible();
  await expect(page.getByLabel("觀察到期時間")).toHaveValue("2099-08-12T08:30");
  await page.getByLabel("僅限直飛").uncheck();
  await expect(page.getByText(/直飛條件與原配對不同/)).toBeVisible();
  await expect(page.getByRole("button", {name:"儲存變更"})).toBeDisabled();
  await page.getByLabel("配對去程任務").selectOption("");
  await page.getByLabel("觀察到期時間").fill("");
  await click("儲存變更");
  await expect(page.locator("article")).toContainText("自動觀察期");
  await expect(page.locator("article")).not.toContainText("每日配對摘要");
  await expect(page.locator("article")).not.toContainText("僅直飛");
})

test("compare three offers across complete, partial and legacy runs", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "offers"],
    {cwd:"..", encoding:"utf8"}).trim();
  const external: string[] = [];
  await page.route("**/*", route => {
    if (new URL(route.request().url()).origin === baseURL) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + task);
  await page.getByRole("button", {name:"編輯任務", exact:true}).click();
  await expect(page.getByLabel("僅限直飛")).toBeDisabled();
  await expect(page.getByLabel("跨來源最低價提醒")).toBeDisabled();
  await page.getByRole("button", {name:"取消", exact:true}).click();

  const runs = page.getByLabel("比較輪次");
  const offers = page.getByRole("list", {name:"票價方案"}).locator(":scope > li");
  await expect(offers).toHaveCount(3);
  await expect(offers).toHaveText([/4,200/, /4,500/, /4,800/]);
  for (const offer of await offers.all()) await expect(offer).toContainText("XA121");
  for (const label of ["Ct","海外供應商","不可退票","1,234","付款後 24 小時出票"])
    await expect(offers.first()).toContainText(label);
  for (const label of ["EzTravel","供應商未知","託運未知"])
    await expect(offers.nth(1)).toContainText(label);
  await expect(offers.nth(1)).toContainText("改票費未知");
  await expect(offers.last()).toContainText("託運 20 kg");
  await offers.last().getByText("行李與退改明細").press("Enter");
  for (const label of ["航段 1 · 成人", "託運 20KG", "手提 1件", "個人物品 未知",
    "手提與個人物品合計上限 7 kg", "起飛前24小時或之前", "改票 TWD1234/人",
    "改票服務費 TWD500", "不可退票及退稅"])
    await expect(offers.last().getByText(label)).toBeVisible();
  await expect(offers.first()).not.toContainText("改票服務費");
  expect(await offers.last().evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await expect(page.getByRole("link", {name:"前往訂票"}).first()).toHaveAttribute("href", /direct=true/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  await runs.selectOption({index:1});
  await expect(page.getByText(/來源資料不完整/)).toBeVisible();
  await expect(offers).toHaveCount(2);
  await expect(offers).toHaveText([/4,200/, /4,800/]);
  await runs.selectOption({index:2});
  await expect(page.getByText(/無可用方案明細/)).toBeVisible();
  const legacy = page.getByRole("table", {name:"票價歷史"}).locator("td.history-fare").filter({hasText:"行李與退改條件未知"});
  await expect(legacy).toHaveCount(2);
  await expect(legacy.first().getByText(/XA121/)).toBeVisible();
  await expect(offers).toHaveCount(0);
  await runs.selectOption({index:0});
  await expect(offers).toHaveCount(3);
  await expect(page.getByText(/來源資料不完整/)).toHaveCount(0);
  expect(external).toEqual([]);
});

test("mobile comparison keeps equally priced rules and actual airports distinct", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "offers"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.setViewportSize({width:320, height:640});
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.route("**/api/v1/tasks/*/offers?*", async route => {
    const response = await route.fetch();
    const comparison = await response.json();
    const [basic, other, flex] = comparison.offers;
    flex.price_minor = basic.price_minor;
    other.condition_status = null;
    comparison.offers = [basic, flex, other];
    for (const offer of comparison.offers) {
      offer.itinerary = {kind:"direct", legs:[{...offer.flight, departure_city:"TPE",
        departure_airport:offer === other ? "TPE" : "TSA", arrival_city:"OSA", arrival_airport:"KIX", stop_count:0}]};
    }
    await route.fulfill({response, json:comparison});
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  const cards = page.getByRole("list", {name:"票價方案"}).locator(":scope > li");
  await expect(cards).toHaveText([/4,200/, /4,200/, /4,500/]);
  const [basic, flex, other] = await cards.all();
  for (const card of [basic, flex]) {
    await expect(card.getByText(/TSA.*09:00/)).toBeVisible();
    await expect(card.getByText(/KIX.*12:30/)).toBeVisible();
  }
  await expect(other.getByText(/TPE.*09:00/)).toBeVisible();
  await expect(other).not.toContainText("TSA");
  await expect(basic.getByText("不含免費託運", {exact:false})).toBeVisible();
  await expect(flex.getByText("託運 20 kg", {exact:false})).toBeVisible();
  await expect(other.getByText("託運未知", {exact:false})).toBeVisible();
  await expect(other.getByText(/尚未補查/)).toBeVisible();
  const diagnostics = basic.getByText("來源與查價資訊");
  const source = basic.getByText(/來源 · Ct/);
  await expect(source).toBeHidden();
  await diagnostics.press("Enter");
  await expect(source).toBeVisible();
  await diagnostics.press("Space");
  await expect(source).toBeHidden();
  await flex.getByText("行李與退改明細").press("Enter");
  await expect(flex.getByText(/改票服務費 TWD500/)).toBeVisible();
  for (const card of [basic, flex, other])
    expect(await card.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("source diagnostics distinguish cached errors, legacy rows and stopped runs", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "diagnostics"],
    {cwd:"..", encoding:"utf8"}).trim();
  const external: string[] = [];
  await page.route("**/*", route => {
    if (new URL(route.request().url()).origin === baseURL) return route.continue();
    external.push(route.request().url());
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  const writes: string[] = [];
  page.on("request", request => {
    if (request.method() !== "GET") writes.push(request.method());
  });
  await page.goto("/tasks/" + task);
  const rows = page.getByRole("table", {name:"票價歷史"}).locator("tbody tr");
  await expect(rows).toHaveCount(6);
  const ct = rows.filter({hasText:"Ct"});
  const ez = rows.filter({hasText:"EzTravel"});
  const timeout = ct.filter({hasText:"讀取逾時"});
  await expect(timeout).toContainText("耗時 30000 ms");
  await expect(timeout).not.toContainText(/HTTP|快取命中|重試/);
  await expect(ez.filter({hasText:"讀取逾時"})).toHaveCount(0);
  const http = ez.filter({hasText:"HTTP 502"});
  await expect(http).toHaveCount(2);
  const hit = http.filter({hasText:"快取命中"});
  await hit.getByText("來源與輪次").press("Enter");
  await expect(hit.locator("small[title]")).toBeVisible();
  await expect(http.filter({hasNotText:"快取命中"})).toContainText("本輪重試 1 次");
  await expect(hit).not.toContainText("本輪重試");
  for (const fact of ["原查詢重試 1 次", "HTTP 錯誤", "耗時 215 ms", "原始時間", "快取到期", "不可比較"])
    await expect(hit).toContainText(fact);
  for (const [row, seconds] of [[timeout,60], [hit,900]] as const) {
    const observed = await row.locator("td:first-child time").getAttribute("datetime");
    const expires = await row.locator(".diagnostic time").getAttribute("datetime");
    expect(Date.parse(expires!) - Date.parse(observed!)).toBe(seconds * 1000);
  }
  const original = http.filter({hasNotText:"快取命中"});
  const runId = (row: typeof hit) => row.locator("small[title]").getAttribute("title");
  const originalRun = await runId(original);
  const hitRun = await runId(hit);
  expect(originalRun).toBeTruthy();
  expect(hitRun).toBeTruthy();
  expect(hitRun).not.toBe(originalRun);
  expect(await runId(timeout)).toBe(originalRun);
  expect(await hit.locator("td:first-child time").getAttribute("datetime")).toBe(await original.locator("td:first-child time").getAttribute("datetime"));
  expect(await hit.locator("small", {hasText:"快取到期"}).textContent()).toBe(await original.locator("small", {hasText:"快取到期"}).textContent());
  const valid = ct.filter({hasText:"HTTP 200"});
  expect(await runId(valid)).toBe(hitRun);
  expect(await valid.locator("td:first-child time").getAttribute("datetime")).not.toBe(await hit.locator("td:first-child time").getAttribute("datetime"));
  await expect(valid).toContainText("5,123");
  await expect(valid).toContainText("本輪重試 1 次");
  await expect(valid).not.toContainText(/不可比較|逾時/);
  await expect(ct.filter({hasText:"原因未記錄"})).toHaveCount(1);
  await expect(ez.filter({hasText:"售完"})).not.toContainText(/錯誤|原因未記錄/);
  await expect(page.getByRole("columnheader", {name:"來源與診斷"})).toHaveCount(1);
  await expect(hit.locator("td.diagnostic")).toBeVisible();
  if (page.viewportSize()!.width < 500) {
    await page.setViewportSize({width:320, height:844});
    const wrapper = page.getByRole("table", {name:"票價歷史"}).locator("..");
    expect(await wrapper.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await expect(hit.locator("td.diagnostic")).toBeVisible();
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  await page.goto("/runs?task=" + task);
  const runs = page.locator("li.run");
  await expect(runs).toHaveCount(6);
  await expect(runs.filter({hasText:"本次回應 · EzTravel · HTTP 403"})).toContainText("人工解除");
  await expect(runs.filter({hasText:"本機保護 · 未送出請求 · HTTP 403"})).toContainText("已停查");
  await expect(runs.filter({hasText:originalRun!.slice(0,8)})).toHaveCount(1);
  await expect(runs.filter({hasText:hitRun!.slice(0,8)})).toHaveCount(1);
  await expect(runs.filter({hasText:"查詢受限，未記錄具體原因"})).toContainText("本輪停止");
  await expect(runs.filter({hasText:"失敗"}).filter({hasNotText:"本輪停止"})).toContainText("各來源結果請見票價歷史");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(writes).toEqual([]);
  expect(external).toEqual([]);
});

test("detail reliability compares adjacent windows without writes", async ({page, baseURL}, info) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "diagnostics"],
    {cwd:"..", encoding:"utf8"}).trim();
  const unexpected: string[] = [];
  const reports: URL[] = [];
  const endpoint = "/api/v1/tasks/" + task + "/reliability";
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== baseURL || (request.method() !== "GET" && url.pathname !== "/api/v1/login")) {
      unexpected.push(request.method() + " " + url.pathname);
      return route.abort();
    }
    if (url.pathname === endpoint) reports.push(url);
    return route.continue();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + task);
  const panel = page.getByRole("region", {name:"查價可靠性統計"});
  const ct = panel.getByRole("region", {name:"Ct", exact:true});
  const ez = panel.getByRole("region", {name:"EzTravel", exact:true});
  const click = (name: string) => panel.getByRole("button", {name, exact:true}).click();
  const fits = async () => expect(await page.evaluate(() =>
    document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const open = page.getByRole("button", {name:"查價可靠性", exact:true});
  await expect(open).toBeVisible();
  expect(reports).toHaveLength(0);
  await open.click();
  await expect(panel).toContainText("Asia/Taipei");
  await expect(ct).toContainText("首次成功率0% (0/2)");
  await expect(ct).toContainText("最終成功率50% (1/2)");
  await expect(ct).toContainText("有觀測紀錄的重試恢復率100% (1/1)");
  await expect(ct).toContainText("讀取逾時率50% (1/2)");
  await expect(ct).toContainText("最終平均耗時15410 ms · 2 筆");
  await expect(ct).toContainText("可確認嘗試 3 次");
  await expect(ez).toContainText("有觀測紀錄的重試恢復率0% (0/1)");
  await expect(ez).toContainText("快取命中 1 · 無法辨識 1");
  await expect(panel).toContainText("來源停查 3");
  await expect(panel).toContainText("進行中或排隊 0");
  await expect(panel).toContainText("已送出但在寫入觀測前中止的重試不計入，可能高估恢復率");
  await expect(panel).toContainText("包含此任務歷次設定，可能涵蓋不同航線");
  await fits();
  if (process.env.WEB_PREVIEWS) {
    await panel.screenshot({path:process.env.WEB_PREVIEWS + "/ez80-" + info.project.name + ".png"});
  }

  const initial = reports[0].searchParams;
  const span = (query: URLSearchParams) => Date.parse(query.get("end")!) - Date.parse(query.get("start")!);
  expect(span(initial)).toBe(86400000);
  await click("前一段");
  await expect(ct).toContainText("資料不足");
  await expect(ct).not.toContainText("%");
  const previous = reports.at(-1)!.searchParams;
  expect(span(previous)).toBe(86400000);
  expect(previous.get("end")).toBe(initial.get("start"));
  await click("後一段");
  await expect(ct).toContainText("50%");
  await click("最近 7 天");
  await expect.poll(() => span(reports.at(-1)!.searchParams)).toBe(7 * 86400000);
  await expect(ct).toContainText("50%");

  await panel.getByLabel("查價來源").selectOption("Ct");
  await click("最近 24 小時");
  await expect(panel.getByLabel("查價來源")).toHaveValue("");
  await expect(ez).toBeVisible();
  expect(reports.at(-1)!.searchParams.has("source")).toBe(false);
  await panel.getByLabel("查價來源").selectOption("Ct");
  await panel.getByLabel("執行時重試").selectOption("false");
  await expect(ct).toHaveCount(0);
  await click("套用篩選");
  await expect(ct).toContainText("資料不足");
  await expect(ez).toHaveCount(0);
  expect(reports.at(-1)!.searchParams.get("retry_timeouts")).toBe("false");
  await panel.getByLabel("執行時重試").selectOption("true");
  await click("套用篩選");
  await expect(ct).toContainText("50%");
  await panel.getByLabel("起始時間").fill("2031-04-01T08:00");
  await panel.getByLabel("結束時間").fill("2031-04-02T08:00");
  await panel.getByLabel("出發日").fill("2031-04-21");
  await click("套用篩選");
  await expect(ct).toContainText("資料不足");
  const custom = reports.at(-1)!.searchParams;
  expect(Date.parse(custom.get("start")!)).toBe(Date.UTC(2031, 3, 1));
  expect(span(custom)).toBe(86400000);
  expect(custom.get("departure_date")).toBe("2031-04-21");
  expect(custom.get("source")).toBe("Ct");
  expect(custom.get("retry_timeouts")).toBe("true");
  await fits();
  expect(unexpected).toEqual([]);
});

test.describe("reliability local time transitions", () => {
  test.use({ timezoneId: "America/New_York" });

  test("preserves repeated-hour instant and rejects skipped local time", async ({page, baseURL}) => {
    const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "diagnostics"],
      {cwd:"..", encoding:"utf8"}).trim();
    const reports: URL[] = [];
    await page.route("**/reliability?*", route => {
      reports.push(new URL(route.request().url()));
      return route.continue();
    });
    await page.clock.setFixedTime(new Date("2024-11-03T06:30:00Z"));
    await page.goto("/");
    await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
    await page.getByRole("button", {name:"登入", exact:true}).click();
    await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
    await page.goto("/tasks/" + task);
    await page.getByRole("button", {name:"查價可靠性", exact:true}).click();
    const panel = page.getByRole("region", {name:"查價可靠性統計"});
    await expect(panel.getByLabel("結束時間")).toHaveValue(/^2024-11-03T01:30(?::00)?$/);
    await panel.getByLabel("查價來源").selectOption("Ct");
    await panel.getByRole("button", {name:"套用篩選"}).click();
    await expect.poll(() => reports.at(-1)?.searchParams.get("source")).toBe("Ct");
    expect(reports.at(-1)!.searchParams.get("end")).toBe("2024-11-03T06:30:00.000Z");
    await expect(panel).toContainText("2024-11-03 01:30:00 UTC-05:00");
    // The unchanged end retains the second 01:30, while a new local start
    // selects the first occurrence. Both offsets must be visible.
    await panel.getByLabel("起始時間").fill("2024-11-03T01:30");
    await panel.getByRole("button", {name:"套用篩選"}).click();
    await expect(panel).toContainText("2024-11-03 01:30:00 UTC-04:00 至 2024-11-03 01:30:00 UTC-05:00");
    expect(reports.at(-1)!.searchParams.get("start")).toBe("2024-11-03T05:30:00.000Z");
    await panel.getByLabel("起始時間").fill("2024-03-10T02:30");
    await panel.getByLabel("結束時間").fill("2024-03-11T02:30");
    const before = reports.length;
    await panel.getByRole("button", {name:"套用篩選"}).click();
    await expect(panel.getByRole("alert")).toContainText("請確認起訖時間有效");
    expect(reports).toHaveLength(before);
    await panel.getByRole("button", {name:"最近 24 小時"}).click();
    await expect(panel.getByRole("alert")).toHaveCount(0);
    await expect(panel.getByLabel("查價來源")).toHaveValue("Ct");
    await panel.getByLabel("起始時間").fill("9999-12-30T00:00");
    await panel.getByLabel("結束時間").fill("9999-12-31T00:00");
    await panel.getByRole("button", {name:"套用篩選"}).click();
    await expect(panel.getByRole("button", {name:"後一段"})).toBeDisabled();
    await expect(panel.getByRole("button", {name:"前一段"})).toBeEnabled();
  });
});

test("retained direct history requires saving before switching to calendar", async ({page,baseURL}) => {
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "calendar-scopes"],
    {cwd:"..", encoding:"utf8"}).trim();
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + key);
  const mode = page.getByLabel("查詢模式");
  const retain = page.getByLabel("同時保留轉機票價紀錄");
  await click("編輯任務");
  await expect(mode).toBeDisabled();
  await retain.uncheck();
  await expect(mode).toBeDisabled();
  await expect(page.getByText(/並儲存，再重新編輯切換日曆/)).toBeVisible();
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.reload();
  await click("編輯任務");
  await expect(retain).not.toBeChecked();
  await expect(mode).toBeEnabled();
  await retain.check();
  await expect(mode).toBeDisabled();
  const scope = page.getByRole("combobox", {name:"通知範圍", exact:true});
  await scope.selectOption("connecting");
  await expect(retain).toBeDisabled();
  await expect(mode).toBeDisabled();
  await scope.selectOption("direct");
  await expect(retain).toBeEnabled();
  await retain.uncheck();
  await mode.selectOption("calendar");
  await expect(page.getByLabel("僅限直飛")).toBeChecked();
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.reload();
  await expect(page.locator("article")).toContainText("日曆參考價 · 僅直飛");
});

test("retained itinerary browsing is read-only and notification changes are reversible", async ({page,baseURL}) => {
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "scopes"],
    {cwd:"..", encoding:"utf8"}).trim();
  const path = "/tasks/" + key;
  const unexpected: string[] = [];
  const writes: string[] = [];
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  const fits = async () => expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === baseURL) {
      if (request.method() === "GET" || (url.pathname === "/api/v1/login" && request.method() === "POST"))
        return route.continue();
      if (request.method() === "PUT" && url.pathname === "/api/v1" + path) {
        writes.push(request.method());
        return route.continue();
      }
    }
    unexpected.push(request.method() + " " + url.pathname);
    return route.abort();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await page.getByLabel("查詢模式").selectOption("detail");
  await page.getByLabel("僅限直飛").check();
  const retain = page.getByLabel("同時保留轉機票價紀錄");
  const notify = page.getByRole("combobox", {name:"通知範圍", exact:true});
  await expect(retain).not.toBeChecked();
  await retain.check();
  await expect(notify).toHaveValue("direct");
  await click("取消");

  await page.goto(path);
  const history = page.getByLabel("歷史範圍", {exact:true});
  const offers = page.getByRole("list", {name:"票價方案"}).locator(":scope > li");
  const booking = page.getByRole("link", {name:"前往訂票"}).first();
  await expect(history).toHaveValue("direct");
  await expect(offers).toHaveText([/4,082/]);
  await expect(booking).toHaveAttribute("href", /direct=true/);
  await history.selectOption("all");
  await expect(offers).toHaveText([/3,834/, /4,082/]);
  await history.selectOption("connecting");
  await expect(offers).toHaveText([/3,834/]);
  const legs = offers.getByLabel("航段明細");
  const historyFare = page.getByRole("table", {name:"票價歷史"}).locator("td.history-fare").first();
  await expect(historyFare).not.toContainText("無單段航班摘要");
  for (const fact of ["XA201", "KUL", "150 分鐘", "XA202"]) await expect(historyFare).toContainText(fact);
  for (const fact of ["XA201","KUL","150 分鐘","XA202"]) await expect(legs).toContainText(fact);
  await expect(booking).toHaveAttribute("href", /direct=false/);
  await fits();
  expect(writes).toEqual([]);

  for (const [before, after] of [["direct","connecting"], ["connecting","direct"]]) {
    await click("編輯任務");
    await expect(retain).toBeChecked();
    await expect(notify).toHaveValue(before);
    await expect(page.getByLabel("跨來源最低價提醒")).toBeDisabled();
    await notify.selectOption(after);
    await fits();
    await click("儲存變更");
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await page.reload();
    await expect(history).toHaveValue(after);
    await expect(offers).toHaveText([after === "direct" ? /4,082/ : /3,834/]);
  }
  expect(writes).toEqual(["PUT","PUT"]);
  expect(unexpected).toEqual([]);
});

test("reliability distinguishes unrestricted runs from mixed notification scopes", async ({page,baseURL}) => {
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "mixed"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    return url.origin === baseURL && (request.method() === "GET" || url.pathname === "/api/v1/login")
      ? route.continue() : route.abort();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + key);
  await page.getByRole("button", {name:"查價可靠性", exact:true}).click();
  const panel = page.getByRole("region", {name:"查價可靠性統計"});
  const ct = panel.getByRole("region", {name:"Ct", exact:true});
  const filter = panel.getByLabel("執行時通知範圍");
  await expect(filter).toHaveValue("");
  await expect(ct).toContainText("實站樣本 2 筆");
  await expect(panel).toContainText("混合不同通知範圍");
  for (const [value, label] of [["all","全部航程"], ["direct","直飛"], ["",""]]) {
    await filter.selectOption(value);
    await panel.getByRole("button", {name:"套用篩選"}).click();
    await expect(ct).toContainText(value ? "實站樣本 1 筆" : "實站樣本 2 筆");
    if (value) {
      await expect(panel).toContainText("輪次通知範圍 · " + label);
      await expect(panel).not.toContainText("混合不同通知範圍");
    } else await expect(panel).toContainText("混合不同通知範圍");
  }
});

test("an observation ending during an edit preserves a task without runs", async ({page,baseURL}) => {
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "report-due"],
    {cwd:"..", encoding:"utf8"}).trim();
  const click = (name: string) => page.getByRole("button", {name,exact:true}).click();
  // Simulate opening the editor immediately before expiry. The PUT and
  // subsequent refresh both consult the real, now due, local report guard.
  await page.route("**/tasks/" + key + "/fare-scopes?*", async route => {
    const response = await route.fetch();
    const data = await response.json();
    expect(data.report_pending).toBe(true);
    await route.fulfill({response,json:{...data, report_pending:false, pending:false}});
  }, {times:1});
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + key);
  await click("編輯任務");
  const direct = page.getByLabel("僅限直飛", {exact:true});
  const ttl = page.getByLabel("票價通知時效（分鐘）");
  await ttl.fill("75");
  await direct.uncheck();
  await click("儲存變更");
  await expect(page.getByText(/觀察期結束報表待送/)).toBeVisible();
  await expect(direct).toBeDisabled();
  await click("還原直飛與最低價設定");
  await expect(direct).toBeChecked();
  await expect(ttl).toHaveValue("75");
  await expect(page.getByRole("button", {name:"儲存變更"})).toBeEnabled();
});

test("custom minimum across sources survives editing and copying", async ({page,baseURL}) => {
  const click = (name:string) => page.getByRole("button", {name, exact:true}).click();
  const field = (name:string) => page.getByLabel(name, {exact:true});
  const ttl = field("票價通知時效（分鐘）");
  const preview = page.locator(".rule-preview");
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL
    ? route.continue() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await field("任務名稱").fill("自訂新低");
  await field("出發地").fill("TPE");
  await field("目的地").fill("BKI");
  await page.getByLabel("查詢模式").selectOption("detail");
  await field("啟用排程").uncheck();
  await field("跨來源最低價提醒").check();
  await field("開始日期").fill("2099-01-25");
  await expect(ttl).toHaveValue("60");
  for (const invalid of ["", "0", "1.5", "10081"]) {
    await ttl.fill(invalid);
    await expect(ttl.and(page.locator(":invalid"))).toHaveCount(1);
  }
  for (const valid of ["1", "10080", "60"]) {
    await ttl.fill(valid);
    await expect(ttl.and(page.locator(":valid"))).toHaveCount(1);
  }
  const custom = field("自訂通知規則");
  await custom.focus();
  await page.keyboard.press("Space");
  await expect(custom).toBeChecked();
  await field("首次有價").uncheck();
  await field("歷史新低").check();
  await field("新低至少降價（元）").fill("100");
  await field("降幅（%）").fill("10");
  await field("冷卻時間（分鐘）").fill("30");
  const logic = page.getByLabel("即時條件組合");
  const baseline = page.getByLabel("降價基準");
  await baseline.selectOption("notified");
  await logic.selectOption("and");
  const warning = page.getByText(/這組條件無法建立第一筆即時通知/);
  await expect(warning).toBeVisible();
  await expect(preview).toContainText("全部符合（AND）");
  await logic.selectOption("or");
  await expect(warning).toBeHidden();
  await expect(preview).toContainText("任一符合（OR）");
  await baseline.selectOption("previous");
  await logic.selectOption("and");
  await field("首次有價").check();
  await click("建立任務");
  await expect(page.getByText(/首次有價無歷史可比較/).first()).toBeVisible();
  await field("首次有價").uncheck();
  await field("每日摘要").check();
  await field("摘要時間（任務時區）").fill("19:30");
  await custom.uncheck();
  await custom.check();
  await field("跨來源最低價提醒").uncheck();
  await field("跨來源最低價提醒").check();
  for (const text of ["全部符合（AND）", "降幅至少 10%", "冷卻 30 分鐘", "每日摘要 19:30"]) {
    await expect(preview).toContainText(text);
  }
  await click("建立任務");
  await expect(page).toHaveURL(/\/tasks\//);
  const url = "/api/v1" + new URL(page.url()).pathname;
  const check = async (minutes:number) => expect((await (await page.request.get(url)).json()).spec).toMatchObject({
    alert_ttl_minutes:minutes, relative_drop_pct:10, cooldown_minutes:30,
    enabled:false, best_fare:true, history_low:true, notify_first:false, daily_summary:true,
    rules:{mode:"and", baseline:"previous", low_drop_minor:10000, summary_time:"19:30"},
  });
  await check(60);
  await page.reload();
  await click("編輯任務");
  await expect(ttl).toHaveValue("60");
  await ttl.fill("1440");
  await expect(custom).toBeChecked();
  await expect(field("新低至少降價（元）")).toHaveValue("100");
  await field("歷史新低").uncheck();
  await expect(page.getByText("儲存時會移除新低最低降價金額。")).toBeVisible();
  await field("歷史新低").check();
  await field("每日摘要").uncheck();
  await expect(page.getByText("儲存時會將摘要時間重設為 00:00。")).toBeVisible();
  await field("每日摘要").check();
  await field("任務名稱").fill("新低通知");
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await check(1440);
  await page.reload();
  await click("複製為新任務");
  await expect(ttl).toHaveValue("1440");
  await expect(field("摘要時間（任務時區）")).toHaveValue("19:30");
  await expect(field("啟用排程")).not.toBeChecked();
  await click("取消");
});

test("partial fares stay unranked and scope evidence identifies affected routes", async ({page,baseURL}) => {
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "candidate"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    return url.origin === baseURL && (request.method() === "GET" || url.pathname === "/api/v1/login")
      ? route.continue() : route.abort();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + key);
  const candidates = page.getByRole("list", {name:"候選報價"});
  const ranking = page.getByRole("list", {name:"票價方案"});
  await expect(candidates).toContainText("候選 · TWD 4,082");
  await expect(candidates).toContainText("TPE（TSA）");
  await expect(candidates).not.toContainText("#1");
  await expect(ranking).toHaveCount(0);
  await page.getByText("來源涵蓋與診斷").press("Enter");
  await expect(page.getByText(/收到回應 · Ct/)).toBeVisible();
  const coverage = page.locator("details.coverage").first();
  await coverage.locator("summary").focus();
  await page.keyboard.press("Enter");
  await expect(coverage).toContainText("直飛 · 不完整");
  await expect(coverage).toContainText("受影響航程 1/1 · 報價 1/2");
  await expect(coverage).toContainText("幣別異常 × 1");
  await expect(coverage).toContainText("轉機 · 完整");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.getByLabel("歷史範圍", {exact:true}).selectOption("connecting");
  await expect(ranking).toContainText("#1 · TWD 3,834");
  await expect(candidates).toHaveCount(0);
});

test("manual conditions require explicit action and never repeat a list after restart", async ({page,baseURL}) => {
  const fixture = (action:string) => execFileSync("python", ["-m", "v3_tests.web_fixture",
    new URL(baseURL!).port, action], {cwd:"..", encoding:"utf8"}).trim();
  const task = fixture("manual");
  let posts = 0;
  page.on("request", request => {
    if (request.method() === "POST" && request.url().includes("/enrichment?")) posts++;
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + task);
  const button = page.getByRole("button", {name:"手動補查前三筆"});
  await expect(button).toBeEnabled();
  await expect(page.getByText(/最多增加 6 筆請求/)).toBeVisible();
  expect(posts).toBe(0);
  await button.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText(/排隊中/).first()).toBeVisible();
  fixture("tick");
  await expect(page.getByText(/無法補查.*請求 0 筆/)).toBeVisible();
  await page.reload();
  await expect(page.getByText(/無法補查.*請求 0 筆/)).toBeVisible();
  expect(posts).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("manual conditions distinguish a stale run from a full queue without automatic retries", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  const failures = [
    [409, "請確認本輪仍有效、任務版本未變且查價時已選手動補查。"],
    [429, "補查佇列已滿，請稍候再試。"],
  ] as const;
  let posts = 0;
  await page.route("**/api/v1/tasks/*/enrichment?*", route => {
    if (route.request().method() !== "POST") return route.continue();
    const status = failures[posts++]?.[0] ?? 500;
    return route.fulfill({status, json:{detail:"UNTRUSTED_QUEUE_ERROR"}});
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/" + task);
  const button = page.getByRole("button", {name:"手動補查前三筆"});
  for (const [index, [,message]] of failures.entries()) {
    await button.click();
    await expect(page.getByRole("alert").filter({hasText:message})).toBeVisible();
    await expect(page.getByText("UNTRUSTED_QUEUE_ERROR")).toHaveCount(0);
    await expect(button).toBeEnabled();
    expect(posts).toBe(index + 1);
  }
});

test("budget edits preserve drafts and recover from concurrent updates", async ({page, context}) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入"}).click();
  await page.locator(".worker summary").click();
  const limit = page.getByLabel("每日總額度");
  await limit.fill("700");
  const other = await context.newPage();
  await other.goto("/");
  await other.locator(".worker summary").click();
  await other.getByLabel("每日總額度").fill("750");
  await other.getByRole("button", {name:"儲存額度設定"}).click();
  await expect(other.getByText("額度設定已更新。")).toBeVisible();
  const save = page.getByRole("button", {name:"儲存額度設定"});
  const conflict = page.waitForResponse(r => r.url().endsWith("/budget") && r.status() === 409);
  const refreshed = page.waitForResponse(r => r.url().endsWith("/budget") && r.request().method() === "GET" && r.ok());
  await save.click();
  await conflict;
  await refreshed;
  await expect(limit).toHaveValue("700");
  await expect(save).toBeDisabled();
  await page.getByRole("button", {name:"捨棄草稿並重新讀取"}).click();
  await expect(limit).toHaveValue("750");
  // A background refetch must not attach the new version to an older draft.
  const otherLimit = other.getByLabel("每日總額度");
  await otherLimit.fill("710");
  // Losing the health report during polling must not unmount the draft.
  await other.route("**/api/v1/health", route => route.fulfill({status:503}), {times:1});
  await limit.fill("800");
  await save.click();
  await expect(page.getByText("額度設定已更新。")).toBeVisible();
  await expect(page.getByText("一般查價剩餘 / 上限")).toContainText("/ 720");
  await other.bringToFront();
  await Promise.all([
    expect(other.getByText("設定已被其他程序修改，請重新讀取。")).toBeVisible({timeout:25000}),
    expect(other.getByRole("region", {name:"背景服務狀態"}))
      .toContainText("暫時無法完成操作", {timeout:25000}),
  ]);
  await expect(otherLimit).toHaveValue("710");
  await expect(other.getByRole("button", {name:"儲存額度設定"})).toBeDisabled();
});

test("detail interval boundaries, budget preview and disabled copy", async ({page, baseURL}) => {
  const click = (name:string) => page.getByRole("button", {name, exact:true}).click();
  const field = (name:string) => page.getByLabel(name, {exact:true});
  const external: string[] = [];
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin === baseURL) return route.continue();
    external.push(url.origin);
    return route.abort();
  });
  await page.goto("/");
  await field("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await field("任務名稱").fill("五分鐘測試");
  await field("出發地").fill("TPE");
  await field("目的地").fill("KIX");
  const interval = field("間隔（分鐘）");
  const save = page.getByRole("button", {name:"建立任務", exact:true});
  await expect(interval).toHaveValue("60");
  await page.getByLabel("查詢模式").selectOption("detail");
  await field("天數").fill("1");
  await interval.fill("4");
  await expect(save).toBeDisabled();
  await expect(page.getByText(/明細間隔至少 5 分鐘/)).toBeVisible();
  await interval.fill("5");
  await expect(save).toBeEnabled();
  await expect(page.getByText(/每日基礎 576 筆/)).toBeVisible();
  await field("天數").fill("2");
  await expect(page.getByText(/一般查價額度不足/)).toBeVisible();
  await field("天數").fill("1");
  await expect(page.getByText(/排程預覽/)).toBeVisible();
  await page.getByLabel("查詢模式").selectOption("calendar");
  await expect(interval).toHaveValue("5");
  await expect(save).toBeDisabled();
  await expect(page.getByText(/日曆間隔至少 60 分鐘/)).toBeVisible();
  await interval.fill("60");
  await expect(save).toBeEnabled();
  await page.getByLabel("查詢模式").selectOption("detail");
  await interval.fill("5");
  await field("啟用排程").uncheck();
  await expect(page.getByText(/停用期間每日排程需求為 0 筆/)).toBeVisible();
  const baggage = field("查詢託運行李額度");
  const mode = page.getByRole("combobox", {name:"補查購票條件"});
  await expect(baggage).not.toBeChecked();
  await mode.selectOption("manual");
  await expect(baggage).toBeDisabled();
  await mode.selectOption("never");
  await baggage.check();
  await mode.selectOption("manual");
  await expect(baggage).toBeChecked();
  await expect(save).toBeDisabled();
  await expect(page.getByText(/請取消勾選查詢託運行李額度/)).toBeVisible();
  await mode.selectOption("never");
  await click("建立任務");
  await expect(page).toHaveURL(/\/tasks\//);
  const taskPath = "/api/v1" + new URL(page.url()).pathname;
  const spec = (await (await page.request.get(taskPath)).json()).spec;
  expect(spec).toMatchObject({enabled:false, interval_minutes:5, enrichment:"never", notify_baggage:true});
  const taskId = taskPath.split("/").at(-1);
  const snapshot = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === "/api/v1/health" && url.searchParams.get("task_id") === taskId;
  });
  await click("啟用");
  const health = await (await snapshot).json();
  expect(health.task_daily_demand).toBe(0);
  await expect(page.getByText(`儲存後啟用任務合計每日約 ${health.daily_demand + 576} 筆。`)).toBeVisible();
  await click("返回");
  await click("複製為新任務");
  await expect(interval).toHaveValue("5");
  await expect(field("啟用排程")).not.toBeChecked();
  await expect(page.getByText(/停用期間每日排程需求為 0 筆/)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await click("取消");
  expect(external).toEqual([]);
});

test("catalog retention requires a preview and explicit confirmation", async ({page, baseURL}) => {
  let policy = {days: null as number | null, version: 1};
  let prunes = 0;
  const capacity = {active_bytes:4096, active_catalogs:4, active_offers:20, db_bytes:8192,
    forecast_30d_bytes:6000, free_bytes:100000, growth_basis_days:7, growth_bytes_per_day:100,
    pruned_catalogs:1, summary_only_observations:2, wal_bytes:0};
  const preview = {batch_bytes:1024, batch_catalogs:2, batch_offers:10, batch_token:"a".repeat(64),
    cutoff:"2026-01-01T00:00:00+00:00", days:30, eligible_bytes:1024, eligible_catalogs:2,
    eligible_offers:10, not_eligible_catalogs:1, version:2};
  await page.route("**/api/v1/catalog-retention**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith('/preview')) return route.fulfill({json:preview});
    if (path.endsWith('/prune')) {
      prunes++;
      expect(request.postDataJSON()).toMatchObject({confirm:true, batch_token:'a'.repeat(64), cutoff:'2026-01-01T00:00:00+00:00', version:2});
      return route.fulfill({json:{pruned_bytes:1024, pruned_catalogs:2, pruned_offers:10}});
    }
    if (request.method() === 'PUT') {
      expect(request.postDataJSON()).toMatchObject({days:30, version:1});
      policy = {days:30, version:2};
      return route.fulfill({json:policy});
    }
    return route.fulfill({json:{policy, capacity}});
  });
  await page.route('**/*', route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto('/');
  await page.getByLabel('管理密碼').fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole('button', {name:'登入', exact:true}).click();
  await page.getByRole('link', {name:'清單容量'}).click();
  const days = page.getByLabel('保留天數');
  await expect(days).toHaveValue('');
  expect(prunes).toBe(0);
  await days.fill('30');
  await page.getByRole('button', {name:'儲存保留設定'}).click();
  await page.getByRole('button', {name:'預覽清理'}).click();
  const confirm = page.getByRole('button', {name:'確認清理本批'});
  await expect(confirm).toBeDisabled();
  expect(prunes).toBe(0);
  await page.getByLabel('我已完成備份並了解清理無法復原').check();
  await confirm.click();
  await expect(page.getByText(/已清理 2 份清單/)).toBeVisible();
  expect(prunes).toBe(1);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("catalog retention conflicts and unknown outcomes require a fresh read", async ({page, baseURL}) => {
  const policy = {days:30, version:2};
  const capacity = {active_bytes:4096, active_catalogs:4, active_offers:20, db_bytes:8192,
    forecast_30d_bytes:6000, free_bytes:100000, growth_basis_days:7, growth_bytes_per_day:100,
    pruned_catalogs:1, summary_only_observations:2, wal_bytes:0};
  const preview = {batch_bytes:1024, batch_catalogs:2, batch_offers:10, batch_token:'a'.repeat(64),
    cutoff:'2026-01-01T00:00:00+00:00', days:30, eligible_bytes:1024, eligible_catalogs:2,
    eligible_offers:10, not_eligible_catalogs:1, version:2};
  let posts = 0;
  await page.route('**/api/v1/catalog-retention**', route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith('/preview')) return route.fulfill({json:preview});
    if (path.endsWith('/prune')) {
      posts++;
      expect(request.postDataJSON()).toMatchObject({confirm:true, version:2,
        cutoff:preview.cutoff, batch_token:preview.batch_token});
      return posts === 1 ? route.fulfill({status:409, json:{detail:'conflict'}}) : route.abort();
    }
    return route.fulfill({json:{policy, capacity}});
  });
  await page.route('**/*', route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto('/');
  await page.getByLabel('管理密碼').fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole('button', {name:'登入', exact:true}).click();
  await page.getByRole('link', {name:'清單容量'}).click();
  const previewButton = page.getByRole('button', {name:'預覽清理'});
  for (const [index, message] of ['設定或清單已變更，請重新讀取後再操作。', '無法確認操作結果，請重新讀取並核對設定與用量。'].entries()) {
    await previewButton.click();
    await page.getByLabel('我已完成備份並了解清理無法復原').check();
    await page.getByRole('button', {name:'確認清理本批'}).click();
    await expect(page.getByRole('alert')).toContainText(message);
    await expect(previewButton).toBeDisabled();
    expect(posts).toBe(index + 1);
    await page.getByRole('button', {name:'重新讀取'}).click();
    await expect(previewButton).toBeEnabled();
    await expect(page.getByRole('button', {name:'確認清理本批'})).toHaveCount(0);
  }
});

test("history distinguishes pruned catalogs from summary-only observations", async ({page, baseURL}) => {
  await page.route('**/api/v1/tasks/*/prices?*', async route => {
    const response = await route.fetch();
    const rows = await response.json();
    if (rows.length < 2) return route.fulfill({response, json:rows});
    rows[0].catalog_status = 'pruned';
    rows[1].catalog_status = 'summary_only';
    await route.fulfill({response, json:rows});
  });
  await page.route('**/*', route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto('/');
  await page.getByLabel('管理密碼').fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole('button', {name:'登入', exact:true}).click();
  await page.getByRole('button', {name:'新增任務', exact:true}).click();
  await page.getByLabel('任務名稱').fill('歷史摘要測試');
  await page.getByLabel('出發地').fill('TPE');
  await page.getByLabel('目的地').fill('KIX');
  await page.getByLabel('查詢模式').selectOption('detail');
  await page.getByRole('button', {name:'建立任務', exact:true}).click();
  await page.getByRole('button', {name:'立即執行', exact:true}).click();
  await expect(page.getByRole('button', {name:'取消執行'})).toBeVisible();
  tick(baseURL!);
  await expect(page.locator('article')).toContainText('成功');
  await page.reload();
  const history = page.getByRole('table', {name:'票價歷史'});
  await expect(history).toContainText('清單已清理');
  await expect(history).toContainText('僅有票價摘要');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("browse every saved journey and filter actual airports and baggage without writes", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "explorer"],
    {cwd:"..", encoding:"utf8"}).trim();
  const unexpected:string[] = [];
  const offsets:number[] = [];
  const scopes:(string|null)[] = [];
  let browsing = false;
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== baseURL || (browsing && request.method() !== "GET")) {
      unexpected.push(request.method()+" "+url.pathname);
      return route.abort();
    }
    if (url.pathname.endsWith("/fare-scopes")) return route.fulfill({status:503,json:{}});
    if (url.pathname.endsWith("/fare-catalog")) scopes.push(url.searchParams.get("scope"));
    if (url.pathname.endsWith("/fare-catalog")) offsets.push(Number(url.searchParams.get("offset")));
    return route.continue();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  browsing = true;
  await page.goto("/tasks/"+task);
  const open = page.getByRole("button", {name:"查看清單候選"});
  await expect(open).toBeVisible();
  expect(offsets).toEqual([]);
  await open.press("Enter");
  const rows = page.getByRole("list", {name:"清單候選"}).locator(":scope > li");
  const first = rows.first();
  const select = (name:string, value:string) =>
    page.getByRole("combobox", {name, exact:true}).selectOption(value);
  await expect(page.getByText(/共 156 筆.*52 組航程/)).toBeVisible();
  await expect(first).toContainText("7,200");
  const variants = first.getByRole("button", {name:/查看其他方案/});
  await variants.press("Space");
  const others = first.getByRole("list", {name:"其他方案"});
  await expect(others.locator(":scope > li")).toHaveText([/7,225/, /7,245/]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);

  const next = page.getByRole("button", {name:"下一頁候選"}).first();
  const flights = Array.from({length:52}, (_, i) => "XA"+(i+101));
  for (let start = 0; start < flights.length; start += 10) {
    if (start) await next.press("Enter");
    await expect(rows).toContainText(flights.slice(start,start+10));
    await expect(rows).toHaveCount(Math.min(10, flights.length-start));
  }
  await select("排序","price-desc");
  await expect(first).toContainText("XA152");
  await select("排序","departure-asc");
  await expect(rows).toContainText(["XA101","XA113","XA125","XA137","XA149"]);
  await select("排序","arrival-desc");
  await expect(first).toContainText("XA112");
  await select("排序","price-asc");
  await next.click();
  await expect(first).toContainText("XA111");
  await select("出發機場","TSA");
  await expect(rows).toContainText(["XA101","XA104","XA107"]);
  await expect(first).toContainText("TSA");
  await select("出發機場","TPE");
  await expect(first).toContainText("XA102");
  await select("託運行李","unknown");
  await expect(rows).toContainText(["XA103","XA106","XA109"]);
  await select("託運行李","no");
  await expect(rows).toContainText(["XA102","XA105","XA108"]);
  await select("航程","connecting");
  await expect(page.getByText("沒有符合條件的候選")).toBeVisible();
  await page.getByRole("button", {name:"重設篩選"}).click();
  await expect(first).toContainText("XA101");
  expect(offsets).toEqual([0,100]);
  expect(scopes).toEqual(["direct","direct"]);
  expect(unexpected).toEqual([]);
});

test("admin releases a verified denial after a busy response", async ({page,baseURL}) => {
  execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "stop-fixture"], {cwd:".."});
  const writes: string[] = [];
  const releaseBodies: unknown[] = [];
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (request.method() !== "GET" && url.pathname !== "/api/v1/login") writes.push(url.pathname);
    if (url.origin !== baseURL) return route.abort();
    if (url.pathname === "/api/v1/stop/release" && request.method() === "POST") {
      releaseBodies.push(request.postDataJSON());
      if (releaseBodies.length === 1) return route.fulfill({status:409, json:{error:{code:"stop_busy", message:"查價程序忙碌中"}}});
    }
    return route.continue();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入",exact:true}).click();
  const panel = page.getByRole("region", {name:"停查管理"});
  await expect(panel).toContainText("HTTP 403 拒絕存取 · 查詢來源 Ct");
  await expect(panel).toContainText("等待期已滿");
  await panel.getByRole("button", {name:"人工解除停查"}).click();
  await expect(page.getByRole("dialog", {name:"確認解除停查"})).toContainText("解除前會自動備份狀態並留下操作紀錄。解除後，到期排程可能立即執行。");
  const confirm = page.getByRole("button", {name:"備份並解除"});
  await expect(confirm).toBeDisabled();
  await page.getByLabel(/我已確認服務方允許存取/).check();
  await confirm.click();
  await expect(panel).toContainText("解除操作已完成，到期排程可能立即執行。");
  await page.reload();
  await page.getByText(/停查操作紀錄/).click();
  await expect(panel).toContainText("管理員 · HTTP 403 拒絕存取 · 已備份並解除停查");
  await expect(panel.getByRole("button", {name:"人工解除停查"})).toHaveCount(0);
  expect(writes).toEqual(["/api/v1/stop/release", "/api/v1/stop/release"]);
  expect(releaseBodies[0]).toEqual(releaseBodies[1]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("an uncertain release requires a successful status refresh before another attempt", async ({page, baseURL}) => {
  execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "stop-fixture"], {cwd:".."});
  const refresh = gate();
  const revisions: string[] = [];
  const latest = "a".repeat(64);
  let failRefresh = true;
  await page.route("**/api/v1/stop", async route => {
    if (!revisions.length) return route.continue();
    await refresh.pending;
    if (failRefresh) return route.fulfill({status:500, json:{}});
    const response = await route.fetch();
    return route.fulfill({response, json:{...await response.json(), revision:latest}});
  });
  await page.route("**/api/v1/stop/release", route => {
    revisions.push(route.request().postDataJSON().revision);
    return route.fulfill({status:503, json:{}});
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  const panel = page.getByRole("region", {name:"停查管理"});
  const button = panel.getByRole("button", {name:"人工解除停查"});
  async function confirmRelease() {
    await button.click();
    await page.getByLabel(/我已確認服務方允許存取/).check();
    await page.getByRole("button", {name:"備份並解除"}).click();
  }
  await confirmRelease();
  await expect(panel).toContainText("解除結果尚未確認");
  await expect(button).toHaveCount(0);
  refresh.release();
  await expect(panel).toContainText("無法更新停查狀態");
  await expect(button).toHaveCount(0);
  failRefresh = false;
  await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")));
  await expect(button).toBeEnabled();
  expect(revisions).toHaveLength(1);
  expect(revisions[0]).not.toBe(latest);
  await confirmRelease();
  await expect.poll(() => revisions).toEqual([revisions[0], latest]);
});

test("a failed status refresh preserves a pending release and its outcome", async ({page, baseURL}) => {
  execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "stop-fixture"], {cwd:".."});
  const pending = gate();
  let failStatus = false;
  await page.route("**/api/v1/stop", route => failStatus
    ? route.fulfill({status:500, json:{}}) : route.continue());
  await page.route("**/api/v1/stop/release", async route => {
    await pending.pending;
    await route.continue();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  const panel = page.locator('section[aria-label="停查管理"]');
  await panel.getByRole("button", {name:"人工解除停查"}).click();
  await page.getByLabel(/我已確認服務方允許存取/).check();
  const dialog = page.getByRole("dialog", {name:"確認解除停查"});
  await dialog.getByRole("button", {name:"備份並解除"}).click();
  await expect(dialog).toContainText("正在等待查價程序空閒");
  await page.waitForTimeout(2200); // The query becomes stale after two seconds.
  failStatus = true;
  await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")));
  await expect(panel).toContainText("無法更新停查狀態", {timeout:20000});
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("button", {name:"備份並解除"})).toBeDisabled();
  pending.release();
  await expect(dialog).toHaveCount(0);
  await expect(panel).toContainText("解除操作已完成，到期排程可能立即執行。", {timeout:20000});
  await expect(panel.getByRole("button", {name:"人工解除停查"})).toHaveCount(0);
});

async function exposeSavedCatalog(page: Page) {
  await page.route("**/api/v1/tasks/*/offers?*", async route => {
    const response = await route.fetch();
    const comparison = await response.json();
    await route.fulfill({response, json:{...comparison, catalog_available:true,
      catalog_summary_only:false, catalog_current_version:true, catalog_cached:false}});
  });
}

test("catalog browsing is passive and each expanded page requires a click", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.clock.install();
  let revoked = false;
  const posts:number[] = [];
  const reads:number[] = [];
  const requestedSources:string[] = [];
  let partial = true;
  const observed_at = new Date().toISOString();
  const first = {source:"Ct", price_minor:420000};
  const missing = {source:"EzTravel", price_minor:450000, baggage_code:3};
  await exposeSavedCatalog(page);
  await page.route("**/api/v1/tasks/*/fare-catalog?*", route => {
    const query = new URL(route.request().url()).searchParams;
    const departure_date = query.get("departure_date");
    const flight = {airline:"XA", flight_number:"XA121",
      departure:departure_date+"T09:00:00", arrival:departure_date+"T12:30:00"};
    const itinerary = {kind:"direct", legs:[{...flight, departure_city:"TPE", departure_airport:"TPE",
      arrival_city:"OSA", arrival_airport:"KIX", stop_count:0}]};
    const items = [first, missing];
    return route.fulfill({json:{task_id:task, run_id:query.get("run_id"), departure_date,
      limit:Number(query.get("limit")), offset:0, total:items.length,
      snapshot:(partial ? "1" : "2").repeat(64),
      sources:items.map(({source}) => ({source, status:partial && source === "EzTravel" ? "partial" : "full",
        offer_count:1, truncated:false, observed_at})),
      offers:items.map(offer => ({...offer, ordinal:0, kind:"direct", observed_at, flight, itinerary}))}});
  });
  await page.route("**/api/v1/tasks/*/fare-expansion*", route => {
    const request = route.request();
    const isPost = request.method() === "POST";
    const params = isPost ? request.postDataJSON() : Object.fromEntries(new URL(request.url()).searchParams);
    requestedSources.push(params.source);
    const index = Number(params.page);
    (isPost ? posts : reads).push(index);
    if (!isPost && reads.length === 1) return route.fulfill({status:503, json:{detail:"unavailable"}});
    if (revoked) return route.fulfill({json:{...params, status:"unavailable", requests:1, result:null}});
    if (!posts.includes(index)) return route.fulfill({contentType:"application/json", body:"null"});
    const quotes = [
      {status:"verified", offer:{...first, penalties_status:"unavailable", refundable:false}},
      {status:"new", offer:{source:"Ct", price_minor:466600, baggage_kg:20}},
      {status:"unknown_source", offer:{source:null, price_minor:477700, penalties_status:"skipped"}},
      {status:"new", offer:{source:"EzTravel", price_minor:599900, penalties_status:"provided",
        baggage:[{segment:1, passenger:"adult", check_in:"1 件 23 kg", combined_kg:7}],
        penalties:[{kind:"change", allowed:true, passenger:"adult", fee:"TWD1234 起"}]}},
    ];
    return route.fulfill({json:{...params, ordinal:Number(params.ordinal), version:Number(params.version),
      page:index, task_id:task, created_at:observed_at, updated_at:observed_at,
      requests:index ? 1 : 3, status:index ? "complete" : "partial",
      result:{status:index ? "ok" : "partial", total:4, page:index, has_more:index === 0,
        candidates:[{status:"verified", offer:first}, {status:"missing", offer:missing}],
        quotes:quotes.slice(index*3, index*3+3)}}});
  });
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  await page.getByRole("button", {name:"查看清單候選"}).click();
  const catalog = page.getByRole("list", {name:"清單候選"});
  await expect(catalog).toContainText("完整與部分來源");
  await expect(catalog.getByRole("button", {name:"展開航班報價"})).toHaveCount(0);
  await page.getByRole("button", {name:"收合清單候選"}).click();
  partial = false;
  await page.getByRole("button", {name:"查看清單候選"}).click();
  await expect(catalog).toContainText("完整來源");
  await expect(catalog).toContainText("4,200");
  await catalog.getByRole("button", {name:/查看其他方案/}).click();
  await expect(catalog.getByRole("list", {name:"其他方案"})).toContainText("4,500");
  await page.getByRole("combobox", {name:"來源", exact:true}).selectOption("EzTravel");
  await expect(catalog).not.toContainText("4,200");
  await expect(catalog).toContainText("4,500");
  expect(reads).toEqual([]);
  const expand = catalog.getByRole("button", {name:"展開航班報價"}).first();
  await expect(expand).toBeEnabled();
  expect(posts).toEqual([]);
  await expand.click();
  const retry = catalog.getByRole("button", {name:"重試展開"});
  await expect(retry).toBeVisible();
  expect(posts).toEqual([]);
  await retry.click();
  const section = page.getByRole("region", {name:"展開報價"});
  for (const label of ["同輪展開已核對","未返回","展開新增","來源不明","供應商無詳細規定","部分失敗","託運 20 kg"])
    await expect(section).toContainText(label);
  await expect(section).not.toContainText("5,999");
  expect(posts).toEqual([0]);
  expect(new Set(requestedSources)).toEqual(new Set(["EzTravel"]));
  await page.getByRole("button", {name:"更多價格"}).click();
  await expect(section).toContainText("5,999");
  await section.getByText("行李與退改明細").click();
  for (const label of ["1 件 23 kg","手提與個人物品合計上限 7 kg","改票 TWD1234 起"])
    await expect(section.getByText(label, {exact:false})).toBeVisible();
  await expect(page.getByRole("list", {name:"票價方案"})).not.toContainText("5,999");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(posts).toEqual([0,1]);
  const beforePaging = reads.length;
  await section.getByRole("button", {name:"上一頁報價"}).click();
  await expect(section).toContainText("4,666");
  await expect(section).not.toContainText("5,999");
  await section.getByRole("button", {name:"下一頁報價"}).click();
  await expect(section).toContainText("5,999");
  expect(reads.slice(beforePaging)).toEqual([0,1]);
  revoked = true;
  await page.clock.fastForward(31_000);
  await expect(section).toContainText("配對可能已過期或撤銷");
  await expect(section).not.toContainText("5,999");
  await expect(section).toContainText("暫時無法讀取");
  revoked = false;
  await section.getByRole("button", {name:"重新檢查狀態"}).click();
  await expect(section).toContainText("5,999");
  await page.unrouteAll({ behavior: "wait" });
  expect(posts).toEqual([0,1]);
});

test("manual enrichment refreshes both the selected offer and its history summary", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  let requestedRun: string | null = null;
  let completed = false;
  const terms = {condition_status:"matched", checked_baggage:true, baggage_kg:23};
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.route("**/api/v1/tasks/*/enrichment?*", route => {
    const request = route.request();
    const params = Object.fromEntries(new URL(request.url()).searchParams);
    const job = {...params, task_id:task, version:Number(params.version)};
    if (request.method() === "POST") {
      requestedRun = params.run_id;
      return route.fulfill({json:{...job, status:"queued", requests:0}});
    }
    if (params.run_id !== requestedRun) return route.fulfill({contentType:"application/json", body:"null"});
    completed = true;
    return route.fulfill({json:{...job, status:"complete", requests:1}});
  });
  await page.route("**/api/v1/tasks/*/offers?*", async route => {
    const response = await route.fetch();
    const comparison = await response.json();
    if (completed) Object.assign(comparison.offers[0], terms);
    await route.fulfill({response, json:comparison});
  });
  await page.route("**/api/v1/tasks/*/prices?*", async route => {
    const response = await route.fetch();
    const rows = await response.json();
    for (const row of rows) {
      if (completed && row.run_id === requestedRun && row.source === "Ct")
        Object.assign(row.summary_offer, terms);
    }
    await route.fulfill({response, json:rows});
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  const first = page.getByRole("list", {name:"票價方案"}).locator(":scope > li").first();
  const history = page.getByRole("table", {name:"票價歷史"});
  await expect(first).toContainText("不含免費託運");
  await expect(history).toContainText("不含免費託運");
  await page.getByRole("button", {name:"手動補查前三筆"}).click();
  await expect(page.getByText(/補查完成.*請求 1 筆/)).toBeVisible();
  for (const view of [first, history]) {
    await expect(view.getByText(/託運 23 kg/)).toBeVisible();
    await expect(view.getByText("已核對購票條件")).toBeVisible();
  }
  await expect(history).toContainText("不含免費託運");
});

test("mobile Telegram comparison count survives mode changes, reload, edit and copy", async ({page, baseURL}) => {
  await page.setViewportSize({width: 375, height: 812});
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL
    ? route.continue() : route.abort());
  const click = (name:string) => page.getByRole("button", {name, exact:true}).click();
  const field = (name:string) => page.getByLabel(name, {exact:true});
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  const count = field("Telegram 比較方案數");
  const mode = page.getByLabel("查詢模式");
  await expect(count).toBeHidden();
  await mode.selectOption("detail");
  await expect(count).toHaveValue("3");
  await expect(count).toHaveAccessibleDescription(/不會額外查價.*訊息過長/);
  for (const invalid of ["", "0", "1.5", "11"]) {
    await count.fill(invalid);
    await expect(count.and(page.locator(":invalid"))).toHaveCount(1);
  }
  await count.fill("10");
  await mode.selectOption("calendar");
  await expect(count).toBeHidden();
  await expect(count).toBeDisabled();
  await mode.selectOption("detail");
  await expect(count).toHaveValue("10");
  await field("任務名稱").fill("方案筆數");
  await field("出發地").fill("TPE");
  await field("目的地").fill("BKI");
  await field("啟用排程").uncheck();
  await click("建立任務");
  await expect(page).toHaveURL(/\/tasks\//);
  await page.reload();
  await click("編輯任務");
  await expect(count).toHaveValue("10");
  await count.fill("1");
  await click("儲存變更");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.reload();
  await click("複製為新任務");
  await expect(count).toHaveValue("1");
  await click("取消");
});

test("paging alternatives keeps the cheapest separate across source changes", async ({page, baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  const observed_at = new Date().toISOString();
  const posts:string[] = [];
  await exposeSavedCatalog(page);
  await page.route("**/api/v1/tasks/*/fare-catalog?*", route => {
    const query = new URL(route.request().url()).searchParams;
    const departure_date = query.get("departure_date");
    const flight = {airline:"XA", flight_number:"XA121",
      departure:departure_date+"T09:00:00", arrival:departure_date+"T12:30:00"};
    const itinerary = {kind:"direct", legs:[{...flight, departure_city:"TPE", departure_airport:"TPE",
      arrival_city:"OSA", arrival_airport:"KIX", stop_count:0}]};
    const sources = [{source:"Ct", offer_count:1}, {source:"EzTravel", offer_count:12}]
      .map(source => ({...source, status:"full", truncated:false, observed_at}));
    const offers = sources.flatMap(({source, offer_count}) => Array.from({length:offer_count}, (_, ordinal) =>
      ({source, ordinal, kind:"direct", observed_at, flight, itinerary,
        price_minor:source === "Ct" ? 420000 : 430000 + ordinal*10000})));
    return route.fulfill({json:{task_id:task, run_id:query.get("run_id"), departure_date,
      limit:Number(query.get("limit")), offset:0, total:offers.length, snapshot:"3".repeat(64), sources, offers}});
  });
  await page.route("**/*", route => {
    const request = route.request();
    if (new URL(request.url()).origin !== baseURL) return route.abort();
    if (request.method() === "POST" && request.url().includes("/fare-expansion")) {
      posts.push(request.url());
      return route.abort();
    }
    return route.fallback();
  });
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  await page.getByRole("button", {name:"查看清單候選"}).click();
  const catalog = page.getByRole("list", {name:"清單候選"});
  const alternatives = catalog.getByRole("list", {name:"其他方案"});
  const next = catalog.getByRole("button", {name:"下一頁方案"}).first();
  const previous = catalog.getByRole("button", {name:"上一頁方案"}).first();
  await expect(catalog).toContainText("13 筆符合");
  await catalog.getByRole("button", {name:/查看其他方案（12 筆）/}).click();
  await expect(previous).toBeDisabled();
  await expect(alternatives.getByRole("button", {name:"展開航班報價"})).toHaveCount(10);
  await expect(alternatives).not.toContainText("4,200");
  await expect(alternatives).toContainText("5,200");
  await clickNext();
  await previous.click();
  await expect(alternatives).toContainText("4,300");
  await clickNext();

  await page.getByRole("combobox", {name:"來源", exact:true}).selectOption("EzTravel");
  await expect(catalog).toContainText("組內最低候選 · TWD 4,300");
  await expect(catalog).not.toContainText("4,200");
  // Journey remains mounted across filter changes so active Expand state survives.
  await expect(catalog.getByRole("button", {name:/收合其他方案（11 筆）/})).toBeVisible();
  await expect(alternatives).toContainText("5,400");
  await expect(alternatives).not.toContainText("4,300");
  await previous.click();
  await expect(previous).toBeDisabled();
  await expect(alternatives).toContainText("4,400");
  await expect(alternatives).not.toContainText("4,300");
  expect(posts).toEqual([]);

  async function clickNext() {
    await next.click();
    await expect(next).toBeDisabled();
    await expect(catalog).toContainText("組內最低候選 · TWD 4,200");
    await expect(alternatives).not.toContainText("4,200");
    await expect(alternatives.getByRole("button", {name:"展開航班報價"})).toHaveCount(2);
    await expect(alternatives).toContainText("5,300");
    await expect(alternatives).toContainText("5,400");
  }
});

test("catalog loader pins snapshot across pages and reports snapshot changes distinctly", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  const catalogReads: Array<{offset:number; limit:number; snapshot:string | null}> = [];
  let pageZeroReads = 0;
  let mode: "stale" | "version" | "ok" = "stale";
  const observed_at = new Date().toISOString();
  await exposeSavedCatalog(page);
  const firstToken = "a".repeat(64);
  const freshToken = "b".repeat(64);
  await page.route("**/api/v1/tasks/*/fare-catalog?*", route => {
    const query = new URL(route.request().url()).searchParams;
    const offset = Number(query.get("offset"));
    const limit = Number(query.get("limit"));
    const snapshot = query.get("snapshot");
    catalogReads.push({offset, limit, snapshot});
    if (offset === 100 && mode === "stale")
      return route.fulfill({status:409, json:{error:{code:"catalog_snapshot_changed", message:"catalog changed"}}});
    if (offset === 100 && mode === "version")
      return route.fulfill({status:409, json:{error:{code:"task_version_changed", message:"task version changed"}}});

    const departure_date = query.get("departure_date")!;
    const pageZero = offset === 0;
    const token = pageZero ? (++pageZeroReads === 1 ? firstToken : freshToken) : snapshot!;
    const basePrice = token === firstToken ? 420000 : 430000;
    const flight = {airline:"XA", flight_number:"XA121",
      departure:departure_date+"T09:00:00", arrival:departure_date+"T12:30:00"};
    const itinerary = {kind:"direct", legs:[{...flight, departure_city:"TPE", departure_airport:"TPE",
      arrival_city:"OSA", arrival_airport:"KIX", stop_count:0}]};
    const total = 101;
    const count = Math.min(limit, total - offset);
    const offers = Array.from({length:count}, (_, i) => ({
      source:"Ct", price_minor:basePrice + (offset + i) * 100, ordinal:offset + i,
      kind:"direct", observed_at, flight, itinerary,
    }));
    return route.fulfill({json:{task_id:task, run_id:query.get("run_id"), departure_date,
      limit, offset, total, snapshot:token,
      sources:[{source:"Ct", status:"full", offer_count:total, truncated:false, observed_at}],
      offers}});
  });
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  await page.getByRole("button", {name:"查看清單候選"}).click();
  const alert = page.locator(".fare-catalog").getByRole("alert");
  await expect(alert).toHaveText("清單已變更，請重新讀取清單。");
  await expect(page.getByRole("list", {name:"清單候選"})).toHaveCount(0);
  expect(catalogReads).toEqual([
    {offset:0, limit:100, snapshot:null},
    {offset:100, limit:100, snapshot:firstToken},
  ]);

  mode = "version";
  await page.getByRole("button", {name:"重新讀取清單"}).click();
  await expect(alert).toHaveText("任務已更新或仍在執行，請重新整理");
  expect(catalogReads.slice(2)).toEqual([
    {offset:0, limit:100, snapshot:null},
    {offset:100, limit:100, snapshot:freshToken},
  ]);

  mode = "ok";
  await page.getByRole("button", {name:"重新讀取清單"}).click();
  await expect(page.getByText(/直飛 · 已保存 101 筆/)).toBeVisible();
  await expect(page.getByRole("list", {name:"清單候選"})).toContainText("4,300");
  expect(catalogReads.slice(4)).toEqual([
    {offset:0, limit:100, snapshot:null},
    {offset:100, limit:100, snapshot:freshToken},
  ]);
});

test("catalog explorer does not poll or reset state and supports manual refresh after pruning", async ({page,baseURL}) => {
  await page.clock.install();
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "manual"],
    {cwd:"..", encoding:"utf8"}).trim();
  const observed_at = new Date().toISOString();
  let catalogFetches = 0;
  let pruned = false;
  await exposeSavedCatalog(page);
  await page.route("**/api/v1/tasks/*/fare-catalog?*", route => {
    catalogFetches++;
    const query = new URL(route.request().url()).searchParams;
    const departure_date = query.get("departure_date")!;
    const makeOffer = (i: number) => {
      const flight = {airline:"XA", flight_number:`XA${200 + i}`,
        departure:departure_date+`T${String(6 + (i % 12)).padStart(2, "0")}:00:00`,
        arrival:departure_date+`T${String(8 + (i % 12)).padStart(2, "0")}:30:00`};
      return {source:"Ct", ordinal:i, kind:"direct", observed_at, price_minor:400000 + i * 1000, flight,
        itinerary:{kind:"direct", legs:[{...flight, departure_city:"TPE", departure_airport:i % 2 ? "TSA" : "TPE",
          arrival_city:"KIX", arrival_airport:"KIX", stop_count:0}]}};
    };
    const offers = pruned ? [] : Array.from({length:12}, (_, i) => makeOffer(i));
    return route.fulfill({json:{task_id:task, run_id:query.get("run_id"), departure_date,
      limit:Number(query.get("limit")), offset:0, total:offers.length, snapshot:pruned ? "e".repeat(64) : "d".repeat(64),
      sources:[
        {source:"Ct", status:pruned ? "pruned" : "full", offer_count:12, truncated:false, observed_at},
        {source:"EzTravel", status:"full", offer_count:0, truncated:false, observed_at},
      ],
      offers}});
  });
  await page.route("**/api/v1/tasks/*/fare-expansion*", route => {
    const request = route.request();
    const params = request.method() === "POST"
      ? request.postDataJSON()
      : Object.fromEntries(new URL(request.url()).searchParams);
    return route.fulfill({json:{...params, ordinal:Number(params.ordinal), version:Number(params.version),
      page:Number(params.page), task_id:task, created_at:observed_at, updated_at:observed_at,
      requests:1, status:"complete",
      result:{status:"ok", total:1, page:0, has_more:false, candidates:[], quotes:[]}}});
  });
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  await page.getByRole("button", {name:"查看清單候選"}).click();
  const catalog = page.getByRole("list", {name:"清單候選", exact:true});
  await expect(catalog).toContainText("XA200");
  expect(catalogFetches).toBe(1);

  // Source dropdown only offers sources with saved offers present.
  await expect(page.getByRole("combobox", {name:"來源", exact:true}).locator("option")).toHaveText(["全部", "Ct"]);

  await page.getByRole("button", {name:"下一頁候選"}).first().click();
  await expect(catalog).toContainText("XA210");
  await catalog.getByRole("button", {name:"展開航班報價"}).first().click();
  await expect(page.getByRole("region", {name:"展開報價"})).toContainText("展開完成");

  // Waiting past the 15s global refetch interval must not poll or reset explorer/Expand state.
  await page.clock.fastForward(20_000);
  await expect(catalog).toContainText("XA210");
  await expect(page.getByRole("region", {name:"展開報價"})).toContainText("展開完成");
  expect(catalogFetches).toBe(1);

  // Changing sort keeps the mounted Expand instance alive when the offer remains visible.
  await page.getByRole("combobox", {name:"排序", exact:true}).selectOption("price-desc");
  await expect(page.getByRole("region", {name:"展開報價"})).toContainText("展開完成");
  expect(catalogFetches).toBe(1);

  // Manual refresh after pruning reloads the catalog cleanly and surfaces the pruned notice.
  pruned = true;
  await page.getByRole("button", {name:"重新讀取清單"}).click();
  await page.locator(".fare-catalog summary", {hasText:"清單來源"}).click();
  await expect(page.getByText(/Ct · 已清理/)).toBeVisible();
  await expect(page.getByText("沒有符合條件的候選")).toBeVisible();
  expect(catalogFetches).toBe(2);
  await page.unrouteAll({behavior:"wait"});
});

test("conflicting adult baggage stays unknown in comparison and deferred trend details", async ({page, baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "conflict"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  const trend = page.waitForResponse(r => r.url().includes("/price-trend?"));
  await page.getByLabel("歷史觀測範圍").selectOption("trend");
  expect((await trend).ok()).toBe(true);
  const history = page.getByRole("table", {name:"票價歷史"}).locator("tbody tr").filter({hasText:"4,200"});
  const card = page.getByRole("list", {name:"票價方案"}).locator(":scope > li").first();
  await expect(history.getByText("行李與退改明細")).toBeVisible();
  await expect(history.getByText(/手提 7KG/)).toHaveCount(0);
  for (const view of [history, card]) {
    await view.getByText("行李與退改明細").press("Enter");
    await expect(view.getByText(/託運行李額度衝突／未知 · 手提 7KG/)).toBeVisible();
    await expect(view.getByText(/託運 10KG/)).toBeVisible();
    await expect(view).not.toContainText("託運 20KG");
  }
});

test("summary-only history filter keeps the other source's catalog visible", async ({page,baseURL}) => {
  const task = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "explorer-summary"],
    {cwd:"..", encoding:"utf8"}).trim();
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ? route.fallback() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await expect(page.getByRole("button", {name:"新增任務"})).toBeVisible();
  await page.goto("/tasks/"+task);
  await page.getByLabel("票價來源").selectOption("EzTravel");
  const history = page.getByRole("table", {name:"票價歷史"});
  await expect(history).toContainText("僅有票價摘要");
  await expect(history).not.toContainText("7,200");
  await page.getByRole("button", {name:"查看清單候選"}).click();
  await expect(page.getByRole("list", {name:"清單候選"})).toContainText("7,200");
  await expect(page.getByRole("combobox", {name:"來源", exact:true}).locator("option")).toHaveText(["全部", "Ct"]);
});

test("rule preview follows valid active inputs and legacy scope", async ({page, baseURL}) => {
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL
    ? route.continue() : route.abort());
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await page.getByRole("button", {name:"新增任務", exact:true}).click();
  const mode = page.getByLabel("查詢模式");
  const preview = page.locator(".rule-preview");
  const target = page.getByLabel("目標價（元）");
  await mode.selectOption("detail");
  await target.fill("3000");
  await expect(preview).toContainText("目標價 ≤ 3000 元");
  await expect(preview).toContainText("舊版明細通知價");
  for (const value of ["0", "-1", "1.234"]) {
    await target.fill(value);
    await expect(preview).toContainText("部分條件無效");
    await expect(preview).not.toContainText("目標價 ≤");
  }
  await target.fill("");
  await expect(preview).not.toContainText("部分條件無效");
  await target.fill("3000");
  await page.getByLabel("僅限直飛", {exact:true}).check();
  await expect(preview).not.toContainText("舊版明細通知價");
  await page.getByLabel("僅限直飛", {exact:true}).uncheck();
  await page.getByLabel("同時保留轉機票價紀錄").check();
  await page.getByLabel("通知範圍").selectOption("connecting");
  await expect(preview).not.toContainText("舊版明細通知價");
  await page.getByLabel("通知範圍").selectOption("all");
  await page.getByLabel("同時保留轉機票價紀錄").uncheck();
  await mode.selectOption("calendar");
  await expect(preview).not.toContainText("舊版明細通知價");
  await expect(page.locator("#ttl-help")).toContainText("日曆匯入資料可顯示七日");
  await expect(preview).not.toHaveAttribute("aria-live");
  const history = page.getByRole("checkbox", {name:"歷史新低", exact:true});
  const drop = page.getByLabel("最低降價（元）", {exact:true});
  const percent = page.getByLabel("降幅（%）", {exact:true});
  await history.check();
  await drop.fill("100");
  await expect(preview).toContainText("歷史新低（至少降 100 元）");
  await expect(preview).not.toContainText("上次有效查價");
  await percent.fill("5");
  await expect(preview).toContainText("較近 7 天內上次有效查價降價至少 100 元且降幅至少 5%");
  await percent.fill("");
  await drop.fill("");
  await history.uncheck();
  await page.getByLabel("自訂通知規則").check();
  const rearm = page.getByLabel("回升後再提醒（%）");
  await rearm.fill("101");
  await expect(preview).toContainText("部分條件無效");
  await page.getByLabel("同價去重").uncheck();
  await expect(preview).not.toContainText("部分條件無效");
  await page.getByLabel("同價去重").check();
  await expect(rearm).toHaveValue("101");
  await expect(preview).toContainText("部分條件無效");
});

async function promotionDraft(page: Page) {
  const field = (name: string) => page.getByLabel(name, { exact: true });
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  await page.goto("/");
  await field("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  await button("新增任務").click();
  await field("任務名稱").fill("跨日促銷");
  await field("出發地").fill("TPE");
  await field("目的地").fill("KIX");
  await page.getByLabel("查詢模式").selectOption("detail");
  await field("天數").fill("1");
  const toggle = field("設定促銷時段");
  await toggle.press("Space");
  await expect(toggle).toBeChecked();
  const day = (offset: number) => new Date(Date.now() + offset * 86400000).toISOString().slice(0, 10);
  await field("促銷時區").fill("Asia/Taipei");
  await field("促銷開始").fill(day(2) + "T23:00");
  await field("促銷結束").fill(day(3) + "T01:00");
  return {
    field, button, toggle, frequency: page.getByRole("combobox", { name: "促銷頻率", exact: true }), preview: button("預覽促銷"),
    result: page.getByRole("region", { name: "促銷預覽" }),
  };
}

test("promotion preview is read-only and warns about overlaps and budget across presets", async ({ page }) => {
  const { field, button, frequency, preview, result } = await promotionDraft(page);
  const writes: string[] = [];
  page.on("request", request => {
    if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/tasks"))
      writes.push(request.url());
  });
  const endpoint = "**/api/v1/promotion-preview";
  await page.route(endpoint, async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: {
      ...await response.json(), overlap_count: 2, general_remaining: 30, daily_remaining: 30,
      budget_applicable: true, today_demand: 46, today_manual_demand: 0, today_notify_demand: 0,
      additional_demand: 22, additional_manual_demand: 0, additional_notify_demand: 0,
    } });
  });
  for (const [preset, minutes] of [["節省", 30], ["一般", 15], ["積極", 10], ["限時搶票", 5]] as const) {
    await frequency.selectOption(preset);
    const sent = page.waitForRequest(endpoint);
    await preview.press("Enter");
    expect((await sent).postDataJSON().spec.promotion.interval_minutes).toBe(minutes);
    await expect(result).toContainText("另有 2 個任務時段重疊");
    await expect(result).toContainText("促銷可能超出今日剩餘額度");
    await expect(result).toContainText(/預計增加 [1-9]\d* 筆/);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await frequency.selectOption("自訂");
  await field("自訂分鐘").fill("4");
  await expect(button("建立任務")).toBeDisabled();
  await expect(preview).toBeDisabled();
  await expect(result).toBeHidden();
  expect(writes).toEqual([]);
});

test("promotion survives unrelated edits and disabled copy and can be cleared", async ({ page }) => {
  const { field, button, toggle, frequency, preview, result } = await promotionDraft(page);
  await frequency.selectOption("自訂");
  await field("自訂分鐘").fill("8");
  await button("建立任務").click();
  await expect(page).toHaveURL(/\/tasks\//);
  const path = "/api/v1" + new URL(page.url()).pathname;
  const read = async () => (await (await page.request.get(path)).json()).spec;
  const original = (await read()).promotion;
  expect(original).toMatchObject({ interval_minutes: 8, timezone: "Asia/Taipei" });
  const edit = button("編輯任務");
  const save = button("儲存變更");
  await edit.click();
  await field("間隔（分鐘）").fill("90");
  await preview.click();
  await expect(result).toContainText("一般 90 分鐘");
  await expect(result).toContainText("不以今日餘額判斷其他日期");
  await expect(result).not.toContainText("促銷可能超出今日剩餘額度");
  await save.click();
  await expect(save).toBeHidden();
  expect(await read()).toMatchObject({ interval_minutes: 90, promotion: original });
  await button("複製為新任務").click();
  await expect(field("啟用排程")).not.toBeChecked();
  await expect(toggle).toBeChecked();
  await expect(field("自訂分鐘")).toHaveValue("8");
  await preview.click();
  await expect(result).toContainText("排程已停用");
  await button("取消").click();
  await edit.click();
  await toggle.uncheck();
  await save.click();
  await expect(save).toBeHidden();
  expect(await read()).not.toHaveProperty("promotion");
});

test("enabling a promotion previews combined demand without saving", async ({page}) => {
  const { field, button, result } = await promotionDraft(page);
  await field("啟用排程").uncheck();
  await button("建立任務").click();
  await expect(page).toHaveURL(/\/tasks\//);
  await page.route("**/api/v1/promotion-preview", async route => {
    const response = await route.fetch();
    expect(route.request().postDataJSON().spec.enabled).toBe(true);
    await route.fulfill({response, json:{
      ...await response.json(), budget_applicable:true, general_remaining:30, daily_remaining:40,
      today_demand:24, today_manual_demand:5, today_notify_demand:12,
    }});
  });
  await button("啟用").click();
  await expect(result).toContainText("促銷可能超出今日剩餘額度");
  await expect(result).toContainText("通知補查 12 筆");
  await button("返回").click();
  await expect(button("啟用")).toBeVisible();
});

test("promotion rejects skipped DST times and discards late previews", async ({ page }) => {
  const { field, button, preview, result } = await promotionDraft(page);
  const pause = await pauseRequest(page, "**/api/v1/promotion-preview");
  await preview.click();
  await pause.started;
  await field("促銷時區").fill("America/New_York");
  await field("促銷結束").fill("2030-03-10T04:00");
  await field("促銷開始").fill("2030-03-10T02:30");
  const finished = page.waitForResponse("**/api/v1/promotion-preview");
  pause.release();
  await (await finished).finished();
  await expect(page.getByText(/夏令時間/).first()).toBeVisible();
  await expect(button("建立任務")).toBeDisabled();
  await expect(preview).toBeDisabled();
  await expect(result).toBeHidden();
});

test("notification simulation replays draft rules and scopes without saving edit or copy", async ({page, baseURL}, info) => {
  if (info.project.name === "mobile") await page.setViewportSize({width:320, height:720});
  const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "scopes"],
    {cwd:"..", encoding:"utf8"}).trim();
  const path = "/api/v1/tasks/" + key;
  const endpoint = path + "/notification-simulation";
  const unexpected: string[] = [];
  await page.route("**/*", route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin === baseURL && (req.method() === "GET" ||
        (req.method() === "POST" && ["/api/v1/login", endpoint].includes(url.pathname))))
      return route.continue();
    unexpected.push(req.method() + " " + req.url());
    return route.abort();
  });
  const button = (name:string) => page.getByRole("button", {name, exact:true});
  const field = (name:string) => page.getByLabel(name, {exact:true});
  const panel = page.getByRole("region", {name:"通知模擬", exact:true});
  const results = panel.locator(".simulation-results");
  const fits = async () => expect(await panel.evaluate(el =>
    document.documentElement.scrollWidth <= innerWidth && el.scrollWidth <= el.clientWidth)).toBe(true);
  const replay = async () => {
    const response = page.waitForResponse(baseURL + endpoint);
    await button("模擬通知").click();
    const res = await response;
    expect(res.status()).toBe(200);
    return {spec:res.request().postDataJSON().spec, data:await res.json()};
  };
  const local = (minutesAgo:number) =>
    new Date(Date.now() + (480 - minutesAgo) * 60000).toISOString().slice(0,16);
  await page.goto("/");
  await field("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  await expect(button("新增任務")).toBeVisible();
  await page.goto("/tasks/" + key);
  const read = async () => (await page.request.get(path)).json();
  const original = await read();
  await button("編輯任務").click();
  await page.getByRole("combobox", {name:"通知範圍", exact:true}).selectOption("connecting");
  await field("自訂通知規則").check();
  await page.getByRole("combobox", {name:"即時條件組合", exact:true}).selectOption("and");
  await field("首次有價").check();
  const target = field("目標價（元）");
  await target.fill("3900");
  const start = field("模擬開始時間");
  const end = field("模擬結束時間");
  await start.fill(local(60));
  await end.fill(local(1));
  const edit = await replay();
  expect(edit.spec).toMatchObject({connecting_only:true, sources:["Ct"], target_price_minor:390000, rules:{mode:"and"}});
  expect(edit.data).toMatchObject({run_count:1, hit_count:1, truncated:false});
  expect(edit.data.rows).toMatchObject([{source:"Ct", price_minor:383400, baseline_minor:390000, hits:["first","target"]}]);
  await expect(results).toContainText("模擬命中 1 筆");
  await expect(results).toContainText(/3,834/);
  await fits();

  await page.route(baseURL + endpoint, async route => {
    const row = {...edit.data.rows[0], price_minor:"9007199254740993", baseline_minor:"9223372036854775807", comparison_minor:null};
    await route.fulfill({json:{...edit.data, rows:Array(11).fill(row)}});
  }, {times:1});
  await replay();
  await panel.getByRole("button", {name:"下一頁"}).click();
  await expect(results).toContainText("90,071,992,547,409.93");
  await expect(results).toContainText("92,233,720,368,547,758.07");
  await fits();
  await page.route(baseURL + endpoint, async route => {
    const row = {...edit.data.rows[0], baseline_minor:999, comparison_minor:"9007199254740995"};
    await route.fulfill({json:{...edit.data, rows:[row]}});
  }, {times:1});
  await replay();
  await expect(results.locator("li")).toHaveCount(1);
  await expect(results).toContainText("比價基準 90,071,992,547,409.95");
  await replay();
  await expect(results).toContainText(/3,834/);

  await end.fill(local(30));
  await expect(results).toBeHidden();
  expect((await replay()).data.run_count).toBe(0);
  await expect(panel).toContainText("此區間沒有可重播的歷史資料");
  await end.fill(local(1));
  await page.route(baseURL + endpoint, async route => {
    const response = await route.fetch();
    await route.fulfill({response, json:{...await response.json(), truncated:true}});
  }, {times:1});
  await replay();
  await expect(panel).toContainText("已截斷");
  await fits();
  await target.fill("3800");
  await expect(results).toBeHidden();

  const ready = gate(), release = gate(), finished = gate();
  await page.route(baseURL + endpoint, async route => {
    const response = await route.fetch();
    ready.release();
    await release.pending;
    await route.fulfill({response});
    finished.release();
  }, {times:1});
  await button("模擬通知").click();
  await ready.pending;
  await target.fill("4000");
  release.release();
  await finished.pending;
  await expect(button("模擬通知")).toBeEnabled();
  await expect(results).toBeHidden();
  await button("取消").click();

  await button("複製為新任務").click();
  await field("EzTravel").check();
  await field("目標價（元）").fill("4500");
  await start.fill(local(60));
  await end.fill(local(1));
  const copy = await replay();
  expect(copy.spec).toMatchObject({direct_only:true, sources:["Ct","EzTravel"], target_price_minor:450000});
  expect(copy.data.run_count).toBe(1);
  expect(copy.data.rows).toContainEqual(expect.objectContaining({source:"EzTravel", price_minor:null, suppressed:["uncollected"]}));
  await expect(results).toContainText(/4,082/);
  await fits();
  await field("EzTravel").uncheck();
  await expect(results).toBeHidden();
  expect(await read()).toMatchObject({version:original.version, spec:original.spec});
  expect(unexpected).toEqual([]);
});


for (const {zone, end, invalid, valid} of [
  {zone:"America/New_York", end:"2026-11-01T03:00", invalid:["2026-03-08T02:30", "2026-11-01T01:30"], valid:"2026-11-01T00:59"},
  {zone:"Australia/Lord_Howe", end:"2026-04-05T03:00", invalid:["2026-04-05T01:45"], valid:"2026-04-05T01:29"},
  {zone:"Antarctica/Vostok", end:"1994-02-01T00:00", invalid:["1994-01-31T20:00"], valid:"1994-01-31T12:59"},
  {zone:"Pacific/Kwajalein", end:"1969-10-02T00:00", invalid:["1969-09-30T12:00"], valid:"1969-09-30T00:59"},
]) {
  test.describe(`notification simulation clock changes ${zone}`, () => {
    test.use({timezoneId:zone});
    test("rejects ambiguous and nonexistent local minutes", async ({page, baseURL}) => {
      const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "scopes"],
        {cwd:"..", encoding:"utf8"}).trim();
      const button = (name:string) => page.getByRole("button", {name, exact:true});
      await page.goto("/");
      await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
      await button("登入").click();
      await expect(button("新增任務")).toBeVisible();
      await page.goto("/tasks/" + key);
      await button("編輯任務").click();
      await page.getByLabel("模擬結束時間").fill(end);
      const start = page.getByLabel("模擬開始時間");
      for (const value of invalid) {
        await start.fill(value);
        await expect(button("模擬通知")).toBeDisabled();
      }
      await start.fill(valid);
      await expect(button("模擬通知")).toBeEnabled();
    });
  });
}

test.describe("notification simulation UTC range limit", () => {
  test.use({timezoneId:"UTC"});
  test("accepts 366 days but rejects one more minute", async ({page, baseURL}) => {
    const key = execFileSync("python", ["-m", "v3_tests.web_fixture", new URL(baseURL!).port, "scopes"],
      {cwd:"..", encoding:"utf8"}).trim();
    const button = (name:string) => page.getByRole("button", {name, exact:true});
    await page.goto("/");
    await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
    await button("登入").click();
    await expect(button("新增任務")).toBeVisible();
    await page.goto("/tasks/" + key);
    await button("編輯任務").click();
    await page.getByLabel("模擬開始時間").fill("2024-01-01T00:00");
    const end = page.getByLabel("模擬結束時間");
    await end.fill("2025-01-01T00:00");
    await expect(button("模擬通知")).toBeEnabled();
    await end.fill("2025-01-01T00:01");
    await expect(button("模擬通知")).toBeDisabled();
  });
});

test("explicit live calendar choice survives save and clears when switching to detail", async ({page, baseURL}) => {
  const unexpected: string[] = [];
  await page.route("**/*", route => {
    const request = route.request();
    if (new URL(request.url()).origin === baseURL && !(request.method() === "POST" && new URL(request.url()).pathname.endsWith("/runs")))
      return route.continue();
    unexpected.push(request.url());
    return route.abort();
  });
  const click = (name: string) => page.getByRole("button", {name, exact:true}).click();
  const label = (name:string) => page.getByLabel(name);
  const mode = label("查詢模式");
  const source = label("日曆資料來源");
  const article = page.locator("article");
  await page.goto("/");
  await label("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await click("登入");
  await click("新增任務");
  await expect(source).toHaveValue("offline");
  await label("任務名稱").fill("札幌直飛即時日曆");
  await label("出發地").fill("SPK");
  await label("目的地").fill("TPE");
  await label("啟用排程").uncheck();
  await label("日期區間").selectOption("fixed");
  const now = new Date();
  const monthDay = (day: number) => new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, day)).toISOString().slice(0, 10);
  const start = monthDay(1), end = monthDay(28);
  await label("開始日期").fill(start);
  await label("結束日期").fill(end);
  await label("僅限直飛").check();
  await source.selectOption("live");
  await expect(page.getByText(/每個雙月視窗一筆請求/)).toBeVisible();
  await mode.selectOption("detail");
  await expect(source).toHaveCount(0);
  await mode.selectOption("calendar");
  await expect(source).toHaveValue("live");
  await expect(label("僅限直飛")).toBeChecked();
  await click("建立任務");
  await expect(article).toContainText("即時日曆參考價 · 僅直飛");
  await expect(page.getByRole("button",{name:"檢查日曆匯入狀態"})).toHaveCount(0);
  const saved = async () => (await (await page.request.get("/api/v1" + new URL(page.url()).pathname)).json()).spec;
  expect(await saved()).toMatchObject({mode:"calendar", live_calendar:true, direct_only:true,
    sources:["EzTravel"], start_date:start, end_date:end, enabled:false});
  await page.reload();
  await click("編輯任務");
  await expect(source).toHaveValue("live");
  await source.selectOption("offline");
  await click("儲存變更");
  await expect(page.getByRole("button",{name:"檢查日曆匯入狀態"})).toBeVisible();
  expect((await saved()).live_calendar).toBeFalsy();
  await click("編輯任務");
  await source.selectOption("live");
  await mode.selectOption("detail");
  await click("儲存變更");
  await expect(article).toContainText("明細票價 · 僅直飛");
  expect((await saved()).live_calendar).toBeFalsy();
  expect(unexpected).toEqual([]);
});

test("jitter settings save and show the nominal window", async ({page}) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", {name:"登入", exact:true}).click();
  await page.getByRole("button", {name:"新增任務", exact:true}).click();
  await page.getByLabel("任務名稱").fill("偏移設定驗證");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
  await page.getByLabel("查詢模式").selectOption("detail");
  await page.getByLabel("天數").fill("7");
  await page.getByLabel("排程時間隨機偏移").check();
  await page.getByLabel("偏移比例（0～0.25）").fill("0.1");
  await page.getByLabel("偏移上限（秒）").fill("90");
  await page.getByLabel("請求延遲隨機化").check();
  await page.getByLabel("請求延遲下限（秒）").fill("2");
  await page.getByLabel("請求延遲上限（秒）").fill("3");
  await page.getByRole("button", {name:"建立任務", exact:true}).click();
  await expect(page).toHaveURL(/\/tasks\//);
  const schedule = page.locator("article .schedule");
  await expect(schedule).toContainText("首輪免偏移");
  const id = new URL(page.url()).pathname.split("/").pop();
  // The shared fixture may already span several pages. Check the actual
  // selected card even when this test runs after the rest of the suite.
  const list = page.locator("aside .task-list");
  for (let offset = 0; ; offset += 50) {
    const response = await page.request.get(`/api/v1/tasks?offset=${offset}&limit=50`);
    expect(response.ok()).toBe(true);
    const rows: {id:string}[] = await response.json();
    if (rows.some(row => row.id === id)) break;
    expect(rows).toHaveLength(50);
    await expect(list.locator("a").first()).toHaveAttribute("href", `/tasks/${rows[0].id}`);
    await page.locator("aside").getByRole("button", {name:"下一頁", exact:true}).click();
  }
  const selected = list.locator("a[aria-current=page]");
  await expect(selected).toHaveAttribute("href", `/tasks/${id}`);
  await expect(selected).toContainText("首輪免偏移");
  const task = await (await page.request.get(`/api/v1/tasks/${id}`)).json();
  expect(task.spec).toMatchObject({schedule_jitter_enabled:true, schedule_jitter_ratio:0.1,
    schedule_jitter_max_seconds:90, request_jitter_enabled:true,
    request_delay_min_seconds:2, request_delay_max_seconds:3});
  expect(task.initial_due_at).toBe(task.next_run_at);
  const click = (name:string) => page.getByRole("button", {name, exact:true}).click();
  await click("編輯任務");
  await page.getByLabel("任務名稱").fill("偏移設定改名");
  await click("儲存變更");
  await expect(page.locator("article .task-name")).toHaveText("偏移設定改名");
  await expect(schedule).toContainText("首輪免偏移");
  await click("編輯任務");
  await page.getByLabel("間隔（分鐘）", {exact:true}).fill("17");
  await click("儲存變更");
  await expect(schedule).toContainText("下次原訂");
  await expect(schedule).toContainText("可能時間");
});
