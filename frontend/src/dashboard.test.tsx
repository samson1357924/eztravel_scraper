import { QueryClient, QueryClientProvider, type UseMutationOptions } from "@tanstack/react-query"
import { expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { CalendarCheck, ImportSummary, PreviousRun } from "./Dashboard"
import { Trend } from "./History"
import { ApiError, type Price, type Run, type Task } from "./api"

const captured: UseMutationOptions<unknown, Error, void>[] = []
vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual<typeof import("@tanstack/react-query")>("@tanstack/react-query")
  return {
    ...actual,
    useMutation: (options: UseMutationOptions<unknown, Error, void>) => {
      captured.push(options)
      return actual.useMutation(options)
    },
  }
})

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
    windows:[
      {first_month:"2028-02-01", observed_at:"2028-02-22T00:00:00Z", valid_until:"2028-02-29T00:00:00Z"},
      {first_month:"2028-04-01", observed_at:"2028-02-28T00:00:00Z", valid_until:"2028-03-06T00:00:00Z"},
    ],
    missing_dates:["2028-02-29","2028-03-01"], http_requests:0, source_requests:null,
  }}/>)
  expect(html).toContain("有價或售罄 1 / 3 天 · 過期 1 天")
  expect(html).toContain("2028-02-29、2028-03-01")
  expect(html).toContain("有效至")
  expect(html).toContain('<p class="warning">2028-02 起雙月')
  expect(html).toContain("（已過期）")
  expect(html).toContain("<p>2028-04 起雙月")
  expect(html).toContain("原始資料取得成本未知")
  expect(html).toContain("略過 2 份")
})

it("shows expired task guidance when total_days is zero", () => {
  const html = renderToStaticMarkup(<ImportSummary data={{
    source:"EzTravel", checked_at:"2028-03-10T00:00:00Z", last_success_at:null,
    total_days:0, fresh_days:0, stale_days:0, skipped_files:0,
    windows:[], missing_dates:[], http_requests:0, source_requests:null,
  }}/>)
  expect(html).toContain("出發日期已過，請編輯任務。")
  expect(html).not.toContain("有價或售罄")
})

it("invalidates only the current task query when calendar-status returns 409", () => {
  const client = new QueryClient()
  const invalidate = vi.spyOn(client, "invalidateQueries")
  const task = { id: "task-1", version: 3 } as Task
  captured.length = 0
  renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <CalendarCheck task={task}/>
    </QueryClientProvider>,
  )
  const onError = captured[0]?.onError
  expect(onError).toBeTypeOf("function")
  onError!(new ApiError(503, "busy"), undefined, undefined, undefined as never)
  expect(invalidate).not.toHaveBeenCalled()
  onError!(new ApiError(409, "stale"), undefined, undefined, undefined as never)
  expect(invalidate).toHaveBeenCalledExactlyOnceWith({ queryKey: ["tasks", "task-1"], exact: true })
})

it("plots only eligible prices by default and positions adjacent 64-bit values exactly", () => {
  const rows = ["9223372036854775807","9223372036854775806",100].map((price_minor,i) => ({
    id:String(i), source:"Ct", observed_at:`2028-01-0${3-i}T00:00:00Z`, price_minor,
    complete:true, comparison_eligible:i !== 2, run_status:i === 2 ? "cancelled" : "partial",
  } as Price))
  const html = renderToStaticMarkup(<Trend rows={rows} sources={["Ct"]}/>)
  expect(html.match(/<circle/g)).toHaveLength(2)
  expect(html).toContain('cy="8"')
  expect(html).toContain('cy="102"')
  expect(html).not.toContain("NaN")
  const candidates = renderToStaticMarkup(<Trend rows={rows} sources={["Ct"]} candidates/>)
  expect(candidates.match(/<circle/g)).toHaveLength(3)
  expect(candidates).toContain("不可比較")
})
