import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { DetailEstimate, LiveCalendarEstimate } from "./DetailEstimate"
import { PromotionResult } from "./PromotionEditor"
import { Diagnostic } from "./History"
import { ScopeHistoryTime } from "./TaskEditor"
import { RunStatus } from "./Runs"
import type { Health, Price, PromotionPreview, Run, TaskSpec } from "./api"

const NOW = new Date("2030-04-02T12:00:00Z")
const spec = {
  mode:"detail", enabled:true, rolling_days:1, start_date:null, end_date:null, timezone:"Asia/Taipei",
  sources:["Ct","EzTravel"], interval_minutes:5, retry_timeouts:false, enrich_conditions:false,
} as TaskSpec
const budget = {daily_limit:800, general_limit:720, daily_used:0, general_remaining:720, daily_demand:0,
  daily_demand_at:NOW.toISOString(), task_daily_demand:null, demand_task_version:null, blocked:false}


it("distinguishes an empty scope from records with unknown observation times", () => {
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt={null} total={0}/>)).toBe("尚無紀錄")
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt={null} total={2}/>)).toBe("觀測時間不明")
  expect(renderToStaticMarkup(<ScopeHistoryTime firstAt="2027-06-01T00:00:00Z" total={2}/>)).toMatch(/2027\/.* 起/)
})

it("labels expiry as the cache used by this read", () => {
  const row = {mode:"detail", status:"price", complete:false, observed_at:"2030-04-02T16:00:00Z",
    diagnostic:{cached:true, cache_expires_at:"2030-04-02T16:05:00Z"}} as Price
  const html = renderToStaticMarkup(<Diagnostic row={row}/> )
  expect(html).toContain("本輪讀取所用快取到期")
  expect(html).not.toContain("原請求快取到期")
})

it("flags both deadline and shared budget pressure for two sources over 62 days", () => {
  const health = {daily_limit:800, daily_used:760, blocked:false}
  const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, rolling_days:62, interval_minutes:60}} health={health}/>)
  expect(html).toContain("每日約 2976 筆")
  expect(html).toContain("剩餘 40 筆")
  expect(html).toContain("300 秒約可查 100 筆")
  expect(html).toContain("可能無法在一輪內查完")
  expect(html).toContain("不會觸發「區間最低」提醒")
})

it("distinguishes loading health from unavailable ledger and respects blocked state", () => {
  const loadingHtml = renderToStaticMarkup(<DetailEstimate spec={{...spec, rolling_days:5, interval_minutes:1440}} health={undefined}/>)
  expect(loadingHtml).not.toContain("warning")
  expect(loadingHtml).not.toContain("額度未知")

  const health = {daily_limit:800, daily_used:null, blocked:true}
  const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, rolling_days:50, interval_minutes:1440}} health={health}/>)
  expect(html).toContain("今日共享額度未知")
  expect(html).toContain('class="warning"')
  expect(html).toContain("暫停對外查詢")
  expect(html).not.toContain("可能無法在一輪內查完")
})

it.each([NaN, 0, 4, 5.5, 525601])("omits the estimate for invalid interval %s", interval_minutes => {
  expect(renderToStaticMarkup(<DetailEstimate spec={{...spec, interval_minutes}}/>)).toBe("")
})

it.each([[5,576], [15,192], [60,48], [61,48], [525600,2]])("estimates two sources every %i minutes", (interval_minutes, base) => {
  const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, interval_minutes}} health={budget} now={NOW}/>)
  expect(html).toContain(`每日基礎 ${base} 筆`)
  expect(html).toContain(`儲存後啟用任務合計每日約 ${base} 筆`)
  expect(html).not.toContain("一般查價額度不足")
})

it("separates one retry per round and a shared six-request enrichment allowance", () => {
  for (const enrichment of ["notify","manual","always"] as const) {
    const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, retry_timeouts:true, enrichment}} health={budget} now={NOW}/>)
    expect(html).toContain("每日基礎 576 筆，重試最多 288 筆")
    expect(html).toContain(enrichment === "always" ? "「每輪補查」最多 1728 筆" : "每日另計最多 1728 筆")
    expect(html).toContain(`儲存後啟用任務合計每日約 ${enrichment === "always" ? 2592 : 864} 筆`)
    expect(html).toContain("一般查價額度不足")
  }
})

it("replaces only the saved, unexpired detail cost, including legacy enrichment and retry", () => {
  const now = new Date("2030-04-02T16:00:00Z")
  const previous = {...spec, interval_minutes:60, rolling_days:null, start_date:"2030-04-01", end_date:"2030-04-03",
    enrich_conditions:true, retry_timeouts:true}
  // One departure left in Taipei. 24 rounds of (2 + 6 + 1) and 144 other requests.
  const health = {...budget, daily_demand:360, daily_demand_at:now.toISOString(), task_daily_demand:216, demand_task_version:7}
  const editor = (old:TaskSpec, detailHealth = health) => renderToStaticMarkup(<DetailEstimate spec={spec} previous={old} previousVersion={7} now={now} health={detailHealth}/>)
  expect(editor(previous)).toContain("儲存後啟用任務合計每日約 720 筆")
  expect(editor(previous)).not.toContain("一般查價額度不足")
  const disabledHealth = {...health, task_daily_demand:0}
  expect(editor({...previous, enabled:false}, disabledHealth)).toContain("儲存後啟用任務合計每日約 936 筆")
  expect(editor({...previous, end_date:"2030-04-02"}, {...health, task_daily_demand:0})).toContain("儲存後啟用任務合計每日約 936 筆")
  expect(editor(previous, {...health, demand_task_version:8})).toContain("無法估算儲存後的總需求")
  expect(editor(previous, {...health, daily_demand_at:"invalid"})).toContain("無法估算儲存後的總需求")
  const missingCost = renderToStaticMarkup(<DetailEstimate spec={spec} previous={previous} previousVersion={7} now={now}
    health={{...health, task_daily_demand:null, demand_task_version:7, daily_demand:900}}/>)
  expect(missingCost).toContain("無法估算儲存後的總需求")
  expect(missingCost).not.toContain("全天需求超出每日上限")
  expect(editor(previous, {...health, daily_demand_at:"2030-04-02T16:00:00Z"})).toContain("儲存後啟用任務合計每日約 720 筆")
  expect(renderToStaticMarkup(<DetailEstimate spec={spec} previous={previous} previousVersion={7} now={new Date("2030-04-02T16:00:00Z")}
    health={{...health, daily_demand_at:"2030-04-02T15:30:00Z"}}/>)).toContain("無法估算儲存後的總需求")
  expect(renderToStaticMarkup(<DetailEstimate spec={spec} previous={{...previous, timezone:"Factory"}} previousVersion={7} now={now} health={health}/>))
    .toContain("儲存後啟用任務合計每日約 720 筆")
})

it("compares the aggregate against remaining general budget without using reserved requests", () => {
  const health = {...budget, daily_used:200, general_remaining:520, daily_demand:10}
  const html = renderToStaticMarkup(<DetailEstimate spec={spec} health={health} now={NOW}/>)
  expect(html).toContain("今日共享額度剩餘 600 筆")
  expect(html).toContain("一般查價每日上限 720 筆，今日剩餘 520 筆")
  expect(html).toContain("一般查價額度不足以涵蓋全天需求")
  const copy = renderToStaticMarkup(<DetailEstimate spec={{...spec,enabled:false}} health={health} now={NOW}/>)
  expect(copy).toContain("停用期間每日排程需求為 0 筆")
  expect(copy).toContain("儲存後啟用任務合計每日約 10 筆")
  expect(copy).not.toContain("一般查價額度不足")
})

it("only shows unfinished detail pairs when a timeout interrupted collection", () => {
  const run = {id:"abc",snapshot:{mode:"detail"}, status:"partial", error:"timeout", completed:30, planned:124} as Run
  expect(renderToStaticMarkup(<RunStatus run={run}/>)).toContain("94 筆未完成")
  expect(renderToStaticMarkup(<RunStatus run={{...run, completed:124}}/>)).not.toContain("輪替")
  expect(renderToStaticMarkup(<RunStatus run={{...run, snapshot:{...run.snapshot, mode:"calendar"}}}/>)).not.toContain("輪替")
})

it("distinguishes an exhausted budget from a detail provider or ledger failure", () => {
  const run = {id:"abc",snapshot:{mode:"detail"}, status:"failed", error:"provider"} as Run
  expect(renderToStaticMarkup(<RunStatus run={run}/>)).toContain("查價來源或本機帳本無法使用")
  expect(renderToStaticMarkup(<RunStatus run={{...run, error:"budget"}}/>)).toContain("請求額度受限")
  expect(renderToStaticMarkup(<RunStatus run={{...run, snapshot:{...run.snapshot, mode:"calendar"}}}/>)).not.toContain("帳本")
})

it("separates run-level stops from source failures without displaying raw errors", () => {
  const run = {id:"abc", snapshot:{mode:"detail"}, status:"failed", completed:2, planned:2} as Run
  const html = renderToStaticMarkup(<RunStatus run={run}/>)
  expect(html).toContain("各來源結果請見票價歷史")
  expect(html).toContain("舊設定或已移出目前範圍的資料可能無法顯示")
  expect(html).toContain("全部來源核對輪次")
  expect(html).not.toContain("本輪停止")
  expect(renderToStaticMarkup(<RunStatus run={{...run,error:"rate_limited"}}/>)).toContain("本輪停止 · 查詢受限，未記錄具體原因")
  expect(renderToStaticMarkup(<RunStatus run={{...run,error:"secret" as Run["error"]}}/>)).not.toContain("secret")
})

it("distinguishes the general budget pause from a full stop", () => {
  const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, interval_minutes:60}} health={{
    daily_limit:800, daily_used:720, blocked:true, pause_reasons:["general_budget"],
  }}/>)
  expect(html).toContain("剩餘額度僅供通知補查")
  expect(html).not.toContain("暫停對外查詢")
})

it("distinguishes access denials, cooldowns and guards without leaking unexpected diagnostics", () => {
  const run = {snapshot:{mode:"detail"}, status:"failed", completed:0, requests:0, error:"rate_limited"} as Run
  const render = (stop_detail: Run["stop_detail"], stop_source?: Run["stop_source"]) =>
    renderToStaticMarkup(<RunStatus run={{...run,stop_detail,stop_source, requests:stop_source ? 1 : 0, stop_origin:stop_source ? "response" : undefined}}/>)
  expect(render("http_403", "Ct")).toContain("Ct · HTTP 403 拒絕存取")
  expect(render("http_403")).toContain("人工解除")
  expect(render("http_403")).toContain("未送出請求")
  expect(render("http_401")).toContain("HTTP 401")
  expect(render("http_429")).toContain("HTTP 429 查詢頻率受限")
  expect(render("http_503")).toContain("HTTP 503")
  expect(render("cooldown")).toContain("冷卻中")
  expect(render("detail_in_flight")).toContain("前次連線請求")
  expect(render("blocked")).toContain("共用停查")
  expect(render("secret" as Run["stop_detail"])).not.toContain("secret")
  expect(render("http_403", "secret" as Run["stop_source"])).not.toContain("secret")
})

it("distinguishes a late local guard from an HTTP response regardless of prior request count", () => {
  const run = {id:"sample", snapshot:{mode:"detail"}, status:"failed", completed:1, requests:1,
    error:"rate_limited", stop_detail:"http_403"} as Run
  const render = (stop_origin?: Run["stop_origin"]) =>
    renderToStaticMarkup(<RunStatus run={{...run,stop_origin}}/>)
  expect(render("local_guard")).toContain("本機保護 · HTTP 403")
  expect(render("local_guard")).not.toContain("未送出請求")
  expect(render("response")).toContain("本次回應 · HTTP 403")
  expect(render()).toContain("發生位置未記錄")
})

it("estimates baggage-only notification requests separately for never", () => {
  const html = renderToStaticMarkup(<DetailEstimate spec={{...spec, enrichment:"never", notify_baggage:true}}/>)
  expect(html).toContain("每輪另計最多 3 筆")
  expect(html).toContain("每日另計最多 864 筆")
  expect(html).toContain("每日約 576 筆")
})

it.each(["http_429","http_503"] as const)("explains persistent %s guards without assuming a source", stop_detail => {
  const run = {id:"sample", snapshot:{mode:"detail"}, status:"failed", completed:1, requests:1,
    error:"rate_limited", stop_detail, stop_source:"Ct"} as Run
  const render = (stop_origin?: Run["stop_origin"]) =>
    renderToStaticMarkup(<RunStatus run={{...run,stop_origin}}/>)
  expect(render("local_guard")).toContain("持續停查")
  expect(render("local_guard")).not.toContain("Ct")
  expect(render()).not.toContain("Ct")
  expect(render("response")).toContain("Ct")
  expect(render("response")).not.toContain("持續停查")
})

it("explains offline calendar progress without attributing all failures to missing files", () => {
  const run = {id:"abc", snapshot:{mode:"calendar",direct_only:true}, status:"failed",
    error:null, completed:31, planned:31, requests:0} as Run
  const html = renderToStaticMarkup(<RunStatus run={run}/>)
  expect(html).toContain("檢查日曆匯入狀態")
  expect(html).toContain("僅限直飛")
  expect(html).toContain("已檢查的日期")
  expect(renderToStaticMarkup(<RunStatus run={{...run,error:"timeout"}}/>)).not.toContain("本輪只讀取")
  expect(renderToStaticMarkup(<RunStatus run={{...run,requests:1}}/>)).not.toContain("本輪只讀取")
})

it("does not tell a live calendar user to inspect offline imports", () => {
  const run = {id:"abc", snapshot:{mode:"calendar",live_calendar:true}, status:"failed",
    error:null, completed:31, planned:31, requests:0} as Run
  const render = (error: Run["error"]) => renderToStaticMarkup(<RunStatus run={{...run,error}}/>)
  expect(render(null)).toContain("即時日曆")
  expect(render(null)).not.toContain("檢查日曆匯入狀態")
  expect(render("provider")).toContain("易遊網日曆")
  expect(render("provider")).toContain("access_page")
  expect(render("provider")).toContain("停查狀態")
  expect(render("config")).toContain("連線查價開關")
  expect(render("config")).toContain("台北當月往後第 13 個月")
  expect(render("budget")).toContain("請求額度受限")
})

it("labels the HTTP 200 verification page separately from an ordinary provider error", () => {
  const run = {id:"sample", snapshot:{mode:"calendar",live_calendar:true}, status:"failed", requests:1,
    error:"rate_limited", stop_detail:"access_page", stop_origin:"response", stop_source:"EzTravel"} as Run
  const html = renderToStaticMarkup(<RunStatus run={run}/>)
  expect(html).toContain("本次回應 · EzTravel · 即時日曆收到存取驗證頁（HTTP 200）")
  expect(html).toContain("人工解除")
  expect(html).not.toContain("403")
  expect(html).not.toContain("Retry-After")
  const local = renderToStaticMarkup(<RunStatus run={{...run, stop_origin:"local_guard", requests:0}}/>)
  expect(local).toContain("本機保護 · 未送出請求 · 先前即時日曆收到存取驗證頁（HTTP 200），持續停查。須確認存取權限並人工解除")
  expect(local).not.toContain("EzTravel")
  expect(local).not.toContain("本次回應")
  const detailLocalUnsent = renderToStaticMarkup(<RunStatus run={{
    ...run, snapshot:{...run.snapshot, mode:"detail", live_calendar:false}, stop_origin:"local_guard", stop_source:"EzTravel", requests:0,
  }}/>)
  expect(detailLocalUnsent).toContain("本機保護 · 未送出請求 · 先前即時日曆收到存取驗證頁（HTTP 200），持續停查")
  expect(detailLocalUnsent).not.toContain("EzTravel")
  const detailLocalSent = renderToStaticMarkup(<RunStatus run={{
    ...run, snapshot:{...run.snapshot, mode:"detail", live_calendar:false}, stop_origin:"local_guard", stop_source:"EzTravel", requests:1,
  }}/>)
  expect(detailLocalSent).toContain("本機保護 · 先前即時日曆收到存取驗證頁（HTTP 200），持續停查")
  expect(detailLocalSent).not.toContain("未送出請求")
  expect(detailLocalSent).not.toContain("EzTravel")
  const unknownOrigin = renderToStaticMarkup(<RunStatus run={{...run, stop_origin:null, requests:0}}/>)
  expect(unknownOrigin).toContain("發生位置未記錄 · 未送出請求 · 存取驗證頁（HTTP 200）停查，請核對共用停查狀態。須確認存取權限並人工解除")
  expect(unknownOrigin).not.toContain("即時日曆收到存取驗證頁")
  expect(unknownOrigin).not.toContain("本次回應")
  expect(unknownOrigin).not.toContain("EzTravel")
  const partial = renderToStaticMarkup(<RunStatus run={{...run, status:"partial"}}/>)
  expect(partial).toContain("本次回應 · EzTravel · 即時日曆收到存取驗證頁（HTTP 200）")
  expect(partial).toContain("即時日曆只採用本輪可確認的網站參考價")
  const providerWithStop = renderToStaticMarkup(<RunStatus run={{
    ...run, error:"provider", stop_detail:null, stop_origin:null, stop_source:null, requests:1,
  }}/>)
  expect(providerWithStop).toContain("可能未成功寫入或已被其他停查取代")
  expect(providerWithStop).toContain("請先確認停查狀態與存取許可")
  expect(providerWithStop).not.toContain("已停查。須確認存取權限並人工解除")
})

it("estimates only unexpired double-month windows, checks version matching, and handles missing daily_demand", () => {
  const now = new Date("2027-12-31T16:00:00Z")
  const fixed = {...spec, rolling_days:null, interval_minutes:90, start_date:"2027-12-01", end_date:"2028-03-01"}
  const health = {...budget, daily_demand_at:now.toISOString(), daily_demand:100,
    task_daily_demand:20, demand_task_version:2, daily_used:719, general_remaining:1}
  const render = (previousVersion: number, overrides: Partial<Health> = {}) => renderToStaticMarkup(
    <LiveCalendarEstimate spec={fixed} health={{...health, ...overrides}} now={now} previous={spec} previousVersion={previousVersion}/>)
  const current = render(2)
  expect(current).toContain("每輪最多 2 筆請求，24 小時約 32 筆")
  expect(current).toContain("今日共享額度剩餘 81 筆")
  expect(current).toContain("今日剩餘 1 筆")
  expect(current).toContain("儲存後啟用任務合計每日約 112 筆")
  expect(current).toContain("今日剩餘的一般查價額度不足以涵蓋全天需求。實際用量取決於剩餘輪次。")
  expect(current).not.toContain("與快取")
  expect(current).toContain("今日剩餘額度可能無法完成本任務的一輪查價。")
  expect(current).not.toContain("每輪補查")
  expect(current).not.toContain("每日基礎")
  expect(render(3)).toContain("無法估算儲存後的總需求")
  const nullDemand = render(2, {daily_demand:null})
  expect(nullDemand).toContain("無法估算儲存後的總需求")
  expect(nullDemand).not.toContain("目前已儲存的啟用任務合計")
  const missingDemand = render(2, {daily_demand:undefined})
  expect(missingDemand).toContain("無法估算儲存後的總需求")
  expect(missingDemand).not.toContain("目前已儲存的啟用任務合計")
})

it("uses the rolling upper bound, distinguishes disabled manual demand, and handles missing health", () => {
  const live = {...spec, rolling_days:30, interval_minutes:61, enabled:false}
  const html = renderToStaticMarkup(<LiveCalendarEstimate spec={live} health={{...budget,daily_demand:12}} now={NOW}/>)
  expect(html).toContain("每輪最多 2 筆請求")
  expect(html).toContain("停用期間排程需求為 0 筆，若啟用，24 小時約 48 筆")
  expect(html).toContain("儲存後啟用任務合計每日約 12 筆")
  expect(html).toContain("滾動日期")
  const tightDisabled = renderToStaticMarkup(<LiveCalendarEstimate spec={live} health={{...budget, daily_used:719, general_remaining:1, daily_demand:12}} now={NOW}/>)
  expect(tightDisabled).toContain("停用期間不會自動排程；若手動執行或啟用，今日剩餘額度可能無法完成一輪查價。")
  expect(tightDisabled).not.toContain("今日剩餘額度可能無法完成本任務的一輪查價。")
  const tightEnabled = renderToStaticMarkup(<LiveCalendarEstimate spec={{...live, enabled:true}} health={{...budget, daily_used:719, general_remaining:1, daily_demand:12}} now={NOW}/>)
  expect(tightEnabled).toContain("今日剩餘額度可能無法完成本任務的一輪查價。")
  expect(tightEnabled).not.toContain("停用期間不會自動排程")
  expect(renderToStaticMarkup(<LiveCalendarEstimate spec={{...live, rolling_days:366, interval_minutes:60}} now={NOW}/>))
    .toContain("每輪最多 8 筆請求")
  const unknown = renderToStaticMarkup(<LiveCalendarEstimate spec={{...live, rolling_days:29}} now={NOW}/>)
  expect(unknown).toContain("每輪最多 1 筆請求")
  expect(unknown).toContain("尚無共用額度資料")
})

it("checks the final Taipei month and preserves live_enabled warnings", () => {
  const now = new Date("2027-02-28T16:00:00Z")
  const render = (end_date: string, health?: typeof budget & {live_enabled?: boolean}) => renderToStaticMarkup(
    <LiveCalendarEstimate now={now} health={health}
      spec={{...spec, rolling_days:null, interval_minutes:60, start_date:"2028-04-01", end_date}}/>)
  expect(render("2028-04-30")).toContain("每輪最多 1 筆請求")
  expect(render("2028-05-01")).toContain("現在執行會在送出請求前停止")
  expect(render("2028-05-01")).not.toContain("每輪最多")
  expect(render("2028-05-01")).not.toContain("背景服務未啟用連線查價")
  const beyondDisabled = render("2028-05-01", {...budget, live_enabled:false})
  expect(beyondDisabled).toContain("現在執行會在送出請求前停止")
  expect(beyondDisabled).toContain("背景服務未啟用連線查價")
  expect(beyondDisabled).not.toContain("每輪最多")
})

it("rejects invalid live calendar schedules while preserving live_enabled warnings", () => {
  const now = new Date("2027-03-01T00:00:00Z")
  const invalidSpecs = [
    {...spec, interval_minutes:59, rolling_days:7},
    {...spec, interval_minutes:60.5, rolling_days:7},
    {...spec, interval_minutes:NaN, rolling_days:7},
    {...spec, interval_minutes:525601, rolling_days:7},
    {...spec, interval_minutes:60, rolling_days:0},
    {...spec, interval_minutes:60, rolling_days:367},
    {...spec, interval_minutes:60, rolling_days:1.5},
    {...spec, interval_minutes:60, rolling_days:null, start_date:"2028-02-30", end_date:"2028-03-01"},
    {...spec, interval_minutes:60, rolling_days:null, start_date:"2028-04-10", end_date:"2028-04-05"},
    {...spec, interval_minutes:60, rolling_days:null, start_date:"2027-02-01", end_date:"2027-02-28"},
    {...spec, interval_minutes:60, rolling_days:7, timezone:"Mars/Olympus"},
  ]
  for (const invalid of invalidSpecs) {
    expect(renderToStaticMarkup(<LiveCalendarEstimate spec={invalid} now={now}/>)).toBe("")
    expect(renderToStaticMarkup(<LiveCalendarEstimate spec={invalid} now={now} health={{...budget, live_enabled:false}}/>))
      .toContain("背景服務未啟用連線查價")
  }
})

it("surfaces worker offline, live_disabled, and blocked reasons distinctly for live calendars", () => {
  const live = {...spec, rolling_days:7, interval_minutes:60}
  const render = (overrides: Record<string, unknown>) => renderToStaticMarkup(
    <LiveCalendarEstimate spec={live} health={{...budget, ...overrides}} now={NOW}/>)
  const offlineOnly = render({worker_status:"offline", live_enabled:true})
  expect(offlineOnly).toContain("背景服務離線。")
  expect(offlineOnly).not.toContain("背景服務未啟用連線查價")
  const offlineAndDisabled = render({worker_status:"offline", live_enabled:false})
  expect(offlineAndDisabled).toContain("背景服務離線。")
  expect(offlineAndDisabled).toContain("背景服務未啟用連線查價。")
  const generalPause = render({blocked:true, pause_reasons:["general_budget"], daily_used:720, general_remaining:0})
  expect(generalPause).toContain("一般查價額度耗盡，剩餘額度僅供通知補查。")
  expect(generalPause).not.toContain("目前暫停對外查詢。")
  const cooldownPause = render({blocked:true, pause_reasons:["cooldown"]})
  expect(cooldownPause).toContain("目前暫停對外查詢。")
  expect(cooldownPause).not.toContain("一般查價額度耗盡")
  const combinedPause = render({blocked:true, live_enabled:false, pause_reasons:["general_budget", "live_disabled"]})
  expect(combinedPause).toContain("目前暫停對外查詢。")
  expect(combinedPause).toContain("背景服務未啟用連線查價。")
  expect(combinedPause).not.toContain("一般查價額度耗盡")
})

it("uses live-pricing wording when promotion budget is not applicable today", () => {
  const data: PromotionPreview = {
    status:"scheduled", at:"2030-04-02T12:00:00Z", window:null,
    normal_interval_minutes:60, effective_interval_minutes:60, next_run_at:null,
    daily_remaining:800, general_remaining:720,
    additional_demand:0, additional_notify_demand:0, additional_manual_demand:0,
    overlap_count:0, budget_applicable:false,
    today_demand:null, today_manual_demand:null, today_notify_demand:null,
  }
  const html = renderToStaticMarkup(<PromotionResult data={data}/>)
  expect(html).toContain("今日沒有適用的連線查價加速時段，不以今日餘額判斷其他日期的需求。")
  expect(html).toContain("連線查價")
  expect(html).not.toContain("明細")
})

it("shows known response sources for a partial mid-round supplemental stop, but keeps unknown and local guards unattributed", () => {
  const run = {id:"supplement", snapshot:{mode:"detail"}, status:"partial", completed:3, planned:8,
    error:"rate_limited", stop_detail:"http_403", stop_origin:"response", requests:4} as Run
  const render = (stop_source?: Run["stop_source"], stop_origin: Run["stop_origin"] = "response") =>
    renderToStaticMarkup(<RunStatus run={{...run, stop_source, stop_origin}}/>)
  expect(render("Ct")).toContain("Ct · HTTP 403 拒絕存取")
  expect(render("EzTravel")).toContain("EzTravel · HTTP 403 拒絕存取")
  expect(render()).not.toContain("Ct")
  expect(render()).not.toContain("EzTravel")
  expect(render("Ct", "local_guard")).not.toContain("Ct")
  expect(render("EzTravel", "local_guard")).not.toContain("EzTravel")
  expect(render(undefined, "local_guard")).toContain("本機保護")
})
