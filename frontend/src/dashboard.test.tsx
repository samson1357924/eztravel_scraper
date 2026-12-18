import { QueryClient, QueryClientProvider, type UseMutationOptions } from "@tanstack/react-query"
import { expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { CalendarCheck, ImportSummary, PreviousRun } from "./Dashboard"
import History, { Trend } from "./History"
import { ApiError, type Price, type Run, type Task } from "./api"
import { stamp } from "./format"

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

function makePrice(overrides: Partial<Price>): Price {
  return {
    id: "p1",
    task_id: "t1",
    run_id: "r1",
    origin: "TPE",
    destination: "KIX",
    source: "Ct",
    mode: "detail",
    departure_date: "2028-02-01",
    observed_at: "2028-01-01T00:00:00Z",
    currency: "TWD",
    verified: true,
    status: "price",
    price_minor: 100000,
    complete: true,
    run_status: "succeeded",
    comparison_eligible: true,
    ...overrides,
  }
}

it("preserves Trend path across repeated same-timestamp and ineligible rows while breaking on sold_out", () => {
  const t3 = "2028-01-03T00:00:00Z"
  const t2 = "2028-01-02T00:00:00Z"
  const t1 = "2028-01-01T00:00:00Z"
  const baseRows = [
    makePrice({ id: "newest", observed_at: t3, price_minor: 300000 }),
    makePrice({ id: "dup-a", observed_at: t2, price_minor: 250000, comparison_eligible: false }),
    makePrice({ id: "elig-2", observed_at: t2, price_minor: 200000, comparison_eligible: true }),
    makePrice({ id: "cancelled", observed_at: "2028-01-01T12:00:00Z", price_minor: 150000, comparison_eligible: false, run_status: "cancelled" }),
    makePrice({ id: "oldest", observed_at: t1, price_minor: 100000 }),
  ]
  const reversedSameTs = [
    baseRows[0],
    baseRows[2],
    baseRows[1],
    baseRows[3],
    baseRows[4],
  ]
  for (const variant of [baseRows, reversedSameTs]) {
    const html = renderToStaticMarkup(<Trend rows={variant} sources={["Ct"]}/>)
    expect(html.match(/<path/g)).toHaveLength(2)
    expect(html.match(/<circle/g)).toHaveLength(3)

    const withCandidates = renderToStaticMarkup(<Trend rows={variant} sources={["Ct"]} candidates/>)
    expect(withCandidates.match(/<path/g)).toHaveLength(2)
    expect(withCandidates.match(/<circle/g)).toHaveLength(5)
    // Eligible circles render after ineligible ones so tooltips are not obscured.
    expect(withCandidates.indexOf('opacity="0.5"')).toBeLessThan(withCandidates.indexOf('opacity="1"'))
    expect(withCandidates).toContain(`${stamp(t2, true)} (${t2})`)
  }

  const withSoldOut = [
    makePrice({ id: "n", observed_at: t3, price_minor: 300000 }),
    makePrice({ id: "s", observed_at: t2, status: "sold_out", price_minor: null, comparison_eligible: false, run_status: "empty" }),
    makePrice({ id: "o", observed_at: t1, price_minor: 100000 }),
  ]
  const broken = renderToStaticMarkup(<Trend rows={withSoldOut} sources={["Ct"]} candidates/>)
  expect(broken.match(/<path/g)).toBeNull()
  expect(broken.match(/<circle/g)).toHaveLength(2)
})

it("handles Trend aggregate 1-point-per-source, duration=0 centering, negative duration, and source filtering", () => {
  const singleTs = [
    makePrice({ id: "ez", source: "EzTravel", observed_at: "2028-01-01T00:00:00Z", price_minor: 200000 }),
    makePrice({ id: "ct", source: "Ct", observed_at: "2028-01-01T00:00:00Z", price_minor: 100000 }),
  ]
  const agg = renderToStaticMarkup(<Trend rows={singleTs} sources={["Ct", "EzTravel"]} aggregate/>)
  expect(agg.match(/<circle/g)).toHaveLength(2)
  expect(agg).toContain('cx="300" cy="8"')
  expect(agg).toContain('cx="300" cy="102"')
  expect(agg).not.toContain("NaN")

  const filtered = renderToStaticMarkup(<Trend rows={[
    makePrice({ id: "ignored", source: "EzTravel", observed_at: "2028-01-05T00:00:00Z", price_minor: 900000 }),
    ...singleTs.slice(1),
  ]} sources={["Ct"]} aggregate/>)
  expect(filtered.match(/<circle/g)).toHaveLength(1)
  expect(filtered).toContain('cx="300" cy="55"')
  expect(filtered).not.toContain("9,000")

  const sameTsCandidate = [
    makePrice({ id: "orig", observed_at: "2028-01-01T00:00:00Z", price_minor: 100000, comparison_eligible: true }),
    makePrice({ id: "cand", observed_at: "2028-01-01T00:00:00Z", price_minor: 200000, comparison_eligible: false }),
  ]
  const centered = renderToStaticMarkup(<Trend rows={sameTsCandidate} sources={["Ct"]} candidates/>)
  expect(centered.match(/<circle/g)).toHaveLength(2)
  expect(centered).toContain('cx="300" cy="8"')
  expect(centered).toContain('cx="300" cy="102"')

  // Single point in !aggregate returns null; in aggregate renders centered.
  expect(renderToStaticMarkup(<Trend rows={[singleTs[1]]} sources={["Ct"]}/>)).toBe("")
  expect(renderToStaticMarkup(<Trend rows={[singleTs[1]]} sources={["Ct"]} aggregate/>)).toContain('cx="300" cy="55"')

  // Negative duration (misordered rows) returns null rather than plotting inverted coordinates.
  const inverted = [
    makePrice({ id: "older", observed_at: "2028-01-01T00:00:00Z", price_minor: 100000 }),
    makePrice({ id: "newer", observed_at: "2028-01-02T00:00:00Z", price_minor: 200000 }),
  ]
  expect(renderToStaticMarkup(<Trend rows={inverted} sources={["Ct"]}/>)).toBe("")
})

it("renders History missing cells, non-warning valid sold_out, observed_since banner, and trend empty state", () => {
  const client = new QueryClient()
  const task = {
    id: "task-h",
    version: 1,
    spec: {
      origin: "TPE",
      destination: "KIX",
      mode: "detail",
      sources: ["Ct"],
      timezone: "Asia/Taipei",
      interval_minutes: 60,
    },
  } as Task
  const day = "2028-02-01"
  const revision = "1,,"
  try {
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, undefined], [
      makePrice({ id: "m1", status: "missing", price_minor: null, complete: false, comparison_eligible: false, run_status: "failed" }),
      makePrice({ id: "s1", status: "sold_out", price_minor: null, complete: true, comparison_eligible: false, run_status: "empty" }),
    ])
    const tableHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[]} source="" revision={revision}/>
      </QueryClientProvider>,
    )
    expect(tableHtml).toContain("<td>—</td>")
    expect(tableHtml).toContain('<td class="">完整<small class="block">不可比較</small></td>')
    expect(tableHtml).toContain('<td class="warning">不完整<small class="block">不可比較</small></td>')
    expect(tableHtml).toContain("圖表包含不可比較票價")

    const since = "2028-01-15T00:00:00Z"
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, since], [])
    const sinceHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[]} source="" revision={revision} defaultRange="7" defaultSince={since}/>
      </QueryClientProvider>,
    )
    expect(sinceHtml).toContain(`自 ${stamp(since, true)} 起。`)
    expect(sinceHtml).toContain("此範圍尚無票價紀錄")

    client.setQueryData(["prices", task.id, day, "", 0, revision, true, undefined], [])
    const trendEmptyHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[]} source="" revision={revision} defaultRange="trend"/>
      </QueryClientProvider>,
    )
    expect(trendEmptyHtml).toContain("尚無可比較票價")
    expect(trendEmptyHtml).not.toContain("圖表包含不可比較票價")
  } finally {
    client.clear()
  }
})
