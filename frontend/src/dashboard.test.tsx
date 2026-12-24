import type { ComponentProps, ReactNode } from "react"
import { QueryClient, QueryClientProvider, type UseMutationOptions } from "@tanstack/react-query"
import { expect, it, vi } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { MemoryRouter } from "react-router-dom"
import { CalendarCheck, copyTaskSpec, ImportSummary, liveEditorTask, PreviousRun } from "./Dashboard"
import History, { Diagnostic, OfferCards, Trend } from "./History"
import { Conditions, FareSummary } from "./FareExpansion"
import TaskEditor, { inactiveDetailScopes, TaskAction } from "./TaskEditor"
import { ApiError, type CalendarRow, type Health, type Price, type Run, type Task } from "./api"
import { stamp, rules } from "./format"

vi.mock("@radix-ui/react-dialog", () => ({
  Root: ({ children }: { children: ReactNode }) => <>{children}</>,
  Portal: ({ children }: { children: ReactNode }) => <>{children}</>,
  Overlay: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Content: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  Title: ({ children }: { children: ReactNode }) => <h2>{children}</h2>,
  Close: ({ children, ...props }: { children: ReactNode }) => <button {...props}>{children}</button>,
}))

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
    offer_comparison_available: true,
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
    expect(tableHtml).toContain('<td class="warning">缺漏<small class="block">不可比較</small></td>')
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

const editorTask: Task = {
  custom_source_lock: false,
  id: "task-live",
  version: 3,
  next_run_at: null,
  created_at: "2028-01-01T00:00:00Z",
  updated_at: "2028-01-01T00:00:00Z",
  deleted: false,
  flight_filter_lock: null,
  spec: {
    schedule_jitter_enabled: false, schedule_jitter_ratio: 0.025, schedule_jitter_max_seconds: 120,
    request_jitter_enabled: false, request_delay_min_seconds: 1, request_delay_max_seconds: 1.5,
    direct_only: false,
    retain_connecting: false,
    connecting_only: false,
    best_fare: false,
    enrich_conditions: true,
    notify_baggage: false,
    telegram_offer_count: 3,
    retry_timeouts: true,
    observe: false,
    observe_until: null,
    pair_with: null,
    name: "關西",
    origin: "TPE",
    destination: "KIX",
    enabled: true,
    mode: "detail",
    start_date: null,
    end_date: null,
    rolling_days: 7,
    timezone: "Asia/Taipei",
    interval_minutes: 60,
    sources: ["Ct"],
    target_price_minor: null,
    history_low: false,
    range_lowest: false,
    daily_summary: false,
    min_drop_minor: null,
    relative_drop_pct: null,
    rearm_pct: null,
    cooldown_minutes: 0,
    alert_ttl_minutes: 1440,
    notify_first: false,
  },
}

it("syncs live next_run_at into TaskEditor at same version and omits disclaimer on unknown timezone", () => {
  const nextDue = "2099-01-01T00:00:00Z"
  const sameVersionTask = { ...editorTask, next_run_at: nextDue, flight_filter_lock: "active" as const }
  const synced = liveEditorTask(editorTask, sameVersionTask)
  expect(synced.next_run_at).toBe(nextDue)
  expect(synced.flight_filter_lock).toBe("active")
  expect(liveEditorTask(editorTask, { ...sameVersionTask, version: 4 })).toBe(editorTask)

  const syncedHtml = renderEditor({task:synced})
  expect(syncedHtml).toContain(`保留原排程 ${stamp(nextDue, true)}`)
  expect(syncedHtml).toContain("已排隊或執行中的工作仍用原設定。")

  const badTzTask = { ...synced, spec: { ...synced.spec, timezone: "Mars/Olympus" } }
  const badTzHtml = renderEditor({task:badTzTask})
  expect(badTzHtml).toContain("請確認任務時區。")
  expect(badTzHtml).not.toContain("已排隊或執行中的工作仍用原設定。")
})

it("disables TaskAction confirm button when trying to enable an expired task", () => {
  const client = new QueryClient()
  const baseTask = {
    id: "task-exp",
    version: 1,
    next_run_at: null,
    created_at: "2028-01-01T00:00:00Z",
    updated_at: "2028-01-01T00:00:00Z",
    deleted: false,
    spec: {
      name: "已過期任務",
      origin: "TPE",
      destination: "KIX",
      enabled: false,
      mode: "detail",
      start_date: "2000-01-01",
      end_date: "2000-01-02",
      rolling_days: null,
      timezone: "Asia/Taipei",
      interval_minutes: 60,
      sources: ["Ct"],
      target_price_minor: null,
      history_low: false,
      range_lowest: false,
      daily_summary: false,
      min_drop_minor: null,
      relative_drop_pct: null,
      rearm_pct: null,
      cooldown_minutes: 0,
      alert_ttl_minutes: 1440,
      notify_first: false,
    },
  } as Task
  try {
    const expiredEnableHtml = renderToStaticMarkup(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <TaskAction task={baseTask} close={vi.fn()}/>
        </QueryClientProvider>
      </MemoryRouter>,
    )
    expect(expiredEnableHtml).toMatch(/<button[^>]*disabled=""[^>]*>確認啟用<\/button>/)

    const expiredRemoveHtml = renderToStaticMarkup(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <TaskAction task={baseTask} remove close={vi.fn()}/>
        </QueryClientProvider>
      </MemoryRouter>,
    )
    expect(expiredRemoveHtml).toMatch(/<button class="danger">確認刪除<\/button>/)

    const activeRollingTask = {
      ...baseTask,
      spec: { ...baseTask.spec, start_date: null, end_date: null, rolling_days: 7 },
    } as Task
    const rollingEnableHtml = renderToStaticMarkup(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <TaskAction task={activeRollingTask} close={vi.fn()}/>
        </QueryClientProvider>
      </MemoryRouter>,
    )
    expect(rollingEnableHtml).toMatch(/<button class="primary">確認啟用<\/button>/)
  } finally {
    client.clear()
  }
})

function renderEditor(props: Omit<ComponentProps<typeof TaskEditor>, "close">, health?: Partial<Health>) {
  const client = new QueryClient()
  try {
    if (health) client.setQueryData(["health", props.task?.id], health)
    return renderToStaticMarkup(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <TaskEditor {...props} close={vi.fn()}/>
        </QueryClientProvider>
      </MemoryRouter>,
    )
  } finally {
    client.clear()
  }
}

it.each([
  ["detail", 4, false], ["detail", 5, true], ["detail", 15, true], ["detail", 60, true],
  ["calendar", 5, false], ["calendar", 59, false], ["calendar", 60, true],
] as const)("validates %s editor and copy previews at %i minutes", (mode, interval_minutes, valid) => {
  const spec = {...editorTask.spec, mode, interval_minutes}
  const minimum = mode === "detail" ? 5 : 60
  const source = {...editorTask,spec}
  for (const props of [{task:source}, {initialSpec:copyTaskSpec(spec), copySource:source}]) {
    const html = renderEditor(props)
    expect(html).toContain(`${mode === "detail" ? "明細" : "日曆"}間隔至少 ${minimum} 分鐘`)
    expect(html).toMatch(new RegExp(`間隔（分鐘）<input [^>]*min="${minimum}"[^>]*value="${interval_minutes}"`))
    expect(html.includes("排程預覽")).toBe(valid)
    expect(html.includes("每日基礎")).toBe(valid && mode === "detail")
    const formId = html.match(/<form [^>]*\bid="([^"]+)"/)?.[1]
    const save = html.match(/<button ([^>]*)>(?:建立任務|儲存變更)<\/button>/)?.[1]
    expect(formId).toBeTruthy()
    expect(save).toContain('form="' + formId + '"')
    expect(save?.includes('disabled=""')).toBe(!valid)
  }
})

it("offers simulation only with source history and preserves independent creation on stale copies", () => {
  expect(renderEditor({})).not.toContain("模擬通知")
  const copy = {copySource:editorTask, initialSpec:copyTaskSpec(editorTask.spec)}
  for (const props of [{task:editorTask}, copy]) {
    const html = renderEditor(props)
    expect(html).toMatch(/<button (?![^>]*disabled)[^>]*>模擬通知<\/button>/)
    expect(html.split("</form>")[0]).not.toContain("模擬開始時間")
  }
  const stale = renderEditor({...copy, copyStale:true})
  expect(stale).toMatch(/<button [^>]*disabled[^>]*>模擬通知<\/button>/)
  expect(stale).toMatch(/<button (?![^>]*disabled)[^>]*>建立任務<\/button>/)
})

function filterCheckboxes(html: string) {
  return [...html.matchAll(/<input ([^>]+)\/>(?:僅限直飛|跨來源最低價提醒)/g)].map(match => match[1])
}

it.each([
  [null, "尚無歷史"],
  ["active", "正在排隊或執行"],
  ["history", "已有執行紀錄或比價基準"],
  ["paired", "已配對回程"],
] as const)("reflects the server's flight filter lock %s in both controls", (lock, reason) => {
  const html = renderEditor({task:{...editorTask, flight_filter_lock:lock}})
  expect(html).toContain(reason)
  const inputs = filterCheckboxes(html)
  expect(inputs).toHaveLength(2)
  for (const input of inputs) expect(input.includes("disabled")).toBe(lock !== null)
})

it("copies a paired task into an editable draft without starting its schedule or observation", () => {
  const original = {
    ...editorTask.spec, direct_only:true, best_fare:true, history_low:true, notify_first:true,
    rolling_days:null, start_date:"2099-04-03", end_date:"2099-04-03",
    observe:true, observe_until:"2099-01-01T12:34:56Z", pair_with:"a".repeat(32),
  }
  const before = structuredClone(original)
  const draft = copyTaskSpec(original)
  expect(draft).toEqual({...original, enabled:false, observe:false, observe_until:null, pair_with:null})
  expect(draft.sources).not.toBe(original.sources)
  expect(original).toEqual(before)
  const html = renderEditor({initialSpec:draft})
  expect(html).toMatch(/<input [^>]*checked[^>]*\/>明細逾時重試/)
  expect(html).toContain("每輪最多 8 筆請求")
  expect(html).toContain("建立任務")
  expect(html).not.toContain("刪除任務")
  expect(html).toContain('value="2099-04-03"')
  expect(html).not.toContain(original.pair_with)
  expect(html).not.toContain("2099-01-01")
  const inputs = filterCheckboxes(html)
  expect(inputs).toHaveLength(2)
  for (const input of inputs) {
    expect(input).toContain("checked")
    expect(input).not.toContain("disabled")
  }
})

it("lists inactive detail scopes in calendar switch warning order", () => {
  const base = {
    best: false, sources: ["EzTravel"] as Task["spec"]["sources"],
    retry: false, enrichment: "never" as const, notifyBaggage: false, retain: false, connecting: false,
  }
  expect(inactiveDetailScopes(base)).toEqual([])
  expect(inactiveDetailScopes({ ...base, best: true })).toEqual(["跨來源最低價提醒、觀察期及配對"])
  expect(inactiveDetailScopes({ ...base, sources: ["Ct"] })).toEqual(["Ct 來源"])
  expect(inactiveDetailScopes({ ...base, sources: ["Ct", "EzTravel"] })).toEqual(["Ct 來源"])
  expect(inactiveDetailScopes({ ...base, sources: [] })).toEqual([])
  expect(inactiveDetailScopes({ ...base, retry: true })).toEqual(["明細逾時重試"])
  expect(inactiveDetailScopes({ ...base, enrichment: "notify" })).toEqual(["補查購票條件"])
  expect(inactiveDetailScopes({ ...base, enrichment: "manual" })).toEqual(["補查購票條件"])
  expect(inactiveDetailScopes({ ...base, enrichment: "always" })).toEqual(["補查購票條件"])
  expect(inactiveDetailScopes({ ...base, notifyBaggage: true })).toEqual(["查詢託運行李額度"])
  expect(inactiveDetailScopes({ ...base, retain: true })).toEqual(["同時保留轉機票價紀錄"])
  expect(inactiveDetailScopes({ ...base, connecting: true })).toEqual(["僅限轉機範圍"])
  expect(inactiveDetailScopes({ ...base, retain: true, connecting: true }))
    .toEqual(["同時保留轉機票價紀錄", "僅限轉機範圍"])
  expect(inactiveDetailScopes({ ...base, connecting: true, retry: true }))
    .toEqual(["明細逾時重試", "僅限轉機範圍"])
  expect(inactiveDetailScopes({
    best: true, sources: ["Ct", "EzTravel"], retry: true,
    enrichment: "notify", notifyBaggage: true, retain: true, connecting: true,
  })).toEqual([
    "跨來源最低價提醒、觀察期及配對",
    "Ct 來源",
    "明細逾時重試",
    "補查購票條件",
    "查詢託運行李額度",
    "同時保留轉機票價紀錄",
    "僅限轉機範圍",
  ])
})

it("locks mode and retain toggles while editing a connecting-only retained task", () => {
  const html = renderEditor({
    task: { ...editorTask, spec: { ...editorTask.spec, retain_connecting: true, connecting_only: true } },
  })
  expect(html).toMatch(/查詢模式<select [^>]*disabled/)
  expect(html).toMatch(/<input [^>]*disabled[^>]*\/>同時保留轉機票價紀錄/)
})

it("reports typed failures and never infers a timeout from duration or echoes unknown codes", () => {
  const display = (diagnostic?: Price["diagnostic"]) => renderToStaticMarkup(
    <Diagnostic row={makePrice({status:"error", complete:false, price_minor:null, diagnostic})}/>
  )
  expect(display()).toContain("原因未記錄")
  expect(display({cached:false})).not.toContain("重試")
  const retried = display({cached:true, reason:"read_timeout", retry_count:1})
  expect(retried).toContain("讀取逾時")
  expect(retried).toContain("原查詢重試 1 次")
  expect(retried).not.toContain("本輪重試")
  const success = makePrice({diagnostic:{cached:false, retry_count:1}})
  expect(renderToStaticMarkup(<Diagnostic row={success}/>)).toContain("本輪重試 1 次")
  for (const code of ["unknown", "secret", "constructor"]) {
    const html = display({cached:false, reason:code as "unknown", duration_ms:30000})
    expect(html).toContain("原因未記錄")
    expect(html).toContain("耗時 30000 ms")
    expect(html).not.toMatch(/逾時|secret|constructor|unknown/)
  }
  expect(display({cached:false, reason:"connect_timeout"})).toContain("連線逾時")
  expect(display({cached:false, reason:"network_error"})).toContain("網路錯誤")
  const cached = display({cached:true, reason:"read_timeout", cache_expires_at:"2028-01-01T00:01:13Z"})
  expect(cached).toContain("原始時間 " + stamp("2028-01-01T00:00:00Z",true))
  expect(cached).toContain('本輪讀取所用快取到期 <time dateTime="2028-01-01T00:01:13Z">')
  expect(cached).toContain(stamp("2028-01-01T00:01:13Z",true) + ":13</time>")
  expect(cached).toContain("冷卻")
  expect(cached).not.toContain("HTTP")
  const http = display({cached:false, reason:"http_error", http_status:502, duration_ms:0})
  expect(http).toContain("HTTP 錯誤")
  expect(http).toContain("HTTP 502 · 耗時 0 ms")
  expect(http).not.toContain("逾時")
})

it("shows expiry and reason for a recoverable partial cache", () => {
  const row = makePrice({status:"price", complete:false, diagnostic:{cached:true, http_status:200, reason:"invalid_response", cache_expires_at:"2028-01-01T00:02:00Z"}})
  const html = renderToStaticMarkup(<Diagnostic row={row}/>)
  expect(html).toContain("快取命中")
  expect(html).toContain("格式或驗證失敗")
  expect(html).toContain("已取得票價，資料未通過完整性驗證")
  expect(html).toContain("航程驗證細項未知")
  expect(html).toContain('本輪讀取所用快取到期 <time dateTime="2028-01-01T00:02:00Z">' + stamp("2028-01-01T00:02:00Z", true) + ":00</time>")
  expect(html).toContain("重新查詢仍受停查、冷卻與額度限制")
  expect(html).toContain("HTTP 200")
  const gap = makePrice({status:"scope_gap", complete:false, diagnostic:{cached:false, cache_expires_at:"2028-01-01T00:02:00Z"}})
  const gapHtml = renderToStaticMarkup(<Diagnostic row={gap}/>)
  expect(gapHtml).toContain('本輪讀取所用快取到期 <time dateTime="2028-01-01T00:02:00Z">')
  expect(gapHtml).toContain("重新查詢仍受停查、冷卻與額度限制")
})

it("marks incomplete detail observations without guessing a failure for missing data", () => {
  for (const status of ["sold_out", "unknown", "stale", "blank", "not_loaded", "missing", "scope_gap"] as const) {
    for (const diagnostic of [undefined, {cached:true}]) {
      const row = makePrice({status, complete:false, price_minor:null, diagnostic})
      const html = renderToStaticMarkup(<Diagnostic row={row}/>)
      expect(html.includes("原因未記錄")).toBe(status !== "missing" && status !== "scope_gap")
    }
  }
})

it("keeps HTTP response facts independent of price validity", () => {
  const diagnostic = {cached:false, http_status:200} as const
  const partial = makePrice({complete:false, diagnostic:{...diagnostic, reason:"invalid_response"}})
  const sold = makePrice({status:"sold_out", price_minor:null, diagnostic})
  expect(renderToStaticMarkup(<Diagnostic row={partial}/>)).toContain("格式或驗證失敗")
  expect(renderToStaticMarkup(<Diagnostic row={sold}/>)).toContain("HTTP 200")
  expect(renderToStaticMarkup(<Diagnostic row={sold}/>)).not.toContain("原因未記錄")
})


it("shows known expiry for cached prices and sold-out results without inventing one", () => {
  for (const status of ["price", "sold_out"] as const) {
    const row = makePrice({status, complete:true, price_minor:status === "price" ? 512300 : null,
      diagnostic:{cached:true, http_status:200, cache_expires_at:"2028-01-01T00:15:00Z"}})
    const html = renderToStaticMarkup(<Diagnostic row={row}/>)
    expect(html).toContain('本輪讀取所用快取到期 <time dateTime="2028-01-01T00:15:00Z">' + stamp("2028-01-01T00:15:00Z",true) + ":00</time>")
    expect(html).not.toContain("原因未記錄")
    expect(renderToStaticMarkup(<Diagnostic row={{...row, diagnostic:{cached:true}}}/>)).not.toContain("快取到期")
  }
})

it("defaults to dedicated searches and keeps retained alert scope in a copy", () => {
  const html = renderEditor({task:editorTask})
  expect(html).toMatch(/<input type="checkbox"\/>同時保留轉機票價紀錄/)
  expect(html).not.toContain("通知範圍<select")
  const legacy = renderEditor({task:{...editorTask,flight_filter_lock:"history"}})
  expect(legacy).toMatch(/<input [^>]*disabled[^>]*\/>同時保留轉機票價紀錄/)
  const copy = copyTaskSpec({...editorTask.spec,retain_connecting:true,connecting_only:true})
  const draft = renderEditor({initialSpec:copy})
  expect(draft).toMatch(/<option value="connecting" selected="">轉機/)
  expect(draft).toContain("不增加")
  expect(draft).toContain("只提醒轉機")
})

const customOptions = {
  mode:"and", baseline:"notified", low_drop_minor:10000, summary_time:"19:30",
  dedupe:true, observation_min_samples:8, observation_drop_pct:20,
} as const

it("summarizes custom triggers without advertising mandatory first fare alerts", () => {
  const spec = {...editorTask.spec, rules:customOptions, best_fare:true, history_low:true,
    relative_drop_pct:10, daily_summary:true, rolling_days:null, start_date:"2099-01-01", end_date:"2099-01-01"}
  const summary = rules(spec)
  expect(summary).toContain("跨來源最低價")
  expect(summary).toContain("歷史新低至少降 TWD 100 且 降幅 10%")
  expect(summary).toContain("上次通知價")
  expect(summary).toContain("每日摘要 19:30")
  expect(summary).not.toContain("首次")
  const draft = copyTaskSpec(spec)
  expect(draft.rules).toEqual(customOptions)
  const html = renderEditor({initialSpec:draft})
  expect(html).toContain('value="19:30"')
  expect(html).toMatch(/name="lowDrop"[^>]*value="100"/)
  expect(html).not.toContain("首次與歷史新低")
})

it("locks source choices for existing custom rule history but frees a copied draft", () => {
  const task: Task = {...editorTask, flight_filter_lock:"history",
    spec:{...editorTask.spec, history_low:true, rules:{...customOptions, summary_time:"00:00"}}}
  const locked = renderEditor({task})
  expect(locked).toMatch(/<input [^>]*disabled[^>]*\/>Ct/)
  const copy = renderEditor({initialSpec:copyTaskSpec(task.spec)})
  expect(copy).not.toMatch(/<input [^>]*disabled[^>]*\/>Ct/)
})

it("warns when a notified-price comparison cannot create the first immediate event", () => {
  const spec = {...editorTask.spec, rules:{...customOptions,low_drop_minor:null},
    target_price_minor:650000, min_drop_minor:10000, daily_summary:true}
  const copy = renderEditor({initialSpec:copyTaskSpec(spec)})
  expect(copy).toContain("新任務沒有上次通知價")
  expect(copy).toContain("每日摘要也無法提供基準")
  expect(copy).toContain("任一符合（OR）搭配首次有價")
  const edit = renderEditor({task:{...editorTask,spec}})
  expect(edit).toContain("若此比價序列尚無即時通知")
  expect(edit).not.toMatch(/<button [^>]*disabled[^>]*>儲存變更/)
  const or = {...spec, rules:{...spec.rules, mode:"or" as const}}
  expect(renderEditor({initialSpec:or})).not.toContain("新任務沒有上次通知價")
  expect(renderEditor({initialSpec:{...or,target_price_minor:null}})).toContain("新任務沒有上次通知價")
  expect(renderEditor({initialSpec:{...spec,min_drop_minor:null}})).not.toContain("新任務沒有上次通知價")
})

it("keeps the historical source lock after custom rules are disabled", () => {
  const task = {...editorTask,flight_filter_lock:"history" as const}
  const html = renderEditor({task:liveEditorTask(task, {...task,custom_source_lock:true})})
  expect(html).toMatch(/<input [^>]*disabled[^>]*\/>Ct/)
  expect(renderEditor({task})).not.toMatch(/<input [^>]*disabled[^>]*\/>Ct/)
})

it("explains missing notification and observation baselines during learning", () => {
  const spec = {...editorTask.spec, best_fare:true, observe:true, notify_first:true,
    rolling_days:null, start_date:"2099-01-01", end_date:"2099-01-01",
    min_drop_minor:10000, history_low:false, target_price_minor:null,
    rules:{...customOptions, mode:"or" as const, low_drop_minor:null, summary_time:"00:00"}}
  expect(renderEditor({initialSpec:spec})).toContain("首次有價已在觀察期內靜音")
  expect(renderEditor({initialSpec:{...spec,observe:false}})).not.toContain("首次有價已在觀察期內靜音")
  const mean = {...spec,rules:{...spec.rules,baseline:"observation_mean" as const}}
  expect(renderEditor({initialSpec:mean})).toContain("若觀察期為零天")
  expect(renderEditor({initialSpec:{...mean,observe:false}})).toContain("須啟用跨來源最低價和觀察期")
})

it("explains Taipei city coverage before saving a dedicated direct search", () => {
  const html = renderEditor({initialSpec:{...editorTask.spec,direct_only:true,retain_connecting:false}})
  expect(html).toContain("台北城市搜尋涵蓋桃園（TPE）與松山（TSA）")
})

it.each<{issues: Record<string, number>, label:string}>([
  {issues:{scope_gap:1}, label:"缺價"},
  {issues:{scope_gap:1, empty:1}, label:"缺價"},
  {issues:{scope_gap:1, truncated:1}, label:"不完整"},
  {issues:{truncated:1}, label:"不完整"},
  {issues:{empty:1, truncated:1}, label:"不完整"},
])("shows $label for $issues", ({issues, label}) => {
  const counts = {routes:0, offers:0, affected_routes:0, affected_offers:0}
  const item = {...counts, issues}
  const row = makePrice({status:issues.truncated ? "error" : "scope_gap", complete:false, price_minor:null, diagnostic:{
    cached:false, coverage:{all:item, direct:item, connecting:item},
  }})
  expect(renderToStaticMarkup(<Diagnostic row={row}/>)).toContain("直飛 · " + label)
})

it("preserves legacy enrichment on edit and copy without adding it to calendar imports", () => {
  for (const enrich_conditions of [true, false]) {
    const spec = {...editorTask.spec, enrich_conditions}
    const option = enrich_conditions ? "always" : "never"
    for (const props of [{task:{...editorTask,spec}}, {initialSpec:copyTaskSpec(spec)}]) {
      const html = renderEditor(props)
      expect(html).toContain(`value="${option}" selected=""`)
      expect(html).toContain(enrich_conditions ? "每輪最多 50 筆請求" : "每輪最多 8 筆請求")
    }
  }
  expect(renderEditor({initialSpec:{...editorTask.spec,mode:"calendar"}})).not.toContain("補查購票條件")
})

it("separates conditional and scheduled request estimates for the selected source set", () => {
  for (const enrichment of ["notify", "manual"] as const) {
    const spec: Task["spec"] = {...editorTask.spec, enrichment, enrich_conditions:false, sources:["Ct","EzTravel"]}
    const html = renderEditor({initialSpec:copyTaskSpec(spec)})
    expect(html).toContain(`value="${enrichment}" selected=""`)
    expect(html).toContain("每輪最多 15 筆請求")
    expect(html).toContain("每輪另計最多 42 筆")
    expect(html).toContain(enrichment === "manual" ? "以下估算不含手動補查" : "以下估算不含通知補查")
  }
})

it("shows the failed parsing step without exposing response content", () => {
  const diagnostic = {cached:false, http_status:200, reason:"invalid_response"} as const
  const row = makePrice({status:"error", complete:false, diagnostic:{...diagnostic, parse_issue:"routings"}})
  const html = renderToStaticMarkup(<Diagnostic row={row}/>)
  expect(html).toContain("航程清單 routings 缺漏或格式異常")
  expect(html).not.toContain("航程驗證細項未知")
  expect(html).not.toContain("已取得票價")
})

it("renders scoped-only baggage and penalties inside FareSummary without duplicating them in OfferCards", () => {
  const offer = {
    source: "Ct" as const,
    observed_at: "2028-01-01T00:00:00Z",
    price_minor: 450000,
    refundable: null,
    checked_baggage: null,
    baggage_kg: null,
    baggage_code: 3,
    baggage: [{ segment: 1, passenger: "child" as const, check_in: "10 kg" }],
    penalties: [{ kind: "change" as const, passenger: "child" as const, allowed: true, fee: "TWD 500" }],
  }
  const summaryHtml = renderToStaticMarkup(<FareSummary offer={offer}/>)
  expect(summaryHtml).toContain("行李與退改明細")
  expect(summaryHtml).toContain("託運未知")
  expect(summaryHtml).toContain("退票條件未知")
  expect(summaryHtml).toContain("航段 1 · 兒童")
  expect(summaryHtml).toContain("改票 TWD 500")
  expect(summaryHtml).toContain("託運未確認 · 清單代碼 3 不代表重量或權益（僅供參考，請向供應商核對）")
  expect(summaryHtml).not.toContain('class="fare-source"')

  const cardHtml = renderToStaticMarkup(<OfferCards comparison={{
    task_id: "t1", run_id: "r1", departure_date: "2028-02-01", direct_only: true,
    complete: true, sources: ["Ct"], covered_sources: ["Ct"], received_sources: ["Ct"],
    candidates: [], source_status: { Ct: "complete" }, offers: [offer],
  }}/>)
  expect(cardHtml.match(/class="fare-conditions"/g)).toHaveLength(1)
  expect(cardHtml.match(/清單代碼 3 不代表重量或權益/g)).toHaveLength(1)
  const offerCard = cardHtml.split('aria-label="票價方案"')[1].split('class="fare-source"')[0]
  expect(offerCard).toContain("託運未確認 · 清單代碼 3 不代表重量或權益")

  // Conflict evidence takes precedence even when checked_baggage is true, without duplicating inside fare-source.
  const conflictHtml = renderToStaticMarkup(<OfferCards comparison={{
    task_id: "t1", run_id: "r1", departure_date: "2028-02-01", direct_only: true,
    complete: true, sources: ["Ct"], covered_sources: ["Ct"], received_sources: ["Ct"],
    candidates: [], source_status: { Ct: "complete" },
    offers: [{ ...offer, baggage_evidence: "conflict" as const, checked_baggage: true }],
  }}/>)
  expect(conflictHtml).toContain("託運未知 · 證據衝突")
  expect(conflictHtml).not.toContain("含託運")
  expect(conflictHtml).toContain("託運未確認 · 清單代碼 3 不代表重量或權益")
  expect(conflictHtml.match(/清單代碼 3 不代表重量或權益/g)).toHaveLength(1)
  const conflictSourceDetails = conflictHtml.split('aria-label="票價方案"')[1].split('class="fare-source"')[1]
  expect(conflictSourceDetails).not.toContain("清單代碼 3")
})

it("marks conflicting adult baggage in history, comparison cards and expanded quotes", () => {
  // merge_conditions retains scoped facts when the provider tag says 無免費託運行李.
  const quote = {
    price_minor: 450000, source: "Ct" as const, ticketing_minutes: 120,
    condition_status: "conflict" as const, baggage_evidence: "conflict" as const,
    penalties_status: "unavailable" as const, checked_baggage: true, baggage_kg: 20,
    baggage: [
      {segment: 1, passenger: "adult" as const, check_in: "20KG", carry_on: "7KG", personal: "1件"},
      {segment: 1, passenger: "child" as const, check_in: "10KG"},
      {segment: 1, passenger: "infant" as const, check_in: "5KG"},
    ],
  }
  const offer = {...quote, observed_at: "2028-01-01T00:00:00Z"}
  const row = makePrice({price_minor: offer.price_minor, summary_offer: offer, task_id: editorTask.id})
  const day = row.departure_date
  const client = new QueryClient()
  client.setQueryData(["prices", editorTask.id, day, "", 0, "rev", false, undefined], [row])
  const history = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <History task={editorTask} day={day} rows={[]} source="" revision="rev"/>
    </QueryClientProvider>,
  )
  client.clear()
  const cards = renderToStaticMarkup(<OfferCards comparison={{
    task_id: editorTask.id, run_id: row.run_id, departure_date: day, direct_only: false,
    complete: true, sources: ["Ct"], covered_sources: ["Ct"], received_sources: ["Ct"],
    candidates: [], source_status: {Ct: "complete"}, offers: [offer],
  }}/>)
  const expanded = renderToStaticMarkup(<Conditions offer={quote}/>)
  for (const html of [history, cards, expanded]) {
    expect(html).toContain("託運未知 · 證據衝突")
    expect(html).not.toMatch(/20 ?kg/i)
    expect(html).toContain("託運行李額度衝突／未知 · 手提 7KG · 個人物品 1件")
    expect(html).toContain("託運 10KG")
    expect(html).toContain("託運 5KG")
    expect(html.match(/付款後 2 小時出票/g)).toHaveLength(1)
    expect(html.match(/退改補查 · /g)).toHaveLength(1)
  }
})

it("keeps verified checked baggage during a cabin conflict and preserves airlines without flight numbers", () => {
  const offer = {
    source: "Ct" as const, observed_at: "2028-01-01T00:00:00Z", price_minor: 450000,
    condition_status: "conflict" as const, baggage_evidence: "detail" as const, baggage_kg: 20,
    baggage: [{segment: 1, passenger: "adult" as const, check_in: "20KG"}],
    flight: {airline: "XA"},
  }
  const summary = renderToStaticMarkup(<FareSummary offer={offer}/>)
  expect(summary).toContain("託運 20 kg · 航段明細")
  expect(summary).toContain("託運 20KG · 手提 未知")
  expect(summary).toContain("航空公司 XA · 班號未提供")
})

it("reuses verified airports only for the exact same observation in History and keeps Trend legend open", () => {
  const client = new QueryClient()
  const nowIso = new Date().toISOString()
  const olderIso = new Date(Date.now() - 60_000).toISOString()
  const day = new Date(Date.now() + 7 * 86400_000).toISOString().slice(0, 10)
  const task = {
    id: "task-airports",
    version: 1,
    spec: {
      origin: "TPE",
      destination: "TYO",
      mode: "detail",
      sources: ["Ct"],
      timezone: "Asia/Taipei",
      interval_minutes: 60,
    },
  } as Task
  const revision = "1,,"
  const flight = {
    airline: "XA", flight_number: "XA123",
    departure: `${day}T09:00:00`, arrival: `${day}T12:00:00`,
  }
  const calendarRow: CalendarRow = {
    ...makePrice({ id: "obs-1", run_id: "run-1", departure_date: day, observed_at: nowIso, price_minor: 450000, flight }),
    low_minor: 450000,
  }
  const matchedItinerary = {
    kind: "direct" as const,
    legs: [{
      ...flight,
      departure_city: "TPE", departure_airport: "TSA",
      arrival_city: "TYO", arrival_airport: "HND",
      stop_count: 0,
    }],
  }
  try {
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, undefined], [
      makePrice({
        id: "obs-1", run_id: "run-1", departure_date: day, observed_at: nowIso, price_minor: 450000, flight,
        summary_offer: {
          source: "Ct", observed_at: nowIso, price_minor: 450000, itinerary: matchedItinerary,
        },
      }),
      makePrice({
        id: "obs-0", run_id: "run-0", departure_date: day, observed_at: olderIso, price_minor: 440000, flight,
      }),
    ])
    const matchedHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[calendarRow]} source="" revision={revision}/>
      </QueryClientProvider>,
    )
    expect(matchedHtml).toContain("起飛 TPE（TSA）")
    expect(matchedHtml).toContain("抵達 TYO（HND）")
    expect(matchedHtml).not.toContain("此摘要未提供機場")
    expect(matchedHtml).toContain("<details open=\"\"><summary>圖表來源</summary>")
    expect(matchedHtml).toContain("<th>來源與診斷</th>")

    // Different observation ID / timestamp with same price and flight must NOT borrow airports.
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, undefined], [
      makePrice({
        id: "obs-other", run_id: "run-other", departure_date: day, observed_at: olderIso, price_minor: 450000, flight,
        summary_offer: {
          source: "Ct", observed_at: olderIso, price_minor: 450000, itinerary: matchedItinerary,
        },
      }),
    ])
    const unmatchedHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[calendarRow]} source="" revision={revision}/>
      </QueryClientProvider>,
    )
    const summarySection = unmatchedHtml.split('aria-label="歷史觀測範圍"')[0]
    expect(summarySection).toContain("此摘要未提供機場")
    expect(summarySection).not.toContain("TPE（TSA）")
    expect(summarySection).not.toContain("起降機場未知")

    // Single-field mismatch (same id, run_id, source, departure_date, price_minor, flight; only observed_at differs).
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, undefined], [
      makePrice({
        id: "obs-1", run_id: "run-1", departure_date: day, observed_at: olderIso, price_minor: 450000, flight,
        summary_offer: {
          source: "Ct", observed_at: olderIso, price_minor: 450000, itinerary: matchedItinerary,
        },
      }),
    ])
    const tsMismatchHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[calendarRow]} source="" revision={revision}/>
      </QueryClientProvider>,
    )
    const tsMismatchSummary = tsMismatchHtml.split('aria-label="歷史觀測範圍"')[0]
    expect(tsMismatchSummary).toContain("此摘要未提供機場")
    expect(tsMismatchSummary).not.toContain("TPE（TSA）")

    // Exact match without summary_offer.itinerary falls back to 此摘要未提供機場.
    client.setQueryData(["prices", task.id, day, "", 0, revision, false, undefined], [
      makePrice({
        id: "obs-1", run_id: "run-1", departure_date: day, observed_at: nowIso, price_minor: 450000, flight,
        summary_offer: {
          source: "Ct", observed_at: nowIso, price_minor: 450000, flight,
        },
      }),
    ])
    const noItineraryHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[calendarRow]} source="" revision={revision}/>
      </QueryClientProvider>,
    )
    const noItinerarySummary = noItineraryHtml.split('aria-label="歷史觀測範圍"')[0]
    expect(noItinerarySummary).toContain("此摘要未提供機場")
    expect(noItinerarySummary).not.toContain("起降機場未知")
  } finally {
    client.clear()
  }
})

it("keeps companion source catalog entry visible when filtering History by a summary-only source", () => {
  const client = new QueryClient()
  const day = "2028-02-01"
  const revision = "1,r1,"
  const task = {
    id: "task-companion",
    version: 1,
    spec: {
      origin: "TPE",
      destination: "KIX",
      mode: "detail",
      sources: ["Ct", "EzTravel"],
      timezone: "Asia/Taipei",
      interval_minutes: 60,
    },
  } as Task
  const ezRow = makePrice({ id: "ez1", run_id: "r1", source: "EzTravel", catalog_status: "summary_only" })
  try {
    client.setQueryData(["prices", task.id, day, "EzTravel", 0, revision, false, undefined], [ezRow])
    client.setQueryData(["offers", task.id, task.version, "r1", day, revision], {
      sources:["Ct", "EzTravel"], received_sources:["Ct", "EzTravel"], covered_sources:["Ct", "EzTravel"],
      source_status:{}, offers:[], candidates:[], complete:true, catalog_available:true,
      catalog_summary_only:true, catalog_cached:true, catalog_current_version:true,
    })
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[]} source="EzTravel" revision={revision}/>
      </QueryClientProvider>,
    )
    expect(html).toContain("查看清單候選")
    expect(html).toContain("部分或全部來源僅保存前三筆摘要")
    const query = client.getQueryCache().find({queryKey:["offers", task.id, task.version, "r1", day, revision]})!
    query.setState({error:new Error("unavailable"), status:"error"})
    const staleHtml = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <History task={task} day={day} rows={[]} source="EzTravel" revision={revision}/>
      </QueryClientProvider>,
    )
    expect(staleHtml).not.toContain("查看清單候選")
    expect(staleHtml).not.toContain("部分或全部來源僅保存前三筆摘要")
  } finally {
    client.clear()
  }
})

it("keeps imported calendars offline and labels live read costs on edit, copy, and enable", () => {
  const spec = {...editorTask.spec, mode:"calendar" as const, interval_minutes:60, direct_only:true, enabled:false}
  const offline = renderEditor({task:{...editorTask,spec}})
  expect(offline).toContain("只讀本機日曆")
  expect(offline).not.toContain("每個雙月視窗一筆請求")
  const live = {...spec,live_calendar:true}
  for (const props of [{task:{...editorTask,spec:live}},{initialSpec:copyTaskSpec(live)}]) {
    const html = renderEditor(props)
    expect(html).toContain("每個雙月視窗一筆請求")
    expect(html).toContain("即時日曆每輪最多 1 筆請求")
    expect(html).toContain("停用期間排程需求為 0 筆，若啟用，24 小時約 24 筆")
    expect(html).toContain("以城市查詢，不指定機場")
    expect(html).toContain("台北當月往後第 13 個月")
    expect(html).toContain("未驗證的每位成人參考價")
    expect(html).not.toContain("每日基礎")
    expect(html).not.toContain("每輪補查")
    expect(html).not.toContain("import-calendar")
    expect(html).not.toContain("日曆匯入資料可顯示七日")
  }
  const client = new QueryClient()
  vi.useFakeTimers()
  try {
    vi.setSystemTime(new Date("2030-04-02T12:00:00Z"))
    const html = renderToStaticMarkup(<MemoryRouter><QueryClientProvider client={client}>
      <TaskAction task={{...editorTask,spec:live}} close={vi.fn()}/>
    </QueryClientProvider></MemoryRouter>)
    expect(html).toContain("共用額度及停查限制")
    expect(html).toContain("即時日曆每輪最多 1 筆請求，24 小時約 24 筆")
    expect(html).not.toContain("每日基礎")
    expect(html).not.toContain("每輪補查")
    client.setQueryData(["health", editorTask.id], {
      daily_limit:800, general_limit:720, daily_used:0, general_remaining:720,
      daily_demand:10, daily_demand_at:new Date().toISOString(),
      task_daily_demand:0, demand_task_version:editorTask.version,
      blocked:false, live_enabled:true, worker_status:"idle",
    })
    const withHealth = renderToStaticMarkup(<MemoryRouter><QueryClientProvider client={client}>
      <TaskAction task={{...editorTask,spec:live}} close={vi.fn()}/>
    </QueryClientProvider></MemoryRouter>)
    expect(withHealth).toContain("即時日曆每輪最多 1 筆請求，24 小時約 24 筆")
    expect(withHealth).toContain("儲存後啟用任務合計每日約 34 筆")
    expect(withHealth).not.toContain("停用期間")
    expect(withHealth).not.toContain("每日基礎")
    expect(withHealth).not.toContain("每輪補查")
    client.setQueryData(["health", editorTask.id], {
      daily_limit:800, general_limit:720, daily_used:0, general_remaining:720,
      daily_demand:10, daily_demand_at:new Date().toISOString(),
      task_daily_demand:0, demand_task_version:editorTask.version,
      blocked:false, live_enabled:false, worker_status:"idle",
    })
    const beyondEnable = renderToStaticMarkup(<MemoryRouter><QueryClientProvider client={client}>
      <TaskAction task={{...editorTask,spec:{...live, rolling_days:null, start_date:"2099-04-01", end_date:"2099-05-01"}}} close={vi.fn()}/>
    </QueryClientProvider></MemoryRouter>)
    expect(beyondEnable).toContain("現在執行會在送出請求前停止")
    expect(beyondEnable.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
  } finally {
    vi.useRealTimers()
    client.clear()
  }
})

it("keeps live_enabled warning visible across invalid, out-of-range, and offline editor states without duplication", () => {
  vi.useFakeTimers()
  try {
    vi.setSystemTime(new Date("2030-04-02T12:00:00Z"))
    const live = {...editorTask.spec, mode:"calendar" as const, live_calendar:true, interval_minutes:60, enabled:false}
    const disabledHealth: Partial<Health> = {
      daily_limit:800, general_limit:720, daily_used:0, general_remaining:720,
      daily_demand:10, daily_demand_at:new Date().toISOString(),
      task_daily_demand:0, demand_task_version:editorTask.version,
      blocked:false, live_enabled:false, worker_status:"idle",
    }
    const validHtml = renderEditor({task:{...editorTask, spec:live}}, disabledHealth)
    expect(validHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const offlineHtml = renderEditor({task:{...editorTask, spec:live}}, {...disabledHealth, worker_status:"offline"})
    expect(offlineHtml.match(/背景服務離線/g)).toHaveLength(1)
    expect(offlineHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const invalidIntervalHtml = renderEditor({task:{...editorTask, spec:{...live, interval_minutes:59}}}, disabledHealth)
    expect(invalidIntervalHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const outOfRangeRollingHtml = renderEditor({task:{...editorTask, spec:{...live, rolling_days:367}}}, disabledHealth)
    expect(outOfRangeRollingHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const invertedDatesHtml = renderEditor({task:{...editorTask, spec:{...live, rolling_days:null, start_date:"2099-02-01", end_date:"2099-01-01"}}}, disabledHealth)
    expect(invertedDatesHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const beyondHorizonHtml = renderEditor({task:{...editorTask, spec:{...live, rolling_days:null, start_date:"2099-04-01", end_date:"2099-05-01"}}}, disabledHealth)
    expect(beyondHorizonHtml).toContain("現在執行會在送出請求前停止")
    expect(beyondHorizonHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
    const badTzHtml = renderEditor({task:{...editorTask, spec:{...live, timezone:"Mars/Olympus"}}}, disabledHealth)
    expect(badTzHtml.match(/背景服務未啟用連線查價/g)).toHaveLength(1)
  } finally {
    vi.useRealTimers()
  }
})
