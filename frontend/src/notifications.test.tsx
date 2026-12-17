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
