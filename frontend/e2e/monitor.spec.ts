import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";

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
    if (r.status() >= 400 && r.status() !== 401) failures.push(r.url());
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
  await button("新增任務").click();
  await page.getByLabel("任務名稱").fill("大阪・冬季旅行");
  await page.getByLabel("出發地").fill("TPE");
  await page.getByLabel("目的地").fill("KIX");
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
  await page.getByLabel("票價來源").selectOption("Ct");
  await expect(history).not.toContainText("EzTravel");
  await expect(history).toContainText("Ct");
  await page.context().clearCookies();
  await page.getByRole("link", { name: "通知設定" }).click();
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await button("登入").click();
  await page.getByRole("link", { name: "監控總覽" }).click();
  await button("編輯任務").click();
  await page.getByLabel("任務名稱").fill("關西假期");
  await button("儲存變更").click();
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
  await page.getByRole("link", { name: "監控總覽" }).click();
  await button("編輯任務").click();
  await button("刪除任務").click();
  await button("確認刪除").click();
  await expect(page.getByText("尚無監控任務")).toBeVisible();
  await button("登出").click();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
  expect(failures).toEqual([]);
});

test("a rejected logout clears the workspace and permits a fresh login", async ({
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
  await login();
  await logout.click();
  await expect(password).toBeVisible();
  expect((await page.request.get("/api/v1/tasks")).status()).toBe(401);
});

test("a second tab login makes the first tab recover from its stale session", async ({ page, context }) => {
  await page.goto("/");
  await page.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await page.getByRole("button", { name: "登入" }).click();
  await expect(page.getByRole("button", { name: "登出" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("link", { name: "跳至主要內容" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();

  const second = await context.newPage();
  await second.goto("/");
  await expect(second.getByRole("button", { name: "登出" })).toBeVisible();
  await second.getByRole("button", { name: "登出" }).click();
  await expect(second.getByLabel("管理密碼")).toBeVisible();
  await second.getByLabel("管理密碼").fill(process.env.WEB_TEST_PASSWORD!);
  await second.getByRole("button", { name: "登入" }).click();
  await expect(second.getByRole("button", { name: "登出" })).toBeVisible();

  await page.getByRole("button", { name: "登出" }).click();
  await expect(page.getByLabel("管理密碼")).toBeVisible();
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
  await button("建立任務").click();
  await button("立即執行").click();
  tick(baseURL!);
  await expect(page.locator("article")).toContainText("成功");
  await page.reload();
  await expect(page.getByRole("table", { name: "票價歷史" })).toBeVisible();
  await expect(page.getByText("已取得完整紀錄中的最低價")).toBeVisible();

  await page.route("**/api/v1/tasks/*/calendar?*", route => route.fulfill({ status: 409, json: {} }));
  await page.route("**/api/v1/runs?*", route => route.fulfill({ status: 500, json: {} }));
  await page.waitForTimeout(2100);
  await page.getByRole("link", { name: "執行紀錄", exact: true }).click();
  await page.getByRole("link", { name: "監控總覽", exact: true }).click();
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
  await page.waitForTimeout(2100);
  await page.getByRole("link", { name: "執行紀錄", exact: true }).click();
  await page.getByRole("link", { name: "監控總覽", exact: true }).click();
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
