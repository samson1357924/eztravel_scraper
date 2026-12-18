import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { ImportSummary, PreviousRun } from "./Dashboard"
import type { Run } from "./api"

it("identifies an active old snapshot without attributing it to the current version", () => {
  const run = { task_version:1, status:"running", snapshot:{origin:"TPE",destination:"KIX",mode:"detail",sources:["Ct"]} } as unknown as Run
  const old = renderToStaticMarkup(<PreviousRun run={run} version={2}/>)
  expect(old).toContain("舊版本 1")
  expect(old).toContain("TPE → KIX")
  expect(old).toContain("請等待或取消")
  expect(renderToStaticMarkup(<PreviousRun run={run} version={1}/>)).toBe("")
})

it("shows coverage, export freshness and source costs separately from worker success", () => {
  const html = renderToStaticMarkup(<ImportSummary data={{
    source:"EzTravel", checked_at:"2028-02-29T02:00:00Z", last_success_at:null,
    total_days:3, fresh_days:1, stale_days:1, skipped_files:2,
    windows:[{first_month:"2028-02-01", observed_at:"2028-02-22T00:00:00Z", valid_until:"2028-02-29T00:00:00Z"}],
    missing_dates:["2028-02-29","2028-03-01"], http_requests:0, source_requests:null,
  }}/>)
  expect(html).toContain("有價或售罄 1 / 3 天 · 過期 1 天")
  expect(html).toContain("2028-02-29、2028-03-01")
  expect(html).toContain("有效至")
  expect(html).toContain("原始資料取得成本未知")
  expect(html).toContain("略過 2 份")
})
