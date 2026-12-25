import type { components } from "./schema";

type Models = components["schemas"];
type Session = Models["Session"];
// The generator marks defaulted fields as required. Requests may omit them,
// including the TTL, whose omission has different POST and PUT semantics.
type TaskInput<T extends Models["CreateTaskSpec"] | Models["TaskSpec"]> =
  Pick<T, "name" | "origin" | "destination"> & Partial<T>;
export type TaskSpec = Models["TaskSnapshot"];
export type Simulation = Models["NotificationSimulation"];
export type PromotionPreview = Models["PromotionPreview"];
export type Task = Models["Task"];
export type TaskListItem = Models["TaskListItem"];
export type Run = Models["Run"];
export type FareScopes = Models["FareScopes"];
export type FareScope = FareScopes["current"];
export type OfferComparison = Models["OfferComparison"];
export type Price = Models["Price"];
export type CalendarStatus = Models["CalendarStatus"];
export type CalendarRow = Models["CalendarRow"];
export type Channel = Models["Channel"];
export type ChannelName = Channel["channel"];
export type Delivery = Models["Delivery"];
export type AlertEvent = Models["Event"];
export type Health = Models["Health"];
export type StopStatus = Models["Status"];
export type Reliability = Models["Reliability"];

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public code?: string,
  ) {
    super(message);
  }
}
// A response from a previous login must never enter HTTP conflict recovery.
export class StaleSessionError extends Error {}

let logoutGeneration: number | undefined;
let authAttempts = 0;
let pendingAuthentications = 0;
let csrf = "";
let sessionGeneration = 0;
type Params = Record<string, string | number | undefined>;
function query(path: string, params: Params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") search.set(key, String(value));
  }
  return search.size ? path + "?" + search : path;
}
async function structuredErrorCode(response: Response): Promise<string | undefined> {
  const reader = response.body?.getReader();
  if (!reader) return undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const read = async () => {
      const chunks: Uint8Array[] = [];
      let size = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > 4096) return undefined;
        chunks.push(value);
      }
      const bytes = new Uint8Array(size);
      let offset = 0;
      for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
      const payload: unknown = JSON.parse(new TextDecoder().decode(bytes));
      const raw = (payload as { error?: { code?: unknown } } | null)?.error?.code;
      return typeof raw === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(raw) ? raw : undefined;
    };
    return await Promise.race([read(), new Promise<undefined>(resolve => {
      timer = setTimeout(() => resolve(undefined), 500);
    })]);
  } catch {
    // Non-JSON or unreadable error bodies use local fallback messages.
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    void reader.cancel().catch(() => {});
  }
  return undefined;
}

async function request<T>(
  path: string,
  method = "GET",
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const generation = sessionGeneration;
  const budgetWrite = method === "PUT" && path === "/budget";
  const unknownBudget = "無法確認請求額度是否已更新，請重新讀取設定與用量。";
  const headers: Record<string, string> = {};
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    if (csrf && path !== "/login") headers["X-CSRF-Token"] = csrf;
  }
  let response: Response;
  let result: T;
  try {
    response = await fetch("/api/v1" + path, {
      method,
      credentials: "same-origin",
      signal,
      cache: "no-store",
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (response.ok) result = await response.json();
  } catch (error) {
    if (generation !== sessionGeneration) throw new StaleSessionError();
    if (budgetWrite) throw new ApiError(0, unknownBudget);
    throw error;
  }
  if (generation !== sessionGeneration) throw new StaleSessionError();
  if (!response.ok) {
    let code: string | undefined;
    const catalogConflict = response.status === 409 && path.includes("/fare-catalog?");
    const retentionUnavailable = response.status === 503 &&
      ["/catalog-retention", "/catalog-retention/preview", "/catalog-retention/prune"].includes(path);
    if (catalogConflict || (response.status === 409 && path === "/stop/release") || retentionUnavailable || (response.status === 503 && path.endsWith("/notification-simulation"))) {
      code = await structuredErrorCode(response);
      if (generation !== sessionGeneration) throw new StaleSessionError();
    }
    // Logout owns session expiry while it refreshes a stale CSRF token.
    // A failed write still rejects, but cannot cancel that retry.
    if (
      (response.status === 401 || response.status === 403) &&
      path !== "/login" && path !== "/session" && path !== "/logout" &&
      generation !== logoutGeneration &&
      (!headers["X-CSRF-Token"] || headers["X-CSRF-Token"] === csrf)
    ) {
      csrf = "";
      sessionGeneration++;
      window.dispatchEvent(new Event("session-expired"));
    }
    // Only display local messages, even when a proxy returns unexpected content.
    if (path === "/stop/release" && [409,503].includes(response.status)) {
      const message = response.status === 503 ? "無法確認解除結果，請檢查備份及操作紀錄。"
        : code === "stop_busy" ? "查價程序仍忙碌，請稍後重新核對停查狀態再試。"
        : "請確認等待期已滿，並重新核對停查狀態與操作紀錄。";
      throw new ApiError(response.status, message, code);
    }
    const fallback: Record<number, string> = {
      401: "請確認管理密碼",
      403: "請重新登入",
      404: path.endsWith("/recover")
        ? "找不到這筆投遞或所屬任務已刪除，無法補送。"
        : "找不到這筆資料",
      409: path.endsWith("/recover")
        ? "無法補送，請確認通知尚未過期、尚未補送且原收件設定仍啟用並未變更。"
        : path.split("?")[0].endsWith("/runs")
          ? "無法執行：任務已更新、仍在執行，或出發日皆已過期，請重新整理。"
          : "任務已更新或仍在執行，請重新整理",
      422: "請檢查欄位、格式及日期範圍",
      429: path.endsWith("/test")
        ? "測試通知每分鐘限一次，請稍後再試"
        : "操作太頻繁，請稍後再試",
      503: path.split("?")[0].endsWith("/calendar-status")
        ? "日曆忙碌或無法讀取，請核對匯入檔後再試。"
        : "暫時無法完成操作，請稍後再試",
    };
    throw new ApiError(
      response.status,
      budgetWrite && response.status >= 500 ? unknownBudget : fallback[response.status] ?? "暫時無法完成操作，請稍後再試",
      code,
    );
  }
  return result!;
}
async function authenticate(password?: string) {
  authAttempts++;
  pendingAuthentications++;
  try {
    const session = await (password === undefined
      ? request<Session>("/session")
      : request<Session>("/login", "POST", { password }));
    csrf = session.csrf;
    sessionGeneration++;
    return session;
  } finally {
    pendingAuthentications--;
  }
}
async function logout(generation: number) {
  const clearSession = () => {
    if (generation !== sessionGeneration) return false;
    csrf = "";
    sessionGeneration++;
    return true;
  };
  try {
    await request("/logout", "POST");
    return clearSession();
  } catch (error) {
    if (generation !== sessionGeneration) return false;
    if (error instanceof ApiError && error.status === 401) {
      return clearSession();
    }
    if (!(error instanceof ApiError) || error.status !== 403) throw error;
  }

  // Another tab may have replaced the shared cookie. Refresh its CSRF token,
  // then retry logout once while this tab still owns the same generation.
  let session: Session;
  try {
    session = await request<Session>("/session");
  } catch (error) {
    if (generation !== sessionGeneration) return false;
    if (error instanceof ApiError && error.status === 401) return clearSession();
    throw new ApiError(403, "登出未完成，請稍後再試");
  }
  if (generation !== sessionGeneration) return false;
  csrf = session.csrf;
  try {
    await request("/logout", "POST");
  } catch (error) {
    if (generation !== sessionGeneration) return false;
    if (error instanceof ApiError && error.status === 401) return clearSession();
    throw new ApiError(403, "登出未完成，請稍後再試");
  }
  return clearSession();
}
const key = encodeURIComponent;
export const api = {
  session: () => authenticate(),
  login: (password: string) => authenticate(password),
  logout: async () => {
    const generation = sessionGeneration;
    if (logoutGeneration === generation) return false;
    authAttempts++;
    logoutGeneration = generation;
    try {
      return await logout(generation);
    } finally {
      if (logoutGeneration === generation) logoutGeneration = undefined;
    }
  },
  health: (taskId?: string) => request<Health>(query("/health", taskId ? {task_id:taskId} : {})),
  tasks: (offset = 0) => request<TaskListItem[]>(query("/tasks", { offset })),
  task: (id: string) => request<Task>("/tasks/" + key(id)),
  simulateNotifications: (source: Pick<Task, "id" | "version">, spec: TaskSpec, start: string, end: string) =>
    request<Simulation>("/tasks/" + key(source.id) + "/notification-simulation", "POST", {version: source.version, spec, start, end}),
  previewPromotion: (spec: TaskSpec, task?: Task) => request<PromotionPreview>("/promotion-preview", "POST", {spec, task_id: task?.id, version: task?.version}),
  createTask: (spec: TaskInput<Models["CreateTaskSpec"]>) => request<Task>("/tasks", "POST", spec),
  updateTask: (id: string, spec: TaskInput<Models["TaskSpec"]>, version: number, expected_next_run_at?: string | null) =>
    request<Task>("/tasks/" + key(id), "PUT", { spec, version, expected_next_run_at }),
  deleteTask: (id: string, version: number) =>
    request<{ ok: boolean }>(query("/tasks/" + key(id), { version }), "DELETE"),
  enqueue: (id: string, version?: number) => request<Run>(query("/tasks/" + key(id) + "/runs", { version }), "POST"),
  runs: (task_id?: string, offset = 0) =>
    request<Run[]>(query("/runs", { task_id, offset })),
  cancel: (id: string) => request<Run>("/runs/" + key(id) + "/cancel", "POST"),
  reliability: (id: string, params: Params) =>
    request<Reliability>(query("/tasks/" + key(id) + "/reliability", params)),
  calendarStatus: (id: string, version: number) =>
    request<CalendarStatus>(query("/tasks/" + key(id) + "/calendar-status", { version })),
  retention: () => request<Models["CatalogRetention"]>("/catalog-retention"),
  updateRetention: (body: Models["CatalogPolicyUpdate"]) => request<Models["CatalogPolicy"]>("/catalog-retention", "PUT", body),
  previewRetention: () => request<Models["CatalogPreview"]>("/catalog-retention/preview", "POST"),
  pruneCatalogs: (body: Models["CatalogPrune"]) => request<Models["CatalogPruned"]>("/catalog-retention/prune", "POST", body),

  stop: () => request<StopStatus>("/stop"),
  async releaseStop(revision: string) {
    const generation = sessionGeneration;
    const attemptsAtStart = authAttempts;
    // Each request already waits for the worker. Only a definite busy response is safe to repeat.
    for (let attempt = 1; ; attempt++) {
      if (generation !== sessionGeneration || logoutGeneration === generation || pendingAuthentications > 0 || attemptsAtStart !== authAttempts) {
        throw new StaleSessionError();
      }
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 12_000);
      try {
        const result = await request<Models["OK"] | null>("/stop/release", "POST", {revision, permission_confirmed:true}, controller.signal);
        if (result?.ok !== true) throw new ApiError(0, "無法確認解除結果，請重新整理並核對停查狀態與操作紀錄。");
        return result;
      } catch (error) {
        if (error instanceof StaleSessionError) throw error;
        if (!(error instanceof ApiError) || controller.signal.aborted) {
          throw new ApiError(0, "無法確認解除結果，請重新整理並核對停查狀態與操作紀錄。");
        }
        if (attempt >= 3 || error.status !== 409 || error.code !== "stop_busy") throw error;
      } finally {
        clearTimeout(timeout);
      }
    }
  },
  budget: () => request<Models["BudgetPolicy"]>("/budget"),
  updateBudget: (body: Models["BudgetUpdate"]) => request<Models["BudgetPolicy"]>("/budget", "PUT", body),
  fareScopes: (id: string, version: number) =>
    request<FareScopes>(query("/tasks/" + key(id) + "/fare-scopes", { version })),
  calendar: (id: string, start: string, end: string, version?: number, scope?: FareScope) =>
    request<CalendarRow[]>(
      query("/tasks/" + key(id) + "/calendar", { start, end, version, scope }),
    ),
  catalog: (
    id: string,
    run_id: string,
    departure_date: string,
    version: number,
    offset: number,
    signal: AbortSignal,
    options?: { limit?: number; snapshot?: string; scope?: FareScope },
  ) =>
    request<Models["FareCatalogPage"]>(
      query("/tasks/" + key(id) + "/fare-catalog", {
        run_id,
        departure_date,
        version,
        offset,
        limit: options?.limit ?? 20,
        snapshot: options?.snapshot,
        scope: options?.scope,
      }),
      "GET",
      undefined,
      signal,
    ),
  expansion: (id: string, params: Models["ExpansionRequest"], signal: AbortSignal) =>
    request<Models["Job"] | null>(query("/tasks/" + key(id) + "/fare-expansion", params), "GET", undefined, signal),
  requestExpansion: (id: string, params: Models["ExpansionRequest"]) =>
    request<Models["Job"]>("/tasks/" + key(id) + "/fare-expansion", "POST", params),
  enrichment: (id: string, run_id: string, departure_date: string, version: number, signal?: AbortSignal) =>
    request<Models["EnrichmentJob"] | null>(query("/tasks/" + key(id) + "/enrichment", { run_id, departure_date, version }), "GET", undefined, signal),
  requestEnrichment: (id: string, run_id: string, departure_date: string, version: number) =>
    request<Models["EnrichmentJob"]>(query("/tasks/" + key(id) + "/enrichment", { run_id, departure_date, version }), "POST"),
  offers: (id: string, run_id: string, departure_date: string, version: number, scope?: FareScope) =>
    request<OfferComparison>(query("/tasks/" + key(id) + "/offers", { run_id, departure_date, version, scope })),
  prices: (
    id: string,
    start?: string,
    end?: string,
    source?: string,
    offset = 0,
    version?: number,
    observed_since?: string,
    scope?: FareScope,
  ) =>
    request<Price[]>(
      query("/tasks/" + key(id) + "/prices", { start, end, source, offset, version, observed_since, scope }),
    ),
  priceTrend: (id: string, departure_date: string, source: string, version: number, scope?: FareScope) =>
    request<Price[]>(query("/tasks/" + key(id) + "/price-trend", { departure_date, source, version, scope })),
  events: (task_id?: string, offset = 0) =>
    request<AlertEvent[]>(query("/events", { task_id, offset })),
  recoverDelivery: (id: string) =>
    request<Delivery>("/deliveries/" + key(id) + "/recover", "POST", { confirm: true }),
  channels: () => request<Channel[]>("/channels"),
  updateChannel: (
    channel: ChannelName,
    enabled: boolean,
    values?: Record<string, string>,
  ) =>
    request<{ ok: boolean }>("/channels/" + channel, "PUT", {
      enabled,
      values,
    }),
  testChannel: (channel: ChannelName) =>
    request<{ ok: boolean }>("/channels/" + channel + "/test", "POST"),
};
