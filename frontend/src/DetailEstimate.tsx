import type { Health, TaskSpec } from "./api"
import { stamp, taskToday } from "./format"
import { validInterval } from "./schedule"

type DemandSpec = Pick<TaskSpec, "interval_minutes" | "timezone" | "start_date" | "end_date" |
  "rolling_days" | "sources" | "enabled" | "retry_timeouts" | "enrichment" | "enrich_conditions" | "notify_baggage">
type Budget = Pick<Health, "daily_used" | "daily_limit" | "blocked"> & Partial<Pick<Health,
  "pause_reasons" | "general_limit" | "general_remaining" | "daily_demand" | "daily_demand_at" |
  "task_daily_demand" | "demand_task_version" | "live_enabled" | "worker_status">>

// Match the health report's daily estimate, including only unexpired departure days.
function demand(spec: DemandSpec, now: Date) {
  const today = taskToday(spec.timezone, now)
  if (!today || !validInterval("detail", spec.interval_minutes)) return null
  let days = spec.rolling_days
  if (days == null) {
    if (!spec.start_date || !spec.end_date) return null
    const first = spec.start_date > today ? spec.start_date : today
    days = 1 + (Date.parse(spec.end_date) - Date.parse(first)) / 86400000
  }
  if (!Number.isInteger(days) || days <= 0) return null
  const runs = Math.ceil(1440 / spec.interval_minutes)
  const base = days * spec.sources.length
  const retry = spec.retry_timeouts ? 1 : 0
  const policy = spec.enrichment ?? (spec.enrich_conditions ? "always" : "never")
  const extra = days * 6
  const always = policy === "always" ? extra : 0
  const pairs = base + retry + always
  return {runs, base, retry, policy, extra, baggageExtra:days * 3, always, pairs, daily:pairs * runs}
}

type Schedule = Pick<DemandSpec, "interval_minutes" | "timezone" | "start_date" | "end_date" | "rolling_days" | "enabled">
type EstimateProps = {previous?: TaskSpec, previousVersion?: number, health?: Budget, now?: Date}

function SharedBudget({spec, health, now, previous, previousVersion, pairs, daily, live = false}: EstimateProps & {
  spec: Schedule, now: Date, pairs: number, daily: number, live?: boolean,
}) {
  const original = previous
    ? previousVersion != null && health?.demand_task_version === previousVersion
      ? health.task_daily_demand ?? null : null
    : 0
  const scheduled = spec.enabled ? daily : 0
  const snapshotAt = health?.daily_demand_at ? new Date(health.daily_demand_at) : null
  const sameDay = snapshotAt && Number.isFinite(snapshotAt.getTime()) &&
    taskToday(spec.timezone, snapshotAt) === taskToday(spec.timezone, now)
  const projected = health?.daily_demand == null || original == null || !sameDay || health.daily_demand < original
    ? null : health.daily_demand - original + scheduled
  const remaining = health?.daily_used == null || health.daily_limit == null ? null : Math.max(0, health.daily_limit - health.daily_used)
  const generalRemaining = health?.general_limit == null ? remaining : health.general_remaining
  const limit = health?.general_limit ?? health?.daily_limit
  const total = projected ?? 0
  return <>
    {health && <>
      <p>全站每日上限 {health.daily_limit ?? "—"} 筆。
        <span className={remaining == null ? "warning" : ""}>
          今日共享額度{remaining == null ? "未知" : `剩餘 ${remaining} 筆`}。
        </span>
        {health.general_limit != null && <span>一般查價每日上限 {health.general_limit} 筆，今日剩餘 {health.general_remaining ?? "—"} 筆。</span>}
      </p>
      <p>{health.daily_demand != null && <span>目前已儲存的啟用任務合計每日約 {health.daily_demand} 筆（伺服器快照 {health.daily_demand_at && Number.isFinite(Date.parse(health.daily_demand_at)) ? stamp(health.daily_demand_at, true) : "時間未知"}）。</span>}
        {projected != null ? <span>儲存後啟用任務合計每日約 {projected} 筆。</span> : "無法估算儲存後的總需求。"}
      </p>
      {projected != null && limit != null && total > limit
        ? <p className="warning" role="status">一般查價額度不足，全天需求超出每日上限 {total - limit} 筆。可延長間隔或縮小查詢範圍。</p>
        : projected != null && generalRemaining != null && total > generalRemaining &&
          <p className="warning" role="status">今日剩餘的一般查價額度不足以涵蓋全天需求。實際用量取決於剩餘輪次{!live && "與快取"}。</p>}
      {projected == null && limit != null && scheduled > limit &&
        <p className="warning" role="status">本任務的全天需求超出每日一般查價上限 {scheduled - limit} 筆。可延長間隔或縮小查詢範圍。</p>}
      {generalRemaining != null && pairs > generalRemaining && (
        spec.enabled
          ? <p className="warning">今日剩餘額度可能無法完成本任務的一輪查價。</p>
          : live && <p className="warning">停用期間不會自動排程；若手動執行或啟用，今日剩餘額度可能無法完成一輪查價。</p>
      )}
      {health.worker_status === "offline" && <span className="warning">背景服務離線。</span>}
      {health.live_enabled === false && (live || health.worker_status !== "offline") &&
        <span className="warning">背景服務未啟用{live ? "連線" : "明細"}查價。</span>}
      {health.blocked && <span className="warning">{health.pause_reasons?.length === 1 && health.pause_reasons[0] === "general_budget"
        ? "一般查價額度耗盡，剩餘額度僅供通知補查。" : "目前暫停對外查詢。"}</span>}
    </>}
  </>
}

function isIsoDate(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value) || Number(value.slice(0, 4)) < 1) return false
  const ms = Date.parse(value)
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === value
}

function monthIndex(day: string) {
  return Number(day.slice(0, 4)) * 12 + Number(day.slice(5, 7))
}

function liveCalendarEstimateState(spec: Schedule, now: Date):
  | { kind: "ready", pairs: number, daily: number, rolling: boolean }
  | { kind: "beyond_horizon" }
  | { kind: "invalid" } {
  const today = taskToday(spec.timezone, now)
  if (!today || !validInterval("calendar", spec.interval_minutes)) return { kind: "invalid" }
  let months: number
  const rolling = spec.rolling_days != null
  if (rolling) {
    // Same conservative upper bound as backend.services._request_costs for rolling dates.
    if (!Number.isInteger(spec.rolling_days) || spec.rolling_days! < 1 || spec.rolling_days! > 366) {
      return { kind: "invalid" }
    }
    months = 1 + Math.floor((spec.rolling_days! + 26) / 28)
  } else {
    if (!spec.start_date || !spec.end_date || !isIsoDate(spec.start_date) || !isIsoDate(spec.end_date)) {
      return { kind: "invalid" }
    }
    const first = spec.start_date > today ? spec.start_date : today
    if (first > spec.end_date) return { kind: "invalid" }
    const taipei = taskToday("Asia/Taipei", now)
    if (taipei && monthIndex(spec.end_date) - monthIndex(taipei) > 13) {
      return { kind: "beyond_horizon" }
    }
    months = monthIndex(spec.end_date) - monthIndex(first) + 1
  }
  const pairs = Math.ceil(months / 2)
  return { kind: "ready", pairs, daily: pairs * Math.ceil(1440 / spec.interval_minutes), rolling }
}

export function LiveCalendarEstimate({spec, now = new Date(), ...props}: EstimateProps & {spec: Schedule}) {
  const state = liveCalendarEstimateState(spec, now)
  const liveDisabledWarning = props.health?.live_enabled === false &&
    <p className="warning">背景服務未啟用連線查價，請先核對服務設定。</p>
  if (state.kind === "invalid") return liveDisabledWarning || null
  if (state.kind === "beyond_horizon") {
    return <>
      <p className="warning">結束月超出即時日曆的查詢範圍，現在執行會在送出請求前停止。</p>
      {liveDisabledWarning}
    </>
  }
  const {pairs, daily, rolling} = state
  return <>
    <p>即時日曆每輪最多 {pairs} 筆請求，{!spec.enabled && "停用期間排程需求為 0 筆，若啟用，"}24 小時約 {daily} 筆。
      {rolling && "滾動日期依可能跨越的月份保守估算。"}</p>
    <p>本任務按一般間隔估算 24 小時需求，其他任務計入未來 24 小時內的促銷增量。請用促銷預覽核對本任務加速後的合計需求。</p>
    {!props.health && <p>尚無共用額度資料。</p>}
    <SharedBudget {...props} spec={spec} now={now} pairs={pairs} daily={daily} live/>
  </>
}

type Props = EstimateProps & {spec: DemandSpec}

export function DetailEstimate({spec, previous, previousVersion, health, now = new Date()}: Props) {
  const cost = demand(spec, now)
  if (!cost) return null
  const {runs, base, retry, policy, extra, baggageExtra, always, pairs, daily} = cost
  const responseSeconds = 2
  const spacingSeconds = 1
  const capacity = Math.floor((300 + spacingSeconds) / (responseSeconds + spacingSeconds))
  return <>
    <p>本任務按一般間隔估算 24 小時需求，其他任務計入未來 24 小時內的促銷增量。請用促銷預覽核對本任務加速後的合計需求。</p>
    {policy === "never" && spec.notify_baggage && <p>以下估算不含通知行李補查。若所有出發日均補查，每輪另計最多 {baggageExtra} 筆，每日另計最多 {baggageExtra * runs} 筆。</p>}
    {(policy === "notify" || policy === "manual") && <p>以下估算不含{policy === "notify" ? "通知" : "手動"}補查。若所有出發日均補查，每輪另計最多 {extra} 筆，每日另計最多 {extra * runs} 筆。</p>}
    <p>明細查價須先獲准並在 Worker 啟用。{!spec.enabled && "停用期間每日排程需求為 0 筆。若啟用，"}未命中快取時，每輪最多 {pairs} 筆請求，每日約 {daily} 筆。</p>
    <p>每日基礎 {base * runs} 筆，重試最多 {retry * runs} 筆，「每輪補查」最多 {always * runs} 筆。</p>
    <SharedBudget spec={spec} health={health} now={now} previous={previous} previousVersion={previousVersion}
      pairs={pairs} daily={daily}/>
    <p className={pairs > capacity ? "warning" : ""}>
      假設每筆回應 {responseSeconds} 秒、間隔 {spacingSeconds} 秒，300 秒約可查 {capacity} 筆。
      {pairs > capacity && "此區間可能無法在一輪內查完，跨多輪輪替時不會觸發「區間最低」提醒。"}
      同版本下輪依進度輪替日期與來源，不額外補跑。慢回應或額度不足時無法保證完整覆蓋。
    </p>
  </>
}
