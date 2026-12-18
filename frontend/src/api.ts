import type { components } from "./schema";

type Models = components["schemas"];
type Session = Models["Session"];
export type TaskSpec = Models["TaskSnapshot"];
export type Task = Models["Task"];
export type TaskListItem = Models["TaskListItem"];
export type Run = Models["Run"];
export type Price = Models["Price"];
export type CalendarStatus = Models["CalendarStatus"];
export type CalendarRow = Models["CalendarRow"];
export type Channel = Models["Channel"];
export type ChannelName = Channel["channel"];
export type Delivery = Models["Delivery"];
export type AlertEvent = Models["Event"];
export type Health = Models["Health"];

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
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
async function request<T>(
  path: string,
  method = "GET",
  body?: unknown,
): Promise<T> {
  const generation = sessionGeneration;
  const headers: Record<string, string> = {};
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    if (csrf && path !== "/login") headers["X-CSRF-Token"] = csrf;
  }
  const response = await fetch("/api/v1" + path, {
    method,
    credentials: "same-origin",
    cache: "no-store",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    if ((response.status === 401 || response.status === 403) && path !== "/login" && path !== "/session" && generation === sessionGeneration) {
      csrf = "";
      sessionGeneration++;
      window.dispatchEvent(new Event("session-expired"));
    }
    // Only display local messages, even when a proxy returns unexpected content.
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
      fallback[response.status] ?? "暫時無法完成操作，請稍後再試",
    );
  }
  return response.json();
}
async function authenticate(password?: string) {
  const session = await (password === undefined
    ? request<Session>("/session")
    : request<Session>("/login", "POST", { password }));
  csrf = session.csrf;
  sessionGeneration++;
  return session;
}
const key = encodeURIComponent;
export const api = {
  session: () => authenticate(),
  login: (password: string) => authenticate(password),
  logout: async () => {
    const generation = sessionGeneration;
    await request("/logout", "POST");
    if (generation === sessionGeneration) {
      csrf = "";
      sessionGeneration++;
      return true;
    }
    return false;
  },
  health: () => request<Health>("/health"),
  tasks: (offset = 0) => request<TaskListItem[]>(query("/tasks", { offset })),
  task: (id: string) => request<Task>("/tasks/" + key(id)),
  createTask: (spec: TaskSpec) => request<Task>("/tasks", "POST", spec),
  updateTask: (id: string, spec: TaskSpec, version: number, expected_next_run_at?: string | null) =>
    request<Task>("/tasks/" + key(id), "PUT", { spec, version, expected_next_run_at }),
  deleteTask: (id: string, version: number) =>
    request<{ ok: boolean }>(query("/tasks/" + key(id), { version }), "DELETE"),
  enqueue: (id: string, version?: number) => request<Run>(query("/tasks/" + key(id) + "/runs", { version }), "POST"),
  runs: (task_id?: string, offset = 0) =>
    request<Run[]>(query("/runs", { task_id, offset })),
  cancel: (id: string) => request<Run>("/runs/" + key(id) + "/cancel", "POST"),
  calendarStatus: (id: string, version: number) =>
    request<CalendarStatus>(query("/tasks/" + key(id) + "/calendar-status", { version })),
  calendar: (id: string, start: string, end: string, version?: number) =>
    request<CalendarRow[]>(
      query("/tasks/" + key(id) + "/calendar", { start, end, version }),
    ),
  prices: (
    id: string,
    start?: string,
    end?: string,
    source?: string,
    offset = 0,
    version?: number,
    observed_since?: string,
  ) =>
    request<Price[]>(
      query("/tasks/" + key(id) + "/prices", { start, end, source, offset, version, observed_since }),
    ),
  priceTrend: (id: string, departure_date: string, source: string, version: number) =>
    request<Price[]>(query("/tasks/" + key(id) + "/price-trend", { departure_date, source, version })),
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
