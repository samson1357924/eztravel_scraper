import { afterEach, expect, test, vi } from "vitest";
import { api } from "./api";

afterEach(() => vi.unstubAllGlobals());

test("sends CSRF only on changes and discards it on logout", async () => {
  const fetch = vi.fn(async () => Response.json({ csrf: "token" }));
  vi.stubGlobal("fetch", fetch);
  await api.session();
  await api.tasks();
  await api.logout();
  await api.login("test");
  expect(fetch).toHaveBeenNthCalledWith(
    2,
    "/api/v1/tasks?offset=0",
    expect.objectContaining({
      headers: {},
      credentials: "same-origin",
      cache: "no-store",
    }),
  );
  expect(fetch).toHaveBeenNthCalledWith(
    3,
    "/api/v1/logout",
    expect.objectContaining({
      headers: expect.objectContaining({ "X-CSRF-Token": "token" }),
    }),
  );
  expect(fetch).toHaveBeenNthCalledWith(
    4,
    "/api/v1/login",
    expect.objectContaining({
      headers: { "Content-Type": "application/json" },
    }),
  );
});
test("encodes resource identifiers and omits empty filters", async () => {
  const fetch = vi.fn(async () => Response.json([]));
  vi.stubGlobal("fetch", fetch);
  await api.prices("task/1", undefined, "", "Ct", 50);
  expect(fetch).toHaveBeenCalledWith(
    "/api/v1/tasks/task%2F1/prices?source=Ct&offset=50",
    expect.anything(),
  );
});
test("never exposes a rejected payload and expires a stale session", async () => {
  const dispatchEvent = vi.fn();
  vi.stubGlobal("window", { dispatchEvent });
  vi.stubGlobal("fetch", async () =>
    Response.json({ error: { message: "密碼 test" } }, { status: 401 }),
  );
  await expect(api.health()).rejects.toMatchObject({
    status: 401,
    message: "請確認管理密碼",
  });
  expect(dispatchEvent).toHaveBeenCalledWith(
    expect.objectContaining({ type: "session-expired" }),
  );
});
