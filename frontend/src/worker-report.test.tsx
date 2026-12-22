import { expect, it } from "vitest"
import { renderToStaticMarkup } from "react-dom/server"
import { WorkerReport } from "./App"
import { DetailEstimate } from "./DetailEstimate"
import type { Health } from "./api"

const now = Date.parse("2030-01-01T12:00:00Z")
const data: Health = {
  worker_status:"busy", activity:"collecting", live_enabled:true,
  heartbeat_at:"2030-01-01T11:58:00Z", heartbeat_timeout_seconds:300,
  last_failure_at:null, last_success_at:null, next_run_at:null,
  general_limit:720, daily_base_demand:990, daily_retry_demand:10, daily_always_demand:200, daily_notify_demand:90, daily_manual_demand:60,
  daily_limit:800, daily_warning_percent:80, reserve_percent:10, general_remaining:0, notification_remaining:10, daily_used:790, daily_remaining:10, daily_demand:1200,
  daily_demand_at:"2030-01-01T12:00:00Z", task_daily_demand:null, demand_task_version:null,
  blocked:false, pause_reasons:[], detail_in_flight:false, cooldown_until:null,
  running_id:"r", running_completed:5, running_planned:40,
  latest_completed:30, latest_planned:55, latest_cache_hits_estimate:3,
  max_partial_streak:4, partial_warning_threshold:3,
  queue_depth:1, oldest_queued_at:"2030-01-01T11:55:00Z",
  pending_evaluations:2, oldest_evaluation_at:null,
  pending_deliveries:4, oldest_delivery_at:"2030-01-01T09:00:00Z",
}

it("shows busy progress, aggregate budget pressure, queues and warnings", () => {
  const html = renderToStaticMarkup(<WorkerReport data={data} now={now}/>)
  for (const label of ["收集票價","5 / 40","30 / 55","1200","超出每日上限","連續 3 輪","4 輪",
    "1 筆 · 5 分鐘","2 筆 · 時間未知","4 筆 · 3 小時"]) expect(html).toContain(label)
  expect(html).not.toContain("服務離線")
})

it("marks offline settings as historical and distinguishes unknown usage from zero", () => {
  const offline: Health = {...data, worker_status:"offline", daily_used:null, daily_remaining:null,
    blocked:true, pause_reasons:["ledger","live_disabled"], live_enabled:false, partial_warning_threshold:0}
  const html = renderToStaticMarkup(<WorkerReport data={offline} now={now}/>)
  for (const label of ["服務離線","最後回報","— / 800","帳本無法驗證","連線查價未啟用","已關閉"])
    expect(html).toContain(label)
  const editor = renderToStaticMarkup(<DetailEstimate spec={{
    enabled:true, rolling_days:4, start_date:null, end_date:null, timezone:"UTC", sources:["Ct","EzTravel"],
    interval_minutes:120, retry_timeouts:false, enrich_conditions:false, notify_baggage:false,
  }} health={offline}/>)
  expect(editor).toContain("合計每日約 1200 筆")
  expect(editor).toContain("背景服務離線")
})

it("distinguishes total, reserved, ordinary demand and actual threshold warnings", () => {
  const health = {...data, daily_used:640, daily_remaining:160, notification_remaining:160,
    general_remaining:80, daily_demand:750, daily_base_demand:540}
  const report = (used: number) => renderToStaticMarkup(<WorkerReport data={{...health,daily_used:used}} now={now}/>)
  const html = report(640)
  for (const label of ["已達警告門檻 80%", "80 / 720", "僅供通知補查<span>80", "通知補查可用）<span>160",
    "超出一般查價上限", "基礎 540", "重試最多 10", "每輪補查最多 200", "通知 90", "手動 60"])
    expect(html).toContain(label)
  expect(report(639)).toContain("用量警告門檻<span>80%")
  expect(report(639)).not.toContain("已達警告門檻")
})
