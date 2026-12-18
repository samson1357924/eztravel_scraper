import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { EventRow, eventPollInterval } from "./Notifications"
import { ApiError, type AlertEvent } from "./api"

describe("notification history", () => {
  it("renders the historical event's own mode, verification and summary", () => {
    const event = { task_id:"task", created_at:"2028-01-01T00:00:00Z", deliveries:[], payload: {
      origin:"TPE", destination:"KIX", departure_date:"2028-02-01", source:"Ct", mode:"calendar",
      verified:false, observed_at:"2027-12-31T00:00:00Z", task_version:2, summary_date:"2027-12-31",
      summary_count:3, price_minor:100000, reasons:["summary"],
    }} as unknown as AlertEvent
    const html = renderToStaticMarkup(<MemoryRouter><EventRow event={event}/></MemoryRouter>)
    expect(html).toContain("日曆參考價")
    expect(html).toContain("未驗證")
    expect(html).toContain("任務版本 2")
    expect(html).toContain("摘要 2027-12-31（3 筆）")
  })
})

it("keeps polling while empty and speeds up when a new pending notification arrives", () => {
  expect(eventPollInterval(undefined)).toBe(15000)
  expect(eventPollInterval([])).toBe(15000)
  const event = { deliveries: [{ status: "pending" }] } as unknown as AlertEvent
  expect(eventPollInterval([event])).toBe(3000)
  const retry = { deliveries: [{ status: "retry" }] } as unknown as AlertEvent
  const terminal = { deliveries: [{ status: "sent" }, { status: "failed" }] } as unknown as AlertEvent
  expect(eventPollInterval([retry])).toBe(3000)
  expect(eventPollInterval([terminal])).toBe(15000)
})

it("only offers recovery for exhausted deliveries without a previous recovery", () => {
  function render(status: "failed" | "sent", recovered = false) {
    const event = {
      created_at: "2028-01-01T00:00:00Z",
      payload: { reasons: [] },
      deliveries: [
        { id: "a", channel: "email", status: "failed", failure_reason: "expired" },
        { id: "b", channel: "telegram", status: "failed", failure_reason: "exhausted",
          recovered_at: recovered ? "2028-01-02T00:00:00Z" : null },
        { id: "c", channel: "line", status, failure_reason: status === "failed" ? "recipient_changed" : null,
          recovered_at: "2028-01-01T00:00:00Z" },
      ],
    } as unknown as AlertEvent
    return renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}>
      <MemoryRouter><EventRow event={event}/></MemoryRouter>
    </QueryClientProvider>)
  }
  const html = render("failed")
  expect(html).toContain("所有管道均投遞失敗")
  expect(html).toContain("通知已過期")
  expect(html).toContain("收件設定已變更")
  expect(html).toContain("已申請補送")
  expect(html).toContain('type="button"')
  expect(html).toContain('aria-label="補送一次 Telegram"')
  expect(html.match(/補送一次/g)).toHaveLength(2)
  expect(render("failed", true)).not.toContain("補送一次")
  expect(render("sent")).not.toContain("所有管道均投遞失敗")
})

it("handles null failure_reason, retry with recovered_at, and retained recovery errors", () => {
  const event = {
    task_id: "task",
    created_at: "2028-01-01T00:00:00Z",
    payload: {
      origin: "TPE", destination: "KIX", departure_date: "2028-02-01", source: "Ct", mode: "detail",
      verified: true, observed_at: "2027-12-31T00:00:00Z", task_version: 1, price_minor: 100000, reasons: ["target"],
    },
    deliveries: [
      { id: "broken-id", channel: null, status: "failed", failure_reason: null },
      { id: "legacy", channel: "email", status: "failed", failure_reason: null, recovered_at: null },
      { id: "retrying", channel: "line", status: "retry", failure_reason: null,
        recovered_at: "2028-01-01T00:00:00Z", next_attempt_at: "2028-01-01T00:01:00Z" },
    ],
  } as unknown as AlertEvent
  const html = renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter><EventRow
      event={event}
      recoveryErrors={{ retrying: new ApiError(409, "無法補送，請確認通知尚未過期、尚未補送且原收件設定仍啟用並未變更。") }}
    /></MemoryRouter>
  </QueryClientProvider>)
  expect(html).not.toContain("補送一次")
  expect(html).toContain("投遞資料無效")
  expect(html).toContain("broken-id")
  expect(html).not.toContain("已用完重試次數")
  expect(html).toContain("等待重試")
  expect(html).toContain("已申請補送")
  expect(html).toContain("下次重試")
  expect(html).toContain("無法補送，請確認通知尚未過期")
})


it("shows invalid event delivery summaries without a recovery action", () => {
  for (const [payload, created_at] of [[null, "2028-01-01T00:00:00Z"], [{ reasons: [] }, null]]) {
    const event = { payload, created_at, deliveries: [
      { id: "delivery-123", channel: "telegram", status: "failed", failure_reason: "exhausted", recovered_at: null },
    ] } as unknown as AlertEvent
    const html = renderToStaticMarkup(<MemoryRouter><EventRow event={event}/></MemoryRouter>)
    expect(html).toContain("通知紀錄資料無效")
    expect(html).toContain("delivery-123")
    expect(html).toContain("Telegram")
    expect(html).toContain("失敗")
    expect(html).not.toContain("補送一次")
  }
})
