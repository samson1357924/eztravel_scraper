import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { describe, expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { EventRow } from "./Notifications"
import type { AlertEvent } from "./api"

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

it("only offers recovery for exhausted deliveries without a previous recovery", () => {
  function render(status: "failed" | "sent", recovered = false) {
    const event = {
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
  expect(html.match(/補送一次/g)).toHaveLength(1)
  expect(render("failed", true)).not.toContain("補送一次")
  expect(render("sent")).not.toContain("所有管道均投遞失敗")
})
