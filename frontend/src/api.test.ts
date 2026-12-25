import { afterEach, expect, test, vi } from "vitest";
import { api, StaleSessionError } from "./api";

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

test("a delayed rejection from an old session cannot expire a newer login", async () => {
  const dispatchEvent = vi.fn();
  vi.stubGlobal("window", { dispatchEvent });
  let rejectOld!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (url.endsWith("/health")) return new Promise<Response>(resolve => { rejectOld = resolve });
    return Promise.resolve(Response.json({ csrf: "new-token" }));
  }));
  await api.session();
  const oldRequest = api.health();
  await api.login("test");
  rejectOld(Response.json({}, { status: 401 }));
  await expect(oldRequest).rejects.toBeInstanceOf(StaleSessionError);
  expect(dispatchEvent).not.toHaveBeenCalled();
  await api.logout();
  expect(fetch).toHaveBeenLastCalledWith("/api/v1/logout", expect.objectContaining({
    headers: expect.objectContaining({ "X-CSRF-Token": "new-token" }),
  }));
});

test("confirms one delivery and explains recovery conflicts", async () => {
  const fetch = vi.fn(async () => new Response(null, { status: 409 }));
  vi.stubGlobal("fetch", fetch);
  await expect(api.recoverDelivery("a/b")).rejects.toThrow("無法補送");
  expect(fetch).toHaveBeenCalledExactlyOnceWith(
    "/api/v1/deliveries/a%2Fb/recover",
    expect.objectContaining({ method: "POST", body: '{"confirm":true}' }),
  );
});

test("explains missing or deleted-task recovery 404s distinctly", async () => {
  vi.stubGlobal("fetch", async () => new Response(null, { status: 404 }));
  await expect(api.recoverDelivery("a/b")).rejects.toMatchObject({
    status: 404,
    message: "找不到這筆投遞或所屬任務已刪除，無法補送。",
  });
  await expect(api.task("missing")).rejects.toMatchObject({
    status: 404,
    message: "找不到這筆資料",
  });
});

test("explains calendar-status 503 distinctly from other 503 responses", async () => {
  vi.stubGlobal("fetch", async () => new Response(null, { status: 503 }));
  await expect(api.calendarStatus("task/1", 1)).rejects.toMatchObject({
    status: 503,
    message: "日曆忙碌或無法讀取，請核對匯入檔後再試。",
  });
  await expect(api.health()).rejects.toMatchObject({
    status: 503,
    message: "暫時無法完成操作，請稍後再試",
  });
});

test("filters raw observations separately from all-time extrema", async () => {
  const fetch = vi.fn(async () => Response.json([]));
  vi.stubGlobal("fetch", fetch);
  await api.prices("a", "2030-05-01", "2030-05-01", "", 50, 3, "2029-01-01T00:00:00Z");
  expect(fetch).toHaveBeenLastCalledWith(
    "/api/v1/tasks/a/prices?start=2030-05-01&end=2030-05-01&offset=50&version=3&observed_since=2029-01-01T00%3A00%3A00Z",
    expect.anything(),
  );
  await api.priceTrend("a/b", "2030-05-01", "Ct", 3);
  expect(fetch).toHaveBeenLastCalledWith(
    "/api/v1/tasks/a%2Fb/price-trend?departure_date=2030-05-01&source=Ct&version=3",
    expect.anything(),
  );
});

test("explains 409 conflicts distinctly for /runs vs generic mutations", async () => {
  vi.stubGlobal("fetch", async () => new Response(null, { status: 409 }));
  const expectedRuns = "無法執行：任務已更新、仍在執行，或出發日皆已過期，請重新整理。";
  await expect(api.enqueue("task/1")).rejects.toMatchObject({
    status: 409,
    message: expectedRuns,
  });
  await expect(api.enqueue("task/1", 2)).rejects.toMatchObject({
    status: 409,
    message: expectedRuns,
  });
  await expect(
    api.updateTask("task/1", { name: "x", origin: "TPE", destination: "KIX", rolling_days: 2 } as Parameters<typeof api.updateTask>[1], 1),
  ).rejects.toMatchObject({
    status: 409,
    message: "任務已更新或仍在執行，請重新整理",
  });
});

test("sends the displayed schedule including an explicit null", async () => {
  const fetch = vi.fn(async (url: string, init: RequestInit) => Response.json({ url, method: init.method }));
  vi.stubGlobal("fetch", fetch);
  const spec = {} as Parameters<typeof api.updateTask>[1];
  await api.updateTask("task", spec, 2, null);
  expect(JSON.parse(fetch.mock.calls[0][1].body as string)).toEqual({ spec, version: 2, expected_next_run_at: null });
  await api.updateTask("task", spec, 2, "2030-01-01T00:00:00Z");
  expect(JSON.parse(fetch.mock.calls[1][1].body as string).expected_next_run_at).toBe("2030-01-01T00:00:00Z");
});

test.each([200, 409])("a delayed save (%i) cannot cause a task conflict in a new session", async status => {
  let resolveSave!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (url.endsWith("/tasks/task")) return new Promise<Response>(resolve => { resolveSave = resolve });
    return Promise.resolve(Response.json({ csrf: "token" }));
  }));
  await api.session();
  const save = api.updateTask("task", {} as Parameters<typeof api.updateTask>[1], 1);
  await api.login("test");
  resolveSave(Response.json({ id: "task" }, { status }));
  await expect(save).rejects.toBeInstanceOf(StaleSessionError);
});

test("logout refreshes stale CSRF and preserves a session when retry fails", async () => {
  const dispatchEvent = vi.fn();
  vi.stubGlobal("window", { dispatchEvent });
  let logoutCalls = 0;
  let sessionCalls = 0;
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(async (url) => {
    if (url.endsWith("/logout")) {
      logoutCalls++;
      return Response.json({}, { status: 403 });
    }
    sessionCalls++;
    return Response.json({ csrf: sessionCalls === 1 ? "stale" : "current" });
  });
  vi.stubGlobal("fetch", fetchMock);
  await api.session();
  await expect(api.logout()).rejects.toMatchObject({ message: "登出未完成，請稍後再試" });
  expect(logoutCalls).toBe(2);
  expect(dispatchEvent).not.toHaveBeenCalled();
  const logoutRequests = fetchMock.mock.calls.filter(([url]) => url.endsWith("/logout"));
  expect(logoutRequests).toHaveLength(2);
  expect(logoutRequests[0][1]).toEqual(expect.objectContaining({
    headers: expect.objectContaining({ "X-CSRF-Token": "stale" }),
  }));
  expect(logoutRequests[1][1]).toEqual(expect.objectContaining({
    headers: expect.objectContaining({ "X-CSRF-Token": "current" }),
  }));
});

test("a login during logout refresh keeps the new session current", async () => {
  let sessionCalls = 0;
  let resolveRefresh!: (response: Response) => void;
  let logoutCalls = 0;
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>((url) => {
    if (url.endsWith("/logout")) {
      logoutCalls++;
      return Promise.resolve(Response.json({}, { status: 403 }));
    }
    if (url.endsWith("/session")) {
      sessionCalls++;
      if (sessionCalls === 1) return Promise.resolve(Response.json({ csrf: "old" }));
      return new Promise<Response>(resolve => { resolveRefresh = resolve });
    }
    if (url.endsWith("/login")) return Promise.resolve(Response.json({ csrf: "new-login" }));
    return Promise.resolve(Response.json({ id: "task" }));
  });
  vi.stubGlobal("fetch", fetchMock);
  await api.session();
  const logout = api.logout();
  await vi.waitFor(() => expect(sessionCalls).toBe(2));
  await api.login("test");
  resolveRefresh(Response.json({ csrf: "stale-refresh" }));
  await expect(logout).resolves.toBe(false);
  expect(logoutCalls).toBe(1);
  await api.updateTask("task", {} as Parameters<typeof api.updateTask>[1], 1);
  const save = fetchMock.mock.calls.find(([url]) => url.endsWith("/tasks/task"));
  expect(save?.[1]).toEqual(expect.objectContaining({
    headers: expect.objectContaining({ "X-CSRF-Token": "new-login" }),
  }));
});

test.each(["logout", "refresh"])("confirmed 401 during %s signs out", async phase => {
  let firstSession = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/session")) {
      if (firstSession) { firstSession = false; return Response.json({ csrf: "token" }); }
      return Response.json({}, { status: 401 });
    }
    return Response.json({}, { status: phase === "logout" ? 401 : 403 });
  }));
  await api.session();
  await expect(api.logout()).resolves.toBe(true);
});

test.each([200, 403])("a concurrent write rejection cannot interrupt logout (retry %i)", async status => {
  const dispatchEvent = vi.fn();
  vi.stubGlobal("window", { dispatchEvent });
  let rejectWrite!: (response: Response) => void;
  let refresh!: (response: Response) => void;
  let logoutCalls = 0;
  let writeCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/login")) return Response.json({ csrf: "old" });
    if (url.endsWith("/session")) return new Promise<Response>(resolve => { refresh = resolve; });
    if (url.endsWith("/logout")) return Response.json({}, { status: ++logoutCalls === 1 ? 403 : status });
    writeCalls++;
    return new Promise<Response>(resolve => { rejectWrite = resolve; });
  }));
  await api.login("test");
  const write = api.enqueue("task");
  const logout = api.logout();
  await vi.waitFor(() => expect(refresh).toBeDefined());
  rejectWrite(Response.json({}, { status: 403 }));
  await expect(write).rejects.toMatchObject({ status: 403 });
  refresh(Response.json({ csrf: "current" }));
  if (status === 200) await expect(logout).resolves.toBe(true);
  else await expect(logout).rejects.toMatchObject({ message: "登出未完成，請稍後再試" });
  expect(logoutCalls).toBe(2);
  expect(writeCalls).toBe(1);
  expect(dispatchEvent).not.toHaveBeenCalled();
});

test("a current task conflict stays a real HTTP 409", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status: 409 })));
  await expect(api.updateTask("task", {} as Parameters<typeof api.updateTask>[1], 1))
    .rejects.toMatchObject({ status: 409 });
});

test("manual supplement lookup is read-only and explicit POST is CSRF-protected", async () => {
  const fetch = vi.fn(async () => Response.json({ csrf: "manual" }));
  vi.stubGlobal("fetch", fetch);
  await api.session();
  const { signal } = new AbortController();
  await api.enrichment("a", "r", "2030-01-01", 3, signal);
  await api.requestEnrichment("a", "r", "2030-01-01", 3);
  const url = "/api/v1/tasks/a/enrichment?run_id=r&departure_date=2030-01-01&version=3";
  expect(fetch).toHaveBeenNthCalledWith(2, url, expect.objectContaining({ method:"GET", headers:{}, signal }));
  expect(fetch).toHaveBeenNthCalledWith(3, url, expect.objectContaining({
    method:"POST", headers:expect.objectContaining({"X-CSRF-Token":"manual"}),
  }));
})

test("budget writes with an uncertain outcome prompt a reread", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(new Response("proxy error", { status: 503 }))
    .mockRejectedValueOnce(new TypeError("network")));
  for (const status of [503, 0]) {
    await expect(api.updateBudget({ version: 1, daily_limit: 900, reserve_percent: 10, warning_percent: 80 }))
      .rejects.toMatchObject({ status, message: "無法確認請求額度是否已更新，請重新讀取設定與用量。" });
  }
});

test("parses bounded error codes without exposing server messages", async () => {
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ error: { code: "catalog_retention_blocked", message: "private" } }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ error: { code: "INVALID-CODE", message: "private" } }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ error: { code: "a".repeat(65), message: "private" } }, { status: 503 })));
  await expect(api.previewRetention()).rejects.toMatchObject({
    status: 503,
    code: "catalog_retention_blocked",
    message: "暫時無法完成操作，請稍後再試",
  });
  await expect(api.previewRetention()).rejects.toMatchObject({
    status: 503,
    code: undefined,
    message: "暫時無法完成操作，請稍後再試",
  });
  await expect(api.previewRetention()).rejects.toMatchObject({
    status: 503,
    code: undefined,
    message: "暫時無法完成操作，請稍後再試",
  });
});

test.each([401, 403])("expires session on %i without awaiting response.json()", async status => {
  const dispatchEvent = vi.fn();
  vi.stubGlobal("window", { dispatchEvent });
  const json = vi.fn(async () => ({ error: { code: "auth_error" } }));
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status, json }) as unknown as Response));
  await expect(api.health()).rejects.toMatchObject({ status, code: undefined });
  expect(json).not.toHaveBeenCalled();
  expect(dispatchEvent).toHaveBeenCalledWith(expect.objectContaining({ type: "session-expired" }));
});

test("catalog passes options limit, snapshot, and scope with default limit 20", async () => {
  const fetch = vi.fn(async () => Response.json({ offers: [] }));
  vi.stubGlobal("fetch", fetch);
  const { signal } = new AbortController();
  await api.catalog("t/1", "r1", "2030-01-01", 2, 0, signal);
  await api.catalog("t/1", "r1", "2030-01-01", 2, 20, signal, { limit: 10, snapshot: "abc", scope: "direct" });
  expect(fetch).toHaveBeenNthCalledWith(
    1,
    "/api/v1/tasks/t%2F1/fare-catalog?run_id=r1&departure_date=2030-01-01&version=2&offset=0&limit=20",
    expect.objectContaining({ method: "GET", signal }),
  );
  expect(fetch).toHaveBeenNthCalledWith(
    2,
    "/api/v1/tasks/t%2F1/fare-catalog?run_id=r1&departure_date=2030-01-01&version=2&offset=20&limit=10&snapshot=abc&scope=direct",
    expect.objectContaining({ method: "GET", signal }),
  );
});

test("unrelated errors do not wait for a stalled body", async () => {
  const body = new ReadableStream({ pull() { return new Promise(() => {}); } });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status: 503 })));
  await expect(api.health()).rejects.toMatchObject({ status: 503, code: undefined });
});

test("retention error body reads have time and size limits", async () => {
  vi.useFakeTimers();
  try {
    const body = new ReadableStream({ pull() { return new Promise(() => {}); } });
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(new Response(body, { status: 503 }))
      .mockResolvedValueOnce(new Response("x".repeat(4097), { status: 503 })));
    const pending = api.previewRetention().catch(error => error);
    await vi.advanceTimersByTimeAsync(501);
    expect(await pending).toMatchObject({ status: 503, code: undefined });
    await expect(api.previewRetention()).rejects.toMatchObject({ status: 503, code: undefined });
  } finally {
    vi.useRealTimers();
  }
});

test.each(["catalog_snapshot_changed", "task_version_changed"])("catalog preserves conflict code %s", async code => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ error: { code } }, { status: 409 })));
  await expect(api.catalog("t", "r", "2030-01-01", 1, 20, new AbortController().signal, { snapshot: "abc" }))
    .rejects.toMatchObject({ status: 409, code });
});

test("leaves omitted TTL to the create and update endpoints", async () => {
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  const spec = { name: "example", origin: "TPE", destination: "KIX", rolling_days: 2 };
  await api.createTask(spec);
  await api.updateTask("saved", spec, 4);
  expect(fetch).toHaveBeenNthCalledWith(1, "/api/v1/tasks",
    expect.objectContaining({ method: "POST", body: JSON.stringify(spec) }));
  expect(fetch).toHaveBeenNthCalledWith(2, "/api/v1/tasks/saved",
    expect.objectContaining({ method: "PUT", body: JSON.stringify({ spec, version: 4 }) }));
});

const busy = () => Response.json({ error: { code: "stop_busy" } }, { status: 409 });

test("retries busy releases with identical confirmation and revision", async () => {
  const fetch = vi.fn().mockImplementationOnce(busy).mockImplementationOnce(busy)
    .mockResolvedValueOnce(Response.json({ ok: true }));
  vi.stubGlobal("fetch", fetch);
  await expect(api.releaseStop("rev")).resolves.toEqual({ ok: true });
  expect(fetch).toHaveBeenCalledTimes(3);
  for (const [url, options] of fetch.mock.calls) {
    expect(url).toBe("/api/v1/stop/release");
    expect(options.method).toBe("POST");
    expect(JSON.parse(options.body)).toEqual({ revision: "rev", permission_confirmed: true });
  }
});

test("stops after three busy responses", async () => {
  const fetch = vi.fn(busy);
  vi.stubGlobal("fetch", fetch);
  await expect(api.releaseStop("rev")).rejects.toMatchObject({ code: "stop_busy", message: expect.stringContaining("仍忙碌") });
  expect(fetch).toHaveBeenCalledTimes(3);
});

test.each([
  [409, '{"error":{"code":"stop_changed"}}'],
  [409, '{"code":"stop_busy"}'],
  [409, 'stop_busy'],
  [503, '{"error":{"code":"stop_busy"}}'],
  [0, 'offline'],
] as const)("never retries ambiguous or non-busy release failures %s %s", async (status, body) => {
  const fetch = vi.fn(async () => {
    if (!status) throw new Error(body);
    return new Response(body, { status });
  });
  vi.stubGlobal("fetch", fetch);
  await expect(api.releaseStop("rev")).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test.each(["login", "logout"] as const)("abandons busy retries after %s starts", async action => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn().mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve }))
    .mockResolvedValueOnce(Response.json({ csrf: "new" }));
  vi.stubGlobal("fetch", fetch);
  const pending = api.releaseStop("rev");
  const change = action === "login" ? api.login("test") : api.logout();
  if (action === "login") await change;
  finish(busy());
  await expect(pending).rejects.toBeInstanceOf(StaleSessionError);
  await change;
  expect(fetch).toHaveBeenCalledTimes(2);
});

test("a failed logout still cancels retries from a prior release", async () => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn().mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve }))
    .mockRejectedValueOnce(new Error("offline"));
  vi.stubGlobal("fetch", fetch);
  const pending = api.releaseStop("rev");
  await expect(api.logout()).rejects.toThrow("offline");
  finish(busy());
  await expect(pending).rejects.toBeInstanceOf(StaleSessionError);
  expect(fetch).toHaveBeenCalledTimes(2);
});

test("aborts a stalled release and asks for verification without replaying it", async () => {
  vi.useFakeTimers();
  try {
    const fetch = vi.fn((_url: string, { signal }: { signal: AbortSignal }) =>
      new Promise<Response>((_, reject) => {
        signal.addEventListener("abort", () => reject(signal.reason));
      }));
    vi.stubGlobal("fetch", fetch);
    const result = expect(api.releaseStop("rev")).rejects.toMatchObject({
      status: 0, message: expect.stringContaining("核對停查狀態與操作紀錄"),
    });
    await vi.advanceTimersByTimeAsync(12_000);
    await result;
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});

test.each([null, {}, {ok:false}, {ok:"true"}])("rejects an unconfirmed successful response %j without retry", async body => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(body));
  vi.stubGlobal("fetch", fetch);
  await expect(api.releaseStop("rev")).rejects.toMatchObject({
    status: 0, message: expect.stringContaining("無法確認解除結果"),
  });
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("reports an unknown outcome when the release response is lost", async () => {
  const fetch = vi.fn().mockRejectedValueOnce(new TypeError("offline"));
  vi.stubGlobal("fetch", fetch);
  await expect(api.releaseStop("rev")).rejects.toMatchObject({
    status: 0, message: expect.stringContaining("無法確認解除結果"),
  });
  expect(fetch).toHaveBeenCalledTimes(1);
});

test.each(["pending", "failed"])("a %s login cancels existing busy retries", async state => {
  let finishRelease!: (response: Response) => void;
  let failLogin!: (error: Error) => void;
  const fetch = vi.fn().mockReturnValueOnce(new Promise<Response>(resolve => { finishRelease = resolve }))
    .mockReturnValueOnce(new Promise<Response>((_, reject) => { failLogin = reject }));
  vi.stubGlobal("fetch", fetch);
  const release = api.releaseStop("rev");
  const login = expect(api.login("test")).rejects.toThrow("offline");
  if (state === "failed") {
    failLogin(new Error("offline"));
    await login;
  }
  finishRelease(busy());
  try {
    await expect(release).rejects.toBeInstanceOf(StaleSessionError);
    expect(fetch).toHaveBeenCalledTimes(2);
  } finally {
    if (state === "pending") failLogin(new Error("offline"));
    await login;
  }
});
